"""自建云端中转服务端配置。"""
import os
from pathlib import Path

from pydantic import BaseModel, Field

# 服务端独立版本号（server/VERSION 为版本源，由 scripts/sync_component_versions.py 同步；
# 与桌面 v* 和 backend/scripts/sync_versions.py 解耦；容器环境变量 SERVER_VERSION 可显式覆盖）
SERVER_VERSION: str = "1.0.0"


def _get_ai_mode_env() -> str:
    val = os.getenv("AI_MODE", os.getenv("RELAY_AI_MODE", os.getenv("SERVER_AI_MODE", "auto"))).strip().lower()
    if val in ("cloud", "local", "auto"):
        return val
    return "auto"


def _resolve_default_static_dir() -> Path:
    env_static = os.getenv("STATIC_DIR")
    if env_static:
        return Path(env_static).resolve()

    base_dir = Path(__file__).resolve().parent.parent
    frontend_dist = base_dir / "frontend" / "dist"
    if frontend_dist.exists() and (frontend_dist / "index.html").exists():
        return frontend_dist

    backend_static = base_dir / "backend" / "app" / "static"
    if backend_static.exists():
        return backend_static

    return Path(__file__).resolve().parent / "static"


class Settings(BaseModel):
    host: str = Field(default_factory=lambda: os.getenv("SERVER_HOST", "0.0.0.0"))
    port: int = Field(default_factory=lambda: int(os.getenv("SERVER_PORT", os.getenv("PORT", "8421"))))
    # CORS 跨源白名单：默认空 = 仅同源；确有跨源需求时逗号分隔配置
    cors_origins: list[str] = Field(
        default_factory=lambda: [h.strip() for h in os.getenv("CORS_ORIGINS", "").split(",") if h.strip()]
    )
    static_dir: Path = Field(default_factory=_resolve_default_static_dir)
    data_dir: Path = Field(
        default_factory=lambda: Path(os.getenv("DATA_DIR", str(Path(__file__).resolve().parent / "data"))).resolve()
    )

    # AI 执行模式: "cloud" | "local" | "auto"
    ai_mode: str = Field(default_factory=_get_ai_mode_env)

    # 默认云端 LLM 参数（实际密钥由每个 API 账号在自己的租户库独立配置）
    server_llm_base_url: str = Field(
        default_factory=lambda: os.getenv(
            "SERVER_LLM_BASE_URL",
            os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1"),
        ).rstrip("/")
    )
    server_llm_api_key: str = Field(
        default_factory=lambda: os.getenv("SERVER_LLM_API_KEY", os.getenv("LLM_API_KEY", "")).strip()
    )
    server_llm_model: str = Field(
        default_factory=lambda: os.getenv("SERVER_LLM_MODEL", os.getenv("LLM_MODEL", "deepseek-chat")).strip()
    )

    # 系统版本与发布清单检查（只读检查更新与发布说明；在线一键更新已停用）
    server_version: str = Field(default_factory=lambda: os.getenv("SERVER_VERSION", SERVER_VERSION))
    github_repo: str = "zxxhz/LearnFlow"
    # 组件发布清单所在基地址（默认读取 main 分支的 server-updates/version.json 等，
    # 不依赖 GitHub Releases API 或桌面 Release 翻页）
    update_manifest_base_url: str = Field(
        default_factory=lambda: os.getenv(
            "UPDATE_MANIFEST_BASE_URL",
            "https://raw.githubusercontent.com/zxxhz/LearnFlow/main",
        ).strip().rstrip("/")
    )
    max_relay_body_bytes: int = Field(
        default_factory=lambda: int(os.getenv("MAX_RELAY_BODY_BYTES", str(50 * 1024 * 1024)))
    )
    max_proxy_body_bytes: int = Field(
        default_factory=lambda: int(os.getenv("MAX_PROXY_BODY_BYTES", str(25 * 1024 * 1024)))
    )


settings = Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)

