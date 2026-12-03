"""A connected app's own settings, changed with its API key: when get.ekyc
approves on its own, for real checks and for test runs."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..auth import require_client
from ..db import ApiClient, audit, get_db

router = APIRouter(prefix="/v1/settings", tags=["settings"])

Mode = Literal["strict", "standard", "manual"]


def settings_out(c: ApiClient) -> dict:
    from ..service import default_approval_mode
    mode = c.approval_mode or default_approval_mode()
    return {"approval_mode": mode, "test_approval_mode": c.test_approval_mode or mode,
            "test_follows_live": c.test_approval_mode is None,
            "test_skip_duplicates": bool(c.test_skip_duplicates),
            "duplicate_face": c.duplicate_face or "review",
            "allow_gallery": c.allow_gallery is not False,
            "back_button_seconds": 10 if c.back_button_seconds is None else c.back_button_seconds,
            "modes": {"strict": "Approve only a machine-confirmed document (MyKad number, passport / MRZ check "
                                "digits, authentic chip) with a matching face and liveness",
                      "standard": "Approve whenever every check is clean, whatever the document",
                      "manual": "Never approve automatically: a person decides"}}


class SettingsIn(BaseModel):
    approval_mode: Mode | None = None
    test_approval_mode: Mode | Literal["same"] | None = None  # "same": test runs follow approval_mode
    # Test runs only: skip the duplicate document / face / reused photo check, so one
    # tester can register many test accounts with one ID. Real checks are never skipped.
    test_skip_duplicates: bool | None = None
    # The same face already on another of your users: "review" (a person decides) or "reject".
    duplicate_face: Literal["review", "reject"] | None = None
    # Hosted page: may the person choose the document photo from the gallery (true) or only take it live (false)?
    allow_gallery: bool | None = None
    # Hosted page, when done: seconds to wait for the app to take over before showing "Back to the app" (0-120).
    back_button_seconds: int | None = Field(default=None, ge=0, le=120)


def apply(db: Session, c: ApiClient, body: SettingsIn, actor: str) -> dict:
    if body.approval_mode is not None:
        c.approval_mode = body.approval_mode
    if body.test_approval_mode is not None:
        c.test_approval_mode = None if body.test_approval_mode == "same" else body.test_approval_mode
    if body.back_button_seconds is not None:
        c.back_button_seconds = body.back_button_seconds
    if body.allow_gallery is not None:
        c.allow_gallery = body.allow_gallery
    if body.duplicate_face is not None:
        c.duplicate_face = body.duplicate_face
    if body.test_skip_duplicates is not None:
        c.test_skip_duplicates = body.test_skip_duplicates
    audit(db, actor, "client.approval_mode", detail=f"{c.name}: live {c.approval_mode or 'strict'}, "
                                                    f"test {c.test_approval_mode or 'same'}, "
                                                    f"test duplicates {'off' if c.test_skip_duplicates else 'on'}, "
                                                    f"same face elsewhere {c.duplicate_face or 'review'}, "
                                                    f"gallery {'off' if c.allow_gallery is False else 'on'}")
    return settings_out(c)


@router.get("")
def read(client: ApiClient = Depends(require_client)):
    return settings_out(client)


@router.put("")
def change(body: SettingsIn, client: ApiClient = Depends(require_client), db: Session = Depends(get_db)):
    """Applies to verifications created from now on; one verification can still
    choose its own with approval_mode when it is created."""
    return apply(db, client, body, f"client:{client.id}")
