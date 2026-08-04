import base64
import hashlib
import hmac
import json
import logging
import time
from urllib.parse import parse_qs, urlparse

from fastapi import Header, HTTPException, status

from webapp.config import TELEGRAM_BOT_TOKEN

logger = logging.getLogger(__name__)

# ── Telegram Mini App initData verification ─────────────────────────────────


def _compute_secret_key(bot_token: str) -> bytes:
    """Compute HMAC-SHA256(bot_token, 'WebAppData') for initData verification."""
    return hmac.new(
        b"WebAppData",
        bot_token.encode("utf-8"),
        hashlib.sha256,
    ).digest()


def _verify_init_data(init_data: str, bot_token: str) -> dict | None:
    """
    Verify Telegram Mini App initData.
    Returns the parsed data dict on success, None on failure.
    """
    parsed = urlparse(f"?{init_data}")
    params = parse_qs(parsed.query, keep_blank_values=True)

    provided_hash = params.pop("hash", None)
    if not provided_hash:
        return None
    provided_hash = provided_hash[0]

    # Build the data-check string: sort key=value, join with \n
    items = sorted(
        (k, v[0]) for k, v in params.items()
    )
    data_check_string = "\n".join(f"{k}={v}" for k, v in items)

    secret_key = _compute_secret_key(bot_token)
    computed_hash = hmac.new(
        secret_key,
        data_check_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if computed_hash != provided_hash:
        return None

    # Decode user JSON if present
    result = {k: v[0] for k, v in params.items()}
    if "user" in result:
        try:
            result["user"] = json.loads(result["user"])
        except (json.JSONDecodeError, TypeError):
            pass
    return result


async def get_current_user_id(
    x_telegram_init_data: str = Header(..., alias="X-Telegram-Init-Data"),
) -> int:
    """
    FastAPI dependency — extract and authenticate the Telegram user id from
    the Mini App initData header.
    Raises 401 if verification fails.
    """
    data = _verify_init_data(x_telegram_init_data, TELEGRAM_BOT_TOKEN)
    if data is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing Telegram initData.",
        )
    user_info = data.get("user")
    if not isinstance(user_info, dict):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="initData missing 'user' field.",
        )
    user_id = user_info.get("id")
    if not isinstance(user_id, int):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid user id in initData.",
        )
    return user_id


# ── Short-lived signed download tokens ──────────────────────────────────────

_DOWNLOAD_TOKEN_TTL: int = 300  # 5 minutes


def create_download_token(pdf_id: int, user_id: int, secret: str) -> str:
    """Issue a short-lived HMAC-signed token for PDF download (no headers needed)."""
    payload = base64.urlsafe_b64encode(
        json.dumps({
            "pdf_id": pdf_id,
            "user_id": user_id,
            "exp": int(time.time()) + _DOWNLOAD_TOKEN_TTL,
        }).encode()
    ).rstrip(b"=").decode()
    sig = base64.urlsafe_b64encode(
        hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest()
    ).rstrip(b"=").decode()
    return f"{payload}.{sig}"


def verify_download_token(token: str, secret: str) -> dict | None:
    """Verify a download token. Returns the decoded payload dict on success, None on failure."""
    parts = token.split(".", 1)
    if len(parts) != 2:
        return None
    payload_b64_raw, sig_b64_raw = parts
    try:
        # Re-pad signature for decoding
        pad = 4 - len(sig_b64_raw) % 4
        sig_b64 = sig_b64_raw + ("=" * pad) if pad != 4 else sig_b64_raw
        # Re-pad payload for decoding (HMAC is computed over the unpadded string)
        payload_padded = payload_b64_raw
        pad = 4 - len(payload_padded) % 4
        if pad != 4:
            payload_padded += "=" * pad
        expected_sig = base64.urlsafe_b64encode(
            hmac.new(secret.encode(), payload_b64_raw.encode(), hashlib.sha256).digest()
        ).rstrip(b"=").decode()
        # Compare unpadded signatures
        if not hmac.compare_digest(sig_b64_raw, expected_sig):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload_padded))
        if data.get("exp", 0) < time.time():
            return None
        return data
    except (ValueError, json.JSONDecodeError, Exception):
        return None
