"""Device signup, bearer sessions and daily quotas — no network, no keys."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from app import auth
from app.db import get_engine, get_session, init_db, utc_ms
from app.models import Session as SessionRow


@pytest.fixture
def client(tmp_path):
    engine = get_engine(f"sqlite:///{(tmp_path / 'auth.db').as_posix()}")
    init_db(engine)

    def override():
        session = OrmSession(engine, expire_on_commit=False)
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    app = FastAPI()
    app.include_router(auth.router)
    app.dependency_overrides[get_session] = override
    with TestClient(app) as c:
        c.engine = engine
        yield c
    engine.dispose()


def signup(client) -> str:
    r = client.post("/api/auth/device", json={"device": "pytest"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_device_signup_creates_user_and_session(client):
    token = signup(client)
    assert len(token) > 40
    body = client.get("/api/me", headers=bearer(token)).json()
    assert body["user"]["plan"] == "free"
    assert body["user"]["locale"] == "ar-EG"
    assert body["user"]["id"].startswith("usr_")


def test_token_is_never_stored_in_plain_text(client):
    token = signup(client)
    with OrmSession(client.engine) as s:
        rows = s.execute(select(SessionRow)).scalars().all()
    assert len(rows) == 1
    assert rows[0].token_hash != token
    assert rows[0].token_hash == auth.hash_token(token)
    assert token not in rows[0].token_hash


def test_me_without_token_is_401(client):
    assert client.get("/api/me").status_code == 401


def test_me_with_garbage_token_is_401(client):
    assert client.get("/api/me", headers=bearer("not-a-real-token")).status_code == 401


def test_expired_session_is_401(client):
    token = signup(client)
    with OrmSession(client.engine) as s, s.begin():
        row = s.execute(select(SessionRow)).scalar_one()
        row.expires_at = utc_ms() - 1
    assert client.get("/api/me", headers=bearer(token)).status_code == 401


def test_revoked_session_is_401(client):
    token = signup(client)
    with OrmSession(client.engine) as s, s.begin():
        s.execute(select(SessionRow)).scalar_one().revoked_at = utc_ms()
    assert client.get("/api/me", headers=bearer(token)).status_code == 401


def test_logout_revokes_the_token(client):
    token = signup(client)
    assert client.post("/api/auth/logout", headers=bearer(token)).json() == {"ok": True}
    assert client.get("/api/me", headers=bearer(token)).status_code == 401
    # idempotent: a second logout is not an error
    assert client.post("/api/auth/logout", headers=bearer(token)).status_code == 200


def test_quota_blocks_at_the_limit_and_reports_retry_after(client):
    token = signup(client)
    app = FastAPI()
    app.include_router(auth.router)

    @app.get("/api/_probe_tts")
    def probe(user=Depends(auth.require_quota("tts"))):
        return {"ok": True, "user": user.id}

    app.dependency_overrides = client.app.dependency_overrides
    with TestClient(app) as probe_client:
        for _ in range(auth.FREE_LIMITS["tts"]):
            assert probe_client.get("/api/_probe_tts", headers=bearer(token)).status_code == 200
        r = probe_client.get("/api/_probe_tts", headers=bearer(token))
        assert r.status_code == 429
        assert int(r.headers["Retry-After"]) > 0
        detail = r.json()["detail"]
        assert "الصوت" in detail and "tts" not in detail


def test_usage_counter_is_per_user_per_day(client):
    token_a, token_b = signup(client), signup(client)
    with OrmSession(client.engine) as s:
        user_a = s.execute(select(SessionRow)).scalars().first().user_id
        assert auth.quota_used(s, user_a, "chat") == 0
        assert auth.touch_usage(s, user_a, "chat") == 1
        assert auth.touch_usage(s, user_a, "chat", 2) == 3
        assert auth.quota_used(s, user_a, "chat") == 3
        s.rollback()
    assert token_a != token_b


def test_global_limit_returns_503_busy(client, monkeypatch):
    """The shared free tier is protected across users, not just per user."""
    token = signup(client)
    monkeypatch.setitem(auth.GLOBAL_LIMITS, "image", 2)

    app = FastAPI()
    app.include_router(auth.router)

    @app.get("/api/_probe_image")
    def probe(user=Depends(auth.require_quota("image"))):
        return {"ok": True}

    app.dependency_overrides = client.app.dependency_overrides
    with TestClient(app) as probe_client:
        assert probe_client.get("/api/_probe_image", headers=bearer(token)).status_code == 200
        assert probe_client.get("/api/_probe_image", headers=bearer(token)).status_code == 200
        r = probe_client.get("/api/_probe_image", headers=bearer(token))
        assert r.status_code == 503
        assert r.headers["Retry-After"] == "300"


def test_the_ceiling_holds_on_the_counter_itself(client):
    """A unit is refused at the ceiling, and the counter never passes it."""
    from app.models import User

    token = signup(client)
    db = OrmSession(client.engine)
    try:
        user_id = db.execute(select(SessionRow)).scalars().first().user_id
        user = db.get(User, user_id)
        limit = auth.FREE_LIMITS["tts"]
        for _ in range(limit):
            auth.spend_quota(db, user, "tts")
        assert auth.quota_used(db, user_id, "tts") == limit
        with pytest.raises(auth.QuotaExceeded):
            auth.spend_quota(db, user, "tts")
        assert auth.quota_used(db, user_id, "tts") == limit
    finally:
        db.close()
