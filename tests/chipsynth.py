"""A made-up ePassport chip for the tests: a Country Signing CA, a Document
Signer it issued, and EF.SOD / DG1 / DG2 signed the way ICAO 9303 says."""
from __future__ import annotations

import base64
import hashlib
from datetime import datetime, timedelta, timezone

import cv2
from asn1crypto import algos, cms, core
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509.oid import NameOID

from app.pipeline.chip import DataGroupHash, DataGroupHashes, LDSSecurityObject

LDS_OID = "2.23.136.1.1.1"


def _name(cn: str, country: str = "UT") -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COUNTRY_NAME, country), x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def make_pki(country: str = "UT"):
    now = datetime.now(timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = (x509.CertificateBuilder().subject_name(_name("CSCA", country)).issuer_name(_name("CSCA", country))
          .public_key(ca_key.public_key()).serial_number(1).not_valid_before(now - timedelta(days=400))
          .not_valid_after(now + timedelta(days=4000))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .sign(ca_key, hashes.SHA256()))
    ds_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    dsc = (x509.CertificateBuilder().subject_name(_name("DS", country)).issuer_name(ca.subject)
           .public_key(ds_key.public_key()).serial_number(2).not_valid_before(now - timedelta(days=30))
           .not_valid_after(now + timedelta(days=3000)).sign(ca_key, hashes.SHA256()))
    return ca, dsc, ds_key


def _tlv(tag: bytes, value: bytes) -> bytes:
    n = len(value)
    ln = bytes([n]) if n < 0x80 else (b"\x81" + bytes([n]) if n < 0x100 else b"\x82" + n.to_bytes(2, "big"))
    return tag + ln + value


def dg1(lines: tuple[str, str]) -> bytes:
    return _tlv(b"\x61", _tlv(b"\x5f\x1f", "".join(lines).encode()))


def dg2(face_bgr, jp2: bool = False) -> bytes:
    ok, img = cv2.imencode(".jp2" if jp2 else ".jpg", cv2.resize(face_bgr, (240, 320)))
    assert ok
    # a much simplified biometric template: what matters is the image inside it
    return _tlv(b"\x75", _tlv(b"\x7f\x61", _tlv(b"\x02", b"\x01") + _tlv(b"\x7f\x60", _tlv(b"\x5f\x2e", b"FAC\x00" + img.tobytes()))))


def sod(groups: dict[int, bytes], dsc, ds_key, *, tamper: int | None = None) -> bytes:
    lds = LDSSecurityObject({
        "version": 0,
        "hash_algorithm": {"algorithm": "sha256"},
        "data_group_hash_values": DataGroupHashes([
            DataGroupHash({"data_group_number": n,
                           "data_group_hash_value": hashlib.sha256(d + (b"x" if n == tamper else b"")).digest()})
            for n, d in sorted(groups.items())]),
    }).dump()
    attrs = cms.CMSAttributes([
        cms.CMSAttribute({"type": "content_type", "values": [LDS_OID]}),
        cms.CMSAttribute({"type": "message_digest", "values": [hashlib.sha256(lds).digest()]}),
    ])
    signature = ds_key.sign(attrs.dump(), padding.PKCS1v15(), hashes.SHA256())
    cert = cms.Certificate.load(dsc.public_bytes(serialization.Encoding.DER))
    signed = cms.SignedData({
        "version": "v3",
        "digest_algorithms": [algos.DigestAlgorithm({"algorithm": "sha256"})],
        "encap_content_info": {"content_type": LDS_OID, "content": core.ParsableOctetString(lds)},
        "certificates": [cert],
        "signer_infos": [cms.SignerInfo({
            "version": "v1",
            "sid": cms.SignerIdentifier({"issuer_and_serial_number": cms.IssuerAndSerialNumber({
                "issuer": cert.issuer, "serial_number": cert.serial_number})}),
            "digest_algorithm": {"algorithm": "sha256"},
            "signed_attrs": attrs,
            "signature_algorithm": {"algorithm": "sha256_rsa"},
            "signature": signature,
        })],
    })
    info = cms.ContentInfo({"content_type": "signed_data", "content": signed}).dump()
    return _tlv(b"\x77", info)


def chip_files(lines: tuple[str, str], face_bgr, *, tamper: int | None = None, jp2: bool = False):
    """(files as the phone sends them, the CSCA certificate)."""
    ca, dsc, ds_key = make_pki()
    groups = {1: dg1(lines), 2: dg2(face_bgr, jp2)}
    files = {"sod": sod(groups, dsc, ds_key, tamper=tamper), "dg1": groups[1], "dg2": groups[2]}
    return {k: base64.b64encode(v).decode() for k, v in files.items()}, ca


def csca_pem(ca) -> bytes:
    return ca.public_bytes(serialization.Encoding.PEM)


def master_list(certs: list, country: str = "DE", pki=None):
    """A CSCA master list signed by a Master List Signer of a made-up `country` CSCA
    (which is in the list, as Germany's is). Returns (bytes, the PKI used: pass it
    back to sign a later list under the same root)."""
    from app.pipeline.chip import CscaMasterList, _CertSet
    pki = pki or make_pki(country)
    root, signer_cert, signer_key = pki
    body = CscaMasterList({"version": 0, "cert_list": _CertSet([
        cms.Certificate.load(c.public_bytes(serialization.Encoding.DER)) for c in [root, *certs]])}).dump()
    attrs = cms.CMSAttributes([
        cms.CMSAttribute({"type": "content_type", "values": ["2.23.136.1.1.2"]}),
        cms.CMSAttribute({"type": "message_digest", "values": [hashlib.sha256(body).digest()]}),
    ])
    sig = signer_key.sign(attrs.dump(), padding.PKCS1v15(), hashes.SHA256())
    cert = cms.Certificate.load(signer_cert.public_bytes(serialization.Encoding.DER))
    signed = cms.SignedData({
        "version": "v3", "digest_algorithms": [algos.DigestAlgorithm({"algorithm": "sha256"})],
        "encap_content_info": {"content_type": "2.23.136.1.1.2", "content": core.ParsableOctetString(body)},
        "certificates": [cert],
        "signer_infos": [cms.SignerInfo({
            "version": "v1",
            "sid": cms.SignerIdentifier({"issuer_and_serial_number": cms.IssuerAndSerialNumber({
                "issuer": cert.issuer, "serial_number": cert.serial_number})}),
            "digest_algorithm": {"algorithm": "sha256"}, "signed_attrs": attrs,
            "signature_algorithm": {"algorithm": "sha256_rsa"}, "signature": sig})],
    })
    return cms.ContentInfo({"content_type": "signed_data", "content": signed}).dump(), pki
