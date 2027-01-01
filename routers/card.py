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
import binascii
import hashlib
import hmac
import html
import io
import json
import secrets
import zipfile

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth_context import AuthContext
from app.database import get_db
from app.models import ArchivePhoto, ArchiveSession, ArchiveTurn, utc_now
from app.config import get_settings
from app.receipts import format_issued_at, key_id_for_version, parse_key_id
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


ALLOWED_ROLES = {"user", "ai", "assistant"}
PHOTO_MAX_BYTES = 10 * 1024 * 1024


def normalize_role(role):
    """Return canonical role or None. Only conversation roles are proof."""
    r = str(role or "").strip().lower()
    if r not in ALLOWED_ROLES:
        return None
    return "ai" if r == "assistant" else r


def sniff_image_type(data: bytes):
    """Content type from magic bytes only; claimed type is never trusted."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (
            b"heic", b"heix", b"mif1", b"msf1", b"avif", b"avis"):
        return "image/heic" if data[8:12] != b"avif" else "image/avif"
    return None


def _owned(db, session_id, auth, must_be_open=False):
    s = db.get(ArchiveSession, session_id)
    if s is None or s.tenant_id != auth.tenant_id:
        raise HTTPException(404, "session not found")
    if must_be_open and s.closed_at is not None:
        raise HTTPException(409, "session is closed; turn was NOT archived")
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
    _owned(db, session_id, auth, must_be_open=True)
    role = normalize_role(body.role)
    if role is None:
        raise HTTPException(422, "role must be 'user' or 'ai'; turn was NOT archived")
    if not body.text.strip():
        raise HTTPException(422, "text must not be empty; turn was NOT archived")
    turn = add_turn(db, session_id, role, body.text)
    return {"archived": True, "seq": turn.seq, "session_id": session_id}


@router.post("/v1/archive/{session_id}/photo")
def post_photo(session_id: str, body: PhotoIn, db: Session = Depends(get_db),
               auth: AuthContext = Depends(verify_service_api_key)):
    _owned(db, session_id, auth, must_be_open=True)
    # Reject oversized payloads before decoding: base64 is ~4/3 of raw size.
    if len(body.data_b64) > (PHOTO_MAX_BYTES * 4 // 3) + 1024:
        raise HTTPException(413, "photo too large (max 10MB); photo was NOT archived")
    try:
        raw = base64.b64decode(body.data_b64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(422, "data_b64 is not valid base64; photo was NOT archived")
    if not raw:
        raise HTTPException(422, "photo is empty; photo was NOT archived")
    if len(raw) > PHOTO_MAX_BYTES:
        raise HTTPException(413, "photo too large (max 10MB); photo was NOT archived")
    content_type = sniff_image_type(raw)
    if content_type is None:
        raise HTTPException(415, "photo is not a recognised image "
                                 "(jpeg/png/gif/webp/bmp/heic/avif); photo was NOT archived")
    photo = ArchivePhoto(session_id=session_id, filename=body.filename[:200],
                         content_type=content_type, data_b64=body.data_b64)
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
    body.append(f'<p><a href="/card/{s.id}/bundle.zip">Download receipt bundle '
                f'(full text + photos + signed receipt)</a> · '
                f'<a href="/card/{s.id}/receipt.json">Signed receipt (JSON)</a></p>')
    return HTMLResponse("<html><body>" + "".join(body) + "</body></html>")


@router.get("/card/{session_id}/photo/{photo_id}")
def card_photo(session_id: str, photo_id: int, db: Session = Depends(get_db)):
    p = db.get(ArchivePhoto, photo_id)
    if p is None or p.session_id != session_id:
        raise HTTPException(404, "photo not found")
    return Response(base64.b64decode(p.data_b64), media_type=p.content_type)


# --- Signed receipt bundle (31 Dec 2026, pending-pack feature) -------------
# The card is proof; the bundle makes that proof portable: full text,
# original photos and a manifest whose SHA-256 is HMAC-signed with the
# same receipt keyring as memory receipts. Anyone holding the bundle can
# POST its receipt back to /card/{id}/verify and get valid/tampered
# without an account. No signature is ever faked: if no signing key is
# configured the receipt says signed=false.

BUNDLE_DOMAIN = "mb-card-bundle:v1"
_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif",
        "image/webp": "webp", "image/bmp": "bmp", "image/heic": "heic",
        "image/avif": "avif"}


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _card_manifest(db, s):
    turns = (db.query(ArchiveTurn).filter_by(session_id=s.id)
             .order_by(ArchiveTurn.seq).all())
    photos = (db.query(ArchivePhoto).filter_by(session_id=s.id)
              .order_by(ArchivePhoto.id).all())
    return {
        "format": BUNDLE_DOMAIN,
        "session_id": s.id,
        "title": s.title,
        "created_at": format_issued_at(s.created_at),
        "closed_at": format_issued_at(s.closed_at) if s.closed_at else None,
        "turns": [{"seq": t.seq, "role": t.role, "text": t.text,
                   "sha256": _sha256_hex(t.text.encode("utf-8"))}
                  for t in turns],
        "photos": [{"photo_id": p.id, "filename": p.filename,
                    "content_type": p.content_type,
                    "bytes": len(base64.b64decode(p.data_b64)),
                    "sha256": _sha256_hex(base64.b64decode(p.data_b64))}
                   for p in photos],
    }


def _manifest_bytes(manifest) -> bytes:
    return json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _bundle_receipt(db, s):
    manifest = _card_manifest(db, s)
    digest = _sha256_hex(_manifest_bytes(manifest))
    issued = s.closed_at or s.created_at
    keyring = get_settings().receipt_signing_keyring
    receipt = {"manifest": manifest, "manifest_sha256": digest,
               "algorithm": "hmac-sha256-v1", "signed": False,
               "key_id": None, "signature": None,
               "issued_at": format_issued_at(issued)}
    if keyring is not None:
        version = keyring.active_version
        canonical = "\n".join([BUNDLE_DOMAIN, key_id_for_version(version),
                                s.id, digest,
                                format_issued_at(issued)]).encode("utf-8")
        receipt.update(
            signed=True, key_id=key_id_for_version(version),
            signature=hmac.new(keyring.get(version), canonical,
                               hashlib.sha256).hexdigest())
    return receipt


def _get_card_or_404(db, session_id):
    s = db.get(ArchiveSession, session_id)
    if s is None:
        raise HTTPException(404, "card not found")
    return s


@router.get("/card/{session_id}/receipt.json")
def card_receipt(session_id: str, db: Session = Depends(get_db)):
    return _bundle_receipt(db, _get_card_or_404(db, session_id))


@router.get("/card/{session_id}/bundle.zip")
def card_bundle(session_id: str, db: Session = Depends(get_db)):
    s = _get_card_or_404(db, session_id)
    receipt = _bundle_receipt(db, s)
    manifest = receipt["manifest"]
    lines = [manifest["title"], f"Session ID: {s.id}", ""]
    for t in manifest["turns"]:
        lines.append(f"{t['role']}: {t['text']}")
    buf = io.BytesIO()
    fixed = zipfile.ZipInfo("x", date_time=(1980, 1, 1, 0, 0, 0))
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        def add(name, data):
            info = zipfile.ZipInfo(name, date_time=fixed.date_time)
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)
        add("conversation.txt", ("\n".join(lines) + "\n").encode("utf-8"))
        add("conversation.json", _manifest_bytes(manifest))
        add("receipt.json", json.dumps(receipt, ensure_ascii=False,
                                       indent=2, sort_keys=True).encode())
        photos = (db.query(ArchivePhoto).filter_by(session_id=s.id)
                  .order_by(ArchivePhoto.id).all())
        for p in photos:
            ext = _EXT.get(p.content_type, "bin")
            add(f"photos/photo-{p.id}.{ext}", base64.b64decode(p.data_b64))
    return Response(buf.getvalue(), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="{s.id}-bundle.zip"'})


class VerifyIn(BaseModel):
    receipt: dict | None = None


@router.post("/card/{session_id}/verify")
def card_verify(session_id: str, body: VerifyIn | None = None,
                db: Session = Depends(get_db)):
    """Keyless verify: recompute from the stored card; if the caller
    supplies a bundle receipt, also check THAT receipt against the card
    (a tampered text/photo/hash/signature reports tampered, never valid)."""
    s = _get_card_or_404(db, session_id)
    current = _bundle_receipt(db, s)
    supplied = (body.receipt if body else None) or current
    manifest = supplied.get("manifest") or {}
    supplied_digest = _sha256_hex(_manifest_bytes(manifest)) \
        if manifest else None
    content_match = bool(manifest) and hmac.compare_digest(
        supplied_digest, current["manifest_sha256"]) and \
        supplied.get("manifest_sha256") == supplied_digest
    signature_valid = None
    keyring = get_settings().receipt_signing_keyring
    version = parse_key_id(supplied.get("key_id") or "")
    if supplied.get("signed") and keyring is not None and version is not None:
        try:
            key = keyring.get(version)
        except RuntimeError:
            key = None
        if key is not None:
            canonical = "\n".join(
                [BUNDLE_DOMAIN, supplied["key_id"], session_id,
                 supplied.get("manifest_sha256") or "",
                 supplied.get("issued_at") or ""]).encode("utf-8")
            expected = hmac.new(key, canonical, hashlib.sha256).hexdigest()
            signature_valid = hmac.compare_digest(
                expected, supplied.get("signature") or "")
    valid = bool(content_match and signature_valid)
    return {"session_id": session_id, "valid": valid,
            "tampered": not valid, "content_match": content_match,
            "signature_valid": signature_valid,
            "signed": bool(supplied.get("signed")),
            "manifest_sha256": current["manifest_sha256"]}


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
