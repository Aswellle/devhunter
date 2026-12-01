"""
tests/test_threads/test_consolidate_split_decision.py
定时增量合并必须尊重人工 split 决策。

否则拆出的单条 Thread 会在下一小时被自动合回去，用户纠正被无声撤销。
"""
import uuid

import pytest

from app.core.database import get_db
from app.repositories.item_repo import item_repo
from app.repositories.task_repo import task_repo
from app.repositories.thread_repo import thread_repo
from app.services.thread_service import thread_service


@pytest.fixture(autouse=True)
def _private_db(monkeypatch, tmp_path):
    from app.core import database as database_module
    from app.core.config import settings
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "consolidate_split.db"))
    database_module.init_database()


def _task(name: str = "consolidate") -> tuple[str, str]:
    actual = f"{name} {uuid.uuid4().hex[:6]}"
    task_id = task_repo.insert({
        "name": actual,
        "source_url": "https://example.com/",
        "template_id": None,
        "selector_list": "div.item",
        "selector_title": "a",
        "selector_link": "a",
        "selector_summary": None,
        "selector_next_page": None,
        "keywords": [],
        "cron_expression": "0 9 * * *",
    })["id"]
    return task_id, actual


def _item(task_id: str, title: str) -> dict:
    token = uuid.uuid4().hex[:8]
    item_id = str(uuid.uuid4())
    item_repo.bulk_insert([{
        "id": item_id,
        "task_id": task_id,
        "title": title,
        "url": f"https://example.com/consolidate/{token}",
        "url_hash": f"consolidate-hash-{token}",
        "summary": "same story",
        "fetched_at": "2026-01-01T00:00:00Z",
    }])
    return item_repo.get(item_id)


def _thread(title: str, item_ids: list[str], platform: str) -> str:
    thread_id = thread_repo.create(title, item_ids[0], platform)
    for item_id in item_ids[1:]:
        thread_repo.add_item(thread_id, item_id, 1.0, title, platform)
    return thread_id


class TestConsolidateHonorsSplitDecision:
    def test_split_out_single_item_is_not_merged_back(self):
        task_id, name = _task()
        token = uuid.uuid4().hex[:8]
        title = f"Same event report {token}"
        kept = _item(task_id, title)
        moved = _item(task_id, title)
        extra = _item(task_id, title)

        target = _thread("target", [kept["id"], extra["id"]], name)
        source = _thread("split", [moved["id"]], name)
        thread_repo.record_manual_decision(
            "split", [moved["id"]], {"kept_members": [kept["id"]]},
        )

        thread_service.consolidate_threads(window_hours=72)

        assert item_repo.get(moved["id"])["thread_id"] == source
        with get_db() as conn:
            assert conn.execute(
                "SELECT 1 FROM threads WHERE id = ?", (source,),
            ).fetchone() is not None
            assert conn.execute(
                "SELECT 1 FROM threads WHERE id = ?", (target,),
            ).fetchone() is not None
