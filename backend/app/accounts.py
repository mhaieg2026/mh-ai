"""Accounts: signup by invitation, sign-in with email and password, and the admin's panel.

Signup needs an invite code — one code, one person — until the admin opens signup
to everyone. The very first account bootstraps the admin, so there is always one
way in and never more than one admin unless the admin makes another.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session as OrmSession

from .auth import SESSION_TTL_MS, get_current_user, hash_token
from .db import get_session, new_id, utc_ms
from .models import AuditLog, Conversation, InviteCode, Message, Session as SessionRow, User

router = APIRouter(prefix="/api", tags=["accounts"])

PBKDF2_ROUNDS = 210_000
MIN_PASSWORD = 8
DEFAULT_INVITE_DAYS = 14
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I: codes get typed by hand


# ---------- passwords ----------
def hash_password(password: str) -> str:
    """PBKDF2-SHA256 with its own salt. Nothing is stored in the clear."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        algo, rounds, salt_hex, digest_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(rounds)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


def normalize_email(raw: str | None) -> str:
    return (raw or "").strip().lower()


def valid_email(email: str) -> bool:
    if "@" not in email or email.startswith("@") or email.endswith("@"):
        return False
    local, _, domain = email.partition("@")
    return bool(local) and "." in domain and not domain.endswith(".") and " " not in email


def _audit(db: OrmSession, actor: str | None, action: str, target: str | None, result: str) -> None:
    db.add(
        AuditLog(
            id=new_id("aud"),
            user_id=actor,
            action=action,
            target=target,
            result=result,
            created_at=utc_ms(),
        )
    )
    db.commit()


def start_session(db: OrmSession, user: User, device: str | None = None) -> str:
    """Open a session for this account and return the one-time plain token."""
    now = utc_ms()
    token = secrets.token_urlsafe(32)
    db.add(
        SessionRow(
            id=new_id("ses"),
            user_id=user.id,
            token_hash=hash_token(token),
            device=(device or "")[:120] or None,
            created_at=now,
            last_seen_at=now,
            expires_at=now + SESSION_TTL_MS,
        )
    )
    db.execute(
        update(User).where(User.id == user.id).values(last_login_at=now, updated_at=now)
    )
    db.commit()
    return token


def _public(user: User) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "role": user.role,
        "status": user.status,
        "plan": user.plan,
    }


def _any_admin(db: OrmSession) -> bool:
    return bool(db.scalar(select(func.count()).select_from(User).where(User.role == "admin")))


def _valid_code(db: OrmSession, code: str | None) -> InviteCode:
    cleaned = (code or "").strip().upper().replace(" ", "")
    if not cleaned:
        raise HTTPException(status_code=400, detail="التسجيل بكود دعوة. اكتب الكود اللي وصلك.")
    row = db.execute(select(InviteCode).where(InviteCode.code == cleaned)).scalar_one_or_none()
    now = utc_ms()
    if row is None:
        raise HTTPException(status_code=400, detail="الكود ده مش موجود. راجع الكود وجرّب تاني.")
    if row.used_at is not None:
        raise HTTPException(status_code=400, detail="الكود ده اتستخدم قبل كده. كل كود لحساب واحد.")
    if row.expires_at is not None and row.expires_at <= now:
        raise HTTPException(status_code=400, detail="الكود ده انتهت صلاحيته. اطلب كود جديد.")
    return row


class SignupIn(BaseModel):
    email: str
    password: str
    code: str | None = None
    name: str | None = None


class LoginIn(BaseModel):
    email: str
    password: str


@router.post("/auth/signup")
def signup(payload: SignupIn, db: OrmSession = Depends(get_session)):
    """Create an account. A code is required unless this is the very first account."""
    email = normalize_email(payload.email)
    password = payload.password or ""
    if not valid_email(email):
        raise HTTPException(status_code=400, detail="اكتب إيميل صحيح، زي name@example.com.")
    if len(password) < MIN_PASSWORD:
        raise HTTPException(
            status_code=400, detail=f"الباسورد لازم {MIN_PASSWORD} حروف أو أرقام على الأقل."
        )
    if db.scalar(select(User).where(func.lower(User.email) == email)) is not None:
        raise HTTPException(status_code=409, detail="الإيميل ده متسجل قبل كده. جرّب تدخل بيه.")

    bootstrap = not _any_admin(db)
    code_row = None if bootstrap else _valid_code(db, payload.code)

    now = utc_ms()
    user = User(
        id=new_id("usr"),
        email=email,
        name=(payload.name or "").strip() or None,
        password_hash=hash_password(password),
        role="admin" if bootstrap else "user",
        status="active",
        created_at=now,
        updated_at=now,
    )
    db.add(user)
    db.flush()
    if code_row is not None:
        code_row.used_at = now
        code_row.used_by = user.id
    token = start_session(db, user)
    _audit(db, user.id, "signup", user.id, "admin" if bootstrap else "invited")
    return {"token": token, "user": _public(user), "role": user.role}


@router.post("/auth/login")
def login(payload: LoginIn, db: OrmSession = Depends(get_session)):
    email = normalize_email(payload.email)
    user = db.execute(select(User).where(func.lower(User.email) == email)).scalar_one_or_none()
    if user is None or not verify_password(payload.password or "", user.password_hash):
        raise HTTPException(status_code=401, detail="الإيميل أو الباسورد غلط.")
    if user.status != "active":
        raise HTTPException(status_code=403, detail="الحساب ده موقوف دلوقتي. كلم الإدارة.")
    token = start_session(db, user)
    return {"token": token, "user": _public(user), "role": user.role}


# ---------- the admin's panel ----------
def require_admin(user: User = Depends(get_current_user)) -> User:
    if (user.role or "user") != "admin":
        raise HTTPException(status_code=403, detail="الصفحة دي للإدارة بس.")
    return user


@router.get("/admin/users")
def admin_users(admin: User = Depends(require_admin), db: OrmSession = Depends(get_session)):
    users = db.execute(select(User).order_by(User.created_at.desc()).limit(300)).scalars().all()
    counts = dict(
        db.execute(
            select(Conversation.user_id, func.count(Message.id))
            .join(Message, Message.conversation_id == Conversation.id)
            .group_by(Conversation.user_id)
        ).all()
    )
    return {
        "users": [
            {
                **_public(u),
                "created_at": u.created_at,
                "last_login_at": u.last_login_at,
                "messages": int(counts.get(u.id, 0)),
            }
            for u in users
        ]
    }


class UserPatch(BaseModel):
    status: str | None = None
    name: str | None = None


@router.patch("/admin/users/{user_id}")
def admin_patch_user(
    user_id: str,
    payload: UserPatch,
    admin: User = Depends(require_admin),
    db: OrmSession = Depends(get_session),
):
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="الحساب ده مش موجود.")
    if payload.status is not None:
        if payload.status not in ("active", "blocked"):
            raise HTTPException(status_code=400, detail="الحالة تكون active أو blocked.")
        if user.id == admin.id and payload.status == "blocked":
            raise HTTPException(status_code=400, detail="مش هتقدر توقف حسابك إنت.")
        db.execute(
            update(User).where(User.id == user.id).values(status=payload.status, updated_at=utc_ms())
        )
        if payload.status == "blocked":
            # A blocked account loses its open sessions at once, not at expiry.
            db.execute(
                update(SessionRow)
                .where(SessionRow.user_id == user.id, SessionRow.revoked_at.is_(None))
                .values(revoked_at=utc_ms())
            )
        db.commit()
        _audit(db, admin.id, "user_status", user.id, payload.status)
    if payload.name is not None:
        db.execute(update(User).where(User.id == user.id).values(name=payload.name.strip() or None))
        db.commit()
    fresh = db.get(User, user.id)
    return _public(fresh)


@router.delete("/admin/users/{user_id}")
def admin_delete_user(
    user_id: str,
    admin: User = Depends(require_admin),
    db: OrmSession = Depends(get_session),
):
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="الحساب ده مش موجود.")
    if user.id == admin.id:
        raise HTTPException(status_code=400, detail="مش هتقدر تمسح حسابك إنت.")
    db.execute(delete(User).where(User.id == user.id))
    db.commit()
    _audit(db, admin.id, "user_delete", user_id, "deleted")
    return {"ok": True, "deleted": user_id}


class PasswordIn(BaseModel):
    password: str


@router.post("/admin/users/{user_id}/password")
def admin_set_password(
    user_id: str,
    payload: PasswordIn,
    admin: User = Depends(require_admin),
    db: OrmSession = Depends(get_session),
):
    if len(payload.password or "") < MIN_PASSWORD:
        raise HTTPException(
            status_code=400, detail=f"الباسورد لازم {MIN_PASSWORD} حروف أو أرقام على الأقل."
        )
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="الحساب ده مش موجود.")
    db.execute(
        update(User)
        .where(User.id == user.id)
        .values(password_hash=hash_password(payload.password), updated_at=utc_ms())
    )
    db.execute(
        update(SessionRow)
        .where(SessionRow.user_id == user.id, SessionRow.revoked_at.is_(None))
        .values(revoked_at=utc_ms())
    )
    db.commit()
    _audit(db, admin.id, "password_reset", user.id, "ok")
    return {"ok": True}


class InviteIn(BaseModel):
    days: int = DEFAULT_INVITE_DAYS
    note: str | None = None


def _new_code() -> str:
    return "MH-" + "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))


@router.post("/admin/invites", status_code=201)
def admin_create_invite(
    payload: InviteIn | None = None,
    admin: User = Depends(require_admin),
    db: OrmSession = Depends(get_session),
):
    days = (payload.days if payload else DEFAULT_INVITE_DAYS) or DEFAULT_INVITE_DAYS
    days = max(1, min(int(days), 365))
    now = utc_ms()
    code = _new_code()
    while db.execute(select(InviteCode).where(InviteCode.code == code)).scalar_one_or_none():
        code = _new_code()
    row = InviteCode(
        id=new_id("inv"),
        code=code,
        created_by=admin.id,
        note=(payload.note if payload else None) or None,
        created_at=now,
        expires_at=now + days * 86_400_000,
    )
    db.add(row)
    db.commit()
    _audit(db, admin.id, "invite_create", row.id, code)
    return {
        "id": row.id,
        "code": row.code,
        "expires_at": row.expires_at,
        "note": row.note,
        "state": "free",
    }


@router.get("/admin/invites")
def admin_invites(admin: User = Depends(require_admin), db: OrmSession = Depends(get_session)):
    rows = db.execute(
        select(InviteCode).order_by(InviteCode.created_at.desc()).limit(200)
    ).scalars().all()
    now = utc_ms()
    out = []
    for row in rows:
        if row.used_at is not None:
            state = "used"
        elif row.expires_at is not None and row.expires_at <= now:
            state = "expired"
        else:
            state = "free"
        out.append(
            {
                "id": row.id,
                "code": row.code,
                "state": state,
                "note": row.note,
                "created_at": row.created_at,
                "expires_at": row.expires_at,
                "used_at": row.used_at,
                "used_by": row.used_by,
            }
        )
    return {"invites": out}


@router.get("/admin/audit")
def admin_audit(admin: User = Depends(require_admin), db: OrmSession = Depends(get_session)):
    rows = db.execute(
        select(AuditLog).order_by(AuditLog.created_at.desc()).limit(100)
    ).scalars().all()
    return {
        "events": [
            {
                "action": row.action,
                "target": row.target,
                "result": row.result,
                "by": row.user_id,
                "at": row.created_at,
            }
            for row in rows
        ]
    }
