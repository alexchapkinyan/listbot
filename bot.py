"""
bot.py — Multi-user Telegram bot + per-user scraper orchestration.

Each user independently:
  /start         — register (or resume); shows category selection menu
  /stop          — pause their monitoring
  /delete        — permanently remove all personal data from the bot
  /status        — view their personal stats
  /set_url [URL] — manually change the list.am URL (advanced)

Admin only (ADMIN_CHAT_ID):
  /login_guide   — start secure guided login for List.am
  /admin_stats   — global stats: total users, total listings delivered

Category URL map (www.list.am/category/<code>):
  Վաճառք     — Տուն: 1386  | Բնակարան: 60
  Երկ. վարձ  — Տուն: 1377  | Բնակարան: 56
  Օրավարձ    — Տուն: 1381  | Բնակարան: 166
"""

import asyncio
import json
import logging
import os
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import docker as _docker

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
    FSInputFile,
    InputMediaPhoto,
    TelegramObject,
)
from aiogram.exceptions import TelegramForbiddenError
from aiogram.dispatcher.middlewares.base import BaseMiddleware

import config
import database
from auth import is_session_valid
from scraper import scrape_listings, scrape_item_details, scrape_item_details_with_auth, is_timestamp_recent
import scraper as _scraper_mod
import remote_login
from pdf_brochure import generate_brochure_pdf

logger = logging.getLogger(__name__)

_start_time: float = time.time()
_admin_session_alerted: bool = False   # one-shot flag: reset on successful login
_docker_client: _docker.DockerClient | None = None


def _get_docker_client() -> _docker.DockerClient | None:
    """Lazily connect to the Docker daemon; return None on failure."""
    global _docker_client
    if _docker_client is None:
        try:
            _docker_client = _docker.from_env()
        except Exception as e:
            logger.error("[Docker] Failed to connect to Docker daemon: %s", e)
            return None
    return _docker_client

bot = Bot(
    token=config.TELEGRAM_BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher(storage=MemoryStorage())


# ── Access-control middleware ─────────────────────────────────────────────────

class AccessMiddleware(BaseMiddleware):
    """
    Outer middleware that enforces is_allowed before any handler runs.

    Always allowed through:
      - /start messages — so new users can redeem their invite token.
      - The Admin ID   — always has full access.
    """

    async def __call__(self, handler, event: TelegramObject, data: dict):
        user = None
        is_start_cmd = False

        if isinstance(event, Message):
            user = event.from_user
            text = (event.text or "").strip()
            if text.startswith("/start"):
                is_start_cmd = True
        elif isinstance(event, CallbackQuery):
            user = event.from_user

        if user is None:
            return await handler(event, data)

        # Admin always passes
        if user.id == config.ADMIN_CHAT_ID:
            return await handler(event, data)

        # /start always passes (token validation happens inside the handler)
        if is_start_cmd:
            return await handler(event, data)

        # Everyone else must be allowed
        if await database.is_user_allowed(user.id):
            return await handler(event, data)

        # Blocked
        if isinstance(event, Message):
            await event.answer(
                "❌ <b>Մուտքն արգելված է։</b>\n\n"
                "Բոտից օգտվելու համար ձեզ անհրաժեշտ է <b>հրավերի կոդ</b> (Invite Token)։\n\n"
                "<code>/start YOUR_TOKEN</code>"
            )
        elif isinstance(event, CallbackQuery):
            await event.answer(
                "❌ Դուք չունեք թույլտվություն։",
                show_alert=True
            )



# ── Category URL map ──────────────────────────────────────────────────────────
# callback_data format:  "cat_{property}_{deal}"
#   property: house | apt
#   deal:     sale  | rent | daily

_CATEGORY_CODES: dict[tuple[str, str], int] = {
    ("house", "sale"):  1386,
    ("apt",  "sale"):   60,
    ("house", "rent"):  1377,
    ("apt",  "rent"):   56,
    ("house", "daily"): 1381,
    ("apt",  "daily"):  166,
}

_PROPERTY_LABELS = {"house": "🏠 Տուն", "apt": "🏢 Բնակարան"}
_DEAL_LABELS     = {"sale": "💰 Վաճառք", "rent": "📅 Երկ. վարձ", "daily": "🌙 Օրավարձ"}


def _build_property_keyboard() -> InlineKeyboardMarkup:
    """Step 1 — choose property type."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🏠 Տուն",      callback_data="prop_house"),
        InlineKeyboardButton(text="🏢 Բնակարան", callback_data="prop_apt"),
    ]])


def _build_deal_keyboard(prop: str) -> InlineKeyboardMarkup:
    """Step 2 — choose deal type for the selected property."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="💰 Վաճառք",     callback_data=f"cat_{prop}_sale"),
        ],
        [
            InlineKeyboardButton(text="📅 Երկ. վարձ",  callback_data=f"cat_{prop}_rent"),
        ],
        [
            InlineKeyboardButton(text="🌙 Օրավարձ",    callback_data=f"cat_{prop}_daily"),
        ],
    ])


def _build_pdf_keyboard(listing_id: str) -> InlineKeyboardMarkup:
    """Inline keyboard attached to every listing alert with PDF + Save options."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="📄 PDF (Հաճախորդ)",
                callback_data=f"pdf_client_{listing_id}",
            ),
            InlineKeyboardButton(
                text="📋 PDF (Գործակալ)",
                callback_data=f"pdf_agent_{listing_id}",
            ),
        ],
        [
            InlineKeyboardButton(
                text="💾 Պահպանել",
                callback_data=f"save_{listing_id}",
            ),
        ],
    ])


async def safe_send_message(chat_id: int, text: str, **kwargs) -> bool:
    """Send a message safely with retry for transient network errors."""
    for attempt in range(3):
        try:
            await bot.send_message(chat_id=chat_id, text=text, **kwargs)
            await asyncio.sleep(random.uniform(1.2, 3.0))
            return True
        except TelegramForbiddenError as exc:
            logger.warning("[Bot] User %d blocked the bot. Deactivating. Info: %s", chat_id, exc)
            await database.deactivate_user(chat_id)
            return False
        except (ConnectionResetError, ConnectionAbortedError, ConnectionRefusedError) as exc:
            logger.warning("[Bot] Transient connection error to user %d (attempt %d/3): %s", chat_id, attempt + 1, exc)
            if attempt < 2:
                await asyncio.sleep(2 ** attempt)
            continue
        except Exception as exc:
            exc_str = str(exc).lower()
            if "forbidden" in exc_str or "blocked" in exc_str or "chat not found" in exc_str:
                logger.warning("[Bot] User %d unreachable. Deactivating. Info: %s", chat_id, exc)
                await database.deactivate_user(chat_id)
            else:
                logger.error("[Bot] Failed to send message to user %d: %s", chat_id, exc)
            return False
    return False



# ── Utility ───────────────────────────────────────────────────────────────────

def _uptime_str() -> str:
    secs   = int(time.time() - _start_time)
    h, rem = divmod(secs, 3600)
    m, s   = divmod(rem, 60)
    return f"{h}h {m}m {s}s"


def _cleanup_legacy_cookie_file() -> None:
    """Remove the shared playwright_cookies.json if it still exists."""
    import os as _os
    path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "playwright_cookies.json")
    if _os.path.exists(path):
        try:
            _os.remove(path)
            logger.info("Removed legacy playwright_cookies.json")
        except Exception as exc:
            logger.warning("Could not remove playwright_cookies.json: %s", exc)


# ── Seed helper — runs ONCE on first /start ──────────────────────────────────

async def seed_initial_listings(chat_id: int, url: str) -> None:
    """
    Fetch the current page and silently mark every visible listing as
    already-seen for this user.  No alerts are sent — this prevents the
    107-listing flood on first registration.  After seeding, only listings
    that appear on the NEXT cycle (i.e. posted in the last 3 minutes) will
    trigger an alert.
    """
    try:
        items = await scrape_listings(url, user_id=chat_id)
        # Use batch write to avoid SQLite commit locks and speed up seeding
        await database.save_seen_listings_batch(chat_id, items)
        logger.info("[Seed] Silently seeded %d listings for user %d.", len(items), chat_id)
        
        # Notify the user that they are calibrated and ready
        await safe_send_message(
            chat_id=chat_id,
            text=(
                "✅ <b>Համակարգը պատրաստ է։</b>\n\n"
                "🎯 <i>Այսուհետ յուրաքանչյուր 3 րոպեն մեկ կստանաք միայն նոր և թարմացված հայտարարությունները։</i>"
            )
        )
    except Exception as exc:
        logger.error("[Seed] Failed for user %d: %s", chat_id, exc)


# ── Per-user alert sender ─────────────────────────────────────────────────────

async def send_listing_alert(chat_id: int, item) -> bool:
    """Send a formatted listing alert to a specific user's chat."""
    # Zero-width space inside link creates a hidden image preview in Telegram
    image_prefix = f'<a href="{item.image_url}">&#8203;</a>' if item.image_url else ""
    phone_line   = f"📞 <b>Հեռ.:</b> {item.phone}\n" if getattr(item, 'phone', '') else ""
    caption = (
        f"{image_prefix}🏠 <b>Նոր հայտարարություն!</b>\n\n"
        f"📌 <b>Վերնագիր:</b> {item.title}\n"
        f"💰 <b>Գին:</b> {item.price}\n"
        f"🕐 <b>Տեղադրված:</b> {item.timestamp or 'N/A'}\n"
        f"{phone_line}"
        f"🔗 <a href=\"{item.link}\">{item.link}</a>"
    )
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=caption,
            disable_web_page_preview=False,
            reply_markup=_build_pdf_keyboard(item.listing_id),
        )
        await asyncio.sleep(random.uniform(1.2, 3.0))
        return True
    except TelegramForbiddenError as exc:
        logger.warning("[Bot] User %d blocked the bot. Deactivating. Info: %s", chat_id, exc)
        await database.deactivate_user(chat_id)
    except Exception as exc:
        exc_str = str(exc).lower()
        if "forbidden" in exc_str or "blocked" in exc_str or "chat not found" in exc_str:
            logger.warning("[Bot] User %d unreachable. Deactivating. Info: %s", chat_id, exc)
            await database.deactivate_user(chat_id)
        else:
            logger.error("[Bot] Failed to send message to user %d: %s", chat_id, exc)
    return False



# ── Commands — open to all users ──────────────────────────────────────────────

@dp.message(Command("start"))
async def cmd_start(message: Message, command: CommandObject) -> None:
    """
    /start entry-point. Two flows:
      A) No argument — if already allowed, show category menu. Otherwise, Access Denied.
      B) /start <token> — validate token; if valid, grant access and show welcome.
    """
    user = message.from_user
    if not user:
        return

    token_arg = (command.args or "").strip()

    # ── Flow B: Token redemption ──────────────────────────────────────────────
    if token_arg:
        valid = await database.validate_and_use_token(token_arg)
        if not valid:
            await message.answer(
                f"⚠️ <b>Անվավեր կամ օգտագործված կոդ՝</b>\n\n"
                f"<code>{token_arg}</code>\n\n"
                f"Կարող եք ստանալ նոր հրավերի կոդ ադմինիստրատորից։"
            )
            return

        is_new = await database.grant_access_and_register(
            chat_id=user.id,
            username=user.username,
            first_name=user.first_name,
        )
        logger.info("User %d (%s) redeemed token %r (new=%s).", user.id, user.username, token_arg, is_new)
        intro = (
            f"🎉 <b>Բարի գալուստ, {user.first_name or 'հարգելի օգտատեր'}՛</b>\n\n"
            "🔑 <i>Հրավերի կոդը հաջողությամբ կիրառվել է, և դուք կարող եք օգտվել բոտից։ Ընտրեք կատեգորիա և ես կսկսեմ մոնիտորինգը։</i>\n\n"
        )

    # ── Flow A: No token ──────────────────────────────────────────────────────
    else:
        allowed = await database.is_user_allowed(user.id)
        if not allowed:
            await message.answer(
                "❌ <b>Մուտքն արգելված է։</b>\n\n"
                "Բոտից օգտվելու համար ձեզ անհրաժեշտ է <b>հրավերի կոդ</b> (Invite Token)։\n\n"
                "<i>Ստացեք հրավերի կոդը Ադմինիստրատորից և սկսեք բոտը հետևյալ կերպ՝</i>\n"
                "<code>/start YOUR_TOKEN</code>"
            )
            return

        is_new = await database.register_user(
            chat_id=user.id,
            username=user.username,
            first_name=user.first_name,
        )
        if is_new:
            intro = (
                f"👋 Ողջույն, <b>{user.first_name or 'հարգելի օգտատեր'}՛</b>\n\n"
                "Ես ձեզ ծանուցելու եմ List.am-ի <b>նոր հայտարարությունների</b> մասին ամեն <b>3 րոպեն</b> մեկ։\n\n"
            )
        else:
            intro = (
                f"✅ Բարի վերադարձ, <b>{user.first_name or 'հարգելի օգտատեր'}՛</b>\n\n"
                "Ընտրեք կատեգորիա և ես կսկսեմ մոնիտորինգը։\n\n"
            )

    await message.answer(
        intro + "📌 <b>Ընտրեք գույքի տեսակը՝</b>",
        reply_markup=_build_property_keyboard(),
    )
    logger.info("User %d (%s) started the bot (token=%r).", user.id, user.username, token_arg or None)


# ── Guided Login Flow ─────────────────────────────────────────────────────────

@dp.message(Command("login_guide"))
async def cmd_login_guide(message: Message) -> None:
    """Prompt user to start a secure guided login session (Admin only)."""
    if not message.from_user or message.from_user.id != config.ADMIN_CHAT_ID:
        return

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔑 Բացել մուտքի պատուհանը (Open Login Window)",
                    callback_data="start_guided_login"
                )
            ]
        ]
    )
    await message.answer(
        "🔐 <b>Անվտանգ մուտք List.am (Guided Login)</b>\n\n"
        "Սեղմեք ստորև նշված կոճակը՝ անվտանգ մուտքի պատուհան բացելու համար։\n\n"
        "Մուտք գործելուց հետո համակարգը ավտոմատ կերպով կպահպանի Ձեր սեսիան և կսկսի աշխատել։\n"
        "<b>Դուք կարիք չունեք Ձեր գաղտնաբառը կիսելու բոտի հետ։</b>",
        reply_markup=keyboard
    )


@dp.callback_query(F.data == "start_guided_login")
async def cb_start_guided_login(callback: CallbackQuery) -> None:
    user = callback.from_user
    if not user or user.id != config.ADMIN_CHAT_ID:
        return

    await callback.message.edit_text(
        "⏳ <b>Մուտքի պատուհանը բացվում է...</b>\n\n"
        "Խնդրում ենք կատարել մուտքը բացված բրաուզերի պատուհանում։"
    )
    await callback.answer()

    # ── Start neko container (idempotent) ────────────────────────────
    _dc = _get_docker_client()
    if _dc is not None:
        try:
            neko_ctn = await asyncio.to_thread(_dc.containers.get, "neko")
            if neko_ctn.status != "running":
                logger.info("[Login] Starting neko container (status=%s)...", neko_ctn.status)
                await asyncio.to_thread(neko_ctn.start)
        except _docker.errors.NotFound:
            logger.info("[Login] neko container not found — creating via compose...")
            proc = await asyncio.create_subprocess_exec(
                "docker", "compose", "--profile", "remote-login", "up", "-d", "neko",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            await proc.communicate()
    else:
        logger.warning("[Login] Docker unavailable — skipping neko start, relying on CDP timeout fallback.")

    # ── Wait for CDP port to become reachable (up to ~16s) ───────────
    for _ in range(8):
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection("neko", 9223), timeout=2
            )
            writer.close()
            break
        except (OSError, asyncio.TimeoutError):
            await asyncio.sleep(2)
    else:
        logger.warning("[Login] neko CDP port 9223 not reachable after 16s — proceeding anyway")

    async def _stop_neko():
        """Stop the neko container; log but don't crash on failure."""
        _dc = _get_docker_client()
        if _dc is None:
            logger.warning("[Login] Docker unavailable — cannot stop neko.")
            return
        try:
            ctn = await asyncio.to_thread(_dc.containers.get, "neko")
            if ctn.status == "running":
                await asyncio.to_thread(ctn.stop, timeout=10)
                logger.info("[Login] neko container stopped.")
        except Exception as _stop_err:
            logger.critical("[Login] Failed to stop neko container: %s", _stop_err)

    # Callback when login is successful (redirect to /my detected)
    async def on_success(cookies: list, storage_state: dict | None = None):
        global _admin_session_alerted
        _admin_session_alerted = False  # re-arm admin alert for next expiry

        cookies_json = json.dumps(cookies)
        ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        await database.save_listam_session(user.id, cookies_json, ua, ttl_hours=24)

        if storage_state:
            await database.save_user_storage_state(user.id, storage_state)

        from scraper import get_account_info
        account_name = await get_account_info(cookies) or "List.am Օգտատեր"

        await safe_send_message(
            chat_id=user.id,
            text=(
                f"✅ <b>List.am-ի մուտքը հաջողվեց!</b>\n"
                f"Մուտք եք գործել որպես: <b>{account_name}</b>"
            )
        )
        logger.info("[PW-Guide] User %d completed guided login successfully as %s.", user.id, account_name)

        await _stop_neko()

    async def on_timeout():
        await safe_send_message(
            chat_id=user.id,
            text=(
                "❌ <b>Մուտքի ժամանակը լրացավ կամ ձախողվեց։</b>\n\n"
                "Խնդրում ենք փորձել կրկին /login_guide հրամանով:"
            )
        )
        logger.warning("[PW-Guide] Guided login failed or timed out for user %d.", user.id)

        await _stop_neko()

    asyncio.create_task(
        remote_login.start_remote_login(
            on_success=on_success,
            on_timeout=on_timeout,
            timeout_seconds=300
        )
    )



# ── Category selection — Step 1: property type ────────────────────────────────

@dp.callback_query(F.data.startswith("prop_"))
async def cb_select_property(callback: CallbackQuery) -> None:
    prop = callback.data.split("_", 1)[1]  # "house" or "apt"
    label = _PROPERTY_LABELS.get(prop, prop)

    await callback.message.edit_text(
        f"🏷 <b>Ընտրված՝</b> {label}\n\n"
        "📋 <b>Ընտրեք գործարքի տեսակը՝</b>",
        reply_markup=_build_deal_keyboard(prop),
    )
    await callback.answer()


# ── Category selection — Step 2: deal type ───────────────────────────────────

@dp.callback_query(F.data.startswith("cat_"))
async def cb_select_category(callback: CallbackQuery) -> None:
    _, prop, deal = callback.data.split("_", 2)  # e.g. "cat", "house", "sale"
    code = _CATEGORY_CODES.get((prop, deal))

    if not code:
        await callback.answer("⚠️ Անհայտ կատեգորիա", show_alert=True)
        return

    url = f"https://www.list.am/category/{code}"
    chat_id = callback.from_user.id

    prop_label = _PROPERTY_LABELS.get(prop, prop)
    deal_label = _DEAL_LABELS.get(deal, deal)

    # Save URL, then activate monitoring (user was inactive until now)
    await database.set_user_url(chat_id, url)
    await database.activate_user(chat_id)

    # ── Admin-session guard ───────────────────────────────────────────────
    admin_sess = await database.get_listam_session(config.ADMIN_CHAT_ID)
    if not admin_sess:
        if callback.from_user.id == config.ADMIN_CHAT_ID:
            msg = (
                "⚠️ <b>Ձեր List.am սեսիան ավարտվել է կամ բացակայում է։</b>\n\n"
                "Խնդրում ենք մուտք գործել <b>/login_guide</b> հրամանով։"
            )
        else:
            msg = (
                "⏳ <b>Ժամանակավոր անհասանելի է</b>\n\n"
                "Հեռախոսահամարների ցուցադրումը PDF-ներում այս պահին հասանելի չէ։\n"
                "Խնդրում ենք փորձել մի փոքր ուշ։"
            )
        await safe_send_message(chat_id=chat_id, text=msg)

    await callback.message.edit_text(
        f"✅ <b>Կատեգորիան ընտրված է։</b>\n\n"
        f"🏷 <b>Տեսակ՝</b> {prop_label}\n"
        f"📋 <b>Գործարք՝</b> {deal_label}\n"
        f"🔗 <b>Հղում՝</b> <a href=\"{url}\">{url}</a>\n\n"
        "⏳ <i>Համակարգը պատրաստվում է․ կստանաք միայն <b>նոր</b> հայտարարությունները։</i>\n\n"
        "📋 <b>Հրամաններ՝</b>\n"
        "  /start — Փոխել կատեգորիան\n"
        "  /stop — Ժամ. դադարեցնել ծանուցումները\n"
        "  /status — Ձեր վիճակագրությունը\n"
        "  /delete — Ջնջել հաշիվը\n"
        "  /saved — Դիտել պահպանված հայտարարությունները\n"
        "  /search — Փնտրել պահպանվածների մեջ\n"
        "  /reset — Մաքրել պատմությունը և սկսել նոր հաշվարկից\n"
        "  /set_url — Փոփոխել հետևվող URL-ը (առաջադեմ)"
    )
    await callback.answer()

    # Silent seed so first cycle doesn't flood
    asyncio.create_task(seed_initial_listings(chat_id, url))
    logger.info("User %d selected category %s (prop=%s, deal=%s, url=%s).", chat_id, code, prop, deal, url)


@dp.message(Command("stop"))
async def cmd_stop(message: Message) -> None:
    if not message.from_user:
        return
    await database.deactivate_user(message.from_user.id)
    await message.answer(
        "⏸ <b>Ծանուցումները ժամանակավորապես դադարեցված են։</b>\n\n"
        "Ձեր տվյալները կամ պատմությունը <b>ՉԵՆ ջնջվել</b>։ Դուք պարզապես այլևս նոր նամակներ չեք ստանա, մինչև չուղարկեք /start հրամանը։"
    )
    logger.info("User %d paused monitoring.", message.from_user.id)


@dp.message(Command("reset"))
async def cmd_reset(message: Message) -> None:
    """Wipe seen history and re-seed so the user gets a clean baseline."""
    if not message.from_user:
        return

    db_user = await database.get_user(message.from_user.id)
    if not db_user:
        await message.answer("⚠️ You're not registered yet. Send /start to begin.")
        return

    removed = await database.clear_seen_listings(message.from_user.id)
    await message.answer(
        f"🔄 <b>History cleared</b> ({removed} listings wiped).\n"
        "⏳ <i>Re-seeding the current page — alerts will only fire for truly new listings.</i>"
    )
    asyncio.create_task(seed_initial_listings(message.from_user.id, db_user.target_url))
    logger.info("User %d reset their seen history (%d rows removed).", message.from_user.id, removed)


@dp.message(Command("delete"))
async def cmd_delete(message: Message) -> None:
    """Ask for confirmation before permanently deleting the user's account."""
    if not message.from_user:
        return

    db_user = await database.get_user(message.from_user.id)
    if not db_user:
        await message.answer("⚠️ You're not registered yet. Send /start to begin.")
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Այո, ջնջել", callback_data="confirm_delete"),
            InlineKeyboardButton(text="❌ Չեղարկել", callback_data="cancel_delete"),
        ]
    ])
    await message.answer(
        "⚠️ <b>Ուշադրություն։</b>\n\n"
        "Եթե սեղմեք <b>Այո, ջնջել</b>, ձեր տվյալները ամբողջությամբ կջնջվեն համակարգից։\n"
        "• Ձեր գրանցած URL-ը կջնջվի\n"
        "• Ձեր պատմությունը (տեսած հայտարարությունները) կջնջվի\n"
        "• Բոտը կդադարի ձեզ նամակներ ուղարկել\n\n"
        "Ցանկանո՞ւմ եք ջնջել ձեր հաշիվը։",
        reply_markup=keyboard,
    )


@dp.callback_query(F.data == "confirm_delete")
async def cb_confirm_delete(callback: CallbackQuery) -> None:
    """Permanently delete the user's account and all their data."""
    chat_id = callback.from_user.id
    deleted = await database.delete_user(chat_id)
    await database.delete_listam_session(chat_id)
    await database.delete_user_storage_state(chat_id)
    await callback.message.edit_reply_markup(reply_markup=None)  # Remove buttons
    if deleted:
        await callback.message.answer(
            "🗑 <b>Ձեր հաշիվը և բոլոր տվյալները հաջողությամբ ջնջվեցին բոտից։</b>\n\n"
            "Եթե ցանկանաք նորից միանալ, կարող եք ուղարկել /start հրամանը։"
        )
        logger.info("User %d permanently deleted their account.", chat_id)
    else:
        await callback.message.answer("⚠️ Օգտատերը չի գտնվել համակարգում։")
    await callback.answer()


@dp.callback_query(F.data == "cancel_delete")
async def cb_cancel_delete(callback: CallbackQuery) -> None:
    """Cancel the delete request — do nothing."""
    await callback.message.edit_reply_markup(reply_markup=None)  # Remove buttons
    await callback.message.answer("✅ <b>Ջնջումը չեղարկվեց։</b> Ձեր հաշիվը մնում է ակտիվ։")
    await callback.answer()


# ── PDF brochure callbacks ────────────────────────────────────────────────────

def _generate_pdf_filename(full_address: str, area_sqm: str, title: str, version_suffix: str) -> str:
    """Generate a sanitized, descriptive filename containing district/region and sqm."""
    region = ""
    if full_address:
        parts = [p.strip() for p in full_address.split(",") if p.strip()]
        if len(parts) >= 2:
            region = parts[1]
        elif len(parts) == 1:
            region = parts[0]
            
    if not region and title and " — " in title:
        region = title.split(" — ")[-1].strip()

    if not region:
        region = "Գույք"
        
    area = area_sqm.strip() if area_sqm else ""
    if area:
        # Remove anything in parentheses (e.g. "(ընդհանուր)", "(կառուցապատված)")
        import re
        area = re.sub(r'\(.*?\)', '', area).strip()
        if "ք.մ." not in area and "քմ" not in area and "sq" not in area.lower():
            area = f"{area} ք.մ."
            
    if area:
        base_name = f"{region}, {area} ({version_suffix})"
    else:
        base_name = f"{region} ({version_suffix})"
        
    import re
    sanitized = re.sub(r'[\\/*?:"<>|]', "", base_name)
    sanitized = re.sub(r'\s+', " ", sanitized).strip()
    return f"{sanitized}.pdf"


async def _parse_listing_from_message(msg, user_id: int, listing_id: str) -> dict:
    """Parse title/price/timestamp/phone from alert message text + DB seen_listing."""
    result = {"title": "N/A", "price": "N/A", "timestamp": "N/A", "phone": "", "scraped_data": {}}
    if msg and msg.text:
        for line in msg.text.splitlines():
            if "Վերնագիր:" in line:
                result["title"] = line.split(":", 1)[-1].strip()
            elif "Գին:" in line:
                result["price"] = line.split(":", 1)[-1].strip()
            elif "Տեղադրված:" in line:
                result["timestamp"] = line.split(":", 1)[-1].strip()
            elif "Հեռ.:" in line:
                result["phone"] = line.split(":", 1)[-1].strip()
    seen_item = await database.get_seen_listing(user_id, listing_id)
    if seen_item:
        result["scraped_data"] = {
            "title": seen_item.title,
            "price": seen_item.price,
            "link": seen_item.link,
            "image_url": seen_item.image_url,
            "timestamp": seen_item.timestamp_str,
            "phone": seen_item.phone or "",
        }
    return result


@dp.callback_query(F.data.startswith("pdf_client_"))
async def cb_pdf_client(callback: CallbackQuery) -> None:
    """Generate a white-label (client) PDF brochure for the listing."""
    await callback.answer("⏳ Պատրաստում ենք PDF-ը...", show_alert=False)
    listing_id = callback.data.removeprefix("pdf_client_")
    chat_id = callback.from_user.id
    msg = callback.message

    # ── Admin-session check (non-blocking) ────────────────────────────────
    admin_sess = await database.get_listam_session(config.ADMIN_CHAT_ID)
    if not admin_sess:
        if callback.from_user.id == config.ADMIN_CHAT_ID:
            msg_text = (
                "⚠️ <b>Ձեր List.am սեսիան ավարտվել է կամ բացակայում է։</b>\n\n"
                "Խնդրում ենք մուտք գործել <b>/login_guide</b> հրամանով։"
            )
        else:
            msg_text = (
                "⏳ <b>Ժամանակավոր անհասանելի է</b>\n\n"
                "Հեռախոսահամարի ցուցադրումը PDF-ում այս պահին հասանելի չէ։\n"
                "Խնդրում ենք փորձել մի փոքր ուշ։"
            )
        asyncio.create_task(safe_send_message(chat_id=chat_id, text=msg_text))

    parsed = await _parse_listing_from_message(msg, callback.from_user.id, listing_id)
    title = parsed["title"]
    price = parsed["price"]
    timestamp = parsed["timestamp"]
    phone = parsed["phone"]
    scraped_data = parsed["scraped_data"]

    status_msg = await bot.send_message(
        chat_id=callback.from_user.id,
        text="⏳ Պատրաստվում է PDF..."
    )
    try:
        pdf_bytes, area_sqm, phone_out, full_address, owner_name = await generate_brochure_pdf(
            listing_id=listing_id,
            title=title,
            price=price,
            timestamp=timestamp,
            phone=phone if phone != "N/A" else "",
            is_agent_version=False,
            user_id=callback.from_user.id,
            scraped_data=scraped_data,
        )
        phone = phone_out or phone
        filename = _generate_pdf_filename(full_address, area_sqm, title, "Հաճախորդ")
        await bot.send_document(
            chat_id=callback.from_user.id,
            document=BufferedInputFile(pdf_bytes, filename=filename),
            caption=f"📄 <b>PDF Brochure</b> — {title}\n📞 <b>Հեռախոս:</b> {phone or 'N/A'}\n<i>Հաճախորդի տարբերակ (white-label)</i>",
        )
    except Exception as exc:
        logger.error("[PDF] Client brochure error for %s: %s", listing_id, exc)
        await bot.send_message(
            callback.from_user.id,
            f"❌ PDF-ի ստեղծումը ձախողվեց։ Խնդրում ենք կրկին փորձել։\n<code>{exc}</code>",
        )
    finally:
        try:
            await bot.delete_message(chat_id=callback.from_user.id, message_id=status_msg.message_id)
        except Exception:
            pass


@dp.callback_query(F.data.startswith("pdf_agent_"))
async def cb_pdf_agent(callback: CallbackQuery) -> None:
    """Generate a full-detail (agent) PDF brochure for the listing."""
    await callback.answer("⏳ Պատրաստում ենք PDF-ը...", show_alert=False)
    listing_id = callback.data.removeprefix("pdf_agent_")
    chat_id = callback.from_user.id
    msg = callback.message

    # ── Admin-session check (non-blocking) ────────────────────────────────
    admin_sess = await database.get_listam_session(config.ADMIN_CHAT_ID)
    if not admin_sess:
        if callback.from_user.id == config.ADMIN_CHAT_ID:
            msg_text = (
                "⚠️ <b>Ձեր List.am սեսիան ավարտվել է կամ բացակայում է։</b>\n\n"
                "Խնդրում ենք մուտք գործել <b>/login_guide</b> հրամանով։"
            )
        else:
            msg_text = (
                "⏳ <b>Ժամանակավոր անհասանելի է</b>\n\n"
                "Հեռախոսահամարի ցուցադրումը PDF-ում այս պահին հասանելի չէ։\n"
                "Խնդրում ենք փորձել մի փոքր ուշ։"
            )
        asyncio.create_task(safe_send_message(chat_id=chat_id, text=msg_text))

    parsed = await _parse_listing_from_message(msg, callback.from_user.id, listing_id)
    title = parsed["title"]
    price = parsed["price"]
    timestamp = parsed["timestamp"]
    phone = parsed["phone"]
    scraped_data = parsed["scraped_data"]

    status_msg = await bot.send_message(
        chat_id=callback.from_user.id,
        text="⏳ Պատրաստվում է PDF..."
    )
    try:
        pdf_bytes, area_sqm, phone_out, full_address, owner_name = await generate_brochure_pdf(
            listing_id=listing_id,
            title=title,
            price=price,
            timestamp=timestamp,
            phone=phone if phone != "N/A" else "",
            is_agent_version=True,
            user_id=callback.from_user.id,
            scraped_data=scraped_data,
        )
        phone = phone_out or phone
        filename = _generate_pdf_filename(full_address, area_sqm, title, "Գործակալ")
        await bot.send_document(
            chat_id=callback.from_user.id,
            document=BufferedInputFile(pdf_bytes, filename=filename),
            caption=f"📋 <b>PDF Brochure</b> — {title}\n📞 <b>Հեռախոս:</b> {phone or 'N/A'}\n<i>Գործակալի տարբերակ (մանրամասն)</i>",
        )
    except Exception as exc:
        logger.error("[PDF] Agent brochure error for %s: %s", listing_id, exc)
        await bot.send_message(
            callback.from_user.id,
            f"❌ PDF-ի ստեղծումը ձախողվեց։ Խնդրում ենք կրկին փորձել։\n<code>{exc}</code>",
        )
    finally:
        try:
            await bot.delete_message(chat_id=callback.from_user.id, message_id=status_msg.message_id)
        except Exception:
            pass


# ── Saved listings / in-memory pending-note state ──────────────────────────────

_pending_notes: dict[int, tuple[int, datetime]] = {}  # user_id -> (saved_listing_id, requested_at)
_search_cache: dict[int, list] = {}  # user_id -> list[SavedListing] for /search pagination


_NOTE_TIMEOUT_MINUTES = 5


@dp.callback_query(F.data.startswith("save_"))
async def cb_save_listing(callback: CallbackQuery) -> None:
    """Save a listing snapshot from the alert's seen_listing DB record."""
    listing_id = callback.data.removeprefix("save_")
    user_id = callback.from_user.id
    msg = callback.message

    seen = await database.get_seen_listing(user_id, listing_id)
    if not seen:
        await callback.answer("❌ Հայտարարությունը չի գտնվել", show_alert=True)
        return

    parsed = await _parse_listing_from_message(msg, user_id, listing_id)
    scraped = parsed["scraped_data"]

    snapshot = {
        "title":         parsed["title"],
        "price":         parsed["price"],
        "full_address":  "N/A",
        "owner_name":    "Սեփականատեր",
        "phone":         parsed["phone"] if parsed["phone"] != "N/A" else scraped.get("phone", ""),
        "timestamp":     parsed["timestamp"],
        "description":   "",
        "spec_groups":   [],
        "gallery_urls":  [scraped.get("image_url")] if scraped.get("image_url") else [],
    }

    row = await database.save_listing(user_id, listing_id, snapshot)

    new_kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📄 PDF (Հաճախորդ)", callback_data=f"pdf_client_{listing_id}"),
            InlineKeyboardButton(text="📋 PDF (Գործակալ)", callback_data=f"pdf_agent_{listing_id}"),
        ],
        [
            InlineKeyboardButton(text="✅ Պահպանված է", callback_data="noop"),
            InlineKeyboardButton(text="✏️ Նշում", callback_data=f"note_{row.id}"),
        ],
    ])

    try:
        await callback.message.edit_reply_markup(reply_markup=new_kb)
    except Exception:
        pass
    await callback.answer("✅ Պահպանվեց!", show_alert=False)


@dp.callback_query(F.data.startswith("note_"))
async def cb_ask_note(callback: CallbackQuery) -> None:
    """Prompt the user to reply with a note for this saved listing."""
    saved_id_str = callback.data.removeprefix("note_")
    try:
        saved_id = int(saved_id_str)
    except ValueError:
        await callback.answer("❌ Սխալ հղում", show_alert=True)
        return

    user_id = callback.from_user.id
    _pending_notes[user_id] = (saved_id, datetime.now(timezone.utc))
    await callback.message.answer(
        "✏️ Խնդրում եմ գրեք Ձեր նշումը այս հայտարարության համար "
        "(պարզապես ուղարկեք տեքստը որպես պատասխան այս հաղորդագրությանը):"
    )
    await callback.answer()


@dp.message(F.text & ~F.text.startswith("/"))
async def handle_saved_listing_note(message: Message) -> None:
    """Catch replies that provide a note for a previously saved listing."""
    if not message.from_user:
        return
    user_id = message.from_user.id
    entry = _pending_notes.pop(user_id, None)
    if entry is None:
        return

    saved_id, requested_at = entry
    if datetime.now(timezone.utc) - requested_at > timedelta(minutes=_NOTE_TIMEOUT_MINUTES):
        logger.debug("[Note] Stale note request for user %d expired — ignored.", user_id)
        return  # let the message fall through (not consumed as a note)

    note_text = (message.text or "").strip()
    if not note_text:
        await message.reply("❌ Նշումը չի կարող դատարկ լինել:")
        _pending_notes[user_id] = (saved_id, datetime.now(timezone.utc))  # re-arm with fresh timeout
        return

    ok = await database.update_saved_listing_note(user_id, saved_id, note_text)
    if ok:
        await message.reply("✅ Նշումը պահպանվեց!")
    else:
        await message.reply("❌ Նշումը պահպանել չհաջողվեց (հայտարարությունը չի գտնվել):")


@dp.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    """No-op for disabled buttons."""
    await callback.answer()


# ── Saved-listing card rendering ───────────────────────────────────────────────

def _parse_image_paths(listing) -> list[str]:
    """Parse the image_paths JSON column and return paths that still exist on disk."""
    if not listing.image_paths:
        return []
    try:
        paths = json.loads(listing.image_paths)
        return [p for p in paths if os.path.exists(p)]
    except Exception:
        return []


def _render_saved_listing_card(
    listing,
    index: int,
    total: int,
    context: str,
    offset: int,
) -> tuple[str, InlineKeyboardMarkup, str | None]:
    """Build caption, keyboard, and optional photo path for a saved listing card."""
    parts = [f"📌 <b>{listing.title or 'N/A'}</b>"]
    parts.append(f"🔗 https://www.list.am/item/{listing.listing_id}")
    if listing.timestamp:
        parts.append(f"🕐 {listing.timestamp}")
    parts.append(f"💰 <b>Գին:</b> {listing.price or 'N/A'}")
    if listing.full_address and listing.full_address != "N/A":
        parts.append(f"📍 <b>Հասցե:</b> {listing.full_address}")
    if listing.phone:
        parts.append(f"📞 <b>Հեռ.:</b> {listing.phone}")
    if listing.note:
        parts.append(f"✏️ <b>Նշում:</b> {listing.note}")
    parts.append(f"\n—— {index + 1} / {total} ——")
    caption = "\n".join(parts)

    paths = _parse_image_paths(listing)
    photo_path = paths[0] if paths else None

    kb_buttons = []
    row_prev_next = []
    if offset > 0:
        row_prev_next.append(InlineKeyboardButton(text="⬅️ Նախորդ", callback_data=f"{context}_page_{offset - 1}"))
    if offset < total - 1:
        row_prev_next.append(InlineKeyboardButton(text="➡️ Հաջորդ", callback_data=f"{context}_page_{offset + 1}"))
    if row_prev_next:
        kb_buttons.append(row_prev_next)
    kb_buttons.append([InlineKeyboardButton(text="🗑 Ջնջել", callback_data=f"del_{context}_{listing.id}_{offset}")])

    return caption, InlineKeyboardMarkup(inline_keyboard=kb_buttons), photo_path


async def _send_listing_card(chat_id: int, caption: str, kb: InlineKeyboardMarkup, photo_path: str | None):
    """Send a listing card as a photo (if available) or as a text message."""
    if photo_path:
        try:
            return await bot.send_photo(chat_id, photo=FSInputFile(photo_path), caption=caption, reply_markup=kb)
        except Exception:
            pass
    return await bot.send_message(chat_id, text=caption, parse_mode="HTML", reply_markup=kb)


async def _update_listing_message(msg, caption: str, kb: InlineKeyboardMarkup, photo_path: str | None):
    """Edit an existing listing card message, handling both photo and text messages."""
    if photo_path:
        try:
            media = InputMediaPhoto(media=FSInputFile(photo_path), caption=caption, parse_mode="HTML")
            await msg.edit_media(media, reply_markup=kb)
            return
        except Exception:
            pass
    try:
        await msg.edit_caption(caption=caption, reply_markup=kb)
    except Exception:
        await msg.edit_text(caption, parse_mode="HTML", reply_markup=kb)


# ── /saved command ──────────────────────────────────────────────────────────────

@dp.message(Command("saved"))
async def cmd_saved(message: Message) -> None:
    """Browse saved listings, one per page, newest first."""
    if not message.from_user:
        return
    user_id = message.from_user.id
    total = await database.count_saved_listings(user_id)
    if total == 0:
        await message.answer("📭 Դեռ ոչ մի պահպանված հայտարարություն չունեք:")
        return
    listings = await database.list_saved_listings(user_id, offset=0, limit=1)
    caption, kb, photo_path = _render_saved_listing_card(listings[0], 0, total, "saved", 0)
    await _send_listing_card(message.chat.id, caption, kb, photo_path)


@dp.callback_query(F.data.startswith("saved_page_"))
async def cb_saved_page(callback: CallbackQuery) -> None:
    """Navigate pages in /saved results."""
    offset_str = callback.data.removeprefix("saved_page_")
    try:
        offset = int(offset_str)
    except ValueError:
        await callback.answer()
        return
    user_id = callback.from_user.id
    total = await database.count_saved_listings(user_id)
    if offset < 0 or offset >= total:
        await callback.answer("❌ Սխալ էջ", show_alert=True)
        return
    listings = await database.list_saved_listings(user_id, offset=offset, limit=1)
    caption, kb, photo_path = _render_saved_listing_card(listings[0], offset, total, "saved", offset)
    await _update_listing_message(callback.message, caption, kb, photo_path)
    await callback.answer()


# ── /search command ───────────────────────────────────────────────────────────────

@dp.message(Command("search"))
async def cmd_search(message: Message, command: CommandObject) -> None:
    """Search saved listings by title or address and browse results."""
    if not message.from_user:
        return
    query = (command.args or "").strip()
    if not query:
        await message.answer(
            "📝 <b>Օգտագործեք՝</b>\n"
            "<code>/search &lt;բառ&gt;</code>\n\n"
            "Օրինակ՝ <code>/search Կենտրոն</code>"
        )
        return
    user_id = message.from_user.id
    results = await database.search_saved_listings(user_id, query)
    if not results:
        await message.answer(f"🔍 <b>«{query}»</b> — ոչինչ չի գտնվել:")
        return
    _search_cache[user_id] = results
    caption, kb, photo_path = _render_saved_listing_card(results[0], 0, len(results), "search", 0)
    await _send_listing_card(message.chat.id, caption, kb, photo_path)


@dp.callback_query(F.data.startswith("search_page_"))
async def cb_search_page(callback: CallbackQuery) -> None:
    """Navigate pages in /search results."""
    offset_str = callback.data.removeprefix("search_page_")
    try:
        offset = int(offset_str)
    except ValueError:
        await callback.answer()
        return
    user_id = callback.from_user.id
    results = _search_cache.get(user_id)
    if not results or offset < 0 or offset >= len(results):
        await callback.answer("❌ Արդյունքները ժամկետանց են, խնդրում ենք կրկին որոնել:", show_alert=True)
        return
    listing = results[offset]
    caption, kb, photo_path = _render_saved_listing_card(listing, offset, len(results), "search", offset)
    await _update_listing_message(callback.message, caption, kb, photo_path)
    await callback.answer()


# ── Delete from saved / search ─────────────────────────────────────────────────

@dp.callback_query(F.data.startswith("del_saved_"))
async def cb_del_saved(callback: CallbackQuery) -> None:
    """Delete a listing from /saved pagination and advance to the next card."""
    parts = callback.data.split("_")
    if len(parts) < 4:
        return
    try:
        pk_id = int(parts[2])
        offset = int(parts[3])
    except ValueError:
        await callback.answer()
        return
    user_id = callback.from_user.id
    ok = await database.delete_saved_listing(user_id, pk_id)
    if not ok:
        await callback.answer("❌ Չի գտնվել", show_alert=True)
        return
    total = await database.count_saved_listings(user_id)
    if total == 0:
        await callback.message.edit_text("🗑 Բոլոր պահպանվածները ջնջված են:")
        await callback.answer("✅ Ջնջվեց!")
        return
    new_offset = min(offset, total - 1)
    listings = await database.list_saved_listings(user_id, offset=new_offset, limit=1)
    caption, kb, photo_path = _render_saved_listing_card(listings[0], new_offset, total, "saved", new_offset)
    await _update_listing_message(callback.message, caption, kb, photo_path)
    await callback.answer("✅ Ջնջվեց!")


@dp.callback_query(F.data.startswith("del_search_"))
async def cb_del_search(callback: CallbackQuery) -> None:
    """Delete a listing from /search results and show the next result."""
    parts = callback.data.split("_")
    if len(parts) < 4:
        return
    try:
        pk_id = int(parts[2])
        offset = int(parts[3])
    except ValueError:
        await callback.answer()
        return
    user_id = callback.from_user.id
    ok = await database.delete_saved_listing(user_id, pk_id)
    if not ok:
        await callback.answer("❌ Չի գտնվել", show_alert=True)
        return
    cached = _search_cache.get(user_id, [])
    cached = [r for r in cached if r.id != pk_id]
    if cached:
        _search_cache[user_id] = cached
        new_offset = min(offset, len(cached) - 1)
        listing = cached[new_offset]
        caption, kb, photo_path = _render_saved_listing_card(listing, new_offset, len(cached), "search", new_offset)
        await _update_listing_message(callback.message, caption, kb, photo_path)
    else:
        _search_cache.pop(user_id, None)
        await callback.message.edit_text("🗑 Որոնման արդյունքում այլևս ոչինչ չկա:")
    await callback.answer("✅ Ջնջվեց!")


@dp.message(Command("status"))
async def cmd_status(message: Message) -> None:
    if not message.from_user:
        return

    db_user = await database.get_user(message.from_user.id)
    if not db_user:
        await message.answer("⚠️ You're not registered yet. Send /start to begin.")
        return

    stats      = await database.get_user_stats(message.from_user.id)
    latest_str = (
        stats["latest"].strftime("%Y-%m-%d %H:%M UTC")
        if stats.get("latest") else "Not yet"
    )

    # Session status line — admin only
    session_line = ""
    if message.from_user.id == config.ADMIN_CHAT_ID:
        _sess = await database.get_listam_session(message.from_user.id)
        _status = "❌ Սեսիան հնացել է / բացակայում է"
        if _sess:
            try:
                _c = json.loads(_sess.cookies_json)
                if is_session_valid(_c):
                    _status = "✅ Սեսիան ակտիվ է"
            except Exception:
                pass
        session_line = f"\n🔑 <b>List.am Session:</b> {_status}"

    await message.answer(
        "📊 <b>Your Monitoring Status</b>\n\n"
        f"⏱ <b>Bot uptime:</b> {_uptime_str()}\n"
        f"🎯 <b>Monitoring:</b> <a href=\"{db_user.target_url}\">{db_user.target_url}</a>\n"
        f"🗄 <b>Listings seen:</b> {stats['total']}\n"
        f"🕐 <b>Last alert sent:</b> {latest_str}\n"
        f"🟢 <b>Active:</b> {'Yes' if db_user.is_active else 'No — send /start to resume'}"
        f"{session_line}"
    )


@dp.message(Command("set_url"))
async def cmd_set_url(message: Message) -> None:
    if not message.from_user:
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().startswith("http"):
        await message.answer(
            "⚠️ Usage: <code>/set_url https://www.list.am/category/60</code>\n\n"
            "Օրինակներ՝\n"
            "  Բնակարանների վարձակալություն՝ <code>https://www.list.am/category/60</code>\n"
            "  Տների վաճառք՝ <code>https://www.list.am/category/63</code>"
        )
        return

    url_input = parts[1].strip()

    # Auto-correct common typos like list.amcategory to list.am/category
    if "list.amcategory" in url_input:
        url_input = url_input.replace("list.amcategory", "list.am/category")

    # Validate that it is a valid list.am category URL
    if "list.am/category/" not in url_input and "list.am/en/category/" not in url_input and "list.am/ru/category/" not in url_input:
        await message.answer("⚠️ Խնդրում ենք տրամադրել ճիշտ List.am category հղում (օրինակ՝ <code>https://www.list.am/category/60</code>)։")
        return

    # Auto-register if the user somehow hasn't started yet
    if not await database.get_user(message.from_user.id):
        await database.register_user(
            chat_id=message.from_user.id,
            username=message.from_user.username,
            first_name=message.from_user.first_name,
        )

    await database.set_user_url(message.from_user.id, url_input)
    await message.answer(
        "✅ <b>URL-ը հաջողությամբ թարմացվեց։</b>\n\n"
        f"🎯 <b>Մոնիտորինգ՝</b> <a href=\"{url_input}\">{url_input}</a>\n"
        "⏳ <i>Կատարվում է նոր բազայի ստեղծում․․․ Ձեզ կուղարկվեն միայն այս պահից հետո ավելացված նոր հայտարարությունները։</i>"
    )
    asyncio.create_task(seed_initial_listings(message.from_user.id, url_input))
    logger.info("User %d set URL to: %s and triggered silent seed.", message.from_user.id, url_input)


# ── Admin-only commands ───────────────────────────────────────────────────────

@dp.message(Command("admin_stats"))
async def cmd_admin_stats(message: Message) -> None:
    if not message.from_user or message.from_user.id != config.ADMIN_CHAT_ID:
        return  # silently ignore non-admins

    stats = await database.get_global_stats()
    users = await database.get_all_active_users()

    user_lines = "\n".join(
        f"  • {u.first_name or u.username or u.chat_id} "
        f"— <a href=\"{u.target_url}\">{u.target_url[:60]}</a>"
        for u in users[:25]
    ) or "  (none registered yet)"

    await message.answer(
        "🔐 <b>Admin Global Stats</b>\n\n"
        f"👥 <b>Active users:</b> {stats['total_users']}\n"
        f"🗄 <b>Total alerts sent:</b> {stats['total_listings']}\n"
        f"⏱ <b>Uptime:</b> {_uptime_str()}\n\n"
        f"<b>Active users & URLs:</b>\n{user_lines}"
    )


# ── Admin: token generation ───────────────────────────────────────────────────

@dp.message(Command("generate_token"))
async def cmd_generate_token(message: Message) -> None:
    """Generate a single-use 6-character invite token (Admin only)."""
    if not message.from_user or message.from_user.id != config.ADMIN_CHAT_ID:
        return

    token = await database.create_invite_token()
    await message.answer(
        "🎟 <b>Նոր հրավերի կոդ</b>\n\n"
        f"<code>{token}</code>\n\n"
        "Ուղարկեք այս կոդը բոտին միանալու համար՝\n"
        f"<code>/start {token}</code>\n\n"
        "<i>Կարող է օգտագործվել <b>մեկ անգամ</b> միայն։</i>"
    )
    logger.info("Admin generated invite token: %s", token)


# ── Admin: manual grant / revoke ─────────────────────────────────────────────

@dp.message(Command("grant"))
async def cmd_grant(message: Message, command: CommandObject) -> None:
    """/grant <user_id>  — Manually whitelist a user ID (Admin only)."""
    if not message.from_user or message.from_user.id != config.ADMIN_CHAT_ID:
        return

    raw = (command.args or "").strip()
    if not raw.isdigit():
        await message.answer(
            "⚠️ <b>Ձևաչափը սխալ է:</b>\n<code>/grant 123456789</code>"
        )
        return

    uid = int(raw)
    existed = await database.set_user_allowed(uid, True)
    if existed:
        await message.answer(f"✅ Օգտատեր <code>{uid}</code>-ի մուտքը <b>բացվել է</b>։")
    else:
        await message.answer(
            f"⚠️ <code>{uid}</code> ID-ով օգտատեր բազայում չկա: Նա պետք է գոնե մեկ անգամ սեղմի /start կամ օգտագործի հրավերի կոդ:"
        )
    logger.info("Admin granted access to user %d (existed=%s).", uid, existed)


@dp.message(Command("revoke"))
async def cmd_revoke(message: Message, command: CommandObject) -> None:
    """/revoke <user_id>  — Block a user (Admin only)."""
    if not message.from_user or message.from_user.id != config.ADMIN_CHAT_ID:
        return

    raw = (command.args or "").strip()
    if not raw.isdigit():
        await message.answer(
            "⚠️ <b>Ձևաչափը սխալ է:</b>\n<code>/revoke 123456789</code>"
        )
        return

    uid = int(raw)
    if uid == config.ADMIN_CHAT_ID or uid in config.ALLOWED_USER_IDS:
        await message.answer(
            "⚠️ Ադմինիստրատորի կամ լիազորված օգտատերերի մուտքը հնարավոր չէ սահմանափակել:"
        )
        return

    existed = await database.set_user_allowed(uid, False)
    if existed:
        await message.answer(f"🚫 Օգտատեր <code>{uid}</code>-ի մուտքը <b>արգելափակվել է</b>։")
    else:
        await message.answer(f"⚠️ <code>{uid}</code> ID-ով օգտատեր բազայում չկա:")
    logger.info("Admin revoked access for user %d (existed=%s).", uid, existed)


@dp.message(Command("users"))
async def cmd_users(message: Message) -> None:
    """/users — List all allowed users (Admin only)."""
    if not message.from_user or message.from_user.id != config.ADMIN_CHAT_ID:
        return

    allowed_users = await database.get_allowed_users()

    if not allowed_users:
        await message.answer("📋 Թույլատրված օգտատերեր չկան։")
        return

    lines = ["👥 <b>Թույլատրված օգտատերեր</b>\n"]
    for i, u in enumerate(allowed_users, start=1):
        name = (u.first_name or "—").strip()
        username = f"@{u.username}" if u.username else "—"
        lines.append(
            f"{i}. <b>{name}</b>\n"
            f"   👤 {username}\n"
            f"   🆔 <code>{u.chat_id}</code>\n"
        )

    # Send in chunks to respect Telegram's 4096-char limit
    chunk: list[str] = [lines[0]]
    for entry in lines[1:]:
        if len("\n".join(chunk)) + len(entry) > 3800:
            await message.answer("\n".join(chunk))
            chunk = []
        chunk.append(entry)
    if chunk:
        await message.answer("\n".join(chunk))

    logger.info("Admin requested user list (%d users).", len(allowed_users))



# ── Multi-user scrape loop ────────────────────────────────────────────────────


async def scrape_loop() -> None:
    """
    Infinite loop. Each cycle:
      1. Load all active users from DB.
      2. Group by unique target_url — scrape each URL once.
      3. For every user watching that URL, find listings new to THEM and alert.
      4. Sleep a randomised interval before the next cycle.
    """
    await asyncio.sleep(5)  # let bot fully start

    while True:
        try:
            users = await database.get_all_active_users()

            if not users:
                logger.info("[Loop] No active users — skipping cycle.")
            else:
                # ── Admin session check (one-time alert per expiry) ──────────
                global _admin_session_alerted
                _admin_sess = await database.get_listam_session(config.ADMIN_CHAT_ID)
                _admin_has_session = False
                if _admin_sess:
                    try:
                        import json as _j
                        _c = _j.loads(_admin_sess.cookies_json)
                        _admin_has_session = is_session_valid(_c)
                    except Exception:
                        pass
                if not _admin_has_session and not _admin_session_alerted:
                    _admin_session_alerted = True
                    asyncio.create_task(safe_send_message(
                        chat_id=config.ADMIN_CHAT_ID,
                        text=(
                            "⚠️ <b>List.am սեսիան ավարտվել է կամ անվավեր է։</b>\n\n"
                            "Անհրաժեշտ է նոր մուտք գործել <b>/login_guide</b> հրամանով։"
                        )
                    ))

                # Group users by their target URL
                url_to_users: dict[str, list] = {}
                for u in users:
                    url_to_users.setdefault(u.target_url, []).append(u)

                logger.info(
                    "[Loop] Cycle start — %d user(s), %d unique URL(s).",
                    len(users), len(url_to_users),
                )

                for url, watching_users in url_to_users.items():
                    try:
                        # Borrow session from the first watcher — if they have a valid
                        # cookie set we skip FlareSolverr entirely (direct curl_cffi path)
                        borrow_user_id = watching_users[0].chat_id if watching_users else None
                        items = await scrape_listings(url, user_id=borrow_user_id)
                        logger.info("[Loop] %d listings scraped from %s", len(items), url)
                    except Exception as exc:
                        logger.error("[Loop] Scrape failed for %s: %s", url, exc)
                        items = []


                    # Deliver new listings to each watcher of this URL — in parallel.
                    # Each user's delivery runs concurrently; errors are isolated per-user.
                    async def _deliver_to_user(user) -> None:
                        try:
                            # Single batch query to filter all new listing IDs at once
                            listing_ids = [item.listing_id for item in items]
                            new_ids = await database.filter_new_listings(user.chat_id, listing_ids)
                            user_new_items = [item for item in items if item.listing_id in new_ids]
                        except Exception as exc:
                            logger.error("[Loop] Error filtering listings for user %d: %s", user.chat_id, exc)
                            user_new_items = []

                        # ── FlareSolverr failure guard ───────────────────────────
                        failures = await _scraper_mod.flaresolverr_failures_for_user(user.chat_id)
                        if failures >= 3:
                            logger.warning("[Loop] User %d has %d consecutive FlareSolverr failures. Deactivating.", user.chat_id, failures)
                            await database.pause_user(user.chat_id)
                            try:
                                await bot.send_message(
                                    chat_id=user.chat_id,
                                    text=(
                                        "⚠️ <b>List.am-ը ժամանակավորապես արգելափակել է հասանելիությունը։</b>\n\n"
                                        "Մոնիտորինգը կասեցվել է։ Խնդրում ենք փորձել կրկին ավելի ուշ /start հրամանով:"
                                    )
                                )
                            except Exception:
                                pass
                            return

                        # Safety guard: if user has NO seen listings, their seed hasn't
                        # completed yet (or failed). Trigger a silent seed and skip this
                        # cycle to avoid flooding them with every listing on the page.
                        try:
                            seen_count = await database.get_user_seen_count(user.chat_id)
                        except Exception as exc:
                            logger.error("[Loop] Error getting seen count for user %d: %s", user.chat_id, exc)
                            return
                        if seen_count == 0 and len(items) > 5:
                            logger.info(
                                "[Loop] User %d has 0 seen listings — triggering silent seed, skipping delivery.",
                                user.chat_id,
                            )
                            asyncio.create_task(seed_initial_listings(user.chat_id, url))
                            return

                        # Separate listings: fetch timestamps and filter by recency
                        actually_sent = 0
                        user_blocked = False

                        for item in user_new_items:
                            try:
                                # Pre-check: if list page timestamp is present and not recent, skip detail page scrape
                                if item.timestamp and item.timestamp != "N/A" and not is_timestamp_recent(item.timestamp):
                                    logger.info(
                                        "[Loop] Skipping old listing %s for user %d (ts=%s) [pre-check]",
                                        item.listing_id, user.chat_id, item.timestamp,
                                    )
                                    await database.save_seen_listing(
                                        chat_id=user.chat_id,
                                        listing_id=item.listing_id,
                                        title=item.title,
                                        price=item.price,
                                        link=item.link,
                                        image_url=item.image_url,
                                        timestamp=item.timestamp,
                                        phone=getattr(item, "phone", ""),
                                    )
                                    continue

                                # Fetch the exact creation/update timestamp from the detail page
                                item.timestamp, item.phone = await scrape_item_details_with_auth(item.listing_id, user.chat_id)

                                # Always mark as seen so we never re-check this listing
                                await database.save_seen_listing(
                                    chat_id=user.chat_id,
                                    listing_id=item.listing_id,
                                    title=item.title,
                                    price=item.price,
                                    link=item.link,
                                    image_url=item.image_url,
                                    timestamp=item.timestamp,
                                    phone=item.phone,
                                )

                                # Skip alert if the listing is older than 6 minutes
                                if not is_timestamp_recent(item.timestamp):
                                    logger.info(
                                        "[Loop] Skipping old listing %s for user %d (ts=%s)",
                                        item.listing_id, user.chat_id, item.timestamp,
                                    )
                                    continue

                                sent = await send_listing_alert(user.chat_id, item)
                                if not sent:
                                    user_blocked = True
                                    break  # User blocked us; stop delivering

                                actually_sent += 1

                            except Exception as exc:
                                logger.error(
                                    "[Loop] Error delivering listing %s to user %d: %s",
                                    item.listing_id, user.chat_id, exc,
                                )

                        if not user_blocked:
                            if actually_sent == 0:
                                # No recent listings found — inform user
                                await safe_send_message(
                                    chat_id=user.chat_id,
                                    text="🔍 <b>Ստուգում․</b> Վերջին 3 րոպեում նոր կամ թարմացված հայտարարություն <b>չի գտնվել</b>։"
                                )
                            else:
                                # Send summary of how many were actually sent
                                await safe_send_message(
                                    chat_id=user.chat_id,
                                    text=(
                                        "🏁 <b>Ստուգումն ավարտվեց։</b>\n\n"
                                        f"✨ <i>Սրանք էին վերջին 3 րոպեում տեղադրված կամ թարմացված հայտարարությունները (ընդհանուր՝ <b>{actually_sent}</b> հատ)։</i>"
                                    )
                                )
                                logger.info("[Loop] Sent %d recent alerts to user %d.", actually_sent, user.chat_id)

                    # Wrap each user's coroutine so one failure never aborts the batch
                    async def _safe_deliver(user) -> None:
                        try:
                            await _deliver_to_user(user)
                        except Exception as exc:
                            logger.error("[Loop] Unhandled error delivering to user %d: %s", user.chat_id, exc)

                    await asyncio.gather(*[_safe_deliver(u) for u in watching_users])


                    # Brief pause between scraping different URLs
                    if len(url_to_users) > 1:
                        await asyncio.sleep(random.uniform(8.0, 20.0))

            # Periodic DB cleanup
            await database.cleanup_old_seen_listings()

        except asyncio.CancelledError:
            logger.info("[Loop] Scrape loop cancelled.")
            break
        except Exception as exc:
            logger.error("[Loop] Unhandled error: %s", exc, exc_info=True)

        delay = random.uniform(config.SCRAPE_DELAY_MIN, config.SCRAPE_DELAY_MAX)
        logger.info("[Loop] Next cycle in %.0fs.", delay)
        await asyncio.sleep(delay)


# ── Startup / Shutdown hooks ──────────────────────────────────────────────────

_scrape_task: Optional[asyncio.Task] = None


async def on_startup() -> None:
    global _scrape_task
    await database.init_db()

    _cleanup_legacy_cookie_file()

    count = await database.deactivate_all_users()
    logger.info("Startup: deactivated %d user(s). They must /start to resume.", count)
    logger.info("Multi-user ListBot started. Admin ID: %d", config.ADMIN_CHAT_ID)

    try:
        await bot.send_message(
            config.ADMIN_CHAT_ID,
            "🚀 <b>ListBot (multi-user) started!</b>\n"
            "Any Telegram user can now /start and set their own URL."
        )
    except Exception as exc:
        logger.warning("Admin startup message failed: %s", exc)

    _scrape_task = asyncio.create_task(scrape_loop())


async def on_shutdown() -> None:
    global _scrape_task
    if _scrape_task:
        _scrape_task.cancel()
    logger.info("Bot shutting down.")
    try:
        await bot.send_message(config.ADMIN_CHAT_ID, "🛑 <b>ListBot stopped.</b>")
    except Exception:
        pass


# ── Entry point ───────────────────────────────────────────────────────────────

async def main() -> None:
    # Register access-control middleware on both message and callback_query updates
    dp.message.middleware(AccessMiddleware())
    dp.callback_query.middleware(AccessMiddleware())

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    logger.info("Starting polling…")
    await dp.start_polling(bot, allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    asyncio.run(main())
