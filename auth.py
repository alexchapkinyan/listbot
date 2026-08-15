"""
auth.py — List.am authentication session validation.

Provides a granular session state machine via `analyze_session()` that returns
detailed cookie status instead of a simple boolean.  The legacy
`is_session_valid()` wrapper is retained for backward compatibility.
"""

import logging
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Cloudflare cf_clearance tokens embed a Unix timestamp at the start:
#   "{unix_ts}.{random_payload}"
# Tokens older than this threshold are considered expired.
_CF_CLEARANCE_MAX_AGE_SECS: int = 14 * 24 * 3600  # 14 days


@dataclass(frozen=True, slots=True)
class SessionState:
    """Immutable snapshot of list.am session cookie health."""

    has_u: bool
    """True when the 'u' (authenticated session) cookie is present."""

    has_cf_clearance: bool
    """True when the 'cf_clearance' cookie is present."""

    cf_expired: bool
    """True when cf_clearance exists but its embedded timestamp is too old."""

    u_value: str | None
    """Raw value of the 'u' cookie, or None if absent."""

    cf_value: str | None
    """Raw value of the 'cf_clearance' cookie, or None if absent."""

    @property
    def is_fully_valid(self) -> bool:
        """Both cookies present AND cf_clearance is not expired."""
        return self.has_u and self.has_cf_clearance and not self.cf_expired


def _parse_cf_timestamp(cf_value: str) -> float | None:
    """
    Extract the Unix timestamp from a cf_clearance cookie value.

    Format: ``{unix_ts}.{payload}``
    Returns None when the value cannot be parsed.
    """
    if not cf_value:
        return None
    try:
        ts_str = cf_value.split(".", 1)[0]
        return float(ts_str)
    except (ValueError, IndexError):
        logger.debug("[Auth] Could not parse cf_clearance timestamp from value.")
        return None


def analyze_session(cookies: list) -> SessionState:
    """
    Inspect stored cookies and return a detailed :class:`SessionState`.

    Parameters
    ----------
    cookies:
        List of cookie dicts as persisted by the bot
        (each dict has at least ``name`` and ``value`` keys).

    Returns
    -------
    SessionState
        Granular health report for the session.
    """
    if not cookies:
        logger.warning("[Auth] No cookies provided — session empty.")
        return SessionState(
            has_u=False,
            has_cf_clearance=False,
            cf_expired=False,
            u_value=None,
            cf_value=None,
        )

    cookie_map: dict[str, str] = {
        c.get("name", ""): c.get("value", "") for c in cookies
    }

    u_value = cookie_map.get("u")
    cf_value = cookie_map.get("cf_clearance")

    has_u = bool(u_value)
    has_cf = bool(cf_value)

    # Determine cf_clearance expiry
    cf_expired = False
    if has_cf:
        ts = _parse_cf_timestamp(cf_value)
        if ts is not None:
            age = time.time() - ts
            if age > _CF_CLEARANCE_MAX_AGE_SECS:
                cf_expired = True
                logger.info(
                    "[Auth] cf_clearance expired (age=%.1fh, max=%dh).",
                    age / 3600,
                    _CF_CLEARANCE_MAX_AGE_SECS / 3600,
                )
        else:
            # Cannot determine age — treat as potentially stale but not
            # definitively expired; the warmup loop will verify.
            logger.debug(
                "[Auth] cf_clearance timestamp unparseable; "
                "warmup will verify freshness."
            )

    if not has_u:
        logger.warning("[Auth] Session invalid — 'u' cookie missing.")
    if not has_cf:
        logger.warning("[Auth] Session invalid — 'cf_clearance' cookie missing.")

    return SessionState(
        has_u=has_u,
        has_cf_clearance=has_cf,
        cf_expired=cf_expired,
        u_value=u_value,
        cf_value=cf_value,
    )


# ── Backward-compatible wrapper ───────────────────────────────────────────────

def is_session_valid(cookies: list) -> bool:
    """
    Legacy boolean check — returns True only when the session is fully valid.

    Prefer :func:`analyze_session` for new code; this wrapper exists so that
    callers not yet migrated to the state-machine API continue to work.
    """
    return analyze_session(cookies).is_fully_valid
