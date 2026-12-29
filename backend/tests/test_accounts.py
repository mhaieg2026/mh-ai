"""Accounts: invite-only signup, password sign-in, and the admin's panel."""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.main import app  # noqa: E402

client = TestClient(app)


@pytest.fixture(scope="module")
def admin():
    """The first email account bootstraps the admin; every later one needs a code."""
    r = client.post(
        "/api/auth/signup",
        json={"email": "boss@mh.test", "password": "supersecret1", "name": "محمد"},
    )
    assert r.status_code == 200, r.text
    return r.json()


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def make_code(admin, days=14):
    r = client.post("/api/admin/invites", json={"days": days}, headers=auth(admin["token"]))
    assert r.status_code == 201, r.text
    return r.json()["code"]


def test_the_first_account_is_the_admin(admin):
    assert admin["role"] == "admin"
    assert admin["user"]["email"] == "boss@mh.test"


def test_signup_without_a_code_is_refused_once_an_admin_exists(admin):
    r = client.post(
        "/api/auth/signup", json={"email": "walkin@mh.test", "password": "supersecret1"}
    )
    assert r.status_code == 400
    assert "كود" in r.json()["detail"]


def test_a_valid_code_creates_a_normal_account(admin):
    code = make_code(admin)
    r = client.post(
        "/api/auth/signup",
        json={"email": "friend@mh.test", "password": "supersecret1", "code": code},
    )
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "user"

    # One code, one account.
    again = client.post(
        "/api/auth/signup",
        json={"email": "second@mh.test", "password": "supersecret1", "code": code},
    )
    assert again.status_code == 400
    assert "اتستخدم" in again.json()["detail"]


def test_a_bad_or_expired_code_is_refused(admin):
    bad = client.post(
        "/api/auth/signup",
        json={"email": "nobody@mh.test", "password": "supersecret1", "code": "MH-NOTREAL"},
    )
    assert bad.status_code == 400

    short = make_code(admin, days=1)
    # Push the code's expiry into the past the way time would.
    from sqlalchemy import update

    from app.db import get_engine
    from app.models import InviteCode
    from sqlalchemy.orm import Session as OrmSession

    db = OrmSession(get_engine())
    try:
        db.execute(update(InviteCode).where(InviteCode.code == short).values(expires_at=1))
        db.commit()
    finally:
        db.close()

    expired = client.post(
        "/api/auth/signup",
        json={"email": "late@mh.test", "password": "supersecret1", "code": short},
    )
    assert expired.status_code == 400
    assert "انتهت" in expired.json()["detail"]


def test_login_checks_the_password(admin):
    code = make_code(admin)
    client.post(
        "/api/auth/signup",
        json={"email": "login@mh.test", "password": "supersecret1", "code": code},
    )
    ok = client.post(
        "/api/auth/login", json={"email": "LOGIN@mh.test", "password": "supersecret1"}
    )
    assert ok.status_code == 200
    wrong = client.post("/api/auth/login", json={"email": "login@mh.test", "password": "nope"})
    assert wrong.status_code == 401
    assert "غلط" in wrong.json()["detail"]


def test_blocking_takes_effect_at_once(admin):
    code = make_code(admin)
    created = client.post(
        "/api/auth/signup",
        json={"email": "blocked@mh.test", "password": "supersecret1", "code": code},
    ).json()

    listed = client.get("/api/admin/users", headers=auth(admin["token"])).json()["users"]
    target = next(u for u in listed if u["email"] == "blocked@mh.test")
    assert target["messages"] == 0

    blocked = client.patch(
        f"/api/admin/users/{target['id']}", json={"status": "blocked"}, headers=auth(admin["token"])
    )
    assert blocked.status_code == 200
    assert blocked.json()["status"] == "blocked"

    # The session they already had stops working, and signing in is refused.
    assert client.get("/api/conversations", headers=auth(created["token"])).status_code == 401
    relog = client.post(
        "/api/auth/login", json={"email": "blocked@mh.test", "password": "supersecret1"}
    )
    assert relog.status_code == 403


def test_the_admin_can_reset_a_password_and_the_old_session_dies(admin):
    code = make_code(admin)
    created = client.post(
        "/api/auth/signup",
        json={"email": "reset@mh.test", "password": "supersecret1", "code": code},
    ).json()
    listed = client.get("/api/admin/users", headers=auth(admin["token"])).json()["users"]
    target = next(u for u in listed if u["email"] == "reset@mh.test")

    r = client.post(
        f"/api/admin/users/{target['id']}/password",
        json={"password": "brandnew123"},
        headers=auth(admin["token"]),
    )
    assert r.status_code == 200
    assert client.get("/api/conversations", headers=auth(created["token"])).status_code == 401

    assert (
        client.post(
            "/api/auth/login", json={"email": "reset@mh.test", "password": "brandnew123"}
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/auth/login", json={"email": "reset@mh.test", "password": "supersecret1"}
        ).status_code
        == 401
    )


def test_only_the_admin_reaches_the_panel(admin):
    code = make_code(admin)
    plain = client.post(
        "/api/auth/signup",
        json={"email": "plain@mh.test", "password": "supersecret1", "code": code},
    ).json()
    assert client.get("/api/admin/users", headers=auth(plain["token"])).status_code == 403
    assert client.get("/api/admin/users").status_code == 401


def test_the_admin_cannot_block_or_delete_itself(admin):
    me = client.get("/api/admin/users", headers=auth(admin["token"])).json()["users"]
    my_id = next(u["id"] for u in me if u["email"] == "boss@mh.test")
    assert (
        client.patch(
            f"/api/admin/users/{my_id}", json={"status": "blocked"}, headers=auth(admin["token"])
        ).status_code
        == 400
    )
    assert (
        client.delete(f"/api/admin/users/{my_id}", headers=auth(admin["token"])).status_code == 400
    )


def test_invite_list_shows_its_state(admin):
    code = make_code(admin)
    client.post(
        "/api/auth/signup",
        json={"email": "states@mh.test", "password": "supersecret1", "code": code},
    )
    spare = make_code(admin)
    invites = client.get("/api/admin/invites", headers=auth(admin["token"])).json()["invites"]
    states = {row["code"]: row["state"] for row in invites}
    assert states[code] == "used"
    assert states[spare] == "free"

    audit = client.get("/api/admin/audit", headers=auth(admin["token"])).json()["events"]
    actions = {row["action"] for row in audit}
    assert {"signup", "invite_create"} <= actions
