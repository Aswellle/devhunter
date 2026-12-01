"""
app/main.py
FastAPI 应用入口：lifespan 管理 + 路由挂载 + 异常处理 + CORS
"""
import uuid

import re
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from app.api.router import api_router
from app.api.mcp_server import mcp, mcp_asgi_app
from app.core.config import settings
from app.core.rate_limit import limiter
from app.core.database import close_database, init_database
from app.core.exceptions import DevHunterError
from app.core.http_client import close_http_client
from app.core.logging import setup_logging, get_logger
from app.core.request_id import RequestIdMiddleware
from app.scheduler.manager import scheduler_manager

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理：启动 → 提供服务 → 关闭"""
    setup_logging()
    logger.info("DevHunter starting up (env=%s)", settings.app_env)
    settings.validate_credentials()
    settings.validate_production_secrets()

    init_database()

    # ADR-002: 历史条目按任务 source_url 回填来源身份（幂等，只处理空行）
    from app.repositories.item_repo import item_repo
    try:
        filled = item_repo.backfill_item_source_keys()
        if filled:
            logger.info("Backfilled source_key for %d item(s)", filled)
    except Exception as e:
        logger.error("source_key backfill failed: %s", e)

    scheduler_manager.start()
    scheduler_manager.restore_jobs()

    logger.info("DevHunter ready on port %d", settings.app_port)
    # MCP streamable HTTP 的 session manager 必须在服务整个生命周期内运行
    async with mcp.session_manager.run():
        yield

    logger.info("DevHunter shutting down...")
    scheduler_manager.shutdown(wait=True)
    close_http_client()
    close_database()
    logger.info("DevHunter shutdown complete")


def create_app() -> FastAPI:
    # F10: docs/redoc 在生产环境关闭，避免未认证暴露完整 API schema；
    # openapi.json 同属 schema 暴露面（docs 关闭后它仍匿名可读），一并关闭
    docs_url = None if settings.is_production else "/docs"
    redoc_url = None if settings.is_production else "/redoc"
    openapi_url = None if settings.is_production else "/openapi.json"

    app = FastAPI(
        title="DevHunter API",
        description="全网开发需求与创意自动采集系统",
        version="1.0.0",
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
        lifespan=lifespan,
    )

    # ── 限流（登录接口专用，见 api/auth.py 的 @limiter.limit）──
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    # ── CORS ────────────────────────────────────────────
    # S3: 生产环境 CORS 不允许 wildcard methods/headers，显式声明所需集合。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization", "X-Requested-With", "Accept"],
    )

    # A1: 每个请求生成/透传 X-Request-ID（日志、错误响应、响应头共用）
    app.add_middleware(RequestIdMiddleware)

    # ── CSRF 防护 ──────────────────────────────────────
    # 验证 Origin/Referer 头，防止跨站请求伪造
    @app.middleware("http")
    async def csrf_protection(request: Request, call_next):
        # 只对状态变更请求进行 CSRF 检查（SameSite=lax cookie 是主防线，
        # 这里负责显式拒绝携带了可疑 Origin/Referer 的跨站写请求）
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("origin")
            referer = request.headers.get("referer")
            # Origin 存在时必须在白名单内
            if origin and origin not in settings.cors_origins_list:
                return JSONResponse(
                    status_code=403,
                    content={
                        "error": {
                            "code": "CSRF_ERROR",
                            "message": "Origin not allowed",
                            "details": {},
                            "request_id": _get_request_id(request),
                        }
                    },
                )
            # Origin 缺失但 Referer 指向了白名单外的源（部分表单提交不带
            # Origin）——同样拒绝；两者都缺的是非浏览器客户端，放行
            if not origin and referer:
                m = re.match(r"^(https?://[^/]+)", referer)
                if m and m.group(1) not in settings.cors_origins_list:
                    return JSONResponse(
                        status_code=403,
                        content={
                            "error": {
                                "code": "CSRF_ERROR",
                                "message": "Referer origin not allowed",
                                "details": {},
                                "request_id": _get_request_id(request),
                            }
                        },
                    )
        response = await call_next(request)
        return response

    # ── A1: Request ID ──────────────────────────────────
    def _get_request_id(request: Request) -> str:
        """安全获取 request_id，中间件未匹配时（如测试）返回 unknown。"""
        return getattr(request.state, "request_id", "unknown")

    @app.exception_handler(DevHunterError)
    async def devhunter_error_handler(request: Request, exc: DevHunterError):
        # A2: 统一错误格式包含 details 和 request_id
        error_body = {
            "code": exc.error_code,
            "message": exc.message,
            "details": exc.details,
            "request_id": _get_request_id(request),
        }
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": error_body},
        )

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        """
        统一 HTTPException 响应格式。
        路由层 raise HTTPException(detail={"code":..., "message":...})
        统一包装为 {"error": {"code":..., "message":..., "details":..., "request_id":...}}
        """
        detail = exc.detail
        if isinstance(detail, dict) and "code" in detail:
            error_body = {
                "code": detail.get("code", "HTTP_ERROR"),
                "message": detail.get("message", str(detail)),
                "details": detail.get("details", {}),
                "request_id": _get_request_id(request),
            }
        else:
            error_body = {
                "code": "HTTP_ERROR",
                "message": str(detail),
                "details": {},
                "request_id": _get_request_id(request),
            }
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": error_body},
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def generic_error_handler(request: Request, exc: Exception):
        logger.exception("Unhandled exception: %s %s", request.method, request.url)
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "Internal server error",
                    "details": {},
                    "request_id": _get_request_id(request),
                }
            },
        )

    # ── 挂载路由 ─────────────────────────────────────────
    app.include_router(api_router)

    # ── MCP（Model Context Protocol）────
    # 必须在 include_router 之后挂载：Starlette 按注册顺序匹配，常规 API 路由
    # 先于挂载点命中。挂载在 "/api" 前缀（而非 "/api/mcp"）：Mount 的路径正则
    # 要求挂载点后必须跟 "/"，挂 /api/mcp 会让裸路径 307 重定向且 POST 不可跟随；
    # 挂 /api 后请求 /api/mcp 剥前缀为 /mcp，正好命中子应用内部路由。
    app.mount("/api", mcp_asgi_app)

    # ── 健康检查 ─────────────────────────────────────────
    @app.get("/health", tags=["system"])
    async def health_check():
        return {"status": "ok", "version": "1.0.0"}

    return app


app = create_app()
