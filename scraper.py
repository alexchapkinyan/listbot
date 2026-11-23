"""
scraper.py — Dynamic Multi-Engine Scraper for list.am.

Engines Supported:
  1. FLARESOLVERR (Recommended for Docker):
     Routes queries through an external FlareSolverr instance to solve
     Cloudflare JS/CAPTCHA challenges automatically.
  2. PLAYWRIGHT (Stealth Headless Browser):
     Launches a stealth Chromium browser context and waits for page elements.
  3. CURL_CFFI (Fallback TLS-impersonation Client):
     Fast, low-resource HTTP client that mimics Chrome's JA3/JA4 TLS handshake.
"""

import asyncio
import datetime
import logging
import random
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urljoin

import aiohttp
from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession
from playwright.async_api import async_playwright, TimeoutError as PWTimeout

import config

import database as _db

logger = logging.getLogger(__name__)

if config.FLARESOLVERR_URL:
    try:
        from urllib.parse import urlparse
        _fs_url = urlparse(config.FLARESOLVERR_URL)
        _masked_url = f"{_fs_url.scheme}://{_fs_url.hostname}:{_fs_url.port}" if _fs_url.hostname else "***"
        logger.debug("[Scraper] Startup config.FLARESOLVERR_URL is SET: %s", _masked_url)
    except Exception:
        logger.debug("[Scraper] Startup config.FLARESOLVERR_URL is SET: ***")
else:
    logger.debug("[Scraper] Startup config.FLARESOLVERR_URL is NOT SET")

_BROWSER_CONCURRENCY = asyncio.Semaphore(2)

BASE_URL = "https://www.list.am"

async def _safe_close_playwright(context, browser) -> None:
    """Safely close a Playwright context and browser, swallowing exceptions."""
    if context is not None:
        try:
            await context.close()
        except Exception:
            pass
    if browser is not None:
        try:
            await browser.close()
        except Exception:
            pass


# ── Consecutive FlareSolverr failure tracker (per user_id) ───────────────────
_flaresolverr_failures: dict[int, int] = {}
_flaresolverr_lock: asyncio.Lock = asyncio.Lock()
_fs_high_failure_alerted: list[bool] = [False]


async def _send_admin_fs_alert(fail_count: int) -> None:
    """Send one-off admin alert when FlareSolverr failure count passes the high threshold."""
    msg = (
        f"\u26a0\ufe0f Scraping-\u0568 {fail_count}+ \u0570\u0561\u057b\u0578\u0580\u0564\u0561\u056f\u0561\u0576 "
        f"cycle-\u0578\u0582\u0574 \u0571\u0561\u056d\u0578\u0572\u057e\u0565\u056c \u0567 "
        f"\u2014 \u057d\u057f\u0578\u0582\u0563\u0565\u0584 FlareSolverr container-\u0568\u0589"
    )
    try:
        async with aiohttp.ClientSession() as s:
            url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage"
            await s.post(url, json={
                "chat_id": config.ADMIN_CHAT_ID,
                "text": msg,
                "parse_mode": "HTML",
            })
        logger.critical("[Scraper] Admin alerted: FS failure count reached %d.", fail_count)
    except Exception as e:
        logger.error("[Scraper] Failed to send admin FS alert: %s", e)

async def flaresolverr_failures_for_user(user_id: int) -> int:
    """Return the consecutive FlareSolverr failure count for a given user."""
    async with _flaresolverr_lock:
        return _flaresolverr_failures.get(user_id, 0)

async def reset_flaresolverr_failures(user_id: int) -> None:
    """Reset the consecutive failure counter for a user."""
    async with _flaresolverr_lock:
        _flaresolverr_failures[user_id] = 0

async def _inc_flaresolverr_failures(user_id: int) -> int:
    """Atomically increment and return the new failure count."""
    async with _flaresolverr_lock:
        _flaresolverr_failures[user_id] = _flaresolverr_failures.get(user_id, 0) + 1
        return _flaresolverr_failures[user_id]

# ── Data model ────────────────────────────────────────────────────────────────

@dataclass
class ListingItem:
    listing_id: str
    title:      str
    price:      str
    link:       str
    image_url:  str
    timestamp:  str


# ── Proxy support ─────────────────────────────────────────────────────────────

class ProxyCycler:
    """Cycles through a list of proxy strings."""
    def __init__(self, proxies: list[str]) -> None:
        self._proxies = proxies
        self._idx     = 0

    def has_proxies(self) -> bool:
        return bool(self._proxies)

    def current(self) -> Optional[str]:
        return self._proxies[self._idx] if self._proxies else None

    def rotate(self) -> Optional[str]:
        if not self._proxies:
            return None
        self._idx = (self._idx + 1) % len(self._proxies)
        logger.info("[Proxy] Rotated to: %s", self._proxies[self._idx].split("@")[-1])
        return self.current()


proxy_cycler = ProxyCycler(config.PROXY_LIST)


# ── Cloudflare Block Detection Heuristics ─────────────────────────────────────

_CF_BLOCK_TITLE_MARKERS = [
    "just a moment...",
    "attention required!",
    "ddos-guard",
    "cloudflare",
]


def _is_cloudflare_challenge(html: str) -> bool:
    """
    True if the HTML page represents a Cloudflare turnstile or block.
    Checks page title and specific challenge form elements.
    """
    # Legit list.am pages are usually large (>80KB) and have Armenian text
    if len(html) > 100_000 and "հայտարարություն" in html:
        return False

    low = html.lower()
    # Check title tag content
    title_match = re.search(r"<title>(.*?)</title>", low)
    if title_match:
        title_text = title_match.group(1).strip()
        if any(marker in title_text for marker in _CF_BLOCK_TITLE_MARKERS):
            return True

    # Check common CF challenge markers
    cf_markers = [
        "cf-browser-verification",
        "cf_chl_opt",
        "checking if the site connection is secure",
        "ray id:",
    ]
    return any(marker in low for marker in cf_markers)


def _is_blocked(status: int, html: str) -> bool:
    return status in (403, 429, 503) or _is_cloudflare_challenge(html)


# ── HTML parsing logic ────────────────────────────────────────────────────────

def _extract_id(href: str) -> Optional[str]:
    m = re.search(r"/item/(\d+)", href)
    return m.group(1) if m else None


def _parse_html(html: str) -> list[ListingItem]:
    soup = BeautifulSoup(html, "lxml")
    items: list[ListingItem] = []
    seen:  set[str]          = set()

    # list.am list-view selectors
    cards = soup.select("div.dl a")
    if not cards:
        cards = soup.select("div.gl a")
    if not cards:
        cards = soup.find_all("a", href=re.compile(r"/item/\d+"))

    for card in cards:
        href = card.get("href", "")
        if "/item/" not in href:
            continue

        lid = _extract_id(href)
        if not lid or lid in seen:
            continue
        seen.add(lid)

        clean_href = href.split("?")[0]
        full_link = clean_href if clean_href.startswith("http") else urljoin(BASE_URL, clean_href)

        # ── Agency filter ────────────────────────────────────────────────────
        # Match on visible text, not on a specific (unstable) CSS class.
        # list.am has silently renamed the agency class before (.ge4 → .ge3),
        # breaking the filter with zero errors. Text is far more stable.
        card_text = card.get_text(" ", strip=True)
        if "Գործակալ" in card_text or "Agency" in card_text:
            logger.debug("[Scraper] Skipping agency listing %s", lid)
            continue

        # Title
        title_el = (
            card.select_one(".dltitle .pt")
            or card.select_one(".dltitle")
            or card.select_one(".at")
            or card.select_one(".title")
            or card.select_one("h3")
        )
        title = title_el.get_text(strip=True) if title_el else "N/A"

        # Price
        price_el = card.select_one(".p")
        price = price_el.get_text(strip=True) if price_el else "N/A"

        # Location/Attributes
        loc_el = card.select_one(".at")
        location = loc_el.get_text(strip=True) if loc_el else ""

        if location and location not in title:
            display_title = f"{title} — {location}"
        else:
            display_title = title

        # Relative timestamp
        ts_el = card.select_one(".d, .date, time, .dldate")
        timestamp = ts_el.get_text(strip=True) if ts_el else ""

        # Image
        img = card.select_one("img")
        img_src = ""
        if img:
            img_src = img.get("src") or img.get("data-src") or img.get("data-lazy-src") or ""
            if img_src.startswith("//"):
                img_src = "https:" + img_src
            elif img_src.startswith("/"):
                img_src = BASE_URL + img_src

        items.append(ListingItem(
            listing_id=lid,
            title=display_title,
            price=price,
            link=full_link,
            image_url=img_src,
            timestamp=timestamp,
        ))

    return items


# ── Engine 1: FlareSolverr ────────────────────────────────────────────────────

async def _scrape_flaresolverr(url: str, proxy: Optional[str], return_cookies: bool = False, user_id: int = 0) -> tuple:
    """Route request through a FlareSolverr container to handle Turnstile JS."""
    payload = {
        "cmd": "request.get",
        "url": url,
        "maxTimeout": 60000,
    }

    if proxy:
        payload["proxy"] = {"url": proxy}

    async with _BROWSER_CONCURRENCY:
        async with aiohttp.ClientSession() as session:
            async with session.post(config.FLARESOLVERR_URL, json=payload, timeout=70) as resp:
                data = await resp.json()
                if data.get("status") == "ok":
                    solution = data.get("solution", {})
                    status_code = solution.get("status", 200)
                    html = solution.get("response", "")
                    cookies = solution.get("cookies", [])
                    if return_cookies:
                        return status_code, html, cookies
                    return status_code, html
                else:
                    err_msg = data.get("message", "Unknown FlareSolverr error")
                    logger.error("[FlareSolverr] Failed request: %s", err_msg)
                    if return_cookies:
                        return 500, "", []
                    return 500, ""
        

# ── Engine 2: Playwright Stealth Browser ──────────────────────────────────────

async def _scrape_playwright(url: str, proxy: Optional[str], user_id: int = 0) -> tuple[int, str]:
    """Launch headless browser with session health monitoring and auto-cleanup."""
    for attempt in range(2):
        browser = None
        context = None

        try:
            async with _BROWSER_CONCURRENCY:
                async with async_playwright() as p:
                    launch_args = [
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-blink-features=AutomationControlled",
                        "--disable-web-security",
                    ]

                    # Use proper proxy config dict for playwright
                    pw_proxy = None
                    if proxy:
                        from urllib.parse import urlparse
                        parsed = urlparse(proxy)
                        pw_proxy = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
                        if parsed.username:
                            pw_proxy["username"] = parsed.username
                        if parsed.password:
                            pw_proxy["password"] = parsed.password

                    browser = await p.chromium.launch(
                        headless=True,
                        args=launch_args,
                        proxy=pw_proxy
                    )

                    # ── Load per-user storage_state from DB ──────────────────────
                    loaded_cookies = []
                    if user_id:
                        try:
                            storage_json = await _db.get_user_storage_state(config.ADMIN_CHAT_ID)
                            if storage_json:
                                import json as _json
                                parsed = _json.loads(storage_json)
                                pw_cookies = []
                                for c in parsed.get("cookies", []):
                                    entry = {
                                        "name": c.get("name", ""),
                                        "value": c.get("value", ""),
                                        "domain": c.get("domain", ".list.am"),
                                        "path": c.get("path", "/"),
                                    }
                                    if c.get("httpOnly"):
                                        entry["httpOnly"] = True
                                    if c.get("secure"):
                                        entry["secure"] = True
                                    pw_cookies.append(entry)
                                loaded_cookies = (_json.loads(storage_json) if storage_json else {})
                                logger.debug("[Playwright] Loaded storage_state for admin (%d cookies).", len(pw_cookies))
                        except Exception as e:
                            logger.debug("[Playwright] Failed to load storage_state for user %d: %s", user_id, e)

                    # ── Create context with storage state if available ───────────
                    if loaded_cookies and loaded_cookies.get("cookies"):
                        context = await browser.new_context(
                            storage_state=loaded_cookies,
                            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                            viewport={"width": 1280, "height": 800},
                            locale="en-US",
                            timezone_id="Asia/Yerevan",
                        )
                    else:
                        context = await browser.new_context(
                            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                            viewport={"width": 1280, "height": 800},
                            locale="en-US",
                            timezone_id="Asia/Yerevan",
                        )

                    # Inject standard stealth scripts
                    await context.add_init_script("""
                        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                        window.chrome = { runtime: {} };
                    """)

                    page = await context.new_page()

                    # Open page and wait
                    response = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    status_code = response.status if response else 200

                    # Wait for dynamic CF Turnstile / elements
                    await asyncio.sleep(random.uniform(3.0, 6.0))

                    # Scroll down slightly to trigger lazy-loads & simulate human activity
                    await page.mouse.wheel(0, 400)
                    await asyncio.sleep(random.uniform(1.0, 2.5))

                    html = await page.content()

                    await _safe_close_playwright(context, browser)

                    return status_code, html

        except Exception as exc:
            await _safe_close_playwright(context, browser)
            logger.error(
                "[Playwright] Browser error for user %d (attempt %d): %s",
                user_id, attempt + 1, exc,
            )
            if attempt == 0:
                await asyncio.sleep(2)
                continue
            return 0, ""

    return 0, ""


# ── Engine 3: curl_cffi TLS Impersonation ──────────────────────────────────────

async def _scrape_curl_cffi(url: str, proxy: Optional[str], user_id: int = 0) -> tuple[int, str]:
    """Direct HTTP request using Chrome TLS fingerprinted client."""
    proxies = {"http": proxy, "https": proxy} if proxy else None

    async with AsyncSession(impersonate="chrome124") as session:
        # Pre-warm homepage session cookies
        await session.get(BASE_URL, timeout=15, proxies=proxies)
        await asyncio.sleep(random.uniform(1.5, 3.0))

        headers = {
            "Accept-Language": "en-US,en;q=0.9,hy;q=0.8",
            "Referer": BASE_URL + "/",
        }
        resp = await session.get(url, headers=headers, timeout=20, proxies=proxies)
        return resp.status_code, resp.text


# ── Unified Scraping Coordinator ──────────────────────────────────────────────

async def scrape_listings(url: str, user_id: int | None = None) -> list[ListingItem]:
    """Scrapes list.am with configured engines and returns parsed listings."""
    backoff = config.CF_BACKOFF_BASE
    
    for attempt in range(1, config.CF_MAX_RETRIES + 1):
        proxy = proxy_cycler.current()
        logger.info(
            "[Scraper] Attempt %d/%d — Proxy: %s",
            attempt, config.CF_MAX_RETRIES, proxy.split("@")[-1] if proxy else "direct"
        )
        
        try:
            # 1. FlareSolverr (First Priority if URL is configured)
            if config.FLARESOLVERR_URL:
                logger.info("[Scraper] Using FlareSolverr Engine: %s", config.FLARESOLVERR_URL)
                try:
                    status, html = await _scrape_flaresolverr(url, proxy, user_id=user_id or 0)
                except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
                    logger.error("[Scraper] FlareSolverr connection error: %s", exc)
                    status, html = 0, ""
            
            # 2. Playwright (Second Priority/Local Fallback)
            else:
                logger.info("[Scraper] Using Playwright Stealth Browser Engine")
                status, html = await _scrape_playwright(url, proxy, user_id=user_id or 0)

                
            if _is_blocked(status, html):
                logger.warning(
                    "[Scraper] Cloudflare / block page detected (HTTP %d). Re-trying after backoff...",
                    status
                )
                
                # If both FlareSolverr and Playwright fail, try curl_cffi as a rapid backup
                if not config.FLARESOLVERR_URL:
                    logger.info("[Scraper] Attempting curl_cffi backup request...")
                    try:
                        status, html = await _scrape_curl_cffi(url, proxy, user_id=user_id or 0)
                        if not _is_blocked(status, html):
                            items = _parse_html(html)
                            if items:
                                logger.info("[Scraper] curl_cffi backup succeeded!")
                                if user_id:
                                    await reset_flaresolverr_failures(user_id)
                                _fs_high_failure_alerted[0] = False
                                return items
                    except Exception as e:
                        logger.debug("[Scraper] curl_cffi backup failed: %s", e)

                proxy_cycler.rotate()
                logger.info("[Scraper] Backing off for %.1f seconds...", backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, config.CF_BACKOFF_MAX)
                continue
                
            # Parse listings
            items = _parse_html(html)
            if items:
                logger.info("[Scraper] Successful cycle. Parsed %d listings.", len(items))
                if user_id:
                    await reset_flaresolverr_failures(user_id)
                _fs_high_failure_alerted[0] = False
                return items
            else:
                logger.warning("[Scraper] Successful fetch but parsed 0 items. Page structure might have changed.")
                # Return empty list or fallback to next attempt
                
        except Exception as exc:
            logger.error("[Scraper] Exception in cycle: %s", exc, exc_info=True)
            proxy_cycler.rotate()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, config.CF_BACKOFF_MAX)
            
    logger.error("[Scraper] Failed to fetch target URL after %d attempts.", config.CF_MAX_RETRIES)
    
    # ── Consecutive-failure guard (lock-protected) ─────────────────────────
    if user_id:
        fail_count = await _inc_flaresolverr_failures(user_id)
        logger.warning(
            "[Scraper] FlareSolverr consecutive-failure count for user %d: %d.",
            user_id, fail_count,
        )
        if fail_count >= 20:
            if not _fs_high_failure_alerted[0]:
                _fs_high_failure_alerted[0] = True
                asyncio.create_task(_send_admin_fs_alert(fail_count))
            logger.critical(
                "[Scraper] FlareSolverr consecutive-failure count for user %d reached %d. "
                "FlareSolverr container may be down.",
                user_id, fail_count,
            )
    return []


def is_timestamp_recent(timestamp_str: str, max_age_minutes: int = 6) -> bool:
    """
    Check if the timestamp string indicates a listing updated or posted in the last 6 minutes.
    Supports AM/RU/EN time strings (e.g. "Տեղադրված՝ 01.07.2026, 20:29").
    """
    if not timestamp_str or timestamp_str == "N/A":
        return False

    # Extract the latest part (updated is preferred over posted)
    latest_part = ""
    if "Թարմացված՝" in timestamp_str:
        latest_part = timestamp_str.split("Թարմացված՝")[-1].strip()
    elif "Տեղադրված՝" in timestamp_str:
        latest_part = timestamp_str.split("Տեղադրված՝")[-1].strip()
    else:
        latest_part = timestamp_str.strip()

    latest_part = latest_part.split("|")[0].strip()
    latest_part_lower = latest_part.lower()

    # Yerevan timezone is UTC+4
    yerevan_tz = datetime.timezone(datetime.timedelta(hours=4))
    now = datetime.datetime.now(yerevan_tz)

    target_dt = None

    try:
        # Check today keywords
        is_today = any(kw in latest_part_lower for kw in ["այսօր", "сегодня", "today"])
        # Check yesterday keywords
        is_yesterday = any(kw in latest_part_lower for kw in ["երեկ", "вчера", "yesterday"])

        if is_today:
            time_match = re.search(r"(\d{1,2}):(\d{2})", latest_part)
            if time_match:
                h, m = int(time_match.group(1)), int(time_match.group(2))
                target_dt = datetime.datetime.combine(now.date(), datetime.time(h, m)).replace(tzinfo=yerevan_tz)
        elif is_yesterday:
            time_match = re.search(r"(\d{1,2}):(\d{2})", latest_part)
            if time_match:
                h, m = int(time_match.group(1)), int(time_match.group(2))
                yesterday = now - datetime.timedelta(days=1)
                target_dt = datetime.datetime.combine(yesterday.date(), datetime.time(h, m)).replace(tzinfo=yerevan_tz)
        elif "," in latest_part:
            # Format: "01.07.2026, 20:29"
            dt_part = latest_part.strip()
            target_dt = datetime.datetime.strptime(dt_part, "%d.%m.%Y, %H:%M").replace(tzinfo=yerevan_tz)
        else:
            # Format: "01.07.2026" (no time specified)
            date_match = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", latest_part)
            if date_match:
                day, month, year = map(int, date_match.groups())
                parsed_date = datetime.date(year, month, day)
                if parsed_date == now.date():
                    return True
                else:
                    return False
    except Exception as e:
        logger.warning("[Timestamp] Error parsing timestamp part %r: %s", latest_part, e)
        return False

    if target_dt:
        diff = now - target_dt
        diff_seconds = diff.total_seconds()
        # Allow listings up to max_age_minutes (default 6 mins) old, and allow future listings up to 1 hour (server clock differences)
        if -3600 <= diff_seconds <= (max_age_minutes * 60):
            return True
        else:
            return False

    return False


def get_posted_timestamp(timestamp_str: str) -> str:
    """
    Extract only the original posted date from a timestamp string.
    Ignores 'updated' / 'Թարմացված' parts.

    Example:
        "Տեղադրված՝ 24.02.2026 | Թարմացված՝ 17.08.2026, 12:20"
        → "Տեղադրված՝ 24.02.2026"

        "Տեղադրված՝ 21.08.2026, 14:30"
        → "Տեղադրված՝ 21.08.2026, 14:30"
    """
    if not timestamp_str or timestamp_str == "N/A":
        return timestamp_str

    # Extract only the "Տեղադրված" part, stop at "|" if present
    if "Տեղադրված՝" in timestamp_str:
        posted_part = timestamp_str.split("Տեղադրված՝")[1].split("|")[0].strip()
        return f"Տեղադրված՝ {posted_part}"

    return timestamp_str
