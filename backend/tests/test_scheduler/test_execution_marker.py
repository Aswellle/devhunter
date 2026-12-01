"""
tests/test_scheduler/test_execution_marker.py
定时触发的执行占位与进程级故障统计。

回归点：定时路径在抓取前不写 task_executions，进程死亡后重启恢复
（只查 status='running'）看不到这次执行，consecutive_failures 也不会
增加，三连败自动停用永远无法触发。
"""
import uuid

import pytest

from app.core.database import get_db
from app.repositories.execution_repo import execution_repo
from app.repositories.task_repo import task_repo
from app.scheduler import jobs


def _task() -> str:
    return task_repo.insert({
        "name": f"占位 {uuid.uuid4().hex[:6]}",
        "source_url": "https://example.com/",
        "template_id": None,
        "selector_list": "div.item",
        "selector_title": "a.title",
        "selector_link": "a.title",
        "selector_summary": None,
        "selector_next_page": None,
        "keywords": [],
        "cron_expression": "0 9 * * *",
    })["id"]


def _latest_execution(task_id: str) -> dict | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM task_executions WHERE task_id = ? "
            "ORDER BY executed_at DESC LIMIT 1",
            (task_id,),
        ).fetchone()
    return dict(row) if row else None


class TestScheduledExecutionMarker:
    def test_scheduled_run_writes_running_marker_before_crawl(self, monkeypatch):
        task_id = _task()

        def _process_died(*args, **kwargs):
            raise SystemExit(1)

        monkeypatch.setattr("app.scheduler.jobs._run_task", _process_died)
        with pytest.raises(SystemExit):
            jobs.execute_task(task_id, _skip_lock=True)

        row = _latest_execution(task_id)
        assert row is not None
        assert row["status"] == "running"

    def test_recovery_marks_interrupted_and_counts_failure(self, monkeypatch):
        task_id = _task()

        def _process_died(*args, **kwargs):
            raise SystemExit(1)

        monkeypatch.setattr("app.scheduler.jobs._run_task", _process_died)
        with pytest.raises(SystemExit):
            jobs.execute_task(task_id, _skip_lock=True)

        row = _latest_execution(task_id)
        assert row["status"] == "running"

        assert execution_repo.recover_stale_executions() >= 1

        recovered = execution_repo.get(row["id"])
        assert recovered["status"] == "interrupted"
        task = task_repo.get(task_id)
        assert task["consecutive_failures"] == 1
