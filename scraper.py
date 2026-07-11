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

BASE_URL = "https://www.list.am"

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

async def _scrape_flaresolverr(url: str, proxy: Optional[str], return_cookies: bool = False) -> tuple:
    """Route request through a FlareSolverr container to handle Turnstile JS."""
    import os as _os
    import json as _json

    cookies_file = str(config.BASE_DIR / "playwright_cookies.json")
    fs_cookies = []
    if _os.path.exists(cookies_file):
        try:
            with open(cookies_file, "r") as f:
                fs_cookies = _json.load(f)
        except Exception as e:
            logger.debug("[FlareSolverr] Failed to load local cookies: %s", e)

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
                "domain": c.get("domain", ".list.am"),
                "path": c.get("path", "/"),
            }
            for c in fs_cookies
        ]

    if proxy:
        payload["proxy"] = {"url": proxy}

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

async def _scrape_playwright(url: str, proxy: Optional[str]) -> tuple[int, str]:
    """Launch headless browser, simulate human loading, wait for page elements."""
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
        
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 800},
            locale="en-US",
            timezone_id="Asia/Yerevan",
        )
        
        # Load local cookies
        import os as _os
        import json as _json
        cookies_file = str(config.BASE_DIR / "playwright_cookies.json")
        if _os.path.exists(cookies_file):
            try:
                with open(cookies_file, "r") as f:
                    local_cookies = _json.load(f)
                    if local_cookies:
                        pw_cookies = [
                            {
                                "name": c["name"],
                                "value": c["value"],
                                "domain": c.get("domain", ".list.am"),
                                "path": c.get("path", "/"),
                            }
                            for c in local_cookies
                        ]
                        await context.add_cookies(pw_cookies)
                        logger.debug("[Playwright] Injected %d cookies into context.", len(pw_cookies))
            except Exception as e:
                logger.debug("[Playwright] Failed to load local cookies: %s", e)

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
        await context.close()
        await browser.close()
        
        return status_code, html


# ── Engine 3: curl_cffi TLS Impersonation ──────────────────────────────────────

async def _scrape_curl_cffi(url: str, proxy: Optional[str]) -> tuple[int, str]:
    """Direct HTTP request using Chrome TLS fingerprinted client."""
    import os as _os
    import json as _json

    proxies = {"http": proxy, "https": proxy} if proxy else None
    
    cookies_file = str(config.BASE_DIR / "playwright_cookies.json")
    fs_cookies = []
    if _os.path.exists(cookies_file):
        try:
            with open(cookies_file, "r") as f:
                fs_cookies = _json.load(f)
        except Exception as e:
            logger.debug("[curl_cffi] Failed to load local cookies: %s", e)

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
            
            _sess = await _db.get_listam_session(user_id)
            if _sess:
                cookies = _json.loads(_sess.cookies_json)
                names = {c.get("name", "") for c in cookies}
                if ("u" in names or "st" in names) and "cf_clearance" in names:
                    logger.info("[Scraper] Found valid session for user %d. Attempting direct bypass...", user_id)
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
                status, html = await _scrape_flaresolverr(url, proxy)
            
            # 2. Playwright (Second Priority/Local Fallback)
            else:
                logger.info("[Scraper] Using Playwright Stealth Browser Engine")
                status, html = await _scrape_playwright(url, proxy)

                
            if _is_blocked(status, html):
                logger.warning(
                    "[Scraper] Cloudflare / block page detected (HTTP %d). Re-trying after backoff...",
                    status
                )
                
                # If both FlareSolverr and Playwright fail, try curl_cffi as a rapid backup
                if not config.FLARESOLVERR_URL:
                    logger.info("[Scraper] Attempting curl_cffi backup request...")
                    try:
                        status, html = await _scrape_curl_cffi(url, proxy)
                        if not _is_blocked(status, html):
                            items = _parse_html(html)
                            if items:
                                logger.info("[Scraper] curl_cffi backup succeeded!")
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
    return []


def _extract_timestamp_from_html(html: str) -> str:
    """Parse an item detail page's HTML and return formatted timestamp strings (supports AM/RU/EN)."""
    soup = BeautifulSoup(html, "lxml")
    # Try footer div first, then full-page text
    footer = soup.find('div', class_='footer')
    text = footer.get_text(separator=' ', strip=True) if footer else ""
    if not text:
        text = soup.get_text(separator=' ', strip=True)

    # Multi-lingual regex patterns matching posted and updated times
    posted_pattern = r"(?:Տեղադրված է|Размещено|Posted)\s*([\d\.\s,:]+|այսօր,\s*[\d:]+|сегодня,\s*[\d:]+|today,\s*[\d:]+|երեկ,\s*[\d:]+|вчера,\s*[\d:]+|yesterday,\s*[\d:]+)"
    updated_pattern = r"(?:Թարմացվել է|Обновлено|Updated)\s*([\d\.\s,:]+|այսօր,\s*[\d:]+|сегодня,\s*[\d:]+|today,\s*[\d:]+|երեկ,\s*[\d:]+|вчера,\s*[\d:]+|yesterday,\s*[\d:]+)"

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
            return ""
        soup = BeautifulSoup(r.text, "lxml")

        # Primary: href="tel:XXXXXXX" — most reliable
        tel_links = soup.select("a[href^='tel:']")
        numbers = []
        for a in tel_links:
            raw = a.get("href", "").replace("tel:", "").strip()
            if raw and re.match(r"[\d\+\(\)]{6,}", raw):
                numbers.append(raw)

        if numbers:
            # Format nicely: local 0XX-XX-XX-XX  →  +374 XX XXXXXX
            formatted = []
            for n in numbers:
                digits = re.sub(r"\D", "", n)
                if digits.startswith("0") and len(digits) == 9:
                    n = f"+374 {digits[1:3]} {digits[3:6]}-{digits[6:]}"
                elif digits.startswith("374") and len(digits) == 11:
                    n = f"+{digits[:3]} {digits[3:5]} {digits[5:8]}-{digits[8:]}"
                formatted.append(n)
            return " / ".join(formatted)

        # Fallback: visible text inside .phone-number elements
        text_el = soup.select_one(".phone-number-section, .phone-number, .phn")
        if text_el:
            text = text_el.get_text(strip=True)
            m = re.search(r"[\d\(\)\+\-\s]{7,18}", text)
            if m:
                return m.group(0).strip()

    except Exception as e:
        logger.debug("[Scraper] Phone fetch failed for %s: %s", listing_id, e)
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



async def scrape_item_details(listing_id: str) -> tuple[str, str]:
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
            status, html = await _scrape_flaresolverr(url, proxy)
        else:
            status, html = await _scrape_playwright(url, proxy)
            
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


async def scrape_item_details_with_auth(listing_id: str, user_id: int) -> tuple[str, str]:
    """
    Fetch timestamp + phone for an individual listing using the user's stored
    List.am session cookies via Playwright.

    This is the auth-aware version called from the main alert loop. It:
      1. Gets the timestamp via the fast curl_cffi path (no auth needed).
      2. Uses Playwright + stored cookies to click the phone reveal button
         and extract the phone number reliably.

    Falls back to the non-auth scrape_item_details() if no session exists.
    """
    import json as _json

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

    # ── Step 2: Load stored cookies for this user ─────────────────────────────
    stored_cookies: list = []
    stored_ua: str = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
    )
    has_session = False

    if user_id:
        try:
            import database as _db
            _sess = await _db.get_listam_session(user_id)
            if _sess:
                stored_cookies = _json.loads(_sess.cookies_json)
                if _sess.user_agent:
                    stored_ua = _sess.user_agent
                has_session = True
                logger.debug("[Scraper] Auth phone: loaded %d cookies for user %d", len(stored_cookies), user_id)
        except Exception as ce:
            logger.warning("[Scraper] Auth phone: could not load session for user %d: %s", user_id, ce)

    if not has_session:
        # No stored session — fall back to unauthenticated fast path for phone
        logger.debug("[Scraper] No session for user %d, using unauthenticated phone fetch", user_id)
        _, phone = await scrape_item_details(listing_id)
        return timestamp, phone

    # ── Step 3: Use Playwright with stored cookies to get phone ───────────────
    pw_cookies = []
    for c in stored_cookies:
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

    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            context = await browser.new_context(
                user_agent=stored_ua,
                viewport={"width": 1280, "height": 800},
                locale="hy-AM",
                timezone_id="Asia/Yerevan",
            )
            await context.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                "window.chrome={runtime:{}};"
            )
            if pw_cookies:
                await context.add_cookies(pw_cookies)

            page = await context.new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=35000)
                await asyncio.sleep(2.0)

                phone_selectors = [
                    "a[href^='tel:']",
                    "a.phone",
                    ".phone-link",
                    "a.callbtn",
                    ".callbtn",
                    ".phn a",
                ]

                # Check if phone already visible
                phone_found = False
                for sel in phone_selectors:
                    try:
                        el = await page.query_selector(sel)
                        if el:
                            href = await el.get_attribute("href") or ""
                            txt  = (await el.inner_text()).strip()
                            raw = href.replace("tel:", "").strip() if "tel:" in href else txt
                            if raw and re.search(r"[\d\+]{7,}", raw):
                                digits = re.sub(r"\D", "", raw)
                                phone = _format_phone_digits(digits)
                                phone_found = True
                                break
                    except Exception:
                        pass

                # Click call button if not found
                if not phone_found:
                    for btn_sel in ["a.phone", ".callbtn", "[class*='call']", "[class*='phone']"]:
                        try:
                            btn = await page.query_selector(btn_sel)
                            if btn:
                                await btn.scroll_into_view_if_needed()
                                if await btn.is_visible():
                                    await btn.click(force=True)
                                    await asyncio.sleep(2.5)
                                    break
                        except Exception:
                            pass

                    for sel in phone_selectors + [".phone-number", ".phn"]:
                        try:
                            el = await page.query_selector(sel)
                            if el:
                                href = await el.get_attribute("href") or ""
                                txt  = (await el.inner_text()).strip()
                                raw = href.replace("tel:", "").strip() if "tel:" in href else txt
                                if raw and re.search(r"[\d\+]{7,}", raw):
                                    digits = re.sub(r"\D", "", raw)
                                    phone = _format_phone_digits(digits)
                                    phone_found = True
                                    break
                        except Exception:
                            pass

                # Fallback: scan page source for tel: links
                if not phone_found:
                    try:
                        content = await page.content()
                        tel_matches = re.findall(r'tel:([\d\+\-\(\)\s]{7,18})', content)
                        if tel_matches:
                            digits = re.sub(r"\D", "", tel_matches[0].strip())
                            phone = _format_phone_digits(digits)
                    except Exception:
                        pass

                logger.info(
                    "[Scraper] Auth details for %s: ts=%s phone=%s",
                    listing_id, timestamp, phone or "n/a"
                )

            except Exception as page_exc:
                logger.error("[Scraper] Auth Playwright page error for %s: %s", listing_id, page_exc)
            finally:
                await context.close()
                await browser.close()

    except Exception as pw_exc:
        logger.error("[Scraper] Auth Playwright launch failed for %s: %s", listing_id, pw_exc)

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
    ts, _ = await scrape_item_details(listing_id)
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

