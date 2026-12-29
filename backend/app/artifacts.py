"""Every file the chat makes: a picture, a voice, a short video, a document.

Render Free has no disk — a file written next to the code is gone on the next
deploy and after fifteen idle minutes — so the bytes live in the database row
itself (BYTEA on Postgres, BLOB on SQLite). A short video is the one exception:
it is rendered on GitHub Actions and the row keeps the link to the finished
file, because a video is tens of megabytes and the free database is 0.5 GB.

The chat answers with an artifact's `public()` dict, the app draws it inside the
conversation, and the file itself comes from /api/artifacts/{id}/file — with the
user's own token, so one person's picture is never another person's link.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from .auth import get_current_user
from .db import get_session, new_id, utc_ms
from .models import Artifact, User

log = logging.getLogger("mh_ai.artifacts")

router = APIRouter(prefix="/api", tags=["artifacts"])

# One row, one file. A generated picture is ~1 MB and a spoken take ~2 MB, so
# this only ever refuses something that should not be in the database at all.
MAX_STORED_BYTES = 8 * 1024 * 1024
UA = "MH-AI/1.0 (+https://github.com/mhaieg2026/mh-ai)"

_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/mp4": ".m4a",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "text/plain": ".txt",
    "text/markdown": ".md",
}

KIND_LABELS = {
    "image": "صورة", "audio": "صوت", "video": "فيديو",
    "document": "مستند", "transcript": "تفريغ",
}


def _mime_only(mime: str) -> str:
    return (mime or "").split(";")[0].strip().lower()


def extension_for(mime: str) -> str:
    return _EXT.get(_mime_only(mime), ".bin")


def save(
    db: OrmSession,
    *,
    user_id: str,
    kind: str,
    mime: str,
    conversation_id: str | None = None,
    data: bytes | None = None,
    filename: str | None = None,
    provider: str | None = None,
    status: str = "ready",
    source_url: str | None = None,
    meta: dict | None = None,
) -> Artifact:
    """Store one file and return its row.

    `data` is the file itself; a video keeps `source_url` instead and starts as
    "rendering" until the render on GitHub Actions finishes.
    """
    if data is not None and len(data) > MAX_STORED_BYTES:
        raise ValueError("الملف أكبر من الحد اللي أقدر أحفظه في المحادثة.")
    stamp = utc_ms()
    body = new_id("art")
    suffix = body.split("_")[-1][-6:]
    row = Artifact(
        id=body,
        user_id=user_id,
        conversation_id=conversation_id,
        kind=kind,
        mime=_mime_only(mime) or "application/octet-stream",
        filename=filename or f"MH-{kind}-{suffix}{extension_for(mime)}",
        byte_size=len(data) if data is not None else 0,
        provider=provider,
        status=status,
        source_url=source_url,
        data=data,
        meta_=meta or None,
        created_at=stamp,
    )
    db.add(row)
    db.commit()
    return row


def owned(db: OrmSession, artifact_id: str, user_id: str) -> Artifact:
    row = db.get(Artifact, artifact_id)
    if row is None or row.user_id != user_id:
        raise HTTPException(status_code=404, detail="الملف ده مش موجود عندك.")
    return row


def public(row: Artifact) -> dict[str, Any]:
    """What the app gets: enough to draw the bubble and to download the file."""
    meta = row.meta_ if isinstance(row.meta_, dict) else {}
    out: dict[str, Any] = {
        "id": row.id,
        "kind": row.kind,
        "mime": row.mime,
        "filename": row.filename,
        "bytes": row.byte_size,
        "status": row.status,
        "provider": row.provider,
        "url": f"/api/artifacts/{row.id}/file",
        "download_url": f"/api/artifacts/{row.id}/file?download=1",
        "created_at": row.created_at,
    }
    for key in (
        "title", "prompt", "width", "height", "duration_s", "source_url", "job_id",
        "format", "slides", "blocks", "source",
        # A transcript keeps its summary and points beside the text, so the card
        # in the conversation draws without opening the file.
        "summary", "points", "chars", "segments", "language", "source_filename",
        "truncated",
    ):
        value = meta.get(key)
        if value not in (None, ""):
            out[key] = value
    return out


async def refresh(db: OrmSession, row: Artifact) -> Artifact:
    """Ask GitHub whether a rendering video has landed yet.

    Cheap (one HEAD request) and only while the row still says "rendering", so a
    conversation reload is what turns the card into a player.
    """
    if row.kind != "video" or row.status != "rendering" or not row.source_url:
        return row
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            res = await client.head(row.source_url, headers={"User-Agent": UA})
    except httpx.HTTPError as exc:
        log.info("video status check failed: %s", exc)
        return row
    if res.status_code != 200:
        return row
    row.status = "ready"
    row.byte_size = int(res.headers.get("content-length") or 0)
    db.commit()
    return row


def _disposition(filename: str, inline: bool) -> str:
    """An HTTP header is latin-1, so the Arabic name travels as filename*."""
    kind = "inline" if inline else "attachment"
    ascii_name = "".join(ch if ch.isascii() and (ch.isalnum() or ch in "-_.") else "-" for ch in filename)
    utf8 = quote(filename)
    return f'{kind}; filename="{ascii_name or "MH-file"}"; filename*=UTF-8\'\'{utf8}'


@router.get("/artifacts")
def list_artifacts(
    conversation_id: str | None = None,
    limit: int = 50,
    user: User = Depends(get_current_user),
    db: OrmSession = Depends(get_session),
):
    """The files made in one conversation, newest last."""
    stmt = select(Artifact).where(Artifact.user_id == user.id)
    if conversation_id:
        stmt = stmt.where(Artifact.conversation_id == conversation_id)
    rows = db.execute(
        stmt.order_by(Artifact.created_at.desc()).limit(max(1, min(limit, 100)))
    ).scalars().all()
    return {"artifacts": [public(row) for row in reversed(rows)]}


@router.get("/artifacts/{artifact_id}")
async def read_artifact(
    artifact_id: str,
    user: User = Depends(get_current_user),
    db: OrmSession = Depends(get_session),
):
    row = owned(db, artifact_id, user.id)
    await refresh(db, row)
    return public(row)


@router.get("/artifacts/{artifact_id}/file")
async def artifact_file(
    artifact_id: str,
    download: bool = False,
    user: User = Depends(get_current_user),
    db: OrmSession = Depends(get_session),
):
    """The file itself: bytes when they are stored, a redirect when they are a video.

    `download=1` always sends Content-Disposition: attachment (the phone saves
    it); without it the browser may show a picture inline.
    """
    row = owned(db, artifact_id, user.id)
    await refresh(db, row)
    if row.data:
        # A driver may hand bytea back as a memoryview; the response wants bytes.
        blob = bytes(row.data)
        return Response(
            content=blob,
            media_type=row.mime,
            headers={
                "Content-Disposition": _disposition(row.filename, inline=not download),
                "Cache-Control": "private, max-age=86400",
                "Content-Length": str(len(blob)),
            },
        )
    if row.status == "ready" and row.source_url:
        return RedirectResponse(row.source_url, status_code=302)
    if row.status == "rendering":
        raise HTTPException(status_code=409, detail="الفيديو لسه بيترندر. جرّب كمان شوية.")
    raise HTTPException(status_code=410, detail="الملف ده مش موجود خلاص. اطلبه تاني.")
