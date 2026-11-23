"""
bot.py — Multi-user Telegram bot + per-user scraper orchestration.

Each user independently:
  /start         — register (or resume); shows category selection menu
  /stop          — pause their monitoring
  /delete        — permanently remove all personal data from the bot
  /status        — view their personal stats
  /reset         — clear history and restart deduplication
  /set_url [URL] — manually change the list.am URL (advanced)
  /commands      — show available commands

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
import os
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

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
    TelegramObject,
)
from aiogram.exceptions import TelegramForbiddenError
from aiogram.dispatcher.middlewares.base import BaseMiddleware

import config
import database
from scraper import scrape_listings, is_timestamp_recent, get_posted_timestamp
import scraper as _scraper_mod

logger = logging.getLogger(__name__)

_start_time: float = time.time()

_COMMANDS_HELP_TEXT: str = (
    "📋 <b>Հրամաններ՝</b>\n"
    "  /start — Փոխել կատեգորիան\n"
    "  /stop — Ժամ. դադարեցնել ծանուցումները\n"
    "  /status — Ձեր վիճակագրությունը\n"
    "  /delete — Ջնջել հաշիվը\n"
    "  /reset — Մաքրել պատմությունը և սկսել նոր հաշվարկից\n"
    "  /set_url — Փոփոխել հետևվող URL-ը (առաջադեմ)\n"
    "  /commands — Ցուցադրել այս հրամանները"
)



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


def _build_filter_keyboard(prop: str, deal: str) -> InlineKeyboardMarkup:
    """Step 3 — choose filter mode for the selected category."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🆕 Միայն նոր տեղադրվածները",
                callback_data=f"filt_new_{prop}_{deal}",
            ),
        ],
        [
            InlineKeyboardButton(
                text="📋 Բոլոր հայտարարությունները",
                callback_data=f"filt_all_{prop}_{deal}",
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
    caption = (
        f"{image_prefix}🏠 <b>Նոր հայտարարություն!</b>\n\n"
        f"📌 <b>Վերնագիր:</b> {item.title}\n"
        f"💰 <b>Գին:</b> {item.price}\n"
        f"🕐 <b>Տեղադրված:</b> {item.timestamp or 'N/A'}\n"
        f"🔗 <a href=\"{item.link}\">{item.link}</a>"
    )
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=caption,
            disable_web_page_preview=False,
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

    # Save URL but do NOT activate yet — wait for Step 3 (filter mode)
    await database.set_user_url(chat_id, url)

    await callback.message.edit_text(
        f"🏷 <b>Տեսակ՝</b> {prop_label}\n"
        f"📋 <b>Գործարք՝</b> {deal_label}\n\n"
        "🔽 <b>Ընտրեք զտիչի ռեժիմը՝</b>",
        reply_markup=_build_filter_keyboard(prop, deal),
    )
    await callback.answer()

    logger.info("User %d selected category %s (prop=%s, deal=%s); awaiting filter choice.", chat_id, code, prop, deal)


@dp.callback_query(F.data.startswith("filt_"))
async def cb_select_filter(callback: CallbackQuery) -> None:
    """Step 3 — user chose a filter mode; save preference and activate monitoring."""
    parts = callback.data.split("_", 3)  # e.g. "filt", "new", "house", "sale"
    if len(parts) != 4:
        await callback.answer("⚠️ Անհայտ զտիչ", show_alert=True)
        return

    _, mode_key, prop, deal = parts
    filter_mode = "new_only" if mode_key == "new" else "all"
    chat_id = callback.from_user.id

    code = _CATEGORY_CODES.get((prop, deal))
    if not code:
        await callback.answer("⚠️ Անհայտ կատեգորիա", show_alert=True)
        return

    url = f"https://www.list.am/category/{code}"
    prop_label = _PROPERTY_LABELS.get(prop, prop)
    deal_label = _DEAL_LABELS.get(deal, deal)
    filter_label = "🆕 Միայն նոր տեղադրվածները" if filter_mode == "new_only" else "📋 Բոլոր հայտարարությունները"

    # Save filter preference and activate monitoring
    await database.set_user_filter_mode(chat_id, filter_mode)
    await database.activate_user(chat_id)

    await callback.message.edit_text(
        f"✅ <b>Կատեգորիան ընտրված է։</b>\n\n"
        f"🏷 <b>Տեսակ՝</b> {prop_label}\n"
        f"📋 <b>Գործարք՝</b> {deal_label}\n"
        f"🔍 <b>Զտիչ՝</b> {filter_label}\n"
        f"🔗 <b>Հղում՝</b> <a href=\"{url}\">{url}</a>\n\n"
        "⏳ <i>Համակարգը պատրաստվում է․ կստանաք ծանուցումներ ըստ ձեր ընտրության։</i>\n\n"
        f"{_COMMANDS_HELP_TEXT}"
    )
    await callback.answer()

    # Silent seed so first cycle doesn't flood
    asyncio.create_task(seed_initial_listings(chat_id, url))
    logger.info("User %d set filter_mode=%s for category %s (prop=%s, deal=%s).", chat_id, filter_mode, code, prop, deal)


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


@dp.message(Command("commands"))
async def cmd_commands(message: Message) -> None:
    """Show the list of available commands."""
    if not message.from_user:
        return
    await message.answer(_COMMANDS_HELP_TEXT)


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
                            # Resolve filter preference once per cycle
                            user_filter_mode = getattr(user, "filter_mode", None) or "all"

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
                                # For 'new_only' users, check only the original posted date (ignore updates/bumps)
                                pre_check_ts = item.timestamp
                                if user_filter_mode == "new_only" and pre_check_ts and pre_check_ts != "N/A":
                                    pre_check_ts = get_posted_timestamp(pre_check_ts)
                                if pre_check_ts and pre_check_ts != "N/A" and not is_timestamp_recent(pre_check_ts):
                                    logger.info(
                                        "[Loop] Skipping old listing %s for user %d (ts=%s, mode=%s) [pre-check]",
                                        item.listing_id, user.chat_id, pre_check_ts, user_filter_mode,
                                    )
                                    await database.save_seen_listing(
                                        chat_id=user.chat_id,
                                        listing_id=item.listing_id,
                                        title=item.title,
                                        price=item.price,
                                        link=item.link,
                                        image_url=item.image_url,
                                        timestamp=item.timestamp,
                                        phone="",
                                    )
                                    continue

                                # Use list-page timestamp (detail page scraping removed)
                                effective_ts = item.timestamp if item.timestamp and item.timestamp != "N/A" else None

                                # Always mark as seen so we never re-check this listing
                                await database.save_seen_listing(
                                    chat_id=user.chat_id,
                                    listing_id=item.listing_id,
                                    title=item.title,
                                    price=item.price,
                                    link=item.link,
                                    image_url=item.image_url,
                                    timestamp=item.timestamp,
                                    phone="",
                                )

                                # Skip alert ONLY if timestamp is present and confirmed old.
                                # Empty/N/A timestamps mean we couldn't parse the time — treat
                                # as NEW to avoid silently dropping fresh listings.
                                # For 'new_only' users, check only the original posted date (ignore updates/bumps)
                                check_ts = effective_ts
                                if user_filter_mode == "new_only" and check_ts and check_ts != "N/A":
                                    check_ts = get_posted_timestamp(check_ts)
                                if check_ts and check_ts != "N/A" and not is_timestamp_recent(check_ts):
                                    logger.info(
                                        "[Loop] Skipping old listing %s for user %d (ts=%s, detail_ts=%s, mode=%s)",
                                        item.listing_id, user.chat_id, check_ts, item.timestamp, user_filter_mode,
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
