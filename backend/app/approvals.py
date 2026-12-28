"""Approval gate for sensitive actions.

An approval is bound to one task step and to the exact arguments hash of that
step, and it is consumed with a compare-and-swap update. That makes a double
tap, a replay after a restart, or a mutated payload impossible to execute twice.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .db import new_id, utc_ms
from .models import Approval

DEFAULT_TTL_MS = 86_400_000  # 24 hours


class ApprovalStateError(Exception):
    """Raised when an approval cannot move to the requested state."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def canonical_args_hash(args: dict | None) -> str:
    """SHA-256 of the arguments with sorted keys, so equal args give equal hashes."""
    payload = json.dumps(args or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def create(
    db: Session,
    *,
    user_id: str,
    task_id: str | None,
    step_id: str | None,
    action: str,
    summary: str,
    payload: dict,
    idempotency_key: str | None = None,
    ttl_ms: int = DEFAULT_TTL_MS,
    now: int | None = None,
) -> Approval:
    """Create a pending approval, or return the existing one for the same key."""
    if idempotency_key:
        existing = db.scalar(select(Approval).where(Approval.idempotency_key == idempotency_key))
        if existing is not None:
            return existing

    stamp = utc_ms() if now is None else now
    approval = Approval(
        id=new_id("apr"),
        user_id=user_id,
        task_id=task_id,
        step_id=step_id,
        action=action,
        summary=summary,
        payload=payload,
        idempotency_key=idempotency_key,
        status="pending",
        created_at=stamp,
        expires_at=stamp + ttl_ms if ttl_ms else None,
    )
    db.add(approval)
    db.commit()
    return approval


def get(db: Session, approval_id: str) -> Approval | None:
    return db.get(Approval, approval_id)


def _decide(db: Session, approval_id: str, user_id: str, status: str, now: int | None) -> Approval:
    stamp = utc_ms() if now is None else now
    result = db.execute(
        update(Approval)
        .where(
            Approval.id == approval_id,
            Approval.user_id == user_id,
            Approval.status == "pending",
            (Approval.expires_at.is_(None)) | (Approval.expires_at > stamp),
        )
        .values(status=status, decided_at=stamp)
    )
    db.commit()
    if result.rowcount == 1:
        approval = db.get(Approval, approval_id)
        assert approval is not None
        return approval

    current = db.get(Approval, approval_id)
    if current is None or current.user_id != user_id:
        raise ApprovalStateError("not_found")
    if current.status != "pending":
        raise ApprovalStateError("not_pending")
    if current.expires_at is not None and current.expires_at <= stamp:
        expire_due(db, now=stamp)
        raise ApprovalStateError("expired")
    raise ApprovalStateError("not_pending")


def approve(db: Session, approval_id: str, user_id: str, now: int | None = None) -> Approval:
    """Approve once. A second approve on the same row raises ApprovalStateError."""
    return _decide(db, approval_id, user_id, "approved", now)


def reject(db: Session, approval_id: str, user_id: str, now: int | None = None) -> Approval:
    return _decide(db, approval_id, user_id, "rejected", now)


def consume(
    db: Session,
    approval_id: str,
    *,
    step_id: str | None,
    args_hash: str,
    now: int | None = None,
) -> Approval:
    """Burn an approved approval for exactly this step and these arguments."""
    stamp = utc_ms() if now is None else now
    approval = db.get(Approval, approval_id)
    if approval is None:
        raise ApprovalStateError("not_found")
    if approval.status == "expired":
        raise ApprovalStateError("expired")
    if approval.status != "approved":
        raise ApprovalStateError("not_approved")
    if approval.consumed_at is not None:
        raise ApprovalStateError("already_consumed")
    if approval.step_id != step_id:
        raise ApprovalStateError("step_mismatch")
    if canonical_args_hash(approval.payload if isinstance(approval.payload, dict) else {}) != args_hash:
        raise ApprovalStateError("args_mismatch")

    result = db.execute(
        update(Approval)
        .where(
            Approval.id == approval_id,
            Approval.status == "approved",
            Approval.consumed_at.is_(None),
        )
        .values(consumed_at=stamp)
    )
    db.commit()
    if result.rowcount != 1:
        raise ApprovalStateError("already_consumed")
    fresh = db.get(Approval, approval_id)
    assert fresh is not None
    return fresh


def expire_due(db: Session, now: int | None = None) -> int:
    """Mark every pending approval past its expiry as expired. Returns the count."""
    stamp = utc_ms() if now is None else now
    result = db.execute(
        update(Approval)
        .where(
            Approval.status == "pending",
            Approval.expires_at.is_not(None),
            Approval.expires_at <= stamp,
        )
        .values(status="expired", decided_at=stamp)
    )
    db.commit()
    return int(result.rowcount or 0)


def summary_for(action: str, payload: dict[str, Any]) -> str:
    """Plain Egyptian-Arabic line the user reads before deciding."""
    if action == "send_message":
        channel = "واتساب" if payload.get("channel") == "whatsapp" else "إيميل"
        body = str(payload.get("body") or "")[:200]
        return f"هبعت رسالة {channel} لـ{payload.get('to')}: «{body}»"
    if action == "delete":
        return f"هحذف {payload.get('target')}"
    if action == "purchase":
        return f"هشتري {payload.get('item')} بـ{payload.get('amount')}"
    if action == "publish":
        return f"هنشر {payload.get('target')}"
    return f"هعمل إجراء حسّاس: {action}"
