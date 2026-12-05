from tests import synth

URL = "/v1/documents/read"


def _jpg(lines):
    return synth.card_image(None, lines)


def test_read_a_document_without_a_verification(client, api_key, need_models):
    from app.db import Verification, session_scope

    def count():
        with session_scope() as db:
            return db.query(Verification).count()
    before = count()
    geran = _jpg(["SIJIL PEMILIKAN KENDERAAN", "No. Pendaftaran: RDX 4521", "Tahun Dibuat: 2020"])
    r = client.post(URL, files={"front": ("g.jpg", geran, "image/jpeg")}, headers=api_key)
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["document_type"] == "vehicle_registration" and b["category"] == "vehicle", b
    assert b["engine"] == "get.ekyc" and b["matches_expected"] is None and b["not_document"] is False
    assert b["fields"].get("plate", "").replace(" ", "") == "RDX4521", b["fields"]
    assert {"name", "status", "code"} <= set(b["checks"][0])
    # what the app expected
    r = client.post(URL, files={"front": ("g.jpg", geran, "image/jpeg")}, data={"document_type": "road_tax"},
                    headers=api_key)
    assert r.status_code == 200 and r.json()["matches_expected"] in (True, False)
    # nothing stored
    assert count() == before


def test_read_refuses_bad_input(client, api_key):
    assert client.post(URL, files={"front": ("x.jpg", b"jpg", "image/jpeg")}).status_code == 401
    r = client.post(URL, files={"front": ("x.jpg", b"not an image", "image/jpeg")}, headers=api_key)
    assert r.status_code == 422
    r = client.post(URL, files={"front": ("x.jpg", b"x", "image/jpeg")}, data={"document_type": "spaceship"},
                    headers=api_key)
    assert r.status_code == 422 and "unknown document_type" in r.text
