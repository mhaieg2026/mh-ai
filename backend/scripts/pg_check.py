"""Run the agent loop against a real Postgres, on a throwaway database.

The unit tests use SQLite so they stay fast and leave production alone. This
script is the other half of the proof: it creates a separate database inside the
same Neon project, runs the schema and a full task through the real registry,
exercises the approval gate, and then drops the database.

Run it where DATABASE_URL is set (the Render shell is the easy place):

    cd backend
    python scripts/pg_check.py

Nothing here touches the app's own database: the throwaway database name is
generated, and it is dropped in a finally block even when a check fails.
"""

from __future__ import annotations

import os
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _admin_and_test_urls():
    from sqlalchemy.engine import make_url

    raw = os.environ.get("DATABASE_URL", "")
    if not raw.startswith("postgresql"):
        raise SystemExit("DATABASE_URL is not a postgres URL; refusing to run")
    url = make_url(raw)
    name = f"mh_ai_check_{int(time.time())}"
    return url, name, url.set(database=name)


def _create_database(url, name: str) -> None:
    from sqlalchemy import create_engine, text

    # Any database in the same cluster can create another one, so the app's own
    # database is used as the admin connection instead of guessing a name.
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    admin.dispose()


def _drop_database(url, name: str) -> str:
    from sqlalchemy import create_engine, text

    # Any database in the same cluster can create another one, so the app's own
    # database is used as the admin connection instead of guessing a name.
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        return "dropped"
    except Exception as exc:  # noqa: BLE001 - report, never hide
        return f"drop failed: {exc.__class__.__name__}"
    finally:
        admin.dispose()


def main() -> int:
    url, name, test_url = _admin_and_test_urls()
    print(f"creating throwaway database {name}")
    _create_database(url, name)
    os.environ["DATABASE_URL"] = test_url.render_as_string(hide_password=False)

    results: list[tuple[str, bool, str]] = []
    try:
        from sqlalchemy import select
        from sqlalchemy.orm import Session as OrmSession

        from app import approvals
        from app.agent import AgentLoop, ModelReply
        from app.db import get_engine, init_db
        from app.models import Approval, Task, TaskStep, User
        from app.tools.registry import register_default_tools
        from app.tools.registry import ToolRegistry

        engine = get_engine()
        print("engine:", engine.url.get_backend_name())
        init_db(engine)
        results.append(("schema created on postgres", True, ""))

        def session_factory():
            return OrmSession(engine, expire_on_commit=False)

        db = session_factory()
        db.add(User(id="usr_pgcheck", created_at=0, updated_at=0))
        db.commit()
        db.close()

        class FakeModel:
            def __init__(self) -> None:
                self.turns = 0

            def decide(self, *, system, messages, tools, timeout_s):
                self.turns += 1
                if self.turns == 1:
                    return ModelReply(tool_name="now", tool_args={})
                return ModelReply(text="النهاردة 29 ديسمبر 2026.")

        registry = ToolRegistry()
        register_default_tools(registry)
        loop = AgentLoop(FakeModel(), registry, session_factory, deadline_s=30)
        task = loop.create_task(session_factory(), user_id="usr_pgcheck", goal="هات التاريخ")
        done = loop.run(task.id)

        db = session_factory()
        steps = db.scalars(
            select(TaskStep).where(TaskStep.task_id == task.id).order_by(TaskStep.idx)
        ).all()
        step_kinds = [s.kind for s in steps]
        db.close()
        results.append(("task finished", done.status == "done", f"status={done.status}"))
        results.append(("tool step ran", step_kinds == ["tool", "answer"], str(step_kinds)))
        results.append(("tool step verified", steps[0].status == "ok", steps[0].status))

        # The approval gate: create -> approve -> consume once, then refuse a replay.
        # Postgres enforces the foreign key from approvals to task_steps, so the
        # step has to be a real row (SQLite in the unit tests let that slide).
        from app.db import new_id

        payload = {"channel": "whatsapp", "to": "x", "body": "y"}
        args_hash = approvals.canonical_args_hash(payload)
        db = session_factory()
        step = TaskStep(
            id=new_id("stp"),
            task_id=task.id,
            idx=99,
            kind="tool",
            tool="send_message",
            args=payload,
            args_hash=args_hash,
            status="pending",
            idempotency_key=f"{task.id}:99",
            started_at=0,
        )
        db.add(step)
        db.commit()
        approval = approvals.create(
            db,
            user_id="usr_pgcheck",
            task_id=task.id,
            step_id=step.id,
            action="send_message",
            summary="هبعت رسالة واتساب",
            payload=payload,
            idempotency_key=f"{task.id}:{step.id}",
        )
        approvals.approve(db, approval.id, "usr_pgcheck")
        approvals.consume(db, approval.id, step_id=step.id, args_hash=args_hash)
        replay_blocked = False
        try:
            approvals.consume(db, approval.id, step_id=step.id, args_hash=args_hash)
        except approvals.ApprovalStateError:
            replay_blocked = True
        row = db.get(Approval, approval.id)
        db.refresh(row)      # consume() used a bulk update, so the object is stale
        db.close()
        results.append(("approval consumed once", replay_blocked, "replay refused"))
        results.append(("approval row kept", row is not None and row.consumed_at is not None, ""))
    except Exception:  # noqa: BLE001 - print the trace, still clean up
        traceback.print_exc()
        results.append(("checks ran", False, "exception above"))
    finally:
        os.environ.pop("DATABASE_URL", None)
        cleanup = _drop_database(url, name)

    print("\n--- results ---")
    failed = 0
    for label, passed, detail in results:
        print(f"[{'PASS' if passed else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))
        failed += 0 if passed else 1
    print(f"cleanup: {cleanup}")
    print("ALL PASS" if failed == 0 else f"{failed} FAILED")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
