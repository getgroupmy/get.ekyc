from __future__ import annotations

import re
from datetime import date
from datetime import datetime as datetime_
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl, field_validator

from .config import get_settings as _settings
from .db import Verification
from .reasons import describe

from .pipeline.catalog import TYPES as _TYPES

# "selfie": no document, only the person's face, live (three-step liveness),
# matched against the face from their latest approved identity verification.
DocumentType = Literal[("auto", "selfie") + tuple(_TYPES)]  # type: ignore[valid-type]


class Claimed(BaseModel):
    """What the user typed into your app; cross-checked against the document."""
    full_name: str | None = Field(default=None, max_length=200)
    document_number: str | None = Field(default=None, max_length=60)
    date_of_birth: date | None = None
    address: str | None = Field(default=None, max_length=300, description="Checked against the MyKad address")
    plate: str | None = Field(default=None, max_length=20, description="Vehicle registration number, for vehicle documents")


class Consent(BaseModel):
    """What the user agreed to in your app (PDPA: explicit consent for biometrics)."""
    version: str = Field(max_length=40, description="Your consent notice version, e.g. 2026-11")
    accepted_at: datetime_ = Field(description="When the user accepted it")
    text_sha256: str | None = Field(default=None, max_length=64, description="Hash of the notice text shown")


class CreateVerification(BaseModel):
    checks: Literal["id_selfie", "id_only", "selfie_only"] = Field(
        default="id_selfie",
        description="What to check. id_selfie (default): the ID, then a selfie with liveness, matched to the ID "
                    "photo. id_only: the ID alone, no selfie or liveness. selfie_only: a selfie with three-step "
                    "liveness and no ID, matched against the face of this external_ref's latest approved ID "
                    "check when there is one (same as document_type 'selfie').")
    enrol: bool = Field(
        default=False,
        description="selfie_only, for a user with no face on record: take this live selfie as their record "
                    "(their profile picture) instead of asking for their ID. Needs external_ref. Without it, a "
                    "selfie check for a user with no face on record becomes a full ID + selfie check.")
    document_type: DocumentType = Field(default="auto", description="auto = detect from the image")
    country: str | None = Field(default=None, pattern=r"^[A-Za-z]{3}$", description="ISO 3166-1 alpha-3, e.g. MYS")
    external_ref: str | None = Field(default=None, max_length=200, description="Your user id")
    claimed: Claimed | None = None
    require_liveness: bool | None = None
    liveness_mode: Literal["turns", "three_step"] | None = Field(
        default=None,
        description="turns (default): look straight, left and right. three_step: a still selfie, one random "
                    "move (up / down / left / right) and a step-back face-and-shoulders portrait, which you "
                    "can download as media kind 'portrait'. Always three_step for document_type 'selfie'.")
    approval_mode: Literal["strict", "standard", "manual"] | None = Field(
        default=None,
        description="When get.ekyc approves on its own, for this verification: strict (only a machine-confirmed "
                    "document + face + liveness), standard (every check clean) or manual (never). Default: your "
                    "client's setting (PUT /v1/settings), which starts as strict.")
    theme: Literal["light", "dark", "system"] | None = Field(
        default=None,
        description="Hosted page colours: light, dark, or system (the phone's own setting, the default). An app that "
                    "knows its theme when it opens the page can add ?theme=light|dark to hosted_url instead, which wins.")
    back_button_seconds: int | None = Field(
        default=None, ge=0, le=120,
        description="Hosted page, when the check is done: it tells your app at once and counts down this many "
                    "seconds before showing \"Back to the app\" (for when the app did not take over). 0 shows the "
                    "button at once. Default: your client's setting (PUT /v1/settings), which starts as 10.")
    allow_gallery: bool | None = Field(
        default=None,
        description="Hosted page: whether the person may choose the document photo from their gallery instead of "
                    "taking it live. Default: your client's setting (PUT /v1/settings), which starts as true.")
    duplicate_face: Literal["review", "reject"] | None = Field(
        default=None,
        description="When the selfie matches the face of another of your users: review (a person decides) or "
                    "reject (the sign-up is stopped, reason duplicate_face). Default: your client's setting "
                    "(PUT /v1/settings), which starts as review.")
    test: bool = Field(default=False, description="A test run: never used for duplicates, deleted after 48 h")
    consent: Consent | None = None
    redirect_url: str | None = Field(
        default=None, max_length=500,
        description="Hosted flow: where get.ekyc sends the user back when they finish or cancel. "
                    "https://… or your app's own link scheme (e.g. getride://ekyc-done).")

    @field_validator("redirect_url")
    @classmethod
    def _safe_redirect(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        m = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]{1,30})://[^\s]+$", v)
        scheme = m.group(1).lower() if m else ""
        local = re.match(r"^http://(localhost|127\.0\.0\.1)(:\d+)?(/|$)", v)
        if not m or scheme in {"javascript", "data", "file", "vbscript", "ftp", "blob"} or (scheme == "http" and not local):
            raise ValueError("redirect_url must be https://… or an app link such as getride://ekyc-done")
        return v


class CreateClient(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    webhook_url: HttpUrl | None = None


class Decision(BaseModel):
    decision: Literal["approved", "rejected"]
    note: str | None = Field(default=None, max_length=1000)


def _ts(d) -> str | None:  # noqa: ANN001
    return d.isoformat() + "Z" if d else None


def verification_out(v: Verification, required: list[str], *, admin: bool = False) -> dict:
    out = {
        "id": v.id,
        "status": v.status,
        "external_ref": v.external_ref,
        "test": bool(v.is_test),
        "checks": "selfie_only" if v.document_type == "selfie" else v.checks or "id_selfie",
        "enrol": v.checks == "selfie_enrol",
        "document_type": v.document_type,
        "country": v.country,
        "require_liveness": v.require_liveness,
        "liveness_challenge": v.liveness_challenge if v.require_liveness else None,
        "liveness_mode": (("three_step" if "portrait" in (v.liveness_challenge or []) else "turns")
                          if v.require_liveness and v.liveness_challenge else None),
        "approval_mode": v.approval_mode or ("strict" if _settings().auto_approve else "manual"),
        "duplicate_face": v.duplicate_face or "review",
        "allow_gallery": v.allow_gallery is not False,
        "back_button_seconds": 10 if v.back_button_seconds is None else v.back_button_seconds,
        "required_media": required,
        "uploaded_media": sorted(m.kind for m in v.media),
        "reasons": v.reasons or [],
        "reason_details": describe(v.reasons),
        "result": v.result,
        "decided_by": v.decided_by,
        "created_at": _ts(v.created_at),
        "submitted_at": _ts(v.submitted_at),
        "completed_at": _ts(v.completed_at),
    }
    if admin:
        out["consent"] = v.consent
        out["client"] = v.client.name
        out["claimed"] = v.claimed
        out["review_note"] = v.review_note
        out["feedback"] = [{k: r.get(k) for k in ("id", "received_at", "reported_at", "source", "note", "fields")}
                           for r in (v.feedback or [])]
        out["media"] = [{"id": m.id, "kind": m.kind} for m in sorted(v.media, key=lambda m: m.kind)]
    return out
