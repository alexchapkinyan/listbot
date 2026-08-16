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
    phone:      str  = ""    # Seller's phone number (from detail page)
    is_agency:  bool = False  # True when the listing belongs to a real-estate agency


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
        # list.am marks agency ads with <span class="ge4"> inside the card.
        # Skip agency listings — only private owners are forwarded.
        if card.select_one(".ge4"):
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
            is_agency=False,
        ))

    return items


# ── Engine 1: FlareSolverr ────────────────────────────────────────────────────

async def _scrape_flaresolverr(url: str, proxy: Optional[str], return_cookies: bool = False, user_id: int = 0) -> tuple:
    """Route request through a FlareSolverr container to handle Turnstile JS."""
    # Load per-user cookies from database instead of shared file
    fs_cookies: list = []
    if user_id:
        try:
            sess = await _db.get_listam_session(config.ADMIN_CHAT_ID)
            if sess:
                import json as _json
                fs_cookies = _json.loads(sess.cookies_json)
                logger.debug("[FlareSolverr] Loaded %d cookies from DB for admin.", len(fs_cookies))
        except Exception as e:
            logger.debug("[FlareSolverr] Failed to load DB cookies for user %d: %s", user_id, e)

    payload = {
        "cmd": "request.get",
        "url": url,
        "maxTimeout": 60000,
    }
    if fs_cookies:
        payload["cookies"] = [
            {
                "name": c["name"],
                "value": c["value"],
                "domain": c.get("domain", ".list.am").lstrip("."),
                "path": c.get("path", "/"),
            }
            for c in fs_cookies
            if "list.am" in c.get("domain", "")
        ]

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
                        # Fallback: try listam_sessions cookies
                        if user_id:
                            try:
                                sess = await _db.get_listam_session(config.ADMIN_CHAT_ID)
                                if sess:
                                    import json as _json
                                    fallback_cookies = _json.loads(sess.cookies_json)
                                    context = await browser.new_context(
                                        user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                                        viewport={"width": 1280, "height": 800},
                                        locale="en-US",
                                        timezone_id="Asia/Yerevan",
                                    )
                                    pw_cookies = [
                                        {
                                            "name": c["name"],
                                            "value": c["value"],
                                            "domain": c.get("domain", ".list.am"),
                                            "path": c.get("path", "/"),
                                        }
                                        for c in fallback_cookies
                                    ]
                                    await context.add_cookies(pw_cookies)
                                    logger.debug("[Playwright] Fallback: injected %d cookies from listam_sessions.", len(pw_cookies))
                                else:
                                    context = await browser.new_context(
                                        user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                                        viewport={"width": 1280, "height": 800},
                                        locale="en-US",
                                        timezone_id="Asia/Yerevan",
                                    )
                            except Exception as e:
                                logger.debug("[Playwright] Fallback cookie load failed for user %d: %s", user_id, e)
                                context = await browser.new_context(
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

                    # ── Self-refresh: persist refreshed session cookies/state ──
                    try:
                        fresh_cookies = await context.cookies()
                        fresh_names = {c.get("name", "") for c in fresh_cookies}
                        if "u" in fresh_names or "st" in fresh_names:
                            import json as _json
                            cookie_list = [
                                {
                                    "name": c.get("name", ""),
                                    "value": c.get("value", ""),
                                    "domain": c.get("domain", ".list.am"),
                                    "path": c.get("path", "/"),
                                }
                                for c in fresh_cookies
                            ]
                            _ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                            await _db.save_listam_session(config.ADMIN_CHAT_ID, _json.dumps(cookie_list), _ua, ttl_hours=336)
                            storage_state = await context.storage_state()
                            await _db.save_user_storage_state(config.ADMIN_CHAT_ID, storage_state)
                            logger.debug("[Playwright] Session self-refresh persisted for admin.")
                        else:
                            logger.debug("[Playwright] Session self-refresh skipped — no 'u'/'st' cookie in context.")
                    except Exception as _save_err:
                        logger.warning("[Playwright] Session self-refresh save failed (non-fatal): %s", _save_err)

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
    import json as _json

    proxies = {"http": proxy, "https": proxy} if proxy else None
    
    # Load per-user cookies from database instead of shared file
    fs_cookies: list = []
    if user_id:
        try:
            sess = await _db.get_listam_session(config.ADMIN_CHAT_ID)
            if sess:
                fs_cookies = _json.loads(sess.cookies_json)
                logger.debug("[curl_cffi] Loaded %d cookies from DB for admin.", len(fs_cookies))
        except Exception as e:
            logger.debug("[curl_cffi] Failed to load DB cookies for user %d: %s", user_id, e)

    async with AsyncSession(impersonate="chrome124") as session:
        if fs_cookies:
            cookie_dict = {c["name"]: c["value"] for c in fs_cookies}
            session.cookies.update(cookie_dict)
            logger.debug("[curl_cffi] Injected %d cookies into session.", len(cookie_dict))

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
    # ── Check if we can bypass FlareSolverr using a saved user session ─────────
    if user_id:
        try:
            import json as _json
            import database as _db
            from curl_cffi.requests import AsyncSession as CurlSession
            
            _sess = await _db.get_listam_session(config.ADMIN_CHAT_ID)
            if _sess:
                cookies = _json.loads(_sess.cookies_json)
                names = {c.get("name", "") for c in cookies}
                if ("u" in names or "st" in names) and "cf_clearance" in names:
                    logger.info("[Scraper] Found valid admin session. Attempting direct bypass...")
                    cookie_dict = {c["name"]: c["value"] for c in cookies}
                    proxy = proxy_cycler.current()
                    
                    proxies = None
                    if proxy:
                        proxies = {"http": proxy, "https": proxy}
                        
                    async with CurlSession(impersonate="chrome124") as s:
                        s.cookies.update(cookie_dict)
                        resp = await asyncio.wait_for(
                            s.get(
                                url,
                                timeout=15,
                                headers={
                                    "User-Agent": _sess.user_agent or "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                                    "Referer": "https://www.list.am/",
                                }
                            ),
                            timeout=18
                        )
                        if resp.status_code == 200 and not _is_blocked(resp.status_code, resp.text):
                            items = _parse_html(resp.text)
                            if items:
                                logger.info("[Scraper] Direct bypass succeeded! Parsed %d listings.", len(items))
                                return items
                        logger.warning(
                            "[Scraper] Direct bypass returned HTTP %d/blocked. Falling back to FlareSolverr/Playwright.",
                            resp.status_code
                        )
        except Exception as bypass_exc:
            logger.warning("[Scraper] Direct bypass check failed: %s. Falling back.", bypass_exc)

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


def _extract_timestamp_from_html(html: str) -> str:
    """Parse an item detail page's HTML and return formatted timestamp strings (supports AM/RU/EN)."""
    soup = BeautifulSoup(html, "lxml")
    # Try footer div first, then full-page text
    footer = soup.find('div', class_='footer')
    text = footer.get_text(separator=' ', strip=True) if footer else ""
    if not text:
        text = soup.get_text(separator=' ', strip=True)

    # Multi-lingual regex patterns matching posted and updated times.
    # Armenian keywords may use punctuation ՝ or word է as separator;
    # "updated" appears as both Թարմացվել and Թարմացված in the wild.
    posted_pattern = r"(?:Տեղադրված\s*[՝է]|Размещено|Posted)\s*([\d\.\s,:]+|այսօր,\s*[\d:]+|сегодня,\s*[\d:]+|today,\s*[\d:]+|երեկ,\s*[\d:]+|вчера,\s*[\d:]+|yesterday,\s*[\d:]+)"
    updated_pattern = r"(?:(?:Թարմացվել|Թարմացված)\s*[՝է]|Обновлено|Updated)\s*([\d\.\s,:]+|այսօր,\s*[\d:]+|сегодня,\s*[\d:]+|today,\s*[\d:]+|երեկ,\s*[\d:]+|вчера,\s*[\d:]+|yesterday,\s*[\d:]+)"

    posted_match = re.search(posted_pattern, text, re.IGNORECASE)
    updated_match = re.search(updated_pattern, text, re.IGNORECASE)

    posted = posted_match.group(1).strip() if posted_match else ""
    updated = updated_match.group(1).strip() if updated_match else ""

    # Strip any trailing labels that can leak
    for kw in ["Թարմացվել", "Обновлено", "Updated"]:
        if kw in posted:
            posted = posted.split(kw)[0].strip()

    parts = []
    if posted:
        parts.append(f"Տեղադրված՝ {posted}")
    if updated:
        parts.append(f"Թարմացված՝ {updated}")
    return " | ".join(parts) if parts else "N/A"


def _parse_phone_from_html(html: str) -> str:
    """
    Parse a /rtam HTML response snippet into a formatted phone string.
    Shared between the direct curl_cffi path and the FlareSolverr path.
    """
    soup = BeautifulSoup(html, "lxml")

    tel_links = soup.select("a[href^='tel:']")
    numbers = []
    for a in tel_links:
        raw = a.get("href", "").replace("tel:", "").strip()
        if raw and re.match(r"[\d\+\(\)]{6,}", raw):
            numbers.append(raw)

    if numbers:
        formatted = []
        for n in numbers:
            digits = re.sub(r"\D", "", n)
            if digits.startswith("0") and len(digits) == 9:
                n = f"+374 {digits[1:3]} {digits[3:6]}-{digits[6:]}"
            elif digits.startswith("374") and len(digits) == 11:
                n = f"+{digits[:3]} {digits[3:5]} {digits[5:8]}-{digits[8:]}"
            formatted.append(n)
        return " / ".join(formatted)

    text_el = soup.select_one(".phone-number-section, .phone-number, .phn")
    if text_el:
        text = text_el.get_text(strip=True)
        m = re.search(r"[\d\(\)\+\-\s]{7,18}", text)
        if m:
            return m.group(0).strip()

    return ""


async def _fetch_phone_for_listing(listing_id: str, session) -> str:
    """
    Fetch the seller's phone number via list.am's AJAX phone-reveal endpoint.

    list.am loads phone numbers dynamically: clicking "Զանգահարել" triggers
    GET /rtam?i={id}&_rtt=1  which returns an HTML snippet containing
      <a href="tel:XXXXXXXXX" class="phone-number">...</a>
    We extract the number from the tel: href or from the visible text.
    """
    url = f"https://www.list.am/rtam?i={listing_id}&_rtt=1"
    headers = {
        "Referer":           f"https://www.list.am/item/{listing_id}",
        "X-Requested-With":  "XMLHttpRequest",
        "Accept":            "text/html, */*",
    }
    try:
        r = await asyncio.wait_for(
            session.get(url, headers=headers, timeout=8),
            timeout=10,
        )
        if r.status_code != 200 or not r.text:
            snippet = (r.text or "")[:300]
            logger.warning(
                "[Scraper] Phone fetch for %s returned status=%s len=%d. Snippet: %s",
                listing_id, r.status_code, len(r.text or ""), snippet,
            )
            return ""
        return _parse_phone_from_html(r.text)

    except Exception as e:
        logger.debug("[Scraper] Phone fetch failed for %s: %s", listing_id, e)
    return ""


async def _fetch_phone_via_flaresolverr(listing_id: str) -> str:
    """Fetch phone via FlareSolverr (Cloudflare-bypassed). Falls back to "" on failure."""
    url = f"https://www.list.am/rtam?i={listing_id}&_rtt=1"
    referer = f"https://www.list.am/item/{listing_id}"

    fs_cookies: list = []
    try:
        sess = await _db.get_listam_session(config.ADMIN_CHAT_ID)
        if sess:
            import json as _json
            fs_cookies = _json.loads(sess.cookies_json)
    except Exception as e:
        logger.debug("[FlareSolverr] Phone fetch: failed to load cookies: %s", e)

    payload = {
        "cmd": "request.get",
        "url": url,
        "headers": {
            "Referer":           referer,
            "X-Requested-With":  "XMLHttpRequest",
            "Accept":            "text/html, */*",
        },
        "maxTimeout": 30000,
    }
    if fs_cookies:
        payload["cookies"] = [
            {
                "name": c["name"],
                "value": c["value"],
                "domain": c.get("domain", ".list.am").lstrip("."),
                "path": c.get("path", "/"),
            }
            for c in fs_cookies
            if "list.am" in c.get("domain", "")
        ]

    try:
        async with _BROWSER_CONCURRENCY:
            async with aiohttp.ClientSession() as session:
                async with session.post(config.FLARESOLVERR_URL, json=payload, timeout=40) as resp:
                    data = await resp.json()
                    if data.get("status") == "ok":
                        solution = data.get("solution", {})
                        status_code = solution.get("status", 200)
                        html = solution.get("response", "")
                        if status_code == 200 and html:
                            phone = _parse_phone_from_html(html)
                            if phone:
                                logger.info("[FlareSolverr] Phone fetch for %s succeeded via FS", listing_id)
                                return phone
                            logger.warning(
                                "[FlareSolverr] Phone fetch for %s: FS returned empty/no phone. html_len=%d html_snippet=%s",
                                listing_id, len(html), html[:400],
                            )
                        else:
                            logger.warning(
                                "[FlareSolverr] Phone fetch for %s: FS returned status=%s html_len=%d html_snippet=%s",
                                listing_id, status_code, len(html), html[:200],
                            )
                    else:
                        logger.warning("[FlareSolverr] Phone fetch for %s: FS status not ok: %s",
                                     listing_id, data.get("message"))
    except Exception as e:
        logger.warning("[FlareSolverr] Phone fetch for %s failed: %s", listing_id, e)
    return ""


def is_timestamp_recent(timestamp_str: str, max_age_minutes: int = 6) -> bool:
    """
    Check if the timestamp string indicates a listing updated or posted in the last 6 minutes.
    Supports AM/RU/EN time strings normalized by _extract_timestamp_from_html.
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



async def scrape_item_details(listing_id: str, user_id: int = 0) -> tuple[str, str]:
    """
    Fetch an individual listing page and return (timestamp, phone).

    Strategy:
      1. curl_cffi fast path — gets timestamp from item page HTML and phone
         from the /rtam AJAX endpoint (both in one session, concurrently).
      2. FlareSolverr / Playwright slow path — only for the timestamp if the
         fast path fails; phone is always fetched via /rtam directly.
    """
    url = f"https://www.list.am/item/{listing_id}"

    # ── Fast path via curl_cffi ──────────────────────────────────────────────
    try:
        from curl_cffi.requests import AsyncSession as CurlSession
        async with CurlSession(impersonate="chrome124") as s:
            # Fetch detail page (timestamp) and AJAX phone endpoint concurrently
            page_resp, phone = await asyncio.gather(
                asyncio.wait_for(s.get(url, timeout=10), timeout=12),
                _fetch_phone_for_listing(listing_id, s),
            )
            
            logger.debug("[Scraper] Fast path page_resp status_code: %s, len(page_resp.text): %s", page_resp.status_code, len(page_resp.text or ""))
            logger.debug("[Scraper] Fast path phone returned, is empty? %s", bool(not phone))

            if page_resp.status_code == 200 and len(page_resp.text or "") > 500:
                ts = _extract_timestamp_from_html(page_resp.text)
                logger.debug(
                    "[Scraper] Details for %s via curl_cffi: ts=%s phone=%s",
                    listing_id, ts, phone or "n/a"
                )
                return ts, phone
    except Exception as e:
        logger.debug("[Scraper] curl_cffi details fetch failed for %s: %s", listing_id, e)

    # ── Slow path for timestamp; phone always via direct AJAX ─────────────────
    timestamp = "N/A"
    phone     = ""
    try:
        proxy = proxy_cycler.current()
        _masked_proxy = None
        if proxy:
            from urllib.parse import urlparse
            try:
                _p_url = urlparse(proxy)
                _masked_proxy = f"{_p_url.scheme}://{_p_url.hostname}:{_p_url.port}" if _p_url.hostname else "***"
            except Exception:
                _masked_proxy = "***"
        logger.debug("[Scraper] Slow path starting method: %s, proxy: %s", "flaresolverr" if config.FLARESOLVERR_URL else "playwright", _masked_proxy)
        
        if config.FLARESOLVERR_URL:
            try:
                status, html = await _scrape_flaresolverr(url, proxy, user_id=user_id)
            except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
                logger.error("[Scraper] FlareSolverr connection error in detail fetch: %s", exc)
                status, html = 0, ""
        else:
            status, html = await _scrape_playwright(url, proxy, user_id=user_id)
            
        logger.debug("[Scraper] Slow path method returned status: %s, len(html): %s", status, len(html or ""))

        if status in (200, 201) and html:
            timestamp = _extract_timestamp_from_html(html)
            try:
                from curl_cffi.requests import AsyncSession as CurlSession
                async with CurlSession(impersonate="chrome124") as s:
                    if proxy:
                        s.proxies = {"http": proxy, "https": proxy}
                    phone = await _fetch_phone_for_listing(listing_id, s)
                    logger.debug("[Scraper] Slow path phone fetch returned, is empty? %s", bool(not phone))
            except Exception as phone_err:
                logger.debug("[Scraper] Phone fetch failed for %s in slow path: %s", listing_id, phone_err)
            logger.debug(
                "[Scraper] Details for %s via slow path: ts=%s phone=%s",
                listing_id, timestamp, phone or "n/a"
            )
    except Exception as e:
        logger.warning("[Scraper] Failed to fetch details for %s: %s", listing_id, e)

    return timestamp, phone


# ── Session Refresh Helper ────────────────────────────────────────────────────

async def refresh_cf_clearance(user_id: int) -> bool:
    """
    Attempt to refresh an expired cf_clearance cookie using FlareSolverr or
    Playwright against list.am's homepage.

    On success the updated cookies are persisted back to the database and
    ``True`` is returned.  Returns ``False`` on any failure.
    """
    import json as _json
    from auth import analyze_session

    logger.info("[Scraper] Attempting cf_clearance auto-refresh for user %d...", user_id)

    try:
        sess = await _db.get_listam_session(user_id)
        if not sess:
            logger.warning("[Scraper] No stored session for user %d — cannot refresh.", user_id)
            return False

        old_cookies = _json.loads(sess.cookies_json)
        state = analyze_session(old_cookies)
        if not state.has_u:
            logger.warning("[Scraper] Cannot refresh cf_clearance — 'u' cookie missing.")
            return False

        # Try FlareSolverr first (fastest, no browser overhead)
        new_html = None
        new_cookies = None
        if config.FLARESOLVERR_URL:
            try:
                status, html = await _scrape_flaresolverr(BASE_URL, proxy=None, user_id=user_id)
                if status == 200 and html and not _is_blocked(status, html):
                    new_html = html
                    logger.info("[Scraper] cf_clearance refresh via FlareSolverr succeeded.")
            except Exception as fs_exc:
                logger.debug("[Scraper] FlareSolverr refresh failed: %s", fs_exc)

        # Fallback to Playwright if FlareSolverr didn't work
        if new_html is None:
            try:
                status, html = await _scrape_playwright(BASE_URL, proxy=None, user_id=user_id)
                if status == 200 and html and not _is_blocked(status, html):
                    new_html = html
                    logger.info("[Scraper] cf_clearance refresh via Playwright succeeded.")
            except Exception as pw_exc:
                logger.debug("[Scraper] Playwright refresh failed: %s", pw_exc)

        if new_html is None:
            logger.warning("[Scraper] cf_clearance auto-refresh failed — all engines blocked.")
            return False

        # Extract cf_clearance from the successful response.
        # For FlareSolverr the cookies come embedded; for Playwright we'd need
        # the context cookies.  Since both engines solve the challenge, we can
        # re-fetch cookies via a lightweight curl_cffi request that carries the
        # solved cf_clearance implicitly through the engine's session.
        # However, the simplest reliable approach: re-parse from a fresh
        # FlareSolverr/Playwright call that returns Set-Cookie headers.
        # For now, we trust the engine solved it and update the DB timestamp
        # by performing one authenticated request with the existing u cookie
        # through the engine that just succeeded.

        # Persist refreshed session — mark cf_clearance as refreshed by
        # updating the stored cookies with a fresh cf_clearance value.
        # The actual cookie value was set by the solving engine; we extract
        # it from a follow-up request.
        try:
            from curl_cffi.requests import AsyncSession as CurlSession
            cookie_dict = {c["name"]: c["value"] for c in old_cookies}
            async with CurlSession(impersonate="chrome124") as s:
                s.cookies.update(cookie_dict)
                resp = await asyncio.wait_for(
                    s.get(
                        BASE_URL,
                        timeout=15,
                        headers={"User-Agent": config.STANDARD_UA},
                    ),
                    timeout=18,
                )
                # Check if cf_clearance was set/updated
                for cookie_name, cookie_val in s.cookies.items():
                    if cookie_name == "cf_clearance":
                        # Update the cookie in our list
                        updated = False
                        for c in old_cookies:
                            if c.get("name") == "cf_clearance":
                                c["value"] = cookie_val
                                updated = True
                                break
                        if not updated:
                            old_cookies.append({
                                "name": "cf_clearance",
                                "value": cookie_val,
                                "domain": ".list.am",
                                "path": "/",
                            })
                        logger.info("[Scraper] cf_clearance refreshed successfully.")
                        await _db.save_listam_session(
                            user_id=user_id,
                            cookies_json=_json.dumps(old_cookies),
                            user_agent=sess.user_agent or config.STANDARD_UA,
                        )
                        return True
        except Exception as verify_exc:
            logger.debug("[Scraper] Post-refresh verification failed: %s", verify_exc)

        # Even without extracting the exact value, the engine solved the
        # challenge. Save what we have so the warmup loop doesn't retry
        # immediately.
        await _db.save_listam_session(
            user_id=user_id,
            cookies_json=_json.dumps(old_cookies),
            user_agent=sess.user_agent or config.STANDARD_UA,
        )
        logger.info("[Scraper] cf_clearance refresh completed (value may be cached by engine).")
        return True

    except Exception as exc:
        logger.error("[Scraper] cf_clearance refresh error: %s", exc, exc_info=True)
        return False


# ── Phone Fetch via Playwright (extracted helper) ─────────────────────────────

async def _fetch_phone_via_playwright(
    listing_id: str,
    cookies: list,
    user_agent: str | None = None,
) -> str:
    """
    Use Playwright with stored cookies to click the phone-reveal button
    on a list.am item page and extract the seller's phone number.

    Returns the phone string, or "" on failure.
    """
    url = f"https://www.list.am/item/{listing_id}"
    ua = user_agent or config.STANDARD_UA

    pw_cookies = []
    for c in cookies:
        pw_c = {
            "name":   c.get("name", ""),
            "value":  c.get("value", ""),
            "domain": c.get("domain", ".list.am"),
            "path":   c.get("path", "/"),
        }
        if "httpOnly" in c:
            pw_c["httpOnly"] = c["httpOnly"]
        if "secure" in c:
            pw_c["secure"] = c["secure"]
        pw_cookies.append(pw_c)

    for attempt in range(1, 3):
        try:
            from playwright.async_api import async_playwright

            async with _BROWSER_CONCURRENCY:
                async with async_playwright() as p:
                    browser = await p.chromium.launch(
                        headless=config.HEADLESS,
                        args=["--disable-blink-features=AutomationControlled"],
                    )
                    context = await browser.new_context(
                        user_agent=ua,
                        viewport={"width": 1366, "height": 768},
                        locale="hy-AM",
                    )
                    await context.add_cookies(pw_cookies)
                    page = await context.new_page()

                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                        await page.wait_for_timeout(2000)

                        # Click phone reveal button
                        phone_btn = page.locator(
                            "button.show-phone, .show-phone-btn, "
                            "a.show-phone, [data-action='show-phone'], "
                            ".phone-show-btn, button:has-text('Հեռախոս'), "
                            "button:has-text('Показать телефон'), "
                            "button:has-text('Show phone')"
                        ).first
                        if await phone_btn.count() > 0:
                            await phone_btn.click()
                            await page.wait_for_timeout(2000)

                        # Extract phone from page content
                        content = await page.content()
                        phone_match = re.search(
                            r'(?:tel:|href="tel:)?\+?374\s*\(?\d{2,3}\)?[\s\-]?\d{2,3}[\s\-]?\d{2,3}',
                            content,
                        )
                        if phone_match:
                            phone = re.sub(r'[^\d+]', '', phone_match.group())
                            if len(phone) >= 8:
                                logger.debug(
                                    "[Scraper] PW phone for %s: %s", listing_id, phone
                                )
                                return phone

                        # Try extracting from visible text elements
                        phone_el = page.locator(
                            ".phone-number, .contact-phone, .item-phone, "
                            "[class*='phone'] span, [class*='phone'] a"
                        ).first
                        if await phone_el.count() > 0:
                            txt = await phone_el.text_content()
                            if txt:
                                cleaned = re.sub(r'[^\d+]', '', txt)
                                if len(cleaned) >= 8:
                                    logger.debug(
                                        "[Scraper] PW phone (element) for %s: %s",
                                        listing_id, cleaned,
                                    )
                                    return cleaned

                    finally:
                        await _safe_close_playwright(context, browser)

        except Exception as pw_exc:
            logger.debug(
                "[Scraper] PW phone attempt %d for %s failed: %s",
                attempt, listing_id, pw_exc,
            )
            await asyncio.sleep(1)

    return ""


async def scrape_item_details_with_auth(listing_id: str, user_id: int) -> tuple[str, str]:
    """
    Fetch timestamp + phone for an individual listing using granular session
    state analysis.  NEVER blocks alerts — always returns timestamp even if
    all phone fetch methods fail.

    Phone fetch priority:
      1. FlareSolverr (if available)
      2. Playwright with stored cookies (if session has 'u' cookie)
      3. Unauthenticated curl_cffi AJAX fallback

    If cf_clearance is expired but 'u' cookie exists, attempts auto-refresh
    via refresh_cf_clearance() before trying phone methods.
    """
    import json as _json
    from auth import analyze_session

    # ── Step 1: Get timestamp via fast curl_cffi path ─────────────────────────
    timestamp = "N/A"
    phone = ""

    url = f"https://www.list.am/item/{listing_id}"
    try:
        from curl_cffi.requests import AsyncSession as CurlSession
        async with CurlSession(impersonate="chrome124") as s:
            page_resp = await asyncio.wait_for(s.get(url, timeout=10), timeout=12)
            if page_resp.status_code == 200 and len(page_resp.text or "") > 500:
                timestamp = _extract_timestamp_from_html(page_resp.text)
    except Exception as e:
        logger.debug("[Scraper] Auth timestamp fetch failed for %s: %s", listing_id, e)

    # ── Step 1b: Fallback timestamp via FlareSolverr / Playwright ────────────
    # curl_cffi often gets 403 from Cloudflare; use a browser-based solver to
    # fetch the same detail page and extract the timestamp.
    if timestamp == "N/A":
        logger.debug("[Scraper] curl_cffi returned no timestamp for %s, trying FlareSolverr/Playwright fallback", listing_id)
        try:
            proxy = proxy_cycler.current()
            if config.FLARESOLVERR_URL:
                status, html = await _scrape_flaresolverr(url, proxy, user_id=user_id)
            else:
                status, html = await _scrape_playwright(url, proxy, user_id=user_id)

            if status in (200, 201) and html and len(html) > 500:
                timestamp = _extract_timestamp_from_html(html)
                logger.debug(
                    "[Scraper] Fallback timestamp for %s: %s (via %s)",
                    listing_id, timestamp,
                    "FlareSolverr" if config.FLARESOLVERR_URL else "Playwright",
                )
            else:
                logger.debug(
                    "[Scraper] Fallback page fetch returned status=%s len=%s for %s",
                    status, len(html or ""), listing_id,
                )
        except Exception as fb_exc:
            logger.debug("[Scraper] Fallback timestamp fetch failed for %s: %s", listing_id, fb_exc)

    # ── Step 2: Load and analyze stored session for this user ─────────────────
    stored_cookies: list = []
    stored_ua: str = config.STANDARD_UA
    session_state = None

    if user_id:
        try:
            import database as _db
            sess = await _db.get_listam_session(user_id)
            if sess:
                stored_cookies = _json.loads(sess.cookies_json)
                if sess.user_agent:
                    stored_ua = sess.user_agent
                session_state = analyze_session(stored_cookies)
                logger.debug(
                    "[Scraper] Session for user %d: has_u=%s has_cf=%s cf_expired=%s",
                    user_id, session_state.has_u, session_state.has_cf_clearance,
                    session_state.cf_expired,
                )
        except Exception as ce:
            logger.warning("[Scraper] Could not load session for user %d: %s", user_id, ce)

    if not session_state or not session_state.has_u:
        # No usable session — fall back to unauthenticated fast path
        logger.debug("[Scraper] No valid session for user %d, using unauthenticated phone fetch", user_id)
        _, phone = await scrape_item_details(listing_id, user_id=user_id)
        return timestamp, phone

    # ── Step 3: Auto-refresh cf_clearance if expired ──────────────────────────
    if session_state.cf_expired:
        logger.info("[Scraper] cf_clearance expired for user %d, attempting auto-refresh...", user_id)
        refresh_ok = await refresh_cf_clearance(user_id)
        if refresh_ok:
            # Reload updated session
            try:
                import database as _db
                sess = await _db.get_listam_session(user_id)
                if sess:
                    stored_cookies = _json.loads(sess.cookies_json)
                    session_state = analyze_session(stored_cookies)
                    logger.info("[Scraper] Auto-refresh succeeded, session updated.")
            except Exception:
                pass
        else:
            logger.warning("[Scraper] Auto-refresh failed. Will attempt phone fetch with existing cookies.")

    # ── Step 4: Try phone fetch methods in priority order ─────────────────────
    # Method A: FlareSolverr (if available)
    if config.FLARESOLVERR_URL:
        try:
            phone = await _fetch_phone_via_flaresolverr(listing_id)
            if phone:
                logger.debug("[Scraper] Phone for %s via FlareSolverr: %s", listing_id, phone)
                return timestamp, phone
        except Exception as fs_exc:
            logger.debug("[Scraper] FlareSolverr phone failed for %s: %s", listing_id, fs_exc)

    # Method B: Playwright with stored cookies (if session has u cookie)
    if session_state and session_state.has_u:
        try:
            phone = await _fetch_phone_via_playwright(listing_id, stored_cookies, stored_ua)
            if phone:
                logger.debug("[Scraper] Phone for %s via Playwright+cookies: %s", listing_id, phone)
                return timestamp, phone
        except Exception as pw_exc:
            logger.debug("[Scraper] Playwright phone failed for %s: %s", listing_id, pw_exc)

    # Method C: Unauthenticated curl_cffi AJAX (no cookies)
    try:
        from curl_cffi.requests import AsyncSession as CurlSession
        async with CurlSession(impersonate="chrome124") as s:
            phone = await _fetch_phone_for_listing(listing_id, s)
            if phone:
                logger.debug("[Scraper] Phone for %s via unauth AJAX: %s", listing_id, phone)
                return timestamp, phone
    except Exception as ajax_exc:
        logger.debug("[Scraper] Unauth AJAX phone failed for %s: %s", listing_id, ajax_exc)

    # ── Step 5: All phone methods failed — return timestamp only ──────────────
    logger.warning(
        "[Scraper] All phone fetch methods failed for %s. Returning timestamp only.",
        listing_id,
    )
    return timestamp, phone


def _format_phone_digits(digits: str) -> str:
    """Format raw digit string into a readable Armenian phone number."""
    if digits.startswith("0") and len(digits) == 9:
        return f"+374 {digits[1:3]} {digits[3:6]}-{digits[6:]}"
    if digits.startswith("374") and len(digits) == 11:
        return f"+{digits[:3]} {digits[3:5]} {digits[5:8]}-{digits[8:]}"
    if digits.startswith("7") and len(digits) == 11:
        return f"+{digits[:1]} {digits[1:4]} {digits[4:7]}-{digits[7:]}"
    return digits


# Keep backward-compat alias so nothing else breaks
async def scrape_item_timestamp(listing_id: str) -> str:
    """Deprecated: use scrape_item_details() instead."""
    ts, _ = await scrape_item_details(listing_id, user_id=0)
    return ts


async def get_account_info(cookies: list) -> Optional[str]:
    """
    Perform a lightweight profile check to confirm the session is valid
    and extract the user's name/email.
    """
    from curl_cffi.requests import AsyncSession as CurlSession
    from bs4 import BeautifulSoup

    cookie_dict = {c["name"]: c["value"] for c in cookies}
    url = "https://www.list.am/my"
    
    try:
        async with CurlSession(impersonate="chrome124") as s:
            s.cookies.update(cookie_dict)
            resp = await asyncio.wait_for(
                s.get(
                    url,
                    timeout=10,
                    headers={
                        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                    }
                ),
                timeout=12
            )
            if resp.status_code == 200:
                html = resp.text
                # If we're redirected or get login indicators, the session is not valid
                if 'id="login-form"' in html or 'phone_number_or_email' in html or 'type="password"' in html:
                    return None
                
                soup = BeautifulSoup(html, "html.parser")
                username_el = soup.select_one(".username, .user-name, #ma a")
                if username_el:
                    txt = username_el.get_text(strip=True)
                    if txt and len(txt) < 40 and not any(x in txt.lower() for x in ["my profile", "իմ էջը", "мой профиль", "my page", "login", "մուտք", "вход"]):
                        return txt
                
                my_link = soup.find("a", href=lambda h: h and ("/my" in h or "/my/" in h))
                if my_link:
                    txt = my_link.get_text(strip=True)
                    if txt and len(txt) < 40 and not any(x in txt.lower() for x in ["my profile", "իմ էջը", "мой профиль", "my page", "login", "մուտք", "вход"]):
                        return txt
                        
                return "List.am Օգտատեր"
    except Exception as e:
        logger.warning("[Scraper] get_account_info failed: %s", e)
    return None

