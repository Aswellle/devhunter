"""
tests/test_threads/test_merge_override_maintenance.py
合并删除源 Thread 前必须迁移/清理 thread_overrides。

target_thread_id 是无级联的外键，残留行会让 DELETE 抛
FOREIGN KEY constraint failed，合并与整轮定时聚合一起失败。
"""
import uuid

import pytest

from app.core.database import get_db
from app.repositories.item_repo import item_repo
from app.repositories.task_repo import task_repo
from app.repositories.thread_repo import thread_repo
from app.threads.merge import thread_merger


@pytest.fixture(autouse=True)
def _private_db(monkeypatch, tmp_path):
    from app.core import database as database_module
    from app.core.config import settings
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "curation.db"))
    database_module.init_database()


def _task(name: str = "curation") -> tuple[str, str]:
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
        "url": f"https://example.com/curation/{token}",
        "url_hash": f"curation-hash-{token}",
        "summary": "same story",
        "fetched_at": "2026-01-01T00:00:00Z",
    }])
    return item_repo.get(item_id)


def _thread(title: str, item_ids: list[str], platform: str) -> str:
    thread_id = thread_repo.create(title, item_ids[0], platform)
    for item_id in item_ids[1:]:
        thread_repo.add_item(thread_id, item_id, 1.0, title, platform)
    return thread_id


class TestMergeOverrideMaintenance:
    def test_merge_with_targeting_override_does_not_fail(self):
        task_id, name = _task()
        source_item = _item(task_id, "source story")
        target_item = _item(task_id, "target story")
        source = _thread("source", [source_item["id"]], name)
        target = _thread("target", [target_item["id"]], name)

        # 一行 reject_merge 把 source 记为 target_thread_id（unlink 的产物）
        thread_repo.record_override(
            target, "reject_merge", target_thread_id=source, reason="unlink",
        )

        merged = thread_merger.merge(source, target, "test")
        assert merged is not None
        assert merged["id"] == target
        with get_db() as conn:
            assert conn.execute(
                "SELECT 1 FROM threads WHERE id = ?", (source,),
            ).fetchone() is None
