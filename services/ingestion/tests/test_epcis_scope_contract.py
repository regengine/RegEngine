"""Exercise EPCIS scope checks with the real API-key authentication dependency."""

from importlib import import_module
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from shared import auth


@pytest.fixture
def epcis_client(monkeypatch):
    routes = import_module("app.epcis.router")

    store = auth.APIKeyStore()
    monkeypatch.setattr(auth, "get_key_store", lambda: store)
    monkeypatch.delenv("AUTH_TEST_BYPASS_TOKEN", raising=False)
    monkeypatch.setattr(routes, "_receipt_for_response", lambda *args: None)
    monkeypatch.setattr(routes, "_fetch_event_from_db", lambda *args: {"eventID": "synthetic"})
    writes = []

    def ingest(tenant_id, event):
        writes.append((tenant_id, event))
        return {"status": 201}, 201

    monkeypatch.setattr(routes, "_ingest_single_event", ingest)
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app), store, writes


@pytest.mark.parametrize("method,path", [
    ("POST", "/events"),
    ("POST", "/events/batch"),
    ("POST", "/events/xml"),
    ("POST", "/validate"),
    ("GET", "/events/synthetic"),
    ("GET", "/export"),
])
@pytest.mark.parametrize("scopes", [[], ["unrelated.read"]])
def test_unrelated_key_cannot_use_epcis_operations(epcis_client, method, path, scopes):
    client, store, writes = epcis_client
    key, _ = store.create_key("scope-regression", tenant_id=str(uuid4()), scopes=scopes)
    response = client.request(
        method, f"/api/v1/epcis{path}", json={},
        headers={"X-RegEngine-API-Key": key},
    )
    assert response.status_code == 403
    assert writes == []


@pytest.mark.parametrize("scopes,read_status,write_status", [
    (["fda.read"], 200, 403),
    (["webhooks.ingest"], 403, 201),
    ([], 403, 403),
])
def test_session_and_api_keys_use_the_same_operation_permissions(
    epcis_client, monkeypatch, scopes, read_status, write_status,
):
    from app import webhook_compat
    from app.authz import IngestionPrincipal

    client, _, writes = epcis_client

    async def session_principal(**kwargs):
        return IngestionPrincipal(
            key_id="session:synthetic", tenant_id=str(uuid4()), scopes=scopes, auth_mode="session",
        )

    monkeypatch.setattr(webhook_compat, "get_ingestion_principal", session_principal)
    client.cookies.set("__Host-regengine_session", "synthetic-session")
    assert client.get("/api/v1/epcis/events/synthetic").status_code == read_status
    assert client.post("/api/v1/epcis/events", json={}).status_code == write_status
    assert bool(writes) is (write_status == 201)


def test_read_only_key_cannot_ingest(epcis_client):
    client, store, writes = epcis_client
    key, _ = store.create_key("read-only", tenant_id=str(uuid4()), scopes=["fda.read"])
    assert client.post("/api/v1/epcis/events", json={}, headers={"X-RegEngine-API-Key": key}).status_code == 403
    assert writes == []
    assert client.get("/api/v1/epcis/events/synthetic", headers={"X-RegEngine-API-Key": key}).status_code == 200


def test_ingest_permission_keeps_authenticated_tenant_authority(epcis_client):
    client, store, writes = epcis_client
    tenant = str(uuid4())
    key, _ = store.create_key("ingest", tenant_id=tenant, scopes=["webhooks.ingest"])
    headers = {"X-RegEngine-API-Key": key}
    assert client.post("/api/v1/epcis/events", json={}, headers=headers).status_code == 201
    assert writes == [(tenant, {})]
    headers["X-Tenant-ID"] = str(uuid4())
    assert client.post("/api/v1/epcis/events", json={}, headers=headers).status_code == 409
    assert writes == [(tenant, {})]


def test_missing_and_invalid_keys_are_not_scope_failures(epcis_client):
    client, _, writes = epcis_client
    assert client.post("/api/v1/epcis/events", json={}).status_code == 401
    assert client.post(
        "/api/v1/epcis/events", json={}, headers={"X-RegEngine-API-Key": "invalid"},
    ).status_code == 401
    assert writes == []
