"""
tests/test_api/test_auth_revocation.py
会话吊销：logout 后旧 token 不可重放；改密码后旧 token 全部失效。

回归点：JWT 只带 sub/exp 时，logout 仅删浏览器 Cookie，被复制的 token
仍可使用到 exp；AUTH_PASSWORD 轮换同样不影响已签发 token。
"""
from fastapi.testclient import TestClient

from app.core import config
from app.core.security import create_access_token
from app.main import app


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


class TestSessionRevocation:
    def test_logout_revokes_the_presented_token(self):
        client = TestClient(app)
        token = create_access_token({"sub": "admin"})
        assert client.get("/api/items", headers=_headers(token)).status_code == 200

        assert client.post("/api/auth/logout", headers=_headers(token)).status_code == 200

        # 同一 token 重放（绕过浏览器 Cookie 删除）必须被服务端拒绝
        assert client.get("/api/items", headers=_headers(token)).status_code == 401

    def test_password_rotation_invalidates_issued_tokens(self, monkeypatch):
        token = create_access_token({"sub": "admin"})
        monkeypatch.setattr(config.settings, "auth_password", "rotated-password")

        assert TestClient(app).get(
            "/api/items", headers=_headers(token),
        ).status_code == 401

        # 新密码签发的新会话不受影响
        fresh = create_access_token({"sub": "admin"})
        assert TestClient(app).get(
            "/api/items", headers=_headers(fresh),
        ).status_code == 200

    def test_subject_must_match_configured_user(self):
        token = create_access_token({"sub": "someone-else"})
        assert TestClient(app).get(
            "/api/items", headers=_headers(token),
        ).status_code == 401
