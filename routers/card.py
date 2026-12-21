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


IMPORT_PAGE = """<!doctype html><html lang="fa" dir="rtl"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MemoryBridge — بایگانی گفتگو</title>
<body style="font-family:sans-serif;max-width:640px;margin:24px auto;padding:16px">
<h1>بایگانی گفتگو</h1>
<p>متن گفتگو را از هر چتی کپی و اینجا بچسبان. عکس داری انتخاب کن. یک دکمه بزن؛ کارت با رسید ساخته می‌شود. ثبت‌نام و کلید لازم نیست.</p>
<textarea id="txt" rows="12" style="width:100%" placeholder="من: سلام&#10;ChatGPT: سلام!"></textarea><br><br>
<input id="photo" type="file" accept="image/*"><br><br>
<button id="go" style="font-size:22px;padding:14px 28px">بایگانی کن</button>
<p id="out"></p>
<script>
async function key(){let k=localStorage.getItem("mb_key");if(k)return k;
 const u=Math.random().toString(36).slice(2,10);
 const r=await fetch("/v1/billing/signup",{method:"POST",headers:{"Content-Type":"application/json"},
  body:JSON.stringify({email:"guest-"+u+"@memorybridge.local",company_name:"Guest",slug:"guest-"+u})});
 if(!r.ok)throw new Error("signup "+r.status);
 const j=await r.json();k=j.api_key||j.key;localStorage.setItem("mb_key",k);return k;}
function parse(t){const turns=[];let role="user",buf=[];
 for(const line of t.split("\\n")){const m=line.match(/^(you|user|me|chatgpt|claude|ai|assistant|من|تو)\\s*[:：]\\s*(.*)$/i);
  if(m){if(buf.join(" ").trim())turns.push({role,text:buf.join("\\n").trim()});
   role=/you|user|me|من/i.test(m[1])?"user":"ai";buf=[m[2]];}else buf.push(line);}
 if(buf.join(" ").trim())turns.push({role,text:buf.join("\\n").trim()});return turns;}
async function call(p,body,k){const r=await fetch(p,{method:"POST",
 headers:{"Content-Type":"application/json","X-MemoryBridge-Key":k},body:JSON.stringify(body)});
 if(!r.ok)throw new Error(p+" "+r.status);return r.json();}
go.onclick=async()=>{try{out.textContent="در حال بایگانی…";const k=await key();
 const s=await call("/v1/archive/session",{title:"Imported conversation"},k);
 for(const t of parse(txt.value))await call("/v1/archive/"+s.session_id+"/turn",t,k);
 const f=photo.files[0];if(f){const b=new Uint8Array(await f.arrayBuffer());let bin="";
  for(let i=0;i<b.length;i+=8192)bin+=String.fromCharCode(...b.subarray(i,i+8192));
  await call("/v1/archive/"+s.session_id+"/photo",
   {filename:f.name,content_type:f.type||"image/jpeg",data_b64:btoa(bin)},k);}
 const c=await call("/v1/archive/"+s.session_id+"/close",{},k);
 out.innerHTML='✅ ساخته شد: <a href="/card/'+s.session_id+'">کارت بایگانی</a> ('+c.turns+' نوبت)';
 }catch(e){out.textContent="⚠ "+e.message;}};
</script></body></html>"""


@router.get("/import", response_class=HTMLResponse)
def import_page():
    return HTMLResponse(IMPORT_PAGE)
