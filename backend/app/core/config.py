"""
app/core/config.py
配置管理 - 基于 pydantic-settings，从 .env 文件读取
"""
import logging
import secrets
from functools import lru_cache
from pathlib import Path
from typing import Literal


from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


logger = logging.getLogger(__name__)

# .env 文件相对于 config.py 的绝对路径，确保任何 CWD 下都能正确加载
# 修复：原来使用相对路径 ".env"，当从非 backend/ 目录启动时（如 Docker、IDE）
# 会找不到 .env，导致全部使用默认值——用户改了 .env 密码却登录失败
_ENV_FILE = str(Path(__file__).parent.parent.parent / ".env")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── 应用 ────────────────────────────────────
    app_env: Literal["development", "production"] = "development"
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    app_debug: bool = False

    # ── 数据库 ──────────────────────────────────
    db_path: str = "data/devhunter.db"

    # ── 认证 ────────────────────────────────────
    auth_username: str = "admin"
    auth_password: str = "devhunter123"
    secret_key: str = "change-me-in-production"
    jwt_algorithm: Literal["HS256"] = "HS256"
    jwt_expire_minutes: int = 10080  # 7 days

    # ── 抓取 ────────────────────────────────────
    crawler_timeout: float = 15.0
    crawler_max_response_mb: int = 5
    crawler_user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )

    # ── 调度器 ──────────────────────────────────
    scheduler_max_workers: int = 3
    scheduler_misfire_grace_time: int = 300
    # Thread 聚类候选活动窗口：跨来源同一事件常常相隔超过 24h，
    # 窗口过窄会让先出现的报道永远等不到后续报道
    thread_cluster_window_hours: int = 72

    # ── 日志 ────────────────────────────────────
    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"

    # ── LLM（可选；不配置 Key 则所有 LLM 功能静默关闭）──────
    # OpenAI 兼容 Chat Completions 端点（DeepSeek / 千问 / 智谱 / OpenAI 均可）
    llm_api_key: str = ""
    llm_base_url: str = "https://api.deepseek.com"
    llm_model: str = "deepseek-chat"
    # API 协议：openai（OpenAI 兼容 /chat/completions）或 anthropic（/v1/messages）
    llm_api_protocol: Literal["openai", "anthropic"] = "openai"
    # 每日（UTC）token 预算：输入+输出累计超过即熔断，次日自动恢复
    llm_daily_token_budget: int = 200_000
    llm_timeout: float = 60.0
    # 连续失败达到该次数后停止调用（进程生命周期内），防止服务端故障时重试烧钱
    llm_max_consecutive_failures: int = 5

    # ── GitHub Connector（PROD-002，可选）─────────
    # 公开只读访问无需 token；配置后配额从 60/h 提升到 5000/h。
    # 最小权限：public_repo 只读即可；撤销 = 删除/轮换该环境变量后重启，
    # 不在任务模板或数据库中保存明文。
    github_token: str = ""

    # ── Reddit Connector（PROD-004，可选）─────────
    # 官方 OAuth（application-only）：需在 reddit.com/prefs/apps 创建应用。
    # 凭据仅经环境变量注入；撤销 = 重置应用 secret 并更新环境变量。
    # 数据用途限制：仅用于个人自托管阅读/聚合，不得用于模型训练。
    reddit_client_id: str = ""
    reddit_client_secret: str = ""
    reddit_user_agent: str = "devhunter/1.0 (personal aggregator)"
    # 内容 TTL（天）：按 Data API 条款支持删除/撤回后的清理
    reddit_item_ttl_days: int = 30

    # ── 机器出口令牌（SEC-002）────────────────────
    # query token 是兼容模式：URL 会进入访问日志/浏览器历史，泄露面较大。
    # 设为 false 后只接受 Authorization: Bearer（浏览器 Cookie 认证不受影响）
    allow_query_token: bool = True

    # ── CORS ────────────────────────────────────
    cors_origins: str = "http://localhost:5173,http://localhost:3000,http://localhost:5200,http://127.0.0.1:5200"

    @model_validator(mode="after")
    def _generate_dev_secret_key(self):
        """开发环境自动替换占位密钥；生产保留占位符交给启动校验拒绝。

        旧实现放在 field_validator 里无条件替换，生产校验永远看不到
        占位符——未设置 SECRET_KEY 的部署会静默使用临时密钥。
        """
        insecure = {
            "change-me-in-production",
            "change-me",
            "",
            "<请用 openssl rand -hex 32 生成>",
            "change-me-please-use-openssl-rand-hex-32",
        }
        if self.secret_key in insecure and not self.is_production:
            self.secret_key = secrets.token_hex(32)
            logger.warning(
                "SECRET_KEY not configured; generated an ephemeral key "
                "(sessions will reset on restart)"
            )
        return self

    @field_validator("db_path")
    @classmethod
    def ensure_data_dir(cls, v: str) -> str:
        """确保数据目录存在"""
        Path(v).parent.mkdir(parents=True, exist_ok=True)
        return v

    @property
    def cors_origins_list(self) -> list[str]:
        """解析逗号分隔的允许 Origin。

        归一化尾部斜杠：用户在环境变量里常写 `https://app.example.test/`，
        而浏览器发送的 Origin 永远没有尾斜杠，不归一化会导致 CSRF 中间件
        把自定义域名部署全部拒之门外。"""
        origins = []
        for entry in self.cors_origins.split(","):
            origin = entry.strip()
            if not origin:
                continue
            if origin.endswith("/") and origin.count("/") > 2:
                # 只剥一个尾斜杠；scheme 自带的 "//" 不受影响
                origin = origin[:-1]
            origins.append(origin)
        return origins

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    def validate_credentials(self) -> None:
        """拒绝空 AUTH_PASSWORD——不管 APP_ENV 是什么。
        空密码配 compare_digest('','') 会让任何未认证调用者获取 JWT。"""
        if not self.auth_password or not self.auth_password.strip():
            raise RuntimeError(
                "AUTH_PASSWORD must not be empty; set a strong password in the environment"
            )

    def validate_production_secrets(self) -> None:
        """生产环境启动时校验敏感配置，防止使用默认值/占位符部署"""
        self.validate_credentials()
        if not self.is_production:
            return
        insecure_passwords = {"devhunter123", "change-me", "<请修改为强密码>"}
        insecure_keys = {
            "change-me-in-production", "change-me", "",
            "<请用 openssl rand -hex 32 生成>",
            # docker-compose.yml 的 SECRET_KEY fallback 默认值（未设置环境变量时）
            "change-me-please-use-openssl-rand-hex-32",
        }
        if self.auth_password in insecure_passwords:
            raise RuntimeError("AUTH_PASSWORD must be changed from default in production")
        if self.secret_key in insecure_keys:
            raise RuntimeError("SECRET_KEY must be changed from default in production")
        # 生产环境禁止 wildcard Origin：allow_credentials=True 下 `*` 会让
        # CORS 中间件拒绝带凭证响应，且 CSRF 白名单退化为形同虚设
        if "*" in self.cors_origins_list:
            raise RuntimeError(
                "CORS_ORIGINS must list exact origins in production; "
                "wildcard '*' is not allowed"
            )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """返回全局单例 Settings（通过 lru_cache 缓存）"""
    return Settings()


# 便捷别名
settings = get_settings()
