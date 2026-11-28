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


def cleanup_old_data() -> None:
    """
    清理策略：
    1. 回收没有任何存活条目的空 Thread（条目删除后 thread_items 会级联消失，
       但 threads 行会留下来，列表里变成"点开暂无内容"的空卡片）
    2. 滚动清理超出保留窗口（90 天）的执行事件
    3. 找出 deleted_at < now-30days 的任务
    4. 删除其关联 items、task_executions 与 execution_events
    5. 永久删除 tasks 记录

    不修改数据库 Schema，只做 DELETE 操作。
    """
    from datetime import datetime, timedelta, timezone

    from app.core.database import get_db

    try:
        with get_db() as conn:
            # 空 Thread 回收：无条件执行（不依赖是否存在过期任务）
            empty_cur = conn.execute(
                """
                DELETE FROM threads
                WHERE NOT EXISTS (
                    SELECT 1 FROM thread_items ti
                    JOIN items i ON i.id = ti.item_id
                    WHERE ti.thread_id = threads.id
                )
                """
            )

            # 执行事件滚动清理：无条件执行（与是否有过期任务无关）
            event_cutoff = (
                datetime.now(timezone.utc) - timedelta(days=_EVENT_RETENTION_DAYS)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            aged_cur = conn.execute(
                "DELETE FROM execution_events WHERE created_at < ?", (event_cutoff,)
            )

            # 找出过期的已删除任务
            old_tasks = conn.execute(
                "SELECT id, name FROM tasks WHERE deleted_at < datetime('now', '-30 days')"
            ).fetchall()

            if not old_tasks:
                logger.info(
                    "[Cleanup] No expired tasks (reclaimed %d empty threads, purged %d aged events)",
                    empty_cur.rowcount, aged_cur.rowcount,
                )
                return

            task_ids   = [r["id"] for r in old_tasks]
            task_names = [r["name"] for r in old_tasks]
            ph = ",".join(["?"] * len(task_ids))

            # 删除关联采集结果
            item_cur = conn.execute(
                f"DELETE FROM items WHERE task_id IN ({ph})", task_ids
            )

            # 删除执行记录
            exec_cur = conn.execute(
                f"DELETE FROM task_executions WHERE task_id IN ({ph})", task_ids
            )

            # 删除执行事件（任务与执行记录删除后事件失去归属，成为孤儿行）
            orphan_cur = conn.execute(
                f"DELETE FROM execution_events WHERE task_id IN ({ph})", task_ids
            )

            # 永久删除任务
            task_cur = conn.execute(
                f"DELETE FROM tasks WHERE id IN ({ph})", task_ids
            )

        logger.info(
            "[Cleanup] Removed %d expired tasks (%s), %d items, %d executions, "
            "%d events, %d aged events, %d empty threads",
            task_cur.rowcount,
            ", ".join(task_names[:5]) + ("..." if len(task_names) > 5 else ""),
            item_cur.rowcount,
            exec_cur.rowcount,
            orphan_cur.rowcount,
            aged_cur.rowcount,
            empty_cur.rowcount,
        )

    except Exception as e:
        logger.error("[Cleanup] Cleanup job failed: %s", e)
