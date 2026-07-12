"""
auth.py — List.am authentication session validation.
"""

import logging

logger = logging.getLogger(__name__)


def is_session_valid(cookies: list) -> bool:
    """
    Return True only when the stored cookie list contains BOTH:
      - 'u'            — the List.am authenticated session token.
      - 'cf_clearance' — Cloudflare challenge-cleared token.

    If either cookie is absent the bot MUST trigger re-authentication before
    scraping; requests will be blocked or return the login page otherwise.
    """
    if not cookies:
        return False
    names = {c.get("name", "") for c in cookies}
    has_u            = "u" in names
    has_cf_clearance = "cf_clearance" in names
    if not has_u:
        logger.warning("[Auth] Session invalid — 'u' cookie missing.")
    if not has_cf_clearance:
        logger.warning("[Auth] Session invalid — 'cf_clearance' cookie missing.")
    return has_u and has_cf_clearance
