"""The chip of an ePassport or eMRTD identity card (ICAO 9303 parts 10-11).

The phone reads the chip over NFC (Basic Access Control or PACE, keyed by the
printed machine-readable lines) and sends its files: EF.SOD, DG1 (the MRZ) and
DG2 (the holder's photo). Here, passive authentication:

  1. every data group's hash matches the one listed in EF.SOD (nothing on the
     chip was changed since it was issued);
  2. EF.SOD's signature verifies with the Document Signer certificate it
     carries (the data was signed by whoever holds that key);
  3. that certificate was issued by a Country Signing CA we trust (the signer
     is the issuing country). Trusted CSCAs are the certificates, or ICAO /
     national master lists (.ml), the owner puts in EKYC_CSCA_DIR.

Without step 3 the chip is consistent but its issuer unproven: it does not
confirm the document. A cloned chip (copied files) passes passive
authentication; the selfie must still match the chip's photo and liveness
must pass. Nothing here talks to the chip: the phone does.
"""
from __future__ import annotations

import base64
import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from asn1crypto import cms, core, x509
from cryptography import x509 as cx509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from . import ecc, mrz

log = logging.getLogger(__name__)


# --- ASN.1 of the LDS security object ---------------------------------------------------
class DataGroupHash(core.Sequence):
    _fields = [("data_group_number", core.Integer), ("data_group_hash_value", core.OctetString)]


class DataGroupHashes(core.SequenceOf):
    _child_spec = DataGroupHash


class LDSSecurityObject(core.Sequence):
    _fields = [
        ("version", core.Integer),
        ("hash_algorithm", cms.DigestAlgorithm),
        ("data_group_hash_values", DataGroupHashes),
        ("lds_version_info", core.Any, {"optional": True}),
    ]


class _CertSet(core.SetOf):
    _child_spec = x509.Certificate


class CscaMasterList(core.Sequence):
    _fields = [("version", core.Integer), ("cert_list", _CertSet)]


_HASHES = {"sha1": hashes.SHA1, "sha224": hashes.SHA224, "sha256": hashes.SHA256,
           "sha384": hashes.SHA384, "sha512": hashes.SHA512}


class ChipError(ValueError):
    """The files sent are not chip files we can read."""


@dataclass
class ChipResult:
    hashes_ok: bool = False
    signature_ok: bool = False
    issuer_trusted: bool | None = None  # None: no trusted CSCA list here
    issuer_country: str | None = None
    hash_algorithm: str | None = None
    bad_groups: list[int] = field(default_factory=list)
    mrz: dict | None = None
    face: np.ndarray | None = None
    problem: str | None = None

    @property
    def authentic(self) -> bool:
        """Passive authentication passed all the way to a trusted CSCA."""
        return self.hashes_ok and self.signature_ok and self.issuer_trusted is True


# --- reading the files -----------------------------------------------------------------
def _tlv(data: bytes, pos: int = 0) -> tuple[int, int, int]:
    """(tag, value start, value end) of the BER-TLV at pos."""
    tag = data[pos]
    pos += 1
    if tag & 0x1F == 0x1F:  # multi-byte tag
        tag = (tag << 8) | data[pos]
        pos += 1
        while data[pos - 1] & 0x80:
            tag = (tag << 8) | data[pos]
            pos += 1
    ln = data[pos]
    pos += 1
    if ln & 0x80:
        n = ln & 0x7F
        ln = int.from_bytes(data[pos:pos + n], "big")
        pos += n
    if pos + ln > len(data):
        raise ChipError("truncated chip file")
    return tag, pos, pos + ln


def _find(data: bytes, want: int, start: int = 0, end: int | None = None) -> bytes | None:
    """The value of the first TLV tagged `want`, searching nested constructed TLVs."""
    end = len(data) if end is None else end
    pos = start
    while pos < end:
        try:
            tag, vs, ve = _tlv(data, pos)
        except (IndexError, ChipError):
            return None
        if tag == want:
            return data[vs:ve]
        first = tag >> 8 * ((tag.bit_length() - 1) // 8)
        if first & 0x20:  # constructed: look inside
            hit = _find(data, want, vs, ve)
            if hit is not None:
                return hit
        pos = ve
    return None


def read_dg1(dg1: bytes) -> dict | None:
    """The MRZ the chip holds, parsed and check-digit validated like a printed one."""
    raw = _find(dg1, 0x5F1F)
    if raw is None:
        return None
    s = raw.decode("ascii", "replace").replace("\n", "")
    if len(s) == 88:
        return mrz.parse_td3(s[:44], s[44:])
    if len(s) == 90:
        return mrz.parse_td1(s[:30], s[30:60], s[60:])
    if len(s) == 72:
        return mrz.parse_td2(s[:36], s[36:])
    return None


def read_dg2_face(dg2: bytes) -> np.ndarray | None:
    """The holder's photo: a JPEG or JPEG 2000 inside the biometric template."""
    import cv2
    starts = [dg2.find(m) for m in (b"\xff\xd8\xff", b"\x00\x00\x00\x0cjP  ", b"\xff\x4f\xff\x51")]
    for s in sorted(x for x in starts if x >= 0):
        img = cv2.imdecode(np.frombuffer(dg2[s:], np.uint8), cv2.IMREAD_COLOR)
        if img is not None and img.size:
            return img
    return None


# --- trusted Country Signing CAs ---------------------------------------------------------
_trust_cache: dict[str, list[cx509.Certificate]] = {}


def master_list_certs(blob: bytes) -> tuple[list[cx509.Certificate], int]:
    """The certificates in a master list (CMS SignedData around a CscaMasterList),
    and how many could not be parsed (a few countries' are malformed; skipped)."""
    info = cms.ContentInfo.load(blob)
    ml = CscaMasterList.load(info["content"]["encap_content_info"]["content"].native)
    certs, bad = [], 0
    for c in ml["cert_list"]:
        try:
            certs.append(cx509.load_der_x509_certificate(c.dump()))
        except ValueError:
            bad += 1
    return certs, bad


def _load_certs(blob: bytes) -> list[cx509.Certificate]:
    if b"-----BEGIN CERTIFICATE-----" in blob:
        return list(cx509.load_pem_x509_certificates(blob))
    try:
        return [cx509.load_der_x509_certificate(blob)]
    except ValueError:
        pass
    try:
        return master_list_certs(blob)[0]
    except Exception:  # noqa: BLE001 - not a master list either
        log.warning("CSCA store: a file that is neither a certificate nor a master list was skipped")
        return []


def trusted_cscas(folder: Path | None) -> list[cx509.Certificate]:
    if folder is None or not folder.is_dir():
        return []
    key = str(folder) + ":" + ",".join(f"{p.name}{p.stat().st_mtime_ns}" for p in sorted(folder.iterdir()))
    if key not in _trust_cache:
        certs: list[cx509.Certificate] = []
        for p in sorted(folder.iterdir()):
            if p.is_file() and p.suffix.lower() in (".pem", ".crt", ".cer", ".der", ".ml"):
                certs += _load_certs(p.read_bytes())
        _trust_cache.clear()
        _trust_cache[key] = certs
    return _trust_cache[key]


def verify_by(cert: cx509.Certificate, signature: bytes, data: bytes, hash_name: str, algo: str = "") -> None:
    """Raises InvalidSignature unless `cert`'s key signed `data`. Keys on curves
    given by explicit parameters (Brainpool…), which cryptography refuses, are
    checked by ecc.verify."""
    try:
        pub = cert.public_key()
    except (UnsupportedAlgorithm, ValueError):
        spki = x509.Certificate.load(cert.public_bytes(serialization.Encoding.DER))[
            "tbs_certificate"]["subject_public_key_info"].dump()
        if not ecc.verify(spki, signature, data, hash_name):
            raise InvalidSignature("ECDSA (explicit curve) signature does not verify") from None
        return
    _verify(pub, signature, data, hash_name, algo)


def _verify(pub, signature: bytes, data: bytes, hash_name: str, algo: str) -> None:
    h = _HASHES[hash_name]()
    if isinstance(pub, rsa.RSAPublicKey):
        if algo == "rsassa_pss":
            pub.verify(signature, data, padding.PSS(mgf=padding.MGF1(h), salt_length=padding.PSS.AUTO), h)
        else:
            pub.verify(signature, data, padding.PKCS1v15(), h)
    elif isinstance(pub, ec.EllipticCurvePublicKey):
        pub.verify(signature, data, ec.ECDSA(h))
    else:
        raise InvalidSignature("unsupported key")


def _issued_by(cert: cx509.Certificate, ca: cx509.Certificate) -> bool:
    if cert.issuer != ca.subject:
        return False
    try:
        cert.verify_directly_issued_by(ca)
        return True
    except (ValueError, TypeError, InvalidSignature):
        return False
    except UnsupportedAlgorithm:
        try:
            verify_by(ca, cert.signature, cert.tbs_certificate_bytes, cert.signature_hash_algorithm.name)
            return True
        except (InvalidSignature, ValueError, TypeError, UnsupportedAlgorithm):
            return False


# --- passive authentication ---------------------------------------------------------------
def authenticate(sod: bytes, groups: dict[int, bytes], csca_dir: Path | None,
                 now: datetime | None = None) -> ChipResult:
    out = ChipResult()
    body = _find(sod, 0x77)
    try:
        info = cms.ContentInfo.load(body if body is not None else sod)
        signed = info["content"]
        lds = LDSSecurityObject.load(signed["encap_content_info"]["content"].native)
    except Exception as exc:  # noqa: BLE001
        raise ChipError("EF.SOD is not a signed LDS security object") from exc

    hash_name = lds["hash_algorithm"]["algorithm"].native
    if hash_name not in _HASHES:
        raise ChipError(f"unsupported hash {hash_name}")
    out.hash_algorithm = hash_name
    listed = {int(d["data_group_number"].native): d["data_group_hash_value"].native
              for d in lds["data_group_hash_values"]}
    for n, data in groups.items():
        want = listed.get(n)
        got = hashlib.new(hash_name, data).digest()
        if want is None or want != got:
            out.bad_groups.append(n)
    out.hashes_ok = bool(groups) and not out.bad_groups

    # the signature, by the Document Signer certificate inside EF.SOD
    try:
        signer = signed["signer_infos"][0]
        certs = [c.chosen for c in signed["certificates"]] if signed["certificates"].native else []
        if not certs:
            raise ChipError("EF.SOD carries no Document Signer certificate")
        dsc = cx509.load_der_x509_certificate(certs[0].dump())
        content = signed["encap_content_info"]["content"].native
        digest_name = signer["digest_algorithm"]["algorithm"].native
        if signer["signed_attrs"].native:
            attrs = signer["signed_attrs"]
            md = next(a["values"][0].native for a in attrs if a["type"].native == "message_digest")
            if md != hashlib.new(digest_name, content).digest():
                raise InvalidSignature("message digest differs")
            to_verify = b"\x31" + attrs.dump()[1:]  # signed as a SET OF, not as the [0] it is stored as
        else:
            to_verify = content
        sig_algo = signer["signature_algorithm"]["algorithm"].native
        verify_by(dsc, signer["signature"].native, to_verify, digest_name,
                  "rsassa_pss" if "pss" in sig_algo else sig_algo)
        out.signature_ok = True
    except (InvalidSignature, UnsupportedAlgorithm, ValueError, KeyError, IndexError, TypeError) as exc:
        out.problem = f"signature: {type(exc).__name__}"
        return out

    try:
        out.issuer_country = next(a.value for a in dsc.issuer if a.oid == cx509.NameOID.COUNTRY_NAME)
    except StopIteration:
        out.issuer_country = None

    cscas = trusted_cscas(csca_dir)
    if not cscas:
        out.issuer_trusted = None
        return out
    now = now or datetime.now(timezone.utc)
    out.issuer_trusted = any(_issued_by(dsc, ca) and ca.not_valid_before_utc <= now for ca in cscas)
    if not out.issuer_trusted:
        out.problem = "the Document Signer is not issued by a trusted CSCA"
    return out


def read(files: dict[str, str], csca_dir: Path | None) -> ChipResult:
    """files: base64 of "sod", "dg1", "dg2" (and any other "dgN" read)."""
    try:
        raw = {k: base64.b64decode(v, validate=True) for k, v in files.items()
               if isinstance(v, str) and (k == "sod" or (k.startswith("dg") and k[2:].isdigit()))}
    except ValueError as exc:
        raise ChipError("chip files must be base64") from exc
    if "sod" not in raw or "dg1" not in raw:
        raise ChipError("EF.SOD and DG1 are needed")
    groups = {int(k[2:]): v for k, v in raw.items() if k.startswith("dg") and k[2:].isdigit()}
    out = authenticate(raw["sod"], groups, csca_dir)
    out.mrz = read_dg1(raw["dg1"])
    if "dg2" in raw:
        out.face = read_dg2_face(raw["dg2"])
    return out
