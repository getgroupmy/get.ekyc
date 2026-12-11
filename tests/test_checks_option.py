"""The three things an app can ask for: ID + selfie with liveness (the default),
ID only, or a selfie with liveness only."""
from tests import synth
from tests.conftest import ADMIN
from tests.test_three_step import _far, moves_ok  # noqa: F401

BASE = "/v1/verifications"


def _passport(number):
    return synth.passport_image(synth.td3_lines(number=number), synth.face_bgr())


def test_default_is_id_then_selfie_with_liveness(client, api_key):
    v = client.post(BASE, json={"document_type": "passport"}, headers=api_key).json()
    assert v["checks"] == "id_selfie" and v["require_liveness"] is True
    assert v["required_media"][:2] == ["document_front", "selfie"]
    client.delete(f"/admin/api/verifications/{v['id']}", headers=ADMIN)


def test_id_only_asks_for_the_document_alone_and_can_approve(client, api_key, need_models):
    v = client.post(BASE, json={"checks": "id_only", "document_type": "passport", "approval_mode": "strict"},
                    headers=api_key).json()
    assert v["checks"] == "id_only" and v["require_liveness"] is False and v["required_media"] == ["document_front"]
    t = v["hosted_url"].rsplit("/", 1)[-1]
    info = client.get(f"/v1/hosted/{t}").json()
    assert info["needs_selfie"] is False and info["liveness_challenge"] is None
    client.post(f"/v1/hosted/{t}/consent", json={"accepted": True})
    up = client.put(f"/v1/hosted/{t}/media/document_front",
                    files={"file": ("x.jpg", _passport("T57575757"), "image/jpeg")}).json()
    assert up["document"]["needs_selfie"] is False
    assert client.post(f"/v1/hosted/{t}/submit").status_code == 202
    out = client.get(f"{BASE}/{v['id']}", headers=api_key).json()
    c = {x["name"]: x for x in out["result"]["checks"]}
    assert "face_match" not in c and "liveness" not in c
    assert out["status"] == "approved", out["reasons"]  # the passport's check digits confirm it
    assert c["auto_approval"]["detail"]["checks"] == "id_only"
    client.delete(f"/admin/api/verifications/{v['id']}", headers=ADMIN)


def test_selfie_only_runs_liveness_without_an_id(client, api_key, need_models, moves_ok):
    selfie = synth.selfie()
    v = client.post(BASE, json={"checks": "selfie_only", "external_ref": "co-1", "enrol": True}, headers=api_key).json()
    assert v["checks"] == "selfie_only" and v["document_type"] == "selfie" and v["liveness_mode"] == "three_step"
    assert v["required_media"] == ["selfie", "liveness_move", "portrait"]
    for kind, data in (("selfie", synth.jpeg(selfie)), ("liveness_move", synth.jpeg(selfie)), ("portrait", _far(selfie))):
        client.put(f"{BASE}/{v['id']}/media/{kind}", files={"file": ("x.jpg", data, "image/jpeg")}, headers=api_key)
    client.post(f"{BASE}/{v['id']}/submit", headers=api_key)
    out = client.get(f"{BASE}/{v['id']}", headers=api_key).json()
    c = {x["name"]: x for x in out["result"]["checks"]}
    assert c["liveness"]["status"] == "pass" and c["face_match"]["code"] == "no_enrolled_face"
    assert out["status"] == "approved" and c["auto_approval"]["detail"]["confirmed_by"] == "liveness_only"
    client.delete(f"/admin/api/verifications/{v['id']}", headers=ADMIN)


def test_mixed_up_requests_are_refused(client, api_key):
    assert client.post(BASE, json={"checks": "selfie_only", "document_type": "passport"}, headers=api_key).status_code == 422
    assert client.post(BASE, json={"checks": "id_only", "document_type": "selfie"}, headers=api_key).status_code == 422
    assert client.post(BASE, json={"checks": "nope"}, headers=api_key).status_code == 422
