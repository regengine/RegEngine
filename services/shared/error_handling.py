"""
Shared Global Exception Handlers for RegEngine Services.

Provides a one-call installer that registers structured JSON error responses
for all unhandled exceptions, ensuring no service ever returns raw HTML 500s.

Usage:
    from shared.error_handling import install_exception_handlers
    install_exception_handlers(app)
"""

from __future__ import annotations

import logging
import math
import os
from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

try:
    import sentry_sdk
    from sentry_sdk.integrations.fastapi import FastApiIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration
    from sentry_sdk.integrations.starlette import StarletteIntegration

    _HAS_SENTRY = True
except ImportError:
    _HAS_SENTRY = False

logger = structlog.get_logger("error_handler")

GENERIC_INTERNAL_ERROR_MESSAGE = "An internal error occurred"
GENERIC_BAD_REQUEST_MESSAGE = "Invalid request"
_CLIENT_SAFE_KEYS = ("client_safe", "safe_for_client")


class ClientSafeValueError(ValueError):
    """ValueError whose message is intentionally safe for API clients."""

    client_safe = True


def _is_server_error_status(status_code: int) -> bool:
    return 500 <= status_code <= 599


def _is_client_safe_detail(detail: object) -> bool:
    if any(bool(getattr(detail, key, False)) for key in _CLIENT_SAFE_KEYS):
        return True
    if isinstance(detail, dict):
        return any(detail.get(key) is True for key in _CLIENT_SAFE_KEYS)
    return False


def _is_client_safe_exception(exc: Exception) -> bool:
    return any(bool(getattr(exc, key, False)) for key in _CLIENT_SAFE_KEYS)


def _detail_message(detail: object, fallback: str) -> str:
    if isinstance(detail, dict):
        message = detail.get("message")
        return message if isinstance(message, str) and message else fallback
    if isinstance(detail, str) and detail:
        return detail
    return fallback


def _safe_http_error_content(status_code: int, detail: object) -> dict:
    if _is_server_error_status(status_code):
        message = (
            _detail_message(detail, GENERIC_INTERNAL_ERROR_MESSAGE)
            if _is_client_safe_detail(detail)
            else GENERIC_INTERNAL_ERROR_MESSAGE
        )
        return {"type": f"http_{status_code}", "message": message}

    if isinstance(detail, dict):
        return _normalized_dict_detail(status_code, detail)
    return {"type": f"http_{status_code}", "message": str(detail)}


def _normalized_dict_detail(status_code: int, detail: dict) -> dict:
    """Give every client-error envelope a ``type`` and a ``message`` (#2863).

    ``HTTPException(detail={...})`` used to be forwarded verbatim, so the
    ~70 call sites that pass a dict each defined their own envelope. Three
    incompatible shapes reached clients: ``{"type", "message", "details"}``
    from the RequestValidationError handler, ``{"type", "message"}`` from a
    string detail, and the raw dict from a dict detail — which commonly
    carries ``code`` where the others carry ``type``. A client could not use
    one code path for all errors, and the published spec matched none of them.

    Every original key is preserved, so callers reading ``code``, ``errors``
    or any bespoke field keep working; this only guarantees that ``type`` and
    ``message`` are also present. ``type`` prefers an explicit ``type``, then
    ``code`` (the common alternative spelling), then ``http_<status>``.
    """
    normalized = {
        "type": _dict_detail_type(status_code, detail),
        "message": _detail_message(detail, f"HTTP {status_code}"),
    }
    # Preserve every original field, including `code`, so existing consumers
    # of the bespoke shapes are unaffected.
    for key, value in detail.items():
        normalized.setdefault(key, value)
    return normalized


def _dict_detail_type(status_code: int, detail: dict) -> str:
    for key in ("type", "code"):
        value = detail.get(key)
        if isinstance(value, str) and value:
            return value
    return f"http_{status_code}"


def _json_safe(value: object, *, _depth: int = 0, _budget: dict | None = None) -> object:
    """Bound recursion, traversal and text while preserving small JSON values."""
    if _budget is None:
        _budget = {"nodes": 512, "chars": 8192}
    if _depth >= 12 or _budget["nodes"] <= 0 or _budget["chars"] <= 0:
        return "[truncated]"
    _budget["nodes"] -= 1
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if _budget["nodes"] <= 0 or _budget["chars"] <= 0:
                break
            safe_key = str(key)[:128]
            _budget["chars"] -= len(safe_key)
            result[safe_key] = _json_safe(item, _depth=_depth + 1, _budget=_budget)
        return result
    if isinstance(value, (list, tuple)):
        result = []
        for item in value:
            if _budget["nodes"] <= 0 or _budget["chars"] <= 0:
                break
            result.append(_json_safe(item, _depth=_depth + 1, _budget=_budget))
        return result
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    rendered = str(value)[:min(1024, max(_budget["chars"], 0))]
    _budget["chars"] -= len(rendered)
    return rendered


def _sentry_before_send(event, hint):
    """Sentry before_send hook — stamp tenant_id / correlation_id on every event.

    Runs synchronously for every event Sentry is about to transmit. We read
    the current contextvar state (set by CorrelationIdMiddleware +
    TenantContextMiddleware) and attach:

    * ``tags.tenant_id`` — indexable in Sentry so operators can filter
      errors per tenant.
    * ``tags.correlation_id`` — join key back to structured logs in Datadog
      / Loki.
    * ``tags.request_id`` — joins the Sentry event to a specific HTTP
      request for in-app grep.

    The hook is tolerant of missing context (background jobs, bootstrap) —
    it returns the event unchanged rather than raising. (#1320)
    """
    try:
        from shared.observability.correlation import get_correlation_id

        cid = get_correlation_id()
        if cid:
            event.setdefault("tags", {})
            event["tags"].setdefault("correlation_id", cid)
    except Exception:
        pass

    try:
        from structlog.contextvars import get_contextvars

        ctx = get_contextvars()
        tid = ctx.get("tenant_id")
        if tid:
            event.setdefault("tags", {})
            event["tags"].setdefault("tenant_id", str(tid))
            # Also set Sentry's first-class user context so the tenant
            # filter in the Sentry UI picks it up.
            event.setdefault("user", {})
            event["user"].setdefault("tenant_id", str(tid))
        rid = ctx.get("request_id")
        if rid:
            event.setdefault("tags", {})
            event["tags"].setdefault("request_id", str(rid))
    except Exception:
        pass

    _scrub_log_fields(event)
    _drop_library_frame_locals(event)
    return event


# Key substrings whose values never leave the process in a log record's
# ``extra``. sentry-sdk 2.x filtered these with its EventScrubber; 3.x sends a
# log record's extra fields as they are.
_SENTRY_SENSITIVE_KEY_TERMS = (
    "auth",
    "token",
    "secret",
    "password",
    "passwd",
    "pwd",
    "key",
    "jwt",
    "bearer",
    "credentials",
    "session",
    "cookie",
    "csrf",
    "xsrf",
    "forwarded",
    "remote_addr",
    "ip_address",
)
_SENTRY_FILTERED = "[Filtered]"


def _scrub_mapping(fields: Any) -> None:
    if not isinstance(fields, dict):
        return
    for key in fields:
        if isinstance(key, str) and any(term in key.lower() for term in _SENTRY_SENSITIVE_KEY_TERMS):
            fields[key] = _SENTRY_FILTERED


def _scrub_log_fields(event: Any) -> None:
    """Filter sensitive keys in the log-record fields of an event.

    Covers ``extra`` (an ERROR log captured as an event) and each
    breadcrumb's ``data`` (INFO logs). Never raises.
    """
    try:
        _scrub_mapping(event.get("extra"))
        crumbs = event.get("breadcrumbs")
        if isinstance(crumbs, dict):
            crumbs = crumbs.get("values")
        for crumb in crumbs or []:
            if isinstance(crumb, dict):
                _scrub_mapping(crumb.get("data"))
    except Exception:
        pass


def _drop_library_frame_locals(event: Any) -> None:
    """Remove stack locals from frames that are not application code.

    Framework frames (FastAPI, Starlette, anyio...) hold the request in
    locals whose names change between releases: FastAPI's route frame keeps
    the parsed body in ``telemetry_data`` once OpenTelemetry is configured.
    A name denylist cannot keep up with those, so only in-app frames keep
    their locals, filtered by ``_SENTRY_FRAME_VARIABLE_TERMS``. Never raises.
    """
    try:
        for key in ("exception", "threads"):
            section = event.get(key)
            values = section.get("values") if isinstance(section, dict) else section
            for value in values or []:
                stacktrace = value.get("stacktrace") if isinstance(value, dict) else None
                for frame in (stacktrace or {}).get("frames") or []:
                    if isinstance(frame, dict) and frame.get("in_app") is not True:
                        frame.pop("vars", None)
    except Exception:
        pass


def _float_env(name: str, default: float) -> float:
    """Read a float env knob, falling back to ``default`` when malformed.

    A typo in an optional observability knob must not crash startup.
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except (ValueError, TypeError):
        logger.warning("sentry_invalid_sample_rate", var=name, value=raw)
        return default


# sentry-sdk 3.x removed ``send_default_pii`` (init raises TypeError on it) and
# collects by default what that flag used to hold back: user identity, SQL
# parameters, queue payloads and LLM prompts/outputs. This is the mapping
# sentry-sdk 2.73 itself derived for ``send_default_pii=False``
# (``data_collection._map_from_send_default_pii``), plus ``mcp``, which is new
# in 3.x. Widen a category here on purpose, never by dropping the option.
_SENTRY_PII_OFF_TERMS = ["forwarded", "-ip", "remote-", "via", "-user"]
# Substrings of local-variable names whose values hold request headers,
# cookies, query strings or bodies in FastAPI/Starlette frames (``scope``,
# ``request``, ``conn``, ``body_bytes``, ``json_body``, ``values``, ``args``,
# ``kwargs``), or a log call's ``extra``.
_SENTRY_FRAME_VARIABLE_TERMS = [
    *_SENTRY_PII_OFF_TERMS,
    "scope",
    "request",
    "conn",
    "body",
    "header",
    "cookie",
    "query",
    "form",
    "values",
    "telemetry",
    "args",
    "extra",
]
_SENTRY_DATA_COLLECTION: dict[str, Any] = {
    "user_info": False,
    "cookies": {"mode": "denylist", "terms": _SENTRY_PII_OFF_TERMS},
    "http_headers": {"request": {"mode": "denylist", "terms": _SENTRY_PII_OFF_TERMS}},
    "url_query_params": {"mode": "denylist", "terms": _SENTRY_PII_OFF_TERMS},
    "graphql": {"document": False, "variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
    # 3.x also removed the EventScrubber that replaced ``password``-like keys
    # in request bodies and stack locals, and has no body scrubbing at all. An
    # incoming JSON or form body is attached verbatim to the error event and
    # to the request's server span, which ``before_send`` never sees. So
    # bodies are not collected.
    "http_bodies": [],
    # Stack locals stay on for debugging, in denylist mode: the SDK's built-in
    # sensitive terms (password, token, key, auth, session...) always apply
    # there, and these terms add the locals that carry the request.
    "stack_frame_variables": {"mode": "denylist", "terms": _SENTRY_FRAME_VARIABLE_TERMS},
}


def init_sentry() -> None:
    """Initialize Sentry error tracking if SENTRY_DSN is configured.

    Call this before creating the FastAPI app in each service's main.py.
    No-op if sentry-sdk is not installed or SENTRY_DSN is not set.

    Registers a ``before_send`` hook that attaches ``tenant_id``,
    ``correlation_id``, and ``request_id`` tags to every event so operators
    can filter errors per tenant and join to structured logs (#1320).
    """
    if not _HAS_SENTRY:
        logger.info("sentry_sdk not installed — skipping Sentry init")
        return

    dsn = os.getenv("SENTRY_DSN")
    if not dsn:
        logger.info("SENTRY_DSN not set — skipping Sentry init")
        return

    from shared.env import get_environment

    sentry_sdk.init(
        dsn=dsn,
        environment=get_environment(),
        traces_sample_rate=_float_env("SENTRY_TRACES_SAMPLE_RATE", 0.1),
        # sentry-sdk 3.x removed ``profiles_sample_rate`` (init raises
        # TypeError on it). The continuous profiler replaces it: the rate is
        # drawn once per process, and a sampled process profiles while a
        # trace is active.
        profile_session_sample_rate=_float_env("SENTRY_PROFILES_SAMPLE_RATE", 0.1),
        profile_lifecycle="trace",
        integrations=[
            FastApiIntegration(),
            StarletteIntegration(),
            # sentry-sdk 3.x no longer enables the logging integration by
            # default. Without it an ERROR log is no Sentry event and INFO
            # logs are no breadcrumbs, so a failure that is logged and
            # answered with a handled 4xx/5xx goes unreported. These are the
            # 2.x defaults; ``level=None`` keeps Sentry Logs off.
            LoggingIntegration(level=None, event_level=logging.ERROR, breadcrumb_level=logging.INFO),
        ],
        data_collection=_SENTRY_DATA_COLLECTION,
        before_send=_sentry_before_send,
    )
    logger.info("sentry_initialized", environment=get_environment())


def set_sentry_user_context(user_id: str | None = None, tenant_id: str | None = None) -> None:
    """Attach user / tenant context to the current Sentry scope.

    Intended to be called from ``get_current_user`` right after the user is
    resolved from the JWT / API key so subsequent Sentry events in the
    request carry the identifier. No-op if Sentry is not initialized.

    Args:
        user_id: The authenticated user UUID (stringified).
        tenant_id: The tenant UUID the user belongs to (stringified).
    """
    if not _HAS_SENTRY:
        return
    try:
        if user_id is not None:
            sentry_sdk.set_user({"id": str(user_id)})
        if tenant_id is not None:
            sentry_sdk.set_tag("tenant_id", str(tenant_id))
    except Exception as exc:
        logger.debug("sentry_scope_update_failed", error=str(exc))


async def _http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Handle HTTP exceptions with structured JSON response."""
    if _is_server_error_status(exc.status_code):
        logger.warning(
            "http_exception",
            status_code=exc.status_code,
            detail=exc.detail,
            path=str(request.url.path),
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": _safe_http_error_content(exc.status_code, exc.detail)},
        # Forward headers the route attached (Retry-After and X-RateLimit-* on
        # 429, WWW-Authenticate on 401), as Starlette's default handler does.
        headers=getattr(exc, "headers", None),
    )


async def _validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Handle request validation errors with structured JSON response."""
    import json

    # Budget between errors, never while constructing an individual error:
    # clients must always receive loc/msg/type together, not an empty object.
    errors = exc.errors()
    details = []
    remaining_bytes = 8192
    fields_truncated = False
    for error in errors[:100]:
        location = error.get("loc", ())
        if not isinstance(location, (list, tuple)) or len(location) > 32:
            break
        fields_truncated = fields_truncated or any(
            len(str(part)) > 128 for part in location if not isinstance(part, int)
        ) or len(str(error.get("msg", ""))) > 1024 or len(str(error.get("type", ""))) > 128
        entry = {
            "loc": [part if isinstance(part, int) else str(part)[:128] for part in location],
            "msg": str(error.get("msg", "Request validation failed"))[:1024],
            "type": str(error.get("type", "validation_error"))[:128],
        }
        entry_size = len(json.dumps(entry, ensure_ascii=True).encode("utf-8"))
        if entry_size > remaining_bytes:
            break
        details.append(entry)
        remaining_bytes -= entry_size
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "type": "validation_error",
                "message": "Request validation failed",
                "details": details,
                "details_truncated": fields_truncated or len(details) < len(errors),
                "total_errors": len(errors),
            }
        },
    )


async def _value_error_handler(request: Request, exc: ValueError) -> JSONResponse:
    """Handle ValueError as a 400 Bad Request."""
    logger.warning("value_error", detail=str(exc), path=str(request.url.path))
    message = str(exc) if _is_client_safe_exception(exc) else GENERIC_BAD_REQUEST_MESSAGE
    return JSONResponse(
        status_code=400,
        content={"error": {"type": "bad_request", "message": message}},
    )


async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Catch-all handler for unhandled exceptions.

    Includes ``correlation_id`` and ``request_id`` in the JSON error body so
    users can quote an identifier when they report the error and support
    can join it back to logs / Sentry events (#1320).
    """
    logger.exception("Unhandled exception")

    error_body: dict = {
        "type": "internal_error",
        "message": GENERIC_INTERNAL_ERROR_MESSAGE,
    }

    # Best-effort: include correlation + request IDs so users can reference
    # them in support tickets. Reads the contextvars (not request.state) so
    # it still works if the crash happens before middleware seeds state.
    try:
        from shared.observability.correlation import get_correlation_id

        cid = get_correlation_id()
        if cid:
            error_body["correlation_id"] = cid
    except Exception:
        pass

    try:
        from structlog.contextvars import get_contextvars

        ctx = get_contextvars()
        rid = ctx.get("request_id")
        if rid:
            error_body["request_id"] = str(rid)
    except Exception:
        pass

    return JSONResponse(
        status_code=500,
        content={"error": error_body},
    )


def install_exception_handlers(app: FastAPI) -> None:
    """
    Install global exception handlers on a FastAPI application.

    Registers handlers for:
    - StarletteHTTPException → structured JSON with {error: {type, message}}
    - RequestValidationError → 422 with {error: {type, message, details}}
    - ValueError → 400 with {error: {type, message}}
    - Exception (catch-all) → 500 with {error: {type, message}}

    Args:
        app: The FastAPI application instance.
    """
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    app.add_exception_handler(RequestValidationError, _validation_exception_handler)
    app.add_exception_handler(ValueError, _value_error_handler)
    app.add_exception_handler(Exception, _unhandled_exception_handler)
