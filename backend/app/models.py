"""SQLAlchemy 2.0 declarative models.

Time values are integer epoch milliseconds: BIGINT, or INTEGER on SQLite.

No relationship() is declared, so flush parent rows before adding children.
In-place changes to a loaded dict or list are not tracked: assign a new value.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import (
    JSON,
    REAL,
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

EpochMs = BigInteger().with_variant(Integer, "sqlite")
# Python None is stored as SQL NULL, not as the JSON value null.
# JSONB on Postgres (indexable, binary), plain JSON on SQLite. Importing the
# Postgres dialect needs no driver: it is pure SQLAlchemy.
JsonValue = JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")


class Base(DeclarativeBase):
    pass



class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    email: Mapped[str | None] = mapped_column(Text, unique=True)
    phone: Mapped[str | None] = mapped_column(Text, unique=True)
    name: Mapped[str | None] = mapped_column(Text)
    locale: Mapped[str] = mapped_column(Text, server_default=text("'ar-EG'"))
    plan: Mapped[str] = mapped_column(Text, server_default=text("'free'"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'active'"))
    # Set only for accounts that sign in with a password; a device account has none.
    password_hash: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text, server_default=text("'user'"))
    last_login_at: Mapped[int | None] = mapped_column(EpochMs)
    created_at: Mapped[int] = mapped_column(EpochMs)
    updated_at: Mapped[int] = mapped_column(EpochMs)


class InviteCode(Base):
    """One code, one person: signup needs a code that is unused and unexpired."""

    __tablename__ = "invite_codes"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    code: Mapped[str] = mapped_column(Text, unique=True)
    created_by: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(EpochMs)
    expires_at: Mapped[int | None] = mapped_column(EpochMs)
    used_at: Mapped[int | None] = mapped_column(EpochMs)
    used_by: Mapped[str | None] = mapped_column(Text)


Index("idx_invite_code", InviteCode.code)


class Session(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id", ondelete="CASCADE"))
    token_hash: Mapped[str] = mapped_column(Text, unique=True)
    device: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(EpochMs)
    last_seen_at: Mapped[int] = mapped_column(EpochMs)
    expires_at: Mapped[int] = mapped_column(EpochMs)
    revoked_at: Mapped[int | None] = mapped_column(EpochMs)


Index("idx_sessions_user", Session.user_id, Session.expires_at)



class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id", ondelete="CASCADE"))
    title: Mapped[str | None] = mapped_column(Text)
    # شخصية الرد في المحادثة دي (id من app/personas.py). NULL = الافتراضية.
    persona: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(EpochMs)
    updated_at: Mapped[int] = mapped_column(EpochMs)
    archived_at: Mapped[int | None] = mapped_column(EpochMs)


Index("idx_conv_user", Conversation.user_id, Conversation.updated_at.desc())


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.id", ondelete="CASCADE")
    )
    role: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    content_bytes: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    provider: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    tokens_in: Mapped[int | None] = mapped_column(Integer)
    tokens_out: Mapped[int | None] = mapped_column(Integer)
    meta_: Mapped[Any | None] = mapped_column("meta", JsonValue, nullable=True)
    created_at: Mapped[int] = mapped_column(EpochMs)



Index("idx_msg_conv", Message.conversation_id, Message.created_at)


class Artifact(Base):
    """One file the chat made: a picture, a spoken take, a short video.

    Render Free has no disk, so the bytes live in the row (BYTEA on Postgres).
    A video is the exception: it renders on GitHub Actions and the row keeps
    `source_url` and starts as "rendering" until the file lands.
    """

    __tablename__ = "artifacts"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id", ondelete="CASCADE"))
    conversation_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("conversations.id", ondelete="SET NULL")
    )
    kind: Mapped[str] = mapped_column(Text)                     # image | audio | video | document
    mime: Mapped[str] = mapped_column(Text)
    filename: Mapped[str] = mapped_column(Text)
    byte_size: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    provider: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=text("'ready'"))
    source_url: Mapped[str | None] = mapped_column(Text)
    data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    meta_: Mapped[Any | None] = mapped_column("meta", JsonValue, nullable=True)
    created_at: Mapped[int] = mapped_column(EpochMs)


Index("idx_artifact_conv", Artifact.conversation_id, Artifact.created_at)
Index("idx_artifact_user", Artifact.user_id, Artifact.created_at.desc())


class Task(Base):
    """A task is also its own queue row: `status='queued'` is the waiting line.

    Nothing about a task lives in a thread, so the page can be closed, the
    process restarted, or the host put to sleep: the next worker claims the row
    and carries on from the steps already written down.
    """

    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id", ondelete="CASCADE"))
    conversation_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("conversations.id", ondelete="SET NULL")
    )
    goal: Mapped[str] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    # queued | planning | running | waiting_approval | done | failed | canceled
    status: Mapped[str] = mapped_column(Text, server_default=text("'queued'"))
    result: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    steps_used: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    llm_calls_used: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    lease_owner: Mapped[str | None] = mapped_column(Text)
    lease_expires_at: Mapped[int | None] = mapped_column(EpochMs)
    # How many times a worker picked this task up. A lease that expires puts the
    # task back in the queue until this runs out, then it fails for good.
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    queued_at: Mapped[int | None] = mapped_column(EpochMs)
    # When the user last looked at the finished task: drives the unread badge.
    seen_at: Mapped[int | None] = mapped_column(EpochMs)
    # The message in the conversation that carries the answer, written once.
    result_message_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(EpochMs)
    updated_at: Mapped[int] = mapped_column(EpochMs)
    finished_at: Mapped[int | None] = mapped_column(EpochMs)


_OPEN_TASK = text("status IN ('queued','planning','running','waiting_approval')")
_LEASED = text("lease_owner IS NOT NULL")

Index("idx_tasks_user", Task.user_id, Task.created_at.desc())
Index("idx_tasks_open", Task.status, sqlite_where=_OPEN_TASK, postgresql_where=_OPEN_TASK)
Index("idx_tasks_lease", Task.lease_expires_at, sqlite_where=_LEASED, postgresql_where=_LEASED)



# TaskStep.status values the loop writes. "unknown" is a tool whose effect could
# not be confirmed (a timeout mid-action): the step must never be retried, and
# the task says so instead of pretending it failed cleanly.
STEP_STATUSES = ("pending", "ok", "error", "skipped", "unknown")


class TaskStep(Base):
    __tablename__ = "task_steps"
    __table_args__ = (UniqueConstraint("task_id", "idx"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    task_id: Mapped[str] = mapped_column(Text, ForeignKey("tasks.id", ondelete="CASCADE"))
    idx: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(Text)
    tool: Mapped[str | None] = mapped_column(Text)
    args: Mapped[Any | None] = mapped_column(JsonValue, nullable=True)
    args_hash: Mapped[str | None] = mapped_column(Text)
    result: Mapped[Any | None] = mapped_column(JsonValue, nullable=True)
    status: Mapped[str] = mapped_column(Text, server_default=text("'pending'"))
    error: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str | None] = mapped_column(Text)
    consumed_at: Mapped[int | None] = mapped_column(EpochMs)
    started_at: Mapped[int | None] = mapped_column(EpochMs)
    finished_at: Mapped[int | None] = mapped_column(EpochMs)


_STEP_KEYED = text("idempotency_key IS NOT NULL")

Index("idx_steps_task", TaskStep.task_id, TaskStep.idx)
Index(
    "idx_steps_idem",
    TaskStep.task_id,
    TaskStep.idempotency_key,
    unique=True,
    sqlite_where=_STEP_KEYED,
    postgresql_where=_STEP_KEYED,

)


class Memory(Base):
    __tablename__ = "memories"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(Text)
    text_: Mapped[str] = mapped_column("text", Text)
    source_message_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("messages.id", ondelete="SET NULL")
    )
    confidence: Mapped[float] = mapped_column(REAL, server_default=text("1.0"))
    created_at: Mapped[int] = mapped_column(EpochMs)
    updated_at: Mapped[int] = mapped_column(EpochMs)
    deleted_at: Mapped[int | None] = mapped_column(EpochMs)


Index("idx_mem_user", Memory.user_id, Memory.deleted_at, Memory.updated_at.desc())


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id", ondelete="CASCADE"))
    task_id: Mapped[str | None] = mapped_column(Text, ForeignKey("tasks.id", ondelete="CASCADE"))
    step_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("task_steps.id", ondelete="SET NULL")
    )
    action: Mapped[str] = mapped_column(Text)

    summary: Mapped[str] = mapped_column(Text)
    payload: Mapped[Any] = mapped_column(JsonValue, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=text("'pending'"))
    created_at: Mapped[int] = mapped_column(EpochMs)
    decided_at: Mapped[int | None] = mapped_column(EpochMs)
    consumed_at: Mapped[int | None] = mapped_column(EpochMs)
    expires_at: Mapped[int | None] = mapped_column(EpochMs)


_APPROVAL_KEYED = text("idempotency_key IS NOT NULL")

Index("idx_appr_pending", Approval.user_id, Approval.status, Approval.created_at.desc())
Index(
    "idx_appr_idem",
    Approval.idempotency_key,
    unique=True,
    sqlite_where=_APPROVAL_KEYED,
    postgresql_where=_APPROVAL_KEYED,
)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    target: Mapped[str | None] = mapped_column(Text)
    result: Mapped[str | None] = mapped_column(Text)
    detail: Mapped[Any | None] = mapped_column(JsonValue, nullable=True)
    created_at: Mapped[int] = mapped_column(EpochMs)



Index("idx_audit_user", AuditLog.user_id, AuditLog.created_at.desc())


class Schedule(Base):
    """A goal the user wants run later, once or on a repeat."""

    __tablename__ = "schedules"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id", ondelete="CASCADE"))
    goal: Mapped[str] = mapped_column(Text)
    every_minutes: Mapped[int | None] = mapped_column(Integer)
    next_run_at: Mapped[int] = mapped_column(EpochMs)
    last_run_at: Mapped[int | None] = mapped_column(EpochMs)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[int] = mapped_column(EpochMs)


Index("idx_schedule_due", Schedule.enabled, Schedule.next_run_at)


class AppSetting(Base):
    """Small server-side values that must survive a restart (the push keys).

    The free plan has no secret store we can write to, so the VAPID key pair is
    generated once and kept here; it never leaves the server.
    """

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[int] = mapped_column(EpochMs)


class PushSubscription(Base):
    """One browser's push endpoint, so a finished task can reach the phone
    while the app is closed."""

    __tablename__ = "push_subscriptions"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id", ondelete="CASCADE"))
    endpoint: Mapped[str] = mapped_column(Text, unique=True)
    p256dh: Mapped[str] = mapped_column(Text)
    auth: Mapped[str] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(EpochMs)
    last_ok_at: Mapped[int | None] = mapped_column(EpochMs)


Index("idx_push_user", PushSubscription.user_id)


class UsageCounter(Base):
    __tablename__ = "usage_counters"
    __table_args__ = (UniqueConstraint("user_id", "day", "kind"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id", ondelete="CASCADE"))
    day: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    updated_at: Mapped[int] = mapped_column(EpochMs)
