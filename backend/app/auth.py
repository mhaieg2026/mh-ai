"""Authentication for MH AI: device signup, opaque bearer sessions, daily quotas.

No passwords and no email in Phase 1: a device asks for an account, gets one, and
keeps an opaque token. The token is stored only as a SHA-256 hash, so a database
dump does not hand anyone a working session.

Every read of the current user comes from the session, never from the request
body: an endpoint can never act on another user's id by asking nicely.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as OrmSession

from .db import get_session, new_id, utc_ms
from .models import Session as SessionRow
from .models import UsageCounter, User

router = APIRouter(prefix="/api", tags=["auth"])

CAIRO = ZoneInfo("Africa/Cairo")
SESSION_TTL_MS = 180 * 24 * 60 * 60 * 1000      # 180 days
LAST_SEEN_GRANULARITY_MS = 60 * 1000             # touch at most once a minute

# Per-user daily ceilings on the free plan. They exist to stop one account from
# burning the provider's whole free day, not to enforce a business rule.
FREE_LIMITS: dict[str, int] = {
    "chat": 60,
    "tts": 3,          # Gemini free tier allows ~10 TTS requests a day in total
    "image": 10,
    "video": 1,
    "search": 60,
    "file": 20,
    "grade": 40,       # تصحيح ورقة = قراية صورة + نداء تصحيح
    "send": 10,
    "document": 15,    # a Word file or a deck; a draft spends one model call
}


# Daily ceilings across ALL users. The per-user numbers alone cannot protect a
# shared free tier: ten accounts inside their own limits still drain one
# provider day. These are the guard, and they fail with 503 (busy), not 429.
GLOBAL_LIMITS: dict[str, int] = {
    "chat": 400,      # ~80-130 agent tasks at 3-5 model calls each
    "tts": 8,         # provider allows ~10 a day in total
    "image": 40,
    "video": 2,
    "search": 400,
    "file": 60,
    "grade": 120,
    "send": 50,
    "document": 100,
}


def today() -> str:
    """The user-facing day, in Cairo time, as YYYY-MM-DD."""
    return datetime.now(CAIRO).date().isoformat()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _unauthorized(detail: str = "الجلسة مش صالحة. سجّل الدخول تاني.") -> HTTPException:
    return HTTPException(status_code=401, detail=detail, headers={"WWW-Authenticate": "Bearer"})


def create_user_and_session(
    db: OrmSession, device: str | None = None
) -> tuple[User, str]:
    """Create an account and a session. Returns (user, token_plain).

    The plain token is returned once and never stored.
    """
    now = utc_ms()
    user = User(id=new_id("usr"), created_at=now, updated_at=now)
    token = secrets.token_urlsafe(32)
    session = SessionRow(
        id=new_id("ses"),
        user_id=user.id,
        token_hash=hash_token(token),
        device=(device or "")[:120] or None,
        created_at=now,
        last_seen_at=now,
        expires_at=now + SESSION_TTL_MS,
    )
    db.add(user)
    db.flush()          # user row must exist before the session references it
    db.add(session)
    db.commit()         # the token must be durable before it is handed out
    return user, token


# Verifying a token costs two round trips to a database that is far away, and
# it is the first thing every request waits for. A very short in-process cache
# removes both on repeat requests: the token was verified seconds ago, so it is
# checked against the database again only when the entry is older than
# SESSION_CACHE_MS. A revoked session therefore stops working within that
# window, which is why the window is short and logout clears it at once.
SESSION_CACHE_MS = 30_000
_SESSION_CACHE_MAX = 2000
_USER_CACHE_FIELDS = (
    "id", "status", "plan", "locale", "role", "email", "name",
    "created_at", "updated_at", "password_hash", "last_login_at",
)
_session_cache: dict[str, tuple[dict, int]] = {}


def _cached_user(values: dict) -> User:
    """A detached User carrying the values the cache kept.

    Routes only read it (and pass user.id to the quota), so it never has to be
    attached to a session.
    """
    user = User()
    for name, value in values.items():
        setattr(user, name, value)
    return user


def forget_session(token: str) -> None:
    """Drop one token from the cache (logout, or a session the caller revoked)."""
    if token:
        _session_cache.pop(hash_token(token), None)


def user_for_token(db: OrmSession, token: str) -> User | None:
    """The live user behind a bearer token, or None.

    One implementation for both callers: the Authorization header everywhere, and
    the event stream, whose browser client cannot send headers at all.
    """
    if not token:
        return None
    now = utc_ms()
    key = hash_token(token)
    hit = _session_cache.get(key)
    if hit is not None:
        values, expires_at = hit
        if expires_at > now:
            user = _cached_user(values)
            return user if (user.status or "active") == "active" else None
        _session_cache.pop(key, None)

    row = db.execute(
        select(SessionRow).where(SessionRow.token_hash == key)
    ).scalar_one_or_none()
    if row is None or row.revoked_at is not None or row.expires_at <= now:
        return None

    user = db.get(User, row.user_id)
    if user is None or user.status != "active":
        return None

    if now - row.last_seen_at >= LAST_SEEN_GRANULARITY_MS:
        row.last_seen_at = now

    if len(_session_cache) >= _SESSION_CACHE_MAX:
        _session_cache.clear()
    _session_cache[key] = (
        {name: getattr(user, name, None) for name in _USER_CACHE_FIELDS},
        min(row.expires_at, now + SESSION_CACHE_MS),
    )
    return user


def get_current_user(
    authorization: str | None = Header(default=None),
    db: OrmSession = Depends(get_session),
) -> User:
    """Resolve the bearer token to a live user. 401 on anything else."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise _unauthorized()
    user = user_for_token(db, authorization.split(" ", 1)[1].strip())
    if user is None:
        raise _unauthorized()
    if (user.status or "active") != "active":
        raise HTTPException(status_code=403, detail="الحساب ده موقوف دلوقتي. كلم الإدارة.")
    return user


def quota_used(db: OrmSession, user_id: str, kind: str) -> int:
    row = db.execute(
        select(UsageCounter).where(
            UsageCounter.user_id == user_id,
            UsageCounter.day == today(),
            UsageCounter.kind == kind,
        )
    ).scalar_one_or_none()
    return row.count if row else 0


def global_used(db: OrmSession, kind: str) -> int:
    """How many units of kind were spent today across every user."""
    total = db.scalar(
        select(func.coalesce(func.sum(UsageCounter.count), 0)).where(
            UsageCounter.day == today(), UsageCounter.kind == kind
        )
    )
    return int(total or 0)


def _row_exists(db: OrmSession, user_id: str, kind: str) -> bool:
    return (
        db.execute(
            select(UsageCounter.id).where(
                UsageCounter.user_id == user_id,
                UsageCounter.day == today(),
                UsageCounter.kind == kind,
            )
        ).first()
        is not None
    )


def _bump(db: OrmSession, user_id: str, kind: str, n: int, ceiling: int | None) -> int | None:
    """Add n in one statement and return the new total, or None when nothing moved.

    The addition happens inside the UPDATE, so two requests arriving together
    each add to the value the other wrote instead of both reading the same old
    number and losing an increment. The ceiling rides in the same statement, so
    a request can never slip past it between a check and a write.

    The row is checked first because an UPDATE that matches nothing still takes a
    write lock, and on SQLite that lock would block the rest of the request.
    """
    if not _row_exists(db, user_id, kind):
        return None
    stmt = (
        update(UsageCounter)
        .where(
            UsageCounter.user_id == user_id,
            UsageCounter.day == today(),
            UsageCounter.kind == kind,
        )
        .values(count=UsageCounter.count + n, updated_at=utc_ms())
        .returning(UsageCounter.count)
    )
    if ceiling is not None:
        stmt = stmt.where(UsageCounter.count + n <= ceiling)
    return db.execute(stmt).scalar_one_or_none()


def _insert(db: OrmSession, user_id: str, kind: str, n: int) -> bool:
    """Create today's row for this kind. False when another request got there first."""
    try:
        # A savepoint, not a full rollback: losing the race on the first insert
        # must not discard work the caller already did in this transaction.
        with db.begin_nested():
            db.add(
                UsageCounter(
                    id=new_id("usg"),
                    user_id=user_id,
                    day=today(),
                    kind=kind,
                    count=n,
                    updated_at=utc_ms(),
                )
            )
            db.flush()
        return True
    except IntegrityError:
        return False


def touch_usage(db: OrmSession, user_id: str, kind: str, n: int = 1) -> int:
    """Add n to today's counter for kind and return the new total."""
    if not _row_exists(db, user_id, kind) and _insert(db, user_id, kind, n):
        return n
    new = _bump(db, user_id, kind, n, None)
    if new is None:
        raise RuntimeError("quota counter could not be written")
    return new


def _counts(db: OrmSession, user_id: str, kind: str) -> tuple[int, int]:
    """Today's count for this user and across everyone, in one round trip.

    Two separate SELECTs cost two round trips to a database that answers in
    hundreds of milliseconds, and this runs on every chat turn.
    """
    mine = (
        select(UsageCounter.count)
        .where(
            UsageCounter.user_id == user_id,
            UsageCounter.day == today(),
            UsageCounter.kind == kind,
        )
        .scalar_subquery()
    )
    everyone = (
        select(func.coalesce(func.sum(UsageCounter.count), 0))
        .where(UsageCounter.day == today(), UsageCounter.kind == kind)
        .scalar_subquery()
    )
    row = db.execute(select(func.coalesce(mine, 0), everyone)).one()
    return int(row[0] or 0), int(row[1] or 0)


def _consume(db: OrmSession, user_id: str, kind: str, limit: int) -> int | None:
    """Take one unit under the ceiling atomically, or None when it is reached."""
    used, _total = _counts(db, user_id, kind)
    if used >= limit:
        return None
    if used == 0 and _insert(db, user_id, kind, 1):
        return 1
    return _bump(db, user_id, kind, 1, limit)


# What each quota kind is called to the user, so no ceiling message leaks an
# English key like "chat".
KIND_LABELS = {
    "chat": "الرسايل",
    "tts": "الصوت",
    "image": "الصور",
    "search": "البحث",
    "file": "الملفات",
    "grade": "التصحيحات",
    "video": "الفيديوهات",
    "send": "الرسايل",
    "document": "المستندات",
}


class QuotaExceeded(RuntimeError):
    """Today's ceiling for a quota kind is reached. Carries the Arabic message."""


def spend_quota(db: OrmSession, user: User, kind: str) -> int:
    """Take one unit of `kind` for `user`, or raise QuotaExceeded.

    This is the only place a unit is spent. The HTTP routes reach it through
    require_quota, and the agent loop's tool adapters reach it through a small
    injected spender, so there is exactly one set of ceilings.
    """
    return spend_quota_for(db, user.id, kind)


def spend_quota_for(db: OrmSession, user_id: str, kind: str) -> int:
    """spend_quota by user id, for a caller that holds no User row.

    The chat stream checks the ceiling in a worker thread while the model is
    already answering, and all it has is the id.
    """
    limit = FREE_LIMITS.get(kind, 0)
    if not limit:
        return 0
    used, total = _counts(db, user_id, kind)
    global_limit = GLOBAL_LIMITS.get(kind, 0)
    if global_limit and total >= global_limit:
        raise QuotaExceeded("الخدمة مشغولة دلوقتي. جرّب بعد شوية.")
    if used >= limit:
        raise QuotaExceeded(
            f"وصلت لحد {KIND_LABELS.get(kind, kind)} النهاردة. جرّب تاني بكرة."
        )
    if used == 0 and _insert(db, user_id, kind, 1):
        return 1
    new = _bump(db, user_id, kind, 1, limit)
    if new is None:
        raise RuntimeError("quota counter could not be written")
    return new


def require_quota(kind: str) -> Callable[..., User]:
    """Dependency factory: check today's ceiling for kind and consume one unit.

    It consumes on allow rather than only checking, so a route can never forget
    to count itself. A failed provider call still costs its unit: the ceiling
    exists to protect the shared free quota, and attempts are what spend it.
    """

    limit = FREE_LIMITS.get(kind, 0)

    def dependency(
        user: User = Depends(get_current_user), db: OrmSession = Depends(get_session)
    ) -> User:
        if not limit:
            return user
        try:
            spend_quota(db, user, kind)
        except QuotaExceeded as exc:
            busy = "مشغولة" in str(exc)
            raise HTTPException(
                status_code=503 if busy else 429,
                detail=str(exc),
                headers={"Retry-After": "300" if busy else str(_seconds_until_midnight())},
            ) from exc
        return user

    return dependency


def _seconds_until_midnight() -> int:
    """Seconds left in the Cairo day, for Retry-After."""
    now = datetime.now(CAIRO)
    tomorrow = (now + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return max(1, int((tomorrow - now).total_seconds()))


class DeviceIn(BaseModel):
    device: str | None = None


@router.post("/auth/device")
def auth_device(payload: DeviceIn, db: OrmSession = Depends(get_session)):
    """Create an account for this device and return its token, once."""
    user, token = create_user_and_session(db, payload.device)
    return {
        "token": token,
        "user": {"id": user.id, "plan": user.plan, "locale": user.locale},
    }


@router.get("/me")
def me(user: User = Depends(get_current_user), db: OrmSession = Depends(get_session)):
    kinds = {kind: {"used": quota_used(db, user.id, kind), "limit": FREE_LIMITS.get(kind, 0)}
             for kind in FREE_LIMITS}
    return {
        "user": {
            "id": user.id,
            "plan": user.plan,
            "locale": user.locale,
            "created_at": user.created_at,
            "email": user.email,
            "name": user.name,
            "role": user.role or "user",
        },
        "usage_today": kinds,
        "day": today(),
    }


@router.post("/auth/logout")
def logout(
    authorization: str | None = Header(default=None),
    db: OrmSession = Depends(get_session),
):
    """Revoke the calling session. Idempotent."""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        row = db.execute(
            select(SessionRow).where(SessionRow.token_hash == hash_token(token))
        ).scalar_one_or_none()
        if row is not None and row.revoked_at is None:
            row.revoked_at = utc_ms()
        forget_session(token)
    return {"ok": True}
