"""
app/api/deps.py
FastAPI 依赖注入：认证中间件
"""
from fastapi import Cookie, Depends, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import settings
from app.core.exceptions import UnauthorizedError
from app.core.security import (
    credential_version,
    decode_token,
    is_session_revoked,
    verify_machine_or_api_token,
)

bearer_scheme = HTTPBearer(auto_error=False)

_TOKEN_COOKIE = "devhunter_token"


def _unauthorized(message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"code": "UNAUTHORIZED", "message": message},
        headers={"WWW-Authenticate": "Bearer"},
    )


def _validate_user_token(token: str) -> dict:
    """校验用户 JWT：签名/过期 → 主体 → 密码版本 → 会话注销。"""
    payload = decode_token(token)
    sub = payload.get("sub")
    if not sub:
        raise UnauthorizedError("Invalid token payload")
    # 单用户模型：主体必须是当前配置的用户名，外来签名密钥签发的
    # 同 secret 实例令牌也不能混用。
    if sub != settings.auth_username:
        raise UnauthorizedError("Invalid token subject")
    # cv 为密码版本：AUTH_PASSWORD 变更后旧 token 立即失效
    if payload.get("cv") != credential_version():
        raise UnauthorizedError("Session expired, please log in again")
    jti = payload.get("jti")
    if jti and is_session_revoked(jti):
        raise UnauthorizedError("Session has been logged out")
    return payload


def require_auth_payload(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    token_cookie: str | None = Cookie(None, alias=_TOKEN_COOKIE),
) -> dict:
    """验证用户 Token 并返回完整 payload（logout 需要 jti/exp）。"""
    token = credentials.credentials if credentials else token_cookie
    if not token:
        raise _unauthorized("Missing authentication token")
    try:
        return _validate_user_token(token)
    except UnauthorizedError as e:
        raise _unauthorized(str(e))


def require_auth(payload: dict = Depends(require_auth_payload)) -> str:
    """
    验证 Token：优先从 Authorization Header 读取，否则从 Cookie 读取。
    返回 subject（用户名）。无 Token 或 Token 无效时抛出 401。
    """
    return payload.get("sub") or ""


def require_machine_access(
    token: str | None = Query(None, description="机器访问能力令牌（RSS/MCP 客户端用）"),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    token_cookie: str | None = Cookie(None, alias=_TOKEN_COOKIE),
) -> str:
    """
    机器出口端点的双重认证：能力令牌 或 标准用户认证。

    能力令牌（派生自 SECRET_KEY）的携带方式：
    - `?token=` —— RSS 阅读器只能带 URL 参数；注意它会进入服务器/代理
      访问日志与浏览器历史，泄露面较大
    - `Authorization: Bearer <token>` —— 可配置 header 的客户端（MCP 等）
      应优先使用，不落日志

    浏览器内已登录的请求（如前端 Profile 页）自然回落到 Bearer/Cookie
    用户认证。

    SEC-002：支持独立命名令牌（可单独撤销/过期，scope=read）。header
    优先；query token 是兼容模式，`ALLOW_QUERY_TOKEN=false` 时完全忽略
    （浏览器 Cookie 认证不受影响）。

    返回主体标识："token:<name>" / "machine-token" 或用户名。
    """
    header_token = credentials.credentials if credentials else None
    subject = verify_machine_or_api_token(header_token)
    if subject:
        return subject
    if settings.allow_query_token:
        subject = verify_machine_or_api_token(token)
        if subject:
            return subject
    return require_auth_payload(
        credentials=credentials, token_cookie=token_cookie,
    )["sub"]
