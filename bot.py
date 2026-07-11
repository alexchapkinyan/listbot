"""
bot.py — Multi-user Telegram bot + per-user scraper orchestration.

Each user independently:
  /start         — register (or resume); shows category selection menu
  /stop          — pause their monitoring
  /delete        — permanently remove all personal data from the bot
  /status        — view their personal stats
  /set_url [URL] — manually change the list.am URL (advanced)

Admin only (ADMIN_CHAT_ID):
  /admin_stats   — global stats: total users, total listings delivered

Category URL map (www.list.am/category/<code>):
  Վաճառք     — Տուն: 1386  | Բնակարան: 60
  Երկ. վարձ  — Տուն: 1377  | Բնակարան: 56
  Օրավարձ    — Տուն: 1381  | Բնակարան: 166
"""

import asyncio
import json
import logging
import random
import time
from datetime import datetime, timezone
from typing import Optional

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
    TelegramObject,
)
from aiogram.exceptions import TelegramForbiddenError
from aiogram.dispatcher.middlewares.base import BaseMiddleware

import config
import database
import auth as listam_auth
from auth import is_session_valid
from scraper import scrape_listings, scrape_item_details, scrape_item_details_with_auth, is_timestamp_recent
from pdf_brochure import generate_brochure_pdf

logger = logging.getLogger(__name__)

_start_time: float = time.time()

bot = Bot(
    token=config.TELEGRAM_BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher(storage=MemoryStorage())


# ── FSM States ────────────────────────────────────────────────────────────────

class LoginStates(StatesGroup):
    waiting_phone    = State()
    waiting_password = State()
    waiting_captcha  = State()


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
    """Inline keyboard attached to every listing alert with PDF generation options."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="📄 PDF (Հաճախորդ)",
            callback_data=f"pdf_client_{listing_id}",
        ),
        InlineKeyboardButton(
            text="📋 PDF (Գործակալ)",
            callback_data=f"pdf_agent_{listing_id}",
        ),
    ]])


async def safe_send_message(chat_id: int, text: str, **kwargs) -> bool:
    """Send a message safely. If the user blocked the bot or chat is not found, deactivate them."""
    try:
        await bot.send_message(chat_id=chat_id, text=text, **kwargs)
        # Move jitter sleep here to prevent flooding/rate-limiting on all Telegram sends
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



# ── Utility ───────────────────────────────────────────────────────────────────

def _uptime_str() -> str:
    secs   = int(time.time() - _start_time)
    h, rem = divmod(secs, 3600)
    m, s   = divmod(rem, 60)
    return f"{h}h {m}m {s}s"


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
async def cmd_start(message: Message, command: CommandObject, state: FSMContext) -> None:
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

    # ── Check List.am session — prompt login if missing ───────────────────────
    session_row = await database.get_listam_session(user.id)
    if not session_row:
        await message.answer(
            "🔐 <b>List.am մուտք</b>\n\n"
            "Հեռախոսահամարը ստանալու համար անհրաժեշտ է մուտք գործել List.am-ի Ձեր հաշիվ։\n\n"
            "📱 Խնդրում ենք մուտքագրել Ձեր <b>List.am-ի հեռախոսահամարը</b>\n"
            "<i>(Օրինակ՝ +37491234567)</i>"
        )
        await state.set_state(LoginStates.waiting_phone)


# ── List.am Login FSM ─────────────────────────────────────────────────────────

@dp.message(LoginStates.waiting_phone)
async def process_login_phone(message: Message, state: FSMContext) -> None:
    """Receive the user's List.am phone number and ask for password."""
    phone = (message.text or "").strip()
    if not phone:
        await message.answer("⚠️ Խնդրում ենք մուտքագրել վավեր հեռախոսահամար։")
        return
    await state.update_data(listam_phone=phone)
    await message.answer(
        "🔑 Շնորհակալություն։\n\n"
        "Հիմա մուտքագրեք Ձեր <b>List.am-ի գաղտնաբառը</b>\n"
        "<i>Հաղորդագրությունը կկործանվի ուղարկելուց հետո։</i>",
    )
    await state.set_state(LoginStates.waiting_password)


@dp.message(LoginStates.waiting_password)
async def process_login_password(message: Message, state: FSMContext) -> None:
    """Receive password, attempt login, cache cookies if successful."""
    user = message.from_user
    if not user:
        return

    password = (message.text or "").strip()
    # Delete the password message immediately for security
    try:
        await message.delete()
    except Exception:
        pass

    if not password:
        await message.answer("⚠️ Խնդրում ենք մուտքագրել վավեր գաղտնաբառ։")
        return

    fsm_data  = await state.get_data()
    phone     = fsm_data.get("listam_phone", "")

    import random
    proxy = random.choice(config.PROXY_LIST) if config.PROXY_LIST else None

    wait_msg = await message.answer("⏳ <b>Մտնում ենք List.am...</b> Խնդրում ենք սպասել։")

    result = None
    for attempt in range(3):
        try:
            result = await listam_auth.login_to_listam(phone, password, proxy=proxy)
        except Exception as exc:
            logger.error("[Auth] login_to_listam raised for user %d: %s", user.id, exc)
            result = None

        if not result:
            break

        if result.get("status") == "captcha":
            captcha_url  = result.get("captcha_url")
            captcha_path = result.get("captcha_file_path") or ""

            # Pre-check: URL must contain captcha/img pattern
            is_url_valid = captcha_url and any(x in captcha_url.lower() for x in ["captcha", "/img/"])

            if not is_url_valid:
                logger.warning(
                    "[Bot] Attempt %d: Invalid captcha URL (%r). Discarding and retrying.",
                    attempt + 1, captcha_url
                )
                if captcha_path:
                    try:
                        import os as _os
                        if _os.path.exists(captcha_path):
                            _os.remove(captcha_path)
                    except Exception:
                        pass
                # Small pause then retry with a fresh session
                await asyncio.sleep(2.0)
                continue

            # Captcha URL looks valid — proceed
            break
        else:
            # Successful login or absolute failure, proceed
            break


    try:
        await wait_msg.delete()
    except Exception:
        pass

    if not result:
        await message.answer(
            "❌ <b>Մուտքը ձախողվեց։</b>\n\n"
            "Հեռախոսահամարը կամ գաղտնաբառը սխալ է, կամ List.am-ը արգելափակել է հարցումը։\n\n"
            "Փորձեք կրկին — մուտքագրեք Ձեր <b>List.am-ի հեռախոսահամարը</b>."
        )
        await state.set_state(LoginStates.waiting_phone)
        return

    # ── Captcha required ─────────────────────────────────────────────────────
    if result.get("status") == "captcha":
        captcha_url     = result["captcha_url"]
        captcha_headers = result["captcha_headers"]
        auth_state_data = result["state_data"]

        captcha_bytes = result.get("captcha_bytes")
        if not captcha_bytes and result.get("captcha_file_path"):
            try:
                with open(result["captcha_file_path"], "rb") as _cf:
                    captcha_bytes = _cf.read()
            except Exception as _f_exc:
                logger.warning("[Auth] Failed to read pre-downloaded captcha file: %s", _f_exc)

        if not captcha_bytes:
            import aiohttp as _aiohttp
            try:
                async with _aiohttp.ClientSession(headers=captcha_headers) as _sess:
                    async with _sess.get(captcha_url, timeout=_aiohttp.ClientTimeout(total=10)) as _r:
                        if _r.status == 200:
                            captcha_bytes = await _r.read()
            except Exception as _cap_exc:
                logger.warning("[Auth] Fallback captcha image download failed: %s", _cap_exc)

        if captcha_bytes:
            await bot.send_photo(
                chat_id=user.id,
                photo=BufferedInputFile(captcha_bytes, filename="captcha.png"),
                caption=(
                    "\U0001f512 <b>Captcha հաստատում պահանջվում է</b>\n\n"
                    "Խնդրում ենք մուտքագրել նկարի կոդը ստորև՝ լոգինը ավարտելու համար:"
                ),
            )
        else:
            await message.answer(
                "\U0001f512 Captcha-ի նկարը բեռնել չհաջողվեց։\n"
                "Խնդրում ենք կրկին փորձել /login հրամանով:"
            )
            await state.set_state(LoginStates.waiting_phone)
            return

        await state.update_data(
            listam_phone=phone,
            listam_password=password,
            listam_proxy=proxy,
            captcha_state_data=auth_state_data,
        )
        await state.set_state(LoginStates.waiting_captcha)
        return

    # ── Successful login ─────────────────────────────────────────────────────
    cookies_json = json.dumps(result["cookies"])
    user_agent   = result.get("user_agent", "")
    await database.save_listam_session(user.id, cookies_json, user_agent, ttl_hours=24)
    await state.clear()

    account_name = result.get("account_name", "List.am Օգտատեր")
    await message.answer(
        f"✅ <b>List.am-ի մուտքը հաջողվեց!</b>\n"
        f"👤 <b>Ակաունտ՝</b> {account_name}\n\n"
        f"Հեռախոսահամարները կհայտնվեն PDF-ներում ինքնաբերաբար։"
    )
    logger.info("[Auth] User %d successfully logged in to List.am as %s.", user.id, account_name)


# ── Captcha reply handler ─────────────────────────────────────────────────────

@dp.message(LoginStates.waiting_captcha)
async def process_captcha_reply(message: Message, state: FSMContext) -> None:
    """Handle the user's captcha code input and complete the login."""
    user = message.from_user
    if not user:
        return

    captcha_code = (message.text or "").strip()
    if not captcha_code:
        await message.answer("⚠️ Խնդրում ենք մուտքագրել captcha-ի կոդը:")
        return

    fsm_data        = await state.get_data()
    phone           = fsm_data.get("listam_phone", "")
    password        = fsm_data.get("listam_password", "")
    proxy           = fsm_data.get("listam_proxy", None)
    captcha_sdata   = fsm_data.get("captcha_state_data", {})

    wait_msg = await message.answer("⏳ <b>Հաստատում ենք captcha-ն...</b> Խնդրում ենք սպասել։")

    result = None
    try:
        result = await listam_auth.login_to_listam(
            phone, password,
            proxy=proxy,
            captcha_code=captcha_code,
            state_data=captcha_sdata,
        )
    except Exception as exc:
        logger.error("[Auth] Captcha login_to_listam raised for user %d: %s", user.id, exc)
        result = None

    # If the result is another captcha, validate the URL before attempting to display it
    if result and result.get("status") == "captcha":
        captcha_url  = result.get("captcha_url")
        captcha_path = result.get("captcha_file_path") or ""
        is_url_valid = captcha_url and any(x in captcha_url.lower() for x in ["captcha", "/img/"])
        if not is_url_valid:
            logger.warning("[Bot] Captcha resubmission returned invalid URL (%r). Asking user to restart.", captcha_url)
            if captcha_path:
                try:
                    import os as _os
                    if _os.path.exists(captcha_path):
                        _os.remove(captcha_path)
                except Exception:
                    pass
            result = None  # Treat as failure, ask user to /login again


    try:
        await wait_msg.delete()
    except Exception:
        pass

    if not result:
        await message.answer(
            "❌ <b>Captcha-ի հաստատումը ձախողվեց։</b>\n\n"
            "Կոդը սխալ էր կամ ժամկետը լրացել է։\n"
            "Փորձեք կրկին — մուտքագրեք Ձեր <b>List.am-ի հեռախոսահամարը</b>."
        )
        await state.set_state(LoginStates.waiting_phone)
        return

    # Another captcha round
    if result.get("status") == "captcha":
        captcha_url     = result["captcha_url"]
        captcha_headers = result["captcha_headers"]
        auth_state_data = result["state_data"]

        captcha_bytes = result.get("captcha_bytes")
        if not captcha_bytes and result.get("captcha_file_path"):
            try:
                with open(result["captcha_file_path"], "rb") as _cf:
                    captcha_bytes = _cf.read()
            except Exception as _f_exc:
                logger.warning("[Auth] Failed to read pre-downloaded captcha file: %s", _f_exc)

        if not captcha_bytes:
            import aiohttp as _aiohttp
            try:
                async with _aiohttp.ClientSession(headers=captcha_headers) as _sess:
                    async with _sess.get(captcha_url, timeout=_aiohttp.ClientTimeout(total=10)) as _r:
                        if _r.status == 200:
                            captcha_bytes = await _r.read()
            except Exception as _cap_exc:
                logger.warning("[Auth] Fallback captcha re-download failed: %s", _cap_exc)

        if captcha_bytes:
            await bot.send_photo(
                chat_id=user.id,
                photo=BufferedInputFile(captcha_bytes, filename="captcha.png"),
                caption=(
                    "\U0001f512 <b>Captcha հաստատում պահանջվում է (կրկնվեց)</b>\n\n"
                    "Խնդրում ենք մուտքագրել նկարի կոդը ստորև:"
                ),
            )
        else:
            await message.answer(
                "\U0001f512 Captcha-ի նկարը բեռնել չհաջողվեց։\n"
                "Փորձեք կրկին /login հրամանով:"
            )
            await state.set_state(LoginStates.waiting_phone)
            return

        await state.update_data(
            listam_phone=phone,
            listam_password=password,
            listam_proxy=proxy,
            captcha_state_data=auth_state_data,
        )
        await state.set_state(LoginStates.waiting_captcha)
        return

    # Success
    cookies_json = json.dumps(result["cookies"])
    user_agent   = result.get("user_agent", "")
    await database.save_listam_session(user.id, cookies_json, user_agent, ttl_hours=24)
    await state.clear()

    account_name = result.get("account_name", "List.am Օգտատեր")
    await message.answer(
        f"✅ <b>List.am-ի մուտքը հաջողվեց!</b>\n"
        f"👤 <b>Ակաունտ՝</b> {account_name}\n\n"
        f"Հեռախոսահամարները կհայտնվեն PDF-ներում ինքնաբերաբար։"
    )
    logger.info("[Auth] User %d completed captcha login to List.am as %s.", user.id, account_name)


# ── /logout command ──────────────────────────────────────────────────────────

@dp.message(Command("logout"))
async def cmd_logout(message: Message, state: FSMContext) -> None:
    """Clear the user's cached List.am session."""
    if not message.from_user:
        return
    await state.clear()
    await database.delete_listam_session(message.from_user.id)
    await message.answer(
        "🔓 <b>List.am-ի սեսիան մաքրվել է։</b>\n\n"
        "Հաջորդ PDF-ի ստեղծման ժամանակ կպահանջվի նոր մուտք։\n"
        "Ուղարկեք /start՝ կրկին մուտք գործելու համար։"
    )
    logger.info("[Auth] User %d logged out of List.am.", message.from_user.id)


# ── Guided Login Flow ─────────────────────────────────────────────────────────

@dp.message(Command("login_guide"))
async def cmd_login_guide(message: Message) -> None:
    """Prompt user to start a secure guided login session."""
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
    if not user:
        return

    await callback.message.edit_text(
        "⏳ <b>Մուտքի պատուհանը բացվում է...</b>\n\n"
        "Խնդրում ենք կատարել մուտքը բացված բրաուզերի պատուհանում։"
    )
    await callback.answer()

    # Callback when login is successful (redirect to /my detected)
    async def on_success(cookies: list):
        cookies_json = json.dumps(cookies)
        # Use a default realistic user-agent
        ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        await database.save_listam_session(user.id, cookies_json, ua, ttl_hours=24)
        
        # Verify account details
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


    # Callback when it times out or fails
    async def on_timeout():
        await safe_send_message(
            chat_id=user.id,
            text=(
                "❌ <b>Մուտքի ժամանակը լրացավ կամ ձախողվեց։</b>\n\n"
                "Խնդրում ենք փորձել կրկին /login_guide հրամանով:"
            )
        )
        logger.warning("[PW-Guide] Guided login failed or timed out for user %d.", user.id)

    # Launch guided login in a background task
    proxy = random.choice(config.PROXY_LIST) if config.PROXY_LIST else None
    asyncio.create_task(
        listam_auth.launch_guided_login(
            on_success=on_success,
            on_timeout=on_timeout,
            proxy=proxy,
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
        "  /delete — Ջնջել հաշիվը"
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


@dp.callback_query(F.data.startswith("pdf_client_"))
async def cb_pdf_client(callback: CallbackQuery) -> None:
    """Generate a white-label (client) PDF brochure for the listing."""
    await callback.answer("⏳ Պատրաստում ենք PDF-ը...", show_alert=False)
    listing_id = callback.data.removeprefix("pdf_client_")
    msg = callback.message

    # Extract title/price/timestamp/phone from the original message text if possible
    title = price = timestamp = phone = "N/A"
    if msg and msg.text:
        for line in msg.text.splitlines():
            if "Վերնագիր:" in line:
                title = line.split(":", 1)[-1].strip()
            elif "Գին:" in line:
                price = line.split(":", 1)[-1].strip()
            elif "Տեղադրված:" in line:
                timestamp = line.split(":", 1)[-1].strip()
            elif "Հեռ.:" in line:
                phone = line.split(":", 1)[-1].strip()

    seen_item = await database.get_seen_listing(callback.from_user.id, listing_id)
    scraped_data = {}
    if seen_item:
        scraped_data = {
            "title": seen_item.title,
            "price": seen_item.price,
            "link": seen_item.link,
            "image_url": seen_item.image_url,
            "timestamp": seen_item.timestamp_str,
            "phone": seen_item.phone or "",
        }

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
    msg = callback.message

    title = price = timestamp = phone = "N/A"
    if msg and msg.text:
        for line in msg.text.splitlines():
            if "Վերնագիր:" in line:
                title = line.split(":", 1)[-1].strip()
            elif "Գին:" in line:
                price = line.split(":", 1)[-1].strip()
            elif "Տեղադրված:" in line:
                timestamp = line.split(":", 1)[-1].strip()
            elif "Հեռ.:" in line:
                phone = line.split(":", 1)[-1].strip()

    seen_item = await database.get_seen_listing(callback.from_user.id, listing_id)
    scraped_data = {}
    if seen_item:
        scraped_data = {
            "title": seen_item.title,
            "price": seen_item.price,
            "link": seen_item.link,
            "image_url": seen_item.image_url,
            "timestamp": seen_item.timestamp_str,
            "phone": seen_item.phone or "",
        }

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

    # Check database session status
    session_row = await database.get_listam_session(message.from_user.id)
    session_status = "❌ Սեսիան հնացել է / բացակայում է"
    if session_row:
        try:
            cookies = json.loads(session_row.cookies_json)
            if is_session_valid(cookies):
                session_status = "✅ Սեսիան ակտիվ է"
        except Exception:
            pass

    await message.answer(
        "📊 <b>Your Monitoring Status</b>\n\n"
        f"⏱ <b>Bot uptime:</b> {_uptime_str()}\n"
        f"🎯 <b>Monitoring:</b> <a href=\"{db_user.target_url}\">{db_user.target_url}</a>\n"
        f"🗄 <b>Listings seen:</b> {stats['total']}\n"
        f"🕐 <b>Last alert sent:</b> {latest_str}\n"
        f"🟢 <b>Active:</b> {'Yes' if db_user.is_active else 'No — send /start to resume'}\n"
        f"🔑 <b>List.am Session:</b> {session_status}"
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
                            # ── Session validity guard ──────────────────────────
                            # Verify the user has a valid List.am + CF session
                            # before we spend time scraping and delivering alerts.
                            # An invalid session means login failed; skip this user
                            # and let the /start re-auth flow recover them.
                            try:
                                import json as _json_sc
                                _sess_sc = await database.get_listam_session(user.chat_id)
                                if _sess_sc:
                                    _cookies_sc = _json_sc.loads(_sess_sc.cookies_json)
                                    if not is_session_valid(_cookies_sc):
                                        logger.warning(
                                            "[Loop] User %d session invalid (missing st/cf_clearance) "
                                            "— deactivating monitoring and requesting re-auth.",
                                            user.chat_id,
                                        )
                                        # Deactivate monitoring
                                        await database.pause_user(user.chat_id)
                                        # Delete invalid session
                                        await database.delete_listam_session(user.chat_id)
                                        # Notify user to log in again
                                        try:
                                            await bot.send_message(
                                                chat_id=user.chat_id,
                                                text=(
                                                    "⚠️ <b>Ձեր List.am սեսիան սպառվել է կամ անվավեր է (st կամ cf_clearance բացակայում է)։</b>\n\n"
                                                    "Մոնիտորինգը ժամանակավորապես կասեցվել է։ Խնդրում ենք կրկին մուտք գործել բոտ <code>/start</code> հրամանով՝ աշխատանքը վերականգնելու համար:"
                                                )
                                            )
                                        except Exception as _notify_exc:
                                            logger.warning("[Loop] Failed to notify user %d about invalid session: %s", user.chat_id, _notify_exc)
                                        return
                                else:
                                    logger.info(
                                        "[Loop] User %d has no stored session — deactivating monitoring and requesting re-auth.",
                                        user.chat_id,
                                    )
                                    # Deactivate monitoring
                                    await database.pause_user(user.chat_id)
                                    try:
                                        await bot.send_message(
                                            chat_id=user.chat_id,
                                            text=(
                                                "⚠️ <b>Ձեր List.am սեսիան բացակայում է։</b>\n\n"
                                                "Մոնիտորինգը կասեցվել է։ Խնդրում ենք մուտք գործել բոտ <code>/start</code> հրամանով:"
                                            )
                                        )
                                    except Exception as _notify_exc:
                                        logger.warning("[Loop] Failed to notify user %d about missing session: %s", user.chat_id, _notify_exc)
                                    return
                            except Exception as _sess_exc:
                                logger.warning(
                                    "[Loop] Could not load session for user %d: %s",
                                    user.chat_id, _sess_exc,
                                )

                            # Single batch query to filter all new listing IDs at once
                            listing_ids = [item.listing_id for item in items]
                            new_ids = await database.filter_new_listings(user.chat_id, listing_ids)
                            user_new_items = [item for item in items if item.listing_id in new_ids]
                        except Exception as exc:
                            logger.error("[Loop] Error filtering listings for user %d: %s", user.chat_id, exc)
                            user_new_items = []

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
