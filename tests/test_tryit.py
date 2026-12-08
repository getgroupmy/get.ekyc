"""The console's Try it: face only / ID only / face + ID, saved results, and the
GET.image test (against a stand-in GET.image)."""
import time
from datetime import timedelta

import pytest

from tests import synth
from tests.conftest import ADMIN


def _cid(client):
    items = client.get("/admin/api/clients", headers=ADMIN).json()["items"]
    return next(c["id"] for c in items if c["active"])


def _passport(number):
    return ("f.jpg", synth.passport_image(synth.td3_lines(number=number), synth.face_bgr()), "image/jpeg")


def _selfie(variant=0):
    return ("s.jpg", synth.jpeg(synth.selfie(variant)), "image/jpeg")


def _wait_job(client, rid, until=("done", "failed")):
    for _ in range(100):
        r = client.get(f"/admin/api/try/results/{rid}", headers=ADMIN).json()
        if (r["image_job"] or {}).get("status") in until:
            return r
        time.sleep(0.1)
    raise AssertionError(r)


def test_face_only_is_answered_at_once_and_saved(client, api_key, need_models):
    r = client.post("/admin/api/try", data={"mode": "face"}, files={"selfie": _selfie(), "reference": _selfie(5)},
                    headers=ADMIN)
    assert r.status_code == 202, r.text  # answered at once all the same
    out = r.json()
    assert out["mode"] == "face" and out["status"] == "pass" and out["summary"]["score"] >= 80
    assert out["summary"]["faces"] == {"selfie": 1, "reference": 1} and set(out["files"]) == {"selfie", "reference"}
    listed = client.get("/admin/api/try/results", headers=ADMIN).json()["items"]
    assert listed[0]["id"] == out["id"]
    img = client.get(f"/admin/api/try/results/{out['id']}/files/selfie", headers=ADMIN)
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
    # no face in one photo: says which
    blank = ("b.jpg", synth.jpeg(synth.selfie()[:40, :40]), "image/jpeg")
    bad = client.post("/admin/api/try", data={"mode": "face"}, files={"selfie": _selfie(), "reference": blank}, headers=ADMIN).json()
    assert bad["status"] == "fail" and bad["summary"]["missing"] == "reference"
    assert client.post("/admin/api/try", data={"mode": "face"}, files={"selfie": _selfie()}, headers=ADMIN).status_code == 422
    assert client.post("/admin/api/try", data={"mode": "nope"}, files={"selfie": _selfie()}, headers=ADMIN).status_code == 422


def test_id_only_checks_the_document_without_a_selfie(client, api_key, need_models):
    r = client.post("/admin/api/try", data={"client_id": _cid(client), "mode": "id"},
                    files={"document_front": _passport("T51515151"), "selfie": _selfie()}, headers=ADMIN)
    assert r.status_code == 202, r.text
    v = client.get(f"/admin/api/verifications/{r.json()['id']}", headers=ADMIN).json()
    names = {c["name"] for c in v["result"]["checks"]}
    assert "selfie_quality" not in names and "face_match" not in names  # the face is not part of this test
    assert {m["kind"] for m in v.get("media", [])} <= {"document_front"}
    res = client.get(f"/admin/api/try/results/{r.json()['result_id']}", headers=ADMIN).json()
    assert res["mode"] == "id" and res["status"] == v["status"] and res["summary"]["document_verdict"] in ("pass", "review", "fail")
    assert res["files"] == []


def test_face_and_id_result_outlives_the_test_run(client, api_key, need_models):
    from app import service
    from app.db import TryResult, Verification, session_scope
    from app.db import utcnow
    r = client.post("/admin/api/try", data={"client_id": _cid(client), "mode": "face_id"},
                    files={"document_front": _passport("T52525252"), "selfie": _selfie()}, headers=ADMIN).json()
    res = client.get(f"/admin/api/try/results/{r['result_id']}", headers=ADMIN).json()
    assert res["summary"]["scores"]["face_score"] >= 80 and "selfie" in res["files"]
    assert any(c["name"] == "face_match" and c["status"] == "pass" for c in res["summary"]["checks"])
    assert client.post("/admin/api/try", data={"client_id": _cid(client), "mode": "face_id"},
                       files={"document_front": _passport("T53535353")}, headers=ADMIN).status_code == 422
    # 48 hours later: the test run and the photos are gone, the outcome stays
    with session_scope() as db:
        old = utcnow() - timedelta(hours=49)
        db.get(Verification, r["id"]).created_at = old
        db.get(TryResult, r["result_id"]).created_at = old
    service.housekeeping()
    assert client.get(f"/admin/api/verifications/{r['id']}", headers=ADMIN).status_code == 404
    kept = client.get(f"/admin/api/try/results/{r['result_id']}", headers=ADMIN).json()
    assert kept["files"] == [] and kept["summary"]["scores"]["face_score"] >= 80
    assert client.get(f"/admin/api/try/results/{r['result_id']}/files/selfie", headers=ADMIN).status_code == 404
    assert client.delete(f"/admin/api/try/results/{r['result_id']}", headers=ADMIN).status_code == 204
    assert client.get(f"/admin/api/try/results/{r['result_id']}", headers=ADMIN).status_code == 404


class _FakeImage:
    """A stand-in GET.image: takes the job, says it succeeded, returns `picture`."""
    def __init__(self, picture, refuse=False):
        self.picture, self.refuse, self.calls = picture, refuse, []

    def client(self, *a, **k):  # noqa: ANN002, ANN003
        fake = self

        class C:
            def __enter__(self):
                return self

            def __exit__(self, *exc):  # noqa: ANN002
                return False

            def post(self, url, headers=None, data=None, files=None):  # noqa: ANN001
                fake.calls.append(("POST", url, headers.get("Authorization"), data))
                return _Resp(403 if fake.refuse else 202, {"id": "job0123456789"})

            def get(self, url, headers=None):  # noqa: ANN001
                fake.calls.append(("GET", url))
                if url.endswith("/image"):
                    return _Resp(200, None, fake.picture)
                return _Resp(200, {"status": "succeeded"})
        return C()


class _Resp:
    def __init__(self, code, body, content=b""):
        self.status_code, self._body, self.content = code, body, content
        self.text = str(body)

    def json(self):
        return self._body


@pytest.fixture
def get_image(monkeypatch):
    from app import tryit
    monkeypatch.setattr(tryit, "POLL_S", 0)
    monkeypatch.setattr(tryit.httpx, "delete", lambda *a, **k: None)

    def install(picture, refuse=False):
        fake = _FakeImage(picture, refuse)
        monkeypatch.setattr(tryit.httpx, "Client", fake.client)
        return fake
    return install


def test_get_image_makes_the_get_ride_picture_and_checks_the_face(client, api_key, need_models, get_image):
    # not connected yet: refused up front
    assert client.post("/admin/api/try", data={"mode": "face", "get_image": "true"},
                       files={"selfie": _selfie(), "reference": _selfie(5)}, headers=ADMIN).status_code == 409
    assert client.put("/admin/api/get-image", json={"url": "http://image.example", "key": "k"}, headers=ADMIN).status_code == 422
    s = client.put("/admin/api/get-image", json={"url": "https://image.example/", "key": "app-key-1"}, headers=ADMIN).json()
    assert s == {"url": "https://image.example", "has_key": True, "ready": True}
    assert "app-key-1" not in client.get("/admin/api/get-image", headers=ADMIN).text
    assert client.get("/admin/api/try/image-ready", headers=ADMIN).json() == {"ready": True}

    fake = get_image(synth.jpeg(synth.selfie(3)))  # the "picture": the same face
    out = client.post("/admin/api/try", data={"mode": "face", "get_image": "true"},
                      files={"selfie": _selfie(), "reference": _selfie(5)}, headers=ADMIN).json()
    done = _wait_job(client, out["id"])
    j = done["image_job"]
    assert j["status"] == "done" and j["face"] == "match" and j["usable_by_get_ride"] is True and j["score"] >= 80
    assert "passport" in done["files"]
    post = fake.calls[0]
    assert post[1] == "https://image.example/v1/jobs" and post[2] == "Bearer app-key-1"
    assert post[3] == {"preset": "professional_portrait"}  # what GET.ride asks for

    # a picture of someone else: GET.ride would not use it
    get_image(synth.jpeg(synth.selfie()[:60, :60]))
    assert client.post(f"/admin/api/try/results/{out['id']}/get-image", headers=ADMIN).status_code == 202
    again = _wait_job(client, out["id"])["image_job"]
    assert again["status"] == "done" and again["face"] == "no_face" and again["missing"] == "picture"

    # GET.image refuses the key
    get_image(b"", refuse=True)
    client.post(f"/admin/api/try/results/{out['id']}/get-image", headers=ADMIN)
    failed = _wait_job(client, out["id"])["image_job"]
    assert failed["status"] == "failed" and "403" in failed["error"]
    client.put("/admin/api/get-image", json={"url": "", "key": ""}, headers=ADMIN)


def test_only_owners_connect_get_image(client):
    from app.permissions import ROLES
    assert "image.manage" in ROLES["owner"]["perms"]
    assert all("image.manage" not in r["perms"] for k, r in ROLES.items() if k != "owner")
