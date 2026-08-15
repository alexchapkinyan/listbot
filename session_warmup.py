"""
session_warmup.py — 2-Phase Periodic List.am Session Warm-Up & Auto-Refresh.

Runs every 8 hours and performs:
  Phase 1: Load stored session → analyze via auth.analyze_session()
           - If no 'u' cookie → alert admin (session fully expired)
           - If 'u' exists but cf_clearance missing/expired → attempt auto-refresh
             via scraper.refresh_cf_clearance() before warmup visit
  Phase 2: Launch headless Chromium → visit list.am/my → verify session
           - Success → persist refreshed cookies + storage_state, re-arm alert flag
           - Failure → alert admin (one-shot) pointing to /login_guide

Shares bot.py's one-shot admin alert flag (_admin_session_alerted) and alert
copy (_SESSION_EXPIRED_ALERT_TEXT). bot is imported lazily inside functions to
avoid a module-level import cycle (bot.py imports scraper at module level).
"""

import asyncio
import json
import logging

import config
import database as _db
import scraper

from playwright.async_api import async_playwright

logger = logging.getLogger(__name__)

_WARMUP_INTERVAL_SECONDS = 8 * 3600
_WARMUP_URL = "https://www.list.am/my"
_WARMUP_TIMEOUT_MS = 30_000

# Context UA — same string used in Playwright new_context calls.
_WARMUP_UA = config.STANDARD_UA
# Persisted UA — same string used by login on_success / Task 2 self-refresh.
_WARMUP_SAVE_UA = config.STANDARD_UA


async def _build_warmup_context(browser):
    """
    Build an authenticated context from stored state, mirroring the
    storage_state → listam_sessions-cookies fallback logic of _scrape_playwright.
    """
    storage_json = None
    try:
        storage_json = await _db.get_user_storage_state(config.ADMIN_CHAT_ID)
    except Exception as e:
        logger.warning("[Warmup] Failed to load storage_state: %s", e)

    if storage_json:
        try:
            parsed = json.loads(storage_json)
            if parsed.get("cookies"):
                return await browser.new_context(
                    storage_state=parsed,
                    user_agent=_WARMUP_UA,
                    viewport={"width": 1280, "height": 800},
                    locale="en-US",
                    timezone_id="Asia/Yerevan",
                )
        except Exception as e:
            logger.warning("[Warmup] storage_state unusable, falling back to cookies: %s", e)

    try:
        sess = await _db.get_listam_session(config.ADMIN_CHAT_ID)
        if sess:
            fallback_cookies = json.loads(sess.cookies_json)
            context = await browser.new_context(
                user_agent=_WARMUP_UA,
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
            return context
    except Exception as e:
        logger.warning("[Warmup] Failed to load fallback cookies: %s", e)

    return await browser.new_context(
        user_agent=_WARMUP_UA,
        viewport={"width": 1280, "height": 800},
        locale="en-US",
        timezone_id="Asia/Yerevan",
    )


async def _save_warmup_state(cookies: list, context) -> None:
    """Persist refreshed cookies + storage_state (same shape as login on_success / Task 2)."""
    cookie_list = [
        {
            "name": c.get("name", ""),
            "value": c.get("value", ""),
            "domain": c.get("domain", ".list.am"),
            "path": c.get("path", "/"),
        }
        for c in cookies
    ]
    await _db.save_listam_session(
        config.ADMIN_CHAT_ID,
        json.dumps(cookie_list),
        _WARMUP_SAVE_UA,
        ttl_hours=336,
    )
    storage_state = await context.storage_state()
    await _db.save_user_storage_state(config.ADMIN_CHAT_ID, storage_state)
    logger.info("[Warmup] Session warm-up succeeded — refreshed cookies + storage state persisted.")


async def _notify_admin_session_failed() -> None:
    """One-shot admin alert pointing to /login_guide. Shares bot's flag and copy."""
    import bot as _bot_mod

    if _bot_mod._admin_session_alerted:
        return
    _bot_mod._admin_session_alerted = True
    try:
        await _bot_mod.safe_send_message(
            chat_id=config.ADMIN_CHAT_ID,
            text=_bot_mod._SESSION_EXPIRED_ALERT_TEXT,
        )
        logger.warning("[Warmup] Admin notified: List.am session requires re-login (/login_guide).")
    except Exception as send_err:
        logger.error("[Warmup] Failed to send admin login alert: %s", send_err)


async def _rearm_admin_alert() -> None:
    """Re-arm bot's admin alert flag after a successful warm-up."""
    import bot as _bot_mod

    if _bot_mod._admin_session_alerted:
        _bot_mod._admin_session_alerted = False
        logger.info("[Warmup] Re-armed admin session alert flag.")


async def _run_warmup_once() -> None:
    """
    Two-phase warm-up:
      Phase 1: Analyze stored session, auto-refresh cf_clearance if needed.
      Phase 2: Visit list.am/my with Playwright, persist or alert.
    """
    # ── Phase 1: Session analysis & optional cf_clearance auto-refresh ────────
    from auth import analyze_session

    stored_cookies = []
    session_state = None

    try:
        sess = await _db.get_listam_session(config.ADMIN_CHAT_ID)
        if sess:
            stored_cookies = json.loads(sess.cookies_json)
            session_state = analyze_session(stored_cookies)
            logger.info(
                "[Warmup] Phase 1: has_u=%s has_cf=%s cf_valid=%s needs_refresh=%s",
                session_state.has_u,
                session_state.has_cf_clearance,
                session_state.cf_clearance_valid,
                session_state.needs_cf_refresh,
            )
        else:
            logger.warning("[Warmup] Phase 1: No stored session found for admin.")
    except Exception as e:
        logger.warning("[Warmup] Phase 1: Could not load admin session: %s", e)

    if not session_state or not session_state.has_u:
        logger.warning("[Warmup] Phase 1: No valid 'u' cookie — session fully expired.")
        await _notify_admin_session_failed()
        return

    # Auto-refresh cf_clearance if expired but 'u' cookie still valid
    if session_state.needs_cf_refresh:
        logger.info("[Warmup] cf_clearance expired, attempting auto-refresh...")
        refresh_ok = await scraper.refresh_cf_clearance(config.ADMIN_CHAT_ID)
        if refresh_ok:
            logger.info("[Warmup] Auto-refresh succeeded. Reloading session state.")
            try:
                sess = await _db.get_listam_session(config.ADMIN_CHAT_ID)
                if sess:
                    stored_cookies = json.loads(sess.cookies_json)
                    session_state = analyze_session(stored_cookies)
            except Exception:
                pass
        else:
            logger.warning(
                "[Warmup] Auto-refresh failed. Proceeding with existing cookies "
                "(phone fetch may be blocked by CF challenge)."
            )

    # ── Phase 2: Playwright warm-up visit ─────────────────────────────────────
    context = None
    browser = None
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-blink-features=AutomationControlled",
                    "--disable-web-security",
                ],
            )
            context = await _build_warmup_context(browser)
            await context.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                "window.chrome={runtime:{}};"
            )
            page = await context.new_page()
            try:
                await page.goto(_WARMUP_URL, wait_until="networkidle", timeout=_WARMUP_TIMEOUT_MS)
            except Exception as nav_exc:
                logger.warning("[Warmup] Navigation to %s failed: %s", _WARMUP_URL, nav_exc)
                await _notify_admin_session_failed()
                return

            final_url = page.url
            cookies = await context.cookies()
            cookie_names = {c.get("name", "") for c in cookies}
            if ("/login" in final_url) or not (("u" in cookie_names) or ("st" in cookie_names)):
                logger.warning(
                    "[Warmup] Warm-up FAILED — final URL=%s, session cookie present=%s.",
                    final_url, ("u" in cookie_names) or ("st" in cookie_names),
                )
                await _notify_admin_session_failed()
                return

            await _save_warmup_state(cookies, context)
            await _rearm_admin_alert()
    except Exception as exc:
        logger.warning("[Warmup] Warm-up run failed: %s", exc)
        await _notify_admin_session_failed()
    finally:
        await scraper._safe_close_playwright(context, browser)


async def warmup_loop() -> None:
    """
    Infinite loop: sleep 8h first, then run one warm-up, repeat.
    Registered as a task in bot.on_startup() alongside the scrape loop.
    """
    while True:
        try:
            await asyncio.sleep(_WARMUP_INTERVAL_SECONDS)
            await _run_warmup_once()
        except asyncio.CancelledError:
            logger.info("[Warmup] Warm-up loop cancelled.")
            break
        except Exception as exc:
            logger.error("[Warmup] Unhandled warm-up loop error: %s", exc, exc_info=True)
