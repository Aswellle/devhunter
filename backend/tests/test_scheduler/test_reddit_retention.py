"""
tests/test_scheduler/test_reddit_retention.py
Reddit TTL 清理回归（PROD-004 删除同步）。

清理必须：只删 reddit: 来源的超期条目；交互记录与 Thread 统计同步；
删除语句按块执行——SQLite 单条语句的变量数有上限（默认 32766），
首次面对大积压时整批 IN(...) 会抛 "too many SQL variables" 并在
事务回滚后日复一日卡死，TTL 承诺永久失效。
"""
import uuid
from datetime import datetime, timedelta, timezone

from app.core.database import get_db
from app.repositories.item_repo import item_repo
from app.repositories.task_repo import task_repo
from app.scheduler import reddit_retention


def _task(selector: str, source_url: str) -> str:
    return task_repo.insert({
        "name": f"清理 {uuid.uuid4().hex[:6]}",
        "source_url": source_url,
        "selector_list": selector,
        "selector_title": "h2",
        "selector_link": "a",
        "cron_expression": "0 9 * * *",
    })["id"]


def _seed(task_id: str, *, age_days: float) -> str:
    item_id = str(uuid.uuid4())
    old = (datetime.now(timezone.utc) - timedelta(days=age_days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    item_repo.bulk_insert([{
        "id": item_id, "task_id": task_id,
        "title": f"旧帖 {item_id[:6]}",
        "url": f"https://www.reddit.com/r/test/comments/{item_id[:8]}",
        "url_hash": f"reddit-{item_id}",
        "summary": "s",
        "published_at": old,
    }])
    return item_id


def _interaction(item_id: str) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO user_interactions (id, item_id, interaction_type, created_at)"
            " VALUES (?, ?, 'view', '2026-01-01T00:00:00Z')",
            (f"ia-{item_id}", item_id),
        )


class TestPurgeScope:
    def test_purges_only_expired_reddit_items(self):
        reddit = _task("reddit:test", "https://www.reddit.com/r/test/")
        other = _task("rss:", "https://example.com/feed")
        old_r = _seed(reddit, age_days=60)
        fresh_r = _seed(reddit, age_days=1)
        old_other = _seed(other, age_days=60)
        _interaction(old_r)

        deleted = reddit_retention.purge_expired_reddit_items()

        assert deleted == 1
        assert item_repo.get(old_r) is None
        assert item_repo.get(fresh_r) is not None, "未超期的 Reddit 条目保留"
        assert item_repo.get(old_other) is not None, "非 Reddit 来源不清理"
        with get_db() as conn:
            left = conn.execute(
                "SELECT COUNT(*) FROM user_interactions WHERE item_id = ?",
                (old_r,),
            ).fetchone()[0]
        assert left == 0, "被清理条目的交互记录同步删除"


class TestChunkedDeletes:
    def test_large_backlog_deletes_in_chunks(self, monkeypatch):
        """超过单语句变量上限的积压必须分块删除——整批 IN(...) 会在
        首个大积压日抛错并永久卡死（job 吞错后次日同样失败）。"""
        monkeypatch.setattr(reddit_retention, "_DELETE_CHUNK", 2)
        reddit = _task("reddit:test", "https://www.reddit.com/r/test/")
        ids = [_seed(reddit, age_days=60) for _ in range(5)]
        for item_id in ids:
            _interaction(item_id)

        deleted = reddit_retention.purge_expired_reddit_items()

        assert deleted == 5
        for item_id in ids:
            assert item_repo.get(item_id) is None
            with get_db() as conn:
                left = conn.execute(
                    "SELECT COUNT(*) FROM user_interactions WHERE item_id = ?",
                    (item_id,),
                ).fetchone()[0]
            assert left == 0
