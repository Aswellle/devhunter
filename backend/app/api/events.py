"""
app/api/events.py
实时执行事件流端点（SSE）：GET /api/tasks/{id}/events

E1: 支持 Last-Event-ID 游标恢复。
客户端重连时携带 Last-Event-ID，服务端从 DB 补发该 ID 之后的事件，
然后继续实时流，防止断线期间的事件丢失。
"""
import asyncio
import json
import queue as queue_module

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from app.api.deps import require_auth
from app.core.event_bus import event_bus
from app.core.exceptions import TaskNotFoundError
from app.repositories.execution_event_repo import execution_event_repo
from app.repositories.task_repo import task_repo

router = APIRouter(tags=["events"])

_HEARTBEAT_INTERVAL = 0.4
_MAX_STREAM_MINUTES = 10


@router.get("/tasks/{task_id}/events")
async def stream_task_events(
    task_id: str,
    request: Request,
    _: str = Depends(require_auth),
):
    # F3: wrap blocking sqlite call in executor
    loop = asyncio.get_event_loop()
    task = await loop.run_in_executor(None, task_repo.get, task_id)
    if not task:
        raise TaskNotFoundError(f"Task {task_id} not found")

    # 订阅前先取一次水位：无游标的新连接也能补发"订阅前最后一刻 → 订阅后
    # 水位"之间发布的事件，否则这段事件既不补发（无 Last-Event-ID）也会被
    # 实时通道按水位线跳过。
    pre_subscribe_seq = await loop.run_in_executor(
        None, execution_event_repo.max_seq,
    )
    q = event_bus.subscribe(task_id)

    # E1: 获取 Last-Event-ID，用于断线补发。
    # 新游标是全局递增 seq（纯数字）；旧客户端仍可能回传事件 uuid
    last_event_id = request.headers.get("Last-Event-ID")
    after_seq: int | None = None
    after_id: str | None = None
    if last_event_id:
        stripped = last_event_id.strip()
        # isdigit() 接受 Unicode 数字（²/٣…），int() 会抛 ValueError
        if stripped.isascii() and stripped.isdigit():
            after_seq = int(stripped)
        else:
            after_id = stripped

    async def event_generator():
        max_ticks = int(_MAX_STREAM_MINUTES * 60 / _HEARTBEAT_INTERVAL)
        ticks = 0

        try:
            # 水位线：订阅发生在生成器启动之前，补发查询执行期间发布的事件
            # 会同时进入实时队列和补发结果——先固定 DB 当前最高 seq，补发只补
            # (cursor, watermark]，实时只放行 seq > watermark，两侧不再重叠。
            watermark = await loop.run_in_executor(
                None, execution_event_repo.max_seq,
            )
            last_sent_seq = watermark

            # E1: 有 Last-Event-ID 时补发断线期间的事件；无游标时补发订阅
            # 前一刻到水位之间的事件（新连接不丢开局）。按任务维度补发
            # （list_by_task_after）：持久化历史上 execution_id 落的是
            # task_id，按执行维度查询永远为空。
            replay_seq = after_seq if last_event_id else pre_subscribe_seq
            replay_id = after_id if last_event_id else None
            if last_event_id or replay_seq is not None:
                pages = 0
                while True:
                    try:
                        missed_events = await loop.run_in_executor(
                            None,
                            lambda: execution_event_repo.list_by_task_after(
                                task_id, after_id=replay_id,
                                after_seq=replay_seq,
                                up_to_seq=watermark,
                            ),
                        )
                    except Exception:
                        break  # 补发失败不影响实时流
                    for evt in missed_events:
                        payload = {
                            "id":        evt.get("id", ""),
                            "seq":       evt.get("seq"),
                            "type":      evt.get("event_type", ""),
                            "message":   evt.get("message", ""),
                            "data":      evt.get("data", {}),
                            "timestamp": evt.get("created_at", ""),
                        }
                        yield _sse(payload, event_seq=evt.get("seq"))
                    if len(missed_events) < 500:
                        break
                    pages += 1
                    last_seq = missed_events[-1].get("seq")
                    if last_seq is None:
                        break
                    if pages >= 10:
                        # 一次连接最多补发 5000 条；其余交给客户端带着
                        # next_cursor 重连继续翻，不能无声截断
                        yield _sse({
                            "id": "replay_truncated",
                            "type": "replay_truncated",
                            "message": "历史事件过多，仅补发最近部分",
                            "next_cursor": str(last_seq),
                        })
                        break
                    replay_seq, replay_id = last_seq, None

            yield _sse({"id": "connected", "type": "connected", "task_id": task_id,
                        "task_name": task.get("name", ""),
                        "message": "已连接，等待任务执行..."})

            while ticks < max_ticks:
                ticks += 1
                try:
                    event = q.get_nowait()
                    evt_seq = event.data.get("event_seq")
                    # 水位线以下的实时事件已在补发窗口内送达过，跳过去重；
                    # 无 seq（极旧事件/持久化失败回退）保持原样放行
                    if evt_seq is not None and evt_seq <= watermark:
                        continue
                    # 队列溢出/静默丢帧会在 seq 上留下缺口：发现 gap 时按 DB
                    # 补齐 (last_sent, evt_seq) 区间，客户端无需自行探测。
                    # seq 全局共享、查询逐任务过滤：并发执行时相邻实时事件的
                    # seq 缺口多来自其他任务，这里几乎每帧都会发一条空结果
                    # 的索引查询——读放大 ~2 倍是刻意接受的：阈值化（缺口
                    # 大于 N 才查）会永久漏掉小缺口的单帧丢失，而本查询走
                    # (task_id, seq) 索引且通常命中 0 行，个人规模成本可忽略
                    if (
                        evt_seq is not None
                        and evt_seq > last_sent_seq + 1
                    ):
                        try:
                            gap_events = await loop.run_in_executor(
                                None,
                                lambda: execution_event_repo.list_by_task_after(
                                    task_id, after_seq=last_sent_seq,
                                    up_to_seq=evt_seq - 1,
                                ),
                            )
                            for gap_evt in gap_events:
                                if gap_evt.get("seq") is None:
                                    continue
                                gap_payload = {
                                    "id":        gap_evt.get("id", ""),
                                    "seq":       gap_evt.get("seq"),
                                    "type":      gap_evt.get("event_type", ""),
                                    "message":   gap_evt.get("message", ""),
                                    "data":      gap_evt.get("data", {}),
                                    "timestamp": gap_evt.get("created_at", ""),
                                }
                                yield _sse(gap_payload, event_seq=gap_evt.get("seq"))
                                last_sent_seq = gap_evt["seq"]
                        except Exception:
                            pass  # gap 补发失败不影响实时流
                    if evt_seq is not None:
                        last_sent_seq = max(last_sent_seq, evt_seq)
                    payload = {
                        "id":        _get_event_id(event),
                        "seq":       event.data.get("event_seq"),
                        "type":      event.event_type,
                        "message":   event.message,
                        "data":      event.data,
                        "timestamp": event.timestamp,
                    }
                    yield _sse(payload, event_seq=event.data.get("event_seq"))
                    if event.event_type in ("success", "failure", "warning"):
                        return
                except queue_module.Empty:
                    yield ": heartbeat\n\n"
                    await asyncio.sleep(_HEARTBEAT_INTERVAL)

        except asyncio.CancelledError:
            pass
        finally:
            event_bus.unsubscribe(task_id, q)

        yield _sse({"id": "timeout", "type": "timeout", "message": "连接超时，请重新打开"})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


def _get_event_id(event) -> str:
    """从 event_bus 的 ExecutionEvent 获取持久化 ID（存储在 data 中）。"""
    return event.data.get("event_id", "")


def _sse(data: dict, event_seq: int | None = None) -> str:
    """原生 SSE 帧：真实事件带 `id: <seq>`（断线续传游标），connected/
    timeout 等控制帧不带 id，不会污染客户端游标。"""
    id_line = f"id: {event_seq}\n" if event_seq is not None else ""
    return f"{id_line}data: {json.dumps(data, ensure_ascii=False)}\n\n"
