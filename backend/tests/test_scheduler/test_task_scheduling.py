"""
tests/test_scheduler/test_task_scheduling.py
草稿任务不得注册调度 Job；暂停任务的 cron 编辑不得把 Job 恢复成运行态。
"""
import uuid

import pytest

from app.services.task_service import task_service


class _FakeScheduler:
    def __init__(self):
        self.calls: list[tuple] = []

    def add_job(self, task_id, cron):
        self.calls.append(("add", task_id, cron))

    def pause_job(self, task_id):
        self.calls.append(("pause", task_id))

    def resume_job(self, task_id):
        self.calls.append(("resume", task_id))

    def reschedule_job(self, task_id, cron):
        self.calls.append(("reschedule", task_id, cron))

    def remove_job(self, task_id):
        self.calls.append(("remove", task_id))

    def reconcile(self):
        self.calls.append(("reconcile",))


@pytest.fixture
def fake_scheduler(monkeypatch):
    fake = _FakeScheduler()
    monkeypatch.setattr("app.services.task_service.scheduler_manager", fake)
    # 共享测试库累积的任务可能已达全局上限，本文件只验证调度注册语义
    monkeypatch.setattr("app.services.task_service.MAX_TASKS_LIMIT", 10**6)
    return fake


def _payload(status: str, cron: str = "0 9 * * *") -> dict:
    return {
        "name": f"调度 {uuid.uuid4().hex[:6]}",
        "source_url": "https://example.com/",
        "selector_list": "rss:",
        "selector_title": "rss:title",
        "selector_link": "rss:link",
        "cron_expression": cron,
        "status": status,
    }


class TestDraftScheduling:
    def test_paused_task_is_not_registered(self, fake_scheduler):
        task_service.create(_payload("paused"))
        assert not [c for c in fake_scheduler.calls if c[0] == "add"]

    def test_active_task_is_registered(self, fake_scheduler):
        task_service.create(_payload("active"))
        assert [c for c in fake_scheduler.calls if c[0] == "add"]

    def test_cron_edit_on_paused_task_does_not_reschedule(self, fake_scheduler):
        created = task_service.create(_payload("paused"))
        task_service.update(created["id"], {"cron_expression": "0 10 * * *"})
        assert not [c for c in fake_scheduler.calls if c[0] == "reschedule"]
