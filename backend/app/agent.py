"""The agent loop: Planner -> Tool -> Execute -> Verify.

Every step is kept in the database, so a crash never loses work and a restart
never silently resumes a task: `reap_stale_tasks` marks it failed and the user
decides whether to continue. No transaction stays open across a model or tool
call.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Callable, Protocol

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from . import approvals
from .db import new_id, utc_ms
from .models import Approval, Task, TaskStep
from .tools.registry import ToolRegistry, ToolResult

FINAL_STATUSES = frozenset({"done", "failed", "canceled"})
MAX_ATTEMPTS = 3  # one try plus two retries for the same (tool, args)
MAX_FAILED_VERIFIES = 3  # failed verifications across the whole task

_BOLD = re.compile(r"\*\*(.+?)\*\*", re.S)
_HEADING = re.compile(r"^#{1,6}\s*", re.M)
_FENCE = re.compile(r"```[A-Za-z0-9_+-]*\n?")


def plain_text(text: str) -> str:
    """The answer as the user reads it: no JSON envelope, no markdown marks."""
    out = (text or "").strip()
    if out.startswith("{") and out.endswith("}"):
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        if isinstance(data, dict):
            for key in ("answer", "text", "result", "message"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    out = value.strip()
                    break
    out = _FENCE.sub("", out)
    out = _BOLD.sub(r"\1", out)
    out = _HEADING.sub("", out)
    out = out.replace("`", "")
    return out.strip()


DEFAULT_SYSTEM = (
    "إنت وكيل شخصي بيشتغل لصاحب الحساب. خطّط قبل أي أداة، ونفّذ خطوة واحدة في المرة، "
    "وتحقّق من النتيجة قبل ما تكمّل. لو الأداة رجعت نتيجة من غير مصدر، اعتبرها فاشلة. "
    "الإجراءات الحسّاسة (إرسال/حذف/شراء/نشر) محمية بموافقة المستخدم: النظام بيعرض عليه "
    "موافقة فيها تفاصيل الإجراء قبل التنفيذ. فلو المستخدم طلب حاجة زي «ابعت رسالة»، "
    "نادي أداة الإرسال على طول — متسألوش في الكلام وتستنى رد، لأن الموافقة نفسها هي السؤال. "
    "ردّ بالعامية المصرية وباختصار."
)


@dataclass
class ModelReply:
    """One decision from the model: either a tool call or a final answer."""

    text: str | None = None
    tool_name: str | None = None
    tool_args: dict | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    provider: str | None = None
    model: str | None = None


class ModelClient(Protocol):
    """The only seam to the LLM. app.ai implements it; tests fake it."""

    def decide(
        self, *, system: str, messages: list[dict], tools: list[dict], timeout_s: float
    ) -> ModelReply: ...


def reap_stale_tasks(db: Session, now: int | None = None, *, requeue_attempts: int = 0) -> int:
    """Deal with tasks whose worker died.

    With `requeue_attempts` left at 0 a stale task fails and the user decides
    whether to continue. With a positive number a task that still has attempts
    left goes back into the queue instead: it resumes from the steps already
    written down, which is what makes closing the page (or a restart) harmless.
    Returns how many rows were touched.
    """
    stamp = utc_ms() if now is None else now
    stale = (
        Task.status.in_(("planning", "running")),
        Task.lease_expires_at.is_not(None),
        Task.lease_expires_at < stamp,
    )
    touched = 0
    if requeue_attempts > 0:
        again = db.execute(
            update(Task)
            .where(*stale, Task.attempts < requeue_attempts)
            .values(
                status="queued",
                queued_at=stamp,
                lease_owner=None,
                lease_expires_at=None,
                updated_at=stamp,
                version=Task.version + 1,
            )
        )
        touched += int(again.rowcount or 0)
    result = db.execute(
        update(Task)
        .where(*stale)
        .values(
            status="failed",
            error="المهمة اتقطعت لأن السيرفر وقع. اضغط «كمّل» عشان نكمل من آخر خطوة.",
            finished_at=stamp,
            updated_at=stamp,
            lease_owner=None,
            lease_expires_at=None,
        )
    )
    db.commit()
    # A pending approval whose window passed can never be executed; mark it so
    # the user is not offered a button that cannot work.
    approvals.expire_due(db, now=stamp)
    return touched + int(result.rowcount or 0)


class AgentLoop:
    """Runs one task at a time, driven by an injected model and tool registry."""

    def __init__(
        self,
        model: ModelClient,
        registry: ToolRegistry,
        session_factory: Callable[[], Session],
        *,
        system_prompt: str = DEFAULT_SYSTEM,
        max_steps: int = 8,
        max_llm_calls: int = 12,
        deadline_s: float = 120.0,
        max_output_bytes: int = 20000,
        max_observation_chars: int = 1500,
        lease_ms: int = 60_000,
        owner: str | None = None,
        now: Callable[[], int] = utc_ms,
    ) -> None:
        self.model = model
        self.registry = registry
        self.session_factory = session_factory
        self.system_prompt = system_prompt
        self.max_steps = max_steps
        self.max_llm_calls = max_llm_calls
        self.deadline_s = deadline_s
        self.max_output_bytes = max_output_bytes
        self.max_observation_chars = max_observation_chars
        self.lease_ms = lease_ms
        self.owner = owner or f"worker-{new_id('w')[-8:]}"
        self.now = now

    # ------------------------------------------------------------------ setup
    def create_task(
        self, db: Session, *, user_id: str, goal: str, conversation_id: str | None = None
    ) -> Task:
        stamp = self.now()
        task = Task(
            id=new_id("tsk"),
            user_id=user_id,
            conversation_id=conversation_id,
            goal=goal,
            title=goal[:80],
            status="queued",
            steps_used=0,
            llm_calls_used=0,
            version=1,
            attempts=0,
            queued_at=stamp,
            created_at=stamp,
            updated_at=stamp,
        )
        db.add(task)
        db.commit()
        return task

    # -------------------------------------------------------------- public API
    def run(self, task_id: str) -> Task:
        """Advance a task from its persisted state. Never raises."""
        task = self._load(task_id)
        if task.status in FINAL_STATUSES:
            return task
        if not self._take_lease(task):
            return self._load(task_id)
        self._set_status(task_id, "running")
        try:
            return self._loop(task_id)
        except Exception:  # noqa: BLE001 - a failed task must not crash the caller
            return self._fail(task_id, "حصل خطأ غير متوقع وأنا بنفّذ المهمة. جرّب تاني.")

    def resume_after_approval(self, task_id: str) -> Task:
        """Continue a task whose sensitive step was approved. Safe to call twice."""
        task = self._load(task_id)
        if task.status != "waiting_approval":
            return task

        db = self.session_factory()
        try:
            approved = db.scalar(
                select(Approval)
                .where(Approval.task_id == task_id, Approval.status == "approved")
                .order_by(Approval.created_at.desc())
            )
            rejected = db.scalar(
                select(Approval)
                .where(Approval.task_id == task_id, Approval.status == "rejected")
                .order_by(Approval.created_at.desc())
            )
            approval_id = approved.id if approved else None
            step_id = approved.step_id if approved else None
            step = db.get(TaskStep, step_id) if step_id else None
            tool = step.tool if step is not None else None
            args = dict(step.args or {}) if step is not None else {}
            args_hash = step.args_hash if step is not None else None
        finally:
            db.close()

        if approved is None and rejected is not None:
            return self._fail(task_id, "انت رفضت الإجراء، فالمهمة اتوقفت.")
        if approval_id is None or step_id is None:
            return task

        db = self.session_factory()
        try:
            approvals.consume(db, approval_id, step_id=step_id, args_hash=args_hash or "", now=self.now())
        except approvals.ApprovalStateError:
            return self._load(task_id)  # already consumed: never execute twice
        finally:
            db.close()

        if not self._take_lease(self._load(task_id)):
            return self._load(task_id)
        current = self._load(task_id)
        if current.status in FINAL_STATUSES:
            return current
        self._set_status(task_id, "running")
        result = self._execute_step(task_id, step_id, tool or "", args, args_hash or "")
        if result.status == "unknown":
            return self._fail(
                task_id,
                "مش متأكد إذا الإجراء اتنفذ ولا لأ، فمش هكرره. راجعه بنفسك قبل أي محاولة تانية.",
            )
        return self._loop(task_id)

    # ----------------------------------------------------------------- internals
    def _loop(self, task_id: str) -> Task:
        deadline = self.now() + int(self.deadline_s * 1000)

        while True:
            task = self._load(task_id)
            if task.status in FINAL_STATUSES:
                return task
            if task.steps_used >= self.max_steps:
                return self._fail(
                    task_id,
                    f"وصلنا لحد {self.max_steps} خطوات والمهمة لسه ما خلصتش. قسّمها لخطوات أوضح.",
                )
            if self.now() >= deadline:
                return self._fail(task_id, "المهمة خدت وقت أطول من المسموح، فوقفتها.")

            remaining = max(1.0, (deadline - self.now()) / 1000.0)
            if not self._renew_lease(task_id):
                return self._fail(task_id, "المهمة اتسحبت من عامل تاني، فوقفتها.")
            if not self._reserve_llm_call(task_id):
                return self._fail(
                    task_id,
                    f"المهمة استهلكت حد نداءات الموديل ({self.max_llm_calls}). جرّب تاني بعد شوية.",
                )

            reply = self.model.decide(
                system=self.system_prompt,
                messages=self._messages(task_id),
                tools=self.registry.schemas(),
                timeout_s=remaining,
            )

            if reply.tool_name:
                outcome = self._handle_tool_call(task_id, reply, deadline)
                if outcome is not None:
                    return outcome
                continue

            answer = (reply.text or "خلصت.").strip()
            self._add_step(task_id, kind="answer", result={"text": answer}, status="ok")
            return self._finish(task_id, answer)

    def _handle_tool_call(self, task_id: str, reply: ModelReply, deadline: int) -> Task | None:
        """Run one tool call. Returns a Task when the task must stop, else None."""
        name = reply.tool_name or ""
        args = dict(reply.tool_args or {})
        args_hash = approvals.canonical_args_hash(args)
        spec = self.registry.get(name)

        if self._attempts(task_id, name, args_hash) >= MAX_ATTEMPTS:
            return self._fail(task_id, f"الوكيل بيكرر نفس الخطوة «{name}» من غير نتيجة، فوقفته.")

        if spec is not None and not spec.available:
            return self._fail(
                task_id,
                f"«{name}» مش متاحة دلوقتي، فمش هطلب منك توافق على حاجة مش هتتنفذ.",
            )

        step_id = self._add_step(task_id, kind="tool", tool=name, args=args, args_hash=args_hash)

        if spec is not None and spec.sensitive:
            task = self._load(task_id)
            db = self.session_factory()
            try:
                approvals.create(
                    db,
                    user_id=task.user_id,
                    task_id=task_id,
                    step_id=step_id,
                    action=name,
                    summary=approvals.summary_for(name, args),
                    payload=args,
                    idempotency_key=f"{task_id}:{step_id}",
                    now=self.now(),
                )
            finally:
                db.close()
            self._set_status(task_id, "waiting_approval")
            self._release_lease(task_id)
            return self._load(task_id)

        self._execute_step(task_id, step_id, name, args, args_hash, deadline=deadline)
        refreshed = self._load(task_id)
        if refreshed.status in FINAL_STATUSES:
            return refreshed
        return None

    def _execute_step(
        self,
        task_id: str,
        step_id: str,
        name: str,
        args: dict,
        args_hash: str,
        *,
        deadline: int | None = None,
    ) -> ToolResult:
        spec = self.registry.get(name)
        budget = None if deadline is None else max(1.0, (deadline - self.now()) / 1000.0)
        result = self.registry.execute(name, args, timeout_s=budget)
        verified = result.ok and (spec.verify(result) if spec is not None and spec.verify else True)
        self._finish_step(step_id, result, verified=verified)

        if verified:
            return result
        if result.status == "fatal":
            # A tool that cannot run in this context (read_file with no file in a
            # background task, for one) is information, not the end of the task:
            # the agent is told and picks another tool. It only stops when the
            # same call or the failures across the task pile up.
            if spec is None or (
                self._attempts(task_id, name, args_hash) >= MAX_ATTEMPTS
                or self._failed_verifies(task_id) >= MAX_FAILED_VERIFIES
            ):
                self._fail(task_id, f"الأداة «{name}» مش متاحة: {result.error or 'سبب غير معروف'}")
            return result
        if self._attempts(task_id, name, args_hash) >= MAX_ATTEMPTS:
            self._fail(
                task_id,
                f"«{name}» فشلت {MAX_ATTEMPTS} مرات من غير نتيجة تتحقق، فوقفت المهمة.",
            )
        elif self._failed_verifies(task_id) >= MAX_FAILED_VERIFIES:
            self._fail(task_id, "التحقق فشل في كذا خطوة، فوقفت المهمة بدل ما تلف في مكانها.")
        return result

    # -------------------------------------------------------------- persistence
    def _load(self, task_id: str) -> Task:
        db = self.session_factory()
        try:
            task = db.get(Task, task_id)
            if task is None:
                raise KeyError(task_id)
            db.refresh(task)
            return task
        finally:
            db.close()

    def _take_lease(self, task: Task) -> bool:
        stamp = self.now()
        if task.lease_owner == self.owner and (task.lease_expires_at or 0) > stamp:
            return True
        db = self.session_factory()
        try:
            result = db.execute(
                update(Task)
                .where(
                    Task.id == task.id,
                    Task.status.not_in(FINAL_STATUSES),
                    or_(Task.lease_owner.is_(None), Task.lease_expires_at < stamp),
                )
                .values(
                    lease_owner=self.owner,
                    lease_expires_at=stamp + self.lease_ms,
                    version=Task.version + 1,
                    updated_at=stamp,
                )
            )
            db.commit()
            return result.rowcount == 1
        finally:
            db.close()

    def _renew_lease(self, task_id: str) -> bool:
        """Extend our own lease. Returns False if another worker owns the task."""
        stamp = self.now()
        db = self.session_factory()
        try:
            result = db.execute(
                update(Task)
                .where(
                    Task.id == task_id,
                    Task.lease_owner == self.owner,
                    Task.status.not_in(FINAL_STATUSES),
                )
                .values(lease_expires_at=stamp + self.lease_ms, updated_at=stamp)
            )
            db.commit()
            return result.rowcount == 1
        finally:
            db.close()

    def _release_lease(self, task_id: str) -> None:
        db = self.session_factory()
        try:
            db.execute(
                update(Task)
                .where(Task.id == task_id)
                .values(lease_owner=None, lease_expires_at=None, updated_at=self.now())
            )
            db.commit()
        finally:
            db.close()

    def _reserve_llm_call(self, task_id: str) -> bool:
        db = self.session_factory()
        try:
            result = db.execute(
                update(Task)
                .where(Task.id == task_id, Task.llm_calls_used < self.max_llm_calls)
                .values(llm_calls_used=Task.llm_calls_used + 1, updated_at=self.now())
            )
            db.commit()
            return result.rowcount == 1
        finally:
            db.close()

    def _set_status(self, task_id: str, status: str) -> None:
        db = self.session_factory()
        try:
            db.execute(
                update(Task)
                .where(Task.id == task_id, Task.status.not_in(FINAL_STATUSES))
                .values(status=status, updated_at=self.now(), version=Task.version + 1)
            )
            db.commit()
        finally:
            db.close()

    def _finish(self, task_id: str, answer: str) -> Task:
        answer = plain_text(answer) or "خلصت."
        db = self.session_factory()
        try:
            db.execute(
                update(Task)
                .where(Task.id == task_id)
                .values(
                    status="done",
                    result=answer,
                    error=None,
                    finished_at=self.now(),
                    updated_at=self.now(),
                    lease_owner=None,
                    lease_expires_at=None,
                    version=Task.version + 1,
                )
            )
            db.commit()
        finally:
            db.close()
        return self._load(task_id)

    def _fail(self, task_id: str, reason: str) -> Task:
        db = self.session_factory()
        try:
            db.execute(
                update(Task)
                .where(Task.id == task_id, Task.status.not_in(FINAL_STATUSES))
                .values(
                    status="failed",
                    error=reason,
                    finished_at=self.now(),
                    updated_at=self.now(),
                    lease_owner=None,
                    lease_expires_at=None,
                    version=Task.version + 1,
                )
            )
            db.commit()
        finally:
            db.close()
        return self._load(task_id)

    def _add_step(
        self,
        task_id: str,
        *,
        kind: str,
        tool: str | None = None,
        args: dict | None = None,
        args_hash: str | None = None,
        result: dict | None = None,
        status: str = "pending",
    ) -> str:
        db = self.session_factory()
        try:
            task = db.get(Task, task_id)
            assert task is not None
            idx = int(task.steps_used)
            step = TaskStep(
                id=new_id("stp"),
                task_id=task_id,
                idx=idx,
                kind=kind,
                tool=tool,
                args=args,
                args_hash=args_hash,
                result=result,
                status=status,
                idempotency_key=f"{task_id}:{idx}",
                started_at=self.now() if status == "pending" else None,
                finished_at=self.now() if status != "pending" else None,
            )
            db.add(step)
            db.execute(
                update(Task)
                .where(Task.id == task_id)
                .values(steps_used=Task.steps_used + 1, updated_at=self.now())
            )
            db.commit()
            return step.id
        finally:
            db.close()

    def _finish_step(self, step_id: str, result: ToolResult, *, verified: bool) -> None:
        payload = result.to_dict()
        size = len(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8", "replace"))
        if size > self.max_output_bytes:
            payload = {
                "status": result.status,
                "truncated": True,
                "bytes": size,
                "error": (result.error or "")[:500] or None,
            }
        db = self.session_factory()
        try:
            db.execute(
                update(TaskStep)
                .where(TaskStep.id == step_id)
                .values(
                    # "unknown" is its own state: the action may or may not have
                    # happened, so it is recorded as such and never retried.
                    status="ok" if verified else ("unknown" if result.status == "unknown" else "error"),
                    result=payload,
                    error=None if verified else (result.error or "النتيجة مش متحققة"),
                    finished_at=self.now(),
                )
            )
            db.commit()
        finally:
            db.close()

    # ------------------------------------------------------------------ context
    def _attempts(self, task_id: str, tool: str, args_hash: str) -> int:
        db = self.session_factory()
        try:
            rows = db.scalars(
                select(TaskStep).where(
                    TaskStep.task_id == task_id,
                    TaskStep.kind == "tool",
                    TaskStep.tool == tool,
                    TaskStep.args_hash == args_hash,
                )
            ).all()
            return len(rows)
        finally:
            db.close()

    def _failed_verifies(self, task_id: str) -> int:
        db = self.session_factory()
        try:
            rows = db.scalars(
                select(TaskStep).where(
                    TaskStep.task_id == task_id,
                    TaskStep.kind == "tool",
                    TaskStep.status == "error",
                )
            ).all()
            return len(rows)
        finally:
            db.close()

    def _messages(self, task_id: str) -> list[dict]:
        db = self.session_factory()
        try:
            task = db.get(Task, task_id)
            assert task is not None
            steps = db.scalars(
                select(TaskStep).where(TaskStep.task_id == task_id).order_by(TaskStep.idx)
            ).all()
            messages: list[dict] = [{"role": "user", "content": task.goal}]
            for step in steps:
                if step.kind == "answer":
                    continue
                line = {
                    "idx": step.idx,
                    "kind": step.kind,
                    "tool": step.tool,
                    "status": step.status,
                    "error": step.error,
                    "result": step.result,
                }
                rendered = json.dumps(line, ensure_ascii=False, default=str)
                messages.append(
                    {
                        "role": "user",
                        "content": "نتيجة الخطوة: " + rendered[: self.max_observation_chars],
                    }
                )
            return messages
        finally:
            db.close()
