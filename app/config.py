"""运行配置：所有路径与开关都可用环境变量覆盖（便于 Docker / 测试）。"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("HEATING_DATA_DIR", str(BASE_DIR / "app" / "data")))
DB_PATH = Path(os.getenv("HEATING_DB_PATH", str(BASE_DIR / "data" / "heating.db")))

DATABASE_URL = os.getenv("HEATING_DATABASE_URL", f"sqlite:///{DB_PATH}")

# 启动时若库为空，是否自动导入 app/data 下的样例规则与答卷。
AUTO_SEED = os.getenv("AUTO_SEED", "1") == "1"

# 是否开放 /api/admin/reset-demo（试跑脚本用于重复演示；生产应置 0）。
ALLOW_RESET = os.getenv("ALLOW_RESET", "1") == "1"

API_TITLE = "供暖调查跳题补访 API"
API_VERSION = "1.1.0"
