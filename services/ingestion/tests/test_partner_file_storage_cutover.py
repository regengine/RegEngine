"""Unit tests for first-file partner-uploads cutover (synthetic data only)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from uuid import uuid4

import hashlib

import pytest
from fastapi import HTTPException

from services.ingestion.app import partner_file_storage as pfs


class _FakeResult:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        return self._row

    def scalar_one(self):
        return self._row


class _FakeDB:
    def __init__(self):
        self.statements: List[str] = []
        self.params: List[Dict[str, Any]] = []

    def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        self.params.append(params or {})
        return _FakeResult()

    def begin_nested(self):
        from contextlib import nullcontext

        return nullcontext()


@pytest.fixture
def tenant_id() -> str:
    return str(uuid4())


def test_tenant_object_key_is_tenant_scoped(tenant_id: str) -> None:
    engagement = str(uuid4())
    key = pfs.tenant_object_key(
        tenant_id=tenant_id,
        engagement_id=engagement,
        filename="synth-partner.csv",
        object_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    )
    # Folder one is the tenant id: the partner-uploads bucket policies
    # authorize on storage.foldername(name)[1].
    assert key.split("/")[0] == tenant_id
    assert key.startswith(f"{tenant_id}/{engagement}/")
    assert len(key.split("/")) == 3
    assert key.split("/")[2] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.csv"
    assert ".." not in key


@pytest.mark.parametrize(
    "filename, suffix",
    [
        ("Alice-Smith.csv", ".csv"),
        ("Alice Smith roster.XLSX", ".xlsx"),
        ("Alice.Smith", ".smith"),
        ("Alice-Smith", ""),
        ("report.Alice-Smith", ""),
        ("report.alice_smith", ""),
        ("report.alicesmith", ""),
        ("roster.csv.", ""),
        ("", ""),
    ],
)
def test_tenant_object_key_does_not_carry_the_file_name(tenant_id: str, filename: str, suffix: str) -> None:
    """A key reaches request URLs and provider logs, which nothing redacts."""
    engagement = str(uuid4())
    object_id = str(uuid4())

    key = pfs.tenant_object_key(
        tenant_id=tenant_id,
        engagement_id=engagement,
        filename=filename,
        object_id=object_id,
    )

    # Only a short extension of letters and digits survives.
    assert key == f"{tenant_id}/{engagement}/{object_id}{suffix}"
    assert len(suffix) <= 9


def test_persist_uses_partner_uploads_and_null_raw_bytes(monkeypatch, tenant_id: str) -> None:
    put_calls: List[Dict[str, Any]] = []
    audits: List[Dict[str, Any]] = []

    monkeypatch.setattr(pfs, "PARTNER_UPLOADS_BUCKET", "partner-uploads")

    def _is_configured() -> bool:
        return True

    def _put_bytes(bucket, key, content, content_type="application/octet-stream"):
        put_calls.append(
            {"bucket": bucket, "key": key, "size": len(content), "content_type": content_type}
        )
        return f"s3://{bucket}/{key}"

    # Patch through the import sites used inside persist_partner_upload
    import services.ingestion.app.s3_utils as s3_utils

    monkeypatch.setattr(s3_utils, "is_object_storage_configured", _is_configured)
    monkeypatch.setattr(s3_utils, "put_bytes", _put_bytes)

    import services.ingestion.app.remediation.audit_utils as audit_utils

    def _audit(db, **kwargs):
        audits.append(kwargs)

    monkeypatch.setattr(audit_utils, "audit_event", _audit)

    db = _FakeDB()
    run_id = str(uuid4())
    content = b"lot,qty\nsynth-1,1\n"  # synthetic only
    result = pfs.persist_partner_upload(
        db,
        tenant_id=tenant_id,
        engagement_id=run_id,
        content=content,
        filename="synth-partner.csv",
        content_type="text/csv",
        uploaded_by=None,
        ingestion_run_id=run_id,
    )

    assert result["used_object_storage"] is True
    assert result["storage_url"].startswith(f"s3://partner-uploads/{tenant_id}/{run_id}/")
    assert result["storage_path"].startswith(f"{tenant_id}/")
    assert put_calls and put_calls[0]["bucket"] == "partner-uploads"
    # partner_files INSERT then manifest_blobs INSERT
    assert any("INSERT INTO public.partner_files" in s for s in db.statements)
    blob_params = next(p for p, s in zip(db.params, db.statements) if "manifest_blobs" in s)
    assert blob_params["raw_bytes"] is None
    assert blob_params["storage_url"].startswith("s3://partner-uploads/")
    assert len(audits) == 1 and audits[0]["event_type"] == "partner_file.upload"
    assert audits[0]["tenant_id"] == tenant_id
    assert audits[0]["resource_type"] == "partner_file"
    assert audits[0]["resource_id"] == result["partner_file_id"]
    meta = audits[0]["metadata"]
    assert meta["used_object_storage"] is True
    assert meta["ingestion_run_id"] == run_id
    assert meta["content_sha256"] == hashlib.sha256(content).hexdigest()
    assert meta["byte_size"] == len(content)
    assert meta["storage_path"] == result["storage_path"]
    pf_params = next(p for p, s in zip(db.params, db.statements) if "partner_files" in s)
    assert pf_params["tenant_id"] == tenant_id


def test_persist_falls_back_to_bytea_with_explicit_local_flag(monkeypatch, tenant_id: str) -> None:
    import services.ingestion.app.s3_utils as s3_utils
    import services.ingestion.app.remediation.audit_utils as audit_utils

    monkeypatch.setenv("REGENGINE_ENV", "development")
    monkeypatch.setenv("REGENGINE_ALLOW_MANIFEST_BYTEA_FALLBACK", "1")
    monkeypatch.setattr(s3_utils, "is_object_storage_configured", lambda: False)
    monkeypatch.setattr(audit_utils, "audit_event", lambda *a, **k: None)

    db = _FakeDB()
    run_id = str(uuid4())
    content = b"a,b\n1,2\n"
    result = pfs.persist_partner_upload(
        db,
        tenant_id=tenant_id,
        engagement_id=run_id,
        content=content,
        filename="local.csv",
        content_type="text/csv",
        uploaded_by="system",
        ingestion_run_id=run_id,
    )
    assert result["used_object_storage"] is False
    assert result["storage_url"] is None
    assert not any("partner_files" in s for s in db.statements)
    blob_params = next(p for p, s in zip(db.params, db.statements) if "manifest_blobs" in s)
    assert blob_params["raw_bytes"] == content


def test_persist_fail_closed_without_storage_or_flag(monkeypatch, tenant_id: str) -> None:
    """Without object storage and without the local flag, refuse the upload."""
    import services.ingestion.app.s3_utils as s3_utils
    from fastapi import HTTPException

    monkeypatch.setenv("REGENGINE_ENV", "development")
    monkeypatch.delenv("REGENGINE_ALLOW_MANIFEST_BYTEA_FALLBACK", raising=False)
    monkeypatch.setattr(s3_utils, "is_object_storage_configured", lambda: False)

    db = _FakeDB()
    run_id = str(uuid4())
    with pytest.raises(HTTPException) as ei:
        pfs.persist_partner_upload(
            db,
            tenant_id=tenant_id,
            engagement_id=run_id,
            content=b"a,b\n1,2\n",
            filename="local.csv",
            content_type="text/csv",
            uploaded_by="system",
            ingestion_run_id=run_id,
        )
    assert ei.value.status_code == 503
    assert not db.statements


def test_persist_fail_closed_in_production_even_with_flag(monkeypatch, tenant_id: str) -> None:
    """Production never allows the bytea fallback, flag or not."""
    import services.ingestion.app.s3_utils as s3_utils
    from fastapi import HTTPException

    monkeypatch.setenv("REGENGINE_ENV", "production")
    monkeypatch.setenv("REGENGINE_ALLOW_MANIFEST_BYTEA_FALLBACK", "1")
    monkeypatch.setattr(s3_utils, "is_object_storage_configured", lambda: False)

    db = _FakeDB()
    run_id = str(uuid4())
    with pytest.raises(HTTPException) as ei:
        pfs.persist_partner_upload(
            db,
            tenant_id=tenant_id,
            engagement_id=run_id,
            content=b"a,b\n1,2\n",
            filename="local.csv",
            content_type="text/csv",
            uploaded_by="system",
            ingestion_run_id=run_id,
        )
    assert ei.value.status_code == 503


def test_persist_rejects_empty_content(tenant_id: str) -> None:
    db = _FakeDB()
    run_id = str(uuid4())
    with pytest.raises(HTTPException) as ei:
        pfs.persist_partner_upload(
            db,
            tenant_id=tenant_id,
            engagement_id=run_id,
            content=b"",
            filename="empty.csv",
            content_type="text/csv",
            uploaded_by=None,
            ingestion_run_id=run_id,
        )
    assert ei.value.status_code == 400
    assert not db.statements


@pytest.mark.parametrize("failing_table", ["public.partner_files", "fsma.manifest_blobs"])
def test_persist_removes_object_when_metadata_write_fails(
    monkeypatch, tenant_id: str, failing_table: str
) -> None:
    """A stored object with no metadata row would never be retention-deleted."""
    import services.ingestion.app.remediation.audit_utils as audit_utils
    import services.ingestion.app.s3_utils as s3_utils

    deletes: List[tuple] = []
    monkeypatch.setattr(s3_utils, "is_object_storage_configured", lambda: True)
    monkeypatch.setattr(
        s3_utils, "put_bytes", lambda bucket, key, content, ctype="x": f"s3://{bucket}/{key}"
    )
    monkeypatch.setattr(s3_utils, "delete_object", lambda bucket, key: deletes.append((bucket, key)))
    monkeypatch.setattr(audit_utils, "audit_event", lambda *a, **k: None)

    class _FailingDB(_FakeDB):
        def execute(self, statement, params=None):
            if f"INSERT INTO {failing_table}" in str(statement):
                raise RuntimeError("insert refused")
            return super().execute(statement, params)

    run_id = str(uuid4())
    with pytest.raises(RuntimeError, match="insert refused"):
        pfs.persist_partner_upload(
            _FailingDB(),
            tenant_id=tenant_id,
            engagement_id=run_id,
            content=b"lot,qty\nsynth-1,1\n",
            filename="synth.csv",
            content_type="text/csv",
            uploaded_by=None,
            ingestion_run_id=run_id,
        )
    assert len(deletes) == 1
    assert deletes[0][0] == "partner-uploads"
    assert deletes[0][1].startswith(f"{tenant_id}/{run_id}/")


def test_persist_cleanup_failure_does_not_mask_original_error(monkeypatch, tenant_id: str) -> None:
    import services.ingestion.app.s3_utils as s3_utils

    def _delete_boom(bucket, key):
        raise RuntimeError("bucket unreachable")

    monkeypatch.setattr(s3_utils, "is_object_storage_configured", lambda: True)
    monkeypatch.setattr(
        s3_utils, "put_bytes", lambda bucket, key, content, ctype="x": f"s3://{bucket}/{key}"
    )
    monkeypatch.setattr(s3_utils, "delete_object", _delete_boom)

    class _FailingDB(_FakeDB):
        def execute(self, statement, params=None):
            raise ValueError("insert refused")

    run_id = str(uuid4())
    with pytest.raises(ValueError, match="insert refused"):
        pfs.persist_partner_upload(
            _FailingDB(),
            tenant_id=tenant_id,
            engagement_id=run_id,
            content=b"a,b\n1,2\n",
            filename="synth.csv",
            content_type="text/csv",
            uploaded_by=None,
            ingestion_run_id=run_id,
        )


def test_resolve_manifest_raw_bytes_prefers_bytea(tenant_id: str) -> None:
    out = pfs.resolve_manifest_raw_bytes(
        raw_bytes=b"abc", storage_url=None, tenant_id=tenant_id, expected_sha256="0" * 64
    )
    assert out == b"abc"


def _patch_get(monkeypatch, content: bytes = b"from-s3") -> List[Dict[str, Any]]:
    import services.ingestion.app.s3_utils as s3_utils

    calls: List[Dict[str, Any]] = []

    def _get(key, bucket):
        calls.append({"key": key, "bucket": bucket})
        return {"content": content}

    monkeypatch.setattr(s3_utils, "get_raw_document", _get)
    return calls


def test_resolve_manifest_raw_bytes_fetches_storage(monkeypatch, tenant_id: str) -> None:
    calls = _patch_get(monkeypatch)
    out = pfs.resolve_manifest_raw_bytes(
        raw_bytes=None,
        storage_url=f"s3://partner-uploads/{tenant_id}/e/obj-file.csv",
        tenant_id=tenant_id,
        expected_sha256=hashlib.sha256(b"from-s3").hexdigest(),
    )
    assert out == b"from-s3"
    assert calls == [{"key": f"{tenant_id}/e/obj-file.csv", "bucket": "partner-uploads"}]


def test_resolve_manifest_raw_bytes_rejects_hash_mismatch(monkeypatch, tenant_id: str) -> None:
    """A replaced or truncated object is never served under the row's hash."""
    _patch_get(monkeypatch, content=b"tampered")
    with pytest.raises(HTTPException) as ei:
        pfs.resolve_manifest_raw_bytes(
            raw_bytes=None,
            storage_url=f"s3://partner-uploads/{tenant_id}/e/obj-file.csv",
            tenant_id=tenant_id,
            expected_sha256=hashlib.sha256(b"from-s3").hexdigest(),
        )
    assert ei.value.status_code == 500
    assert "integrity" in ei.value.detail


def _out_of_scope_urls(tenant_id: str) -> Dict[str, str]:
    other = str(uuid4())
    return {
        "other_tenant": f"s3://partner-uploads/{other}/e/obj-file.csv",
        "other_bucket": f"s3://regengine-ingest-raw/{tenant_id}/e/obj-file.csv",
        "tenant_not_first_folder": f"s3://partner-uploads/tenants/{tenant_id}/e/obj-file.csv",
        "tenant_as_prefix_only": f"s3://partner-uploads/{tenant_id}-x/e/obj-file.csv",
        "dot_segments": f"s3://partner-uploads/{tenant_id}/../{other}/obj-file.csv",
        "unsupported_scheme": f"http://partner-uploads/{tenant_id}/e/obj-file.csv",
        "no_key": "s3://partner-uploads",
        "empty_key": "s3://partner-uploads/",
        "no_bucket": f"s3:///{tenant_id}/e/obj-file.csv",
    }


@pytest.mark.parametrize(
    "case",
    [
        "other_tenant",
        "other_bucket",
        "tenant_not_first_folder",
        "tenant_as_prefix_only",
        "dot_segments",
        "unsupported_scheme",
        "no_key",
        "empty_key",
        "no_bucket",
    ],
)
def test_resolve_manifest_raw_bytes_fails_closed_on_bad_pointer(
    monkeypatch, tenant_id: str, case: str
) -> None:
    calls = _patch_get(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        pfs.resolve_manifest_raw_bytes(
            raw_bytes=None,
            storage_url=_out_of_scope_urls(tenant_id)[case],
            tenant_id=tenant_id,
            expected_sha256=hashlib.sha256(b"from-s3").hexdigest(),
        )
    assert ei.value.status_code == 500
    assert calls == [], "object storage must not be read for an out-of-scope pointer"


def test_resolve_manifest_raw_bytes_fails_closed_without_tenant(monkeypatch) -> None:
    calls = _patch_get(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        pfs.resolve_manifest_raw_bytes(
            raw_bytes=None,
            storage_url="s3://partner-uploads/t/e/obj-file.csv",
            tenant_id="",
            expected_sha256=hashlib.sha256(b"from-s3").hexdigest(),
        )
    assert ei.value.status_code == 500
    assert calls == []


@pytest.mark.parametrize("storage_url", [None, ""])
def test_resolve_manifest_raw_bytes_404_when_no_payload(tenant_id: str, storage_url) -> None:
    with pytest.raises(HTTPException) as ei:
        pfs.resolve_manifest_raw_bytes(
            raw_bytes=None, storage_url=storage_url, tenant_id=tenant_id, expected_sha256="0" * 64
        )
    assert ei.value.status_code == 404


class _MetaDB:
    """Returns one pointer-only manifest_blobs/ingestion_runs row."""

    def __init__(self, tenant_id: str, sha256: str):
        self.row = (
            sha256,
            "synth.csv",
            None,
            f"s3://partner-uploads/{tenant_id}/e/obj-synth.csv",
            "completed",
            3,
            2,
            1,
        )
        self.statements: List[str] = []
        self.params: List[Dict[str, Any]] = []

    def execute(self, statement, params=None):
        self.statements.append(str(statement))
        self.params.append(params or {})
        return _FakeResult(self.row)


def test_get_run_meta_metadata_only_does_not_touch_object_storage(monkeypatch, tenant_id: str) -> None:
    """Status and release need hash, filename and counts, never the object."""
    import services.ingestion.app.s3_utils as s3_utils
    from services.ingestion.app.remediation import service

    def _boom(key, bucket):
        raise AssertionError("metadata path must not download the object")

    monkeypatch.setattr(s3_utils, "get_raw_document", _boom)
    db = _MetaDB(tenant_id, "a" * 64)
    run_id = str(uuid4())
    meta = service.get_run_meta(db, tenant_id=tenant_id, run_id=run_id, include_raw_bytes=False)
    assert meta == {
        "sha256": "a" * 64,
        "filename": "synth.csv",
        "run_status": "completed",
        "record_count": 3,
        "accepted_count": 2,
        "rejected_count": 1,
    }
    assert db.params[0] == {"run_id": run_id, "tenant_id": tenant_id}
    assert "b.tenant_id = CAST(:tenant_id AS uuid)" in db.statements[0]


def test_get_run_meta_verifies_pointer_bytes_against_row_hash(monkeypatch, tenant_id: str) -> None:
    from services.ingestion.app.remediation import service

    content = b"lot,qty\nsynth-1,1\n"
    _patch_get(monkeypatch, content=content)
    good = service.get_run_meta(
        _MetaDB(tenant_id, hashlib.sha256(content).hexdigest()),
        tenant_id=tenant_id,
        run_id=str(uuid4()),
    )
    assert good["raw_bytes"] == content

    with pytest.raises(HTTPException) as ei:
        service.get_run_meta(_MetaDB(tenant_id, "b" * 64), tenant_id=tenant_id, run_id=str(uuid4()))
    assert ei.value.status_code == 500

    # The row belongs to tenant_id; another tenant's context must not read it
    # even if the SQL filter were bypassed.
    with pytest.raises(HTTPException) as ei:
        service.get_run_meta(
            _MetaDB(tenant_id, hashlib.sha256(content).hexdigest()),
            tenant_id=str(uuid4()),
            run_id=str(uuid4()),
        )
    assert ei.value.status_code == 500


# ---------------------------------------------------------------------------
# Object keys end in the uploaded file name, which can be a person's name.
# No log line may carry it.
# ---------------------------------------------------------------------------

_NAMED_FILE = "Alice-Smith.csv"


def _named_key(tenant_id: str) -> str:
    """A key whose last component carries a file name.

    ``tenant_object_key`` no longer builds one, but the storage helpers also
    serve other writers' keys, so their log lines must stay safe for this
    shape.
    """
    return f"{tenant_id}/{uuid4()}/{uuid4()}-{_NAMED_FILE}"


class _S3Client:
    """boto3 client stand-in: each call raises ``error`` when one is set."""

    def __init__(self, error: Optional[Exception] = None):
        self.error = error

    def _call(self, **_kwargs):
        if self.error is not None:
            raise self.error
        return {}

    delete_object = put_object = get_object = _call


class _RecordingLogger:
    """Stands in for the s3_utils structlog logger.

    Recording at the call site does not depend on how structlog is
    configured, or which level it filters, when the whole suite runs.
    """

    def __init__(self) -> None:
        self.entries: List[Dict[str, Any]] = []

    def _record(self, event: str, **fields: Any) -> None:
        self.entries.append({"event": event, **fields})

    debug = info = warning = error = exception = _record


def _client_error(code: str, operation: str):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": code}}, operation)


def test_redact_object_key_keeps_folders_and_object_id(tenant_id: str) -> None:
    import services.ingestion.app.s3_utils as s3_utils

    key = _named_key(tenant_id)
    folder, _, name = key.rpartition("/")
    object_id = name[:36]

    redacted = s3_utils.redact_object_key(key)

    # Folders and the object id stay, so log lines about one object match.
    assert redacted == f"{folder}/{object_id}<redacted>"
    assert "Alice" not in redacted and "Smith" not in redacted
    # Nothing derived from the file name is left to guess against.
    assert redacted == s3_utils.redact_object_key(key.replace("Alice", "Alicia"))
    # A key with no object id keeps nothing of its last component.
    assert s3_utils.redact_object_key("t/e/Alice-Smith.csv") == "t/e/<redacted>"
    assert s3_utils.redact_object_key("Alice-Smith.csv") == "<redacted>"
    assert s3_utils.redact_object_key(None) == "<redacted>"


@pytest.mark.parametrize(
    "error_code, raises",
    [(None, False), ("NoSuchKey", False), ("AccessDenied", True)],
)
def test_delete_object_logs_do_not_carry_the_file_name(
    monkeypatch, tenant_id: str, error_code: Optional[str], raises: bool
) -> None:
    import services.ingestion.app.s3_utils as s3_utils

    error = _client_error(error_code, "DeleteObject") if error_code else None
    monkeypatch.setattr(s3_utils, "_client", lambda: _S3Client(error))
    recorder = _RecordingLogger()
    monkeypatch.setattr(s3_utils, "logger", recorder)
    key = _named_key(tenant_id)

    if raises:
        with pytest.raises(HTTPException):
            s3_utils.delete_object("partner-uploads", key)
    else:
        s3_utils.delete_object("partner-uploads", key)

    logs = recorder.entries
    assert logs, "delete_object must still log the outcome"
    assert "Alice" not in repr(logs) and "Smith" not in repr(logs)
    assert all(entry["key"] == s3_utils.redact_object_key(key) for entry in logs)


def test_put_and_get_failure_logs_do_not_carry_the_file_name(monkeypatch, tenant_id: str) -> None:
    import services.ingestion.app.s3_utils as s3_utils

    key = _named_key(tenant_id)
    recorder = _RecordingLogger()
    monkeypatch.setattr(s3_utils, "logger", recorder)

    monkeypatch.setattr(
        s3_utils, "_client", lambda: _S3Client(_client_error("AccessDenied", "PutObject"))
    )
    with pytest.raises(HTTPException):
        s3_utils.put_bytes("partner-uploads", key, b"lot,qty\nsynth-1,1\n", "text/csv")
    for code in ("NoSuchKey", "AccessDenied"):
        monkeypatch.setattr(
            s3_utils, "_client", lambda code=code: _S3Client(_client_error(code, "GetObject"))
        )
        with pytest.raises(HTTPException):
            s3_utils.get_raw_document(key=key, bucket="partner-uploads")

    logs = recorder.entries
    assert [entry["event"] for entry in logs] == [
        "s3_put_failed",
        "raw_document_not_found",
        "raw_document_get_failed",
    ]
    assert "Alice" not in repr(logs) and "Smith" not in repr(logs)


def _key_echoing_error(kind: str, key: str) -> Exception:
    """A storage error whose text holds the object key, as botocore builds it."""
    from botocore.exceptions import (
        ClientError,
        ConnectTimeoutError,
        EndpointConnectionError,
        ReadTimeoutError,
    )

    url = f"https://account.r2.cloudflarestorage.com/partner-uploads/{key}"
    if kind == "connection":
        return EndpointConnectionError(endpoint_url=url)
    if kind == "connect_timeout":
        return ConnectTimeoutError(endpoint_url=url)
    if kind == "read_timeout":
        return ReadTimeoutError(endpoint_url=url)
    if kind == "message_echoes_key":
        return ClientError({"Error": {"Code": "AccessDenied", "Message": f"Access denied to {key}"}}, "S3Call")
    if kind == "code_echoes_key":
        return ClientError({"Error": {"Code": key, "Message": "code echoes the key"}}, "S3Call")
    raise AssertionError(f"unknown error kind: {kind}")


_KEY_ECHOING_ERRORS = ["connection", "connect_timeout", "read_timeout", "message_echoes_key", "code_echoes_key"]


def _assert_no_file_name(raised, logs: List[Dict[str, Any]]) -> None:
    import traceback

    assert logs, "the failure must still be logged"
    assert "Alice" not in repr(logs) and "Smith" not in repr(logs)
    assert all("error" not in entry for entry in logs)
    # The cause is not chained, so a printed traceback does not hold the URL.
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    printed = "".join(traceback.format_exception(raised.value))
    assert "Alice" not in printed and "Smith" not in printed
    assert "Alice" not in str(raised.value.detail) and "Smith" not in str(raised.value.detail)


@pytest.mark.parametrize("kind", _KEY_ECHOING_ERRORS)
@pytest.mark.parametrize("operation", ["put", "get", "delete"])
def test_storage_error_text_does_not_reach_logs_or_tracebacks(
    monkeypatch, tenant_id: str, operation: str, kind: str
) -> None:
    """A storage error quotes the request URL, which ends in the object key."""
    import services.ingestion.app.s3_utils as s3_utils

    key = _named_key(tenant_id)
    error = _key_echoing_error(kind, key)
    assert "Alice" in str(error), "the fixture must carry the file name"
    monkeypatch.setattr(s3_utils, "_client", lambda: _S3Client(error))
    recorder = _RecordingLogger()
    monkeypatch.setattr(s3_utils, "logger", recorder)

    with pytest.raises(HTTPException) as raised:
        if operation == "put":
            s3_utils.put_bytes("partner-uploads", key, b"lot,qty\nsynth-1,1\n", "text/csv")
        elif operation == "get":
            s3_utils.get_raw_document(key=key, bucket="partner-uploads")
        else:
            s3_utils.delete_object("partner-uploads", key)

    assert raised.value.status_code == 500
    _assert_no_file_name(raised, recorder.entries)
    assert all(entry["error_type"] == type(error).__name__ for entry in recorder.entries)


def test_missing_object_response_does_not_carry_the_key(monkeypatch, tenant_id: str) -> None:
    """A 404 detail is returned to the caller as is, so it must not hold the key."""
    import services.ingestion.app.s3_utils as s3_utils

    key = _named_key(tenant_id)
    error = _client_error("NoSuchKey", "GetObject")
    error.response["Error"]["Message"] = f"The specified key does not exist: {key}"
    monkeypatch.setattr(s3_utils, "_client", lambda: _S3Client(error))
    recorder = _RecordingLogger()
    monkeypatch.setattr(s3_utils, "logger", recorder)

    with pytest.raises(HTTPException) as raised:
        s3_utils.get_raw_document(key=key, bucket="partner-uploads")

    assert raised.value.status_code == 404
    assert raised.value.detail == "Document not found"
    _assert_no_file_name(raised, recorder.entries)


@pytest.mark.parametrize("kind", _KEY_ECHOING_ERRORS)
def test_put_retry_after_missing_bucket_does_not_log_the_file_name(monkeypatch, tenant_id: str, kind: str) -> None:
    """The retried put after a bucket is created can fail with the key in its text."""
    import services.ingestion.app.s3_utils as s3_utils

    key = _named_key(tenant_id)

    class _MissingBucketThenError:
        def __init__(self) -> None:
            self.puts = 0

        def put_object(self, **_kwargs):
            self.puts += 1
            if self.puts == 1:
                raise _client_error("NoSuchBucket", "PutObject")
            raise _key_echoing_error(kind, key)

        def create_bucket(self, **_kwargs):
            return {}

        def put_public_access_block(self, **_kwargs):
            return {}

        def put_bucket_encryption(self, **_kwargs):
            return {}

    client = _MissingBucketThenError()
    monkeypatch.setattr(s3_utils, "_client", lambda: client)
    recorder = _RecordingLogger()
    monkeypatch.setattr(s3_utils, "logger", recorder)

    with pytest.raises(HTTPException) as raised:
        s3_utils.put_bytes("partner-uploads", key, b"lot,qty\nsynth-1,1\n", "text/csv")

    assert client.puts == 2, "the retried put must have run"
    assert "s3_create_bucket_failed" in [entry["event"] for entry in recorder.entries]
    _assert_no_file_name(raised, recorder.entries)


def test_storage_error_fields_keep_the_service_error_code() -> None:
    import services.ingestion.app.s3_utils as s3_utils

    assert s3_utils.storage_error_fields(_client_error("AccessDenied", "PutObject")) == {
        "error_type": "ClientError",
        "error_code": "AccessDenied",
    }
    assert s3_utils.storage_error_fields(ValueError("boom")) == {"error_type": "ValueError"}


def test_orphan_cleanup_failure_log_does_not_carry_the_file_name(
    monkeypatch, caplog, tenant_id: str
) -> None:
    import logging

    import services.ingestion.app.s3_utils as s3_utils

    key = _named_key(tenant_id)

    def _delete_boom(bucket, key):
        raise RuntimeError(f"cannot delete {key}")

    monkeypatch.setattr(s3_utils, "delete_object", _delete_boom)

    with caplog.at_level(logging.ERROR, logger="partner_file_storage"):
        pfs._discard_orphan_object(key)

    assert "partner_upload_orphan_cleanup_failed" in caplog.text
    assert s3_utils.redact_object_key(key) in caplog.text
    assert "Alice" not in caplog.text and "Smith" not in caplog.text


# ---------------------------------------------------------------------------
# Objects are deleted when the caller's transaction is not committed
# ---------------------------------------------------------------------------


@pytest.fixture
def real_session():
    """A real SQLAlchemy Session: the watch depends on its transaction events."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    engine = create_engine("sqlite://")
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def discarded(monkeypatch) -> List[str]:
    paths: List[str] = []
    monkeypatch.setattr(pfs, "_discard_orphan_object", paths.append)
    return paths


def _begin(session) -> None:
    from sqlalchemy import text

    session.execute(text("SELECT 1"))


def _open_watches(session) -> int:
    return len(session.info.get(pfs._OBJECT_WATCHES, []))


def test_objects_are_kept_when_the_transaction_commits(real_session, discarded) -> None:
    _begin(real_session)
    pfs._discard_objects_unless_committed(real_session, ["t/e/kept.csv"])
    real_session.commit()
    assert discarded == []
    # A later rollback on the same session belongs to another transaction.
    _begin(real_session)
    real_session.rollback()
    assert discarded == []
    assert _open_watches(real_session) == 0


def test_objects_are_deleted_when_the_transaction_rolls_back(real_session, discarded) -> None:
    _begin(real_session)
    pfs._discard_objects_unless_committed(real_session, ["t/e/one.csv", "t/e/two.csv"])
    real_session.rollback()
    assert discarded == ["t/e/one.csv", "t/e/two.csv"]
    assert _open_watches(real_session) == 0


def test_objects_are_deleted_when_the_session_closes_without_a_commit(real_session, discarded) -> None:
    _begin(real_session)
    pfs._discard_objects_unless_committed(real_session, ["t/e/closed.csv"])
    real_session.close()
    assert discarded == ["t/e/closed.csv"]


def test_objects_are_deleted_when_their_savepoint_rolls_back_and_the_rest_commits(
    real_session, discarded
) -> None:
    _begin(real_session)
    savepoint = real_session.begin_nested()
    pfs._discard_objects_unless_committed(real_session, ["t/e/savepoint.csv"])
    savepoint.rollback()
    assert discarded == ["t/e/savepoint.csv"]
    real_session.commit()
    assert discarded == ["t/e/savepoint.csv"]
    assert _open_watches(real_session) == 0


def test_a_released_savepoint_is_not_a_commit(real_session, discarded) -> None:
    _begin(real_session)
    savepoint = real_session.begin_nested()
    pfs._discard_objects_unless_committed(real_session, ["t/e/released.csv"])
    savepoint.commit()
    assert discarded == []
    real_session.rollback()
    assert discarded == ["t/e/released.csv"]


def test_objects_are_kept_when_a_released_savepoint_is_followed_by_a_commit(real_session, discarded) -> None:
    _begin(real_session)
    savepoint = real_session.begin_nested()
    pfs._discard_objects_unless_committed(real_session, ["t/e/released.csv"])
    savepoint.commit()
    real_session.commit()
    assert discarded == []
    assert _open_watches(real_session) == 0


def test_objects_are_deleted_when_the_outer_transaction_rolls_back_over_an_open_savepoint(
    real_session, discarded
) -> None:
    _begin(real_session)
    real_session.begin_nested()
    pfs._discard_objects_unless_committed(real_session, ["t/e/open.csv"])
    real_session.rollback()
    assert discarded == ["t/e/open.csv"]


def test_a_later_savepoint_rollback_does_not_delete_the_objects(real_session, discarded) -> None:
    """webhook_compat rolls back per-row savepoints after the upload and still commits."""
    _begin(real_session)
    pfs._discard_objects_unless_committed(real_session, ["t/e/kept.csv"])
    real_session.begin_nested().rollback()
    assert discarded == []
    real_session.commit()
    assert discarded == []


def test_a_failed_commit_followed_by_a_rollback_deletes_the_objects(real_session, discarded, monkeypatch) -> None:
    from sqlalchemy import event

    _begin(real_session)
    pfs._discard_objects_unless_committed(real_session, ["t/e/failed-commit.csv"])

    def _refuse(session) -> None:
        raise RuntimeError("commit refused")

    event.listen(real_session, "before_commit", _refuse)
    with pytest.raises(RuntimeError, match="commit refused"):
        real_session.commit()
    event.remove(real_session, "before_commit", _refuse)
    real_session.rollback()
    assert discarded == ["t/e/failed-commit.csv"]


def test_objects_are_kept_once_commit_was_sent_to_the_database(real_session, discarded, caplog) -> None:
    """A COMMIT that fails or loses its reply may still have stored the row."""
    from sqlalchemy import event

    _begin(real_session)
    pfs._discard_objects_unless_committed(real_session, ["t/e/secret-name.csv"])

    def _lose_the_reply(connection) -> None:
        raise RuntimeError("connection lost during COMMIT")

    event.listen(real_session.connection(), "commit", _lose_the_reply)
    with caplog.at_level("ERROR"), pytest.raises(RuntimeError, match="connection lost"):
        real_session.commit()
    real_session.rollback()
    assert discarded == []
    assert _open_watches(real_session) == 0
    assert "partner_upload_commit_outcome_unknown" in caplog.text
    assert "secret-name" not in caplog.text


def test_objects_are_kept_when_a_commit_closes_an_open_savepoint(real_session, discarded) -> None:
    _begin(real_session)
    real_session.begin_nested()
    pfs._discard_objects_unless_committed(real_session, ["t/e/open.csv"])
    real_session.commit()
    assert discarded == []
    assert _open_watches(real_session) == 0


def test_nothing_is_watched_without_stored_objects_or_a_session(real_session, discarded) -> None:
    _begin(real_session)
    pfs._discard_objects_unless_committed(real_session, [])
    pfs._discard_objects_unless_committed(_FakeDB(), ["t/e/fake.csv"])
    assert _open_watches(real_session) == 0
    real_session.rollback()
    assert discarded == []


def test_persist_watches_the_stored_object(monkeypatch, tenant_id: str) -> None:
    import services.ingestion.app.s3_utils as s3_utils

    monkeypatch.setattr(s3_utils, "is_object_storage_configured", lambda: True)
    monkeypatch.setattr(
        s3_utils, "put_bytes", lambda bucket, key, content, ctype="x": f"s3://{bucket}/{key}"
    )
    watched: List[Any] = []
    monkeypatch.setattr(
        pfs, "_discard_objects_unless_committed", lambda db, paths: watched.append((db, list(paths)))
    )

    db = _FakeDB()
    run_id = str(uuid4())
    result = pfs.persist_partner_upload(
        db,
        tenant_id=tenant_id,
        engagement_id=run_id,
        content=b"lot,qty\nsynth-1,1\n",  # synthetic only
        filename="synth.csv",
        content_type="text/csv",
        uploaded_by=None,
        ingestion_run_id=run_id,
    )
    assert watched == [(db, [result["storage_path"]])]


def test_two_uploads_in_one_session_share_one_pair_of_listeners(real_session, discarded) -> None:
    from sqlalchemy import event

    _begin(real_session)
    pfs._discard_objects_unless_committed(real_session, ["t/e/first.csv"])
    savepoint = real_session.begin_nested()
    pfs._discard_objects_unless_committed(real_session, ["t/e/second.csv"])
    assert _open_watches(real_session) == 2
    savepoint.rollback()
    assert discarded == ["t/e/second.csv"]
    assert _open_watches(real_session) == 1
    real_session.commit()
    assert discarded == ["t/e/second.csv"]
    assert _open_watches(real_session) == 0
    assert event.contains(real_session, "after_commit", pfs._note_commit)
    assert event.contains(real_session, "after_transaction_end", pfs._settle_object_watches)
    assert len(list(real_session.dispatch.after_transaction_end)) == 1


def test_the_next_transaction_on_the_same_session_is_watched_again(real_session, discarded) -> None:
    _begin(real_session)
    pfs._discard_objects_unless_committed(real_session, ["t/e/first.csv"])
    real_session.commit()
    _begin(real_session)
    pfs._discard_objects_unless_committed(real_session, ["t/e/second.csv"])
    real_session.rollback()
    assert discarded == ["t/e/second.csv"]
