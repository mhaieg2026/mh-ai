"""مهام تصحى لوحدها: a task the user schedules, and the tick that starts it.

There is no paid scheduler here. Two things wake the app: the browser while it is
open (it calls /api/tick), and any outside caller that has the tick key — a free
GitHub Actions cron does that. A missed run is not lost: the next tick starts it
late rather than skipping it.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.orm import Session as OrmSession

from .auth import get_current_user, user_for_token
from .config import settings
from .db import get_engine, new_id, utc_ms
from .models import Schedule, User

log = logging.getLogger("mh_ai.schedules")

router = APIRouter(prefix="/api", tags=["schedules"])

MIN_MINUTES = 5
MAX_MINUTES = 60 * 24 * 30


def _optional_user(authorization: str | None = Header(default=None)) -> User | None:
    """The caller when a token is present, else None: the tick works both ways."""
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    db = _session()
    try:
        return user_for_token(db, authorization.split(" ", 1)[1].strip())
    finally:
        db.close()


def _session() -> OrmSession:
    return OrmSession(get_engine(), expire_on_commit=False)


class ScheduleIn(BaseModel):
    goal: str
    every_minutes: int | None = None      # repeat
    in_minutes: int | None = None         # one shot


@router.post("/schedules", status_code=201)
def create_schedule(
    payload: ScheduleIn, user: User = Depends(get_current_user)
):
    """A goal to run later, once or on a repeat."""
    goal = (payload.goal or "").strip()
    if len(goal) < 3:
        raise HTTPException(status_code=400, detail="اكتب المهمة اللي عايزها الأول.")
    every = payload.every_minutes
    once = payload.in_minutes
    if every is None and once is None:
        raise HTTPException(status_code=400, detail="حدّد بعد كام دقيقة، أو كل كام دقيقة.")
    minutes = every if every is not None else once
    if not isinstance(minutes, int) or minutes < MIN_MINUTES or minutes > MAX_MINUTES:
        raise HTTPException(
            status_code=400,
            detail=f"المدة تكون بين {MIN_MINUTES} دقيقة و{MAX_MINUTES // 1440} يوم.",
        )
    now = utc_ms()
    row = Schedule(
        id=new_id("sch"),
        user_id=user.id,
        goal=goal,
        every_minutes=every if every is not None else None,
        next_run_at=now + minutes * 60_000,
        enabled=True,
        created_at=now,
    )
    db = _session()
    try:
        db.add(row)
        db.commit()
        return _public(row)
    finally:
        db.close()


def _public(row: Schedule) -> dict:
    return {
        "id": row.id,
        "goal": row.goal,
        "every_minutes": row.every_minutes,
        "next_run_at": row.next_run_at,
        "last_run_at": row.last_run_at,
        "enabled": row.enabled,
    }


@router.get("/schedules")
def list_schedules(user: User = Depends(get_current_user)):
    db = _session()
    try:
        rows = db.execute(
            select(Schedule)
            .where(Schedule.user_id == user.id, Schedule.enabled.is_(True))
            .order_by(Schedule.next_run_at.asc())
            .limit(50)
        ).scalars().all()
        return {"schedules": [_public(r) for r in rows]}
    finally:
        db.close()


@router.delete("/schedules/{schedule_id}")
def cancel_schedule(schedule_id: str, user: User = Depends(get_current_user)):
    db = _session()
    try:
        row = db.get(Schedule, schedule_id)
        if row is None or row.user_id != user.id:
            raise HTTPException(status_code=404, detail="المهمة دي مش موجودة.")
        db.execute(update(Schedule).where(Schedule.id == row.id).values(enabled=False))
        db.commit()
        return {"ok": True, "canceled": row.id}
    finally:
        db.close()


def _run_due(user_id: str | None) -> list[str]:
    """Start every schedule that is due. Returns the task ids it started."""
    from . import tasks_api

    now = utc_ms()
    db = _session()
    started: list[tuple[str, str]] = []
    try:
        stmt = select(Schedule).where(Schedule.enabled.is_(True), Schedule.next_run_at <= now)
        if user_id:
            stmt = stmt.where(Schedule.user_id == user_id)
        due = db.execute(stmt.limit(5)).scalars().all()
        for row in due:
            try:
                loop = tasks_api._loop(row.user_id)
                task = loop.create_task(db, user_id=row.user_id, goal=row.goal)
                started.append((row.user_id, task.id))
            except Exception:
                log.exception("could not start schedule %s", row.id)
                continue
            values: dict = {"last_run_at": now}
            if row.every_minutes:
                values["next_run_at"] = now + row.every_minutes * 60_000
            else:
                values["enabled"] = False
            db.execute(update(Schedule).where(Schedule.id == row.id).values(**values))
            db.commit()
    finally:
        db.close()

    for owner, task_id in started:
        try:
            tasks_api._submit(tasks_api._run_task, owner, task_id)
        except Exception:
            log.exception("could not run task %s", task_id)
    return [task_id for _owner, task_id in started]


@router.post("/tick")
def tick(
    user: User | None = Depends(_optional_user),
    x_tick_key: str | None = Header(default=None),
):
    """Start whatever is due: this user's, or everyone's with the tick key.

    The browser calls this while it is open; a free outside cron calls it with
    the key so a task still runs when nobody has the app open. It also wakes the
    task worker, which is what picks up anything still queued after a restart.
    """
    from . import worker as task_worker

    key = getattr(settings, "tick_key", "") or ""
    if key and x_tick_key == key:
        started = _run_due(None)
        task_worker.wake()
        return {"ran": started, "scope": "all", "worker": "awake"}
    if user is None:
        raise HTTPException(status_code=401, detail="الجلسة مش صالحة. سجّل الدخول تاني.")
    started = _run_due(user.id)
    task_worker.wake()
    return {"ran": started, "scope": "me", "worker": "awake"}
