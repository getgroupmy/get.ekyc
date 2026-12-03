"""One more OCR reading from another OCR system, next to the local engines.

The owner switches it on in the console (System → Other OCR system). Its text
joins the local readings as one more vote: it never replaces them, and when the
other system is slow, down or wrong the check goes on with the local ones.

Providers (add one by writing a small class and listing it in PROVIDERS):
  getocr     GET.ocr, the organisation's own OCR server (POST /v1/ocr)
  http_json  any OCR that takes an image by HTTP and answers JSON with the text:
             the address, the key's header, how the image is sent and where the
             text is in the answer are all settings, so most systems need no code

The image leaves this server for the system chosen. GET.ocr is the
organisation's own; for anyone else's, the privacy notice must say so.
"""
from __future__ import annotations

import base64
import json
import logging
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import cv2
import httpx
import numpy as np

from .. import crypto
from ..config import get_settings

log = logging.getLogger(__name__)

FILE = "external_ocr.json"
MAX_SIDE = 2000  # the image is sent as a JPEG no larger than this
PAUSE_AFTER_FAILURE_S = 60  # after a failure, leave the other system alone for a while


class OcrError(RuntimeError):
    pass


@dataclass
class Config:
    enabled: bool = False
    provider: str = "getocr"
    url: str = ""  # getocr: the server's address; http_json: the whole endpoint
    key: str = ""  # kept encrypted on disk, never returned
    timeout_s: float = 8.0
    # http_json only -----------------------------------------------------------
    key_header: str = "X-API-Key"  # e.g. "Authorization" with key_prefix "Bearer "
    key_prefix: str = ""
    image_as: str = "base64"  # base64 (in a JSON body) | multipart (a file upload)
    image_field: str = "file"  # the JSON key, or the form field's name
    extra: dict = field(default_factory=dict)  # other JSON keys / form fields to send
    text_path: str = "text"  # where the text is in the answer, e.g. "result.text" or "pages.0.text"
    # What the document is, sent with each image so the other system need not work it out
    # (when get.ekyc knows): the field names to send them under. Empty = do not send.
    type_field: str = "document_type"  # e.g. "driving_licence", "national_id", "passport"
    name_field: str = "document_name"  # e.g. "Driving licence"


# --- providers -----------------------------------------------------------------------------
class GetOcr:
    """GET.ocr: POST {url}/v1/ocr {"file": <base64>, "detail": "text"} with X-API-Key -> {"text": …}."""
    name = "GET.ocr (your own OCR server)"

    @staticmethod
    def read(cfg: Config, jpeg: bytes, client: httpx.Client, hint: dict | None = None) -> str:
        # GET.ocr's own "type" option means "read these fields with the model", a slower job, so the
        # hint goes as document_type / document_name / side: ignored by GET.ocr until it reads them.
        r = client.post(cfg.url.rstrip("/") + "/v1/ocr", headers={"X-API-Key": cfg.key},
                        json={"file": base64.b64encode(jpeg).decode(), "detail": "text", **_hint_fields(cfg, hint)})
        if r.status_code >= 300:
            raise OcrError(_why(r))
        text = r.json().get("text")
        return text if isinstance(text, str) else ""


class HttpJson:
    """Any OCR over HTTP that answers JSON: see the Config fields."""
    name = "Another OCR system (HTTP + JSON)"

    @staticmethod
    def read(cfg: Config, jpeg: bytes, client: httpx.Client, hint: dict | None = None) -> str:
        headers = {cfg.key_header: cfg.key_prefix + cfg.key} if cfg.key and cfg.key_header else {}
        more = {**cfg.extra, **_hint_fields(cfg, hint)}
        if cfg.image_as == "multipart":
            r = client.post(cfg.url, headers=headers, data={k: str(v) for k, v in more.items()},
                            files={cfg.image_field: ("document.jpg", jpeg, "image/jpeg")})
        else:
            r = client.post(cfg.url, headers=headers,
                            json={**more, cfg.image_field: base64.b64encode(jpeg).decode()})
        if r.status_code >= 300:
            raise OcrError(_why(r))
        return pick_text(r.json(), cfg.text_path)


def _hint_fields(cfg: Config, hint: dict | None) -> dict:
    """The document's type and name under the configured field names, plus the side."""
    if not hint:
        return {}
    out = {}
    if cfg.type_field and hint.get("document_type"):
        out[cfg.type_field] = hint["document_type"]
    if cfg.name_field and hint.get("document_name"):
        out[cfg.name_field] = hint["document_name"]
    if out and hint.get("side"):
        out["side"] = hint["side"]
    return out


PROVIDERS = {"getocr": GetOcr, "http_json": HttpJson}


def _why(r: httpx.Response) -> str:
    try:
        b = r.json()
        why = b.get("message") or b.get("error") or b.get("detail")
    except (ValueError, AttributeError):
        why = None
    return f"HTTP {r.status_code}" + (f": {str(why)[:160]}" if why else "")


def pick_text(body, path: str) -> str:  # noqa: ANN001
    """The text at a dotted path in a JSON answer ("result.text", "pages.0.text").
    A list of strings, or of objects where the path goes on, is joined by lines."""
    node = body
    parts = [p for p in path.split(".") if p]
    for i, p in enumerate(parts):
        if isinstance(node, list):
            if p.isdigit():
                node = node[int(p)] if int(p) < len(node) else None
            else:  # the same path inside each item
                rest = ".".join(parts[i:])
                return "\n".join(t for t in (pick_text(x, rest) for x in node) if t)
        elif isinstance(node, dict):
            node = node.get(p)
        else:
            return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "\n".join(x for x in node if isinstance(x, str))
    return ""


# --- the saved setting -----------------------------------------------------------------------
_cache: tuple[float, Config] | None = None
_paused_until = 0.0
_lock = threading.Lock()


def _path() -> Path:
    return get_settings().data_dir / FILE


def load() -> Config:
    global _cache
    p = _path()
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return Config()
    if _cache and _cache[0] == mtime:
        return _cache[1]
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        key = crypto.decrypt(base64.b64decode(raw.pop("key_enc")), b"external-ocr").decode() if raw.get("key_enc") else ""
        cfg = Config(**{k: v for k, v in raw.items() if k in Config.__dataclass_fields__}, key=key)
    except Exception:  # noqa: BLE001 - a broken file must not stop checks
        log.exception("other OCR system: the saved setting could not be read; it is off")
        cfg = Config()
    _cache = (mtime, cfg)
    return cfg


def save(cfg: Config) -> None:
    global _cache, _paused_until
    if cfg.provider not in PROVIDERS:
        raise OcrError(f"unknown provider {cfg.provider!r}")
    if cfg.enabled and not cfg.url.lower().startswith("https://"):
        raise OcrError("the address must start with https://")
    if cfg.image_as not in ("base64", "multipart"):
        raise OcrError("image_as must be base64 or multipart")
    cfg.timeout_s = max(2.0, min(float(cfg.timeout_s), 30.0))
    out = asdict(cfg)
    key = out.pop("key")
    out["key_enc"] = base64.b64encode(crypto.encrypt(key.encode(), b"external-ocr")).decode() if key else ""
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
    tmp.replace(p)
    _cache, _paused_until = None, 0.0


def public(cfg: Config | None = None) -> dict:
    """The setting without the key, for the console."""
    cfg = cfg or load()
    out = asdict(cfg)
    out["has_key"] = bool(out.pop("key"))
    out["providers"] = {k: v.name for k, v in PROVIDERS.items()}
    out["paused"] = time.monotonic() < _paused_until
    return out


# --- reading ----------------------------------------------------------------------------------
def _jpeg(img: np.ndarray) -> bytes:
    h, w = img.shape[:2]
    k = min(1.0, MAX_SIDE / max(h, w))
    if k < 1.0:
        img = cv2.resize(img, (int(w * k), int(h * k)), interpolation=cv2.INTER_AREA)
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])[1].tobytes()


def read_now(cfg: Config, img: np.ndarray, client: httpx.Client | None = None, hint: dict | None = None) -> str:
    """One reading from the configured system; raises OcrError when it fails."""
    own = client is None
    client = client or httpx.Client(timeout=cfg.timeout_s)
    try:
        return PROVIDERS[cfg.provider].read(cfg, _jpeg(img), client, hint).strip()
    except (httpx.HTTPError, ValueError) as exc:
        raise OcrError(f"{type(exc).__name__}: {str(exc)[:160]}") from exc
    finally:
        if own:
            client.close()


def read(img: np.ndarray, hint: dict | None = None) -> str:
    """The extra reading for a check: '' when switched off, paused after a
    failure, or failing now. Never raises."""
    global _paused_until
    cfg = load()
    if not cfg.enabled or not cfg.url or time.monotonic() < _paused_until:
        return ""
    try:
        return read_now(cfg, img, hint=hint)
    except OcrError as exc:
        with _lock:
            _paused_until = time.monotonic() + PAUSE_AFTER_FAILURE_S
        log.warning("other OCR system (%s) failed, left alone for %d s: %s", cfg.provider, PAUSE_AFTER_FAILURE_S, exc)
        return ""
