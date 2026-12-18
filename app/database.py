from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterator
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings

logger = logging.getLogger(__name__)


def utc_now() -> datetime:
    """Return current UTC timestamp as a naive datetime for SQLite/PostgreSQL parity."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_naive_utc(dt: datetime) -> datetime:
    """Convert any datetime to naive UTC."""
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def local_today() -> date:
    """Return today's date in configured TIMEZONE (falling back to UTC if invalid)."""
    try:
        tz = ZoneInfo(settings.TIMEZONE)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        tz = timezone.utc
    return datetime.now(tz).date()


def normalize_database_url(database_url: str) -> str:
    """Normalize postgres:// and postgresql:// URLs to use psycopg v3 driver."""
    url = database_url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def build_engine(database_url: str | None = None) -> Engine:
    """Build SQLAlchemy Engine configured for SQLite or PostgreSQL."""
    url = normalize_database_url(database_url or settings.DATABASE_URL)

    if url.startswith("sqlite"):
        parsed = make_url(url)
        db_path = parsed.database
        if db_path and db_path != ":memory:" and not db_path.startswith("file:"):
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        eng = create_engine(url, connect_args={"check_same_thread": False})

        @event.listens_for(eng, "connect")
        def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        return eng

    pool_size = 3 if settings.is_serverless else 15
    max_overflow = 5 if settings.is_serverless else 15
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_recycle=300,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=60,
        connect_args={
            "connect_timeout": 10,
            "keepalives": 1,
            "keepalives_idle": 30,
            "keepalives_interval": 10,
            "keepalives_count": 5,
            "prepare_threshold": None,
        },
    )


engine: Engine = build_engine()
SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
    expire_on_commit=False,
)


def get_db() -> Iterator[Session]:
    """FastAPI database session dependency."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _normalize_seed_phone(phone: str) -> str | None:
    raw = (phone or "").strip()
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("00") and len(digits) > 2:
        digits = digits[2:]
    if 7 <= len(digits) <= 15:
        return digits
    return None


def seed_initial_admin(db: Session) -> None:
    """Seed initial admin user when the users table is empty."""
    from app.models import User, UserRole

    if db.query(User.id).first() is not None:
        return

    norm_phone = _normalize_seed_phone(settings.INITIAL_ADMIN_PHONE)
    if not norm_phone:
        return

    admin = User(
        phone_number=norm_phone,
        full_name=(settings.INITIAL_ADMIN_NAME or "System Admin").strip() or "System Admin",
        role=UserRole.admin,
        is_active=True,
    )
    db.add(admin)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.info("Initial admin already seeded by another worker; skipping.")


def init_db(
    db: Session | None = None,
    target_engine: Engine | None = None,
    max_attempts: int = 3,
    retry_delay: float = 1.5,
) -> None:
    """Create all tables and seed initial admin if users table is empty."""
    from app.models import Base

    bind_engine = target_engine or engine
    attempts = max(1, max_attempts)

    for attempt in range(1, attempts + 1):
        try:
            Base.metadata.create_all(bind=bind_engine)

            if db is not None:
                seed_initial_admin(db)
            elif target_engine is not None:
                with Session(bind=target_engine) as session:
                    seed_initial_admin(session)
            else:
                session = SessionLocal()
                try:
                    seed_initial_admin(session)
                finally:
                    session.close()
            return
        except OperationalError as exc:
            if db is not None:
                db.rollback()
            if attempt >= attempts:
                raise
            backoff = retry_delay * attempt
            logger.warning(
                "Database init attempt %d/%d failed (%s); retrying in %.1fs...",
                attempt,
                attempts,
                exc,
                backoff,
            )
            time.sleep(backoff)
