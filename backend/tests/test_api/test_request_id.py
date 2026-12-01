"""
tests/test_api/test_request_id.py
A1: X-Request-ID 中间件必须真正注册。

回归点：中间件曾只 import 未 add_middleware，导致错误体 request_id 恒为
"unknown"、日志恒为 "system"、响应头永远缺失。
"""
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


class TestRequestIdMiddleware:
    def test_generated_request_id_is_echoed_in_response_header(self):
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.headers.get("X-Request-ID")

    def test_client_supplied_request_id_is_propagated(self):
        resp = client.get("/health", headers={"X-Request-ID": "trace-123"})
        assert resp.headers.get("X-Request-ID") == "trace-123"

    def test_error_body_carries_the_same_request_id(self):
        resp = client.get("/api/items", headers={"X-Request-ID": "trace-err"})
        assert resp.status_code == 401
        assert resp.json()["error"]["request_id"] == "trace-err"
