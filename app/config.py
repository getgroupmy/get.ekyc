"""Runtime configuration. Every setting can be overridden with an EKYC_* env var."""
from __future__ import annotations

import base64
from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EKYC_", env_file=".env", extra="ignore")

    # --- required secrets -------------------------------------------------
    admin_token: str  # protects /admin/*; at least 24 chars
    storage_key: str  # base64 of 32 random bytes; encrypts images + PII at rest

    # --- paths ------------------------------------------------------------
    data_dir: Path = Path("/data")
    models_dir: Path = Path("/app/models")
    database_url: str = ""  # default: sqlite file inside data_dir

    # --- decision policy --------------------------------------------------
    # The approval mode of an app that never chose one: true = "strict", false = "manual". An app's own
    # mode (console Settings, PUT /v1/settings) or a verification's approval_mode always wins over this.
    auto_approve: bool = True
    min_age: int = 18
    face_match_threshold: float = 0.363  # SFace cosine similarity; >= is a match
    face_review_threshold: float = 0.25  # between review and match => manual review
    duplicate_face_threshold: float = 0.55
    liveness_default: bool = True
    liveness_yaw_turn: float = 0.20  # min |nose offset / eye distance| for a head turn
    liveness_yaw_center: float = 0.13  # max for the "center" step
    # three-step liveness: still selfie, one random move, a step-back portrait
    # The still selfie only has to be roughly straight-on: the move is measured against it, so a
    # face that reads a little off-centre (asymmetry, a beard, the phone held low) must not fail it.
    liveness_still_yaw: float = 0.25
    liveness_pitch_move: float = 0.07  # min change of Face.pitch against the still selfie for up / down (~12 degrees)
    # The same, measured with the face-mesh model the hosted page tracks with (pipeline/mesh.py): the
    # page takes the photo at 0.10 / 0.28, so these leave it a margin. About 4 degrees of nod.
    liveness_mesh_pitch_move: float = 0.06
    liveness_mesh_yaw_turn: float = 0.17
    liveness_move_action: str = "review"  # a move not seen: "review" (a person decides) or "reject"
    portrait_max_scale: float = 0.75  # the portrait's face is at most this wide, relative to the selfie's
    # passport framing for the portrait (GET.image's profile picture): the face box's
    # height as a share of the photo's (the page aims for 35-55% of the whole head)
    portrait_min_height: float = 0.2
    # POST /compare only: when no face is found at the usual confidence, look again at this one
    # (a dark or heavily edited picture, e.g. an AI profile picture). The match itself decides.
    compare_retry_score: float = 0.5
    portrait_max_height: float = 0.62
    portrait_max_roll: float = 12.0  # degrees of head tilt
    portrait_max_pitch_change: float = 0.12  # chin up / down against the straight-on selfie
    name_match_threshold: int = 80  # 0-100 fuzzy score for claimed name vs document
    # Optional passive anti-spoof model (see README). Used only if the file exists.
    passive_liveness_model: Path | None = None  # default: <models_dir>/antispoof.onnx
    # Trusted Country Signing CA certificates / ICAO master lists (.pem .der .cer .crt .ml)
    # for the passport chip check. Default: <data_dir>/csca. Empty: chips are read but
    # their issuer is not proven, so they do not confirm a document.
    csca_dir: Path | None = None
    csca_auto_update: bool = True  # fetch the BSI CSCA master list when missing, then check weekly
    passive_liveness_threshold: float = 0.5  # real-minus-spoof logit margin below this is flagged
    passive_liveness_action: str = "review"  # "review" or "reject"

    # --- limits / housekeeping -------------------------------------------
    max_upload_mb: int = 12
    session_ttl_minutes: int = 60  # unsubmitted sessions expire after this
    retention_days: int = 0  # 0 = keep; N = delete images N days after completion
    # Real checks of the last N days are kept as the improvement set: the owner
    # may download them to measure and improve the engine. Images are never
    # purged before N days. 0 = no improvement set (and the notice says nothing).
    improvement_days: int = 7
    sanctions_enabled: bool = True  # screen people against the UN (and MOHA CSV) lists
    sanctions_un_url: str = "https://scsanctions.un.org/resources/xml/en/consolidated.xml"
    test_retention_hours: int = 48  # test verifications are deleted entirely after this (0 = keep)
    webhook_timeout_seconds: float = 10.0
    public_url: str = ""  # e.g. https://ekyc.getcdn.link: the base of hosted verification links
    cors_origins: str = ""  # comma separated; empty = no CORS

    @field_validator("admin_token")
    @classmethod
    def _admin_token_strong(cls, v: str) -> str:
        if len(v) < 24:
            raise ValueError("EKYC_ADMIN_TOKEN must be at least 24 characters")
        return v

    @field_validator("storage_key")
    @classmethod
    def _storage_key_valid(cls, v: str) -> str:
        try:
            raw = base64.b64decode(v, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("EKYC_STORAGE_KEY must be base64") from exc
        if len(raw) != 32:
            raise ValueError("EKYC_STORAGE_KEY must decode to exactly 32 bytes")
        return v

    @property
    def storage_key_bytes(self) -> bytes:
        return base64.b64decode(self.storage_key)

    @property
    def db_url(self) -> str:
        return self.database_url or f"sqlite:///{self.data_dir / 'ekyc.db'}"

    @property
    def antispoof_model(self) -> Path:
        return self.passive_liveness_model or self.models_dir / "antispoof.onnx"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
