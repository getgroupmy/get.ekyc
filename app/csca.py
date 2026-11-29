"""Country Signing CA certificates for the passport chip check, kept up to date
from the German BSI's CSCA Master List (free, commercial use allowed; it may
not be used in advertising or to suggest cooperation with the BSI).

`refresh()` fetches the BSI download page, downloads the list, and installs it
in <data>/csca/bsi-master-list.ml only when:
  * its CMS signature verifies, by a Master List Signer issued by a German
    CSCA in the list, and
  * after the first install, that German CSCA is one already trusted (the same
    key, or a link certificate signed by a trusted one), so a tampered download
    cannot bring its own root;
  * it holds a plausible number of certificates.
Every installed change is recorded in the changelog. The server checks once a
week by itself (housekeeping) and on demand from the console.
"""
from __future__ import annotations

import hashlib
import html
import io
import json
import logging
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from asn1crypto import cms
from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import NameOID

from .config import get_settings
from .pipeline import chip

log = logging.getLogger(__name__)

BSI_PAGE = "https://www.bsi.bund.de/SharedDocs/Downloads/DE/BSI/ElekAusweise/CSCA/GermanMasterList.html"
FILE = "bsi-master-list.ml"
STATE = "bsi-master-list.json"
MIN_CERTS = 100
CHECK_EVERY = timedelta(days=7)


class CscaError(RuntimeError):
    pass


def folder() -> Path:
    s = get_settings()
    return s.csca_dir or s.data_dir / "csca"


def _country(c: x509.Certificate) -> str | None:
    v = c.subject.get_attributes_for_oid(NameOID.COUNTRY_NAME)
    return str(v[0].value).upper() if v else None


def _key_id(c: x509.Certificate) -> str:
    from asn1crypto import x509 as ax509
    spki = ax509.Certificate.load(c.public_bytes(serialization.Encoding.DER))["tbs_certificate"]["subject_public_key_info"]
    return hashlib.sha256(spki.dump()).hexdigest()


def inspect(blob: bytes) -> dict:
    """Verify a master list's own signature and describe it. Raises CscaError."""
    try:
        signed = cms.ContentInfo.load(blob)["content"]
        certs, bad = chip.master_list_certs(blob)
        signer_info = signed["signer_infos"][0]
        signers = [x509.load_der_x509_certificate(c.chosen.dump()) for c in signed["certificates"]]
    except Exception as exc:  # noqa: BLE001
        raise CscaError(f"not a CSCA master list: {exc}") from exc
    if len(certs) < MIN_CERTS:
        raise CscaError(f"only {len(certs)} certificates in the list")
    content = signed["encap_content_info"]["content"].native
    digest = signer_info["digest_algorithm"]["algorithm"].native
    attrs = signer_info["signed_attrs"]
    md = next((a["values"][0].native for a in attrs if a["type"].native == "message_digest"), None)
    if md != hashlib.new(digest, content).digest():
        raise CscaError("the list's content does not match its signature")
    algo = signer_info["signature_algorithm"]["algorithm"].native
    signer = None
    for cand in signers:
        try:
            chip.verify_by(cand, signer_info["signature"].native, b"\x31" + attrs.dump()[1:], digest,
                           "rsassa_pss" if "pss" in algo else algo)
            signer = cand
            break
        except (InvalidSignature, UnsupportedAlgorithm, ValueError, TypeError):
            continue
    if signer is None:
        raise CscaError("the list's signature does not verify")
    roots = [c for c in certs if _country(c) == "DE" and chip._issued_by(signer, c)]
    if not roots:
        raise CscaError("the list's signer is not issued by a German CSCA in it")
    countries = sorted({c for c in map(_country, certs) if c})
    return {"certificates": len(certs), "unreadable": bad, "countries": countries,
            "sha256": hashlib.sha256(blob).hexdigest(), "roots": roots, "certs": certs}


def _issued_label(name: str) -> str | None:
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", name)
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None


def _state() -> dict:
    p = folder() / STATE
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(st: dict) -> None:
    folder().mkdir(parents=True, exist_ok=True)
    tmp = folder() / (STATE + ".tmp")
    tmp.write_text(json.dumps(st, indent=1), encoding="utf-8")
    tmp.replace(folder() / STATE)


def status() -> dict:
    st = _state()
    others = [p.name for p in folder().iterdir() if p.is_file() and p.name not in (FILE, STATE)
              and p.suffix.lower() in (".pem", ".crt", ".cer", ".der", ".ml")] if folder().is_dir() else []
    return {"installed": (folder() / FILE).exists(), "issued": st.get("issued"), "certificates": st.get("certificates"),
            "countries": st.get("countries", []), "installed_at": st.get("installed_at"),
            "checked_at": st.get("checked_at"), "last_result": st.get("last_result"), "other_files": sorted(others),
            "trusted_total": len(chip.trusted_cscas(folder())), "source": BSI_PAGE}


def _download(client: httpx.Client) -> tuple[bytes, str]:
    page = client.get(BSI_PAGE)
    page.raise_for_status()
    m = re.search(r'href="([^"]*GermanMasterList\.zip[^"]*)"', page.text)
    if not m:
        raise CscaError("the BSI page no longer links a GermanMasterList.zip")
    url = httpx.URL(BSI_PAGE).join(html.unescape(m.group(1)))
    if url.host not in ("www.bsi.bund.de", "bsi.bund.de"):
        raise CscaError(f"the download is not on bsi.bund.de ({url.host})")
    r = client.get(url)
    r.raise_for_status()
    if len(r.content) > 20 * 1024 * 1024:
        raise CscaError("the download is too large")
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        names = [n for n in z.namelist() if n.lower().endswith(".ml")]
        if len(names) != 1:
            raise CscaError(f"expected one .ml file in the zip, found {len(names)}")
        return z.read(names[0]), names[0]


def install(blob: bytes, name: str, by: str = "system") -> dict:
    """Verify and install a master list; record the change. Returns what happened."""
    from . import system
    info = inspect(blob)
    st = _state()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    st["checked_at"] = now
    if st.get("sha256") == info["sha256"] and (folder() / FILE).exists():
        st["last_result"] = "up to date"
        _save_state(st)
        return {"changed": False, "issued": st.get("issued"), "certificates": info["certificates"]}
    # after the first install, only a list whose German root we already trust
    trusted = set(st.get("trusted_roots", []))
    if trusted:
        current = {_key_id(r) for r in info["roots"]}
        linked = any(_key_id(r) in trusted for r in info["roots"]) or any(
            chip._issued_by(link, old) for link in info["certs"] if _key_id(link) in current
            for old in info["certs"] if _key_id(old) in trusted and _country(old) == "DE")
        if not linked:
            st["last_result"] = "refused: the list's German root is not one already trusted"
            _save_state(st)
            raise CscaError(st["last_result"])
    before = set(st.get("countries", []))
    folder().mkdir(parents=True, exist_ok=True)
    tmp = folder() / (FILE + ".tmp")
    tmp.write_bytes(blob)
    tmp.replace(folder() / FILE)
    issued = _issued_label(name)
    old_issued = st.get("issued")
    st.update({"issued": issued, "file": name, "sha256": info["sha256"], "certificates": info["certificates"],
               "unreadable": info["unreadable"], "countries": info["countries"], "installed_at": now,
               "last_result": "installed",
               "trusted_roots": sorted(trusted | {_key_id(r) for r in info["roots"]})})
    _save_state(st)
    added = sorted(set(info["countries"]) - before) if before else []
    removed = sorted(before - set(info["countries"]))
    detail = f"{info['certificates']} certificates from {len(info['countries'])} countries"
    if info["unreadable"]:
        detail += f" ({info['unreadable']} malformed, skipped)"
    changes = [{"subject": detail, "commit": "BSI", "date": now}]
    if added:
        changes.append({"subject": "Countries added: " + ", ".join(added), "commit": "BSI", "date": now})
    if removed:
        changes.append({"subject": "Countries removed: " + ", ".join(removed), "commit": "BSI", "date": now})
    system.record({"status": "updated", "kind": "csca", "how": "certificates", "by": by,
                   "from": old_issued, "to": issued, "changes": changes})
    log.info("CSCA master list %s installed: %s", issued, detail)
    return {"changed": True, "issued": issued, "from": old_issued, "certificates": info["certificates"],
            "countries": len(info["countries"]), "added": added, "removed": removed}


def refresh(by: str = "system", client: httpx.Client | None = None) -> dict:
    """Download the BSI list and install it if it changed."""
    own = client is None
    client = client or httpx.Client(timeout=60, follow_redirects=True,
                                    headers={"User-Agent": "get.ekyc certificate updater"})
    try:
        blob, name = _download(client)
    except (httpx.HTTPError, zipfile.BadZipFile, CscaError) as exc:
        st = _state()
        st.update({"checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   "last_result": f"download failed: {exc}"[:300]})
        _save_state(st)
        raise CscaError(st["last_result"]) from exc
    finally:
        if own:
            client.close()
    return install(blob, name, by)


def due() -> bool:
    st = _state()
    if not (folder() / FILE).exists():
        return True
    try:
        last = datetime.fromisoformat(st["checked_at"])
    except (KeyError, ValueError):
        return True
    return datetime.now(timezone.utc) - last > CHECK_EVERY
