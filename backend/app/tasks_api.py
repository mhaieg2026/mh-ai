"""Task endpoints: start a task, watch it, answer its approvals.

The loop itself lives in agent.py; this module is the HTTP skin around it and
nothing more:

* POST /api/tasks            start a task, return its id at once (202)
* GET  /api/tasks            the caller's recent tasks
* GET  /api/tasks/{id}       status plus every step so far
* GET  /api/tasks/{id}/events  server-sent events, one snapshot per change
* GET  /api/approvals        approvals waiting for the caller
* POST /api/approvals/{id}   approve or reject one, then let the task continue

Everything is behind the same device token and the same daily ceilings as the
rest of the app. A tool that spends a provider quota asks auth.spend_quota,
through the spender injected into the registry.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from . import ai, auth, approvals, conversations
from .agent import FINAL_STATUSES, AgentLoop
from .auth import QuotaExceeded, get_current_user
from .config import settings
from .db import get_engine, get_session
from .models import Approval, Task, TaskStep, User
from .tools.registry import ToolRegistry, register_default_tools

log = logging.getLogger("mh_ai.tasks")

# Why an approval could not move, in the user's language: the state names are
# internal, so they never reach the screen.
APPROVAL_REASONS = {
    "not_found": "الموافقة دي مش موجودة.",
    "not_pending": "الموافقة دي اتقررت خلاص.",
    "expired": "الموافقة دي انتهت مدتها، ابعت الطلب تاني.",
    "not_approved": "الموافقة دي متأكدش عليها.",
    "already_consumed": "الموافقة دي اتنفذت خلاص، مش هتتنفذ تاني.",
    "step_mismatch": "الخطوة اتغيرت بعد الموافقة، فمش هينفذ حاجة مش موافق عليها.",
    "args_mismatch": "تفاصيل الإجراء اتغيرت بعد الموافقة، فمش هينفذ حاجة مش موافق عليها.",
}


router = APIRouter(prefix="/api", tags=["tasks"])

MAX_GOAL_CHARS = 2000
MAX_STEPS_IN_RESPONSE = 40
STREAM_SECONDS = 180

# Two workers: the free instance has one CPU, and a task is mostly waiting on
# the network. More than two would just queue behind the GIL.
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="agent")

# SQLite allows one writer at a time, so a background thread and a request can
# collide there even though Postgres handles it fine. Tests (and any single-
# threaded dev run) set MH_TASKS_INLINE=1 to run the loop inside the request.
#
# It can never switch on in production: the variable is absent from the Render
# environment, and even if someone set it there, APP_ENV=production wins. A task
# running inside the request would hold a response open for minutes.
_INLINE_REQUESTED = os.environ.get("MH_TASKS_INLINE") == "1"
INLINE = _INLINE_REQUESTED and settings.app_env != "production"
if _INLINE_REQUESTED and not INLINE:
    log.error("MH_TASKS_INLINE=1 ignored: production always runs tasks on the worker pool")


def _submit(fn, *args) -> None:
    if INLINE:
        fn(*args)
    else:
        _executor.submit(fn, *args)


def _session() -> OrmSession:
    return OrmSession(get_engine(), expire_on_commit=False)


def _spender(user_id: str):
    """The registry's quota hook: one unit, spent through the same ceiling."""

    def spend(kind: str) -> None:
        db = _session()
        try:
            user = db.get(User, user_id)
            if user is None:
                raise QuotaExceeded("الحساب مش موجود. افتح الصفحة تاني.")
            auth.spend_quota(db, user, kind)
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
        return ai.decide(system=system, messages=messages, tools=tools, timeout_s=timeout_s)


def _loop(user_id: str) -> AgentLoop:
    registry = ToolRegistry(quota_spender=_spender(user_id))
    # Only the tools registered in the contract exist. read_file has no request
    # file here yet, so it answers with its own clear "needs the file" message.
    register_default_tools(registry)
    return AgentLoop(_AiModel(), registry, _session, owner=f"api-{user_id[-8:]}")


def _run_task(user_id: str, task_id: str) -> None:
    """Advance a task in the background. Never raises into the caller."""
    try:
        _loop(user_id).run(task_id)
    except Exception:  # noqa: BLE001 - the task row carries the failure
        log.exception("task %s crashed", task_id)


def _resume_task(user_id: str, task_id: str) -> None:
    try:
        _loop(user_id).resume_after_approval(task_id)
    except Exception:  # noqa: BLE001
        log.exception("task %s failed to resume", task_id)


def _task_or_404(task_id: str, user_id: str) -> Task:
    db = _session()
    try:
        task = db.get(Task, task_id)
        if task is None or task.user_id != user_id:
            raise HTTPException(status_code=404, detail="المهمة دي مش موجودة.")
        return task
    finally:
        db.close()


def _snapshot(task_id: str, user_id: str) -> dict[str, Any]:
    """One JSON-able view of the task: status, answer, steps, pending approval."""
    db = _session()
    try:
        task = db.get(Task, task_id)
        if task is None or task.user_id != user_id:
            return {"error": "not_found"}
        steps = db.scalars(
            select(TaskStep).where(TaskStep.task_id == task_id).order_by(TaskStep.idx)
        ).all()
        pending = db.scalar(
            select(Approval)
            .where(Approval.task_id == task_id, Approval.status == "pending")
            .order_by(Approval.created_at.desc())
        )
        return {
            "task_id": task.id,
            "goal": task.goal,
            "status": task.status,
            "result": task.result,
            "error": task.error,
            "steps_used": task.steps_used,
            "updated_at": task.updated_at,
            "steps": [
                {
                    "idx": step.idx,
                    "kind": step.kind,
                    "tool": step.tool,
                    "status": step.status,
                    "error": step.error,
                }
                for step in steps[-MAX_STEPS_IN_RESPONSE:]
            ],
            "approval": None
            if pending is None
            else {
                "id": pending.id,
                "action": pending.action,
                "summary": pending.summary,
                "expires_at": pending.expires_at,
            },
        }
    finally:
        db.close()


class TaskIn(BaseModel):
    goal: str
    conversation_id: str | None = None


@router.post("/tasks", status_code=202)
def create_task(
    payload: TaskIn,
    user: User = Depends(get_current_user),
    db: OrmSession = Depends(get_session),
):
    """Start a task and answer at once; the loop continues in the background.

    The goal is checked before the daily unit is spent: an empty or oversized
    request must not cost the user one of their tasks.
    """
    goal = (payload.goal or "").strip()
    if len(goal) < 3:
        raise HTTPException(status_code=400, detail="اكتب المهمة اللي عايزها الأول.")
    if len(goal) > MAX_GOAL_CHARS:
        raise HTTPException(status_code=400, detail="المهمة طويلة أوي. اختصرها شوية.")
    try:
        auth.spend_quota(db, user, "chat")
    except QuotaExceeded as exc:
        busy = "مشغولة" in str(exc)
        raise HTTPException(
            status_code=503 if busy else 429, detail=str(exc)
        ) from exc

    conversation_id = None
    if payload.conversation_id:
        # The task belongs to the thread it was asked in, so the card comes back
        # with that conversation after a reload.
        try:
            conversations.owned(db, payload.conversation_id, user.id)
            conversation_id = payload.conversation_id
        except HTTPException:
            conversation_id = None

    loop = _loop(user.id)
    db = _session()
    try:
        task = loop.create_task(db, user_id=user.id, goal=goal, conversation_id=conversation_id)
        if conversation_id:
            conversations.add_message(
                db, conversation_id, "task", goal, meta={"task_id": task.id}
            )
    finally:
        db.close()      # an open session here would keep a write transaction alive
    _submit(_run_task, user.id, task.id)
    return {
        "task_id": task.id,
        "conversation_id": conversation_id,
        "status": task.status,
        "stream": f"/api/tasks/{task.id}/events?token=<device-token>",
    }


@router.get("/tasks")
def list_tasks(limit: int = Query(20, ge=1, le=50), user: User = Depends(get_current_user)):
    db = _session()
    try:
        rows = db.scalars(
            select(Task)
            .where(Task.user_id == user.id)
            .order_by(Task.created_at.desc())
            .limit(limit)
        ).all()
        return {
            "tasks": [
                {
                    "task_id": row.id,
                    "goal": row.goal,
                    "status": row.status,
                    "created_at": row.created_at,
                    "result": row.result,
                    "error": row.error,
                }
                for row in rows
            ]
        }
    finally:
        db.close()


@router.get("/tasks/{task_id}")
def get_task(task_id: str, user: User = Depends(get_current_user)):
    _task_or_404(task_id, user.id)
    return _snapshot(task_id, user.id)


def _token_from_query(token: str | None, authorization: str | None) -> str | None:
    """EventSource cannot send headers, so the stream accepts the same token in
    the query string. Everything else uses the normal Authorization header."""
    if authorization and authorization.lower().startswith("bearer "):
        return authorization.split(" ", 1)[1].strip()
    return token


@router.get("/tasks/{task_id}/events")
async def task_events(
    task_id: str,
    request: Request,
    token: str | None = Query(None),
    authorization: str | None = Header(default=None),
):
    """Server-sent events: one snapshot whenever something changes."""
    raw = _token_from_query(token, authorization)
    if not raw:
        raise HTTPException(status_code=401, detail="الجلسة مش صالحة. سجّل الدخول تاني.")
    db = _session()
    try:
        user = auth.user_for_token(db, raw)
    finally:
        db.close()
    if user is None:
        raise HTTPException(status_code=401, detail="الجلسة مش صالحة. سجّل الدخول تاني.")
    _task_or_404(task_id, user.id)

    async def stream():
        last = ""
        deadline = asyncio.get_event_loop().time() + STREAM_SECONDS
        while asyncio.get_event_loop().time() < deadline:
            if await request.is_disconnected():
                return
            snapshot = _snapshot(task_id, user.id)
            payload = json.dumps(snapshot, ensure_ascii=False)
            if payload != last:
                yield f"data: {payload}\n\n"
                last = payload
            if snapshot.get("status") in FINAL_STATUSES or snapshot.get("status") == "waiting_approval":
                break
            await asyncio.sleep(1.5)
        yield "event: done\ndata: {}\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/approvals")
def list_approvals(user: User = Depends(get_current_user)):
    db = _session()
    try:
        approvals.expire_due(db)
        rows = db.scalars(
            select(Approval)
            .where(Approval.user_id == user.id, Approval.status == "pending")
            .order_by(Approval.created_at.desc())
        ).all()
        return {
            "approvals": [
                {
                    "id": row.id,
                    "task_id": row.task_id,
                    "action": row.action,
                    "summary": row.summary,
                    "payload": row.payload,
                    "created_at": row.created_at,
                    "expires_at": row.expires_at,
                }
                for row in rows
            ]
        }
    finally:
        db.close()


class ApprovalIn(BaseModel):
    decision: Literal["approve", "reject"]


@router.post("/approvals/{approval_id}")
def decide_approval(
    approval_id: str, payload: ApprovalIn, user: User = Depends(get_current_user)
):
    """Approve or reject one approval, then let its task continue."""
    db = _session()
    try:
        row = db.get(Approval, approval_id)
        if row is None or row.user_id != user.id:
            raise HTTPException(status_code=404, detail="الموافقة دي مش موجودة.")
        if row.status != "pending":
            raise HTTPException(status_code=409, detail="الموافقة دي اتقررت خلاص.")
        try:
            if payload.decision == "approve":
                approvals.approve(db, approval_id, user.id)
            else:
                approvals.reject(db, approval_id, user.id)
        except approvals.ApprovalStateError as exc:
            reason = APPROVAL_REASONS.get(exc.reason, "الموافقة اتغيرت، حدّث الصفحة وجرّب تاني.")
            raise HTTPException(status_code=409, detail=f"مش قادر أنفذ القرار: {reason}") from exc
        task_id = row.task_id
        status = row.status
    finally:
        db.close()

    if task_id:
        _submit(_resume_task, user.id, task_id)
    return {"ok": True, "status": status, "task_id": task_id}
