"""
tests/test_services/test_opportunity_service.py
机会板审计与字段更新必须同事务：任一写入失败整体回滚。
"""
import uuid

import pytest

from app.core.database import get_db
from app.repositories.item_repo import item_repo
from app.repositories.opportunity_repo import opportunity_repo
from app.repositories.task_repo import task_repo
from app.services.opportunity_service import opportunity_service


@pytest.fixture(autouse=True)
def _private_db(monkeypatch, tmp_path):
    from app.core import database as database_module
    from app.core.config import settings
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "opportunity.db"))
    database_module.init_database()


def _opportunity() -> str:
    task_id = task_repo.insert({
        "name": f"机会 {uuid.uuid4().hex[:6]}",
        "source_url": "https://example.com/",
        "template_id": None,
        "selector_list": "rss:",
        "selector_title": "t",
        "selector_link": "l",
        "cron_expression": "0 9 * * *",
    })["id"]
    item_id = str(uuid.uuid4())
    item_repo.bulk_insert([{
        "id": item_id,
        "task_id": task_id,
        "title": "机会证据",
        "url": f"https://example.com/{item_id}",
        "url_hash": f"opp-{item_id}",
        "summary": "s",
    }])
    created = opportunity_service.create({
        "origin_type": "item",
        "origin_id": item_id,
        "title": "跟进这个需求",
    })
    return created["id"]


class TestOpportunityUpdateTransaction:
    def test_audit_rolls_back_when_field_write_fails(self, monkeypatch):
        opp_id = _opportunity()
        real_update = opportunity_repo.update

        def flaky(opp, data, event_type=None, **kwargs):
            if event_type is None:
                raise RuntimeError("field write failed")
            return real_update(opp, data, event_type=event_type, **kwargs)

        monkeypatch.setattr(opportunity_repo, "update", flaky)
        with pytest.raises(RuntimeError):
            opportunity_service.update(opp_id, {"status": "investigating"})

        fresh = opportunity_service.get(opp_id)
        assert fresh["status"] != "investigating"
        assert not any(
            e["event_type"] == "status_change" for e in fresh["events"]
        ), "字段更新失败时审计事件不得残留"

    def test_update_writes_event_and_field_together(self):
        opp_id = _opportunity()
        updated = opportunity_service.update(opp_id, {"status": "investigating"})
        assert updated["status"] == "investigating"
        kinds = [e["event_type"] for e in updated["events"]]
        assert "status_change" in kinds
        with get_db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM opportunity_events "
                "WHERE opportunity_id = ? AND event_type = 'status_change'",
                (opp_id,),
            ).fetchone()[0]
        assert count == 1
