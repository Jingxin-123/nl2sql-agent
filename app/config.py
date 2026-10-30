"""应用配置：基于 pydantic-settings 从 .env 读取。"""
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # LLM（火山方舟 / DeepSeek 等兼容 OpenAI 接口的服务）
    llm_api_key: str = ""
    llm_base_url: str = "https://ark.cn-beijing.volces.com/api/v3"
    llm_model: str = "deepseek-v3"

    # MySQL 运行时只读账号
    db_host: str = "127.0.0.1"
    db_port: int = 3306
    db_user: str = "nl2sql_readonly"
    db_password: str = "nl2sql_readonly_pwd"
    db_name: str = "nl2sql_demo"

    # 初始化用管理员账号（仅 init_db 脚本使用）
    db_admin_user: str = "root"
    db_admin_password: str = ""

    # 运行参数
    max_result_rows: int = 1000
    execute_timeout: int = 10
    max_repair_attempts: int = 2
    max_agent_steps: int = 8

    # 缓存（Redis 不可用时自动降级为无缓存）
    redis_url: str = "redis://127.0.0.1:6379/0"
    cache_ttl: int = 3600

    # 鉴权（AUTH_PASS 为空则关闭鉴权，方便本地开发）
    jwt_secret: str = ""
    jwt_expire_seconds: int = 86400  # 1 天
    auth_user: str = "admin"
    auth_pass: str = ""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )


settings = Settings()
