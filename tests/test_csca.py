"""Country Signing CA certificates: the BSI master list updater and the
explicit-curve ECDSA check (Brainpool keys, as Germany's)."""
import io
import zipfile

import httpx
import pytest

from tests import chipsynth
from tests.conftest import ADMIN


@pytest.fixture
def store(tmp_path, monkeypatch):
    from app import csca
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "csca_dir", tmp_path / "csca")
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    monkeypatch.setattr(csca, "MIN_CERTS", 2)
    return tmp_path / "csca"


def _bsi(ml: bytes, name: str = "DE_ML_2026-10-01-11-50-52.ml"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(name, ml)
    zipped = buf.getvalue()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith(".html"):
            return httpx.Response(200, text='<a href="/SharedDocs/Downloads/DE/BSI/ElekAusweise/CSCA/'
                                            'GermanMasterList.zip?__blob=publicationFile&amp;v=112">zip</a>')
        assert req.url.host == "www.bsi.bund.de" and req.url.params["v"] == "112"
        return httpx.Response(200, content=zipped)
    return httpx.Client(transport=httpx.MockTransport(handler))


def _countries(*codes):
    return [chipsynth.make_pki(c)[0] for c in codes]


def test_install_update_and_refuse_a_foreign_root(store):
    from app import csca, system
    ml, pki = chipsynth.master_list(_countries("MY", "SG"))
    out = csca.refresh(by="test", client=_bsi(ml))
    assert out["changed"] and out["issued"] == "2026-10-01" and out["certificates"] == 3
    s = csca.status()
    assert s["installed"] and "MY" in s["countries"] and s["trusted_total"] == 3
    entry = system.changelog()[0]
    assert entry["kind"] == "csca" and entry["to"] == "2026-10-01" and "3 certificates" in entry["changes"][0]["subject"]

    assert csca.refresh(client=_bsi(ml))["changed"] is False  # the same list: nothing to do

    # a newer list under the same German root is taken, and says what is new
    newer, _ = chipsynth.master_list(_countries("MY", "SG", "TH"), pki=pki)
    out = csca.refresh(client=_bsi(newer, "DE_ML_2027-01-01-00-00-00.ml"))
    assert out["changed"] and out["from"] == "2026-10-01" and out["issued"] == "2027-01-01" and out["added"] == ["TH"]
    assert system.changelog()[0]["from"] == "2026-10-01"
    ml2, _ = chipsynth.master_list(_countries("MY", "SG", "TH", "ID"))
    # a list signed under a German root we never trusted (a tampered download) is refused
    with pytest.raises(csca.CscaError, match="not one already trusted"):
        csca.refresh(client=_bsi(ml2, "DE_ML_2027-04-01-00-00-00.ml"))
    assert csca.status()["issued"] == "2027-01-01"


def test_a_broken_or_unsigned_download_is_refused(store):
    from app import csca
    ml, _ = chipsynth.master_list(_countries("MY", "SG"))
    tampered = bytearray(ml)
    tampered[len(tampered) // 2] ^= 0xFF
    with pytest.raises(csca.CscaError):
        csca.refresh(client=_bsi(bytes(tampered)))
    assert not csca.status()["installed"]
    ml_other, _ = chipsynth.master_list(_countries("MY", "SG"), country="FR")  # not signed by a German CSCA
    with pytest.raises(csca.CscaError, match="German CSCA"):
        csca.refresh(client=_bsi(ml_other))


def test_console_shows_and_refreshes(client, store, monkeypatch):
    from app import csca
    ml, _ = chipsynth.master_list(_countries("MY", "SG"))
    real = csca.refresh
    monkeypatch.setattr(csca, "refresh", lambda by="system", client=None: real(by, _bsi(ml)))
    assert client.get("/admin/api/csca", headers=ADMIN).json()["installed"] is False
    r = client.post("/admin/api/csca/refresh", headers=ADMIN).json()
    assert r["changed"] and r["installed"] and "MY" in r["countries"]
    assert client.post("/admin/api/csca/refresh", headers=ADMIN).json()["changed"] is False


def test_explicit_curve_ecdsa():
    """A P-256 key written with explicit domain parameters (how Brainpool CSCAs
    are encoded): cryptography refuses such keys, ecc.verify checks them."""
    import hashlib

    from asn1crypto import keys
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from app.pipeline import ecc
    k = ec.generate_private_key(ec.SECP256R1())
    pub = k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    p = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
    spec = keys.SpecifiedECDomain({
        "version": "ecdpVer1",
        "field_id": {"field_type": "prime_field", "parameters": p},
        "curve": {"a": (p - 3).to_bytes(32, "big"),
                  "b": bytes.fromhex("5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B")},
        "base": bytes.fromhex("04" "6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296"
                              "4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5"),
        "order": 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551,
    })
    spki = keys.PublicKeyInfo({"algorithm": {"algorithm": "ec", "parameters": keys.ECDomainParameters(
        name="specified", value=spec)}, "public_key": pub}).dump()
    sig = k.sign(b"chip data", ec.ECDSA(hashes.SHA256()))
    assert ecc.verify(spki, sig, b"chip data", "sha256")
    assert not ecc.verify(spki, sig, b"chip data!", "sha256")
    assert hashlib  # used for clarity of the hash name above
