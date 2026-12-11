from __future__ import annotations

import re
import secrets
from datetime import timedelta

from typing import Literal

from fastapi import (APIRouter, BackgroundTasks, Depends, File, Form, Header, HTTPException, Request, Response,
                     UploadFile)
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import crypto, service, storage
from ..auth import require_client
from ..config import get_settings
from ..db import ApiClient, Media, Verification, audit, get_db, utcnow
from ..pipeline import images, integrity, liveness, mykad
from ..schemas import CreateVerification, verification_out

router = APIRouter(prefix="/v1/verifications", tags=["verifications"])


def _get(db: Session, client: ApiClient, vid: str) -> Verification:
    v = db.get(Verification, vid)
    if v is None or v.client_id != client.id:
        raise HTTPException(404, "verification not found")
    return v


def _open(v: Verification) -> None:
    if v.status != "created":
        raise HTTPException(409, f"verification is '{v.status}', it no longer accepts changes")
    if v.created_at < utcnow() - timedelta(minutes=get_settings().session_ttl_minutes):
        raise HTTPException(410, "verification session expired, create a new one")


def issue_link(v: Verification, request: Request) -> dict:
    """A new hosted-verification link for `v` (any earlier one stops working).
    The token is shown once; only its hash is kept."""
    token = secrets.token_urlsafe(32)
    v.hosted_token_hash = crypto.sha256_hex(token)
    base = (get_settings().public_url or str(request.base_url)).rstrip("/")
    expires = v.created_at + timedelta(minutes=get_settings().session_ttl_minutes)
    return {"hosted_url": f"{base}/v/{token}", "hosted_url_expires_at": expires.isoformat() + "Z"}


@router.post("", status_code=201)
def create(body: CreateVerification, request: Request, client: ApiClient = Depends(require_client),
           db: Session = Depends(get_db)):
    s = get_settings()
    typed = body.claimed.document_number if body.claimed else None
    if typed and (body.country or "").upper() == "MYS" and body.document_type == "national_id":
        # Dashes and spaces are fine; the number itself must be a real NRIC.
        if not mykad.parse_number(typed):
            raise HTTPException(422, "MyKad number must be 12 digits, YYMMDD-PB-####, with a real date of "
                                     "birth and place-of-birth code (dashes optional)")
    live = s.liveness_default if body.require_liveness is None else body.require_liveness
    from ..pipeline.catalog import TYPES
    if body.checks == "selfie_only" and body.document_type not in ("auto", "selfie"):
        raise HTTPException(422, "checks 'selfie_only' takes no document_type (leave it out)")
    if body.checks != "selfie_only" and body.document_type == "selfie" and "checks" in body.model_fields_set:
        raise HTTPException(422, "document_type 'selfie' is a selfie-only check: send checks 'selfie_only'")
    if body.checks == "selfie_only":
        body.document_type = "selfie"
    selfie_only = body.document_type == "selfie"
    if body.enrol and not selfie_only:
        raise HTTPException(422, "enrol is for checks 'selfie_only'")
    if body.enrol and not body.external_ref:
        raise HTTPException(422, "enrol needs external_ref (whose face it is)")
    upgraded = None
    if selfie_only and service.enrolled_verification(db, client.id, body.external_ref, test=body.test) is None and not body.enrol:
        # Nothing to match the selfie with: by default the person does a full eKYC (ID, then the
        # selfie with liveness), which becomes their record. enrol: true takes the selfie alone instead.
        body.document_type, body.checks, selfie_only = "auto", "id_selfie", False
        body.liveness_mode = body.liveness_mode or liveness.THREE_STEP
        live = True
        upgraded = {"from": "selfie_only", "reason": "no_face_on_record"}
    if selfie_only:
        live = True  # a selfie check IS the liveness check
    elif body.checks == "id_only":
        live = False  # the document alone
    elif body.document_type != "auto" and not TYPES[body.document_type].needs_selfie:
        live = False  # vehicle documents, medical reports, visas: no person to check
    mode = body.liveness_mode or (liveness.THREE_STEP if selfie_only else "turns")
    v = Verification(
        id="ver_" + secrets.token_hex(12), client_id=client.id, external_ref=body.external_ref,
        checks=("selfie_enrol" if body.enrol else None) if selfie_only else body.checks,
        document_type=body.document_type, country=body.country.upper() if body.country else None,
        require_liveness=live, liveness_challenge=liveness.new_challenge(mode) if live else None,
        claimed=body.claimed.model_dump(mode="json", exclude_none=True) if body.claimed else None,
        is_test=body.test,
        approval_mode=(body.approval_mode or (client.test_approval_mode if body.test else None)
                       or client.approval_mode or service.default_approval_mode()),
        duplicate_face=body.duplicate_face or client.duplicate_face or "review",
        allow_gallery=body.allow_gallery if body.allow_gallery is not None else client.allow_gallery is not False,
        theme=body.theme if body.theme in ("light", "dark") else None,
        back_button_seconds=(body.back_button_seconds if body.back_button_seconds is not None
                             else 10 if client.back_button_seconds is None else client.back_button_seconds),
        consent=body.consent.model_dump(mode="json") if body.consent else None,
        redirect_url=body.redirect_url, created_at=utcnow(),
    )
    link = issue_link(v, request)
    db.add(v)
    audit(db, f"client:{client.id}", "verification.created", v.id,
          f"consent {body.consent.version}" if body.consent else "no consent recorded")
    db.flush()
    out = {**verification_out(v, service.required_media(v)), **link}
    if upgraded:
        out["upgraded"] = upgraded
    return out


@router.post("/{vid}/link")
def new_link(vid: str, request: Request, client: ApiClient = Depends(require_client), db: Session = Depends(get_db)):
    """A fresh hosted link for a verification that is still open (the old link stops working)."""
    v = _get(db, client, vid)
    _open(v)
    link = issue_link(v, request)
    audit(db, f"client:{client.id}", "verification.link_issued", v.id)
    return link


@router.get("")
def list_(external_ref: str | None = None, status: str | None = None, limit: int = 50,
          client: ApiClient = Depends(require_client), db: Session = Depends(get_db)):
    q = select(Verification).where(Verification.client_id == client.id, Verification.status != "deleted")
    if external_ref:
        q = q.where(Verification.external_ref == external_ref)
    if status:
        q = q.where(Verification.status == status)
    rows = db.scalars(q.order_by(Verification.created_at.desc()).limit(max(1, min(limit, 200))))
    return {"items": [verification_out(v, service.required_media(v)) for v in rows]}


@router.get("/{vid}")
def get(vid: str, client: ApiClient = Depends(require_client), db: Session = Depends(get_db)):
    v = _get(db, client, vid)
    return verification_out(v, service.required_media(v))


@router.put("/{vid}/media/{kind}")
async def upload(vid: str, kind: str, file: UploadFile = File(...),
                 client: ApiClient = Depends(require_client), db: Session = Depends(get_db)):
    v = _get(db, client, vid)
    _open(v)
    return await store_media(db, v, kind, file)


class ChipIn(BaseModel):
    """Files read from the document's chip over NFC, base64: EF.SOD and DG1
    (the MRZ) are needed, DG2 (the holder's photo) is what the selfie is matched
    against. `access` is how the chip was opened (BAC or PACE)."""
    sod: str = Field(max_length=200_000)
    dg1: str = Field(max_length=2_000)
    dg2: str | None = Field(default=None, max_length=2_000_000)
    access: str | None = Field(default=None, pattern="^(BAC|PACE)$")


@router.put("/{vid}/chip")
def upload_chip(vid: str, body: ChipIn, client: ApiClient = Depends(require_client), db: Session = Depends(get_db)):
    v = _get(db, client, vid)
    _open(v)
    return store_chip(db, v, body)


def store_chip(db: Session, v: Verification, body: ChipIn) -> dict:
    import base64
    import json
    files = {k: val for k, val in (("sod", body.sod), ("dg1", body.dg1), ("dg2", body.dg2)) if val}
    try:
        for val in files.values():
            base64.b64decode(val, validate=True)
    except ValueError as exc:
        raise HTTPException(422, "chip files must be base64") from exc
    data = json.dumps({**files, "access": body.access}).encode()
    for old in [m for m in v.media if m.kind == "chip"]:
        storage.delete(old.path)
        v.media.remove(old)
    db.flush()
    mid = "med_" + secrets.token_hex(12)
    v.media.append(Media(id=mid, kind="chip", path=storage.save(v.id, mid, data), sha256=crypto.sha256_hex(data)))
    db.flush()
    audit(db, "chip", "verification.chip_read", v.id, body.access)
    return {"kind": "chip", "media_id": mid, "uploaded_media": sorted(m.kind for m in v.media)}


async def store_media(db: Session, v: Verification, kind: str, file: UploadFile) -> dict:
    if kind not in service.allowed_media(v) or not re.fullmatch(r"[a-z_0-9]+", kind):
        raise HTTPException(422, f"kind must be one of {service.allowed_media(v)}")
    limit = get_settings().max_upload_mb * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"image larger than {get_settings().max_upload_mb} MB")
    try:
        img = images.decode(data)
    except images.ImageError as exc:
        raise HTTPException(422, str(exc)) from exc
    for old in [m for m in v.media if m.kind == kind]:
        storage.delete(old.path)
        v.media.remove(old)
    db.flush()
    mid = "med_" + secrets.token_hex(12)
    v.media.append(Media(id=mid, kind=kind, path=storage.save(v.id, mid, data), sha256=crypto.sha256_hex(data),
                           phash=integrity.phash(data)))
    db.flush()
    out = {"kind": kind, "media_id": mid, "quality": images.quality(img),
           "uploaded_media": sorted(m.kind for m in v.media)}
    # three-step liveness: say at once when the move or the portrait will not do
    if v.require_liveness and kind in ("selfie", "liveness_move", "portrait"):
        ref = next((m for m in v.media if m.kind == "selfie"), None) if kind != "selfie" else None
        try:
            hint = liveness.precheck(kind, img, images.decode(storage.load(ref.path, ref.id)) if ref else None,
                                     v.liveness_challenge or [])
        except Exception:  # noqa: BLE001 - a convenience; the decision is made on submit
            hint = None
        if hint:
            out["check"] = hint
    return out


@router.get("/{vid}/media/{kind}")
def download(vid: str, kind: str, client: ApiClient = Depends(require_client), db: Session = Depends(get_db)):
    """A photo of your own verification (e.g. to keep the ID image with your
    user record). Gone once the retention period has purged it."""
    v = _get(db, client, vid)
    m = next((m for m in v.media if m.kind == kind), None)
    if m is None:
        raise HTTPException(404, "no such photo (never uploaded, or already purged)")
    data = storage.load(m.path, m.id)
    audit(db, f"client:{client.id}", "media.downloaded", v.id, kind)
    ctype = ("application/json" if kind == "chip" else "image/png" if data[:4] == b"\x89PNG"
             else "image/webp" if data[8:12] == b"WEBP" else "image/jpeg")
    return Response(data, media_type=ctype, headers={"Cache-Control": "no-store"})


@router.post("/{vid}/submit", status_code=202)
def submit(vid: str, background: BackgroundTasks, client: ApiClient = Depends(require_client),
           db: Session = Depends(get_db)):
    v = _get(db, client, vid)
    _open(v)
    return start_processing(db, v, f"client:{client.id}", background)


def start_processing(db: Session, v: Verification, actor: str, background: BackgroundTasks) -> dict:
    have = {m.kind for m in v.media}
    missing = [k for k in service.required_media(v) if k not in have]
    if missing:
        raise HTTPException(422, {"message": "missing required media", "missing": missing})
    v.status = "processing"
    v.submitted_at = utcnow()
    audit(db, actor, "verification.submitted", v.id)
    db.commit()
    background.add_task(service.process, v.id)
    return verification_out(v, service.required_media(v))


class FieldReport(BaseModel):
    field: str = Field(pattern=r"^[A-Za-z0-9_]{1,40}$", description="A key of result.extracted, e.g. full_name")
    correct: str | None = Field(default=None, max_length=300,
                                description="What it should be; null = wrong, but the person did not say what")


class FeedbackIn(BaseModel):
    fields: list[FieldReport] = Field(default_factory=list, max_length=20)
    note: str | None = Field(default=None, max_length=500)
    reported_at: str | None = Field(default=None, max_length=40, description="When the person reported it (ISO 8601)")
    source: Literal["user", "admin", "system"] = "user"


@router.post("/{vid}/feedback")
def feedback(vid: str, body: FeedbackIn, client: ApiClient = Depends(require_client), db: Session = Depends(get_db),
             idempotency_key: str | None = Header(default=None, max_length=80)):
    """What the person said get.ekyc read wrongly, and what it should be: kept
    with the verification to measure and improve the reading. It is the
    person's claim, so it never changes the result or the decision. A later
    report is kept as a further one; with an Idempotency-Key header a repeat
    returns the first answer and stores nothing new."""
    v = _get(db, client, vid)
    if v.status == "deleted":
        raise HTTPException(409, "this verification was erased: there is nothing left to compare the report with")
    note = (body.note or "").strip() or None
    if not body.fields and not note:
        raise HTTPException(422, "say which fields were wrong (fields) or add a note")
    reports = list(v.feedback or [])
    if idempotency_key:
        for r in reports:
            if r.get("key") == idempotency_key:
                return {"ok": True, "feedback_id": r["id"], "received": len(r.get("fields") or [])}
    if len(reports) >= 20:
        raise HTTPException(429, "this verification already has 20 reports")
    read = ((v.result or {}).get("extracted") or {})
    fields = [{"field": f.field, "read": read.get(f.field), "correct": (f.correct or "").strip() or None}
              for f in body.fields]
    rid = "fb_" + secrets.token_hex(8)
    reports.append({"id": rid, "received_at": utcnow().isoformat() + "Z", "reported_at": body.reported_at,
                    "source": body.source, "note": note, "fields": fields, "key": idempotency_key})
    v.feedback = reports
    # field names only in the audit trail: the values are personal data and stay in the encrypted report
    audit(db, f"client:{client.id}", "verification.feedback", v.id, ",".join(f["field"] for f in fields)[:200] or "note")
    return {"ok": True, "feedback_id": rid, "received": len(fields)}


class CloseIn(BaseModel):
    reason: str | None = Field(default=None, max_length=200,
                               description="Why your app dropped it, for the reviewer (e.g. 'duplicate ID: sign-up stopped')")


@router.post("/{vid}/close")
def close(vid: str, body: CloseIn | None = None, client: ApiClient = Depends(require_client),
          db: Session = Depends(get_db)):
    """Your app dropped a verification that is waiting for a person (e.g. it
    stopped the sign-up on a duplicate ID): mark it rejected so it leaves the
    review queue. Everything is kept (unlike DELETE), its reasons stay, and
    "closed_by_client" is added. Only a verification in "review" can be closed;
    closing one you already closed is fine. No webhook is sent: you did it."""
    v = _get(db, client, vid)
    if v.status == "rejected" and v.decided_by == "client":
        return verification_out(v, service.required_media(v))
    if v.status != "review":
        raise HTTPException(409, f"only a verification in 'review' can be closed; this one is '{v.status}'")
    v.status = "rejected"
    v.decided_by = "client"
    v.reasons = [*(v.reasons or []), "closed_by_client"]
    v.review_note = (body.reason.strip() if body and body.reason else None) or v.review_note
    v.completed_at = utcnow()
    audit(db, f"client:{client.id}", "verification.closed_by_client", v.id, v.review_note)
    return verification_out(v, service.required_media(v))


@router.post("/{vid}/forget-test-matches")
def forget_test_matches(vid: str, client: ApiClient = Depends(require_client), db: Session = Depends(get_db)):
    """Test runs only. Erase (as DELETE does) every other TEST verification of yours
    whose document number, face or picture matches this one, in any status, so the
    next test run with the same card and face starts clean. Real verifications are
    never touched. This verification itself is kept: DELETE it afterwards, not before
    (an erased one has nothing left to match with)."""
    v = _get(db, client, vid)
    if not v.is_test:
        raise HTTPException(409, "only a test verification can be used here")
    if v.status == "processing":
        raise HTTPException(409, "verification is processing, retry shortly")
    if v.status == "deleted":
        raise HTTPException(409, "this verification was erased: nothing is left to match with")
    return service.forget_test_matches(db, v, f"client:{client.id}")


@router.delete("/{vid}", status_code=204)
def delete(vid: str, client: ApiClient = Depends(require_client), db: Session = Depends(get_db)):
    v = _get(db, client, vid)
    if v.status == "processing":
        raise HTTPException(409, "verification is processing, retry shortly")
    if v.is_test:
        # a test leaves nothing behind: the record goes too, so GET and a second DELETE answer 404
        service.delete_entirely(db, v, f"client:{client.id}")
    else:
        service.erase(db, v, f"client:{client.id}")


@router.post("/detect", tags=["verifications"])
async def detect_document(file: UploadFile = File(...), client: ApiClient = Depends(require_client)):
    """Upload one image of a document: get back what it is (type, country, card family)
    and whether a selfie / back side is needed. Nothing is stored."""
    from ..pipeline.detect import detect

    limit = get_settings().max_upload_mb * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"image larger than {get_settings().max_upload_mb} MB")
    try:
        return detect(data)
    except images.ImageError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/reauth", tags=["verifications"])
async def reauthenticate(external_ref: str = Form(...), selfie: UploadFile = File(...), test: bool = Form(False),
                         client: ApiClient = Depends(require_client), db: Session = Depends(get_db)):
    """Is this the person who was verified as `external_ref`? For a driver going
    online or a random check mid-shift: the new selfie is matched against the
    face from that user's latest approved verification. Nothing is stored."""
    import numpy as np

    from ..pipeline import face as facelib
    s = get_settings()
    v = service.enrolled_verification(db, client.id, external_ref, test=test)  # test: match a test record
    if v is None:
        raise HTTPException(404, "no approved verification with a face for this external_ref")
    limit = s.max_upload_mb * 1024 * 1024
    data = await selfie.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, "image too large")
    try:
        img = images.decode(data)
    except images.ImageError as exc:
        raise HTTPException(422, str(exc)) from exc
    faces = facelib.detect(img)
    if not faces:
        audit(db, f"client:{client.id}", "reauth.no_face", v.id)
        return {"match": False, "reason": "no_face", "verification_id": v.id}
    emb = facelib.embed(img, faces[0])
    sim = facelib.similarity(emb, np.frombuffer(v.face_embedding, np.float32))
    blocked = service.blocked_face(db, emb)
    match = sim >= s.face_match_threshold and not blocked
    audit(db, f"client:{client.id}", "reauth." + ("match" if match else "no_match"), v.id, f"{sim:.3f}")
    return {"match": match, "similarity": round(sim, 4), "threshold": s.face_match_threshold,
            "verification_id": v.id, "blocked": bool(blocked),
            "reason": None if match else ("face_blocklisted" if blocked else "face_mismatch")}
