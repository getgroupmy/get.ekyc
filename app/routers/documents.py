"""Read one document without a verification: what it is and what it says.

For an app's own document uploads (a partner's driving licence, PSV licence,
road tax, insurance, permits): the same reader as a verification, nothing
stored, no face or liveness, no duplicate check. The app decides what to do
with the answer."""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy.orm import Session

from .. import service
from ..auth import require_client
from ..config import get_settings
from ..db import ApiClient, audit, get_db
from ..pipeline import catalog, images

router = APIRouter(prefix="/v1/documents", tags=["documents"])

# internal bookkeeping of the reader, not what the document says
_INTERNAL = {"document_type", "document_type_source", "country_source", "document_category", "document_subtype"}


def _image(f: UploadFile | None, limit: int):
    if f is None:
        return None
    data = f.file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"image larger than {limit // (1024 * 1024)} MB")
    try:
        return images.decode(data)
    except images.ImageError as exc:
        raise HTTPException(422, f"{f.filename or 'image'}: {exc}") from exc


@router.post("/read")
def read_document(front: UploadFile = File(...), back: UploadFile | None = File(None),
                  document_type: str = Form("auto", description="What the app expects, e.g. driving_licence; "
                                                                 "auto = work it out"),
                  country: str | None = Form(None, description="ISO 3166 alpha-3, e.g. MYS; empty = work it out"),
                  client: ApiClient = Depends(require_client), db: Session = Depends(get_db)):
    """Upload a document's front (and back when it has one): get back its type,
    the fields read, whether it has expired, and the reader's checks. Nothing
    is stored; one line without personal data goes to the audit trail."""
    from ..pipeline import document

    if document_type != "auto" and document_type not in catalog.TYPES:
        raise HTTPException(422, f"unknown document_type {document_type!r}; one of: auto, "
                                 + ", ".join(sorted(catalog.TYPES)))
    limit = get_settings().max_upload_mb * 1024 * 1024
    img_front, img_back = _image(front, limit), _image(back, limit)
    with service._process_lock:  # one reading at a time, like the verifications
        res = document.analyze(img_front, img_back, document_type, country, {})
    ex = res.extracted
    kind = ex.get("document_type") or "national_id"
    meta = catalog.TYPES.get(kind, catalog.TYPES["national_id"])
    by = {c["name"]: c for c in res.checks}
    data_check = by.get("document_data", {})
    expiry = by.get("document_expiry", {})
    audit(db, f"client:{client.id}", "document.read", None, f"{kind} {data_check.get('status')}")
    return {
        "document_type": kind,
        "name": meta.name,
        "category": meta.category,
        "subtype": ex.get("document_subtype"),
        "country": ex.get("country"),
        "how": ex.get("document_type_source"),
        "matches_expected": None if document_type == "auto" else kind == document_type,
        "readable": data_check.get("status") == "pass",
        "not_document": data_check.get("code") == "not_a_document",
        "issue": data_check.get("code"),
        "missing": (data_check.get("detail") or {}).get("missing") or [],
        "expired": True if expiry.get("code") == "document_expired" and expiry.get("status") == "fail"
        else False if expiry.get("status") == "pass" else None,
        "fields": {k: v for k, v in ex.items() if k not in _INTERNAL and v not in (None, "", [])},
        "checks": [{"name": c["name"], "status": c["status"], "code": c["code"]} for c in res.checks],
        "engine": "get.ekyc",
    }
