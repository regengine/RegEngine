"""Route parity checks for the consolidated FastAPI app.

The standalone services still define the source router surfaces. The monolith
must mount those same routes, otherwise a deployment can silently drop working
endpoints when traffic moves from a service process to ``server.main``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

ROUTE_ENV = {
    "REGENGINE_ENV": "test",
    "ENVIRONMENT": "test",
    "DATABASE_URL": "postgresql://localhost:5432/regengine_test",
    "ADMIN_DATABASE_URL": ("postgresql+psycopg://localhost:5432/regengine_admin_test"),
    "AUTH_SECRET_KEY": "test-secret-key-with-enough-length",  # pragma: allowlist secret
    "ENABLE_EXPERIMENTAL_ROUTERS": "true",
}

ROUTE_SCRIPT = r"""
import importlib
import json
import os

module = importlib.import_module(os.environ["REGENGINE_ROUTE_MODULE"])

from shared.paths import ensure_shared_importable

ensure_shared_importable()
# Flattening lives in shared.route_introspection: since fastapi 0.137 a
# walk of module.app.routes sees included routers as single opaque entries,
# which would make both apps look like they mount almost nothing and let
# this parity check pass on two empty sets.
from shared.route_introspection import iter_effective_routes

route_keys = set()
for path, route in iter_effective_routes(module.app):
    for method in route.methods or ():
        if method not in {"HEAD", "OPTIONS"}:
            route_keys.add(f"{method} {path}")

print("ROUTE_KEYS_JSON=" + json.dumps(sorted(route_keys)))
"""


def _route_keys(module_name: str, extra_env: dict[str, str] | None = None) -> set[str]:
    env = os.environ.copy()
    env.update(ROUTE_ENV)
    env.update(extra_env or {})
    env["REGENGINE_ROUTE_MODULE"] = module_name

    result = subprocess.run(
        [sys.executable, "-c", ROUTE_SCRIPT],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, f"failed to import {module_name}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"

    output = result.stdout.splitlines() + result.stderr.splitlines()
    for line in reversed(output):
        if line.startswith("ROUTE_KEYS_JSON="):
            return set(json.loads(line.removeprefix("ROUTE_KEYS_JSON=")))

    pytest.fail(
        f"route extraction for {module_name} produced no marker\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


@pytest.fixture(scope="module")
def monolith_routes() -> set[str]:
    return _route_keys("server.main")


@pytest.mark.parametrize(
    ("service_name", "module_name"),
    [
        ("admin", "services.admin.main"),
        ("ingestion", "services.ingestion.main"),
    ],
)
def test_monolith_mounts_standalone_service_routes(
    monolith_routes: set[str], service_name: str, module_name: str
) -> None:
    service_routes = _route_keys(module_name)
    missing = service_routes - monolith_routes

    assert not missing, f"server.main is missing {service_name} routes mounted by {module_name}:\n" + "\n".join(
        f"  {route}" for route in sorted(missing)
    )


@pytest.mark.parametrize(
    "route",
    [
        "POST /api/v1/proof/verify",
        "POST /api/v1/proof/recall-drill",
    ],
)
def test_public_proof_routes_are_mounted_on_ingestion_and_monolith(monolith_routes: set[str], route: str) -> None:
    ingestion_routes = _route_keys("services.ingestion.main")

    assert route in ingestion_routes
    assert route in monolith_routes


@pytest.mark.parametrize("module_name", ["server.main", "services.ingestion.main"])
def test_disabling_sandbox_unmounts_the_share_endpoints_too(module_name: str) -> None:
    """#3825: the share endpoints moved to their own owner, `sandbox_share`.

    Both entrypoints keep their own router gate, so both are checked: with
    DISABLED_ROUTERS=sandbox neither may mount any /api/v1/sandbox/ route,
    exactly as before the split.
    """
    routes = _route_keys(module_name, extra_env={"DISABLED_ROUTERS": "sandbox"})

    sandbox_routes = sorted(route for route in routes if "/api/v1/sandbox/" in route)
    assert sandbox_routes == [], f"{module_name} still mounts {sandbox_routes} with DISABLED_ROUTERS=sandbox"
    # The switch must not have taken unrelated routes with it.
    assert any("/api/v1/" in route for route in routes)


@pytest.mark.parametrize("module_name", ["server.main", "services.ingestion.main"])
def test_disabling_only_the_share_owner_keeps_the_evaluator(module_name: str) -> None:
    """#3825: the implication runs one way, at the mount sites as well as in the policy.

    A share router mounted behind the `sandbox` gate, or an evaluator that goes
    away with `sandbox_share`, would both pass a policy-only test.
    """
    routes = _route_keys(module_name, extra_env={"DISABLED_ROUTERS": "sandbox_share"})

    sandbox_routes = sorted(route for route in routes if "/api/v1/sandbox/" in route)
    assert sandbox_routes == ["POST /api/v1/sandbox/evaluate", "POST /api/v1/sandbox/trace"]


@pytest.mark.parametrize("module_name", ["server.main", "services.ingestion.main"])
def test_the_sandbox_switch_ignores_case_and_spacing(module_name: str) -> None:
    """#3825: `DISABLED_ROUTERS= Sandbox ` is the same switch as `sandbox`."""
    routes = _route_keys(module_name, extra_env={"DISABLED_ROUTERS": " Sandbox "})

    assert sorted(route for route in routes if "/api/v1/sandbox/" in route) == []
