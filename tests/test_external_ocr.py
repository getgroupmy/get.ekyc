"""Another OCR system as one more reading: GET.ocr, any HTTP+JSON system, the
console setting, and that a failing system never stops a check."""
import base64
import json

import httpx
import numpy as np
import pytest

from tests.conftest import ADMIN
from tests.test_roles import _browser, _user


@pytest.fixture
def xocr(tmp_path, monkeypatch):
    from app.pipeline import external_ocr
    monkeypatch.setattr(external_ocr, "_path", lambda: tmp_path / external_ocr.FILE)
    monkeypatch.setattr(external_ocr, "_cache", None)
    monkeypatch.setattr(external_ocr, "_paused_until", 0.0)
    return external_ocr


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


IMG = np.full((300, 500, 3), 255, np.uint8)


def test_get_ocr_wire_format(xocr):
    seen = {}

    def handler(req):
        seen.update(url=str(req.url), key=req.headers.get("x-api-key"), body=json.loads(req.content))
        return httpx.Response(200, json={"text": " LESEN MEMANDU\nALI BIN ABU "})
    cfg = xocr.Config(enabled=True, provider="getocr", url="https://ocr.example/", key="ocr_secret")
    assert xocr.read_now(cfg, IMG, _client(handler)) == "LESEN MEMANDU\nALI BIN ABU"
    assert seen["url"] == "https://ocr.example/v1/ocr" and seen["key"] == "ocr_secret"
    assert seen["body"]["detail"] == "text" and base64.b64decode(seen["body"]["file"])[:3] == b"\xff\xd8\xff"  # a JPEG
    with pytest.raises(xocr.OcrError, match="HTTP 401: bad key"):
        xocr.read_now(cfg, IMG, _client(lambda r: httpx.Response(401, json={"error": "unauthorized", "message": "bad key"})))


def test_any_http_json_system(xocr):
    seen = {}

    def handler(req):
        seen.update(auth=req.headers.get("authorization"), ctype=req.headers["content-type"], body=req.content)
        return httpx.Response(200, json={"result": {"pages": [{"lines": ["NAMA", "ALI"]}, {"lines": ["B2"]}]}})
    cfg = xocr.Config(enabled=True, provider="http_json", url="https://other.example/read", key="k1",
                      key_header="Authorization", key_prefix="Bearer ", image_field="image", extra={"lang": "ms"},
                      text_path="result.pages.lines")
    assert xocr.read_now(cfg, IMG, _client(handler)) == "NAMA\nALI\nB2"
    assert seen["auth"] == "Bearer k1" and json.loads(seen["body"])["lang"] == "ms" and "image" in json.loads(seen["body"])
    cfg.image_as = "multipart"
    xocr.read_now(cfg, IMG, _client(handler))
    assert seen["ctype"].startswith("multipart/form-data") and b'name="image"' in seen["body"]
    assert xocr.pick_text({"a": [{"t": "x"}, {"t": "y"}]}, "a.1.t") == "y" and xocr.pick_text({"a": 1}, "a.b") == ""


def test_the_key_is_kept_encrypted_and_never_shown(xocr, tmp_path):
    xocr.save(xocr.Config(enabled=True, provider="getocr", url="https://ocr.example", key="ocr_topsecret"))
    assert "ocr_topsecret" not in (tmp_path / "external_ocr.json").read_text()
    assert xocr.load().key == "ocr_topsecret"
    pub = xocr.public()
    assert pub["has_key"] and "key" not in pub and set(pub["providers"]) == {"getocr", "http_json"}
    with pytest.raises(xocr.OcrError):
        xocr.save(xocr.Config(enabled=True, provider="getocr", url="http://plain.example", key="k"))
    with pytest.raises(xocr.OcrError):
        xocr.save(xocr.Config(provider="nope"))


def test_it_adds_a_reading_and_a_failure_never_stops_a_check(xocr, monkeypatch):
    from app.pipeline import ocr
    monkeypatch.setattr(ocr, "read_rapid", lambda img, min_score=0.6: "LOCAL ONE")
    monkeypatch.setattr(ocr, "_tess", lambda img, **kw: "LOCAL TWO")
    base = ocr.read_texts(IMG)
    assert "LOCAL ONE" in base and all("OTHER" not in t for t in base)  # off: as before

    xocr.save(xocr.Config(enabled=True, provider="getocr", url="https://ocr.example", key="k"))
    calls = []
    monkeypatch.setattr(xocr, "read_now", lambda cfg, img, client=None, hint=None: calls.append(1) or "OTHER SYSTEM TEXT")
    texts = ocr.read_texts(IMG)
    assert texts[:len(base)] == base and texts[-1] == "OTHER SYSTEM TEXT"  # local readings first, unchanged

    def down(cfg, img, client=None, hint=None):
        calls.append(1)
        raise xocr.OcrError("ConnectTimeout")
    monkeypatch.setattr(xocr, "read_now", down)
    n = len(calls)
    assert ocr.read_texts(IMG) == base and len(calls) == n + 1
    assert ocr.read_texts(IMG) == base and len(calls) == n + 1  # left alone for a while after failing
    assert xocr.public()["paused"] is True


def test_console_setting_owner_only(client, xocr, monkeypatch):
    assert client.get("/admin/api/ocr", headers=ADMIN).json()["enabled"] is False
    assert client.post("/admin/api/ocr/test", headers=ADMIN).status_code == 409  # nothing saved yet
    r = client.put("/admin/api/ocr", json={"enabled": True, "provider": "getocr", "url": "https://ocr.example", "key": "ocr_k"},
                   headers=ADMIN).json()
    assert r["enabled"] and r["has_key"] and "key" not in r
    # saving again without a key keeps the saved one
    client.put("/admin/api/ocr", json={"enabled": True, "provider": "getocr", "url": "https://ocr.example", "timeout_s": 5},
               headers=ADMIN)
    assert xocr.load().key == "ocr_k" and xocr.load().timeout_s == 5
    monkeypatch.setattr(xocr, "read_now", lambda cfg, img, client=None, hint=None: "GET EKYC TEST PAGE\nNAMA / NAME ALI BIN ABU\nNO. 900514-10-5231")
    t = client.post("/admin/api/ocr/test", headers=ADMIN).json()
    assert t["ok"] is True and "ALI BIN ABU" in t["text"]
    monkeypatch.setattr(xocr, "read_now", lambda cfg, img, client=None, hint=None: "something else")
    assert client.post("/admin/api/ocr/test", headers=ADMIN).json()["ok"] is False
    assert client.put("/admin/api/ocr", json={"enabled": True, "url": "http://plain"}, headers=ADMIN).status_code == 422

    _user(client, "ocr-admin", "admin")
    b = _browser("ocr-admin")
    try:
        assert b.get("/admin/api/ocr").status_code == 403 and b.put("/admin/api/ocr", json={}).status_code == 403
    finally:
        b.__exit__(None, None, None)
        client.delete("/admin/api/admins/ocr-admin", headers=ADMIN)


def test_the_other_system_is_told_what_the_document_is(xocr, monkeypatch):
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"text": "x"})
    hint = {"document_type": "driving_licence", "document_name": "Driving licence", "side": "front"}
    cfg = xocr.Config(enabled=True, provider="getocr", url="https://ocr.example", key="k")
    xocr.read_now(cfg, IMG, _client(handler), hint)
    b = seen["body"]
    assert (b["document_type"], b["document_name"], b["side"]) == ("driving_licence", "Driving licence", "front")
    assert "type" not in b and b["detail"] == "text"      # GET.ocr's own "type" would start its field extraction
    xocr.read_now(cfg, IMG, _client(handler))              # nothing known: nothing sent
    assert "document_type" not in seen["body"] and "side" not in seen["body"]
    other = xocr.Config(enabled=True, provider="http_json", url="https://o.example/read", type_field="doc", name_field="")
    xocr.read_now(other, IMG, _client(handler), hint)
    assert seen["body"]["doc"] == "driving_licence" and "document_name" not in seen["body"] and seen["body"]["side"] == "front"

    # from a real check: the type is worked out from the local readings first, then sent with each side
    from tests import synth

    from app.pipeline import document, images
    got = []
    xocr.save(xocr.Config(enabled=True, provider="getocr", url="https://ocr.example", key="k"))
    monkeypatch.setattr(xocr, "read_now", lambda cfg, img, client=None, hint=None: got.append(hint) or "LESEN MEMANDU")
    card = images.decode(synth.card_image(synth.face_bgr(), ["LESEN MEMANDU", "MALAYSIA", "ALI BIN ABU", "900514-10-5231"]))
    document.analyze(card, None, "auto", None, {})
    assert got == [{"document_type": "driving_licence", "document_name": "Driving licence", "side": "front"}]
    got.clear()
    document.analyze(card, card, "passport", None, {})    # the type the app asked for, each side
    assert [(g["document_type"], g["side"]) for g in got] == [("passport", "front"), ("passport", "back")]
