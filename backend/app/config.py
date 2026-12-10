"""应用全局配置模块：从 backend/.env 自动加载环境变量并提供默认值。"""

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

# 项目后端根目录与本地 SQLite 数据存储目录
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)


class Settings(BaseSettings):
    """系统运行配置（支持 .env 文件与系统环境变量覆盖）。"""

    google_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    workday_start: str = "09:00"
    workday_end: str = "18:30"
    # 业务数据库（任务、日程时间块、个人工作习惯）
    db_path: str = str(DATA_DIR / "work_assistant.db")
    # LangGraph 状态机持久化数据库（用于保存 HITL 审批挂起时的线程状态）
    checkpoint_db_path: str = str(DATA_DIR / "langgraph_checkpoints.db")

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
