"""المخرجات: بتتخزن مع صاحبها، وبتتحمّل من نفس الصف.

مفيش ديسك على Render Free، فالملف نفسه في صف قاعدة البيانات. الاختبار هنا
بيتأكد إن التحميل بيرجّع نفس البايتات، وإن حد تاني ما يقدرش يفتح ملف مش بتاعه.
"""

import sys
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session as OrmSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import artifacts, conversations  # noqa: E402
from app.auth import hash_token  # noqa: E402
from app.db import get_engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Session as SessionRow  # noqa: E402

client = TestClient(app)

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 3000


def device(name="artifacts"):
    """A device account, its bearer header and its user id."""
    r = client.post("/api/auth/device", json={"device": f"pytest-{name}"})
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    db = OrmSession(get_engine())
    try:
        row = db.query(SessionRow).filter(SessionRow.token_hash == hash_token(token)).first()
        return token, {"Authorization": f"Bearer {token}"}, row.user_id
    finally:
        db.close()


def _save(user_id, data=PNG, **kwargs):
    db = OrmSession(get_engine())
    try:
        row = artifacts.save(
            db,
            user_id=user_id,
            kind=kwargs.pop("kind", "image"),
            mime=kwargs.pop("mime", "image/png"),
            data=data,
            **kwargs,
        )
        return artifacts.public(row)
    finally:
        db.close()


def test_a_stored_file_comes_back_byte_for_byte():
    _token, headers, user_id = device("owner")
    art = _save(user_id)
    assert art["bytes"] == len(PNG)
    assert art["filename"].endswith(".png")

    got = client.get(art["url"], headers=headers)
    assert got.status_code == 200
    assert got.content == PNG
    assert "inline" in got.headers["content-disposition"]

    download = client.get(art["download_url"], headers=headers)
    assert download.content == PNG
    assert "attachment" in download.headers["content-disposition"]

    meta = client.get(f"/api/artifacts/{art['id']}", headers=headers)
    assert meta.status_code == 200
    assert meta.json()["id"] == art["id"]


def test_someone_elses_file_is_not_reachable():
    _token_a, _headers_a, owner_id = device("owner2")
    _token_b, headers_b, _other_id = device("stranger")
    art = _save(owner_id)
    assert client.get(art["url"], headers=headers_b).status_code == 404
    assert client.get(f"/api/artifacts/{art['id']}", headers=headers_b).status_code == 404


def test_a_file_needs_a_session():
    _token, _headers, user_id = device("no-session")
    art = _save(user_id)
    assert client.get(art["url"]).status_code == 401


def test_the_list_is_scoped_to_the_conversation():
    _token, headers, user_id = device("lister")
    db = OrmSession(get_engine())
    try:
        first = conversations.create(db, user_id, "صورة")
        second = conversations.create(db, user_id, "فيديو")
        first_id, second_id = first.id, second.id
    finally:
        db.close()
    mine = _save(user_id, conversation_id=first_id)
    other = _save(user_id, conversation_id=second_id)
    listed = client.get(f"/api/artifacts?conversation_id={first_id}", headers=headers).json()
    ids = [item["id"] for item in listed["artifacts"]]
    assert mine["id"] in ids
    assert other["id"] not in ids
