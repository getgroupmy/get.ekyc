from __future__ import annotations

PASS, FAIL, REVIEW, SKIPPED = "pass", "fail", "review", "skipped"


def check(name: str, status: str, code: str | None = None, **detail) -> dict:
    return {"name": name, "status": status, "code": None if status == PASS else code, "detail": detail}


def overall(checks: list[dict], auto_approve: bool) -> tuple[str, list[str]]:
    """any fail -> rejected; else any review -> review; else approved."""
    statuses = {c["status"] for c in checks}
    reasons = [c["code"] for c in checks if c["status"] in (FAIL, REVIEW) and c["code"]]
    if FAIL in statuses:
        return "rejected", [c["code"] for c in checks if c["status"] == FAIL and c["code"]]
    if REVIEW in statuses:
        return "review", reasons
    return ("approved" if auto_approve else "review"), ([] if auto_approve else ["manual_approval_required"])


# Documents whose details can be confirmed by the machine alone: the MyKad
# number (date of birth, sex and state built in, front and back agreeing) and
# the check digits of a passport or of an identity card / residence permit that
# carries the same machine-readable lines.
CONFIRMABLE = {"mykad": ("national_id",), "mrz": ("passport", "national_id", "residence_permit")}


# When get.ekyc approves on its own, chosen by the connected app (its default,
# its default for test runs, or per verification). Whatever the mode, a failed
# check rejects and a check that needs a person (a duplicate, a sanctions match,
# an unclear face, a liveness step not followed…) goes to review.
#   strict    only a document the machine confirmed + matching face + liveness (the default)
#   standard  every check clean, whatever the document: a readable licence or
#             foreign ID with a matching face is approved too
#   manual    never: every clean result waits for a person
APPROVAL_MODES = ("strict", "standard", "manual")


def auto_approval(checks: list[dict], extracted: dict, mode: str = "strict", face: bool = True) -> dict:
    if mode == "manual":
        return check("auto_approval", REVIEW, "manual_approval_required", mode=mode, missing=["manual_mode"])
    if mode == "standard":
        return check("auto_approval", PASS, mode=mode, confirmed_by="all_checks_clean")
    return _strict(checks, extracted, face)


def _strict(checks: list[dict], extracted: dict, face_asked: bool = True) -> dict:
    """What an approval without a person needs: the document's details
    confirmed, the selfie matching its photo, and the head-turn liveness passed.
    Anything else goes to a person, however clean it looks."""
    by = {c["name"]: c for c in checks}
    source, kind = extracted.get("source"), extracted.get("document_type")
    missing = []
    chip = by.get("chip", {}).get("status") == PASS  # passive authentication to a trusted CSCA
    face = by.get("face_match", {})
    if kind == "selfie":
        # No document to confirm: a live person, matching the enrolled face when there is one.
        if face.get("status") != PASS and face.get("code") != "no_enrolled_face":
            missing.append("face_match")
        if by.get("liveness", {}).get("status") != PASS:
            missing.append("liveness")
        if missing:
            return check("auto_approval", REVIEW, "manual_approval_required", missing=missing)
        return check("auto_approval", PASS, confirmed_by="enrolled_face" if face.get("status") == PASS else "liveness_only")
    if not chip and not (by.get("document_data", {}).get("status") == PASS and kind in CONFIRMABLE.get(source, ())):
        missing.append("document_confirmed")
    if face_asked:  # an ID-only check (the app asked for no face) needs the document alone
        if face.get("status") != PASS:
            missing.append("face_match")
        if by.get("liveness", {}).get("status") != PASS:
            missing.append("liveness")
    if missing:
        return check("auto_approval", REVIEW, "manual_approval_required", missing=missing)
    return check("auto_approval", PASS, confirmed_by="chip" if chip else source,
                 **({} if face_asked else {"checks": "id_only"}))
