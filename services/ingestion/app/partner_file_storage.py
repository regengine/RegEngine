"""First-file partner upload persistence (SEL-549 / partner-uploads).

Uploads land in the private ``partner-uploads`` bucket under a tenant-scoped
path. Metadata is recorded in ``public.partner_files``; ``fsma.manifest_blobs``
keeps the SHA-256 + ``storage_url`` pointer and leaves ``raw_bytes`` NULL when
object storage is configured.

Synthetic / test fixtures only until SEL-590 clears. Do not invent partner
payloads; callers pass bytes they already hold.
"""

from __future__ import annotations

import hashlib
import os
import logging
from typing import Any, Dict, List, Optional
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

logger = logging.getLogger("partner_file_storage")

PARTNER_UPLOADS_BUCKET = "partner-uploads"

def allow_manifest_bytea_fallback() -> bool:
    """Permit raw_bytes fallback only in non-production with an explicit flag.

    Production always fail-closes when object storage is not configured so
    partner CSV payloads cannot silently land in Postgres. Local/test must set
    ``REGENGINE_ALLOW_MANIFEST_BYTEA_FALLBACK=1`` to opt into the legacy path.
    """
    from shared.env import is_production

    if is_production():
        return False
    flag = os.getenv("REGENGINE_ALLOW_MANIFEST_BYTEA_FALLBACK", "").strip().lower()
    return flag in {"1", "true", "yes", "on"}


# File types a partner upload can have. An extension outside this set is
# dropped from the key, because free text after the last dot can be part of a
# name ("Alice.Smith").
_OBJECT_KEY_EXTENSIONS = frozenset({"csv", "tsv", "txt", "xlsx", "xls", "json", "xml", "edi", "x12", "pdf", "zip"})


def _object_key_suffix(filename: str) -> str:
    """The file's extension for the key when it is a known file type, else nothing."""
    _, dot, extension = str(filename or "").rpartition(".")
    extension = extension.lower()
    return f".{extension}" if dot and extension in _OBJECT_KEY_EXTENSIONS else ""


def tenant_object_key(
    *,
    tenant_id: str,
    engagement_id: str,
    filename: str,
    object_id: Optional[str] = None,
) -> str:
    """Build ``{tenant}/{engagement}/{uuid}`` plus a known file extension.

    The uploaded file name is not part of the key: a file name can carry a
    person's name, and a key travels where the application cannot redact it
    (storage client error text, request URLs in error tracking and traces,
    the bucket provider's access logs). The name is stored in the database
    row (``original_filename``) that points at the object.

    The first folder is the tenant id: the ``partner-uploads`` bucket policies
    (supabase/migrations/20261028100010) authorize on
    ``storage.foldername(name)[1]``, and the read path refuses any pointer
    whose first folder is not the caller's tenant.
    """
    from .s3_utils import safe_s3_key_component, _validate_s3_key

    oid = object_id or str(uuid4())
    key = (
        f"{safe_s3_key_component(tenant_id, fallback='tenant')}"
        f"/{safe_s3_key_component(engagement_id, fallback='engagement')}"
        f"/{safe_s3_key_component(oid, fallback='object')}{_object_key_suffix(filename)}"
    )
    _validate_s3_key(key)
    return key


def persist_partner_upload(
    db,
    *,
    tenant_id: str,
    engagement_id: str,
    content: bytes,
    filename: str,
    content_type: Optional[str],
    uploaded_by: Optional[str],
    ingestion_run_id: str,
) -> Dict[str, Any]:
    """Store bytes in partner-uploads and write metadata + blob pointer.

    Production fail-closes with HTTP 503 when object storage is not configured.
    Local/test may set ``REGENGINE_ALLOW_MANIFEST_BYTEA_FALLBACK=1`` to keep the
    legacy ``manifest_blobs.raw_bytes`` path.

    Returns a dict with ``partner_file_id``, ``storage_url``, ``storage_path``,
    ``sha256``, and ``used_object_storage``.

    If the metadata writes fail after the object was stored, the object is
    deleted again (best effort): no ``partner_files`` row would point at it,
    so the retention job would never remove it. The same holds when the
    caller's transaction ends without a commit after this function returns;
    see ``_discard_objects_unless_committed``.
    """
    stored_paths: List[str] = []
    try:
        result = _write_partner_upload(
            db,
            tenant_id=tenant_id,
            engagement_id=engagement_id,
            content=content,
            filename=filename,
            content_type=content_type,
            uploaded_by=uploaded_by,
            ingestion_run_id=ingestion_run_id,
            stored_paths=stored_paths,
        )
    except Exception:
        for path in stored_paths:
            _discard_orphan_object(path)
        raise
    _discard_objects_unless_committed(db, stored_paths)
    return result


def _discard_objects_unless_committed(db, stored_paths: List[str]) -> None:
    """Delete the stored objects if the caller's transaction is not committed.

    The upload runs inside the caller's transaction, and the object store is
    not part of it. Both callers do more database work after the upload and
    commit at the end, so a later failure rolls back the ``partner_files`` row
    while the object stays in the bucket with nothing pointing at it.

    This watches the transaction the rows were written in and every
    transaction around it (savepoints up to the outermost one). The objects
    are deleted, best effort, as soon as one of them ends without a commit:
    a rollback, a rolled-back savepoint, or a session closed before commit.
    Watching stops once the outermost transaction commits.

    Limits:

    * A process that dies before its transaction ends leaves the object.
    * Once COMMIT has been sent to the database, the objects are never
      deleted. If that commit then fails or its reply is lost, the database
      may have kept the row, and a row that points at a deleted file is worse
      than a file nothing points at. The object is left and
      ``partner_upload_commit_outcome_unknown`` is logged.
    * ``db`` must be a SQLAlchemy ``Session``; anything else is not watched.
    """
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    if not stored_paths or not isinstance(db, Session):
        return

    enclosing = []
    transaction = db.get_nested_transaction() or db.get_transaction()
    while transaction is not None:
        enclosing.append(transaction)
        transaction = transaction.parent
    if not enclosing:
        return

    watches = db.info.get(_OBJECT_WATCHES)
    if watches is None:
        # One pair of listeners per session, however many files it stores.
        # They are never removed: SQLAlchemy does not allow removing a
        # listener while its own event is being dispatched.
        watches = db.info[_OBJECT_WATCHES] = []
        event.listen(db, "after_commit", _note_commit)
        event.listen(db, "after_transaction_end", _settle_object_watches)
    watch = {"paths": list(stored_paths), "enclosing": enclosing, "committed": [], "commit_sent": False}
    watches.append(watch)

    def _note_commit_sent(connection) -> None:
        watch["commit_sent"] = True

    # Fires just before COMMIT goes to the database, not for a savepoint.
    event.listen(db.connection(), "commit", _note_commit_sent)


_OBJECT_WATCHES = "partner_upload_object_watches"


def _note_commit(session) -> None:
    """Record which transaction was committed.

    ``after_commit`` fires for a released savepoint as well as for the
    outermost commit, and the committed transaction is still the current one
    when it fires.
    """
    committed = session.get_nested_transaction() or session.get_transaction()
    for watch in session.info.get(_OBJECT_WATCHES) or ():
        watch["committed"].append(committed)


def _settle_object_watches(session, ended) -> None:
    """Delete the objects whose transaction ended without a commit."""
    watches = session.info.get(_OBJECT_WATCHES)
    if not watches:
        return
    still_open = []
    for watch in watches:
        if not any(ended is watched for watched in watch["enclosing"]):
            still_open.append(watch)
        elif any(ended is done for done in watch["committed"]):
            # A released savepoint decides nothing: the transactions around
            # it can still roll back. Only the outermost commit keeps the
            # objects.
            if ended.parent is not None:
                still_open.append(watch)
        elif watch["commit_sent"]:
            from .s3_utils import redact_object_key

            for path in watch["paths"]:
                logger.error(
                    "partner_upload_commit_outcome_unknown path=%s",
                    redact_object_key(path),
                )
        else:
            for path in watch["paths"]:
                _discard_orphan_object(path)
    watches[:] = still_open


def _discard_orphan_object(storage_path: str) -> None:
    from .s3_utils import delete_object, redact_object_key

    try:
        delete_object(PARTNER_UPLOADS_BUCKET, storage_path)
    except Exception as exc:  # cleanup must not mask the original failure
        # A key written before the file name left the key can still end in
        # one: log it redacted, and log the error type only, since a storage
        # error can echo the key.
        logger.error(
            "partner_upload_orphan_cleanup_failed path=%s error_type=%s",
            redact_object_key(storage_path),
            type(exc).__name__,
        )


def _write_partner_upload(
    db,
    *,
    tenant_id: str,
    engagement_id: str,
    content: bytes,
    filename: str,
    content_type: Optional[str],
    uploaded_by: Optional[str],
    ingestion_run_id: str,
    stored_paths: List[str],
) -> Dict[str, Any]:
    from .remediation.audit_utils import audit_event
    from .s3_utils import is_object_storage_configured, put_bytes

    if not content:
        raise HTTPException(status_code=400, detail="Empty upload")

    sha256 = hashlib.sha256(content).hexdigest()
    ctype = content_type or "text/csv"
    partner_file_id = str(uuid4())
    storage_path = tenant_object_key(
        tenant_id=tenant_id,
        engagement_id=engagement_id,
        filename=filename,
        object_id=partner_file_id,
    )
    used_object_storage = False
    storage_url: Optional[str] = None
    raw_bytes_param: Optional[bytes] = None

    if is_object_storage_configured():
        storage_url = put_bytes(
            PARTNER_UPLOADS_BUCKET,
            storage_path,
            content,
            ctype,
        )
        stored_paths.append(storage_path)
        used_object_storage = True
        raw_bytes_param = None  # pointer-only row; bytes live in the bucket
        db.execute(
            # nosemgrep: avoid-sqlalchemy-text — parameterized with :param
            text(
                """
                INSERT INTO public.partner_files (
                    id, tenant_id, engagement_id, storage_bucket, storage_path,
                    content_sha256, byte_size, content_type, original_filename,
                    status
                ) VALUES (
                    CAST(:id AS uuid),
                    CAST(:tenant_id AS uuid),
                    CAST(:engagement_id AS uuid),
                    :bucket,
                    :storage_path,
                    :sha256,
                    :byte_size,
                    :content_type,
                    :filename,
                    'uploaded'
                )
                """
            ),
            {
                "id": partner_file_id,
                "tenant_id": tenant_id,
                "engagement_id": engagement_id,
                "bucket": PARTNER_UPLOADS_BUCKET,
                "storage_path": storage_path,
                "sha256": sha256,
                "byte_size": len(content),
                "content_type": ctype,
                "filename": filename,
            },
        )
    else:
        if not allow_manifest_bytea_fallback():
            logger.error(
                "partner_upload_storage_unconfigured tenant=%s run=%s",
                tenant_id,
                ingestion_run_id,
            )
            raise HTTPException(
                status_code=503,
                detail=(
                    "Partner object storage is not configured. "
                    "Refusing to store upload bytes in the database."
                ),
            )
        # Explicit local/test fallback only.
        raw_bytes_param = content
        storage_url = None

    db.execute(
        # nosemgrep: avoid-sqlalchemy-text — parameterized with :param
        text(
            """
            INSERT INTO fsma.manifest_blobs
                (ingestion_run_id, tenant_id, raw_bytes, sha256,
                 original_filename, content_type, uploaded_by, storage_url)
            VALUES
                (CAST(:run_id AS uuid), CAST(:tenant_id AS uuid), :raw_bytes,
                 :sha256, :filename, :content_type, :uploaded_by, :storage_url)
            """
        ),
        {
            "run_id": ingestion_run_id,
            "tenant_id": tenant_id,
            "raw_bytes": raw_bytes_param,
            "sha256": sha256,
            "filename": filename,
            "content_type": ctype,
            "uploaded_by": uploaded_by,
            "storage_url": storage_url,
        },
    )

    audit_event(
        db,
        tenant_id=tenant_id,
        event_type="partner_file.upload",
        action="partner_file.upload",
        severity="info",
        actor_id=uploaded_by,
        resource_type="partner_file" if used_object_storage else "manifest_blob",
        resource_id=partner_file_id if used_object_storage else ingestion_run_id,
        metadata={
            "ingestion_run_id": ingestion_run_id,
            "engagement_id": engagement_id,
            "storage_bucket": PARTNER_UPLOADS_BUCKET if used_object_storage else None,
            "storage_path": storage_path if used_object_storage else None,
            "storage_url": storage_url,
            "content_sha256": sha256,
            "byte_size": len(content),
            "original_filename": filename,
            "used_object_storage": used_object_storage,
        },
    )

    return {
        "partner_file_id": partner_file_id if used_object_storage else None,
        "storage_url": storage_url,
        "storage_path": storage_path if used_object_storage else None,
        "sha256": sha256,
        "used_object_storage": used_object_storage,
    }


def load_bytes_from_storage_url(storage_url: str, *, tenant_id: str) -> bytes:
    """Fetch object bytes for an ``s3://bucket/key`` storage_url.

    Fail closed unless the pointer is inside ``partner-uploads`` and its
    first folder is ``tenant_id``: the object-store credentials cover the
    whole bucket, so the pointer itself must be tenant-checked.
    """
    from .s3_utils import _validate_s3_key, get_raw_document, safe_s3_key_component

    if not storage_url.startswith("s3://"):
        raise HTTPException(status_code=500, detail="Unsupported storage_url scheme")
    without = storage_url[len("s3://") :]
    bucket, _, key = without.partition("/")
    if not bucket or not key:
        raise HTTPException(status_code=500, detail="Malformed storage_url")
    try:
        _validate_s3_key(key)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail="Malformed storage_url") from exc
    tenant_folder = safe_s3_key_component(tenant_id, fallback="").lower()
    if (
        bucket != PARTNER_UPLOADS_BUCKET
        or not tenant_folder
        or key.split("/", 1)[0].lower() != tenant_folder
    ):
        logger.error("manifest_storage_url_out_of_scope tenant=%s", tenant_id)
        raise HTTPException(status_code=500, detail="storage_url is outside the tenant scope")
    doc = get_raw_document(key=key, bucket=bucket)
    return doc["content"]


def resolve_manifest_raw_bytes(
    *,
    raw_bytes: Any,
    storage_url: Optional[str],
    tenant_id: str,
    expected_sha256: str,
) -> bytes:
    """Return manifest bytes from bytea or, when null, from storage_url.

    Object-storage bytes are served only when the pointer is in the caller's
    tenant scope and the bytes hash to the row's ``sha256``.
    """
    if raw_bytes is not None:
        return bytes(raw_bytes)
    if storage_url:
        content = load_bytes_from_storage_url(storage_url, tenant_id=tenant_id)
        if hashlib.sha256(content).hexdigest() != str(expected_sha256 or "").lower():
            logger.error("manifest_payload_sha256_mismatch tenant=%s", tenant_id)
            raise HTTPException(
                status_code=500, detail="Manifest payload failed its integrity check"
            )
        return content
    raise HTTPException(status_code=404, detail="Manifest payload not found")
