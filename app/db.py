from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from sqlalchemy import (JSON, Boolean, DateTime, ForeignKey, Integer, LargeBinary, String, Text,
                        TypeDecorator, create_engine, event)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

from . import crypto
from .config import get_settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class EncryptedJSON(TypeDecorator):
    """JSON column encrypted with the storage key (holds PII)."""

    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> bytes | None:
        return None if value is None else crypto.encrypt(json.dumps(value).encode())

    def process_result_value(self, value: bytes | None, dialect: Any) -> Any:
        return None if value is None else json.loads(crypto.decrypt(value))


class EncryptedBytes(TypeDecorator):
    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value: bytes | None, dialect: Any) -> bytes | None:
        return None if value is None else crypto.encrypt(value)

    def process_result_value(self, value: bytes | None, dialect: Any) -> bytes | None:
        return None if value is None else crypto.decrypt(value)


class Base(DeclarativeBase):
    pass


class ApiClient(Base):
    __tablename__ = "api_clients"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    key_prefix: Mapped[str] = mapped_column(String(16))
    webhook_url: Mapped[str | None] = mapped_column(String(500))
    webhook_secret: Mapped[str | None] = mapped_column(EncryptedBytes)
    created_by: Mapped[str | None] = mapped_column(String(60), index=True)  # console user ("token" = admin token)
    # When get.ekyc approves on its own (see pipeline/checks.py APPROVAL_MODES); None = "strict".
    approval_mode: Mapped[str | None] = mapped_column(String(20))
    test_approval_mode: Mapped[str | None] = mapped_column(String(20))  # for test runs; None = same as approval_mode
    # Test runs only: do not look for the same document, face or photo in other test runs
    # (one tester, one ID, many test accounts). Real checks are always checked.
    test_skip_duplicates: Mapped[bool | None] = mapped_column(Boolean, default=False)
    # The same face already on another of this app's users: "review" (None, a person decides) or "reject".
    duplicate_face: Mapped[str | None] = mapped_column(String(10))
    # Hosted page: may the person pick the document photo from the gallery? None = yes (as before).
    allow_gallery: Mapped[bool | None] = mapped_column(Boolean)
    # Hosted page, when the check is done: seconds it waits for the app to take over before it
    # shows "Back to the app". None = 10; 0 = show the button at once.
    back_button_seconds: Mapped[int | None] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Verification(Base):
    __tablename__ = "verifications"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("api_clients.id"), index=True)
    external_ref: Mapped[str | None] = mapped_column(String(200), index=True)
    document_type: Mapped[str] = mapped_column(String(30))
    country: Mapped[str | None] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(20), index=True, default="created")
    require_liveness: Mapped[bool] = mapped_column(Boolean, default=True)
    # what the app asked for: id_selfie (default), id_only or selfie_only; None = older rows (id_selfie)
    checks: Mapped[str | None] = mapped_column(String(12))
    liveness_challenge: Mapped[list | None] = mapped_column(JSON)
    claimed: Mapped[dict | None] = mapped_column(EncryptedJSON)
    result: Mapped[dict | None] = mapped_column(EncryptedJSON)
    reasons: Mapped[list | None] = mapped_column(JSON)  # machine readable codes, no PII
    decided_by: Mapped[str | None] = mapped_column(String(60))
    review_note: Mapped[str | None] = mapped_column(Text)
    doc_number_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    face_embedding: Mapped[bytes | None] = mapped_column(EncryptedBytes)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    media_purged: Mapped[bool] = mapped_column(Boolean, default=False)
    is_test: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    consent: Mapped[dict | None] = mapped_column(JSON)  # {"version", "accepted_at", "text_sha256"} as the app sent it
    hosted_token_hash: Mapped[str | None] = mapped_column(String(64), index=True)  # the hosted link's secret, hashed
    redirect_url: Mapped[str | None] = mapped_column(String(500))  # where the hosted page sends the user back
    approval_mode: Mapped[str | None] = mapped_column(String(20))  # as resolved when created; None = "strict"
    duplicate_face: Mapped[str | None] = mapped_column(String(10))  # as resolved when created; None = "review"
    allow_gallery: Mapped[bool | None] = mapped_column(Boolean)  # as resolved when created; None = yes
    back_button_seconds: Mapped[int | None] = mapped_column(Integer)  # as resolved when created; None = 10
    theme: Mapped[str | None] = mapped_column(String(10))  # hosted page: light | dark; None = the phone's setting
    # What the person (through the app) said was read wrongly: a list of reports, each
    # {id, received_at, reported_at, source, note, fields: [{field, read, correct}], key}. Encrypted.
    feedback: Mapped[list | None] = mapped_column(EncryptedJSON)

    client: Mapped[ApiClient] = relationship()
    media: Mapped[list["Media"]] = relationship(back_populates="verification", cascade="all, delete-orphan")


class Media(Base):
    __tablename__ = "media"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    verification_id: Mapped[str] = mapped_column(ForeignKey("verifications.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    path: Mapped[str] = mapped_column(String(300))
    sha256: Mapped[str] = mapped_column(String(64))
    phash: Mapped[str | None] = mapped_column(String(16), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    verification: Mapped[Verification] = relationship(back_populates="media")


class SampleDoc(Base):
    """Saved test images for the console's Try it (encrypted on disk like any image)."""
    __tablename__ = "sample_docs"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    label: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(20))  # document_front | document_back | selfie
    path: Mapped[str] = mapped_column(String(300))
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TryResult(Base):
    """A saved Try it run: what was tested and its outcome, kept after the test
    run itself is deleted. The photos (and a GET.image picture) are kept only as
    long as test runs are (test_retention_hours); the summary stays until deleted."""
    __tablename__ = "try_results"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(80))
    mode: Mapped[str] = mapped_column(String(10))  # face | id | face_id
    client_id: Mapped[str | None] = mapped_column(String(40))
    verification_id: Mapped[str | None] = mapped_column(String(40), index=True)
    status: Mapped[str] = mapped_column(String(20), default="processing")  # the outcome, as the run decided
    summary: Mapped[dict | None] = mapped_column(EncryptedJSON)  # checks, scores, what was read
    files: Mapped[dict | None] = mapped_column(JSON)  # name -> storage path (selfie, reference, passport)
    image_job: Mapped[dict | None] = mapped_column(JSON)  # the GET.image test: status, job id, score, error


class AdminUser(Base):
    """A person who can sign in to the console (password hashed with scrypt)."""
    __tablename__ = "admin_users"
    username: Mapped[str] = mapped_column(String(60), primary_key=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20), default="reviewer")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)


class BlockedFace(Base):
    """A confirmed fraudster's face: refused for every client from then on."""
    __tablename__ = "blocked_faces"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    embedding: Mapped[bytes] = mapped_column(EncryptedBytes)
    reason: Mapped[str] = mapped_column(String(300))
    verification_id: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(80))
    action: Mapped[str] = mapped_column(String(60))
    verification_id: Mapped[str | None] = mapped_column(String(40), index=True)
    detail: Mapped[str | None] = mapped_column(Text)  # never put PII here
    # Hash chain: each row's hash covers its content and the previous row's hash,
    # so editing or deleting an old row breaks every hash after it.
    prev_hash: Mapped[str | None] = mapped_column(String(64))
    row_hash: Mapped[str | None] = mapped_column(String(64))


_engine = None
_Session: sessionmaker[Session] | None = None


def init_db() -> None:
    global _engine, _Session
    _last_hash[0] = None
    s = get_settings()
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.media_dir.mkdir(parents=True, exist_ok=True)
    url = s.db_url
    kwargs: dict[str, Any] = {}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    _engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):

        @event.listens_for(_engine, "connect")
        def _pragmas(conn, _):  # noqa: ANN001
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA secure_delete=ON")  # deleted rows are overwritten, not left in free pages
            cur.close()

    Base.metadata.create_all(_engine)
    _migrate(_engine)
    _Session = sessionmaker(_engine, expire_on_commit=False)


def _migrate(engine) -> None:  # noqa: ANN001
    """Columns added after a database was first created (create_all only makes
    missing tables). Each step is safe to run again."""
    from sqlalchemy import inspect, text

    cols = {c["name"] for c in inspect(engine).get_columns("verifications")}
    media_cols = {c["name"] for c in inspect(engine).get_columns("media")}
    with engine.begin() as conn:
        if "phash" not in media_cols:
            conn.execute(text("ALTER TABLE media ADD COLUMN phash VARCHAR(16)"))
        client_cols = {c["name"] for c in inspect(engine).get_columns("api_clients")}
        if "created_by" not in client_cols:
            conn.execute(text("ALTER TABLE api_clients ADD COLUMN created_by VARCHAR(60)"))
        admin_cols = {c["name"] for c in inspect(engine).get_columns("admin_users")}
        if "role" not in admin_cols:
            # users created before roles existed keep full access
            conn.execute(text("ALTER TABLE admin_users ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'owner'"))
        if "approval_mode" not in client_cols:
            conn.execute(text("ALTER TABLE api_clients ADD COLUMN approval_mode VARCHAR(20)"))
            conn.execute(text("ALTER TABLE api_clients ADD COLUMN test_approval_mode VARCHAR(20)"))
        if "test_skip_duplicates" not in client_cols:
            conn.execute(text("ALTER TABLE api_clients ADD COLUMN test_skip_duplicates BOOLEAN DEFAULT 0"))
        if "back_button_seconds" not in client_cols:
            conn.execute(text("ALTER TABLE api_clients ADD COLUMN back_button_seconds INTEGER"))
        if "back_button_seconds" not in cols:
            conn.execute(text("ALTER TABLE verifications ADD COLUMN back_button_seconds INTEGER"))
        if "allow_gallery" not in client_cols:
            conn.execute(text("ALTER TABLE api_clients ADD COLUMN allow_gallery BOOLEAN"))
        if "feedback" not in cols:
            conn.execute(text("ALTER TABLE verifications ADD COLUMN feedback BLOB"))
        if "theme" not in cols:
            conn.execute(text("ALTER TABLE verifications ADD COLUMN theme VARCHAR(10)"))
        if "allow_gallery" not in cols:
            conn.execute(text("ALTER TABLE verifications ADD COLUMN allow_gallery BOOLEAN"))
        if "duplicate_face" not in client_cols:
            conn.execute(text("ALTER TABLE api_clients ADD COLUMN duplicate_face VARCHAR(10)"))
        if "duplicate_face" not in cols:
            conn.execute(text("ALTER TABLE verifications ADD COLUMN duplicate_face VARCHAR(10)"))
        if "approval_mode" not in cols:
            conn.execute(text("ALTER TABLE verifications ADD COLUMN approval_mode VARCHAR(20)"))
        if "checks" not in cols:
            conn.execute(text("ALTER TABLE verifications ADD COLUMN checks VARCHAR(12)"))
        if "consent" not in cols:
            conn.execute(text("ALTER TABLE verifications ADD COLUMN consent JSON"))
        audit_cols = {c["name"] for c in inspect(engine).get_columns("audit_log")}
        if "row_hash" not in audit_cols:
            conn.execute(text("ALTER TABLE audit_log ADD COLUMN prev_hash VARCHAR(64)"))
            conn.execute(text("ALTER TABLE audit_log ADD COLUMN row_hash VARCHAR(64)"))
        if "hosted_token_hash" not in cols:
            conn.execute(text("ALTER TABLE verifications ADD COLUMN hosted_token_hash VARCHAR(64)"))
            conn.execute(text("ALTER TABLE verifications ADD COLUMN redirect_url VARCHAR(500)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_verifications_hosted_token_hash "
                              "ON verifications (hosted_token_hash)"))
        if "is_test" not in cols:
            conn.execute(text("ALTER TABLE verifications ADD COLUMN is_test BOOLEAN NOT NULL DEFAULT 0"))
            # Runs made from the console before tests were marked
            conn.execute(text("UPDATE verifications SET is_test = 1 WHERE external_ref = 'console-test'"))


@contextmanager
def session_scope() -> Iterator[Session]:
    assert _Session is not None, "init_db() not called"
    db = _Session()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_db() -> Iterator[Session]:
    with session_scope() as db:
        yield db


_audit_lock = __import__("threading").Lock()
_last_hash: list[str | None] = [None]  # cached head of the chain


def _row_digest(prev: str | None, at: datetime, actor: str, action: str, vid: str | None, detail: str | None) -> str:
    import hashlib
    payload = "\x1f".join([prev or "", at.isoformat(), actor, action, vid or "", detail or ""])
    return hashlib.sha256(payload.encode()).hexdigest()


def audit(db: Session, actor: str, action: str, verification_id: str | None = None, detail: str | None = None) -> None:
    from sqlalchemy import select
    with _audit_lock:
        if _last_hash[0] is None:
            _last_hash[0] = db.scalar(select(AuditLog.row_hash).where(AuditLog.row_hash.is_not(None))
                                      .order_by(AuditLog.id.desc()).limit(1)) or "genesis"
        at = utcnow()
        h = _row_digest(_last_hash[0], at, actor, action, verification_id, detail)
        db.add(AuditLog(at=at, actor=actor, action=action, verification_id=verification_id, detail=detail,
                        prev_hash=_last_hash[0], row_hash=h))
        _last_hash[0] = h


def verify_audit_chain(db: Session) -> dict:
    """Recompute every hash: the first row that does not fit shows where the log was changed."""
    from sqlalchemy import select
    prev = None
    n = 0
    for row in db.scalars(select(AuditLog).where(AuditLog.row_hash.is_not(None)).order_by(AuditLog.id)):
        expected_prev = prev or row.prev_hash  # the first chained row may follow pre-chain rows
        if row.prev_hash != expected_prev or row.row_hash != _row_digest(row.prev_hash, row.at, row.actor, row.action,
                                                                          row.verification_id, row.detail):
            return {"ok": False, "rows_checked": n, "broken_at_id": row.id}
        prev = row.row_hash
        n += 1
    return {"ok": True, "rows_checked": n}
