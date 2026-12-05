# --- Standardized Bootstrap ---
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

_SERVICE_DIR = Path(__file__).resolve().parent
_SERVICES_DIR = _SERVICE_DIR.parent
if str(_SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVICE_DIR))
if str(_SERVICES_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVICES_DIR))

from shared.paths import ensure_shared_importable

ensure_shared_importable()
# ------------------------------

from shared.env_validation import (
    assert_legacy_entrypoint_not_in_production,
    require_env,
)

# Production deploys must use server.main:app (the consolidated monolith,
# per the repo-root Dockerfile). This file is a local-debug entrypoint
# only — see docs/architecture/CONSOLIDATION.md.
assert_legacy_entrypoint_not_in_production("ingestion")

require_env("DATABASE_URL")

# Sentry error tracking (must be before app creation)
from shared.error_handling import init_sentry

init_sentry()

# Production Hardening (Phase 18)
from shared.logging_config import configure_logging  # (#556) shared structured JSON logging
from shared.middleware.security import add_security
from shared.observability import add_observability
from shared.observability.fastapi_metrics import install_metrics
from shared.rate_limit import add_rate_limiting

# Initialize standardized logging early — all subsequent log calls are JSON
configure_logging(service_name="ingestion-service")
import structlog as _structlog

logger = _structlog.get_logger("ingestion")

# Local imports (using absolute-style imports from app package)
from services.ingestion.app.config import get_settings

settings = get_settings()
from services.ingestion.app.routes import router as ingestion_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    logger.info("ingestion_service_startup")
    # #2348: warn at boot if document-storage credentials are absent —
    # /v1/ingest/{url,file,direct,regulation} will return 503 until configured.
    try:
        from services.ingestion.app.s3_utils import is_object_storage_configured

        if not is_object_storage_configured():
            logger.warning(
                "object_storage_disabled — /v1/ingest/* endpoints will return 503; "
                "set OBJECT_STORAGE_ACCESS_KEY_ID and OBJECT_STORAGE_SECRET_ACCESS_KEY to enable"
            )
    except Exception as exc:
        logger.warning("object_storage_probe_failed: %s", exc)
    # Register all integration connectors (best-effort: Kafka/external services
    # may be unavailable in CI or lightweight deployments)
    try:
        from shared.external_connectors.register_all import register_all_connectors

        register_all_connectors()
        logger.info("integration_connectors_registered")
    except Exception as exc:
        logger.warning("connector_registration_skipped: %s", exc)
    from services.ingestion.app.task_handlers_sources import register_source_handlers

    register_source_handlers()
    logger.info("task_handlers_registered")
    yield
    # Shutdown
    logger.info("ingestion_service_shutdown")


from shared.env import is_production

_is_prod = is_production()

app = FastAPI(
    title="RegEngine Ingestion API",
    description="Multi-source regulatory document ingestion, parsing, and processing for FSMA 204 compliance",
    version="1.0.0",
    lifespan=lifespan,
    contact={"name": "RegEngine Support", "url": "https://github.com/regengine/RegEngine"},
    docs_url=None if _is_prod else "/docs",
    redoc_url=None if _is_prod else "/redoc",
    openapi_url=None if _is_prod else "/openapi.json",
)

# CORS is handled by add_security() via shared middleware (single source of truth).
add_security(app)
add_rate_limiting(app)

# slowapi raises RateLimitExceeded when a @limiter.limit decorator
# trips. Without this handler FastAPI would return 500, so register
# the standard 429 handler (also covers the proof-verify 10/min and
# integration-webhook 60/min limits).
from slowapi import _rate_limit_exceeded_handler  # noqa: E402
from slowapi.errors import RateLimitExceeded  # noqa: E402

app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
add_observability(app, service_name="ingestion-service")

from services.ingestion.app.middleware import RateLimitHeadersMiddleware
from shared.middleware import RequestIDMiddleware, TenantContextMiddleware
from shared.observability.correlation import CorrelationIdMiddleware
from shared.tenant_rate_limiting import TenantRateLimitMiddleware

app.add_middleware(RequestIDMiddleware)
app.add_middleware(TenantContextMiddleware)
app.add_middleware(TenantRateLimitMiddleware, default_rpm=100)
# Issue #2307: surface X-RateLimit-* headers on 2xx responses by mirroring
# ``request.state.rate_limit_*`` (populated by authz/routes_ingest/webhook
# rate-limit guards) onto the outbound response. Read-only: never consumes
# the bucket, so no double-counting.
app.add_middleware(RateLimitHeadersMiddleware)

# API-01 / API-02: Request body size limit (10 MB) and global timeout (120s)
from shared.request_safety import RequestSizeLimitMiddleware, RequestTimeoutMiddleware

app.add_middleware(RequestSizeLimitMiddleware, max_bytes=10 * 1024 * 1024)
app.add_middleware(RequestTimeoutMiddleware, timeout_seconds=120)

# #1232 — wire the shared IdempotencyMiddleware so webhook_router_v2
# (and every other POST endpoint) de-duplicates retried requests via the
# ``Idempotency-Key`` header. Cache keys are tenant-scoped (#1237) so
# two tenants can safely pick the same key.
from shared.idempotency import IdempotencyMiddleware

app.add_middleware(IdempotencyMiddleware)

# EPIC-I (#1316): correlation-id middleware. Registered last so Starlette's
# reverse-LIFO middleware stack runs it FIRST — every downstream handler,
# logger, and outbound call sees the X-Correlation-ID header value via
# request.state.correlation_id. Mirrors the ordering used by admin/nlp/graph
# main.py. The CorrelationIdMiddleware import at line 81 was previously dead.
app.add_middleware(CorrelationIdMiddleware)

# Global exception handlers (Sprint 18)
from shared.error_handling import install_exception_handlers

install_exception_handlers(app)

# Prometheus /metrics — RED metrics for every route, auth-guarded (#1325)
install_metrics(app, service_name="ingestion-service")

from shared.auth import validate_auth_config

validate_auth_config()

# ---------------------------------------------------------------------------
# Router Feature Flags — disable non-core routers via DISABLED_ROUTERS env var
# Comma-separated list of router names to skip, e.g.: "billing,mock_audit,recall_simulations"
# ---------------------------------------------------------------------------
import os as _os

from fastapi import Depends
from shared.auth import APIKey, require_api_key

_DISABLED_ROUTERS = {r.strip().lower() for r in _os.getenv("DISABLED_ROUTERS", "").split(",") if r.strip()}

# #3825: the share endpoints were split out of the "sandbox" owner. Disabling
# "sandbox" switched them off before the split and still does. Mirrors
# DISABLED_ROUTER_IMPLIES in server/router_policy.py.
if "sandbox" in _DISABLED_ROUTERS:
    _DISABLED_ROUTERS.add("sandbox_share")


# All valid router names — typos in DISABLED_ROUTERS are caught at startup
_VALID_ROUTER_NAMES = {
    "scraping",
    "discovery",
    "sources",
    "fda_export",
    "csv",
    "sensitech",
    "edi",
    "score",
    "portal",
    "audit",
    "sop",
    "export",
    "epcis_ingestion",
    "qr_decoder",
    "label_vision",
    "exchange",
    "billing",
    "alerts",
    "onboarding",
    "recall",
    "recall_simulations",
    "supplier_mgmt",
    "audit_log",
    "product_catalog",
    "notification_prefs",
    "team_mgmt",
    "settings",
    "integration",
    "canonical_records",
    "rules",
    "exceptions",
    "request_workflow",
    "identity",
    "auditor",
    "compliance_metrics",
    "readiness",
    "incidents",
    "sandbox",
    "sandbox_share",
    "inflow_workbench",
    "supplier_validation",
    "disaster_recovery",
    "sla_tracking",
    "export_monitoring",
    "chain_verification",
    "audit_export_log",
    "proof_verify",
    "proof_recall",
    # #2893 — lets operators suppress the /api/v1/fsma readiness stubs.
    "fsma_readiness_compat",
    "email_ingest",
}

# Validate DISABLED_ROUTERS — catch typos early
_unknown_flags = _DISABLED_ROUTERS - _VALID_ROUTER_NAMES
if _unknown_flags:
    import structlog as _sl

    _sl.get_logger("router_flags").error(
        "unknown_router_names_in_DISABLED_ROUTERS",
        unknown=sorted(_unknown_flags),
        valid=sorted(_VALID_ROUTER_NAMES),
        hint="Check spelling. These flags will have no effect.",
    )


# Compliance-critical routers that must not be silently disabled (#979)
_COMPLIANCE_ROUTERS = {
    "canonical_records",
    "rules",
    "exceptions",
    "remediation",
    "fda_export",
    "chain_verification",
}
_disabled_compliance = _DISABLED_ROUTERS & _COMPLIANCE_ROUTERS
if _disabled_compliance:
    import structlog as _sl_compliance

    _allow_disable = _os.getenv("ALLOW_DISABLE_COMPLIANCE_ROUTERS", "").lower() == "true"
    if not _allow_disable:
        raise RuntimeError(
            f"CRITICAL: Compliance-critical routers disabled without "
            f"ALLOW_DISABLE_COMPLIANCE_ROUTERS=true: {sorted(_disabled_compliance)}. "
            f"This violates FSMA 204 requirements."
        )
    _sl_compliance.get_logger("router_flags").critical(
        "compliance_routers_disabled",
        disabled=sorted(_disabled_compliance),
        hint="ALLOW_DISABLE_COMPLIANCE_ROUTERS is set. System running in degraded compliance mode.",
    )


def _router_enabled(name: str) -> bool:
    """Check if a router should be mounted (not in DISABLED_ROUTERS)."""
    enabled = name.lower() not in _DISABLED_ROUTERS
    if enabled:
        _MOUNTED_ROUTERS.append(name.lower())
    return enabled


# Track which routers are actually mounted for the /features endpoint
_MOUNTED_ROUTERS: list[str] = []


@app.get("/api/v1/features", tags=["system"])
async def list_enabled_features(api_key: APIKey = Depends(require_api_key)):
    """Return which optional routers are enabled.

    Frontend can call this to know which features are available
    instead of discovering disabled routers via 404 errors.
    Requires a valid API key — exposes internal router configuration.
    """
    return {
        "enabled": _MOUNTED_ROUTERS,
        "disabled": sorted(_DISABLED_ROUTERS),
    }


app.include_router(ingestion_router, tags=["Document Ingestion"])

# Ingest endpoints (extracted from routes.py — /v1/ingest, /v1/ingest/file,
# /v1/ingest/url, /v1/ingest/regulation)
from services.ingestion.app.routes_ingest import router as ingest_router

app.include_router(ingest_router, tags=["Document Ingestion"])

# Health & Metrics (extracted from routes.py, Finding #8)
from services.ingestion.app.routes_health_metrics import router as health_metrics_router

app.include_router(health_metrics_router, tags=["Health & Metrics"])

# #2893: named and gated so an operator can remove the stubs via
# DISABLED_ROUTERS. Mounted by default — this changes no deployment.
if _router_enabled("fsma_readiness_compat"):
    from services.ingestion.app.fsma_readiness_compat import router as fsma_readiness_compat_router

    app.include_router(fsma_readiness_compat_router)


# Decomposed sub-routers (extracted from routes.py god file)
if _router_enabled("scraping"):
    from services.ingestion.app.routes_scraping import router as scraping_router

    app.include_router(scraping_router, tags=["Web Scraping"])


if _router_enabled("discovery"):
    from services.ingestion.app.routes_discovery import router as discovery_router

    app.include_router(discovery_router, tags=["Discovery"])

# Status, audit, and document query routes
from services.ingestion.app.routes_status import router as status_router

app.include_router(status_router)

# Federal source ingestion (Federal Register, eCFR, openFDA)
if _router_enabled("sources"):
    from services.ingestion.app.routes_sources import router as sources_router

    app.include_router(sources_router)

# Webhook Ingestion (V2: Postgres-backed CTE persistence)
from services.ingestion.app.webhook_router_v2 import router as webhook_router

app.include_router(webhook_router, tags=["Webhooks"])

# Sandbox Evaluation (stateless, no auth, no persistence)
if _router_enabled("sandbox"):
    from services.ingestion.app.sandbox.router import router as sandbox_router

    app.include_router(sandbox_router)

# #3825: persisted sandbox share links, split out of the evaluator above so the
# stateless surface could be promoted into the production allowlist without
# them. Mirrors server/routers_mount.py — keep the two mount sites in sync.
if _router_enabled("sandbox_share"):
    from services.ingestion.app.sandbox.share_router import router as sandbox_share_router

    app.include_router(sandbox_share_router)

# Inflow Lab Workbench (scenarios, saved runs, fix queue, commit gates)
if _router_enabled("inflow_workbench"):
    from services.ingestion.app.inflow_workbench import router as inflow_workbench_router

    app.include_router(inflow_workbench_router)

# FDA 24-Hour Export
if _router_enabled("fda_export"):
    from services.ingestion.app.fda_export.router import router as fda_export_router

    app.include_router(fda_export_router, tags=["FDA Exports"])


if _router_enabled("proof_verify"):
    # Public hash-chain verifier. Tenantless, no auth, rate-limited.
    from services.ingestion.app.proof_verify_router import router as proof_verify_router

    app.include_router(proof_verify_router, tags=["Public Proof"])


# CSV Templates & Import
if _router_enabled("csv"):
    from services.ingestion.app.csv_templates import router as csv_router

    app.include_router(csv_router, tags=["CSV Import"])


# IoT Import (Sensitech TempTale)
if _router_enabled("sensitech"):
    from services.ingestion.app.sensitech_parser import router as sensitech_router

    app.include_router(sensitech_router, tags=["IoT Ingestion"])


# EDI 856 Inbound
if _router_enabled("edi"):
    from services.ingestion.app.edi_ingestion import router as edi_router

    app.include_router(edi_router, tags=["EDI Ingestion"])


# Compliance Score
if _router_enabled("score"):
    from services.ingestion.app.compliance_score import router as score_router

    app.include_router(score_router, tags=["Compliance Scoring"])


# Supplier Portal
if _router_enabled("portal"):
    from services.ingestion.app.supplier_portal import router as portal_router

    app.include_router(portal_router, tags=["Supplier Portal"])


# Mock Audit Mode
if _router_enabled("audit"):
    from services.ingestion.app.mock_audit import router as audit_router

    app.include_router(audit_router, tags=["Audit"])


# SOP Generator
if _router_enabled("sop"):
    from services.ingestion.app.sop_generator import router as sop_router

    app.include_router(sop_router, tags=["SOP Generation"])


# EPCIS & FDA Export
if _router_enabled("export"):
    from services.ingestion.app.epcis_export import router as export_router

    app.include_router(export_router, tags=["Data Export"])


# EPCIS 2.0 Ingestion
if _router_enabled("epcis_ingestion"):
    from services.ingestion.app.epcis.router import router as epcis_ingestion_router

    app.include_router(epcis_ingestion_router, tags=["EPCIS"])


# QR / GS1 Decode
if _router_enabled("qr_decoder"):
    from services.ingestion.app.qr_decoder import router as qr_decoder_router

    app.include_router(qr_decoder_router, tags=["QR & GS1 Decoding"])


# Computer Vision — Label Analysis
if _router_enabled("label_vision"):
    from services.ingestion.app.label_vision import router as label_vision_router

    app.include_router(label_vision_router, tags=["Computer Vision"])


# B2B Exchange API (EPCIS shipping package handoff)
if _router_enabled("exchange"):
    from services.ingestion.app.exchange_api import router as exchange_router

    app.include_router(exchange_router, tags=["B2B Exchange"])


# Stripe Billing
if _router_enabled("billing"):
    from services.ingestion.app.stripe_billing import router as billing_router
    from services.ingestion.app.stripe_billing.routes import list_plans as _list_billing_plans

    app.include_router(billing_router, tags=["Billing"])

    @app.get("/billing/plans", tags=["Billing"], include_in_schema=False)
    async def list_billing_plans_compat():
        return await _list_billing_plans()


# Alerts & Notifications
if _router_enabled("alerts"):
    from services.ingestion.app.alerts import router as alerts_router

    app.include_router(alerts_router, tags=["Alerts"])


# Onboarding
if _router_enabled("onboarding"):
    from services.ingestion.app.onboarding import router as onboarding_router

    app.include_router(onboarding_router, tags=["Onboarding"])


# Recall Readiness Report
if _router_enabled("recall"):
    from services.ingestion.app.recall_report import router as recall_router

    app.include_router(recall_router, tags=["Recall Reporting"])


# Recall Simulations
if _router_enabled("recall_simulations"):
    from services.ingestion.app.recall_simulations import router as recall_simulations_router

    app.include_router(recall_simulations_router, tags=["Recall Simulations"])


if _router_enabled("proof_recall"):
    from services.ingestion.app.proof_recall_router import router as proof_recall_router

    app.include_router(proof_recall_router, tags=["Public Proof"])


# Supplier Management
if _router_enabled("supplier_mgmt"):
    from services.ingestion.app.supplier_mgmt import router as supplier_mgmt_router

    app.include_router(supplier_mgmt_router, tags=["Supplier Management"])


# Audit Log
if _router_enabled("audit_log"):
    from services.ingestion.app.audit_log import router as audit_log_router

    app.include_router(audit_log_router, tags=["Audit Logs"])


# Product Catalog
if _router_enabled("product_catalog"):
    from services.ingestion.app.product_catalog import router as product_catalog_router

    app.include_router(product_catalog_router, tags=["Product Catalog"])


# Notification Preferences
if _router_enabled("notification_prefs"):
    from services.ingestion.app.notification_prefs import router as notification_prefs_router

    app.include_router(notification_prefs_router, tags=["Notifications"])


# Team Management
if _router_enabled("team_mgmt"):
    from services.ingestion.app.team_mgmt import router as team_mgmt_router

    app.include_router(team_mgmt_router, tags=["Team Management"])


# Settings
if _router_enabled("settings"):
    from services.ingestion.app.settings import router as settings_router

    app.include_router(settings_router, tags=["Settings"])


# Integration Connectors (SafetyCulture, CSV/SFTP, retailers, IoT)
if _router_enabled("integration"):
    from services.ingestion.app.integration_router import router as integration_router

    app.include_router(integration_router, tags=["Integration Connectors"])


# ===========================================================================
# Compliance Control Plane — FSMA 204 operational backbone
# ===========================================================================

# Canonical Records (provenance, amendment chain, ingestion runs)
if _router_enabled("canonical_records"):
    from services.ingestion.app.canonical_router import router as canonical_records_router

    app.include_router(canonical_records_router)

# Rules Engine (evaluate, inspect, seed rule definitions)
if _router_enabled("rules"):
    from services.ingestion.app.rules_router import router as rules_engine_router

    app.include_router(rules_engine_router)

# Exception Queue (remediation workflow)
if _router_enabled("exceptions"):
    from services.ingestion.app.exception_router import router as exception_queue_router

    app.include_router(exception_queue_router)

# Supplier manifest remediation loop (compliance-critical)
if _router_enabled("remediation"):
    from services.ingestion.app.remediation.router import router as remediation_router
    from services.ingestion.app.remediation.supplier_router import router as remediation_supplier_router

    app.include_router(remediation_router)
    app.include_router(remediation_supplier_router)

# Request-Response Workflow (24-hour FDA response)
if _router_enabled("request_workflow"):
    from services.ingestion.app.request_workflow_router import router as request_workflow_router

    app.include_router(request_workflow_router)

# Identity Resolution (entities, aliases, merges, review queue)
if _router_enabled("identity"):
    from services.ingestion.app.identity_router import router as identity_resolution_router

    app.include_router(identity_resolution_router)

# Auditor Review (read-only evidentiary chain access)
if _router_enabled("auditor"):
    from services.ingestion.app.auditor_router import router as auditor_review_router

    app.include_router(auditor_review_router)

# Compliance Metrics (PRD Section 10 KPIs)
if _router_enabled("compliance_metrics"):
    from services.ingestion.app.metrics_router import router as compliance_metrics_router

    app.include_router(compliance_metrics_router)


# Readiness Wizard (PRD P2 — guided compliance assessment)
if _router_enabled("readiness"):
    from services.ingestion.app.readiness_router import router as readiness_wizard_router

    app.include_router(readiness_wizard_router)

# Incident Command (PRD P2 — real-time recall coordination)
if _router_enabled("incidents"):
    from services.ingestion.app.incident_router import router as incident_command_router

    app.include_router(incident_command_router)


# Chain Verification (background hash chain integrity checks)
if _router_enabled("chain_verification"):
    from services.ingestion.app.chain_verification_job import router as chain_verification_router

    app.include_router(chain_verification_router)


# Audit Export Log (export/verification/activity audit trail)
if _router_enabled("audit_export_log"):
    from services.ingestion.app.audit_export_log import router as audit_export_log_router

    app.include_router(audit_export_log_router)


# FDA 24-Hour SLA Tracking (FSMA 204 — 21 CFR 1.1455)
if _router_enabled("sla_tracking"):
    from services.ingestion.app.sla_tracking import router as sla_tracking_router

    app.include_router(sla_tracking_router)

# Export Monitoring & Health Checks
if _router_enabled("export_monitoring"):
    from services.ingestion.app.export_monitoring import router as export_monitoring_router

    app.include_router(export_monitoring_router)


# Supplier Validation (compliance scoring for supplier network)
if _router_enabled("supplier_validation"):
    from services.ingestion.app.supplier_validation import router as supplier_validation_router

    app.include_router(supplier_validation_router)

# Disaster Recovery (readiness assessment and recovery simulation)
if _router_enabled("disaster_recovery"):
    from services.ingestion.app.disaster_recovery import router as disaster_recovery_router

    app.include_router(disaster_recovery_router)

# Inbound Email Ingestion (Postmark inbound-parse webhook). Not in
# _COMPLIANCE_ROUTERS: unlike remediation/fda_export, disabling this cannot
# corrupt or hide already-ingested compliance data — it only stops accepting
# a new input channel.
if _router_enabled("email_ingest"):
    from services.ingestion.app.email_ingest.router import router as email_ingest_router

    app.include_router(email_ingest_router, tags=["Inbound Email"])


# NOTE: Do NOT install the Phase 17 generic health router here — a custom
# /health endpoint (routes_health_metrics.py) already covers Kafka status.
# The generic router would overwrite it and crash without configured deps.


@app.get("/")
async def root():
    return {"message": "Ingestion Service Operational"}
