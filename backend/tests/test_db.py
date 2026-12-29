import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import itertools

import pytest
from sqlalchemy import delete, func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as OrmSession

from app import db as app_db
from app import models as m
from app.db import get_engine, init_db, new_id

NOW = 1_800_000_000_000  # beyond 32-bit range on purpose

TABLES = {
    "users", "sessions", "conversations", "messages", "tasks", "task_steps",
    "memories", "approvals", "audit_log", "usage_counters",
    # accounts + schedules + notifications + artifacts
    "invite_codes", "schedules", "push_subscriptions", "app_settings", "artifacts",
}
CASCADED = (
    m.Session, m.Conversation, m.Message, m.Task, m.TaskStep,
    m.Memory, m.Approval, m.UsageCounter, m.PushSubscription,
)


@pytest.fixture
def engine(tmp_path):
    engine = get_engine(f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    init_db(engine)

    yield engine
    engine.dispose()


def seed(engine):
    """Insert one row in every table, parents before children."""
    with OrmSession(engine) as s, s.begin():
        s.add(m.User(id="u1", email="a@example.com", created_at=NOW, updated_at=NOW))
        s.flush()
        s.add_all([
            m.Session(id="s1", user_id="u1", token_hash="h1", created_at=NOW,
                      last_seen_at=NOW, expires_at=NOW + 1000),
            m.Conversation(id="c1", user_id="u1", created_at=NOW, updated_at=NOW),
        ])
        s.flush()
        s.add(m.Message(id="m1", conversation_id="c1", role="user", content="hi",
                        meta_={"lang": "ar", "tags": ["a", "ب"]}, created_at=NOW))
        s.add(m.Task(id="t1", user_id="u1", conversation_id="c1", goal="g",
                     created_at=NOW, updated_at=NOW))
        s.flush()
        s.add(m.TaskStep(id="st1", task_id="t1", idx=0, kind="tool",
                         args={"q": "x", "n": [1, 2.5, True, None]},
                         result=[{"url": "https://example.com"}]))
        s.flush()
        s.add_all([
            m.Memory(id="mem1", user_id="u1", kind="fact", text_="t",
                     source_message_id="m1", created_at=NOW, updated_at=NOW),
            m.Approval(id="a1", user_id="u1", task_id="t1", step_id="st1",
                       action="send_message", summary="Send", payload={"to": "x"},
                       created_at=NOW),
            m.AuditLog(id="al1", user_id="u1", action="login",
                       detail=["ok", {"n": 1}], created_at=NOW),

            m.UsageCounter(id="uc1", user_id="u1", day="2026-12-28", kind="llm",
                           updated_at=NOW),
            m.PushSubscription(id="ps1", user_id="u1", endpoint="https://push.example/e1",
                               p256dh="k", auth="a", created_at=NOW),
            m.AppSetting(key="vapid_public_b64", value="x", updated_at=NOW),
        ])


def count(session, model):
    return session.scalar(select(func.count()).select_from(model))


def test_init_db_creates_tables_and_is_repeatable(engine):
    init_db(engine)
    assert set(inspect(engine).get_table_names()) == TABLES
    with engine.connect() as conn:
        names = set(conn.scalars(text("SELECT name FROM sqlite_master WHERE type='index'")))
    assert {"idx_tasks_open", "idx_tasks_lease", "idx_steps_idem", "idx_appr_idem"} <= names


def test_round_trip_all_tables(engine):
    seed(engine)
    with OrmSession(engine) as s:
        for model in (m.User, m.AuditLog, *CASCADED):
            assert count(s, model) == 1, model.__tablename__
        user = s.get(m.User, "u1")
        assert (user.locale, user.plan, user.status) == ("ar-EG", "free", "active")
        task = s.get(m.Task, "t1")
        assert (task.status, task.steps_used, task.llm_calls_used, task.version) == (
            "queued", 0, 0, 1)
        assert task.attempts == 0
        assert task.created_at == NOW
        assert s.get(m.Message, "m1").content_bytes == 0
        assert s.get(m.Memory, "mem1").confidence == 1.0
        assert s.get(m.TaskStep, "st1").status == "pending"
        assert s.get(m.Approval, "a1").status == "pending"

        assert s.get(m.UsageCounter, "uc1").count == 0


def test_duplicate_usage_counter_rejected(engine):
    seed(engine)
    with OrmSession(engine) as s:
        s.add(m.UsageCounter(id="uc2", user_id="u1", day="2026-12-28", kind="llm",
                             updated_at=NOW))
        with pytest.raises(IntegrityError):
            s.commit()


def test_deleting_user_cascades_but_keeps_audit_log(engine):
    seed(engine)
    with OrmSession(engine) as s, s.begin():
        s.execute(delete(m.User).where(m.User.id == "u1"))
    with OrmSession(engine) as s:
        for model in CASCADED:
            assert count(s, model) == 0, model.__tablename__
        assert s.get(m.AuditLog, "al1").user_id == "u1"


def add_step(engine, step_id, idx, key=None):
    with OrmSession(engine) as s, s.begin():
        s.add(m.TaskStep(id=step_id, task_id="t1", idx=idx, kind="tool",
                         idempotency_key=key))


def test_step_uniqueness(engine):
    seed(engine)  # st1 is idx 0 with a NULL key
    with pytest.raises(IntegrityError):
        add_step(engine, "dup_idx", 0)

    add_step(engine, "st2", 1)  # second NULL key is allowed
    add_step(engine, "st3", 2, "k")
    with pytest.raises(IntegrityError):
        add_step(engine, "st4", 3, "k")


def test_json_round_trip_and_null(engine):
    seed(engine)
    with OrmSession(engine) as s:
        assert s.get(m.Message, "m1").meta_ == {"lang": "ar", "tags": ["a", "ب"]}
        step = s.get(m.TaskStep, "st1")
        assert step.args == {"q": "x", "n": [1, 2.5, True, None]}
        assert step.result == [{"url": "https://example.com"}]
        assert s.get(m.Approval, "a1").payload == {"to": "x"}
        assert s.get(m.AuditLog, "al1").detail == ["ok", {"n": 1}]
    with OrmSession(engine) as s, s.begin():
        s.get(m.TaskStep, "st1").args = None
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT args IS NULL FROM task_steps WHERE id='st1'")) == 1


def test_new_id(monkeypatch):
    # IDs are ordered by millisecond only, so give each call its own.
    clock = itertools.count(NOW)
    monkeypatch.setattr(app_db, "utc_ms", lambda: next(clock))
    ids = [new_id("tsk") for _ in range(1000)]
    assert len(set(ids)) == 1000
    assert ids == sorted(ids)
    alphabet = set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")
    for value in ids:
        prefix, body = value.split("_")
        assert prefix == "tsk"

        assert len(body) == 26
        assert set(body) <= alphabet


def test_new_id_is_monotonic_without_clock_help():
    """IDs created back to back must sort in creation order, even in one ms."""
    ids = [new_id("msg") for _ in range(2000)]
    assert len(set(ids)) == 2000
    assert ids == sorted(ids)


def test_sqlite_path_never_imports_psycopg(tmp_path):
    """SQLite runs must work with no Postgres driver loaded."""
    import sys

    for name in [n for n in list(sys.modules) if n.split(".")[0] == "psycopg"]:
        del sys.modules[name]

    engine = get_engine(f"sqlite:///{(tmp_path / 'nopg.db').as_posix()}")
    init_db(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar() == 1

    assert [n for n in sys.modules if n.split(".")[0] == "psycopg"] == []


def test_config_exposes_database_url():
    """db.py reads settings.database_url; a missing field would break startup."""
    from app.config import settings

    assert hasattr(settings, "database_url")
    value = settings.database_url
    assert value == "" or value.startswith(("sqlite", "postgresql"))
