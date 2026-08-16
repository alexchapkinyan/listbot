"""
pdf_brochure.py — White-label PDF brochure generator for real-estate listings.

Generates a clean A4 PDF with:
  - DejaVuSans for full Armenian/Unicode rendering
  - No header placeholders or List.am branding
  - 2-column image grid (bottom 8% cropped to remove watermarks)
  - Full structured specs table instead of raw description
"""

import asyncio
import io
import logging
import os
import random
import re
from pathlib import Path
from typing import Optional

from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession

import config
from scraper import _scrape_flaresolverr, _fetch_phone_for_listing, _safe_close_playwright

logger = logging.getLogger(__name__)


# ── DejaVuSans font ───────────────────────────────────────────────────────────

def _is_valid_ttf(path: str) -> bool:
    """Return True if the file starts with a known TrueType/OpenType magic header."""
    _MAGIC = {
        b"\x00\x01\x00\x00",  # TrueType
        b"OTTO",               # CFF OpenType
        b"true",               # Apple TrueType
        b"typ1",               # PostScript
        b"ttcf",               # TrueType Collection
    }
    try:
        with open(path, "rb") as f:
            header = f.read(4)
        return header in _MAGIC
    except Exception:
        return False


def _download_dejavu(dest: Path) -> str | None:
    """Download a guaranteed binary DejaVuSans.ttf to dest. Returns path or None."""
    import urllib.request
    import ssl
    urls = [
        "https://raw.githubusercontent.com/at-fonts/dejavu-sans/master/DejaVuSans.ttf",
        "https://cdn.jsdelivr.net/npm/dejavu-fonts-ttf@2.37.3/ttf/DejaVuSans.ttf",
        "https://unpkg.com/dejavu-fonts-ttf@2.37.3/ttf/DejaVuSans.ttf",
    ]
    context = ssl._create_unverified_context()
    for url in urls:
        try:
            logger.info("Downloading DejaVuSans.ttf from %s …", url)
            with urllib.request.urlopen(url, context=context) as response:
                with open(str(dest), "wb") as out_file:
                    out_file.write(response.read())
            if dest.exists() and _is_valid_ttf(str(dest)):
                logger.info("Font downloaded and validated: %s", dest)
                return str(dest.absolute())
            elif dest.exists():
                logger.warning("Downloaded font from %s is invalid — removing.", url)
                dest.unlink(missing_ok=True)
        except Exception as e:
            logger.warning("Font download from %s failed: %s", url, e)
    return None


def _find_dejavu_font() -> str:
    _TTF_FILENAME = "DejaVuSans.ttf"

    # 1. Collect candidate paths — prefer local cwd first, then Docker /app
    local_paths = [
        Path(_TTF_FILENAME),
        Path(__file__).parent / _TTF_FILENAME,
        Path("/app") / _TTF_FILENAME,
    ]

    for p in local_paths:
        if p.exists():
            if _is_valid_ttf(str(p)):
                return str(p.absolute())
            else:
                logger.warning("Corrupt font file found at %s — deleting and re-downloading.", p)
                try:
                    p.unlink()
                except Exception:
                    pass

    # 2. Check fpdf2 package bundled fonts
    try:
        import fpdf
        pkg_dir = Path(fpdf.__file__).parent
        for c in [
            pkg_dir / "fonts" / _TTF_FILENAME,
            pkg_dir / "fonts" / "dejavu-sans" / _TTF_FILENAME,
        ]:
            if c.exists() and _is_valid_ttf(str(c)):
                return str(c)
    except Exception:
        pass

    # 3. System font directories
    for s in [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/DejaVuSans.ttf",
        "/Library/Fonts/DejaVuSans.ttf",
    ]:
        if os.path.exists(s) and _is_valid_ttf(s):
            return s

    # 4. Download — pick writable destination dynamically
    logger.info("DejaVuSans.ttf not found or corrupted — downloading…")
    if os.path.exists("/app") and os.access("/app", os.W_OK):
        dest = Path("/app") / _TTF_FILENAME
    else:
        dest = Path(_TTF_FILENAME)   # local cwd (venv on Mac)

    result_path = _download_dejavu(dest)
    if result_path:
        return result_path

    raise FileNotFoundError("DejaVuSans.ttf not found and all download attempts failed.")


# Spec groups are now parsed natively from listing page HTML containers and headers.


# ── Phone formatter ──────────────────────────────────────────────────────────

def _format_phone(digits: str) -> str:
    """
    Normalise a raw digit string into a human-readable Armenian phone number.
    Handles +374 country code and 8-digit local formats.
    """
    d = digits.lstrip("+")
    if d.startswith("374") and len(d) >= 11:
        d = d[3:]
    if len(d) == 8:
        return f"+374 {d[:2]} {d[2:5]} {d[5:]}"
    return "+" + digits if not digits.startswith("+") else digits


async def _update_db_phone_for_listing(listing_id: str, phone: str) -> None:
    """
    Update the phone number in the seen_listings table for all rows
    with the given listing_id.
    """
    try:
        import database as _db
        from sqlalchemy import update
        async with _db.get_session() as session:
            async with session.begin():
                stmt = (
                    update(_db.SeenListing)
                    .where(_db.SeenListing.listing_id == listing_id)
                    .values(phone=phone)
                )
                await session.execute(stmt)
        logger.info("[Brochure] Database phone updated successfully for listing %s to %s", listing_id, phone)
    except Exception as e:
        logger.error("[Brochure] Failed to update seen_listings phone in DB for %s: %s", listing_id, e)



# ── Listing detail scraper ────────────────────────────────────────────────────

async def _scrape_listing_detail(
    listing_id: str,
    injected_phone: str = "",
    injected_price: str = "N/A",
    user_id: int = 0,
    scraped_data: dict = None,
) -> dict:
    # ── CHECKPOINT 1: log injected_phone at entry ─────────────────────────────
    logger.info("[PDF-Scraper] _scrape_listing_detail started. Input injected_phone: %r", injected_phone)
    import json as _json
    import os as _os

    def _clean_owner(name_str: str) -> str:
        if not name_str:
            return "Սեփականատեր"
        first_line = name_str.split("\n")[0].strip()
        cleaned = re.sub(r"\(?\d+\)?", "", first_line)
        for word in [
            "մեկնաբանություն", "մեկնաբանություններ",
            "отзыв", "отзывы", "comments", "comment", "feedback",
        ]:
            cleaned = re.sub(re.escape(word), "", cleaned, flags=re.I)
        cleaned = cleaned.strip(" ,-–—0")
        return cleaned if cleaned else "Սեփականատեր"

    # Initialize result dict — phone and price are injected, not re-scraped
    result = {
        "title":         "N/A",
        "price":         injected_price if injected_price else "N/A",
        "full_address":  "N/A",
        "date":          "N/A",
        "phone":         injected_phone,   # seeded immediately from caller
        "description":   "",
        "owner_name":    "Սեփականատեր",
        "area_sqm":      "",
        "spec_groups":   [],
        "gallery_urls":  [],
        "price_history": [],
    }

    # Fetch from database if user_id is provided and scraped_data is not passed
    if not scraped_data and user_id:
        try:
            import database as _db
            seen_item = await _db.get_seen_listing(user_id, listing_id)
            if seen_item:
                scraped_data = {
                    "title": seen_item.title,
                    "price": seen_item.price,
                    "link": seen_item.link,
                    "image_url": seen_item.image_url,
                    "timestamp": seen_item.timestamp_str,
                    "phone": seen_item.phone or "",
                }
        except Exception as db_err:
            logger.warning("[PDF-Scraper] Database seen listing load failed: %s", db_err)

    # Seed result with scraped_data
    if scraped_data:
        if scraped_data.get("title") and scraped_data["title"] != "N/A":
            result["title"] = scraped_data["title"]
        if scraped_data.get("price") and scraped_data["price"] != "N/A":
            result["price"] = scraped_data["price"]
        if scraped_data.get("phone"):
            result["phone"] = scraped_data["phone"]
        if scraped_data.get("timestamp") and scraped_data["timestamp"] != "N/A":
            result["date"] = scraped_data["timestamp"]
        # STRICT: Do not append scraped_data["image_url"] to result["gallery_urls"]
        # because we must strictly lock image scraping to '#iimages .grid img'
        pass

    page_url = f"https://www.list.am/item/{listing_id}"

    # ── Load per-user storage state or session cookies ─────────────────────────
    stored_cookies: list = []
    stored_ua: str = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
    storage_state: dict | None = None

    if user_id:
        try:
            import database as _db
            _state = await _db.get_user_storage_state(config.ADMIN_CHAT_ID)
            if _state and isinstance(_state, dict):
                storage_state = _state
                logger.debug("[Brochure] Loaded storage_state from DB for admin")
        except Exception as _se:
            logger.warning("[Brochure] Could not load storage_state: %s", _se)

    if not storage_state and user_id:
        try:
            import database as _db
            _sess = await _db.get_listam_session(config.ADMIN_CHAT_ID)
            if _sess:
                stored_cookies = _json.loads(_sess.cookies_json)
                if _sess.user_agent:
                    stored_ua = _sess.user_agent
                logger.debug(
                    "[Brochure] Loaded %d cookies from DB for admin",
                    len(stored_cookies),
                )
        except Exception as _ce:
            logger.warning("[Brochure] Could not load DB session cookies: %s", _ce)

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

    from playwright.async_api import async_playwright

    for attempt in range(1, 3):
        try:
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
                context_kwargs = {
                    "user_agent": stored_ua,
                    "viewport": {"width": 1280, "height": 800},
                    "locale": "hy-AM",
                    "timezone_id": "Asia/Yerevan",
                }
                if storage_state:
                    context_kwargs["storage_state"] = storage_state
                context = await browser.new_context(**context_kwargs)
                await context.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                    "window.chrome={runtime:{}};"
                )
                if pw_cookies and not storage_state:
                    await context.add_cookies(pw_cookies)

                page = await context.new_page()
                try:
                    # ── NAVIGATION FIX: no title exception; wait for real content ──
                    try:
                        await page.goto(page_url, wait_until="domcontentloaded", timeout=30000)
                    except Exception as goto_err:
                        logger.warning("[PDF-Scraper] page.goto failed or timed out: %s", goto_err)

                    try:
                        await page.wait_for_selector("h1", timeout=5000)
                    except Exception as wait_err:
                        logger.warning("[PDF-Scraper] h1 selector not found, proceeding anyway: %s", wait_err)

                    # ── Title ─────────────────────────────────────────────────────
                    try:
                        el = await page.query_selector("h1[itemprop='name']")
                        if not el:
                            el = await page.query_selector("h1")
                        if el:
                            extracted_title = (await el.inner_text()).strip()
                            if extracted_title.lower() != "www.list.am":
                                result["title"] = extracted_title
                    except Exception:
                        pass

                    # ── Description ───────────────────────────────────────────────
                    try:
                        el = await page.query_selector(".body[itemprop='description']")
                        if not el:
                            el = await page.query_selector(".body, [itemprop='description']")
                        if el:
                            result["description"] = (await el.inner_text()).strip()
                    except Exception:
                        pass

                    # ── Address ───────────────────────────────────────────────────
                    for sel in [".loc", ".address", "[itemprop='addressLocality']", ".location", "a[href*='/category/']"]:
                        try:
                            el = await page.query_selector(sel)
                            if el:
                                result["full_address"] = (await el.inner_text()).strip()
                                break
                        except Exception:
                            pass

                    # ── Date ──────────────────────────────────────────────────────
                    for sel in [".footer", ".dldate", "time", ".d", "[datetime]", ".date"]:
                        try:
                            el = await page.query_selector(sel)
                            if el:
                                result["date"] = (await el.inner_text()).strip()
                                break
                        except Exception:
                            pass

                    # ── Owner name ────────────────────────────────────────────────
                    # ── Owner name ────────────────────────────────────────────────

                    for sel in ["#uinfo .username span.nmsp", "#user .name", "#member .name", ".seller-name"]:
                        try:
                            el = await page.query_selector(sel)
                            if el:
                                raw_name = (await el.inner_text()).strip()
                                cleaned = _clean_owner(raw_name)
                                if cleaned and cleaned != "Սեփականատեր":
                                    result["owner_name"] = cleaned
                                    break
                        except Exception:
                            pass

                    # ── Wait for gallery data to become available (selector OR inline script) ──
                    logger.info("[PDF-Scraper] Waiting for gallery data to become available.")
                    for _ in range(3):
                        await page.mouse.wheel(0, 800)
                        await asyncio.sleep(0.4)

                    # Wait for gallery images — try multiple selectors in order
                    _GALLERY_SELECTORS = [
                        "div.vit div.po89 div.p img",
                        "div#iimages .grid img",
                        "div#iimages img",
                        "div.vit div.p img",
                        "div.gallery img",
                        "img[src*='list.am/f/']",
                    ]
                    _chosen_selector = None
                    for _sel in _GALLERY_SELECTORS:
                        try:
                            await page.wait_for_function(
                                f"""() => {{
                                    const imgs = document.querySelectorAll('{_sel}');
                                    return imgs.length >= 2;
                                }}""",
                                timeout=6000,
                            )
                            _chosen_selector = _sel
                            break
                        except Exception:
                            continue
                    if _chosen_selector:
                        logger.info("[PDF-Scraper] Selector %s found ≥2 images for %s", _chosen_selector, listing_id)
                    else:
                        logger.warning("[PDF-Scraper] No gallery selector matched within timeout for %s", listing_id)
                        _chosen_selector = _GALLERY_SELECTORS[0]

                    # ── Gallery images ────────────────────────────────────────────
                    try:
                        # Scroll thumbnails into view (harmless if already loaded)
                        await page.evaluate(f"""
                            document.querySelectorAll('{_chosen_selector}')
                                .forEach(img => img.scrollIntoView());
                        """)
                        await asyncio.sleep(0.5)

                        # PRIMARY: use the chosen gallery selector
                        imgs = await page.query_selector_all(_chosen_selector)
                        for img in imgs:
                            src = (
                                await img.get_attribute("data-original")
                                or await img.get_attribute("data-src")
                                or await img.get_attribute("src")
                                or ""
                            ).strip()
                            # Skip blank src entries as instructed
                            if not src:
                                continue
                            if "ads" in src.lower() or "promo" in src.lower():
                                continue
                            src = (
                                src.replace("/thumbs/", "/f/")
                                   .replace("/images/", "/f/")
                                   .replace("/rc/", "/f/")
                                   .replace("/th/", "/f/")
                                   .replace("/r/", "/f/")
                                   .replace("/t/", "/f/")
                                   .replace("_th.jpg", ".jpg")
                                   .strip()
                            )
                            if src.startswith("//"):
                                src = "https:" + src
                            if (src.startswith("http") or src.startswith("https")) and src not in result["gallery_urls"]:
                                if not any(icon in src.lower() for icon in ["heart", "star", "breadcrumb", "avatar", "medal", "logo"]):
                                    result["gallery_urls"].append(src)

                        # SECONDARY: if selector yields < 2 images, extract from inline
                        # JS script tags which reliably contain the full /f/ gallery list
                        if len(result["gallery_urls"]) < 2:
                            logger.info(
                                "[PDF-Scraper] Selector yielded %d images; extracting from JS script tags.",
                                len(result["gallery_urls"]),
                            )
                            js_urls = await page.evaluate("""
                                () => {
                                    const urls = [];
                                    const seen = new Set();
                                    for (const s of document.querySelectorAll('script:not([src])')) {
                                        const matches = s.textContent.matchAll(
                                            /(?:https?:)?\/\/(?:s|img)\.list\.am\/f\/(\d+)\/(\d+)\.(?:webp|jpg|jpeg)/g
                                        );
                                        for (const m of matches) {
                                            let url = m[0];
                                            if (url.startsWith('//')) url = 'https:' + url;
                                            else if (url.startsWith('http://')) url = url.replace('http://', 'https://');
                                            if (!seen.has(url)) { seen.add(url); urls.push(url); }
                                        }
                                    }
                                    return urls;
                                }
                            """)
                            for url in js_urls:
                                if url not in result["gallery_urls"]:
                                    if not any(icon in url.lower() for icon in ["heart", "star", "breadcrumb", "avatar", "medal", "logo"]):
                                        result["gallery_urls"].append(url)

                        logger.info(
                            "[PDF-Scraper] Found %d gallery images.",
                            len(result["gallery_urls"]),
                        )
                    except Exception as e:
                        logger.error("[PDF-Scraper] Error parsing gallery images: %s", e)

                    # ── Attributes — div.attr .at2 (.disabled → 'N/A') ────────────
                    try:
                        raw_groups = await page.evaluate("""
                            () => {
                                const groups = [];
                                const divAttrs = document.querySelectorAll('div.attr');
                                for (const div of divAttrs) {
                                    let headerLabel = "";
                                    let prev = div.previousElementSibling;
                                    if (prev && prev.classList.contains('gt')) {
                                        headerLabel = (prev.innerText || '').trim();
                                    } else {
                                        headerLabel = "Հիմնական";
                                    }
                                    
                                    const rows = [];
                                    const items = div.querySelectorAll('.at2');
                                    for (const item of items) {
                                        const pTags = item.querySelectorAll('p');
                                        if (pTags.length === 2) {
                                            const p1 = (pTags[0].innerText || '').trim();
                                            const p2 = (pTags[1].innerText || '').trim();
                                            const p2Lower = p2.toLowerCase();
                                            const isMetric = ["մակերես", "հարկ", "առաստաղ", "սենյակ", "սանհանգույց", "area", "floor", "ceiling", "rooms", "bathrooms"].some(kw => p2Lower.includes(kw));
                                            if (isMetric) {
                                                rows.push([p2, p1]);
                                            } else {
                                                rows.push([p1, p2]);
                                            }
                                        } else if (pTags.length === 1) {
                                            const label = (pTags[0].innerText || '').trim();
                                            const val = item.classList.contains('disabled') ? "Առկա չէ" : "Առկա է";
                                            if (label) {
                                                rows.push([label, val]);
                                            }
                                        }
                                    }
                                    if (rows.length > 0) {
                                        groups.push([headerLabel, rows]);
                                    }
                                }
                                if (groups.length === 0) {
                                    const rows = [];
                                    const oldItems = document.querySelectorAll('.attr .i, .attr .vi');
                                    for (const item of oldItems) {
                                        const tEl = item.querySelector('.t, .name');
                                        const vEl = item.querySelector('.v, .val');
                                        if (!tEl) continue;
                                        const label = (tEl.innerText || '').trim();
                                        const val   = vEl ? (vEl.innerText || '').trim() : '';
                                        if (label) {
                                            rows.push(val ? [label, val] : [label]);
                                        }
                                    }
                                    if (rows.length > 0) {
                                        groups.push(["Հիմնական", rows]);
                                    }
                                }
                                return groups;
                            }
                        """)
                        if raw_groups:
                            result["spec_groups"] = raw_groups
                            # Extract area_sqm for the metadata block from these groups
                            for group_label, rows in raw_groups:
                                for row in rows:
                                    if len(row) >= 2 and "մակերես" in row[0].lower():
                                        m = re.search(r"([\d\.]+)", row[1])
                                        if m:
                                            result["area_sqm"] = m.group(1)
                    except Exception as e:
                        logger.error("[PDF-Scraper] Error parsing raw spec groups: %s", e)

                    # ── Phone: regex in rendered HTML first, then AJAX ────────────
                    if not result["phone"] or result["phone"] == "N/A":
                        # 1. Regex scan of the fully rendered HTML (no extra request)
                        try:
                            page_html = await page.content()
                            tel_hits = re.findall(r'tel:\s*(\+?[\d\s\-\(\)]{7,15})', page_html)
                            arm_hits = re.findall(r'\+374\s*\d{2}\s*[\d\s]{6,9}', page_html)
                            all_hits = [
                                h.strip() for h in (tel_hits + arm_hits)
                                if re.sub(r'\D', '', h).strip()
                            ]
                            if all_hits:
                                digits = re.sub(r'\D', '', all_hits[0])
                                phone_val = _format_phone(digits)
                                result["phone"] = phone_val
                                logger.info(
                                    "[PDF-Scraper] Phone found via HTML regex for %s: %s",
                                    listing_id, phone_val,
                                )
                                await _update_db_phone_for_listing(listing_id, phone_val)
                        except Exception as e:
                            logger.warning("[PDF-Scraper] HTML regex phone search failed: %s", e)

                    if not result["phone"] or result["phone"] == "N/A":
                        # 2. AJAX endpoint (secondary)
                        logger.info("[PDF-Scraper] Phone still empty; trying AJAX phone endpoint.")
                        try:
                            async with AsyncSession(impersonate="chrome124") as session:
                                if stored_cookies:
                                    cookie_dict = {c["name"]: c["value"] for c in stored_cookies}
                                    session.cookies.update(cookie_dict)
                                session.headers.update({"User-Agent": stored_ua})
                                phone = await _fetch_phone_for_listing(listing_id, session)
                                logger.info("[PDF-Scraper] AJAX phone request status: fetched phone = %r", phone)
                                if phone:
                                    result["phone"] = phone
                        except Exception as e:
                            logger.error("[PDF-Scraper] AJAX phone request failed: %s", e)

                    logger.info(
                        "[Brochure] %s scraped OK attempt %d: title=%r price=%r phone=%r gallery=%d",
                        listing_id, attempt, result["title"][:40], result["price"],
                        result["phone"], len(result["gallery_urls"]),
                    )

                except Exception as inner_exc:
                    logger.error(
                        "[Brochure] Playwright page error for %s (attempt %d): %s",
                        listing_id, attempt, inner_exc, exc_info=True,
                    )
                finally:
                    await _safe_close_playwright(context, browser)

        except Exception as exc:
            logger.error(
                "[Brochure] Playwright launch failed for %s (attempt %d): %s",
                listing_id, attempt, exc, exc_info=True,
            )

        # Break early if we got a valid scrape (valid title, at least one gallery image, and a valid phone)
        is_scrape_complete = (
            result["title"] != "N/A"
            and len(result["gallery_urls"]) > 0
            and result["phone"] not in ("N/A", "", None)
        )

        if is_scrape_complete:
            break
        else:
            if attempt < 2:
                logger.warning(
                    "[Brochure] Scrape incomplete after attempt %d (price=%r, phone=%r, images=%d). "
                    "Sleeping 3 seconds and retrying...",
                    attempt, result["price"], result["phone"], len(result["gallery_urls"])
                )
                await asyncio.sleep(3)
            else:
                logger.warning(
                    "[Brochure] Scrape incomplete after attempt %d (price=%r, phone=%r, images=%d). Giving up.",
                    attempt, result["price"], result["phone"], len(result["gallery_urls"])
                )

    # ── curl_cffi and BeautifulSoup fallback ───────────────────────────────────
    # Also triggers if title is a Cloudflare/www.list.am placeholder
    _title_is_placeholder = result["title"] in ("N/A", "www.list.am", "")
    if not result["gallery_urls"] or _title_is_placeholder or not result["description"]:
        logger.info(
            "[PDF-Scraper] Static fallback check triggered for %s. Gallery size: %d, title: %r",
            listing_id, len(result["gallery_urls"]), result["title"]
        )
        try:
            from scraper import proxy_cycler
            proxy = proxy_cycler.current()
            proxies = {"http": proxy, "https": proxy} if proxy else None

            async with AsyncSession(impersonate="chrome124") as session:
                session.headers.update({
                    "User-Agent": stored_ua,
                    "Referer": "https://www.list.am/",
                    "Accept-Language": "en-US,en;q=0.9,hy;q=0.8",
                })

                resp = await session.get(page_url, timeout=20, proxies=proxies)

                # If cookies caused a 403, retry clean (without cookies)
                if resp.status_code != 200:
                    logger.warning(
                        "[PDF-Scraper] Static fallback got HTTP %d for %s — retrying without cookies",
                        resp.status_code, listing_id
                    )
                    resp = await session.get(page_url, timeout=20, proxies=None)

                if resp.status_code == 200 and resp.text:
                    html_text = resp.text
                    soup = BeautifulSoup(html_text, "lxml")

                    # 1. Parse Title
                    if result["title"] == "N/A":
                        title_el = soup.find("h1", itemprop="name") or soup.find("h1")
                        if title_el:
                            result["title"] = title_el.get_text(strip=True)

                    # 2. Parse Description
                    if not result["description"]:
                        desc_el = soup.find(class_="body", itemprop="description") or soup.find(itemprop="description")
                        if desc_el:
                            result["description"] = desc_el.get_text(strip=True)

                    # 3. Parse Full Address
                    if result["full_address"] == "N/A":
                        for sel in [".loc", ".address", "[itemprop='addressLocality']"]:
                            addr_el = soup.select_one(sel)
                            if addr_el:
                                result["full_address"] = addr_el.get_text(strip=True)
                                break

                    # 4. Parse Date/Timestamp
                    if result["date"] == "N/A":
                        for sel in [".footer", ".dldate", "time", ".d"]:
                            date_el = soup.select_one(sel)
                            if date_el:
                                result["date"] = date_el.get_text(strip=True)
                                break

                    # 5. Parse Owner Name
                    if result["owner_name"] == "Սեփականատեր":
                        for sel in ["#uinfo .username span.nmsp", "#user .name", "#member .name", ".seller-name"]:
                            owner_el = soup.select_one(sel)
                            if owner_el:
                                cleaned = _clean_owner(owner_el.get_text(strip=True))
                                if cleaned and cleaned != "Սեփականատեր":
                                    result["owner_name"] = cleaned
                                    break

                    # 6. Parse Gallery Images
                    # PRIMARY: try multiple selectors in order until one yields ≥ 2 images
                    _STATIC_GALLERY_SELECTORS = [
                        "div.vit div.po89 div.p img",
                        "div#iimages .grid img",
                        "div#iimages img",
                        "div.vit div.p img",
                        "div.gallery img",
                        "img[src*='list.am/f/']",
                    ]
                    _static_chosen = None
                    for _sel in _STATIC_GALLERY_SELECTORS:
                        imgs = soup.select(_sel)
                        if len(imgs) >= 2:
                            _static_chosen = _sel
                            break
                    if _static_chosen is None:
                        # Fall back to first selector even if < 2 images
                        _static_chosen = _STATIC_GALLERY_SELECTORS[0]
                        imgs = soup.select(_static_chosen)

                    logger.info(
                        "[PDF-Scraper] Static selector %s found %d images for %s",
                        _static_chosen, len(imgs), listing_id,
                    )

                    for img in imgs:
                        src = (
                            img.get("data-original")
                            or img.get("data-src")
                            or img.get("data-lazy-src")
                            or img.get("src")
                            or ""
                        ).strip()
                        # Skip blank src as instructed
                        if not src:
                            continue
                        if "ads" in src.lower() or "promo" in src.lower():
                            continue
                        src = (
                            src.replace("/thumbs/", "/f/")
                               .replace("/images/", "/f/")
                               .replace("/rc/", "/f/")
                               .replace("/th/", "/f/")
                               .replace("/r/", "/f/")
                               .replace("/t/", "/f/")
                               .replace("_th.jpg", ".jpg")
                               .strip()
                        )
                        if src.startswith("//"):
                            src = "https:" + src
                        elif src.startswith("http://"):
                            src = src.replace("http://", "https://", 1)
                        if (src.startswith("http") or src.startswith("https")) and src not in result["gallery_urls"]:
                            if not any(icon in src.lower() for icon in ["heart", "star", "breadcrumb", "avatar", "medal", "logo"]):
                                result["gallery_urls"].append(src)

                    # SECONDARY: extract from inline <script> tags if selector gave < 2 images
                    if len(result["gallery_urls"]) < 2:
                        logger.info(
                            "[PDF-Scraper] Static selector yielded %d images; extracting from script tags.",
                            len(result["gallery_urls"]),
                        )
                        for script in soup.find_all("script", src=False):
                            text = script.string or ""
                            for m in re.finditer(
                                r'(?:https?:)?//(?:s|img)\.list\.am/f/\d+/\d+\.(?:webp|jpg|jpeg)', text
                            ):
                                url = m.group(0)
                                if url.startswith("//"):
                                    url = "https:" + url
                                elif url.startswith("http://"):
                                    url = url.replace("http://", "https://", 1)
                                if url not in result["gallery_urls"]:
                                    if not any(icon in url.lower() for icon in ["heart", "star", "breadcrumb", "avatar", "medal", "logo"]):
                                        result["gallery_urls"].append(url)

                    # 7. Parse specs
                    if not result["spec_groups"]:
                        spec_groups = []
                        attr_divs = soup.select("div.attr")
                        for div in attr_divs:
                            header_label = "Հիմնական"
                            prev = div.find_previous_sibling()
                            if prev and prev.name == "div" and "gt" in prev.get("class", []):
                                header_label = prev.get_text(strip=True)
                            
                            rows = []
                            items = div.select('.at2')
                            for item in items:
                                p_tags = item.find_all('p')
                                if len(p_tags) == 2:
                                    p1 = p_tags[0].get_text(strip=True)
                                    p2 = p_tags[1].get_text(strip=True)
                                    p2_lower = p2.lower()
                                    is_metric = any(kw in p2_lower for kw in [
                                        "մակերես", "հարկ", "առաստաղ", "սենյակ", "սանհանգույց",
                                        "area", "floor", "ceiling", "rooms", "bathrooms"
                                    ])
                                    if is_metric:
                                        rows.append([p2, p1])
                                    else:
                                        rows.append([p1, p2])
                                elif len(p_tags) == 1:
                                    label = p_tags[0].get_text(strip=True)
                                    val = "Առկա չէ" if (item.get('class') and 'disabled' in item.get('class')) else "Առկա է"
                                    if label:
                                        rows.append([label, val])
                            if rows:
                                spec_groups.append([header_label, rows])

                        if not spec_groups:
                            # Fallback for old-style
                            rows = []
                            for item in soup.select('.attr .i, .attr .vi'):
                                t_el = item.select_one('.t, .name')
                                v_el = item.select_one('.v, .val')
                                if not t_el:
                                    continue
                                label = t_el.get_text(strip=True)
                                val = v_el.get_text(strip=True) if v_el else ''
                                if label:
                                    rows.append([label, val] if val else [label])
                            if rows:
                                spec_groups.append(["Հիմնական", rows])

                        result["spec_groups"] = spec_groups
                        # Extract area_sqm for the metadata block
                        for group_label, rows in spec_groups:
                            for row in rows:
                                if len(row) >= 2 and "մակերես" in row[0].lower():
                                    m = re.search(r"([\d\.]+)", row[1])
                                    if m:
                                        result["area_sqm"] = m.group(1)

                    # 8. Phone: regex in static HTML first, then AJAX
                    if not result["phone"] or result["phone"] == "N/A":
                        # Try regex in the static response HTML
                        try:
                            tel_hits = re.findall(r'tel:\s*(\+?[\d\s\-\(\)]{7,15})', html_text)
                            arm_hits = re.findall(r'\+374\s*\d{2}\s*[\d\s]{6,9}', html_text)
                            all_hits = [
                                h.strip() for h in (tel_hits + arm_hits)
                                if re.sub(r'\D', '', h).strip()
                            ]
                            if all_hits:
                                digits = re.sub(r'\D', '', all_hits[0])
                                phone_val = _format_phone(digits)
                                result["phone"] = phone_val
                                logger.info(
                                    "[PDF-Scraper] Phone found via static HTML regex for %s: %s",
                                    listing_id, phone_val,
                                )
                                await _update_db_phone_for_listing(listing_id, phone_val)
                        except Exception as e:
                            logger.warning("[PDF-Scraper] Static HTML regex phone failed: %s", e)

                    if not result["phone"] or result["phone"] == "N/A":
                        phone_val = await _fetch_phone_for_listing(listing_id, session)
                        if phone_val:
                            result["phone"] = phone_val
                            logger.info(
                                "[PDF-Scraper] AJAX phone for %s: %s", listing_id, phone_val
                            )

                    logger.info(
                        "[PDF-Scraper] Static fallback finished for %s. Gallery size: %d, title: %r, phone: %r",
                        listing_id, len(result["gallery_urls"]), result["title"], result["phone"]
                    )
        except Exception as fallback_err:
            logger.error("[PDF-Scraper] Static fallback failed for %s: %s", listing_id, fallback_err)

    if not result["gallery_urls"]:
        raise ValueError(
            f"No images found via 'div.vit div.po89 div.p img' or inline script tags "
            f"for listing {listing_id}"
        )

    return result


# ── Image helpers ─────────────────────────────────────────────────────────────

async def _download_image(url: str, session: AsyncSession) -> Optional[bytes]:
    try:
        r = await asyncio.wait_for(session.get(url, timeout=7), timeout=9)
        if r.status_code == 200 and r.content:
            return bytes(r.content)
        # Retry ONCE with a fresh session (no cookies/proxy) on non-200
        if r.status_code != 200:
            logger.debug("[Brochure] Status %d for %s; retrying with fresh session.", r.status_code, url)
            async with AsyncSession() as fresh:
                r2 = await asyncio.wait_for(fresh.get(url, timeout=7), timeout=9)
                if r2.status_code == 200 and r2.content:
                    return bytes(r2.content)
    except Exception as e:
        logger.debug("[Brochure] Download failed (%s): %s", url, e)
    return None


def _process_image(img_bytes: bytes, crop: bool = True) -> Optional[bytes]:
    """Convert to JPEG and optionally crop only from the top (7%) to hide headers/UI."""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(img_bytes))
        if img.mode != "RGB":
            img = img.convert("RGB")
        w, h = img.size

        if crop:
            crop_top = max(1, int(h * 0.10))
            img = img.crop((0, crop_top, w, h))

        out = io.BytesIO()
        img.save(out, format="JPEG", quality=88)
        return out.getvalue()
    except Exception as e:
        logger.warning("[Brochure] Image processing failed: %s", e)
    return None


# ── PDF layout helpers ────────────────────────────────────────────────────────

def _draw_section_header(pdf, label: str, y: float, margin: float, cw: float) -> float:
    pdf.set_draw_color(60, 60, 60)
    pdf.set_line_width(0.25)
    pdf.line(margin, y, margin + cw, y)
    y += 2
    pdf.set_font("DejaVu", style="B", size=9)
    pdf.set_text_color(20, 20, 20)
    pdf.set_xy(margin, y)
    pdf.cell(cw, 6, label.upper(), align="L")
    return y + 7


def _draw_spec_row(pdf, parts: list, y: float, margin: float, cw: float) -> float:
    half = cw / 2
    if len(parts) == 1:
        pdf.set_xy(margin, y)
        pdf.set_font("DejaVu", style="B", size=8.5)
        pdf.set_text_color(25, 25, 25)
        pdf.cell(cw, 5.5, "\u2713  " + parts[0], align="L")
    else:
        pdf.set_xy(margin, y)
        pdf.set_font("DejaVu", size=8.5)
        pdf.set_text_color(110, 110, 110)
        pdf.cell(half, 5.5, parts[0], align="L")
        pdf.set_xy(margin + half, y)
        pdf.set_font("DejaVu", style="B", size=8.5)
        pdf.set_text_color(20, 20, 20)
        pdf.cell(half, 5.5, parts[1], align="L")
    return y + 5.5


# ── Main PDF generator ────────────────────────────────────────────────────────

async def generate_brochure_pdf(
    listing_id:       str,
    title:            str,
    price:            str,
    timestamp:        str,
    phone:            str  = "",
    is_agent_version: bool = False,
    user_id:          int  = 0,
    scraped_data:     dict = None,
) -> tuple:
    """
    Returns (pdf_bytes, area_sqm, phone, full_address, owner_name).
    Agent version: includes owner phone, link, exact address, description.
    Client version: white-label — phone and price are blinded before rendering.
    """
    from fpdf import FPDF

    detail = await _scrape_listing_detail(
        listing_id,
        injected_phone=phone,
        injected_price=price,
        user_id=user_id,
        scraped_data=scraped_data,
    )
    # ── DATA INTEGRITY: force phone into detail regardless of scraper result ───
    if phone:
        detail["phone"] = phone

    logger.info(
        "[Brochure] detail keys for %s: %s",
        listing_id, list(detail.keys()),
    )
    logger.debug(
        "[Brochure] detail values for %s: title=%r price=%r phone=%r area=%r owner=%r specs=%d gallery=%d",
        listing_id,
        detail.get("title", "")[:60],
        detail.get("price", ""),
        bool(detail.get("phone")),
        detail.get("area_sqm", ""),
        detail.get("owner_name", ""),
        len(detail.get("spec_groups", [])),
        len(detail.get("gallery_urls", [])),
    )

    # ── BLINDING: strip phone/price for client PDF ────────────────────────────
    if not is_agent_version:
        detail["phone"] = ""   # Must NOT appear in client brochure
        price           = ""   # Suppress price chip
        logger.info("[Brochure] Client version — phone and price blinded for listing %s.", listing_id)
    else:
        logger.info("[Brochure] Agent version — full details retained for listing %s.", listing_id)

    # ── Download + process images ─────────────────────────────────────────────
    images_data: list = []
    if detail["gallery_urls"]:
        async with AsyncSession(impersonate="chrome124") as s:
            raw_results = await asyncio.wait_for(
                asyncio.gather(
                    *[_download_image(u, s) for u in detail["gallery_urls"]],
                    return_exceptions=True,
                ),
                timeout=45,
            )
        for r in raw_results:
            if isinstance(r, bytes) and r:
                processed = _process_image(r, crop=not is_agent_version)
                if processed:
                    images_data.append(processed)

    # ── CHECKPOINT 2: final phone state right before PDF rendering ────────────
    logger.info("[PDF-Rendering] Final state of detail['phone'] before rendering: %s", detail.get("phone"))


    # ── Init PDF ──────────────────────────────────────────────────────────────
    font_path = _find_dejavu_font()
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=16)
    pdf.add_font("DejaVu", style="",  fname=font_path)
    pdf.add_font("DejaVu", style="B", fname=font_path)
    pdf.add_page()

    W      = pdf.w
    MARGIN = 16
    CW     = W - 2 * MARGIN

    # ── Red banner for Agent version ──────────────────────────────────────────
    initial_y = 14
    if is_agent_version:
        pdf.set_fill_color(180, 40, 40)
        pdf.rect(0, 0, W, 8, style="F")
        pdf.set_font("DejaVu", style="B", size=8)
        pdf.set_text_color(255, 255, 255)
        pdf.set_xy(MARGIN, 2)
        pdf.cell(CW, 4, "ԳՈՐԾԱԿԱԼԻ ՏԱՐԲԵՐԱԿ — ԱՆՁՆԱԿԱՆ ՕԳՏԱԳՈՐԾՄԱՆ ՀԱՄԱՐ", align="C")
        initial_y = 18

    # ── Title ─────────────────────────────────────────────────────────────────
    y = initial_y
    pdf.set_xy(MARGIN, y)
    pdf.set_font("DejaVu", style="B", size=17)
    pdf.set_text_color(15, 15, 15)
    pdf.multi_cell(CW, 9, title, align="L")
    y = pdf.get_y() + 3

    # ── Price chip ────────────────────────────────────────────────────────────
    if is_agent_version and price:
        price_text = "  " + price + "  "
        pdf.set_font("DejaVu", style="B", size=13)
        pw = pdf.get_string_width(price_text) + 4
        pdf.set_fill_color(20, 20, 20)
        pdf.set_text_color(200, 170, 110)
        pdf.set_xy(MARGIN, y)
        pdf.cell(pw, 8, price_text, fill=True, align="C")
        y += 11

    # ── Meta line: location, sqm, date ────────────────────────────────────────
    meta_parts = []
    full_addr = detail.get("full_address", "")
    if is_agent_version:
        if full_addr:
            meta_parts.append("Հասցե՝ " + full_addr)
    else:
        parts = [p.strip() for p in full_addr.split(",")] if full_addr else []
        city_region = re.sub(r"\d+", "", parts[0] if parts else "").strip()
        district    = re.sub(r"\d+", "", parts[1] if len(parts) >= 2 else "").strip()
        loc_parts: list = []
        if city_region:
            loc_parts.append(city_region)
        if district and district not in loc_parts:
            loc_parts.append(district)
        if loc_parts:
            meta_parts.append(", ".join(loc_parts))

    if detail["area_sqm"]:
        meta_parts.append("M\u00b2 " + detail["area_sqm"])
    if is_agent_version and timestamp:
        meta_parts.append(timestamp.split("|")[0].strip())
    if meta_parts:
        pdf.set_font("DejaVu", size=8.5)
        pdf.set_text_color(100, 100, 100)
        pdf.set_xy(MARGIN, y)
        pdf.cell(CW, 5, "  \u2022  ".join(meta_parts), align="L")
        y += 7

    # ── Agent-only: phone + URL block ─────────────────────────────────────────
    if is_agent_version:
        pdf.set_draw_color(180, 40, 40)
        pdf.set_line_width(0.35)
        pdf.line(MARGIN, y, W - MARGIN, y)
        y += 3

        # ── PHONE CELL — exact rendering ──────────────────────────────────────
        phone_val  = detail.get("phone") or "N/A"
        owner_name = detail.get("owner_name") or "Սեփականատեր"
        pdf.set_font("DejaVu", style="B", size=9)
        pdf.set_text_color(30, 30, 30)
        pdf.set_xy(MARGIN, y)
        pdf.cell(CW, 5, f"Հեռախոս ({owner_name})՝ {phone_val}", align="L")
        y += 5.5

        # ── URL cell ──────────────────────────────────────────────────────────
        pdf.set_font("DejaVu", size=8.5)
        pdf.set_text_color(20, 50, 150)
        pdf.set_xy(MARGIN, y)
        pdf.cell(CW, 5, f"Հղում՝ https://www.list.am/item/{listing_id}", align="L")
        y += 6

    # ── Divider ───────────────────────────────────────────────────────────────
    pdf.set_draw_color(210, 210, 210)
    pdf.set_line_width(0.3)
    pdf.line(MARGIN, y, W - MARGIN, y)
    y += 5

    # ── Description ───────────────────────────────────────────────────────────
    if is_agent_version:
        desc = detail.get("description", "").strip()
        if desc:
            if y + 25 > pdf.h - MARGIN:
                pdf.add_page()
                y = MARGIN
            y = _draw_section_header(pdf, "Նկարագրություն", y, MARGIN, CW)
            pdf.set_font("DejaVu", size=8.5)
            pdf.set_text_color(60, 60, 60)
            pdf.set_xy(MARGIN, y)
            pdf.multi_cell(CW, 5, desc, align="L")
            y = pdf.get_y() + 6

    # ── Specs table ───────────────────────────────────────────────────────────
    for group_label, rows in detail["spec_groups"]:
        if not rows:
            continue
        if y + 14 > pdf.h - MARGIN:
            pdf.add_page()
            y = MARGIN
        y = _draw_section_header(pdf, group_label, y, MARGIN, CW)

        kv_rows     = [r for r in rows if len(r) >= 2]
        single_rows = [r for r in rows if len(r) == 1]

        for row in kv_rows:
            if y + 6 > pdf.h - MARGIN:
                pdf.add_page()
                y = MARGIN
            y = _draw_spec_row(pdf, row, y, MARGIN, CW)

        half = CW / 2
        i = 0
        while i < len(single_rows):
            if y + 6 > pdf.h - MARGIN:
                pdf.add_page()
                y = MARGIN
            pdf.set_xy(MARGIN, y)
            pdf.set_font("DejaVu", style="B", size=8.5)
            pdf.set_text_color(25, 25, 25)
            pdf.cell(half, 5.5, "\u2713  " + single_rows[i][0], align="L")
            if i + 1 < len(single_rows):
                pdf.set_xy(MARGIN + half, y)
                pdf.cell(half, 5.5, "\u2713  " + single_rows[i+1][0], align="L")
            y += 5.5
            i += 2
        y += 4

    # ── Image grid ────────────────────────────────────────────────────────────
    if images_data:
        pdf.add_page()
        pdf.set_auto_page_break(auto=False)
        GAP   = 5
        IMG_W = CW
        IMG_H = round(IMG_W * 0.67)
        current_y = MARGIN
        for idx, img_bytes in enumerate(images_data):
            if current_y + IMG_H > pdf.h - MARGIN:
                pdf.add_page()
                pdf.set_auto_page_break(auto=False)
                current_y = MARGIN
            try:
                pdf.image(
                    io.BytesIO(img_bytes),
                    x=MARGIN, y=current_y, w=IMG_W, h=IMG_H,
                    type="JPEG", keep_aspect_ratio=True,
                )
            except Exception as e:
                logger.debug("[Brochure] Embed img %d failed: %s", idx, e)
                pdf.set_fill_color(235, 235, 235)
                pdf.rect(MARGIN, current_y, IMG_W, IMG_H, style="F")
            current_y += IMG_H + GAP

    # ── CHECKPOINT 3: immediately before pdf.output() ─────────────────────────
    logger.info(
        "[PDF-Output] Generating PDF. is_agent_version=%s, final phone value=%r",
        is_agent_version, detail.get("phone"),
    )

    # 5-value return — matches unpacking in bot.py callbacks
    return bytes(pdf.output()), detail["area_sqm"], detail["phone"], detail["full_address"], detail["owner_name"]
