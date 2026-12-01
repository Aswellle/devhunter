

class TestFinalizeTransitionGuard:
    def test_finalize_cannot_overwrite_a_committed_result(self):
        """失败路径不得把已提交的 success 改写成 failure（会污染自动停用计数）。"""
        import uuid

        from app.repositories.execution_repo import execution_repo

        from app.repositories.task_repo import task_repo

        task_id = task_repo.insert({
            "name": f"finalize {uuid.uuid4().hex[:6]}",
            "source_url": "https://example.com/",
            "selector_list": "rss:",
            "selector_title": "t",
            "selector_link": "l",
            "cron_expression": "0 9 * * *",
        })["id"]
        exec_id = str(uuid.uuid4())
        execution_repo.create_running(exec_id, task_id, "2026-01-01T00:00:00Z")
        execution_repo.finalize(exec_id, {"status": "success", "items_new": 3})
        execution_repo.finalize(exec_id, {"status": "failure", "error_message": "late"})

        row = execution_repo.get(exec_id)
        assert row["status"] == "success"
        assert row["items_new"] == 3
