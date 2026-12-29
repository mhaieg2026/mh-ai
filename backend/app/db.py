"""Engine, session and ID helpers. Importing this module needs no configuration."""

from __future__ import annotations

import logging
import os
import secrets
import threading
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session as OrmSession

from .models import Base

logger = logging.getLogger(__name__)

_DEFAULT_URL = "sqlite:///./mh_ai.db"
_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

_engine: Engine | None = None
_engine_url: str | None = None
_engine_lock = threading.Lock()

def utc_ms() -> int:
    """Return the current Unix time in milliseconds."""

    return time.time_ns() // 1_000_000

def _encode_base32(value: int, length: int) -> str:
    chars: list[str] = []
    for _ in range(length):
        value, remainder = divmod(value, 32)
        chars.append(_ALPHABET[remainder])
    return "".join(reversed(chars))

_id_lock = threading.Lock()
_last_ms = 0
_last_rand = 0
_RAND_BITS = 80

def _next_body() -> str:
    """Return a 26-character body that increases strictly with every call.

    Ten characters hold the millisecond, sixteen hold a counter seeded randomly
    once per millisecond. Within the same millisecond the counter increments, so
    IDs created back to back still sort in creation order. If the clock steps
    backwards the last millisecond is kept, so ordering never regresses.
    """
    global _last_ms, _last_rand

    with _id_lock:
        now = utc_ms()
        if now > _last_ms:
            _last_ms = now
            _last_rand = secrets.randbits(_RAND_BITS)
        else:
            _last_rand += 1
            if _last_rand >= 1 << _RAND_BITS:
                _last_ms += 1
                _last_rand = secrets.randbits(_RAND_BITS)
        return _encode_base32(_last_ms, 10) + _encode_base32(_last_rand, 16)

def new_id(prefix: str) -> str:
    """Return f"{prefix}_{body}", or just the body if prefix is empty.

    The body is 26 Crockford base32 characters: 10 for the current millisecond,
    16 for a per-millisecond counter. IDs with the same prefix sort by creation
    order, including within one millisecond.

    Raises ValueError if prefix is longer than 16 characters or is not ASCII
    alphanumeric.
    """
    if prefix and not (len(prefix) <= 16 and prefix.isascii() and prefix.isalnum()):
        raise ValueError("prefix must be at most 16 ASCII alphanumeric characters")
    body = _next_body()
    return f"{prefix}_{body}" if prefix else body

def _configured_url() -> str:
    try:
        from .config import settings

        url = getattr(settings, "database_url", None)
        if url:
            return str(url)
    except Exception:
        logger.warning(
            "Could not load settings; falling back to DATABASE_URL", exc_info=True
        )
    return os.environ.get("DATABASE_URL", _DEFAULT_URL)

def _set_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")

        cursor.execute("PRAGMA synchronous=NORMAL")
    finally:
        cursor.close()

def _build_engine(url: str) -> Engine:
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        # Neon free: حدود اتصالات صغيرة + قطع اتصال عند السكون.
        return create_engine(
            url,
            pool_pre_ping=True,
            pool_size=2,
            max_overflow=2,
            pool_recycle=300,
            connect_args={"connect_timeout": 10},
        )

    database = parsed.database
    if database and database != ":memory:" and not database.startswith("file:"):
        Path(database).parent.mkdir(parents=True, exist_ok=True)

    engine = create_engine(
        url, connect_args={"check_same_thread": False, "timeout": 5.0}

    )
    event.listen(engine, "connect", _set_sqlite_pragmas)
    return engine

def get_engine(url: str | None = None) -> Engine:
    """Return the shared engine, replacing it if the resolved URL has changed."""
    global _engine, _engine_url

    with _engine_lock:
        resolved = url if url is not None else _configured_url()
        if _engine is None or resolved != _engine_url:
            engine = _build_engine(resolved)
            if _engine is not None:
                _engine.dispose()
            _engine, _engine_url = engine, resolved

        return _engine

def get_session() -> Generator[OrmSession, None, None]:
    """Yield a session; commit on success, roll back on error, always close.

    FastAPI versions differ on whether this commit runs before or after the
    response is sent. Where a client must not see success before the data is
    durable, call session.commit() in the endpoint.
    """
    session = OrmSession(get_engine(), expire_on_commit=False)
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()

        raise
    finally:
        session.close()

# Columns added after the first deploy. create_all makes new tables, never new
# columns, so a live database needs these said out loud once.
_NEW_COLUMNS = (
    ("users", "password_hash", "TEXT"),
    ("users", "role", "TEXT DEFAULT 'user'"),
    ("users", "last_login_at", "BIGINT"),
    # شخصية الرد لكل محادثة (app/personas.py). NULL = الشخصية الافتراضية.
    ("conversations", "persona", "TEXT"),
    # The queue columns: a live database that predates the task queue needs them
    # before a worker can claim anything.
    ("tasks", "attempts", "INTEGER DEFAULT 0"),
    ("tasks", "queued_at", "BIGINT"),
    ("tasks", "seen_at", "BIGINT"),
    ("tasks", "result_message_id", "TEXT"),
)


def _ensure_columns(engine: Engine) -> None:
    """Add the columns above to a database that predates them (Postgres only).

    SQLite in the tests is created fresh every run, so create_all already has
    them there.
    """
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        for table, column, ddl in _NEW_COLUMNS:
            conn.exec_driver_sql(
                f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {ddl}"
            )


def init_db(engine: Engine | None = None) -> None:
    """Create missing tables and their indexes, and add the newer columns."""
    engine = engine if engine is not None else get_engine()
    Base.metadata.create_all(engine)
    _ensure_columns(engine)
