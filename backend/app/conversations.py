"""Conversations: one thread per topic, kept on the server.

History used to live in the browser only, so a reload lost it and nothing kept
one topic out of another. Every message belongs to a conversation now, and the
model is handed only that conversation's own messages: a new thread starts with
no memory of the old one, by design.

A thread also carries its persona (`app/personas.py`): the style the assistant
answers in. It is stored on the conversation, so it survives a reload, and it can
be switched at any point without losing the thread.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.orm import Session as OrmSession

from . import personas
from .auth import get_current_user
from .db import get_session, new_id, utc_ms
from .models import Conversation, Message, User

router = APIRouter(prefix="/api", tags=["conversations"])

MAX_TITLE_CHARS = 70
CONTEXT_MESSAGES = 14  # how much of the thread the model sees
MAX_IMPORT = 60


def make_title(text: str) -> str:
    """A short title from the first message: one line, never a paragraph."""
    flat = " ".join((text or "").split())
    if not flat:
        return "محادثة جديدة"
    if len(flat) <= MAX_TITLE_CHARS:
        return flat
    return flat[:MAX_TITLE_CHARS].rstrip() + "…"


def owned(db: OrmSession, conversation_id: str, user_id: str) -> Conversation:
    row = db.get(Conversation, conversation_id)
    if row is None or row.user_id != user_id:
        raise HTTPException(status_code=404, detail="المحادثة دي مش موجودة.")
    return row


def create(
    db: OrmSession, user_id: str, title: str | None = None, persona: str | None = None
) -> Conversation:
    stamp = utc_ms()
    row = Conversation(
        id=new_id("cnv"),
        user_id=user_id,
        title=title,
        persona=personas.resolve(persona),
        created_at=stamp,
        updated_at=stamp,
    )
    db.add(row)
    db.commit()
    return row


def persona_of(row: Conversation | None) -> str:
    """شخصية المحادثة، والافتراضية لو لسه متحددتش."""
    return personas.get(row.persona if row is not None else None).id


def choose_persona(
    db: OrmSession, row: Conversation | None, wanted: str | None
) -> str:
    """شخصية الدور ده، ومتسجلة على المحادثة.

    `wanted` = اللي العميل بعته. لو مش من شخصياتنا: 400. لو المحادثة مفتوحة
    والاختيار اتغيّر، بيتحفظ قبل ما النموذج يتنادى — فالتبديل في نص المحادثة
    بيشتغل من أي عميل، ومش محتاج يبدأ محادثة جديدة.
    """
    if wanted is None:
        return persona_of(row)
    chosen = personas.resolve(wanted)
    if chosen is None:
        raise HTTPException(status_code=400, detail=personas.UNKNOWN_PERSONA)
    if row is not None and row.persona != chosen:
        row.persona = chosen
        db.commit()
    return chosen


def add_message(
    db: OrmSession,
    conversation_id: str,
    role: str,
    content: str,
    *,
    provider: str | None = None,
    model: str | None = None,
    meta: dict | None = None,
) -> Message:
    stamp = utc_ms()
    message = Message(
        id=new_id("msg"),
        conversation_id=conversation_id,
        role=role,
        content=content,
        content_bytes=len(content.encode("utf-8")),
        provider=provider,
        model=model,
        meta_=meta,
        created_at=stamp,
    )
    db.add(message)
    db.execute(
        update(Conversation)
        .where(Conversation.id == conversation_id)
        .values(updated_at=stamp)
    )
    db.commit()
    return message


def context(
    db: OrmSession, conversation_id: str, limit: int = CONTEXT_MESSAGES
) -> list[dict[str, str]]:
    """This conversation's own last messages, oldest first.

    Nothing from another conversation can reach this list: the query is scoped
    to one id, which is what keeps a new thread clean. A message the user did
    not write (a task card, a tool note) reaches the model as their own words,
    because providers only know the two roles.
    """
    rows = db.execute(
        select(Message.role, Message.content)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.desc())
        .limit(limit)
    ).all()
    return [
        {"role": role if role in ("user", "assistant") else "user", "content": content}
        for role, content in reversed(rows)
    ]


class ConversationIn(BaseModel):
    title: str | None = None
    persona: str | None = None


class PatchIn(BaseModel):
    title: str | None = None
    archived: bool | None = None
    persona: str | None = None


class ImportIn(BaseModel):
    messages: list[dict]
    persona: str | None = None


@router.get("/conversations")
def list_conversations(
    include_archived: bool = False,
    user: User = Depends(get_current_user),
    db: OrmSession = Depends(get_session),
):
    """The sidebar: newest first, archived ones hidden unless asked for."""
    stmt = select(Conversation).where(Conversation.user_id == user.id)
    if not include_archived:
        stmt = stmt.where(Conversation.archived_at.is_(None))
    rows = db.execute(stmt.order_by(Conversation.updated_at.desc()).limit(100)).scalars().all()
    return {
        "conversations": [
            {
                "id": row.id,
                "title": row.title or "محادثة جديدة",
                "persona": persona_of(row),
                "created_at": row.created_at,
                "updated_at": row.updated_at,
                "archived": row.archived_at is not None,
            }
            for row in rows
        ]
    }


@router.post("/conversations", status_code=201)
def new_conversation(
    payload: ConversationIn | None = None,
    user: User = Depends(get_current_user),
    db: OrmSession = Depends(get_session),
):
    title = (payload.title or "").strip() if payload else ""
    wanted = payload.persona if payload else None
    chosen = personas.resolve(wanted)
    if chosen is None:
        raise HTTPException(status_code=400, detail=personas.UNKNOWN_PERSONA)
    row = create(db, user.id, title or None, chosen)
    return {"id": row.id, "title": row.title or "محادثة جديدة", "persona": persona_of(row)}


@router.get("/conversations/{conversation_id}")
def read_conversation(
    conversation_id: str,
    user: User = Depends(get_current_user),
    db: OrmSession = Depends(get_session),
):
    row = owned(db, conversation_id, user.id)
    messages = db.execute(
        select(Message)
        .where(Message.conversation_id == row.id)
        .order_by(Message.created_at.asc())
        .limit(500)
    ).scalars().all()
    return {
        "id": row.id,
        "title": row.title or "محادثة جديدة",
        "persona": persona_of(row),
        "archived": row.archived_at is not None,
        "messages": [
            {
                "role": m.role,
                "content": m.content,
                "created_at": m.created_at,
                "meta": m.meta_,
            }
            for m in messages
        ],
    }


@router.patch("/conversations/{conversation_id}")
def patch_conversation(
    conversation_id: str,
    payload: PatchIn,
    user: User = Depends(get_current_user),
    db: OrmSession = Depends(get_session),
):
    """Rename, switch persona, archive, or bring an archived conversation back."""
    row = owned(db, conversation_id, user.id)
    values: dict = {"updated_at": utc_ms()}
    if payload.persona is not None:
        chosen = personas.resolve(payload.persona)
        if chosen is None:
            raise HTTPException(status_code=400, detail=personas.UNKNOWN_PERSONA)
        values["persona"] = chosen
    if payload.title is not None:
        title = " ".join(payload.title.split())
        if not title:
            raise HTTPException(status_code=400, detail="اكتب اسم للمحادثة الأول.")
        values["title"] = title[:MAX_TITLE_CHARS * 2]
    if payload.archived is not None:
        values["archived_at"] = utc_ms() if payload.archived else None
    db.execute(update(Conversation).where(Conversation.id == row.id).values(**values))
    db.commit()
    fresh = db.get(Conversation, row.id)
    return {
        "id": fresh.id,
        "title": fresh.title or "محادثة جديدة",
        "persona": persona_of(fresh),
        "archived": fresh.archived_at is not None,
    }


@router.post("/conversations/import", status_code=201)
def import_conversation(
    payload: ImportIn,
    user: User = Depends(get_current_user),
    db: OrmSession = Depends(get_session),
):
    """Bring a browser-only history onto the server, once.

    The old app kept the thread in localStorage; this turns it into a real
    conversation so nothing the user already wrote is lost.
    """
    cleaned = [
        {"role": m.get("role"), "content": m.get("content")}
        for m in (payload.messages or [])
        if m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)
    ][-MAX_IMPORT:]
    if not cleaned:
        raise HTTPException(status_code=400, detail="مفيش رسايل تنقل.")
    first_user = next((m["content"] for m in cleaned if m["role"] == "user"), "")
    row = create(db, user.id, make_title(first_user), personas.resolve(payload.persona))
    for message in cleaned:
        add_message(db, row.id, message["role"], message["content"])
    return {"id": row.id, "title": row.title, "messages": len(cleaned)}
