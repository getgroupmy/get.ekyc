"""What the person said was read wrongly: kept with the verification, never changing its result."""
import io
import json
import zipfile

from tests import synth
from tests.conftest import ADMIN
from tests.test_api import BASE, _run
from tests.test_three_step import _no_leftover_faces  # noqa: F401


def test_feedback_is_kept_shown_exported_and_erased(client, api_key, need_models):
    doc = synth.passport_image(synth.td3_lines(number="B45678901"), synth.face_bgr())
    v = _run(client, api_key, {"document_type": "passport", "external_ref": "fb-1"},
             {"document_front": doc, "selfie": synth.jpeg(synth.selfie())})
    url = f"{BASE}/{v['id']}/feedback"
    try:
        before = client.get(f"{BASE}/{v['id']}", headers=api_key).json()
        body = {"fields": [{"field": "full_name", "correct": " ANNA M ERIKSSON "}, {"field": "address", "correct": None}],
                "note": "middle name is an initial", "reported_at": "2026-12-03T14:30:00Z"}
        r = client.post(url, json=body, headers={**api_key, "Idempotency-Key": "k-1"})
        assert r.status_code == 200 and r.json()["ok"] and r.json()["received"] == 2
        fid = r.json()["feedback_id"]
        # the same key again: the first answer, nothing new stored
        assert client.post(url, json=body, headers={**api_key, "Idempotency-Key": "k-1"}).json()["feedback_id"] == fid
        # a later report is a further one
        r2 = client.post(url, json={"note": "also the photo was dark"}, headers=api_key).json()
        assert r2["feedback_id"] != fid and r2["received"] == 0

        adm = client.get(f"/admin/api/verifications/{v['id']}", headers=ADMIN).json()
        assert len(adm["feedback"]) == 2
        first = adm["feedback"][0]
        assert first["fields"][0] == {"field": "full_name", "read": "ANNA MARIA ERIKSSON", "correct": "ANNA M ERIKSSON"}
        assert first["fields"][1] == {"field": "address", "read": None, "correct": None} and first["source"] == "user"
        # the person's claim never changes the result or the decision, and the app's own view has no feedback list
        after = client.get(f"{BASE}/{v['id']}", headers=api_key).json()
        assert (after["status"], after["result"]) == (before["status"], before["result"]) and "feedback" not in after
        # values stay out of the audit trail
        from sqlalchemy import select

        from app.db import AuditLog, session_scope
        with session_scope() as db:
            row = db.scalar(select(AuditLog).where(AuditLog.action == "verification.feedback",
                                                   AuditLog.verification_id == v["id"]))
            assert row.detail == "full_name,address"
        # in the owner's improvement export, next to what was read
        z = zipfile.ZipFile(io.BytesIO(client.get("/admin/api/improvement.zip", headers=ADMIN).content))
        label = json.loads(z.read(f"{v['id']}/result.json"))
        assert label["feedback"][0]["fields"][0]["correct"] == "ANNA M ERIKSSON"

        assert client.post(url, json={}, headers=api_key).status_code == 422                       # nothing said
        assert client.post(url, json={"fields": [{"field": "bad key!", "correct": "x"}]}, headers=api_key).status_code == 422
        other = client.post("/admin/api/clients", json={"name": "fb-other"}, headers=ADMIN).json()
        assert client.post(url, json={"note": "x"}, headers={"X-API-Key": other["api_key"]}).status_code == 404
        client.delete(f"/admin/api/clients/{other['id']}", headers=ADMIN)
    finally:
        client.delete(f"{BASE}/{v['id']}", headers=api_key)
    # erased: the reports go with it, and no more are taken
    assert client.get(f"/admin/api/verifications/{v['id']}", headers=ADMIN).json()["feedback"] == []
    assert client.post(url, json={"note": "x"}, headers=api_key).status_code == 409
