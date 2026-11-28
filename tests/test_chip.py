"""Passport chip (NFC): passive authentication and what it does to the decision."""
import pytest

from tests import chipsynth, synth
from tests.conftest import ADMIN
from tests.test_api import BASE

LINES = synth.td3_lines(number="C12345678")


@pytest.fixture
def csca(tmp_path, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "csca_dir", tmp_path)
    return tmp_path


def _run(client, key, chip_body):
    v = client.post(BASE, json={"document_type": "passport", "require_liveness": False, "external_ref": "chip"},
                    headers=key).json()
    for kind, data in (("document_front", synth.passport_image(LINES, synth.face_bgr())),
                       ("selfie", synth.jpeg(synth.selfie()))):
        assert client.put(f"{BASE}/{v['id']}/media/{kind}", files={"file": ("x.jpg", data, "image/jpeg")},
                          headers=key).status_code == 200
    if chip_body:
        r = client.put(f"{BASE}/{v['id']}/chip", json=chip_body, headers=key)
        assert r.status_code == 200, r.text
    client.post(f"{BASE}/{v['id']}/submit", headers=key)
    out = client.get(f"{BASE}/{v['id']}", headers=key).json()
    client.delete(f"{BASE}/{v['id']}", headers=key)
    return out, {c["name"]: c for c in out["result"]["checks"]}


def test_authentic_chip_confirms_and_its_photo_is_matched(client, api_key, csca, need_models):
    files, ca = chipsynth.chip_files(LINES, synth.face_bgr())
    (csca / "ut.pem").write_bytes(chipsynth.csca_pem(ca))
    v, c = _run(client, api_key, {**files, "access": "BAC"})
    assert c["chip"]["status"] == "pass" and c["chip"]["detail"]["issuer_country"] == "UT", c["chip"]
    assert c["face_match"]["status"] == "pass" and c["face_match"]["detail"]["id_photo"] == "chip"
    assert v["result"]["extracted"]["chip_verified"] is True
    # only the head turns (not sent here) stand between it and approval
    assert c["auto_approval"]["detail"]["missing"] == ["liveness"]


def test_altered_chip_is_rejected(client, api_key, csca, need_models):
    files, ca = chipsynth.chip_files(LINES, synth.face_bgr(), tamper=2)
    (csca / "ut.pem").write_bytes(chipsynth.csca_pem(ca))
    v, c = _run(client, api_key, files)
    assert v["status"] == "rejected" and c["chip"]["code"] == "chip_data_altered"


def test_chip_of_another_passport_is_rejected(client, api_key, csca, need_models):
    files, ca = chipsynth.chip_files(synth.td3_lines(number="Z99999997"), synth.face_bgr())
    (csca / "ut.pem").write_bytes(chipsynth.csca_pem(ca))
    v, c = _run(client, api_key, files)
    assert v["status"] == "rejected" and c["chip"]["code"] == "chip_mrz_mismatch"


def test_unknown_issuer_and_no_trust_list(client, api_key, csca, need_models):
    files, _ = chipsynth.chip_files(LINES, synth.face_bgr())
    other, _ = chipsynth.chip_files(LINES, synth.face_bgr())  # a different CA
    v, c = _run(client, api_key, files)  # empty trust folder
    assert c["chip"]["status"] == "skipped" and c["chip"]["code"] == "chip_issuer_not_checked"
    assert c["face_match"]["detail"]["id_photo"] == "printed"
    _, ca2 = chipsynth.chip_files(LINES, synth.face_bgr())
    (csca / "other.pem").write_bytes(chipsynth.csca_pem(ca2))
    v, c = _run(client, api_key, files)
    assert v["status"] == "review" and c["chip"]["code"] == "chip_issuer_unknown"


def test_chip_upload_is_checked(client, api_key):
    v = client.post(BASE, json={"document_type": "passport"}, headers=api_key).json()
    assert client.put(f"{BASE}/{v['id']}/chip", json={"sod": "%%%", "dg1": "AA=="}, headers=api_key).status_code == 422
    assert client.put(f"{BASE}/{v['id']}/chip", json={"dg1": "AA=="}, headers=api_key).status_code == 422
    h = client.post(BASE, json={"document_type": "passport"}, headers=api_key).json()
    token = h["hosted_url"].rsplit("/", 1)[-1]
    assert client.put(f"/v1/hosted/{token}/chip", json={"sod": "AA==", "dg1": "AA=="}).status_code == 428


def test_master_list_and_jpeg2000(tmp_path):
    from app.pipeline import chip
    files, ca = chipsynth.chip_files(LINES, synth.face_bgr(), jp2=True)
    (tmp_path / "ca.der").write_bytes(ca.public_bytes(__import__("cryptography").hazmat.primitives.serialization.Encoding.DER))
    r = chip.read(files, tmp_path)
    assert r.authentic and r.face is not None and r.mrz["document_number"] == "C12345678"


def test_hosted_gives_chip_keys_only_to_an_nfc_app(client, api_key, need_models):
    v = client.post(BASE, json={"document_type": "auto", "test": True}, headers=api_key).json()
    token = v["hosted_url"].rsplit("/", 1)[-1]
    client.post(f"/v1/hosted/{token}/consent", json={"accepted": True})
    doc = synth.passport_image(LINES, synth.face_bgr())
    up = client.put(f"/v1/hosted/{token}/media/document_front", files={"file": ("x.jpg", doc, "image/jpeg")}).json()
    assert up["document"]["chip"] is True and "chip_key" not in up["document"]
    up = client.put(f"/v1/hosted/{token}/media/document_front?nfc=1", files={"file": ("x.jpg", doc, "image/jpeg")}).json()
    assert up["document"]["chip_key"] == {"document_number": "C12345678", "date_of_birth": "1974-08-12",
                                          "expiry_date": "2032-04-15"}
    files, _ = chipsynth.chip_files(LINES, synth.face_bgr())
    assert client.put(f"/v1/hosted/{token}/chip", json=files).status_code == 200
    client.delete(f"/admin/api/verifications/{v['id']}", headers=ADMIN)
