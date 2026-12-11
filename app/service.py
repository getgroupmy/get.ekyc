"""Verification lifecycle: processing, duplicate detection, erasure, housekeeping."""
from __future__ import annotations

import logging
import threading
from datetime import timedelta

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import crypto, sanctions, storage, webhooks
from .config import get_settings
from .db import BlockedFace, Media, Verification, audit, session_scope, utcnow
from .pipeline import face as facelib
from .pipeline import images, runner
from .pipeline import integrity
from .pipeline.checks import PASS, REVIEW, check

log = logging.getLogger("ekyc.service")
FINAL = ("approved", "rejected", "review")
_process_lock = threading.Lock()  # one verification at a time: small boxes, big models


_version_cache: list = []


def _engine_version() -> str | None:
    """The get.ekyc commit that made this decision (see the console's Changelog)."""
    if not _version_cache:
        from . import system
        _version_cache.append(system.version().get("commit"))
    return _version_cache[0]


def checks_of(v: Verification) -> str:
    """What the app asked for: id_selfie, id_only or selfie_only."""
    if v.document_type == "selfie":
        return "selfie_only"
    return v.checks or "id_selfie"


def face_needed(v: Verification) -> bool:
    """False for an ID-only check: the document is checked, no face is asked for."""
    return checks_of(v) != "id_only"


def required_media(v: Verification) -> list[str]:
    from .pipeline.catalog import TYPES
    from .pipeline import liveness
    meta = TYPES.get(v.document_type)
    selfie_only = v.document_type == "selfie"
    # auto: the selfie is optional when uploading; identity documents without one go to review
    kinds = ([] if selfie_only else ["document_front"]) + (
        ["selfie"] if selfie_only or (meta and meta.needs_selfie and face_needed(v)) else [])
    if v.require_liveness and liveness.is_three_step(v.liveness_challenge):
        # still selfie + the one move + the step-back portrait
        kinds += [k for k in ("selfie", "liveness_move", "portrait") if k not in kinds]
    elif v.require_liveness and v.liveness_challenge:
        kinds += [f"liveness_{i + 1}" for i in range(len(v.liveness_challenge))]
    return kinds


def allowed_media(v: Verification) -> list[str]:
    if v.document_type == "selfie":
        return required_media(v)
    extra = ["document_back"] + ([] if "selfie" in required_media(v) else ["selfie"])
    return required_media(v) + extra


def purge_media(db: Session, v: Verification) -> None:
    for m in list(v.media):
        storage.delete(m.path)
        db.delete(m)
    v.media_purged = True


def delete_entirely(db: Session, v: Verification, actor: str) -> None:
    """Tests only: remove the verification itself, its images and data. The
    audit trail keeps one line saying it existed."""
    purge_media(db, v)
    for b in db.scalars(select(BlockedFace).where(BlockedFace.verification_id == v.id)):
        db.delete(b)  # a face blocked from a test goes with the test
    audit(db, actor, "test.deleted", v.id)
    db.delete(v)


def erase(db: Session, v: Verification, actor: str) -> None:
    """Right-to-erasure: remove images, biometrics and extracted PII, keep the audit trail."""
    purge_media(db, v)
    v.claimed = v.result = v.face_embedding = v.doc_number_hash = v.feedback = None
    v.status = "deleted"
    audit(db, actor, "verification.erased", v.id)


def _details_differ(a: dict, b: dict) -> bool:
    from rapidfuzz import fuzz
    if a.get("date_of_birth") and b.get("date_of_birth") and a["date_of_birth"] != b["date_of_birth"]:
        return True
    na, nb = (a.get("full_name") or "").upper(), (b.get("full_name") or "").upper()
    return bool(na and nb and fuzz.token_set_ratio(na, nb) < 80)


def _sanctions_check(extracted: dict) -> dict | None:
    """People only (identity and driver documents with a name)."""
    if not get_settings().sanctions_enabled or extracted.get("document_category") == "vehicle":
        return None
    if not extracted.get("full_name"):
        return None
    if not sanctions.entries():
        return check("sanctions", "skipped", "sanctions_list_unavailable")
    hits = sanctions.screen(extracted["full_name"], extracted.get("date_of_birth"))
    if hits:
        return check("sanctions", REVIEW, "sanctions_possible_match", matches=hits)
    return check("sanctions", PASS, lists=sorted({e.source for e in sanctions.entries()}))


def rescreen_all() -> int:
    """After a list update: screen every approved real verification again (BNM AML/CFT 27)."""
    n = 0
    with session_scope() as db:
        for v in db.scalars(select(Verification).where(Verification.status == "approved",
                                                       Verification.is_test.is_(False))):
            ex = (v.result or {}).get("extracted") or {}
            hits = sanctions.screen(ex.get("full_name"), ex.get("date_of_birth")) if ex.get("full_name") else []
            if hits:
                v.status, v.decided_by = "review", "sanctions_rescreen"
                v.reasons = list(v.reasons or []) + ["sanctions_possible_match"]
                v.result = {**v.result, "checks": v.result.get("checks", []) +
                            [check("sanctions", REVIEW, "sanctions_possible_match", matches=hits, rescreen=True)]}
                audit(db, "system", "sanctions.rescreen_hit", v.id)
                db.flush()
                webhooks.notify(v, v.client)
                n += 1
    return n


def blocked_face(db: Session, embedding: np.ndarray | None) -> dict | None:
    """A match against the blocklist, across all clients."""
    from .db import BlockedFace
    if embedding is None:
        return None
    s = get_settings()
    best = None
    for b in db.scalars(select(BlockedFace)):
        sim = facelib.similarity(embedding, np.frombuffer(b.embedding, np.float32))
        if sim >= s.duplicate_face_threshold and (best is None or sim > best[0]):
            best = (sim, b)
    if best:
        return {"blocked_id": best[1].id, "similarity": round(best[0], 4), "reason": best[1].reason}
    return None


def _duplicates(db: Session, v: Verification, embedding: np.ndarray | None, doc_hash: str | None,
                details: dict | None = None) -> dict:
    s = get_settings()
    q = select(Verification).where(Verification.client_id == v.client_id, Verification.id != v.id,
                                   Verification.status.in_(("approved", "review")),
                                   Verification.is_test.is_(bool(v.is_test)))
    hits: list[str] = []
    face_hits: list[str] = []  # the same face on another user's APPROVED verification (same document or not)
    code = None
    for other in db.scalars(q):
        if v.external_ref and other.external_ref == v.external_ref:
            continue  # same user re-verifying
        if doc_hash and other.doc_number_hash == doc_hash:
            hits.append(other.id)
            # The same ID number with a different name or date of birth: an edited copy.
            if details and _details_differ(details, (other.result or {}).get("extracted") or {}):
                code = "document_details_changed"
            elif code != "document_details_changed":
                code = "duplicate_document"
        same_face = (embedding is not None and bool(other.face_embedding) and
                     facelib.similarity(embedding, np.frombuffer(other.face_embedding, np.float32)) >= s.duplicate_face_threshold)
        if same_face:
            if other.status == "approved":
                face_hits.append(other.id)  # only a face a decision stands behind can stop a sign-up
            if other.id not in hits:
                hits.append(other.id)
                code = code or "duplicate_face"
    # the same photo already used by someone else (resized or recompressed counts)
    mine = {m.kind: m.phash for m in v.media if m.phash}
    if mine:
        others = (select(Media.phash, Media.kind, Verification.id, Verification.external_ref)
                  .join(Verification, Media.verification_id == Verification.id)
                  .where(Verification.client_id == v.client_id, Verification.id != v.id,
                         Verification.is_test.is_(bool(v.is_test)), Media.phash.is_not(None)))
        if v.is_test:
            # Test runs: only pictures of checks still approved or in review, like the document
            # and face checks, so a rejected or unfinished earlier test never stops the next one.
            # Real checks look at every status: a photo from a rejected attempt must still flag.
            others = others.where(Verification.status.in_(("approved", "review")))
        for ph, kind, oid, oref in db.execute(others).all():
            if v.external_ref and oref == v.external_ref:
                continue
            if any(integrity.hamming(ph, h) <= integrity.SAME_IMAGE for h in mine.values()):
                if oid not in hits:
                    hits.append(oid)
                code = code or "image_reused"
    if hits:
        return check("duplicate", REVIEW, code, matches=hits[:10], face_matches=face_hits[:10])
    return check("duplicate", PASS)


def forget_test_matches(db: Session, v: Verification, actor: str) -> dict:
    """Remove entirely every other TEST verification of the same app whose document number,
    face or picture matches this test, whatever its status and whoever it was for
    (the override of a stopped test run). A real verification is never looked at."""
    s = get_settings()
    mine = [m.phash for m in v.media if m.phash]
    face = np.frombuffer(v.face_embedding, np.float32) if v.face_embedding else None
    deleted: list[dict] = []
    skipped: list[str] = []
    q = select(Verification).where(Verification.client_id == v.client_id, Verification.id != v.id,
                                   Verification.is_test.is_(True), Verification.status != "deleted")
    for other in list(db.scalars(q)):
        by = []
        if v.doc_number_hash and other.doc_number_hash == v.doc_number_hash:
            by.append("document")
        if face is not None and other.face_embedding and facelib.similarity(
                face, np.frombuffer(other.face_embedding, np.float32)) >= s.duplicate_face_threshold:
            by.append("face")
        if mine and any(integrity.hamming(m.phash, h) <= integrity.SAME_IMAGE
                        for m in other.media if m.phash for h in mine):
            by.append("image")
        if not by:
            continue
        if other.status == "processing":
            skipped.append(other.id)  # it would finish after being erased: call again shortly
            continue
        deleted.append({"id": other.id, "matched": by})
        delete_entirely(db, other, actor)
    audit(db, actor, "test.matches_forgotten", v.id, str(len(deleted)))
    return {"deleted": deleted, "count": len(deleted), "skipped_processing": skipped}


def default_approval_mode() -> str:
    """For an app (or an old verification) with no approval mode of its own."""
    return "strict" if get_settings().auto_approve else "manual"


def enrolled_verification(db: Session, client_id: str, external_ref: str | None, *, test: bool) -> Verification | None:
    """The face on record for this user: their latest approved IDENTITY
    verification with a face, else (no ID on record) the live selfie the app
    enrolled as their record (checks selfie_only with enrol). An ordinary
    selfie check never becomes the record. Test and real checks are kept
    apart: a test check only matches a test record, a real one a real record."""
    if not external_ref:
        return None
    base = select(Verification).where(Verification.client_id == client_id, Verification.external_ref == external_ref,
                                      Verification.status == "approved", Verification.face_embedding.is_not(None),
                                      Verification.is_test.is_(bool(test)))
    by_id = db.scalars(base.where(Verification.document_type != "selfie")
                       .order_by(Verification.completed_at.desc()).limit(1)).first()
    if by_id is not None:
        return by_id
    return db.scalars(base.where(Verification.document_type == "selfie", Verification.checks == "selfie_enrol")
                      .order_by(Verification.completed_at.desc()).limit(1)).first()


def record_check(db: Session, v: Verification, embedding: np.ndarray | None) -> dict | None:
    """An ID check for a user who already has a face on record: is the new selfie
    the same person? A different face goes to a person (an account taken over,
    or someone else's ID)."""
    if v.document_type == "selfie" or embedding is None or not v.external_ref:
        return None
    rec = enrolled_verification(db, v.client_id, v.external_ref, test=bool(v.is_test))
    if rec is None or rec.id == v.id:
        return None
    s = get_settings()
    sim = facelib.similarity(embedding, np.frombuffer(rec.face_embedding, np.float32))
    detail = {"similarity": round(sim, 4), "threshold": s.face_match_threshold, "record": rec.id,
              "record_from": "selfie" if rec.document_type == "selfie" else "id"}
    if sim >= s.face_match_threshold:
        return check("record_match", PASS, **detail)
    if sim >= s.face_review_threshold:
        return check("record_match", REVIEW, "record_face_uncertain", **detail)
    return check("record_match", REVIEW, "record_face_mismatch", **detail)


def enrolled_face(db: Session, client_id: str, external_ref: str | None, *, test: bool) -> np.ndarray | None:
    v = enrolled_verification(db, client_id, external_ref, test=test)
    return np.frombuffer(v.face_embedding, dtype=np.float32).copy() if v is not None else None


def process(verification_id: str) -> None:
    with _process_lock:
        try:
            _process(verification_id)
        except Exception:  # noqa: BLE001
            log.exception("processing crashed for %s", verification_id)


def _process(verification_id: str) -> None:
    with session_scope() as db:
        v = db.get(Verification, verification_id)
        if v is None or v.status != "processing":
            return
        media = {m.kind: storage.load(m.path, m.id) for m in v.media}
        enrolled = enrolled_face(db, v.client_id, v.external_ref, test=bool(v.is_test)) if v.document_type == "selfie" else None
        args = (v.document_type, v.country, v.claimed, v.liveness_challenge if v.require_liveness else None, enrolled,
                v.approval_mode or default_approval_mode(),
                face_needed(v))

    error = None
    outcome = None
    try:
        outcome = runner.run(media, *args)
    except images.ImageError:
        error = ("rejected", "unreadable_image")
    except Exception:  # noqa: BLE001
        log.exception("pipeline error for %s", verification_id)
        error = ("review", "processing_error")

    with session_scope() as db:
        v = db.get(Verification, verification_id)
        if v is None or v.status != "processing":
            return
        if outcome is None:
            v.status, v.reasons = error[0], [error[1]]
            v.result = {"checks": [], "extracted": {}, "scores": {}}
        else:
            doc_hash = None
            if outcome.document_number:
                kind = outcome.extracted.get("document_type") or v.document_type
                doc_hash = crypto.keyed_hash(f"{kind}:{''.join(outcome.document_number.upper().split())}")
            if v.is_test and v.client is not None and v.client.test_skip_duplicates:
                dup = check("duplicate", "skipped", "test_duplicates_off")  # the app's own test setting
            else:
                dup = _duplicates(db, v, outcome.selfie_embedding, doc_hash, outcome.extracted)
            status, reasons = outcome.status, list(outcome.reasons)
            if dup["status"] == REVIEW and status != "rejected":
                reasons.append(dup["code"])
                status = "review"
            # The app asked for a face already on another of its users to stop the sign-up.
            if (v.duplicate_face == "reject" and dup["status"] == REVIEW and dup["detail"].get("face_matches")):
                dup = {**dup, "status": "fail"}
                status = "rejected"
                reasons = [r for r in reasons if r not in ("manual_approval_required", "duplicate_face")] + ["duplicate_face"]
            blocked = None if v.is_test else blocked_face(db, outcome.selfie_embedding)
            extra = [dup]
            rec = record_check(db, v, outcome.selfie_embedding)
            if rec is not None:
                extra.append(rec)
                if rec["status"] == REVIEW and status != "rejected":
                    reasons = [r for r in reasons if r != "manual_approval_required"] + [rec["code"]]
                    status = "review"
            if v.document_type == "selfie":
                ev = enrolled_verification(db, v.client_id, v.external_ref, test=bool(v.is_test))
                outcome.extracted["enrolled_from"] = None if ev is None or ev.id == v.id else (
                    "selfie" if ev.document_type == "selfie" else "id")
                if v.checks == "selfie_enrol" and outcome.extracted["enrolled_from"] is None:
                    outcome.extracted["enrolment"] = True  # this selfie becomes the record once approved
            if blocked:
                extra.append(check("blocklist", "fail", "face_blocklisted", **blocked))
                status = "rejected"
                reasons = ["face_blocklisted"] + [r for r in reasons if r != "manual_approval_required"]
            v.status, v.reasons = status, reasons
            scr = _sanctions_check(outcome.extracted) if not v.is_test else None
            if scr:
                extra.append(scr)
                if scr["status"] == REVIEW and status == "approved":
                    status = "review"
                if scr["status"] == REVIEW:
                    reasons.append(scr["code"])
            v.result = {"checks": outcome.checks + extra, "extracted": outcome.extracted, "scores": outcome.scores,
                        "engine_version": _engine_version()}
            v.doc_number_hash = doc_hash
            if outcome.selfie_embedding is not None:
                v.face_embedding = outcome.selfie_embedding.astype(np.float32).tobytes()
        v.decided_by = "auto"
        v.completed_at = utcnow()
        audit(db, "system", f"verification.{v.status}", v.id, ",".join(v.reasons or []))
        db.flush()
        image_for = None
        if v.is_test:
            from . import tryit
            image_for = tryit.snapshot(db, v)
        webhooks.notify(v, v.client)
    if image_for:  # a Try it camera run that asked for the GET.image picture
        from . import tryit
        tryit.start_image_job(image_for)


def housekeeping() -> None:
    """Expire abandoned sessions, enforce retention, refresh the sanctions list."""
    s = get_settings()
    try:
        if sanctions.refresh():
            hits = rescreen_all()
            log.info("sanctions list updated; %d verification(s) sent to review", hits)
    except Exception:  # noqa: BLE001
        log.exception("sanctions refresh failed")
    try:
        from . import csca
        if get_settings().csca_auto_update and csca.due():
            out = csca.refresh()
            if out.get("changed"):
                log.info("country certificates updated to the %s list", out.get("issued"))
    except Exception as exc:  # noqa: BLE001 - offline or the BSI page changed: try again next time
        log.warning("country certificate update failed: %s", exc)
    now = utcnow()
    with session_scope() as db:
        stale = select(Verification).where(Verification.status == "created",
                                           Verification.created_at < now - timedelta(minutes=s.session_ttl_minutes))
        for v in db.scalars(stale):
            purge_media(db, v)
            v.status = "expired"
            audit(db, "system", "verification.expired", v.id)
        if s.test_retention_hours > 0:
            old_tests = select(Verification).where(Verification.is_test.is_(True),
                                                   Verification.created_at < now - timedelta(hours=s.test_retention_hours))
            for v in db.scalars(old_tests):
                delete_entirely(db, v, "system")
            from . import tryit
            tryit.purge_files(db, now - timedelta(hours=s.test_retention_hours))
        if s.retention_days > 0:
            # never before the improvement set's days are over
            keep = max(s.retention_days, s.improvement_days)
            old = select(Verification).where(Verification.media_purged.is_(False),
                                             Verification.status.in_(("approved", "rejected")),
                                             Verification.completed_at < now - timedelta(days=keep))
            for v in db.scalars(old):
                purge_media(db, v)
                audit(db, "system", "media.purged", v.id)


def resume_interrupted() -> list[str]:
    """Verifications left in 'processing' by a restart."""
    with session_scope() as db:
        return list(db.scalars(select(Verification.id).where(Verification.status == "processing")))
