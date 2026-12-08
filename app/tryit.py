"""The console's Try it: saved results, the face-only test, and the GET.image test.

Every Try it run leaves a TryResult: what was tested (face, ID, or face + ID)
and how it came out. The test verification itself is deleted after
test_retention_hours; the result's summary stays until someone deletes it, its
photos go at the same time as the test run.

GET.image test: the selfie is sent to GET.image with the same preset GET.ride
uses for its AI profile picture (professional_portrait), and the picture that
comes back is compared with the selfie, as GET.ride does before using it. The
owner connects GET.image in the console (address + this server's own app key);
the key is kept encrypted and never shown again.
"""
from __future__ import annotations

import base64
import json
import logging
import secrets
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

import cv2
import httpx
import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import crypto, storage
from .config import get_settings
from .db import TryResult, Verification, session_scope

log = logging.getLogger(__name__)

MODES = ("face", "id", "face_id")
PRESET = "professional_portrait"  # what GET.ride asks GET.image for
POLL_S = 4
JOB_LIMIT_S = 15 * 60
MIN_SCORE = 80  # GET.ride uses a picture only when the face check scores at least this (0-100)


def new_id() -> str:
    return "try_" + secrets.token_hex(10)


# --- files ------------------------------------------------------------------------------------
def save_file(r: TryResult, name: str, data: bytes) -> None:
    files = dict(r.files or {})
    files[name] = storage.save(r.id, f"{r.id}-{name}", data)
    r.files = files


def load_file(r: TryResult, name: str) -> bytes | None:
    rel = (r.files or {}).get(name)
    if not rel:
        return None
    try:
        return storage.load(rel, f"{r.id}-{name}")
    except FileNotFoundError:
        return None


def delete_files(r: TryResult) -> None:
    for rel in (r.files or {}).values():
        try:
            storage.delete(rel)
        except Exception:  # noqa: BLE001 - already gone
            pass
    r.files = {}


def purge_files(db: Session, before: datetime) -> None:
    """Photos are kept as long as test runs are; the summaries stay."""
    for r in db.scalars(select(TryResult).where(TryResult.created_at < before, TryResult.files.is_not(None))):
        if r.files:
            delete_files(r)


# --- summaries --------------------------------------------------------------------------------
DOC_CHECKS = ("document_detected", "document_quality", "document_data", "document_fields", "mrz", "chip",
              "document_integrity", "document_expiry", "claimed_match", "duplicate")


def _short(c: dict) -> dict:
    out = {"name": c.get("name"), "status": c.get("status"), "code": c.get("code")}
    d = c.get("detail") or {}
    for k in ("similarity", "threshold", "margin", "issues", "missing", "warning"):
        if k in d:
            out[k] = d[k]
    return out


def snapshot(db: Session, v: Verification) -> str | None:
    """Copy a finished test verification's outcome into its saved result.
    For a camera run (the app's own capture page), the photos taken are kept
    with the result, a face-only run is also matched with its reference photo,
    and the result id is returned when the GET.image picture is still to make."""
    r = db.scalar(select(TryResult).where(TryResult.verification_id == v.id))
    if r is None or v.status in ("created", "processing"):
        return None
    live = (r.summary or {}).get("live") or bool((r.image_job or {}).get("status") == "after_capture")
    res = v.result or {}
    checks = [_short(c) for c in res.get("checks", [])]
    doc = [c for c in checks if c["name"] not in ("selfie_quality", "face_match", "passive_liveness", "liveness",
                                                    "portrait", "selfie_copy", "auto_approval")]
    worst = "fail" if any(c["status"] == "fail" for c in doc) else "review" if any(
        c["status"] == "review" for c in doc) else "pass"
    r.status = v.status
    r.summary = {"verification_status": v.status, "reasons": v.reasons or [], "checks": checks,
                 "document_verdict": worst if r.mode != "face" else None,
                 "scores": {k: val for k, val in (res.get("scores") or {}).items() if k in ("face_match", "face_score")},
                 "extracted": res.get("extracted") or {}, "live": live}
    if not live:
        return None
    for m in v.media:  # the photos the camera took, kept with the result
        if m.kind in ("selfie", "portrait", "document_front", "document_back") and m.kind not in (r.files or {}):
            try:
                save_file(r, m.kind, storage.load(m.path, m.id))
            except FileNotFoundError:
                pass
    if r.mode == "face":
        sel, ref = load_file(r, "selfie"), load_file(r, "reference")
        if sel is not None and ref is not None:
            try:
                r.summary = {**r.summary, "face_test": face_test(sel, ref)}
            except Exception as exc:  # noqa: BLE001
                r.summary = {**r.summary, "face_test": {"status": "fail", "code": "unreadable", "error": str(exc)[:120]}}
    if (r.image_job or {}).get("status") == "after_capture":
        if load_file(r, "portrait") or load_file(r, "selfie"):
            r.image_job = {"status": "sending", "started_at": time.time()}
            return r.id
        r.image_job = {"status": "failed", "error": "no selfie was taken"}
    return None


# --- the face-only test (1:1, synchronous) ----------------------------------------------------
def face_test(selfie: bytes, reference: bytes) -> dict:
    """The selfie against a reference photo (an ID photo, an older selfie): faces
    found, their quality, the match, and the anti-spoof score of the selfie."""
    from .pipeline import face as facelib
    from .pipeline import images, liveness
    from .routers.compat import display_score
    s = get_settings()
    a, b = images.decode(selfie), images.decode(reference)
    fa, fb = facelib.detect(a), facelib.detect(b)
    out: dict = {"faces": {"selfie": len(fa), "reference": len(fb)}}
    if not fa or not fb:
        out["status"] = "fail"
        out["code"] = "no_face"
        out["missing"] = "both" if not fa and not fb else "selfie" if not fa else "reference"
        return out
    out["quality"] = {"selfie": facelib.quality(a, fa[0]), "reference": facelib.quality(b, fb[0])}
    cos = facelib.similarity(facelib.embed(a, fa[0]), facelib.embed(b, fb[0]))
    out["similarity"] = round(cos, 4)
    out["score"] = round(100 * display_score(cos, s.face_match_threshold))
    out["threshold"] = s.face_match_threshold
    out["status"] = "pass" if cos >= s.face_match_threshold else "review" if cos >= s.face_review_threshold else "fail"
    passive = liveness.passive([(a, fa[0])])
    if passive:
        out["passive_liveness"] = _short(passive)
    return out


# --- GET.image connection ---------------------------------------------------------------------
FILE = "get_image.json"


@dataclass
class ImageConfig:
    url: str = ""  # https://image.example
    key: str = ""  # this server's app key on GET.image; encrypted on disk, never returned


def _path() -> Path:
    return get_settings().data_dir / FILE


def load_config() -> ImageConfig:
    p = _path()
    if not p.exists():
        return ImageConfig()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        key = crypto.decrypt(base64.b64decode(raw["key_enc"]), b"get-image").decode() if raw.get("key_enc") else ""
        return ImageConfig(url=raw.get("url", ""), key=key)
    except Exception:  # noqa: BLE001
        log.exception("GET.image: the saved setting could not be read")
        return ImageConfig()


def save_config(cfg: ImageConfig) -> None:
    url = cfg.url.strip().rstrip("/")
    if url and not url.lower().startswith("https://"):
        raise ValueError("the address must start with https://")
    out = {"url": url, "key_enc": base64.b64encode(crypto.encrypt(cfg.key.encode(), b"get-image")).decode() if cfg.key else ""}
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(out), encoding="utf-8")
    tmp.replace(p)


def public_config() -> dict:
    cfg = load_config()
    out = asdict(cfg)
    out["has_key"] = bool(out.pop("key"))
    out["ready"] = bool(cfg.url and cfg.key)
    return out


def health(cfg: ImageConfig) -> dict:
    t = time.perf_counter()
    try:
        r = httpx.get(cfg.url + "/health", timeout=8)
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        return {"ok": r.status_code == 200, "status": r.status_code, "detail": body,
                "ms": round((time.perf_counter() - t) * 1000)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:200], "ms": round((time.perf_counter() - t) * 1000)}


def _set_job(rid: str, **fields) -> None:  # noqa: ANN003
    with session_scope() as db:
        r = db.get(TryResult, rid)
        if r is not None:
            r.image_job = {**(r.image_job or {}), **fields}


def start_image_job(rid: str) -> bool:
    """Send the result's selfie to GET.image in the background. False when there is no selfie (any more)."""
    with session_scope() as db:
        r = db.get(TryResult, rid)
        # The step-back portrait when the camera took one (head and shoulders, as
        # GET.ride's sign-up sends it), else the selfie.
        selfie = (load_file(r, "portrait") or load_file(r, "selfie")) if r else None
        if r is None or selfie is None:
            return False
        r.image_job = {"status": "sending", "started_at": time.time()}
    threading.Thread(target=_image_job, args=(rid, selfie), daemon=True, name=f"get-image-{rid}").start()
    return True


def _image_job(rid: str, selfie: bytes) -> None:
    cfg = load_config()
    if not (cfg.url and cfg.key):
        _set_job(rid, status="failed", error="GET.image is not connected (System → GET.image)")
        return
    auth = {"Authorization": f"Bearer {cfg.key}"}
    t0 = time.monotonic()
    job = None
    try:
        with httpx.Client(timeout=30) as http:
            r = http.post(cfg.url + "/v1/jobs", headers=auth, data={"preset": PRESET},
                          files={"image": ("selfie.jpg", selfie, "image/jpeg")})
            if r.status_code != 202:
                _set_job(rid, status="failed", error=f"GET.image refused the photo: HTTP {r.status_code} {r.text[:150]}")
                return
            job = r.json().get("id")
            _set_job(rid, status="queued", job_id=job)
            while time.monotonic() - t0 < JOB_LIMIT_S:
                time.sleep(POLL_S)
                st = http.get(f"{cfg.url}/v1/jobs/{job}", headers=auth)
                state = st.json().get("status") if st.status_code == 200 else f"http_{st.status_code}"
                if state in ("queued", "running"):
                    _set_job(rid, status=state)
                    continue
                if state != "succeeded":
                    _set_job(rid, status="failed", error=f"GET.image job {state}: {st.text[:150]}")
                    return
                img = http.get(f"{cfg.url}/v1/jobs/{job}/image", headers=auth)
                if img.status_code != 200:
                    _set_job(rid, status="failed", error=f"result not available: HTTP {img.status_code}")
                    return
                verdict = _compare(selfie, img.content)
                with session_scope() as db:
                    row = db.get(TryResult, rid)
                    if row is not None:
                        save_file(row, "passport", img.content)
                        row.image_job = {**(row.image_job or {}), "status": "done",
                                         "seconds": round(time.monotonic() - t0), **verdict}
                return
            _set_job(rid, status="failed", error="GET.image did not finish within 15 minutes")
    except Exception as exc:  # noqa: BLE001
        log.warning("GET.image test %s failed: %s", rid, exc)
        _set_job(rid, status="failed", error=str(exc)[:200])
    finally:
        if job:  # GET.image keeps nothing once we have the picture
            try:
                httpx.delete(f"{cfg.url}/v1/jobs/{job}", headers=auth, timeout=10)
            except Exception:  # noqa: BLE001
                pass


def _compare(selfie: bytes, picture: bytes) -> dict:
    """Is the picture still the same person? The same check GET.ride makes
    before it uses one (score 0-100, used from 80)."""
    from .pipeline import face as facelib
    from .routers.compat import display_score
    s = get_settings()
    a = cv2.imdecode(np.frombuffer(selfie, np.uint8), cv2.IMREAD_COLOR)
    b = cv2.imdecode(np.frombuffer(picture, np.uint8), cv2.IMREAD_COLOR)
    if a is None or b is None:
        return {"face": "unreadable"}
    fa, fb = facelib.detect(a), facelib.detect(b)
    if not fa or not fb:
        return {"face": "no_face", "missing": "selfie" if not fa else "picture"}
    cos = facelib.similarity(facelib.embed(a, fa[0]), facelib.embed(b, fb[0]))
    score = round(100 * display_score(cos, s.face_match_threshold))
    h, w = b.shape[:2]
    x, y, fw, fh = fb[0].box
    return {"face": "match" if cos >= s.face_match_threshold else "no_match", "score": score,
            "similarity": round(cos, 4), "usable_by_get_ride": score >= MIN_SCORE,
            "picture_px": [w, h], "face_height_share": round(fh / h, 3)}


def view(r: TryResult) -> dict:
    return {"id": r.id, "created_at": r.created_at.isoformat() + "Z", "actor": r.actor, "mode": r.mode,
            "client_id": r.client_id, "verification_id": r.verification_id, "status": r.status,
            "summary": r.summary, "files": sorted((r.files or {}).keys()), "image_job": r.image_job}
