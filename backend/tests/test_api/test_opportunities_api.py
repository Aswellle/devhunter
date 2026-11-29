"""
tests/test_api/test_opportunities_api.py
机会板回归（PROD-005）。

验收：可关联 Item 或 Thread；状态流转有审计记录；笔记/标签/提醒可写；
任何操作都能回到原始证据。
"""
import uuid
from typing import get_args

from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.security import create_access_token
from app.main import app
from app.repositories.item_repo import item_repo
from app.repositories.task_repo import task_repo
from app.repositories.thread_repo import thread_repo

client = TestClient(app)


def _auth():
    return {"Authorization": f"Bearer {create_access_token({'sub': 'admin'})}"}


def _item() -> str:
    task_id = task_repo.insert({
        "name": f"机会源 {uuid.uuid4().hex[:6]}",
        "source_url": "https://example.com/",
        "selector_list": "div",
        "selector_title": "h2",
        "selector_link": "a",
        "cron_expression": "0 9 * * *",
    })["id"]
    item_id = str(uuid.uuid4())
    item_repo.bulk_insert([{
        "id": item_id, "task_id": task_id,
        "title": "Pain point: no CLI for X",
        "url": f"https://example.com/opp/{item_id}",
        "url_hash": f"opp-{item_id}", "summary": "users complain",
    }])
    return item_id


def _thread() -> str:
    item_id = _item()
    thread_id = thread_repo.create("Cross-platform event", item_id, "HN")
    return thread_id


class TestCreateFromOrigin:
    def test_create_from_item_returns_evidence(self):
        item_id = _item()
        resp = client.post("/api/opportunities", json={
            "origin_type": "item", "origin_id": item_id,
            "opportunity_type": "user_problem", "priority": "high",
        }, headers=_auth())
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["origin_type"] == "item"
        assert body["status"] == "inbox"
        assert body["evidence"]["type"] == "item"
        assert body["evidence"]["url"].startswith("https://example.com/opp/")
        assert body["title"], "未给标题时应继承证据标题"

    def test_create_from_thread(self):
        thread_id = _thread()
        resp = client.post("/api/opportunities", json={
            "origin_type": "thread", "origin_id": thread_id,
            "opportunity_type": "trend",
        }, headers=_auth())
        assert resp.status_code == 201
        body = resp.json()
        assert body["evidence"]["type"] == "thread"
        assert body["evidence"]["id"] == thread_id

    def test_unknown_origin_is_rejected(self):
        resp = client.post("/api/opportunities", json={
            "origin_type": "item", "origin_id": "missing-id",
        }, headers=_auth())
        assert resp.status_code == 400


class TestAuditTrail:
    def test_status_transition_writes_audit_event(self):
        item_id = _item()
        opp = client.post("/api/opportunities", json={
            "origin_type": "item", "origin_id": item_id,
        }, headers=_auth()).json()

        resp = client.patch(f"/api/opportunities/{opp['id']}",
                            json={"status": "investigating"}, headers=_auth())
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "investigating"

        events = body["events"]
        status_events = [e for e in events if e["event_type"] == "status_change"]
        assert status_events, "状态流转必须有审计记录"
        evt = status_events[-1]
        assert evt["from_value"] == "inbox"
        assert evt["to_value"] == "investigating"

    def test_notes_tags_remind_are_recorded(self):
        item_id = _item()
        opp = client.post("/api/opportunities", json={
            "origin_type": "item", "origin_id": item_id,
        }, headers=_auth()).json()

        body = client.patch(f"/api/opportunities/{opp['id']}", json={
            "notes": "validate with 5 users",
            "tags": ["cli", "devtools"],
            "remind_at": "2026-12-01T09:00:00Z",
        }, headers=_auth()).json()

        assert body["notes"] == "validate with 5 users"
        assert body["tags"] == ["cli", "devtools"]
        assert body["remind_at"] == "2026-12-01T09:00:00Z"
        kinds = {e["event_type"] for e in body["events"]}
        assert {"note", "tags", "remind"} <= kinds

    def test_priority_change_audited(self):
        item_id = _item()
        opp = client.post("/api/opportunities", json={
            "origin_type": "item", "origin_id": item_id,
        }, headers=_auth()).json()
        body = client.patch(f"/api/opportunities/{opp['id']}",
                            json={"priority": "high"}, headers=_auth()).json()
        evt = [e for e in body["events"] if e["event_type"] == "priority_change"][-1]
        assert (evt["from_value"], evt["to_value"]) == ("normal", "high")


class TestListing:
    def test_list_filters_by_status(self):
        item_id = _item()
        opp = client.post("/api/opportunities", json={
            "origin_type": "item", "origin_id": item_id, "status": "planned",
        }, headers=_auth()).json()

        planned = client.get("/api/opportunities?status=planned", headers=_auth()).json()
        assert any(o["id"] == opp["id"] for o in planned)
        inbox = client.get("/api/opportunities?status=inbox", headers=_auth()).json()
        assert not any(o["id"] == opp["id"] for o in inbox)

    def test_list_includes_evidence(self):
        item_id = _item()
        client.post("/api/opportunities", json={
            "origin_type": "item", "origin_id": item_id,
        }, headers=_auth())
        rows = client.get("/api/opportunities", headers=_auth()).json()
        row = next(o for o in rows if o["origin_id"] == item_id)
        assert row["evidence"]["id"] == item_id

    def test_list_rows_carry_audit_events_like_detail(self):
        """列表行必须带 events 审计数组——前端列表页直接读
        opp.events.length，缺字段会让机会板在首条机会创建后崩掉。"""
        item_id = _item()
        opp = client.post("/api/opportunities", json={
            "origin_type": "item", "origin_id": item_id,
        }, headers=_auth()).json()

        rows = client.get("/api/opportunities", headers=_auth()).json()
        row = next(o for o in rows if o["id"] == opp["id"])
        assert isinstance(row["events"], list) and len(row["events"]) >= 1
        assert row["events"][0]["opportunity_id"] == opp["id"]


class TestMissingEvidence:
    def test_detail_and_update_survive_missing_evidence(self):
        """证据行被 TTL/删除清掉后，详情与更新必须可用（降级
        evidence_missing），而不是 400——否则机会永远无法关闭；
        且状态变更的审计事件必须照常落库。"""
        item_id = _item()
        opp = client.post("/api/opportunities", json={
            "origin_type": "item", "origin_id": item_id,
        }, headers=_auth()).json()

        with get_db() as conn:
            conn.execute("DELETE FROM items WHERE id = ?", (item_id,))

        detail = client.get(f"/api/opportunities/{opp['id']}", headers=_auth())
        assert detail.status_code == 200
        body = detail.json()
        assert body["evidence"] is None
        assert body.get("evidence_missing") is True

        updated = client.patch(f"/api/opportunities/{opp['id']}", json={
            "status": "investigating",
        }, headers=_auth())
        assert updated.status_code == 200
        assert updated.json()["status"] == "investigating"
        assert updated.json().get("evidence_missing") is True

        events = client.get(f"/api/opportunities/{opp['id']}",
                            headers=_auth()).json()["events"]
        assert any(e["event_type"] == "status_change" for e in events)


class TestDelete:
    def test_delete_opportunity(self):
        item_id = _item()
        opp = client.post("/api/opportunities", json={
            "origin_type": "item", "origin_id": item_id,
        }, headers=_auth()).json()
        assert client.delete(f"/api/opportunities/{opp['id']}",
                             headers=_auth()).status_code == 204
        assert client.get(f"/api/opportunities/{opp['id']}",
                          headers=_auth()).status_code == 404


class TestResponseShapeContract:
    """结构性加固（架构评审）：列表与详情端点必须同形，且由 FastAPI
    response_model 机械强制——之前 list() 与 get() 形状漂移（list 缺
    events）只靠 review 文化兜底，首条机会创建后前端列表页即崩。"""

    def test_list_and_detail_have_identical_keys(self):
        item_id = _item()
        opp = client.post("/api/opportunities", json={
            "origin_type": "item", "origin_id": item_id,
        }, headers=_auth()).json()

        detail = client.get(f"/api/opportunities/{opp['id']}",
                            headers=_auth()).json()
        rows = client.get("/api/opportunities", headers=_auth()).json()
        row = next(o for o in rows if o["id"] == opp["id"])
        assert set(row.keys()) == set(detail.keys()), (
            "列表行与详情响应必须字段一致——前端对两者按同一类型消费"
        )

    def test_endpoints_declare_enforcing_response_models(self):
        """机会板两个 GET 端点必须声明 response_model，且列表/详情共用
        同一模型——形状漂移在请求时即被 Pydantic 校验拦下（500 而非
        静默缺字段）。"""
        from app.api.opportunities import router as opp_router

        models = {}
        for route in opp_router.routes:
            if route.methods and "GET" in route.methods:
                name = getattr(route, "name", "")
                models[name] = route.response_model
        assert models.get("list_opportunities") is not None, \
            "列表端点必须声明 response_model"
        assert models.get("get_opportunity") is not None, \
            "详情端点必须声明 response_model"
        detail_model = models["get_opportunity"]
        list_item_model = get_args(models["list_opportunities"])[0]
        assert list_item_model is detail_model, \
            "列表与详情必须共用同一响应模型（同形由类型定义锁定）"
        list_item_fields = detail_model.model_fields
        for key in ("evidence", "evidence_missing", "events", "tags"):
            assert key in list_item_fields, f"响应模型缺前端消费的 {key}"
        evidence_annotation = list_item_fields["evidence"].annotation
        evidence_model = next(
            arg for arg in get_args(evidence_annotation)
            if hasattr(arg, "model_fields")
        )
        evidence_fields = evidence_model.model_fields
        for key in ("type", "id", "title", "url"):
            assert key in evidence_fields, f"证据模型缺前端消费的 {key}"
