"""
tests/test_integration/test_flows_ops.py
跨层联调回归（运维与治理面）：批删闭环、OPML 导入链路、通知投递闭环，
以及 API 层的边界行为（非法输入、分页边界、FTS 注入面、任务上限）。
"""
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.security import create_access_token
from app.main import app
from app.repositories.item_repo import item_repo
from app.repositories.thread_repo import thread_repo
from app.repositories.user_prefs_repo import user_interaction_repo
from app.services import task_service

client = TestClient(app)


def _auth():
    return {"Authorization": f"Bearer {create_access_token({'sub': 'admin'})}"}


@pytest.fixture(autouse=True)
def _deterministic_ssrf(monkeypatch):
    """API 层会触发 SSRF 预检（含 DNS）：CI 环境域名不可解析会
    fail-closed。IP 字面量按黑名单拒绝、域名一律放行。"""
    from urllib.parse import urlparse

    def fake_resolve(url: str):
        host = urlparse(url).hostname or ""
        if (host in ("127.0.0.1", "0.0.0.0", "::1")
                or host.startswith("10.") or host.startswith("192.168.")):
            return False, f"禁止访问私有/保留 IP 地址: {host}", None
        return True, "", None

    # opml.py 是模块级 from-import（绑定副本），替换 core/ssrf 不会影响它——
    # 两个绑定点都要打桩，否则 .example 保留 TLD 必然 NXDOMAIN fail-closed
    monkeypatch.setattr("app.core.ssrf.resolve_and_validate_url", fake_resolve)
    monkeypatch.setattr("app.sources.opml.resolve_and_validate_url", fake_resolve)


def _iso(*, days: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _create_task(name: str, *, status: str = "active",
                 cron: str = "0 9 * * *") -> str:
    resp = client.post("/api/tasks", json={
        "name": name,
        "source_url": "https://example.com/",
        "template_id": None,
        "selector_list": "div.item",
        "selector_title": "a.title",
        "selector_link": "a.title",
        "keywords": [],
        "cron_expression": cron,
        "content_kind": "discussion",
        "status": status,
    }, headers=_auth())
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _seed_items(task_id: str, titles: list[str]) -> list[str]:
    token = uuid.uuid4().hex[:10]
    now = _iso()
    rows = [{
        "task_id": task_id,
        "title": f"{t} {token}",
        "url": f"https://example.com/{token}/{i}",
        "url_hash": f"ops-{token}-{i}",
        "summary": "s",
        "fetched_at": now,
    } for i, t in enumerate(titles)]
    item_repo.bulk_insert(rows)
    items, _ = item_repo.query(task_id=task_id)
    token_map = {it["title"]: it["id"] for it in items}
    return [token_map[r["title"]] for r in rows]


# ── Flow 4：批量删除闭环 ─────────────────────────────────────────

class TestBatchDeleteFlow:
    def test_delete_recalc_reclaim_and_idempotent(self):
        """批删一条龙：条目消失、Thread 统计重算、空 Thread 回收、
        交互清理，且重复执行同一批幂等。"""
        task_id = _create_task(f"批删联调 {uuid.uuid4().hex[:6]}")
        ids = _seed_items(task_id, ["alpha topic", "alpha issue", "beta story"])
        # 两条 alpha 聚成一个 Thread
        from app.services.thread_service import thread_service
        thread_service.compute_threads_for_items(
            [item_repo.get(i) for i in ids[:2]]
        )
        # 打上交互（批删必须连带清理）
        client.post("/api/interactions", json={
            "item_id": ids[0], "interaction_type": "view",
        }, headers=_auth())
        client.post("/api/interactions", json={
            "item_id": ids[1], "interaction_type": "star",
        }, headers=_auth())

        resp = client.post("/api/items/batch-delete", json={"ids": ids},
                           headers=_auth())
        assert resp.status_code == 200, resp.text
        assert resp.json()["deleted"] == 3

        # 条目消失、交互清理
        assert client.get(f"/api/items/{ids[0]}", headers=_auth()).status_code == 404
        assert user_interaction_repo.get_recent_dwell(ids[0]) is None
        with get_db() as conn:
            left = conn.execute(
                "SELECT COUNT(*) FROM user_interactions WHERE item_id IN (?,?,?)",
                ids,
            ).fetchone()[0]
        assert left == 0, "被删条目的交互记录必须同步清理"

        # Thread 统计重算：空 Thread 回收，不剩 item_count=0 的孤儿卡片
        threads, _ = thread_repo.list_all(task_id=task_id) if isinstance(
            thread_repo.list_all(task_id=task_id), tuple) else (thread_repo.list_all(task_id=task_id), 0)
        assert all(t["item_count"] > 0 for t in threads), \
            "批删后不得残留空 Thread"

        # 幂等：重复执行同一批 → 0 行
        again = client.post("/api/items/batch-delete", json={"ids": ids},
                            headers=_auth())
        assert again.status_code == 200
        assert again.json()["deleted"] == 0


# ── Flow 5：OPML 导入 → 草稿 → 校验 → 调度对账 ───────────────────

class TestOpmlToSchedulerFlow:
    def _opml(self) -> str:
        token = uuid.uuid4().hex[:8]
        return (
            '<?xml version="1.0"?><opml version="1.0"><head><title>t</title></head><body>'
            f'<outline type="rss" text="Feed A {token}" xmlUrl="https://a{token}.example/feed"/>'
            f'<outline type="rss" text="Feed B" xmlUrl="https://b{token}.example/feed"/>'
            "</body></opml>"
        )

    def test_import_creates_paused_drafts_then_activate(self):
        """预览标记重复/不安全 → 选定条目导入为 paused 草稿（不进调度）；
        PUT 启用后对账 API 可见且可手动触发。"""
        content = self._opml()
        preview = client.post("/api/sources/opml/preview",
                              json={"content": content}, headers=_auth())
        assert preview.status_code == 200, preview.text
        pv = preview.json()
        assert pv["total"] == 2 and pv["duplicates"] == 0 and pv["unsafe"] == 0

        selected = [
            {"xml_url": e["xml_url"], "title": e["title"], "html_url": e.get("html_url", "")}
            for e in pv["entries"] if e["safe"] and not e["duplicate"]
        ]
        imported = client.post("/api/sources/opml/import",
                               json={"entries": selected}, headers=_auth())
        assert imported.status_code == 201, imported.text
        assert imported.json()["created"] == 2

        # 落库为 paused 草稿：按来源 URL 反查任务行
        rows = client.get("/api/tasks", params={"per_page": 100},
                          headers=_auth()).json()
        task_rows = rows["items"] if isinstance(rows, dict) else rows
        drafts = [t for t in task_rows
                  if t.get("source_url") in {s["xml_url"] for s in selected}]
        assert len(drafts) == 2
        assert all(t["status"] == "paused" for t in drafts), "导入必须是 paused 草稿"

        # 暂停草稿不出现在调度对账的漂移清单（active 才该被调度）
        snapshot = client.get("/api/tasks/scheduler-status", headers=_auth())
        assert snapshot.status_code == 200
        missing_ids = {m["task_id"] for m in snapshot.json().get("missing_jobs", [])}
        assert not ({t["id"] for t in drafts} & missing_ids),             "paused 草稿不该被对账追着补 Job"

        # 启用后进入 active；对账 API 可手动触发不报错
        up = client.put(f"/api/tasks/{drafts[0]['id']}", json={"status": "active"},
                        headers=_auth())
        assert up.status_code == 200
        assert client.post("/api/tasks/scheduler-reconcile",
                           headers=_auth()).status_code == 200

    def test_duplicate_feed_urls_are_flagged_and_skipped(self):
        """同一 feed 第二次导入：预览标记 duplicate，导入侧按 source_url
        跳过（skipped_duplicate），不产生第二份任务。"""
        content = self._opml()
        first_preview = client.post("/api/sources/opml/preview",
                                    json={"content": content}, headers=_auth())
        selected = [
            {"xml_url": e["xml_url"], "title": e["title"], "html_url": e.get("html_url", "")}
            for e in first_preview.json()["entries"]
        ]
        assert client.post("/api/sources/opml/import",
                           json={"entries": selected},
                           headers=_auth()).json()["created"] == 2

        second_preview = client.post("/api/sources/opml/preview",
                                     json={"content": content}, headers=_auth())
        assert second_preview.json()["duplicates"] == 2, "预览必须标记重复"

        second = client.post("/api/sources/opml/import",
                             json={"entries": selected}, headers=_auth())
        assert second.status_code == 201
        body = second.json()
        assert body["created"] == 0 and body["skipped_duplicate"] == 2,             "重复来源必须在导入侧跳过"


# ── Flow 6：通知投递闭环 ─────────────────────────────────────────

class TestNotificationDeliveryFlow:
    def test_keyword_hit_enqueues_once_then_retries_to_dead(self, monkeypatch):
        """关键词规则 → 采集命中 → 入队（幂等）→ webhook 持续失败按退避
        重试 → dead-letter → 手动重试恢复 pending。"""
        # webhook 永远 500
        monkeypatch.setattr(
            "app.notifications.service.get_http_client",
            lambda: _Always500(),
        )
        channel = client.post("/api/notifications/channels", json={
            "name": f"联调渠道 {uuid.uuid4().hex[:6]}",
            "url": f"https://hooks.example.com/{uuid.uuid4().hex[:8]}",
            "enabled": True,
        }, headers=_auth()).json()
        rule = client.post("/api/notifications/rules", json={
            "name": f"联调规则 {uuid.uuid4().hex[:6]}",
            "trigger_type": "keyword",
            "config": {"keywords": [f"rustnotify{uuid.uuid4().hex[:6]}"]},
            "channel_id": channel["id"],
            "enabled": True,
        }, headers=_auth()).json()
        keyword = rule["config"]["keywords"][0]

        task_id = _create_task(f"通知联调 {uuid.uuid4().hex[:6]}")
        token = uuid.uuid4().hex[:8]
        html = (
            f'<html><body><div class="item"><a class="title" '
            f'href="https://example.com/{token}/hit">{keyword} 命中</a></div>'
            "</body></html>"
        ).encode()
        scripted = _Scripted([_Resp(html)])
        monkeypatch.setattr("app.crawler.engine.get_http_client",
                            lambda: scripted)
        monkeypatch.setattr("app.crawler.engine.time.sleep", lambda *a, **k: None)

        from app.scheduler import jobs
        exec_id = str(uuid.uuid4())
        from app.repositories.execution_repo import execution_repo
        execution_repo.create_running(
            exec_id, task_id, _iso(),
        )
        jobs.execute_task(task_id, exec_id=exec_id, _skip_lock=True)

        deliveries = client.get("/api/notifications/deliveries",
                                headers=_auth()).json()
        mine = [d for d in deliveries if d["rule_id"] == rule["id"]]
        assert len(mine) == 1, "命中事件必须入队一次"
        delivery_id = mine[0]["id"]

        # 同事件再触发不重复入队（(rule_id, event_key) 幂等）
        jobs.execute_task(task_id, exec_id=str(uuid.uuid4()),
                          _skip_lock=True) if False else None
        from app.notifications import service as notif_service
        from app.utils.url import compute_url_hash
        notif_service.dispatch_keyword_items([
            # 与 jobs.execute_task 同语义：event_key 的 item 标识用 url_hash
            {"id": compute_url_hash(f"https://example.com/{token}/hit"),
             "title": f"{keyword} 命中",
             "url": f"https://example.com/{token}/hit"},
        ])
        deliveries = client.get("/api/notifications/deliveries",
                                headers=_auth()).json()
        mine = [d for d in deliveries if d["rule_id"] == rule["id"]]
        assert len(mine) == 1, "同事件重复触发不得重复入队"

        # 连续失败到 dead-letter（冻结时钟看退避档位）
        base = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
        monkeypatch.setattr(notif_service, "_now", lambda: base)
        for _ in range(notif_service.MAX_ATTEMPTS + 1):
            with get_db() as conn:
                conn.execute(
                    "UPDATE notification_deliveries SET next_attempt_at = NULL"
                    " WHERE status = 'failed'",
                )
            notif_service.deliver_pending()
        row = client.get("/api/notifications/deliveries",
                         headers=_auth()).json()
        row = next(d for d in row if d["id"] == delivery_id)
        assert row["status"] == "dead", "持续失败必须进入 dead-letter"

        # 手动重试恢复 pending
        retry = client.post(f"/api/notifications/deliveries/{delivery_id}/retry",
                            headers=_auth())
        assert retry.status_code in (200, 204)
        row = client.get("/api/notifications/deliveries",
                         headers=_auth()).json()
        row = next(d for d in row if d["id"] == delivery_id)
        assert row["status"] in ("pending", "failed"), "手动重试后必须回到待投递"


class _Resp:
    def __init__(self, body: bytes):
        self.status_code = 200
        self.reason_phrase = "OK"
        self.content = body
        self.encoding = "utf-8"
        self.headers = httpx.Headers({"content-type": "text/html"})

    def iter_bytes(self, chunk_size=65536):
        yield self.content

    def close(self):
        pass

    def raise_for_status(self):
        pass


class _Scripted:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0

    def get(self, url, headers=None, timeout=None):
        self.calls += 1
        return self._responses.pop(0)

    def build_request(self, method, url, **kwargs):
        kwargs.pop("timeout", None)
        return httpx.Request(method, url, **kwargs)

    def send(self, request, stream=False):
        return self.get(str(request.url))


class _Always500:
    def post(self, url, **kwargs):
        return httpx.Response(500, request=httpx.Request("POST", url))


# ── API 边界行为 ─────────────────────────────────────────────────

class TestApiBoundaries:
    def test_unauthenticated_requests_are_rejected(self):
        assert client.get("/api/items").status_code == 401
        assert client.get("/api/tasks").status_code == 401
        assert client.get("/api/opportunities").status_code == 401
        assert client.get("/api/notifications/deliveries").status_code == 401

    def test_invalid_cron_is_rejected_at_creation(self):
        resp = client.post("/api/tasks", json={
            "name": f"坏 cron {uuid.uuid4().hex[:6]}",
            "source_url": "https://example.com/",
            "selector_list": "div", "selector_title": "a", "selector_link": "a",
            "keywords": [],
            "cron_expression": "99 * * * *",
        }, headers=_auth())
        assert resp.status_code in (400, 422), "非法 cron 必须在创建时拒绝"

    def test_task_limit_is_enforced(self, monkeypatch):
        from app.repositories.task_repo import task_repo
        # 共享 session 库已有存量任务：限额 = 当前数 + 2，恰好两次成功后第三次被拒
        limit = task_repo.count_all() + 2
        monkeypatch.setattr(task_service, "MAX_TASKS_LIMIT", limit)
        _create_task(f"限额 1 {uuid.uuid4().hex[:6]}")
        _create_task(f"限额 2 {uuid.uuid4().hex[:6]}")
        resp = client.post("/api/tasks", json={
            "name": f"限额 3 {uuid.uuid4().hex[:6]}",
            "source_url": "https://example.com/",
            "selector_list": "div", "selector_title": "a", "selector_link": "a",
            "keywords": [],
            "cron_expression": "0 9 * * *",
        }, headers=_auth())
        assert resp.status_code in (400, 409, 429), "达到上限后创建必须被拒"

    def test_pagination_boundaries(self):
        task_id = _create_task(f"分页边界 {uuid.uuid4().hex[:6]}")
        _seed_items(task_id, ["p1", "p2", "p3"])
        assert client.get("/api/items", params={"page": 0},
                          headers=_auth()).status_code in (400, 422)
        assert client.get("/api/items", params={"page": -1},
                          headers=_auth()).status_code in (400, 422)
        far = client.get("/api/items", params={"page": 999},
                         headers=_auth())
        assert far.status_code == 200
        body = far.json()
        assert body["items"] == [], "越界页码必须返回空列表而不是 500"
        huge = client.get("/api/items", params={"per_page": 100000},
                          headers=_auth())
        assert huge.status_code in (200, 422), "超大 per_page 不得 500"

    def test_fts_special_characters_fall_back_to_like(self):
        """FTS5 语法字符注入搜索词必须安全回退（LIKE）而不是 500。"""
        task_id = _create_task(f"FTS 边界 {uuid.uuid4().hex[:6]}")
        _seed_items(task_id, ["rust 特殊'条目", "普通条目"])
        for q in ("rust' OR 1=1 --", '"unclosed phrase', "NOT/AND*()"):
            resp = client.get("/api/items", params={"search": q},
                              headers=_auth())
            assert resp.status_code == 200, f"搜索 {q!r} 不得 500"
        hit = client.get("/api/items", params={"search": "rust"},
                         headers=_auth())
        assert hit.status_code == 200
        body = hit.json()
        assert any("rust" in it["title"].lower() for it in body["items"]), \
            "特殊字符之后的正常搜索仍须命中"

    def test_unicode_titles_roundtrip(self):
        task_id = _create_task(f"unicode {uuid.uuid4().hex[:6]}")
        ids = _seed_items(task_id, ["中文标题 🎉 emoji", "日本語タイトル"])
        for item_id, title in zip(ids, ("中文标题", "日本語タイトル")):
            row = client.get(f"/api/items/{item_id}", headers=_auth()).json()
            assert title in row["title"], "unicode 标题必须原样往返"
        found = client.get("/api/items", params={"search": "中文标题"},
                           headers=_auth()).json()
        assert any("中文标题" in it["title"] for it in found["items"]), \
            "中文全文搜索必须命中"
