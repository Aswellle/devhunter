"""
tests/test_services/test_notifications.py
通知规则与投递回归（PROD-003）。

验收：规则可按 saved search（关键词）/ Thread / 来源健康触发；
投递具备幂等（同事件不重复）、重试次数上限与 dead-letter 状态、
手动重试；Webhook URL 受 SSRF 限制；秘密不出现在日志。
"""
import json
import threading
import time
import uuid
from datetime import datetime, timezone

import httpx
import pytest

from app.core.database import get_db
from app.notifications import service as notif
from app.notifications import repo as notif_repo


def _channel(url: str = "https://hooks.example.com/abc", enabled: bool = True) -> str:
    return notif_repo.create_channel(
        name=f"渠道 {uuid.uuid4().hex[:6]}", url=url, enabled=enabled,
    )["id"]


def _rule(trigger: str, config: dict, channel_id: str, enabled: bool = True) -> str:
    return notif_repo.create_rule(
        name=f"规则 {uuid.uuid4().hex[:6]}",
        trigger_type=trigger,
        config=config,
        channel_id=channel_id,
        enabled=enabled,
    )["id"]


class _Resp:
    def __init__(self, status_code=200, text="ok"):
        self.status_code = status_code
        self.text = text
        self.content = text.encode()
        self.headers = httpx.Headers({"content-type": "text/plain"})

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=httpx.Request("POST", "https://hooks.example.com/"),
                response=self,  # type: ignore[arg-type]
            )


class _Client:
    def __init__(self, responses=None, exc=None):
        self.calls = []
        self._responses = list(responses or [_Resp()])
        self._exc = exc

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": dict(headers or {})})
        if self._exc:
            raise self._exc
        return self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]


@pytest.fixture
def deliveries(monkeypatch):
    monkeypatch.setattr(notif, "get_http_client", lambda: _Client())
    monkeypatch.setattr(notif, "_ssrf_check", lambda url: (True, ""))


class TestRuleMatching:
    def test_keyword_rule_matches_new_item_title(self, deliveries):
        channel = _channel()
        token = uuid.uuid4().hex[:8]
        rule_id = _rule("keyword", {"keywords": [token]}, channel)

        fired = notif.dispatch_keyword_items([
            {"id": f"i-{token}-1", "title": f"Deep dive {token}",
             "url": "https://example.com/1"},
            {"id": f"i-{token}-2", "title": "Unrelated",
             "url": "https://example.com/2"},
        ])

        assert fired == 1
        rows = notif_repo.list_deliveries_for_rule(rule_id)
        assert len(rows) == 1

    def test_keyword_rule_respects_enabled_flag(self, deliveries):
        channel = _channel()
        _rule("keyword", {"keywords": ["rust"]}, channel, enabled=False)
        assert notif.dispatch_keyword_items([
            {"id": "i1", "title": "rust", "url": "https://example.com/1"},
        ]) == 0

    def test_thread_rule_matches_multi_source_thread(self, deliveries):
        channel = _channel()
        rule_id = _rule("thread", {"min_items": 2}, channel)

        thread_id = f"t-{uuid.uuid4().hex[:8]}"
        fired = notif.dispatch_thread_event({
            "thread_id": thread_id, "title": "Big event", "item_count": 3,
            "platforms": ["HN", "V2EX"],
        })

        assert fired == 1
        rows = notif_repo.list_deliveries_for_rule(rule_id)
        assert any(thread_id in (r.get("event_key") or "") for r in rows)

    def test_health_rule_matches_failed_task(self, deliveries):
        channel = _channel()
        rule_id = _rule("health", {"kinds": ["failure"]}, channel)
        task_id = f"task-{uuid.uuid4().hex[:8]}"

        notif.dispatch_health_event({
            "task_id": task_id, "task_name": "HN", "kind": "failure",
            "message": "HTTP 502", "executed_at": "2026-11-28T10:00:00Z",
        })
        rows = notif_repo.list_deliveries_for_rule(rule_id)
        assert len(rows) == 1
        assert rows[0]["payload"]["source"]["kind"] == "failure"

        # 未订阅的 kind 不得命中本规则（共享库中其他规则的命中另行发生）
        notif.dispatch_health_event({
            "task_id": task_id, "task_name": "HN", "kind": "partial",
            "message": "page limit", "executed_at": "2026-11-28T10:00:00Z",
        })
        assert len(notif_repo.list_deliveries_for_rule(rule_id)) == 1


class TestDelivery:
    def test_successful_delivery_marks_sent(self, deliveries):
        channel = _channel()
        rule_id = _rule("keyword", {"keywords": ["rust"]}, channel)
        item_id = uuid.uuid4().hex
        notif.dispatch_keyword_items([
            {"id": item_id, "title": "rust", "url": "https://example.com/1"},
        ])

        notif.deliver_pending()

        row = notif_repo.list_deliveries_for_rule(rule_id)[0]
        assert row["status"] == "sent"
        assert row["sent_at"]

    def test_same_event_is_delivered_once(self, deliveries):
        channel = _channel()
        token = uuid.uuid4().hex[:8]
        rule_id = _rule("keyword", {"keywords": [token]}, channel)
        item = {"id": f"i-{token}", "title": f"rust {token}",
                "url": "https://example.com/1"}

        notif.dispatch_keyword_items([item])
        assert len(notif_repo.list_deliveries_for_rule(rule_id)) == 1
        # 同事件再次触发：该规则下仍只有一条投递记录
        notif.dispatch_keyword_items([item])
        assert len(notif_repo.list_deliveries_for_rule(rule_id)) == 1, "同事件必须幂等"
        notif.deliver_pending()
        row = notif_repo.list_deliveries_for_rule(rule_id)[0]
        assert row["status"] == "sent"

    def test_failure_retries_with_backoff_then_dead(self, monkeypatch):
        monkeypatch.setattr(notif, "_ssrf_check", lambda url: (True, ""))
        monkeypatch.setattr(notif, "get_http_client",
                            lambda: _Client([_Resp(500)]))
        channel = _channel()
        token = uuid.uuid4().hex[:8]
        rule_id = _rule("keyword", {"keywords": [token]}, channel)
        notif.dispatch_keyword_items([
            {"id": f"i-{token}", "title": f"rust {token}",
             "url": "https://example.com/1"},
        ])

        # 连续失败到上限（MAX_ATTEMPTS）
        for _ in range(notif.MAX_ATTEMPTS):
            # 绕过退避等待：直接把 next_attempt_at 置空
            with get_db() as conn:
                conn.execute(
                    "UPDATE notification_deliveries SET next_attempt_at = NULL "
                    "WHERE status = 'failed'"
                )
            stats = notif.deliver_pending()
            assert stats["failed"] >= 1 or stats["dead"] >= 1

        row = notif_repo.list_deliveries_for_rule(rule_id)[0]
        assert row["status"] == "dead"
        assert row["last_error"]

    def test_backoff_schedule_fully_consumed_before_dead(self, monkeypatch):
        """退避表 1/2/4/8/16 每一档都必须被真正消耗——旧实现
        MAX_ATTEMPTS=5 让第 16 分钟档永远轮空，重试窗口比承诺少一半。"""
        monkeypatch.setattr(notif, "_ssrf_check", lambda url: (True, ""))
        monkeypatch.setattr(notif, "get_http_client",
                            lambda: _Client([_Resp(500)]))
        channel = _channel()
        token = uuid.uuid4().hex[:8]
        rule_id = _rule("keyword", {"keywords": [token]}, channel)
        notif.dispatch_keyword_items([
            {"id": f"i-{token}", "title": f"rust {token}",
             "url": "https://example.com/1"},
        ])
        # 冻结时钟：next_attempt_at 与固定基点的差值即当次安排的退避档位
        base = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc)
        monkeypatch.setattr(notif, "_now", lambda: base)

        delays: list[int] = []
        for _ in range(10):  # 足够轮次抵达 dead-letter
            # 绕过退避等待：直接把 next_attempt_at 置空
            with get_db() as conn:
                conn.execute(
                    "UPDATE notification_deliveries SET next_attempt_at = NULL "
                    "WHERE status = 'failed'"
                )
            notif.deliver_pending()
            row = notif_repo.list_deliveries_for_rule(rule_id)[0]
            if row["status"] == "dead":
                break
            scheduled = datetime.strptime(
                row["next_attempt_at"], "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=timezone.utc)
            delays.append(int((scheduled - base).total_seconds() // 60))

        assert row["status"] == "dead"
        assert delays == [1, 2, 4, 8, 16], f"退避档位应完整消耗，实际 {delays}"

    def test_concurrent_delivery_runs_do_not_double_send(self, monkeypatch):
        """调度任务与手动 run 在同一进程并发执行时不得双发：
        list_pending_deliveries 无租约语义，两个 runner 会选中同一批
        pending 行并各自 POST（(rule_id, event_key) 幂等只保护入队）。"""
        monkeypatch.setattr(notif, "_ssrf_check", lambda url: (True, ""))
        my_url = f"https://hooks.example.com/{uuid.uuid4().hex[:10]}"
        calls = {"n": 0}
        release = threading.Event()

        class _SlowClient:
            def post(self, url, **kwargs):
                if url == my_url:
                    # 共享库中其他测试的到期投递也会经过该 fake 客户端，
                    # 只统计本用例渠道的 POST
                    calls["n"] += 1
                    release.wait(timeout=5)
                return httpx.Response(200, request=httpx.Request("POST", url))

        monkeypatch.setattr(notif, "get_http_client", lambda: _SlowClient())
        channel = _channel(my_url)
        token = uuid.uuid4().hex[:8]
        rule_id = _rule("keyword", {"keywords": [token]}, channel)
        notif.dispatch_keyword_items([
            {"id": f"i-{token}", "title": f"rust {token}",
             "url": "https://example.com/1"},
        ])

        worker = threading.Thread(target=lambda: notif.deliver_pending())
        worker.start()
        time.sleep(0.3)  # 让 worker 先持锁进入 POST 并挂起
        threading.Timer(0.8, release.set).start()
        notif.deliver_pending()  # 在互斥锁上等待 worker 完成
        worker.join(timeout=5)

        assert calls["n"] == 1, "同一事件只能被投递一次"
        row = notif_repo.list_deliveries_for_rule(rule_id)[0]
        assert row["status"] == "sent"

    def test_ssrf_blocked_url_is_not_called(self, monkeypatch):
        called = {"n": 0}

        def _client():
            called["n"] += 1
            return _Client()

        monkeypatch.setattr(notif, "get_http_client", _client)
        monkeypatch.setattr(notif, "_ssrf_check",
                            lambda url: (False, "private network"))
        token = uuid.uuid4().hex[:8]
        channel = _channel("https://192.168.1.10/hook")
        rule_id = _rule("keyword", {"keywords": [token]}, channel)
        notif.dispatch_keyword_items([
            {"id": f"i-{token}", "title": f"rust {token}",
             "url": "https://example.com/1"},
        ])

        notif.deliver_pending()

        assert called["n"] == 0, "SSRF 拦截的 URL 不得发起请求"
        row = notif_repo.list_deliveries_for_rule(rule_id)[0]
        assert row["status"] in ("failed", "dead")
        assert "private network" in (row["last_error"] or "")

    def test_manual_retry_resets_dead_delivery(self, monkeypatch):
        monkeypatch.setattr(notif, "_ssrf_check", lambda url: (True, ""))
        monkeypatch.setattr(notif, "get_http_client", lambda: _Client([_Resp(500)]))
        token = uuid.uuid4().hex[:8]
        channel = _channel()
        rule_id = _rule("keyword", {"keywords": [token]}, channel)
        notif.dispatch_keyword_items([
            {"id": f"i-{token}", "title": f"rust {token}",
             "url": "https://example.com/1"},
        ])
        with get_db() as conn:
            conn.execute(
                "UPDATE notification_deliveries SET status = 'dead', attempts = 5"
            )
        delivery_id = notif_repo.list_deliveries_for_rule(rule_id)[0]["id"]

        # 恢复可投递
        monkeypatch.setattr(notif, "get_http_client", lambda: _Client([_Resp(200)]))
        assert notif.retry_delivery(delivery_id) is True
        notif.deliver_pending()
        row = notif_repo.list_deliveries_for_rule(rule_id)[0]
        assert row["status"] == "sent"


class TestSecretHygiene:
    def test_last_error_does_not_contain_channel_url_credentials(self, monkeypatch):
        """错误信息不得回显完整 URL（可能含 path token）。"""
        monkeypatch.setattr(notif, "_ssrf_check", lambda url: (True, ""))
        monkeypatch.setattr(notif, "get_http_client", lambda: _Client(exc=httpx.ConnectError("boom")))
        token = uuid.uuid4().hex[:8]
        channel = _channel("https://hooks.example.com/secret-path-token")
        rule_id = _rule("keyword", {"keywords": [token]}, channel)
        notif.dispatch_keyword_items([
            {"id": f"i-{token}", "title": f"rust {token}",
             "url": "https://example.com/1"},
        ])

        notif.deliver_pending()
        row = notif_repo.list_deliveries_for_rule(rule_id)[0]
        assert "secret-path-token" not in (row["last_error"] or "")
