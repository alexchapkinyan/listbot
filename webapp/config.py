import os
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config as bot_config

BASE_DIR = bot_config.BASE_DIR
WEBAPP_URL: str = bot_config.WEBAPP_URL

API_PORT: int = int(os.getenv("API_PORT", "8000"))
API_HOST: str = os.getenv("API_HOST", "0.0.0.0")

TELEGRAM_BOT_TOKEN: str = bot_config.TELEGRAM_BOT_TOKEN
ALLOWED_USER_IDS: set[int] = set(bot_config.ALLOWED_USER_IDS)
