import base64

import numpy as np
import pytest

from app.routers.compat import display_score
from tests import synth


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def test_display_score_matches_face_server_scale():
    assert display_score(0.363, 0.363) == pytest.approx(0.8)
    assert display_score(1.0, 0.363) == pytest.approx(1.0)
    assert round(display_score(0.6, 0.363), 2) == 0.87
    assert round(display_score(0.2, 0.363), 2) == 0.44
    assert display_score(-0.2, 0.363) == 0.0


def test_health_key_check(client, api_key):
    assert client.get("/health").json()["model"] == "SFace"
    ok = client.get("/health", headers=api_key)
    assert ok.status_code == 200 and ok.json()["key"] == "ok"
    bad = client.get("/health", headers={"x-api-key": "ek_wrong"})
    assert bad.status_code == 401 and bad.json() == {"error": "bad_key"}


def test_compare_contract(client, api_key, need_models):
    portrait = synth.jpeg(synth.face_bgr())
    same = client.post("/compare", headers=api_key,
                       json={"image1": b64(portrait), "image2": "data:image/jpeg;base64," + b64(synth.jpeg(synth.selfie()))})
    assert same.status_code == 200
    body = same.json()
    assert body["verified"] is True and body["model"] == "SFace" and body["similarity"] > 0.9 and body["cosine"] > 0.5

    blank = synth.jpeg(np.full((600, 600, 3), 120, np.uint8))
    r = client.post("/compare", headers=api_key, json={"image1": b64(portrait), "image2": b64(blank)})
    assert r.json().get("missing") == "image2", r.json()
    assert client.post("/compare", headers=api_key,
                       json={"image1": b64(blank), "image2": b64(portrait)}).json()["missing"] == "image1"
    assert client.post("/compare", headers=api_key,
                       json={"image1": b64(blank), "image2": b64(blank)}).json()["missing"] == "both"
    assert r.status_code == 422 and r.json() == {"error": "no_face", "missing": "image2"}
    r = client.post("/compare", headers=api_key, json={"image1": b64(b"nope"), "image2": b64(portrait)})
    assert r.status_code == 400 and r.json() == {"error": "bad_image"}
    assert client.post("/compare", json={"image1": "", "image2": ""}).status_code == 401


def test_compare_looks_again_at_a_face_the_detector_is_unsure_of(client, api_key, need_models, monkeypatch):
    """A dark or AI-made picture whose face scores under the usual 0.7: /compare
    looks again at a lower bar and answers with a match score, not no_face."""
    from app.pipeline import face as facelib
    real = facelib.detect
    seen = []

    def unsure(img, min_score=facelib.DETECT_SCORE):  # the second photo's face only clears the lower bar
        seen.append(min_score)
        if img.shape[0] == 660 and min_score >= facelib.DETECT_SCORE:
            return []
        return real(img, min_score)
    monkeypatch.setattr(facelib, "detect", unsure)
    portrait, selfie = synth.jpeg(synth.face_bgr()), synth.jpeg(synth.selfie())  # selfie() is 660 px high
    r = client.post("/compare", headers=api_key, json={"image1": b64(portrait), "image2": b64(selfie)})
    assert r.status_code == 200, r.text
    assert r.json()["verified"] is True and r.json()["low_confidence"] == ["image2"]
    assert 0.5 in seen
    # still no face at the lower bar: no_face as before
    blank = synth.jpeg(np.full((600, 600, 3), 120, np.uint8))
    r = client.post("/compare", headers=api_key, json={"image1": b64(portrait), "image2": b64(blank)})
    assert r.status_code == 422 and r.json() == {"error": "no_face", "missing": "image2"}


def test_lower_bar_detector_is_put_back(need_models):
    from app.pipeline import face as facelib
    img = synth.selfie()
    facelib.detect(img, 0.5)
    facelib._load()
    assert facelib._det.getScoreThreshold() == pytest.approx(facelib.DETECT_SCORE)
