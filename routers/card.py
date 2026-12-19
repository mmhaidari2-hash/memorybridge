"""Archive session cards hosted on MemoryBridge itself.

POST /v1/archive/session            open session (auth)
POST /v1/archive/{id}/turn          append full turn (auth, automatic capture path)
POST /v1/archive/{id}/photo         append photo base64 (auth)
POST /v1/archive/{id}/close         close session (auth)
GET  /card/{id}                     public read-only card: session id,
                                    full conversation, photos themselves
GET  /card/{id}/photo/{photo_id}    the photo bytes
"""
import base64
import html
import secrets

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth_context import AuthContext
from app.database import get_db
from app.models import ArchivePhoto, ArchiveSession, ArchiveTurn, utc_now
from app.service_auth import verify_service_api_key

router = APIRouter(tags=["ArchiveCard"])


class OpenIn(BaseModel):
    title: str = "Archived conversation"


class TurnIn(BaseModel):
    role: str
    text: str


class PhotoIn(BaseModel):
    filename: str = "photo.jpg"
    content_type: str = "image/jpeg"
    data_b64: str


def _owned(db, session_id, auth):
    s = db.get(ArchiveSession, session_id)
    if s is None or s.tenant_id != auth.tenant_id:
        raise HTTPException(404, "session not found")
    return s


def add_turn(db, session_id, role, text):
    seq = db.query(ArchiveTurn).filter_by(session_id=session_id).count()
    turn = ArchiveTurn(session_id=session_id, seq=seq, role=role[:20], text=text)
    db.add(turn)
    db.commit()
    return turn


@router.post("/v1/archive/session")
def open_session(body: OpenIn, db: Session = Depends(get_db),
                 auth: AuthContext = Depends(verify_service_api_key)):
    sid = "mb-session-" + secrets.token_hex(6)
    db.add(ArchiveSession(id=sid, tenant_id=auth.tenant_id, title=body.title[:200]))
    db.commit()
    return {"session_id": sid, "card_url": f"/card/{sid}"}


@router.post("/v1/archive/{session_id}/turn")
def post_turn(session_id: str, body: TurnIn, db: Session = Depends(get_db),
              auth: AuthContext = Depends(verify_service_api_key)):
    _owned(db, session_id, auth)
    turn = add_turn(db, session_id, body.role, body.text)
    return {"archived": True, "seq": turn.seq, "session_id": session_id}


@router.post("/v1/archive/{session_id}/photo")
def post_photo(session_id: str, body: PhotoIn, db: Session = Depends(get_db),
               auth: AuthContext = Depends(verify_service_api_key)):
    _owned(db, session_id, auth)
    base64.b64decode(body.data_b64, validate=True)
    photo = ArchivePhoto(session_id=session_id, filename=body.filename[:200],
                         content_type=body.content_type[:100], data_b64=body.data_b64)
    db.add(photo)
    db.commit()
    return {"archived": True, "photo_id": photo.id, "session_id": session_id}


@router.post("/v1/archive/{session_id}/close")
def close_session(session_id: str, db: Session = Depends(get_db),
                  auth: AuthContext = Depends(verify_service_api_key)):
    s = _owned(db, session_id, auth)
    s.closed_at = utc_now()
    db.commit()
    turns = db.query(ArchiveTurn).filter_by(session_id=session_id).count()
    return {"closed": True, "session_id": session_id, "turns": turns,
            "card_url": f"/card/{session_id}"}


@router.get("/card/{session_id}", response_class=HTMLResponse)
def card_page(session_id: str, db: Session = Depends(get_db)):
    s = db.get(ArchiveSession, session_id)
    if s is None:
        raise HTTPException(404, "card not found")
    turns = (db.query(ArchiveTurn).filter_by(session_id=session_id)
             .order_by(ArchiveTurn.seq).all())
    photos = db.query(ArchivePhoto).filter_by(session_id=session_id).all()
    body = [f"<h1>{html.escape(s.title)}</h1>",
            f"<p>Session ID: <code>{html.escape(s.id)}</code></p>"]
    for t in turns:
        body.append(f"<p><b>{html.escape(t.role)}:</b> {html.escape(t.text)}</p>")
    for p in photos:
        body.append(f'<p><img alt="{html.escape(p.filename)}" '
                    f'src="/card/{s.id}/photo/{p.id}" style="max-width:100%"></p>')
    return HTMLResponse("<html><body>" + "".join(body) + "</body></html>")


@router.get("/card/{session_id}/photo/{photo_id}")
def card_photo(session_id: str, photo_id: int, db: Session = Depends(get_db)):
    p = db.get(ArchivePhoto, photo_id)
    if p is None or p.session_id != session_id:
        raise HTTPException(404, "photo not found")
    return Response(base64.b64decode(p.data_b64), media_type=p.content_type)
