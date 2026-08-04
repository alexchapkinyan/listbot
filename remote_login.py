"""
remote_login.py — CDP-based List.am login via neko's remote Chrome.

Connects to the already-running neko container's Chrome via Chrome DevTools
Protocol at http://neko:9223, navigates to list.am/login, and polls the URL
until the user completes login (redirect to /my). Extracts cookies and
storage state, then calls on_success / on_timeout callbacks.

Drop-in replacement for auth.launch_guided_login() — bot.py call site changes
from:
    auth.launch_guided_login(on_success=..., on_timeout=..., ...)
to:
    remote_login.start_remote_login(on_success=..., on_timeout=..., ...)
"""

import asyncio
import logging
import time

from playwright.async_api import async_playwright

logger = logging.getLogger(__name__)

_LOGIN_URL = "https://www.list.am/login?next=%2Fmy"
_CDP_URL   = "http://neko:9223"


async def start_remote_login(
    on_success,
    on_timeout=None,
    timeout_seconds: int = 300,
) -> None:
    """
    Connect to neko's Chrome via CDP, navigate to list.am/login, and monitor
    the URL until the user logs in (redirect to /my).

    on_success(cookies, storage_state=None):
        Called with the extracted cookie list and optional Playwright storage
        state dict when login is detected.
    on_timeout():
        Called if login is not completed within timeout_seconds.
    """
    logger.info("[RemoteLogin] Connecting to neko Chrome at %s …", _CDP_URL)

    browser = None
    context = None
    page    = None
    context_owned_by_us = False

    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.connect_over_cdp(_CDP_URL)
            logger.info("[RemoteLogin] Connected to neko Chrome.")

            # Use the existing default context so the user sees a familiar session
            contexts = browser.contexts
            if contexts:
                context = contexts[0]
                logger.info("[RemoteLogin] Reusing existing default context.")
            else:
                context = await browser.new_context()
                context_owned_by_us = True
                logger.info("[RemoteLogin] Created new browser context.")

            page = await context.new_page()

            # Navigate to the login page
            logger.info("[RemoteLogin] Navigating to %s …", _LOGIN_URL)
            await page.goto(_LOGIN_URL, wait_until="domcontentloaded", timeout=30_000)

            # ── Poll URL until /my appears or timeout ──────────────────────
            deadline = time.monotonic() + timeout_seconds
            poll_interval = 1.0
            login_detected = False

            while time.monotonic() < deadline:
                try:
                    current_url = page.url
                except Exception:
                    logger.warning("[RemoteLogin] Page became unreachable.")
                    break

                if "/my" in current_url:
                    logger.info("[RemoteLogin] Login detected (URL=%s).", current_url)
                    login_detected = True
                    break

                await asyncio.sleep(poll_interval)

            if not login_detected:
                logger.warning("[RemoteLogin] Timed out after %ds.", timeout_seconds)
                if on_timeout:
                    await on_timeout()
                return

            # ── Warm up session cookies (e.g. ulc, lang) by visiting a category page ──
            try:
                await page.goto("https://www.list.am/category/1386", wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2.0)
                logger.info("[RemoteLogin] Visited category page to warm up session cookies (e.g. ulc).")
            except Exception as exc:
                logger.warning("[RemoteLogin] Category page visit failed (non-fatal): %s", exc)

            # ── Wait for async cookie settling ─────────────────────────────
            logger.info("[RemoteLogin] Waiting 3s for session cookies to settle …")
            await asyncio.sleep(3.0)

            # ── Extract cookies from the context ──────────────────────────
            raw_cookies = await context.cookies()
            cookie_list = [
                {
                    "name":   c.get("name", ""),
                    "value":  c.get("value", ""),
                    "domain": c.get("domain", ".list.am"),
                    "path":   c.get("path", "/"),
                }
                for c in raw_cookies
            ]

            # Guard: confirm 'u' or 'st' is present
            if not any(c["name"] in ("u", "st") for c in cookie_list):
                logger.error(
                    "[RemoteLogin] Session cookie ('u' or 'st') missing from cookie_list. "
                    "Aborting success callback."
                )
                if on_timeout:
                    await on_timeout()
                return

            cookie_names = [c["name"] for c in cookie_list]
            logger.info("[RemoteLogin] Extracted %d cookies: %s", len(cookie_list), cookie_names)

            # ── Extract storage state for future session restoration ──────
            storage_state = None
            try:
                storage_state = await context.storage_state()
                logger.info("[RemoteLogin] Extracted storage state.")
            except Exception as exc:
                logger.warning("[RemoteLogin] Failed to extract storage state: %s", exc)

            # ── Clean up page / context (NOT the browser) ─────────────────
            try:
                if page:
                    await page.close()
            except Exception:
                pass
            if context_owned_by_us:
                try:
                    if context:
                        await context.close()
                except Exception:
                    pass

            # Notify caller
            await on_success(cookie_list, storage_state)

    except Exception as exc:
        logger.error("[RemoteLogin] Connection or navigation error: %s", exc, exc_info=True)
        # Clean up what we can
        try:
            if page:
                await page.close()
        except Exception:
            pass
        if context_owned_by_us:
            try:
                if context:
                    await context.close()
            except Exception:
                pass
        if on_timeout:
            await on_timeout()
