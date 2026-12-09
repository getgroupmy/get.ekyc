"""Runs every check for one verification and produces the decision."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from ..config import get_settings


def compat_scale(cosine: float, threshold: float) -> float:
    """0..1 on face-server's scale: the threshold shows as 0.80."""
    if cosine >= threshold:
        return 0.8 + (cosine - threshold) / (1 - threshold) * 0.2
    return max(0.0, cosine / threshold * 0.8)
from . import catalog, document, images, integrity, liveness
from . import face as facelib
from .checks import FAIL, PASS, REVIEW, SKIPPED, auto_approval, check, overall


# What a selfie-quality issue is for: a face match that can be trusted. Once liveness passed
# and the match passed (not in the uncertain band), these no longer need a person: the check
# passes with a warning. A face too small, no face or more than one face still count.
SOFT_SELFIE_ISSUES = {"face_blurry", "face_too_dark", "face_overexposed", "head_turned", "head_tilted",
                      "head_up_or_down", "face_unclear"}


def _soften_selfie_quality(checks: list[dict]) -> None:
    by = {c["name"]: c for c in checks}
    q = by.get("selfie_quality")
    if not q or q["code"] != "selfie_quality_low":
        return
    issues = set(q["detail"].get("issues") or [])
    if not issues or not issues <= SOFT_SELFIE_ISSUES:
        return
    if by.get("face_match", {}).get("status") != PASS or by.get("liveness", {}).get("status") != PASS:
        return
    q.update(status=PASS, code=None)
    q["detail"]["warning"] = "selfie_quality_low"


def _chip(media: dict[str, bytes], doc, checks: list[dict]):  # noqa: ANN001
    """The passport chip, when the phone read it: passive authentication, its
    MRZ against the printed one, and its photo (returned as (embedding, px)
    when the chip is authentic, to match the selfie against)."""
    if "chip" not in media:
        return None
    import json

    from . import chip as chiplib
    s = get_settings()
    try:
        r = chiplib.read(json.loads(media["chip"]), s.csca_dir or s.data_dir / "csca")
    except (chiplib.ChipError, ValueError) as exc:
        checks.append(check("chip", REVIEW, "chip_unreadable", problem=str(exc)[:200]))
        return None
    detail = {"hash_algorithm": r.hash_algorithm, "issuer_country": r.issuer_country,
              "issuer_trusted": r.issuer_trusted, "bad_groups": r.bad_groups}
    if not r.hashes_ok:
        checks.append(check("chip", FAIL, "chip_data_altered", **detail))
        return None
    if not r.signature_ok:
        checks.append(check("chip", FAIL, "chip_signature_invalid", problem=r.problem, **detail))
        return None
    printed = doc.extracted.get("document_number")
    on_chip = (r.mrz or {}).get("document_number")
    if not r.mrz or not r.mrz.get("valid"):
        checks.append(check("chip", REVIEW, "chip_unreadable", problem="DG1", **detail))
        return None
    if printed and on_chip and printed.replace("<", "") != on_chip.replace("<", ""):
        checks.append(check("chip", FAIL, "chip_mrz_mismatch", **detail))
        return None
    if r.issuer_trusted is None:
        checks.append(check("chip", SKIPPED, "chip_issuer_not_checked", **detail))
    elif not r.issuer_trusted:
        checks.append(check("chip", REVIEW, "chip_issuer_unknown", **detail))
    else:
        checks.append(check("chip", PASS, **detail))
        # the chip's details are the document's own: fill what the photo missed
        for k in ("document_number", "full_name", "surname", "given_names", "nationality", "date_of_birth", "sex",
                  "expiry_date", "issuing_country"):
            if r.mrz.get(k):
                doc.extracted[k] = r.mrz[k]
        doc.extracted["chip_verified"] = True
        if r.face is not None:
            faces = facelib.detect(r.face)
            if faces:
                return facelib.embed(r.face, faces[0]), int(min(faces[0].box[2], faces[0].box[3]))
    return None


@dataclass
class Outcome:
    status: str
    reasons: list[str]
    checks: list[dict]
    extracted: dict
    scores: dict
    selfie_embedding: np.ndarray | None
    document_number: str | None


def run(media: dict[str, bytes], document_type: str, country: str | None, claimed: dict | None,
        challenge: list[str] | None, enrolled: np.ndarray | None = None, approval: str = "strict",
        face_needed: bool = True) -> Outcome:
    """`enrolled`: for document_type "selfie" (no document), the face from the
    person's latest approved identity verification, to match the selfie against.
    `face_needed` False: the document alone is checked (the console's ID-only test)."""
    s = get_settings()
    checks: list[dict] = []
    scores: dict = {}

    def img(kind: str) -> np.ndarray | None:
        return images.decode(media[kind]) if kind in media else None

    front, back, selfie = img("document_front"), img("document_back"), img("selfie")
    selfie_only = document_type == "selfie"
    three = liveness.is_three_step(challenge)
    if selfie_only:
        # No document: the person's own face, live, against the one enrolled (if any).
        doc = document.DocumentResult()
        doc.extracted = {"document_type": "selfie", "document_category": "selfie", "enrolled": enrolled is not None}
        doc.face_embedding = enrolled
        needs_selfie = True
    else:
        assert front is not None
        doc = document.analyze(front, back, document_type, country, claimed)
        checks += doc.checks
        chip_face = _chip(media, doc, checks)
        if chip_face is not None:
            doc.face_embedding, doc.portrait_px = chip_face  # the chip's own photo is the one to match
        meta = catalog.TYPES.get(doc.extracted.get("document_type", document_type))
        needs_selfie = bool(meta and meta.needs_selfie) and face_needed

    # liveness frames (decoded once, used three ways) ---------------------------
    frames = [] if three else [images.decode(media[f"liveness_{i + 1}"]) for i in range(len(challenge or []))
                               if f"liveness_{i + 1}" in media]
    center_frame = None
    if challenge and not three and len(frames) == len(challenge) and "center" in challenge:
        img_c = frames[challenge.index("center")]
        fc = facelib.detect(img_c)
        center_frame = (img_c, fc[0]) if fc else None
    elif three and "portrait" in media:
        # the step-back photo is a second straight-on, live sample of the face: the selfie
        # alone matched the same person's ID at 0.23, 0.41 and 0.59 in three real runs
        img_c = images.decode(media["portrait"])
        fc = facelib.detect(img_c)
        center_frame = (img_c, fc[0]) if fc else None

    # selfie ------------------------------------------------------------------
    selfie_emb = None
    faces = facelib.detect(selfie) if selfie is not None else []
    if selfie is None:
        if needs_selfie:
            checks.append(check("selfie_quality", REVIEW, "selfie_missing"))
    elif not faces:
        checks.append(check("selfie_quality", FAIL, "selfie_no_face"))
    else:
        main = faces[0]
        selfie_emb = facelib.embed(selfie, main)
        fq = facelib.quality(selfie, main)
        scores["selfie_quality"] = fq
        detail = {"face_area_ratio": round(main.area_ratio, 3), **{k: v for k, v in fq.items() if k != "issues"}}
        if main.area_ratio < 0.03:
            checks.append(check("selfie_quality", FAIL, "selfie_face_too_small", **detail))
        elif len(faces) > 1 and faces[1].area_ratio > 0.3 * main.area_ratio:
            checks.append(check("selfie_quality", REVIEW, "selfie_multiple_faces", **detail))
        elif fq["issues"]:
            checks.append(check("selfie_quality", REVIEW, "selfie_quality_low", issues=fq["issues"], **detail))
        else:
            checks.append(check("selfie_quality", PASS, **detail))
        # the anti-spoof model is for close-up faces: the step-back photo is left out of it
        passive = liveness.passive([(selfie, main)] + ([center_frame] if center_frame and not three else []))
        if passive:
            if "margin" in passive["detail"]:
                scores["liveness_margin"] = passive["detail"]["margin"]
            checks.append(passive)

    # selfie vs document portrait -----------------------------------------------
    if selfie_emb is not None and doc.face_embedding is not None:
        sim = facelib.similarity(selfie_emb, doc.face_embedding)
        source = "selfie"
        if center_frame is not None:  # the straight-on liveness frame is a second, live sample
            sim_c = facelib.similarity(facelib.embed(*center_frame), doc.face_embedding)
            if sim_c > sim:
                sim, source = sim_c, "liveness_frame"
        scores["face_match"] = round(sim, 4)
        scores["face_score"] = round(100 * compat_scale(sim, s.face_match_threshold))
        detail = {"similarity": round(sim, 4), "threshold": s.face_match_threshold, "best_of": source,
                  "id_photo_px": doc.portrait_px,
                  "id_photo": "enrolled" if selfie_only else "chip" if doc.extracted.get("chip_verified") else "printed"}
        copy = None if selfie_only else integrity.selfie_copy_check(facelib.similarity(selfie_emb, doc.face_embedding))
        if copy:
            checks.append(copy)
        if sim >= s.face_match_threshold:
            checks.append(check("face_match", PASS, **detail))
        elif sim >= s.face_review_threshold:
            checks.append(check("face_match", REVIEW, "face_match_uncertain", **detail))
        else:
            checks.append(check("face_match", FAIL, "face_mismatch", **detail))
    elif selfie_only and selfie_emb is not None:
        checks.append(check("face_match", SKIPPED, "no_enrolled_face"))  # nobody verified under this external_ref yet
    elif needs_selfie or selfie is not None:
        checks.append(check("face_match", SKIPPED, "face_missing"))

    # active liveness --------------------------------------------------------------
    if three:
        checks += liveness.three_step(selfie, selfie_emb, img("liveness_move"), img("portrait"), challenge)
    elif challenge:
        checks.append(liveness.active(frames, challenge, selfie_emb))

    checks.append(integrity.edited_check(media))
    _soften_selfie_quality(checks)
    # Whether a clean result is approved without a person is the app's approval mode (strict /
    # standard / manual), decided just below; the server-wide EKYC_AUTO_APPROVE only sets the
    # default mode for an app that never chose one (see default_approval_mode).
    status, reasons = overall(checks, True)
    if status == "approved":
        gate = auto_approval(checks, doc.extracted, approval, face=selfie_only or face_needed)
        checks.append(gate)
        if gate["status"] != PASS:
            status, reasons = "review", [gate["code"]]
    return Outcome(status, reasons, checks, doc.extracted, scores, selfie_emb, doc.document_number)
