"""Auto-approval the connected app controls: its default, its default for test
runs, and per verification."""
import pytest

from tests import synth
from tests.conftest import ADMIN
from tests.test_api import BASE, _run
from tests.test_three_step import _no_leftover_faces  # noqa: F401  (same clean start)


def _voc(plate):
    # the synthetic gerans look alike: forget earlier photos so they do not read as one reused image
    from sqlalchemy import update

    from app.db import Media, session_scope
    with session_scope() as db:
        db.execute(update(Media).values(phash=None))
    return {"document_front": synth.card_image(None, ["SIJIL PEMILIKAN KENDERAAN", f"No. Pendaftaran: {plate}",
                                                      "Tahun Dibuat: 2019"])}


def _gate(v):
    return next((c for c in v["result"]["checks"] if c["name"] == "auto_approval"), None)


@pytest.fixture
def app_key(client):
    c = client.post("/admin/api/clients", json={"name": "modes-app"}, headers=ADMIN).json()
    yield {"X-API-Key": c["api_key"]}, c["id"]
    client.delete(f"/admin/api/clients/{c['id']}", headers=ADMIN)


def test_the_app_turns_auto_approval_on_for_itself(client, app_key, need_models):
    key, cid = app_key
    s = client.get("/v1/settings", headers=key).json()
    assert s["approval_mode"] == "strict" and s["test_approval_mode"] == "strict" and s["test_follows_live"]
    body = {"document_type": "vehicle_registration"}

    v = _run(client, key, {**body, "external_ref": "m1"}, _voc("WAA 1001"))  # strict: a geran is never confirmed
    assert v["status"] == "review" and v["approval_mode"] == "strict" and v["reasons"] == ["manual_approval_required"]

    # per verification
    v = _run(client, key, {**body, "external_ref": "m2", "approval_mode": "standard"}, _voc("WAA 1002"))
    assert v["status"] == "approved" and _gate(v)["detail"]["mode"] == "standard", v["reasons"]

    # the app's own default, for test runs only
    s = client.put("/v1/settings", json={"test_approval_mode": "standard"}, headers=key).json()
    assert s["approval_mode"] == "strict" and s["test_approval_mode"] == "standard" and not s["test_follows_live"]
    assert _run(client, key, {**body, "external_ref": "m3", "test": True}, _voc("WAA 1003"))["status"] == "approved"
    assert _run(client, key, {**body, "external_ref": "m4"}, _voc("WAA 1004"))["status"] == "review"

    # ...and for everything; "same" makes tests follow it again
    client.put("/v1/settings", json={"approval_mode": "standard", "test_approval_mode": "same"}, headers=key)
    assert _run(client, key, {**body, "external_ref": "m5"}, _voc("WAA 1005"))["status"] == "approved"
    # a verification can still ask for the strict rule, or for a person
    assert _run(client, key, {**body, "external_ref": "m6", "approval_mode": "strict"}, _voc("WAA 1006"))["status"] == "review"
    v = _run(client, key, {**body, "external_ref": "m7", "approval_mode": "manual"}, _voc("WAA 1007"))
    assert v["status"] == "review" and _gate(v)["detail"]["missing"] == ["manual_mode"]

    assert client.put("/v1/settings", json={"approval_mode": "always"}, headers=key).status_code == 422
    assert client.get("/v1/settings").status_code == 401


def test_standard_never_approves_past_a_check_that_needs_a_person(client, app_key, need_models):
    key, _ = app_key
    client.put("/v1/settings", json={"approval_mode": "standard"}, headers=key)
    files = {"document_front": synth.passport_image(synth.td3_lines(number="D55555555"), synth.face_bgr()),
             "selfie": synth.jpeg(synth.selfie())}
    a = _run(client, key, {"document_type": "passport", "external_ref": "owner-a"}, files)
    assert a["status"] == "approved", a["reasons"]
    # the same passport under another user is still a duplicate for a person to look at
    b = _run(client, key, {"document_type": "passport", "external_ref": "owner-b"}, files)
    assert b["status"] == "review" and "duplicate_document" in b["reasons"]
    for v in (a, b):
        client.delete(f"{BASE}/{v['id']}", headers=key)
    # and a failed check still rejects
    doc = synth.passport_image(synth.td3_lines(number="E22222222", expiry="200101"), synth.face_bgr())
    r = _run(client, key, {"document_type": "passport", "external_ref": "exp"},
             {"document_front": doc, "selfie": synth.jpeg(synth.selfie())})
    assert r["status"] == "rejected" and "document_expired" in r["reasons"]


def test_the_console_shows_and_sets_it(client, app_key):
    key, cid = app_key
    r = client.put(f"/admin/api/clients/{cid}/approval", json={"approval_mode": "manual", "test_approval_mode": "standard"},
                   headers=ADMIN).json()
    assert r["approval_mode"] == "manual" and r["test_approval_mode"] == "standard"
    row = next(c for c in client.get("/admin/api/clients", headers=ADMIN).json()["items"] if c["id"] == cid)
    assert row["approval_mode"] == "manual" and row["test_approval_mode"] == "standard"
    assert client.get("/v1/settings", headers=key).json()["approval_mode"] == "manual"


def test_test_runs_can_skip_the_duplicate_check(client, app_key, need_models):
    key, cid = app_key
    client.put("/v1/settings", json={"approval_mode": "standard"}, headers=key)
    files = {"document_front": synth.passport_image(synth.td3_lines(number="K77777777"), synth.face_bgr()),
             "selfie": synth.jpeg(synth.selfie())}
    body = {"document_type": "passport", "test": True}
    made = [_run(client, key, {**body, "external_ref": "tester-1"}, files)]
    try:
        made.append(_run(client, key, {**body, "external_ref": "tester-2"}, files))
        assert made[-1]["status"] == "review" and "duplicate_document" in made[-1]["reasons"]  # as before

        s = client.put("/v1/settings", json={"test_skip_duplicates": True}, headers=key).json()
        assert s["test_skip_duplicates"] is True and s["approval_mode"] == "standard"
        made.append(_run(client, key, {**body, "external_ref": "tester-3"}, files))
        dup = next(c for c in made[-1]["result"]["checks"] if c["name"] == "duplicate")
        assert made[-1]["status"] == "approved" and (dup["status"], dup["code"]) == ("skipped", "test_duplicates_off")

        # a REAL check with the same passport under another user is still caught
        made.append(_run(client, key, {"document_type": "passport", "external_ref": "real-1"}, files))
        made.append(_run(client, key, {"document_type": "passport", "external_ref": "real-2"}, files))
        assert made[-1]["status"] == "review" and "duplicate_document" in made[-1]["reasons"]
        row = next(c for c in client.get("/admin/api/clients", headers=ADMIN).json()["items"] if c["id"] == cid)
        assert row["test_skip_duplicates"] is True
    finally:
        for v in made:
            client.delete(f"/admin/api/verifications/{v['id']}", headers=ADMIN)


def test_the_app_closes_a_verification_it_dropped(client, app_key, need_models):
    key, _ = app_key
    files = {"document_front": synth.passport_image(synth.td3_lines(number="Q88888888"), synth.face_bgr()),
             "selfie": synth.jpeg(synth.selfie())}
    client.put("/v1/settings", json={"approval_mode": "standard"}, headers=key)
    a = _run(client, key, {"document_type": "passport", "external_ref": "first"}, files)
    b = _run(client, key, {"document_type": "passport", "external_ref": "second"}, files)
    try:
        assert a["status"] == "approved" and b["status"] == "review" and "duplicate_document" in b["reasons"]
        assert client.post(f"{BASE}/{a['id']}/close", headers=key).status_code == 409  # only one waiting for a person
        r = client.post(f"{BASE}/{b['id']}/close", json={"reason": "duplicate ID: sign-up stopped"}, headers=key)
        out = r.json()
        assert r.status_code == 200 and out["status"] == "rejected" and out["decided_by"] == "client"
        assert out["reasons"][-1] == "closed_by_client" and "duplicate_document" in out["reasons"]
        assert out["result"]["extracted"]["document_number"] == "Q88888888"  # kept, unlike DELETE
        assert client.post(f"{BASE}/{b['id']}/close", headers=key).status_code == 200  # again: fine
        adm = client.get(f"/admin/api/verifications/{b['id']}", headers=ADMIN).json()
        assert adm["review_note"] == "duplicate ID: sign-up stopped"
        queue = client.get("/admin/api/verifications?status=review", headers=ADMIN).json()["items"]
        assert all(v["id"] != b["id"] for v in queue)
        # another app's key cannot close it
        other = client.post("/admin/api/clients", json={"name": "other-app"}, headers=ADMIN).json()
        assert client.post(f"{BASE}/{a['id']}/close", headers={"X-API-Key": other["api_key"]}).status_code == 404
        client.delete(f"/admin/api/clients/{other['id']}", headers=ADMIN)
    finally:
        for v in (a, b):
            client.delete(f"{BASE}/{v['id']}", headers=key)


def test_the_app_can_ask_for_a_face_on_another_account_to_stop_the_signup(client, app_key, need_models):
    key, cid = app_key
    client.put("/v1/settings", json={"approval_mode": "standard"}, headers=key)
    selfie = synth.jpeg(synth.selfie())

    def passport(number):
        _voc("x")  # forget earlier photos: only the FACE repeats here, not the image files
        return {"document_front": synth.passport_image(synth.td3_lines(number=number), synth.face_bgr()), "selfie": selfie}
    made = [_run(client, key, {"document_type": "passport", "external_ref": "p1"}, passport("F10000001"))]
    try:
        assert made[0]["status"] == "approved" and made[0]["duplicate_face"] == "review"
        # default: another account with the same face (a different passport) waits for a person
        made.append(_run(client, key, {"document_type": "passport", "external_ref": "p2"}, passport("F10000002")))
        assert made[-1]["status"] == "review" and made[-1]["reasons"] == ["duplicate_face"]
        # asked for on one verification
        made.append(_run(client, key, {"document_type": "passport", "external_ref": "p3", "duplicate_face": "reject"},
                         passport("F10000003")))
        dup = next(c for c in made[-1]["result"]["checks"] if c["name"] == "duplicate")
        assert made[-1]["status"] == "rejected" and made[-1]["reasons"] == ["duplicate_face"] and dup["status"] == "fail"
        # the app's own default; and it holds when the DOCUMENT matches too
        s = client.put("/v1/settings", json={"duplicate_face": "reject"}, headers=key).json()
        assert s["duplicate_face"] == "reject"
        made.append(_run(client, key, {"document_type": "passport", "external_ref": "p4"}, passport("F10000001")))
        assert made[-1]["status"] == "rejected" and set(made[-1]["reasons"]) == {"duplicate_document", "duplicate_face"}
        # The first user again: never a duplicate of their own check. The same face is on p2's attempt,
        # but that one only waits for a person, so it cannot reject the real owner: review, not rejected.
        made.append(_run(client, key, {"document_type": "passport", "external_ref": "p1"}, passport("F10000001")))
        assert made[-1]["status"] == "review" and made[-1]["reasons"] == ["duplicate_face"], made[-1]["reasons"]
        client.post(f"{BASE}/{made[1]['id']}/close", headers=key)  # the app drops p2's attempt
        made.append(_run(client, key, {"document_type": "passport", "external_ref": "p1"}, passport("F10000001")))
        assert made[-1]["status"] == "approved", made[-1]["reasons"]
        row = next(c for c in client.get("/admin/api/clients", headers=ADMIN).json()["items"] if c["id"] == cid)
        assert row["duplicate_face"] == "reject"
        assert client.put("/v1/settings", json={"duplicate_face": "block"}, headers=key).status_code == 422
    finally:
        for v in made:
            client.delete(f"/admin/api/verifications/{v['id']}", headers=ADMIN)


def test_the_app_decides_whether_the_gallery_is_offered(client, app_key):
    key, cid = app_key
    info = lambda v: client.get("/v1/hosted/" + v["hosted_url"].rsplit("/", 1)[-1]).json()  # noqa: E731
    v = client.post(BASE, json={"external_ref": "g1"}, headers=key).json()
    assert v["allow_gallery"] is True and info(v)["allow_gallery"] is True          # as before
    v = client.post(BASE, json={"external_ref": "g2", "allow_gallery": False}, headers=key).json()
    assert v["allow_gallery"] is False and info(v)["allow_gallery"] is False        # this one only
    s = client.put("/v1/settings", json={"allow_gallery": False}, headers=key).json()
    assert s["allow_gallery"] is False
    assert info(client.post(BASE, json={"external_ref": "g3"}, headers=key).json())["allow_gallery"] is False
    assert info(client.post(BASE, json={"external_ref": "g4", "allow_gallery": True}, headers=key).json())["allow_gallery"] is True
    row = next(c for c in client.get("/admin/api/clients", headers=ADMIN).json()["items"] if c["id"] == cid)
    assert row["allow_gallery"] is False


def test_the_back_button_wait_is_set_per_app(client, app_key):
    key, cid = app_key
    info = lambda v: client.get("/v1/hosted/" + v["hosted_url"].rsplit("/", 1)[-1]).json()  # noqa: E731
    assert info(client.post(BASE, json={"external_ref": "b1"}, headers=key).json())["back_button_seconds"] == 10
    r = client.put(f"/admin/api/clients/{cid}/approval", json={"back_button_seconds": 4}, headers=ADMIN).json()
    assert r["back_button_seconds"] == 4 and client.get("/v1/settings", headers=key).json()["back_button_seconds"] == 4
    assert info(client.post(BASE, json={"external_ref": "b2"}, headers=key).json())["back_button_seconds"] == 4
    v = client.post(BASE, json={"external_ref": "b3", "back_button_seconds": 0}, headers=key).json()
    assert v["back_button_seconds"] == 0 and info(v)["back_button_seconds"] == 0     # 0 is a real value, not "unset"
    assert client.put("/v1/settings", json={"back_button_seconds": 500}, headers=key).status_code == 422


def test_the_apps_mode_wins_over_the_server_wide_switch(client, app_key, need_models, monkeypatch):
    """The live server ran with EKYC_AUTO_APPROVE=false (the example file's value), which sent every
    clean check to review before the app's mode was looked at: a MyKad with every check passed came
    back manual_approval_required, with no auto_approval check. The switch is only the default now."""
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "auto_approve", False)
    key, cid = app_key
    assert client.get("/v1/settings", headers=key).json()["approval_mode"] == "manual"      # never chose: manual
    v = _run(client, key, {"document_type": "vehicle_registration", "external_ref": "s1"}, _voc("WCC 3001"))
    assert v["status"] == "review" and v["approval_mode"] == "manual" and _gate(v)["detail"]["missing"] == ["manual_mode"]
    # asked for on the verification, as GET.ride does: honoured
    v = _run(client, key, {"document_type": "vehicle_registration", "external_ref": "s2", "approval_mode": "standard"},
             _voc("WCC 3002"))
    assert v["status"] == "approved" and _gate(v)["status"] == "pass", v["reasons"]
    v = _run(client, key, {"document_type": "vehicle_registration", "external_ref": "s3", "approval_mode": "strict"},
             _voc("WCC 3003"))
    assert v["status"] == "review" and _gate(v)["detail"]["missing"] == ["document_confirmed", "face_match", "liveness"]
    # and the app's own setting
    client.put("/v1/settings", json={"approval_mode": "standard"}, headers=key)
    assert _run(client, key, {"document_type": "vehicle_registration", "external_ref": "s4"}, _voc("WCC 3004"))["status"] == "approved"
