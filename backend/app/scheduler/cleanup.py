"""
app/scheduler/cleanup.py
自动清理任务：删除 30 天前软删除的任务及其关联数据。
由 APScheduler 每天凌晨 3:00 触发。
"""
import logging

logger = logging.getLogger(__name__)

# 执行事件保留窗口（天）：此前 execution_events 没有任何删除路径，
# 是唯一无界增长面。seq 为全局单调计数（删除旧行不影响游标语义）
_EVENT_RETENTION_DAYS = 90

# SQLite 变量上限的保守分块（与仓储层一致）
_CHUNK = 500


def _chunks(values: list[str], size: int = _CHUNK):
    for i in range(0, len(values), size):
        yield values[i:i + size]


def _reclaim_empty_threads(conn) -> int:
    """删除没有存活成员的 Thread，先清理两类无级联引用。

    items.thread_id 与 thread_overrides.target_thread_id 都没有 ON DELETE
    动作，残留悬空镜像会让 DELETE 抛外键错误；旧实现没有清理，一条坏数据
    就能让整晚的清理全部回滚。
    """
    rows = conn.execute(
        """
        SELECT id FROM threads
        WHERE NOT EXISTS (
            SELECT 1 FROM thread_items ti
            JOIN items i ON i.id = ti.item_id
            WHERE ti.thread_id = threads.id
        )
        """
    ).fetchall()
    reclaimed = 0
    for row in rows:
        thread_id = row["id"]
        conn.execute(
            "UPDATE items SET thread_id = NULL WHERE thread_id = ?", (thread_id,),
        )
        conn.execute(
            "UPDATE thread_overrides SET target_thread_id = NULL "
            "WHERE target_thread_id = ?",
            (thread_id,),
        )
        conn.execute("DELETE FROM threads WHERE id = ?", (thread_id,))
        reclaimed += 1
    return reclaimed


def cleanup_old_data() -> None:
    """
    清理策略：
    1. 回收没有任何存活条目的空 Thread（含悬空镜像清理）
    2. 滚动清理超出保留窗口（90 天）的执行事件
    3. 找出 deleted_at 超过 30 天的任务
    4. 删除其 items、执行记录、执行事件、相关反馈/标注与任务行
    5. 对受影响 Thread 重算统计（成员减少、变空即回收）

    全部步骤在同一个事务内完成：任一步失败整体回滚，不会留下
    "任务删了、条目还在"的半清理状态。
    """
    from datetime import datetime, timedelta, timezone

    from app.core.database import transaction
    from app.repositories.thread_repo import thread_repo

    try:
        with transaction() as conn:
            empty_threads = _reclaim_empty_threads(conn)

            # 执行事件滚动清理：无条件执行（与是否有过期任务无关）
            event_cutoff = (
                datetime.now(timezone.utc) - timedelta(days=_EVENT_RETENTION_DAYS)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            aged_cur = conn.execute(
                "DELETE FROM execution_events WHERE created_at < ?", (event_cutoff,)
            )
            # 通知投递记录同样按窗口滚动清理：payload 会带任务名/条目摘要，
            # 不应无限期留存（任务与 Reddit 条目删除后依然保留）
            delivery_cur = conn.execute(
                "DELETE FROM notification_deliveries WHERE created_at < ?",
                (event_cutoff,),
            )

            # 与 deleted_at 的写入格式保持一致（ISO + T + Z），
            # 旧实现用 SQLite 的空格分隔比较，最多晚一天才命中
            task_cutoff = (
                datetime.now(timezone.utc) - timedelta(days=30)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            old_tasks = conn.execute(
                "SELECT id, name FROM tasks WHERE deleted_at < ?", (task_cutoff,)
            ).fetchall()

            if not old_tasks:
                logger.info(
                    "[Cleanup] No expired tasks (reclaimed %d empty threads, purged %d aged events)",
                    empty_threads, aged_cur.rowcount,
                )
                return

            task_ids = [r["id"] for r in old_tasks]
            task_names = [r["name"] for r in old_tasks]

            item_ids: list[str] = []
            affected_threads: set[str] = set()
            for chunk in _chunks(task_ids):
                ph = ",".join(["?"] * len(chunk))
                item_ids.extend(
                    r["id"] for r in conn.execute(
                        f"SELECT id FROM items WHERE task_id IN ({ph})", chunk,
                    ).fetchall()
                )
                affected_threads.update(
                    r["thread_id"] for r in conn.execute(
                        "SELECT DISTINCT ti.thread_id FROM thread_items ti "
                        "JOIN items i ON i.id = ti.item_id "
                        f"WHERE i.task_id IN ({ph})",
                        chunk,
                    ).fetchall()
                    if r["thread_id"]
                )

            # 删除关联采集结果（thread_items 随外键级联消失）
            item_cur_count = 0
            for chunk in _chunks(item_ids):
                ph = ",".join(["?"] * len(chunk))
                item_cur_count += conn.execute(
                    f"DELETE FROM items WHERE id IN ({ph})", chunk,
                ).rowcount
                # relevance_labels / user_negative_feedback 没有外键，
                # 条目删除后必须显式清理，否则标注与屏蔽统计继续引用幽灵条目
                conn.execute(
                    f"DELETE FROM relevance_labels WHERE item_id IN ({ph})", chunk,
                )
                conn.execute(
                    f"DELETE FROM user_negative_feedback WHERE target_value IN ({ph})",
                    chunk,
                )

            # 删除执行记录与事件
            exec_count = 0
            event_count = 0
            for chunk in _chunks(task_ids):
                ph = ",".join(["?"] * len(chunk))
                exec_count += conn.execute(
                    f"DELETE FROM task_executions WHERE task_id IN ({ph})", chunk,
                ).rowcount
                event_count += conn.execute(
                    f"DELETE FROM execution_events WHERE task_id IN ({ph})", chunk,
                ).rowcount

            # 永久删除任务
            task_count = 0
            for chunk in _chunks(task_ids):
                ph = ",".join(["?"] * len(chunk))
                task_count += conn.execute(
                    f"DELETE FROM tasks WHERE id IN ({ph})", chunk,
                ).rowcount

            # 受影响 Thread 重算统计：成员被删后 item_count/platforms/
            # source_keys 必须同步；变空的 Thread 由仓储在重算时回收
            for thread_id in affected_threads:
                thread_repo.rebuild_thread_stats(thread_id, conn=conn)
            empty_threads += _reclaim_empty_threads(conn)

        logger.info(
            "[Cleanup] Removed %d expired tasks (%s), %d items, %d executions, "
            "%d events, %d aged events, %d empty threads",
            task_count,
            ", ".join(task_names[:5]) + ("..." if len(task_names) > 5 else ""),
            item_cur_count,
            exec_count,
            event_count,
            aged_cur.rowcount,
            empty_threads,
        )

    except Exception as e:
        logger.error("[Cleanup] Cleanup job failed: %s", e)
