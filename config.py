"""
config.py — Central configuration loader.
All secrets are read from environment variables (via .env file).
"""

import os
import logging
from pathlib import Path
from dotenv import load_dotenv

# ── Load .env ────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# ── Telegram ──────────────────────────────────────────────────────────────────
TELEGRAM_BOT_TOKEN: str = os.environ["TELEGRAM_BOT_TOKEN"]
ADMIN_CHAT_ID: int = int(os.environ["ADMIN_CHAT_ID"])

# Users who are permanently pre-approved (never need an invite token).
# The Admin ID is always included; add any other permanent IDs here.
ALLOWED_USER_IDS: list[int] = [6886560403, 6392471143]

# ── Scraper target ────────────────────────────────────────────────────────────
# Default: Real estate (Apartments for rent) — override via /set_url command
DEFAULT_TARGET_URL: str = os.getenv(
    "TARGET_URL",
    "https://www.list.am/category/56",
)

# ── Database ──────────────────────────────────────────────────────────────────
# SQLite (default) — override with postgresql+asyncpg://... for Postgres
DATABASE_URL: str = os.getenv(
    "DATABASE_URL",
    f"sqlite+aiosqlite:///{BASE_DIR / 'listbot.db'}",
)

# ── Proxy pool ────────────────────────────────────────────────────────────────
# Comma-separated list of proxies.
# Formats supported:
#   http://user:pass@host:port
#   socks5://user:pass@host:port
#   http://host:port
_raw_proxies: str = os.getenv("PROXIES", "")
PROXY_LIST: list[str] = [p.strip() for p in _raw_proxies.split(",") if p.strip()]

# ── Timing (seconds) ──────────────────────────────────────────────────────────
SCRAPE_DELAY_MIN: float = float(os.getenv("SCRAPE_DELAY_MIN", "45"))
SCRAPE_DELAY_MAX: float = float(os.getenv("SCRAPE_DELAY_MAX", "90"))

# Back-off on Cloudflare block: wait this many seconds before retrying
CF_BACKOFF_BASE: float = float(os.getenv("CF_BACKOFF_BASE", "120"))
CF_BACKOFF_MAX: float  = float(os.getenv("CF_BACKOFF_MAX",  "900"))
CF_MAX_RETRIES: int    = int(os.getenv("CF_MAX_RETRIES",    "5"))

# ── DB maintenance ────────────────────────────────────────────────────────────
DB_CLEANUP_DAYS: int = int(os.getenv("DB_CLEANUP_DAYS", "7"))

# ── Browser / Playwright ──────────────────────────────────────────────────────
HEADLESS: bool = os.getenv("HEADLESS", "true").lower() in ("1", "true", "yes")

# ── FlareSolverr ──────────────────────────────────────────────────────────────
# URL to FlareSolverr service (e.g. http://flaresolverr:8191/v1)
FLARESOLVERR_URL: str | None = os.getenv("FLARESOLVERR_URL")

# ── WebApp / Telegram Mini App ───────────────────────────────────────────────
# Public HTTPS URL where the Mini App frontend + API are reachable.
WEBAPP_URL: str = (os.getenv("WEBAPP_URL") or "http://localhost:8000").strip()

# ── Standard User-Agent ──────────────────────────────────────────────────────
# Used consistently across curl_cffi, Playwright, and FlareSolverr requests
# to avoid fingerprint mismatches that trigger Cloudflare challenges.
STANDARD_UA: str = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)

# ── Logging ───────────────────────────────────────────────────────────────────
LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    force=True,
)
