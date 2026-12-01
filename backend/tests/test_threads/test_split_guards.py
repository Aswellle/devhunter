"""
tests/test_threads/test_split_guards.py
拆分护栏：只接受源 Thread 的成员，重复 id 不虚增 item_count。

否则任意条目 id 都能被塞进新 Thread，并在重放时永久脱离真正归属的
Thread。
"""
import uuid

import pytest

from app.core.exceptions import BadRequestError
from app.repositories.item_repo import item_repo
from app.repositories.task_repo import task_repo
from app.repositories.thread_repo import thread_repo
from app.threads.split import thread_splitter


@pytest.fixture(autouse=True)
def _private_db(monkeypatch, tmp_path):
    from app.core import database as database_module
    from app.core.config import settings
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "split.db"))
    database_module.init_database()


def _task(name: str = "split") -> tuple[str, str]:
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
        "url": f"https://example.com/split/{token}",
        "url_hash": f"split-hash-{token}",
        "summary": "same story",
        "fetched_at": "2026-01-01T00:00:00Z",
    }])
    return item_repo.get(item_id)


def _thread(title: str, item_ids: list[str], platform: str) -> str:
    thread_id = thread_repo.create(title, item_ids[0], platform)
    for item_id in item_ids[1:]:
        thread_repo.add_item(thread_id, item_id, 1.0, title, platform)
    return thread_id


class TestSplitGuards:
    def test_split_rejects_items_outside_the_thread(self):
        task_id, name = _task()
        own_a = _item(task_id, "own a")
        own_b = _item(task_id, "own b")
        foreign = _item(task_id, "foreign")
        thread_id = _thread("source", [own_a["id"], own_b["id"]], name)
        _thread("other", [foreign["id"]], name)

        with pytest.raises(BadRequestError):
            thread_splitter.split(thread_id, [foreign["id"]])

    def test_split_deduplicates_item_ids(self):
        task_id, name = _task()
        items = [_item(task_id, f"story {i}") for i in range(3)]
        thread_id = _thread("source", [i["id"] for i in items], name)

        new_thread = thread_splitter.split(thread_id, [items[0]["id"], items[0]["id"]])
        assert new_thread is not None
        assert new_thread["item_count"] == 1
