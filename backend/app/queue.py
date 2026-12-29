"""الطابور: a task waits in the database, and any worker can pick it up.

Why a queue and not just a thread: the free host stops the whole process when
nobody is using it, and a thread dies with the process. So the task row *is* the
queue entry. Whoever is alive - the worker thread inside the service, the same
service after a restart, or a free cron that wakes it - claims the oldest
`queued` row, runs it, and writes the answer back. Nothing depends on the
browser staying open.

The claim is one conditional UPDATE: `... WHERE id = (oldest queued) AND
status = 'queued'`. Postgres re-checks that condition after taking the row lock,
SQLite serializes the statement, so two workers can never run the same task.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session as OrmSession

from . import conversations, push
from .agent import FINAL_STATUSES, AgentLoop, reap_stale_tasks
from .auth import QuotaExceeded, spend_quota
from .db import get_engine, new_id, utc_ms
from .models import Task, User
from .tools.registry import ToolRegistry, register_default_tools

log = logging.getLogger("mh_ai.queue")

# Two goes at a task, then it is failed instead of looping forever. A task that
# is picked up again continues from the steps already written down.
MAX_ATTEMPTS = 2
LEASE_MS = 90_000


def session() -> OrmSession:
    return OrmSession(get_engine(), expire_on_commit=False)


def _spender(user_id: str):
    """The registry's quota hook: one unit, spent through the same ceiling."""

    def spend(kind: str) -> None:
        db = session()
        try:
            user = db.get(User, user_id)
            if user is None:
                raise QuotaExceeded("الحساب مش موجود. افتح الصفحة تاني.")
            spend_quota(db, user, kind)
            db.commit()
        finally:
            db.close()

    return spend


class _AiModel:
    """The loop's model seam, bound to ai.decide.

    AgentLoop calls `model.decide(...)`, so the module function is wrapped in a
    tiny object; tests swap `ai.decide` and this picks the swap up.
    """

    def decide(self, *, system: str, messages: list[dict], tools: list[dict], timeout_s: float):
        from . import ai

        return ai.decide(system=system, messages=messages, tools=tools, timeout_s=timeout_s)


def make_loop(user_id: str, *, owner: str | None = None) -> AgentLoop:
    """One agent loop for one user: real tools, real quota, real database."""
    registry = ToolRegistry(quota_spender=_spender(user_id))
    register_default_tools(registry)
    return AgentLoop(
        _AiModel(),
        registry,
        session,
        owner=owner or f"api-{user_id[-8:]}",
        lease_ms=LEASE_MS,
    )


# --------------------------------------------------------------------- queue
def enqueue(db: OrmSession, task: Task) -> None:
    """Put a task in the line. It runs whether or not anyone is watching."""
    stamp = utc_ms()
    task.status = "queued"
    task.queued_at = stamp
    task.updated_at = stamp
    task.lease_owner = None
    task.lease_expires_at = None
    db.add(task)
    db.commit()


def claim(owner: str | None = None) -> tuple[str, str, str] | None:
    """Take the oldest queued task. Returns (user_id, task_id, lease_owner)."""
    stamp = utc_ms()
    lease_owner = f"{owner or 'wrk'}-{new_id('c')[-6:]}"
    oldest = (
        select(Task.id)
        .where(Task.status == "queued")
        .order_by(Task.created_at)
        .limit(1)
        .scalar_subquery()
    )
    db = session()
    try:
        result = db.execute(
            update(Task)
            .where(Task.id == oldest, Task.status == "queued")
            .values(
                status="running",
                lease_owner=lease_owner,
                lease_expires_at=stamp + LEASE_MS,
                attempts=Task.attempts + 1,
                updated_at=stamp,
                version=Task.version + 1,
            )
        )
        if (result.rowcount or 0) != 1:
            db.rollback()
            return None
        row = db.execute(
            select(Task.id, Task.user_id).where(Task.lease_owner == lease_owner)
        ).first()
        db.commit()
        if row is None:
            return None
        return row.user_id, row.id, lease_owner
    finally:
        db.close()


def run_task(user_id: str, task_id: str, *, owner: str | None = None) -> None:
    """Advance one task and deliver its answer. Never raises into the caller."""
    try:
        make_loop(user_id, owner=owner).run(task_id)
    except Exception:  # noqa: BLE001 - the task row carries the failure
        log.exception("task %s crashed", task_id)
    settle(task_id)


def resume_task(user_id: str, task_id: str, *, owner: str | None = None) -> None:
    """Continue a task whose approval was just decided."""
    try:
        make_loop(user_id, owner=owner).resume_after_approval(task_id)
    except Exception:  # noqa: BLE001
        log.exception("task %s failed to resume", task_id)
    settle(task_id)


def drain(limit: int = 3, *, owner: str | None = None) -> list[str]:
    """Claim and run queued tasks, one at a time, up to `limit`.

    One at a time on purpose: the free instance has a single CPU and a task is
    mostly waiting on the network, so a second worker would only add contention
    to the database.
    """
    ran: list[str] = []
    for _ in range(max(0, limit)):
        taken = claim(owner)
        if taken is None:
            break
        user_id, task_id, lease_owner = taken
        log.info("worker picked up task %s", task_id)
        run_task(user_id, task_id, owner=lease_owner)
        ran.append(task_id)
    return ran


def requeue_stale(now: int | None = None) -> int:
    """A task whose worker died goes back in the line, twice at most.

    A task that is picked up again continues from its own steps: every step is
    written down with an idempotency key, so nothing already done runs twice.
    """
    db = session()
    try:
        return reap_stale_tasks(db, now=now, requeue_attempts=MAX_ATTEMPTS)
    except Exception:  # noqa: BLE001
        log.exception("could not requeue stale tasks")
        return 0
    finally:
        db.close()


# ------------------------------------------------------------------- delivery
def settle(task_id: str) -> dict[str, Any] | None:
    """A finished task lands in the conversation that asked for it, once.

    The answer becomes a normal message in that thread, so it is there after a
    reload, in the right conversation, and the model sees it on the next turn.
    A notification goes out at the same moment.
    """
    db = session()
    try:
        task = db.get(Task, task_id)
        if task is None or task.status not in FINAL_STATUSES:
            return None
        if task.result_message_id:
            return None
        body = (task.result or "").strip() if task.status == "done" else (task.error or "").strip()
        if not body:
            body = "المهمة خلصت." if task.status == "done" else "المهمة وقفت."
        if task.conversation_id:
            try:
                message = conversations.add_message(
                    db,
                    task.conversation_id,
                    "assistant",
                    body,
                    meta={"task_id": task.id, "kind": "task_result", "status": task.status},
                )
            except Exception:  # noqa: BLE001 - a deleted thread must not lose the task
                log.exception("could not write the result into conversation of %s", task.id)
                message = None
            if message is not None:
                db.execute(
                    update(Task)
                    .where(Task.id == task.id)
                    .values(result_message_id=message.id, updated_at=utc_ms())
                )
                db.commit()
        snapshot = {
            "task_id": task.id,
            "user_id": task.user_id,
            "goal": task.goal,
            "status": task.status,
            "result": task.result,
            "error": task.error,
        }
    finally:
        db.close()

    try:
        push.notify_finished(snapshot)
    except Exception:  # noqa: BLE001 - a notification is never worth failing a task
        log.exception("push notification failed for %s", task_id)
    return snapshot


def mark_seen(user_id: str, task_ids: list[str] | None = None) -> int:
    """The user has looked at these results: the badge goes away."""
    stamp = utc_ms()
    db = session()
    try:
        stmt = (
            update(Task)
            .where(
                Task.user_id == user_id,
                Task.seen_at.is_(None),
                Task.finished_at.is_not(None),
            )
            .values(seen_at=stamp)
        )
        if task_ids:
            stmt = stmt.where(Task.id.in_(task_ids))
        result = db.execute(stmt)
        db.commit()
        return int(result.rowcount or 0)
    finally:
        db.close()
