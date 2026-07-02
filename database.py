"""
database.py — Async SQLAlchemy ORM layer (multi-user schema).

Tables:
  users         — one row per registered user; holds target_url per user
  seen_listings — per-user deduplication: (chat_id, listing_id) unique pair
"""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Integer,
    String,
    Text,
    UniqueConstraint,
    delete,
    func,
    select,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

import config

logger = logging.getLogger(__name__)


# ── ORM Models ────────────────────────────────────────────────────────────────

class Base(DeclarativeBase):
    pass


class User(Base):
    """One row per registered bot user with their individual monitoring settings."""
    __tablename__ = "users"

    chat_id       = Column(BigInteger, primary_key=True)
    username      = Column(String(128), nullable=True)
    first_name    = Column(String(128), nullable=True)
    target_url    = Column(Text,        nullable=False)
    registered_at = Column(DateTime,   default=lambda: datetime.now(timezone.utc))
    is_active     = Column(Boolean,    default=True, nullable=False)


class SeenListing(Base):
    """
    Tracks which listings have already been sent to each user.
    Deduplication is PER USER: the same listing_id can be sent to
    multiple users if they each monitor URLs where it appears.
    """
    __tablename__ = "seen_listings"

    id            = Column(Integer,    primary_key=True, autoincrement=True)
    chat_id       = Column(BigInteger, nullable=False, index=True)
    listing_id    = Column(String(64), nullable=False, index=True)
    title         = Column(Text,       nullable=True)
    price         = Column(String(128),nullable=True)
    link          = Column(Text,       nullable=True)
    image_url     = Column(Text,       nullable=True)
    timestamp_str = Column(String(64), nullable=True)
    seen_at       = Column(DateTime,   default=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        UniqueConstraint("chat_id", "listing_id", name="uq_user_listing"),
    )


# ── Engine & Session factory ──────────────────────────────────────────────────

engine   = None
_Session = None


async def init_db() -> None:
    global engine, _Session

    connect_args: dict = {}
    if config.DATABASE_URL.startswith("sqlite"):
        connect_args = {"check_same_thread": False}

    engine = create_async_engine(config.DATABASE_URL, echo=False, connect_args=connect_args)
    _Session = async_sessionmaker(engine, expire_on_commit=False)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    logger.info("Database initialised: %s", config.DATABASE_URL.split("///")[-1])


def get_session() -> AsyncSession:
    if _Session is None:
        raise RuntimeError("Database not initialised — call init_db() first.")
    return _Session()


# ── User CRUD ─────────────────────────────────────────────────────────────────

async def register_user(
    chat_id:    int,
    username:   str | None,
    first_name: str | None,
) -> bool:
    """
    Upsert a user record. Returns True if this is a brand-new registration.
    Existing users have their name updated and are re-activated.
    """
    async with get_session() as session:
        async with session.begin():
            result = await session.execute(
                select(User).where(User.chat_id == chat_id).limit(1)
            )
            user = result.scalar_one_or_none()
            if user:
                user.username   = username
                user.first_name = first_name
                user.is_active  = True
                return False
            else:
                session.add(User(
                    chat_id=chat_id,
                    username=username,
                    first_name=first_name,
                    target_url=config.DEFAULT_TARGET_URL,
                    is_active=False,  # Stays inactive until category is chosen
                ))
                return True


async def get_user(chat_id: int) -> User | None:
    async with get_session() as session:
        result = await session.execute(
            select(User).where(User.chat_id == chat_id).limit(1)
        )
        return result.scalar_one_or_none()


from dataclasses import dataclass

@dataclass
class ActiveUserInfo:
    chat_id:    int
    username:   str | None
    first_name: str | None
    target_url: str


async def get_all_active_users() -> list[ActiveUserInfo]:
    """Return all users with is_active=True as plain data objects to avoid DetachedInstanceErrors."""
    async with get_session() as session:
        result = await session.execute(
            select(User).where(User.is_active == True)  # noqa: E712
        )
        users = result.scalars().all()
        return [
            ActiveUserInfo(
                chat_id=u.chat_id,
                username=u.username,
                first_name=u.first_name,
                target_url=u.target_url,
            )
            for u in users
        ]


async def set_user_url(chat_id: int, url: str) -> bool:
    """Update a user's target URL. Returns False if user doesn't exist."""
    async with get_session() as session:
        async with session.begin():
            result = await session.execute(
                select(User).where(User.chat_id == chat_id).limit(1)
            )
            user = result.scalar_one_or_none()
            if not user:
                return False
            user.target_url = url
            return True


async def deactivate_user(chat_id: int) -> None:
    """Pause a user's monitoring by setting is_active=False."""
    async with get_session() as session:
        async with session.begin():
            result = await session.execute(
                select(User).where(User.chat_id == chat_id).limit(1)
            )
            user = result.scalar_one_or_none()
            if user:
                user.is_active = False


async def activate_user(chat_id: int) -> None:
    """Resume a user's monitoring by setting is_active=True."""
    async with get_session() as session:
        async with session.begin():
            result = await session.execute(
                select(User).where(User.chat_id == chat_id).limit(1)
            )
            user = result.scalar_one_or_none()
            if user:
                user.is_active = True


# ── Listing deduplication ─────────────────────────────────────────────────────

async def filter_new_listings(chat_id: int, listing_ids: list[str]) -> set[str]:
    """
    Given a list of listing IDs, return the subset of IDs that have NOT yet
    been seen/delivered to this specific user.
    Uses a single batch query (SQL IN) instead of looping.
    """
    if not listing_ids:
        return set()
    async with get_session() as session:
        result = await session.execute(
            select(SeenListing.listing_id)
            .where(
                SeenListing.chat_id == chat_id,
                SeenListing.listing_id.in_(listing_ids),
            )
        )
        seen_ids = set(result.scalars().all())
        return set(listing_ids) - seen_ids


async def save_seen_listing(
    chat_id:    int,
    listing_id: str,
    title:      str,
    price:      str,
    link:       str,
    image_url:  str,
    timestamp:  str,
) -> None:
    """Record that a listing was delivered to a user (idempotent — ignores duplicates)."""
    try:
        async with get_session() as session:
            async with session.begin():
                session.add(SeenListing(
                    chat_id=chat_id,
                    listing_id=listing_id,
                    title=title,
                    price=price,
                    link=link,
                    image_url=image_url,
                    timestamp_str=timestamp,
                ))
    except Exception:
        pass


async def save_seen_listings_batch(chat_id: int, items: list) -> None:
    """
    Record multiple delivered listings in a single transaction.
    Uses INSERT OR IGNORE so concurrent seeds never raise UniqueConstraintErrors.
    """
    if not items:
        return
    async with get_session() as session:
        async with session.begin():
            for item in items:
                stmt = sqlite_insert(SeenListing).values(
                    chat_id=chat_id,
                    listing_id=item.listing_id,
                    title=item.title,
                    price=item.price,
                    link=item.link,
                    image_url=item.image_url,
                    timestamp_str=item.timestamp,
                ).on_conflict_do_nothing()
                await session.execute(stmt)


async def get_user_seen_count(chat_id: int) -> int:
    """Return how many listings have been seeded/delivered to this user."""
    async with get_session() as session:
        result = await session.execute(
            select(func.count()).where(SeenListing.chat_id == chat_id)
        )
        return result.scalar_one() or 0


# ── Stats ─────────────────────────────────────────────────────────────────────

async def get_user_stats(chat_id: int) -> dict:
    """Return personal stats for the /status command."""
    async with get_session() as session:
        result = await session.execute(
            select(SeenListing)
            .where(SeenListing.chat_id == chat_id)
            .order_by(SeenListing.seen_at.desc())
        )
        rows = result.scalars().all()
        return {
            "total":  len(rows),
            "latest": rows[0].seen_at if rows else None,
        }


async def get_global_stats() -> dict:
    """Return aggregate stats for the admin /admin_stats command."""
    async with get_session() as session:
        users_r    = await session.execute(select(User).where(User.is_active == True))  # noqa: E712
        listings_r = await session.execute(select(SeenListing))
        return {
            "total_users":    len(users_r.scalars().all()),
            "total_listings": len(listings_r.scalars().all()),
        }


# ── DB cleanup ────────────────────────────────────────────────────────────────

async def cleanup_old_seen_listings() -> int:
    """Delete seen_listing rows older than DB_CLEANUP_DAYS. Returns count removed."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=config.DB_CLEANUP_DAYS)
    async with get_session() as session:
        async with session.begin():
            result = await session.execute(
                delete(SeenListing).where(SeenListing.seen_at < cutoff)
            )
            deleted = result.rowcount
    if deleted:
        logger.info("DB cleanup: removed %d old seen_listings.", deleted)
    return deleted


async def clear_seen_listings(chat_id: int) -> int:
    """
    Wipe all seen_listing rows for a user.
    Used by /reset so the next seed cycle re-seeds from scratch.
    Returns the number of rows deleted.
    """
    async with get_session() as session:
        async with session.begin():
            result = await session.execute(
                delete(SeenListing).where(SeenListing.chat_id == chat_id)
            )
            return result.rowcount


async def delete_user(chat_id: int) -> bool:
    """
    Completely remove a user and all their data from the database.
    Deletes their seen_listings first, then the user row itself.
    Returns True if the user existed and was deleted, False otherwise.
    """
    async with get_session() as session:
        async with session.begin():
            # Remove all seen listings first (FK constraint)
            await session.execute(
                delete(SeenListing).where(SeenListing.chat_id == chat_id)
            )
            # Remove the user row
            result = await session.execute(
                delete(User).where(User.chat_id == chat_id)
            )
            return result.rowcount > 0

