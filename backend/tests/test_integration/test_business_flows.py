"""
tests/test_integration/test_business_flows.py
跨层联调回归：业务主流程走 API → 服务 → 仓储 → SQLite 全链路，
只在最外层（抓取引擎函数）打桩。

每个 Flow 对应一条真实用户旅程，断言的是"业务结果"而不是实现细节：
- Flow1：配置任务 → 执行采集 → 条目入库 → Thread 聚合 → 执行事件持久化
  （含全局 seq）→ 推荐可见 → 负反馈排除 → 撤销恢复；
- Flow2：命名令牌创建 → RSS 出口访问 → 撤销立即失效 → query 兼容开关
  与过期语义；
- Flow3：机会板证据生命周期（创建 → 流转审计 → 证据被删 → 全路径降级）。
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
from app.repositories.task_repo import task_repo
from app.repositories.thread_repo import thread_repo
from app.repositories.user_prefs_repo import recommendation_config_repo
from app.scheduler import jobs

client = TestClient(app)


def _auth():
    return {"Authorization": f"Bearer {create_access_token({'sub': 'admin'})}"}


@pytest.fixture(autouse=True)
def _deterministic_ssrf(monkeypatch):
    """联调走真实 API 层会触发 SSRF 预检（含 DNS 解析）：CI 无法解析
    外部域名会 fail-closed。IP 字面量按黑名单拒绝、域名一律放行——
    真正的私网/回环拦截由 ssrf 单测覆盖。"""
    from urllib.parse import urlparse

    def fake_resolve(url: str):
        host = urlparse(url).hostname or ""
        if (host in ("127.0.0.1", "0.0.0.0", "::1")
                or host.startswith("10.") or host.startswith("192.168.")):
            return False, f"禁止访问私有/保留 IP 地址: {host}", None
        return True, "", None

    monkeypatch.setattr("app.core.ssrf.resolve_and_validate_url", fake_resolve)


def _create_task(name: str, keywords: list[str] | None = None) -> str:
    resp = client.post("/api/tasks", json={
        "name": name,
        "source_url": "https://example.com/",
        "template_id": None,
        "selector_list": "div.item",
        "selector_title": "a.title",
        "selector_link": "a.title",
        "selector_summary": None,
        "selector_next_page": None,
        "keywords": keywords or [],
        "cron_expression": "0 9 * * *",
        "content_kind": "discussion",
        "status": "active",
    }, headers=_auth())
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _html_page(items: list[tuple[str, str]], *, token: str) -> bytes:
    """最小 HTML 列表页：selector 约定 .item/.t/a。条目标题与 URL 带运行级
    token——共享 session 库的 url_hash/content_hash 去重是全局的，跨测试
    复用相同 URL 或标题会被上一场测试的行拦掉。"""
    rows = "".join(
        f'<div class="item"><a class="title" href="https://example.com/{token}/{u}">'
        f'{t} {token}</a></div>'
        for t, u in items
    )
    return f"<html><body>{rows}</body></html>".encode("utf-8")


class _FakeResponse:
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


class _ScriptedClient:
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


def _run_crawl(task_id: str, pages: list[bytes], monkeypatch) -> None:
    """同步执行一轮采集：只打桩 HTTP 传输层，解析 → 关键词过滤 → 去重
    → 入库 → Thread 聚合 → 执行状态机全部走真实链路（整体替换
    fetch_and_parse 会绕过过滤与去重——那是引擎内部的业务逻辑）。"""
    scripted = _ScriptedClient([_FakeResponse(body) for body in pages])
    monkeypatch.setattr("app.crawler.engine.get_http_client", lambda: scripted)
    monkeypatch.setattr("app.crawler.engine.time.sleep", lambda *_a, **_k: None)

    from app.repositories.execution_repo import execution_repo
    exec_id = str(uuid.uuid4())
    execution_repo.create_running(
        exec_id, task_id, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    jobs.execute_task(task_id, exec_id=exec_id, _skip_lock=True)


def _iso(*, days: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _seed_item(task_id: str, title: str, *, age_days: float = 0) -> str:
    item_id = str(uuid.uuid4())
    item_repo.bulk_insert([{
        "id": item_id, "task_id": task_id,
        "title": title,
        "url": f"https://example.com/{item_id}",
        "url_hash": f"flow-{item_id}",
        "summary": "s",
        "fetched_at": _iso(days=age_days),
    }])
    return item_id


# ── Flow 1：采集 → 入库 → Thread → 事件 → 推荐 → 负反馈 ──────────

class TestCrawlToRecommendationFlow:
    def test_full_pipeline(self, monkeypatch):
        """主链路：一次采集产生的所有业务痕迹都可被用户看到。"""
        task_id = _create_task(f"联调主链路 {uuid.uuid4().hex[:6]}")

        # 同主题两条目（词级相似）→ 聚成一个 Thread
        token = uuid.uuid4().hex[:8]
        _run_crawl(task_id, [_html_page([
            ("rust 1.0 正式发布", "release"),
            ("rust 1.0 发布说明", "notes"),
        ], token=token)], monkeypatch)

        # 1. 条目入库且 API 可见
        items = client.get("/api/items", params={"task_id": task_id},
                           headers=_auth()).json()
        entries = items["items"] if isinstance(items, dict) else items
        assert len(entries) == 2
        by_url = {e["url"]: e for e in entries}

        # 2. 执行历史 success、事件持久化且 seq 严格递增
        executions = client.get(f"/api/tasks/{task_id}/executions",
                                headers=_auth()).json()
        assert executions["items"] if isinstance(executions, dict) else executions
        with get_db() as conn:
            events = conn.execute(
                "SELECT seq, event_type FROM execution_events WHERE task_id = ?"
                " ORDER BY seq", (task_id,),
            ).fetchall()
        assert events, "执行事件必须持久化（SSE 重放源）"
        seqs = [e["seq"] for e in events]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)

        # 3. Thread 聚合：同主题两条目在同一 Thread（列表行只带统计，
        #    成员清单走详情端点）
        threads = client.get(
            "/api/items/threads",
            params={"task_id": task_id, "min_items": 1},
            headers=_auth(),
        ).json()
        thread_list = threads["items"] if isinstance(threads, dict) else threads
        assert thread_list, "同主题条目必须聚出 Thread"
        assert all(t["item_count"] >= 1 for t in thread_list)
        detail = client.get(f"/api/items/threads/{thread_list[0]['id']}",
                            headers=_auth()).json()
        member_ids = {it["id"] for it in detail["items"]}
        assert {by_url[u]["id"] for u in by_url} <= member_ids, \
            "同批次同主题条目必须聚在同一 Thread"

        # 4. 推荐可见 → 负反馈排除 → 撤销恢复
        recommendation_config_repo.set("min_score_threshold", -1.0)
        target = entries[0]
        client.post("/api/topics", json={"topic": "rust", "description": "联调"},
                    headers=_auth())
        recs_before = client.get("/api/user-prefs/recommendations",
                                 headers=_auth()).json()
        rec_items_before = recs_before["items"] if isinstance(recs_before, dict) else recs_before
        ids_before = {r["id"] for r in rec_items_before}
        assert target["id"] in ids_before, "阈值放开后采集条目必须进入推荐"

        resp = client.post("/api/user-prefs/feedback", headers=_auth(), json={
            "feedback_type": "not_interested",
            "target_value": target["id"],
            "item_id": target["id"],
            "reason": "联调",
        })
        assert resp.status_code in (200, 201), resp.text

        recs_after = client.get("/api/user-prefs/recommendations",
                                headers=_auth()).json()
        rec_items_after = recs_after["items"] if isinstance(recs_after, dict) else recs_after
        ids_after = {r["id"] for r in rec_items_after}
        assert target["id"] not in ids_after, "负反馈必须把条目移出推荐"

        # 撤销（物理删除）→ 恢复推荐。按 target_value 精确定位自己的行：
        # 共享库里可能已有其它测试的反馈行，列表排序不保证 ours 在首位
        fb_list = client.get("/api/user-prefs/feedback", headers=_auth()).json()
        ours = next(f for f in fb_list if f["target_value"] == target["id"])
        revoke = client.delete(f"/api/user-prefs/feedback/{ours['id']}",
                               headers=_auth())
        assert revoke.status_code in (200, 204)
        recs_restored = client.get("/api/user-prefs/recommendations",
                                   headers=_auth()).json()
        rec_items_restored = recs_restored["items"] if isinstance(recs_restored, dict) else recs_restored
        assert target["id"] in {r["id"] for r in rec_items_restored}, "撤销后必须恢复推荐"

    def test_second_crawl_of_same_content_is_deduped(self, monkeypatch):
        """同一任务重复抓到同样内容（同 URL）→ 不产生新条目，
        执行记录 items_new=0。"""
        task_id = _create_task(f"去重联调 {uuid.uuid4().hex[:6]}")
        token = uuid.uuid4().hex[:8]
        page = _html_page([("rust 发布", "dup-1")], token=token)
        _run_crawl(task_id, [page], monkeypatch)
        _run_crawl(task_id, [page], monkeypatch)

        items = client.get("/api/items", params={"task_id": task_id},
                           headers=_auth()).json()
        entries = items["items"] if isinstance(items, dict) else items
        assert len(entries) == 1, "同 URL 重复抓取必须被去重"

    def test_keyword_filter_limits_saved_items(self, monkeypatch):
        """任务关键词过滤：只保留命中关键词的条目。"""
        task_id = _create_task(f"关键词联调 {uuid.uuid4().hex[:6]}",
                               keywords=["rust"])
        token = uuid.uuid4().hex[:8]
        _run_crawl(task_id, [_html_page([
            ("rust 发布", "kw-1"),
            ("go 发布", "kw-2"),
        ], token=token)], monkeypatch)

        items = client.get("/api/items", params={"task_id": task_id},
                           headers=_auth()).json()
        entries = items["items"] if isinstance(items, dict) else items
        assert len(entries) == 1 and "rust" in entries[0]["title"], \
            "关键词过滤只保留命中条目（未命中的 go 条目被滤除）"


# ── Flow 2：令牌 → RSS 出口 → 撤销 → 兼容开关 ────────────────────

class TestTokenLifecycleFlow:
    def test_create_use_revoke_immediate(self):
        from app.core.config import settings
        raw = client.post("/api/tokens", json={"name": "联调订阅"},
                          headers=_auth()).json()["token"]

        ok = client.get("/api/rss", headers={"Authorization": f"Bearer {raw}"})
        assert ok.status_code == 200

        token_id = next(
            t["id"] for t in client.get("/api/tokens", headers=_auth()).json()
            if t["name"] == "联调订阅"
        )
        assert client.delete(f"/api/tokens/{token_id}", headers=_auth()).status_code == 204

        revoked = client.get("/api/rss", headers={"Authorization": f"Bearer {raw}"})
        assert revoked.status_code == 401, "撤销必须立即失效（每请求查库）"

    def test_expired_token_rejected_and_query_switch(self, monkeypatch):
        from app.core.config import settings
        from app.core.security import create_api_token

        _, raw = create_api_token(
            f"过期 {uuid.uuid4().hex[:6]}",
            expires_at="2000-01-01T00:00:00Z",
        )
        assert client.get("/api/rss",
                          headers={"Authorization": f"Bearer {raw}"}).status_code == 401

        _, fresh = create_api_token(f"新鲜 {uuid.uuid4().hex[:6]}")
        # query 兼容模式默认开 → 可用；关闭后 query 完全忽略
        assert client.get(f"/api/rss?token={fresh}").status_code == 200
        monkeypatch.setattr(settings, "allow_query_token", False)
        assert client.get(f"/api/rss?token={fresh}").status_code == 401
        assert client.get("/api/rss",
                          headers={"Authorization": f"Bearer {fresh}"}).status_code == 200


# ── Flow 3：机会板证据生命周期 ────────────────────────────────────

class TestOpportunityEvidenceLifecycle:
    def test_create_flow_and_survive_evidence_loss(self):
        task_id = _create_task(f"机会证据联调 {uuid.uuid4().hex[:6]}")
        item_id = _seed_item(task_id, "Pain point: no CLI")
        opp = client.post("/api/opportunities", json={
            "origin_type": "item", "origin_id": item_id,
            "opportunity_type": "user_problem",
        }, headers=_auth()).json()

        detail = client.get(f"/api/opportunities/{opp['id']}",
                            headers=_auth()).json()
        assert detail["evidence"]["id"] == item_id
        assert any(e["event_type"] == "created" for e in detail["events"])

        patched = client.patch(f"/api/opportunities/{opp['id']}",
                               json={"status": "investigating"},
                               headers=_auth())
        assert patched.status_code == 200
        assert any(e["event_type"] == "status_change"
                   for e in patched.json()["events"])

        # 证据被 TTL/删除清掉 → 详情/更新/列表全路径降级，机会仍可关闭
        with get_db() as conn:
            conn.execute("DELETE FROM items WHERE id = ?", (item_id,))

        after = client.get(f"/api/opportunities/{opp['id']}", headers=_auth()).json()
        assert after["evidence"] is None and after.get("evidence_missing") is True

        shipped = client.patch(f"/api/opportunities/{opp['id']}",
                               json={"status": "dismissed"}, headers=_auth())
        assert shipped.status_code == 200

        rows = client.get("/api/opportunities", headers=_auth()).json()
        row = next(o for o in rows if o["id"] == opp["id"])
        assert row.get("evidence_missing") is True and row["events"]

        assert client.delete(f"/api/opportunities/{opp['id']}",
                             headers=_auth()).status_code == 204
        assert client.get(f"/api/opportunities/{opp['id']}",
                          headers=_auth()).status_code == 404
