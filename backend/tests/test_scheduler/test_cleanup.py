"""
tests/test_scheduler/test_cleanup.py
自动清理回归：过期任务关联数据与执行事件的保留窗口。

execution_events 此前没有任何删除路径——已删任务的孤儿事件与
超龄事件无界累积（唯一无界增长面）。清理必须：随过期任务一并
删除其事件；活跃任务的事件按保留窗口（90 天）滚动清理。
"""
import uuid
from datetime import datetime, timedelta, timezone

from app.core.database import get_db
from app.repositories.execution_event_repo import execution_event_repo
from app.repositories.item_repo import item_repo
from app.repositories.task_repo import task_repo
from app.scheduler.cleanup import cleanup_old_data


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _seed_task(*, deleted_days_ago: float | None = None) -> str:
    task_id = task_repo.insert({
        "name": f"清理 {uuid.uuid4().hex[:6]}",
        "source_url": "https://example.com/",
        "selector_list": "rss:",
        "selector_title": "t",
        "selector_link": "l",
        "cron_expression": "0 9 * * *",
    })["id"]
    if deleted_days_ago is not None:
        deleted_at = (datetime.now(timezone.utc) - timedelta(days=deleted_days_ago)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        with get_db() as conn:
            conn.execute("UPDATE tasks SET deleted_at = ? WHERE id = ?", (deleted_at, task_id))
    return task_id


def _seed_item(task_id: str) -> str:
    item_id = str(uuid.uuid4())
    item_repo.bulk_insert([{
        "id": item_id, "task_id": task_id,
        "title": f"条目 {item_id[:6]}", "url": f"https://example.com/{item_id}",
        "url_hash": f"cleanup-{item_id}", "summary": "s",
    }])
    return item_id


def _seed_event(task_id: str, *, age_days: float = 0) -> str:
    event = execution_event_repo.record(
        execution_id=str(uuid.uuid4()),
        task_id=task_id,
        event_type="start",
        message="seed",
        created_at=(datetime.now(timezone.utc) - timedelta(days=age_days)).strftime(
            "%Y-%m-%dT%H:%M:%S.%f"
        )[:-3] + "Z",
    )
    return event["id"]


def _event_count(task_id: str) -> int:
    with get_db() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM execution_events WHERE task_id = ?", (task_id,)
        ).fetchone()[0]


class TestExpiredTaskEvents:
    def test_expired_task_events_are_purged_with_the_task(self):
        """已删任务的孤儿事件随任务清理一并删除；活跃任务的事件保留。"""
        gone = _seed_task(deleted_days_ago=40)
        alive = _seed_task()
        _seed_item(gone)
        gone_event = _seed_event(gone)
        alive_event = _seed_event(alive)

        cleanup_old_data()

        assert _event_count(gone) == 0, "已删任务的事件必须一并清理"
        assert _event_count(alive) == 1, "活跃任务的事件不受影响"
        with get_db() as conn:
            left = conn.execute(
                "SELECT COUNT(*) FROM execution_events WHERE id IN (?, ?)",
                (gone_event, alive_event),
            ).fetchone()[0]
        assert left == 1


class TestEventRetentionWindow:
    def test_events_beyond_retention_window_are_purged(self):
        """活跃任务的超龄事件按保留窗口滚动清理，近期事件保留。"""
        task_id = _seed_task()
        old_event = _seed_event(task_id, age_days=120)
        fresh_event = _seed_event(task_id, age_days=1)

        cleanup_old_data()

        with get_db() as conn:
            ids = {
                r["id"] for r in conn.execute(
                    "SELECT id FROM execution_events WHERE task_id = ?", (task_id,)
                ).fetchall()
            }
        assert old_event not in ids, "超龄事件必须被滚动清理"
        assert fresh_event in ids, "保留窗口内的事件必须保留"


class TestThreadReconciliation:
    def test_dangling_mirror_does_not_block_reclamation(self):
        """成员已消失但 items.thread_id 仍指向该 Thread 时，回收不得因外键失败。"""
        from app.repositories.thread_repo import thread_repo

        task_id = _seed_task()
        item_id = _seed_item(task_id)
        thread_id = thread_repo.create("悬空镜像", item_id, "p")
        # 只摘成员，保留 items.thread_id 镜像（历史崩溃留下的中间态）
        with get_db() as conn:
            conn.execute(
                "DELETE FROM thread_items WHERE thread_id = ?", (thread_id,)
            )

        cleanup_old_data()

        with get_db() as conn:
            assert conn.execute(
                "SELECT 1 FROM threads WHERE id = ?", (thread_id,)
            ).fetchone() is None
            assert conn.execute(
                "SELECT thread_id FROM items WHERE id = ?", (item_id,)
            ).fetchone()[0] is None

    def test_expired_task_items_recompute_thread_and_purge_labels(self):
        """删除过期任务条目后，Thread 统计与标注/屏蔽数据必须同步。"""
        from app.repositories.thread_repo import thread_repo

        gone_task = _seed_task(deleted_days_ago=40)
        alive_task = _seed_task()
        gone_item = _seed_item(gone_task)
        alive_item = _seed_item(alive_task)
        thread_id = thread_repo.create("共同事件", gone_item, "来源甲")
        thread_repo.add_item(thread_id, alive_item, 1.0, "共同事件", "来源乙")

        with get_db() as conn:
            conn.execute(
                "INSERT INTO relevance_labels (id, item_id, label, sampled_score) "
                "VALUES (?, ?, 1, 0.5)",
                (str(uuid.uuid4()), gone_item),
            )
            conn.execute(
                "INSERT INTO user_negative_feedback (id, feedback_type, target_value) "
                "VALUES (?, 'not_interested', ?)",
                (str(uuid.uuid4()), gone_item),
            )

        cleanup_old_data()

        thread = thread_repo.get(thread_id)
        assert thread is not None
        assert thread["item_count"] == 1
        with get_db() as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM relevance_labels WHERE item_id = ?", (gone_item,)
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM user_negative_feedback WHERE target_value = ?",
                (gone_item,),
            ).fetchone()[0] == 0
