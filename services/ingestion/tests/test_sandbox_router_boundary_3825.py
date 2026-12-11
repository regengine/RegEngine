"""What the sandbox evaluator is, and is not, allowed to do (#3825).

The sandbox is two router owners. ``sandbox`` is the evaluator and the tracer.
``sandbox_share`` is the persisted share links, split out so the two are gated
separately. Neither is production-enabled.

The evaluator takes input from anyone, so these tests pin the things that
would turn it into something else: a database write, a network call, a file
write, input copied into logs, a caller-chosen tenant, or a rate-limit key the
caller controls. They are structural on purpose. A promotion of this router
(#3825) starts from this file and has to add its own evidence; nothing here is
a sign-off.
"""

from __future__ import annotations

import ast
import builtins
import io
import logging
import socket
import sys
from collections import Counter
from pathlib import Path

import pytest
import sqlalchemy.engine
import sqlalchemy.orm
from fastapi import FastAPI
from fastapi.testclient import TestClient

service_dir = Path(__file__).parent.parent
if str(service_dir) not in sys.path:
    sys.path.insert(0, str(service_dir))

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.sandbox import tracer as tracer_mod  # noqa: E402
from app.sandbox.models import (  # noqa: E402
    SandboxEvent,
    SandboxRequest,
    SandboxTraceRequest,
)
from app.sandbox.router import router as sandbox_router  # noqa: E402

from server.router_policy import (  # noqa: E402
    EXPERIMENTAL_ROUTERS,
    PRODUCTION_ENABLED_ROUTERS,
    VALID_ROUTER_NAMES,
    RouterPolicy,
)

sandbox_router_mod = sys.modules["app.sandbox.router"]
SANDBOX_PACKAGE = Path(sandbox_router_mod.__file__).parent

EVALUATE = "/api/v1/sandbox/evaluate"
TRACE = "/api/v1/sandbox/trace"

# A marker no rule text or log format could produce by accident.
MARKER = "ZQ7-MARKER-LOT-3825"
SAMPLE_CSV = (
    "cte_type,traceability_lot_code,product_description,quantity,unit_of_measure,"
    "location_name,timestamp,reference_document\n"
    f"shipping,{MARKER},Romaine Lettuce,100,cases,Valley Farms,"
    "2026-11-01T14:00:00Z,BOL-3825\n"
)
BODIES = {EVALUATE: {"csv": SAMPLE_CSV}, TRACE: {"csv": SAMPLE_CSV, "tlc": MARKER}}


@pytest.fixture
def limiter_calls(monkeypatch) -> list:
    """Replace the limiter in both handlers and record what it was keyed on."""
    calls: list = []
    monkeypatch.setattr(sandbox_router_mod, "_check_sandbox_rate_limit", calls.append)
    monkeypatch.setattr(tracer_mod, "_check_sandbox_rate_limit", calls.append)
    return calls


@pytest.fixture
def client(limiter_calls) -> TestClient:
    app = FastAPI()
    app.include_router(sandbox_router)
    return TestClient(app)


# ---------------------------------------------------------------------------
# Release gate
# ---------------------------------------------------------------------------


class TestReleaseGate:
    def test_neither_sandbox_owner_is_production_enabled(self):
        assert "sandbox" not in PRODUCTION_ENABLED_ROUTERS
        assert "sandbox_share" not in PRODUCTION_ENABLED_ROUTERS

    def test_both_owners_are_known_and_experimental(self):
        assert {"sandbox", "sandbox_share"} <= VALID_ROUTER_NAMES
        assert {"sandbox", "sandbox_share"} <= EXPERIMENTAL_ROUTERS

    def test_production_policy_mounts_neither(self):
        policy = RouterPolicy.from_environment(
            production=True,
            environ={"ENABLED_ROUTERS": ",".join(sorted(PRODUCTION_ENABLED_ROUTERS))},
        )
        assert policy.is_enabled("sandbox") is False
        assert policy.is_enabled("sandbox_share") is False

    @pytest.mark.parametrize("owner", ["sandbox", "sandbox_share"])
    def test_production_refuses_to_start_with_a_sandbox_owner_added(self, owner):
        """Adding either name to ENABLED_ROUTERS by hand must not work."""
        with pytest.raises(RuntimeError, match="extra="):
            RouterPolicy.from_environment(
                production=True,
                environ={"ENABLED_ROUTERS": ",".join(sorted(PRODUCTION_ENABLED_ROUTERS | {owner}))},
            )


# ---------------------------------------------------------------------------
# What the evaluator's code may depend on
# ---------------------------------------------------------------------------

# Every module of the package except the share endpoints, which do write.
STATELESS_MODULES = sorted(p for p in SANDBOX_PACKAGE.glob("*.py") if p.name != "share_router.py")

# The complete list. A new entry is a decision: say in the pull request what
# the evaluator now reaches and why that is safe for unauthenticated input.
ALLOWED_IMPORTS = {
    # standard library
    "__future__",
    "collections",
    "csv",
    "datetime",
    "io",
    "ipaddress",
    "logging",
    "math",
    "os",
    "re",
    "secrets",
    "string",
    "time",
    "typing",
    "uuid",
    # web framework and logging
    "fastapi",
    "fastapi.responses",
    "pydantic",
    "structlog",
    # rule definitions and unit conversion: pure code, no session
    "shared.rules_engine",
    "shared.rules.uom",
    # sibling application modules
    "..webhook_models",
    "..config",
}
# Redis holds the rate-limit counter and nothing else.
ALLOWED_ONLY_IN = {"redis": {"rate_limiting.py"}}
FORBIDDEN_CALLS = {"open", "exec", "eval", "__import__", "compile"}


def _imports(path: Path) -> set:
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add("." * node.level + (node.module or ""))
    return names


class TestEvaluatorDependencies:
    def test_the_stateless_modules_were_found(self):
        found = {p.name for p in STATELESS_MODULES}
        assert {"router.py", "tracer.py", "evaluators.py", "validation.py", "csv_parser.py"} <= found
        assert "share_router.py" not in found

    @pytest.mark.parametrize("path", STATELESS_MODULES, ids=lambda p: p.name)
    def test_module_imports_only_what_is_listed(self, path):
        """No database, HTTP client, queue or filesystem module may arrive unnoticed.

        Imports inside functions count: the whole syntax tree is walked.
        """
        for name in sorted(_imports(path)):
            if name.startswith(".") and not name.startswith(".."):
                assert name != ".share_router", f"{path.name} imports the share endpoints"
                continue  # a sibling module of this package, itself checked here
            if name in ALLOWED_ONLY_IN:
                assert path.name in ALLOWED_ONLY_IN[name], f"{path.name} imports {name!r}"
                continue
            assert name in ALLOWED_IMPORTS, (
                f"{path.name} imports {name!r}, which is not on the evaluator's allowlist. "
                f"The sandbox evaluator takes unauthenticated input; add the import to "
                f"ALLOWED_IMPORTS only with a reason in the pull request."
            )

    @pytest.mark.parametrize("path", STATELESS_MODULES, ids=lambda p: p.name)
    def test_module_does_not_open_files_or_run_code(self, path):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        called = {
            node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        assert not (called & FORBIDDEN_CALLS), f"{path.name} calls {sorted(called & FORBIDDEN_CALLS)}"

    def test_router_exposes_only_the_two_routes(self):
        paths = {route.path for route in sandbox_router.routes}
        assert paths == {EVALUATE, TRACE}, f"sandbox router exposes {sorted(paths)}"


# ---------------------------------------------------------------------------
# What a request may cause
# ---------------------------------------------------------------------------


class TestRequestSideEffects:
    @pytest.mark.parametrize("path", [EVALUATE, TRACE])
    def test_no_sql_no_socket_no_file_write(self, client, monkeypatch, path):
        """Recorded, not only raised: a swallowed exception must still fail."""
        seen: list = []

        def recorder(label):
            def record(*args, **kwargs):
                seen.append(label)
                raise AssertionError(f"the sandbox evaluator used {label}")

            return record

        monkeypatch.setattr(sqlalchemy.orm.Session, "execute", recorder("a database session"))
        monkeypatch.setattr(sqlalchemy.engine.Connection, "execute", recorder("a database connection"))
        monkeypatch.setattr(socket.socket, "connect", recorder("a network connection"))
        monkeypatch.setattr(socket.socket, "connect_ex", recorder("a network connection"))
        monkeypatch.setattr(socket, "create_connection", recorder("a network connection"))

        real_open = builtins.open

        def guarded_open(file, mode="r", *args, **kwargs):
            if any(flag in str(mode) for flag in "wax+"):
                seen.append(f"a file write to {file!r}")
                raise AssertionError("the sandbox evaluator opened a file for writing")
            return real_open(file, mode, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", guarded_open)
        monkeypatch.setattr(io, "open", guarded_open)

        response = client.post(path, json=BODIES[path])

        assert response.status_code == 200
        assert seen == []

    @pytest.mark.parametrize("path", [EVALUATE, TRACE])
    def test_input_is_not_copied_into_logs(self, client, monkeypatch, caplog, path):
        recorded: list = []

        class Recorder:
            def __getattr__(self, level):
                def log(*args, **kwargs):
                    recorded.append(repr((level, args, kwargs)))

                return log

        for module in [m for name, m in sys.modules.items() if name.startswith("app.sandbox") and m is not None]:
            if hasattr(module, "logger"):
                monkeypatch.setattr(module, "logger", Recorder())

        with caplog.at_level(logging.DEBUG):
            response = client.post(path, json=BODIES[path])

        assert response.status_code == 200
        assert MARKER in response.text, "the marker must reach the handler for this test to mean anything"
        assert MARKER not in caplog.text
        assert not [entry for entry in recorded if MARKER in entry]


# ---------------------------------------------------------------------------
# The caller does not choose a tenant
# ---------------------------------------------------------------------------

SPOOFED_TENANT = "00000000-0000-0000-0000-000000000001"
CARRIERS = [
    ("header X-Tenant-ID", {"headers": {"X-Tenant-ID": SPOOFED_TENANT}}),
    ("header X-RegEngine-Tenant-ID", {"headers": {"X-RegEngine-Tenant-ID": SPOOFED_TENANT}}),
    ("query tenant_id", {"params": {"tenant_id": SPOOFED_TENANT}}),
    ("query workspace", {"params": {"workspace": SPOOFED_TENANT}}),
    ("body tenant_id", {"body": {"tenant_id": SPOOFED_TENANT}}),
    ("body org_id", {"body": {"org_id": SPOOFED_TENANT}}),
]


class TestNoCallerSuppliedTenant:
    def test_no_route_accepts_a_tenant_path_parameter(self):
        for route in sandbox_router.routes:
            for field_name in getattr(route, "param_convertors", {}):
                assert "tenant" not in field_name.lower(), f"{route.path} takes {field_name!r}"

    @pytest.mark.parametrize(
        ("model", "fields"),
        [
            (SandboxRequest, {"events", "csv", "include_custom_rules", "erp_preset"}),
            (SandboxTraceRequest, {"csv", "tlc", "direction", "max_depth"}),
            (
                SandboxEvent,
                {
                    "cte_type",
                    "traceability_lot_code",
                    "product_description",
                    "quantity",
                    "unit_of_measure",
                    "location_gln",
                    "location_name",
                    "timestamp",
                    "kdes",
                },
            ),
        ],
    )
    def test_request_models_have_exactly_these_fields(self, model, fields):
        """A new field is a new input from an anonymous caller: review it here."""
        assert set(model.model_fields) == fields

    @pytest.mark.parametrize("path", [EVALUATE, TRACE])
    @pytest.mark.parametrize(("carrier", "extra"), CARRIERS, ids=[c[0] for c in CARRIERS])
    def test_a_tenant_sent_by_the_caller_changes_nothing(self, client, path, carrier, extra):
        plain = client.post(path, json=BODIES[path])
        spoofed = client.post(
            path,
            json={**BODIES[path], **extra.get("body", {})},
            headers=extra.get("headers"),
            params=extra.get("params"),
        )

        assert plain.status_code == spoofed.status_code == 200
        assert spoofed.json() == plain.json(), f"{carrier} changed the answer"
        assert SPOOFED_TENANT not in spoofed.text


# ---------------------------------------------------------------------------
# The caller does not choose the rate-limit key
# ---------------------------------------------------------------------------


class TestRateLimitKey:
    @pytest.mark.parametrize("path", [EVALUATE, TRACE])
    def test_limiter_runs_once_keyed_on_the_peer_not_on_a_header(self, client, limiter_calls, monkeypatch, path):
        """With no trusted proxy configured, forwarding headers are not believed."""
        monkeypatch.delenv("SANDBOX_TRUSTED_PROXY_CIDRS", raising=False)
        monkeypatch.delenv("TRUSTED_PROXY_CIDRS", raising=False)

        response = client.post(
            path,
            json=BODIES[path],
            headers={"X-Forwarded-For": "203.0.113.9", "X-Real-IP": "203.0.113.10"},
        )

        assert response.status_code == 200
        assert limiter_calls == ["testclient"]


# ---------------------------------------------------------------------------
# Contract
# ---------------------------------------------------------------------------


class TestContract:
    def test_evaluate_returns_the_summary_shape(self, client):
        resp = client.post(EVALUATE, json={"csv": SAMPLE_CSV})
        assert resp.status_code == 200
        body = resp.json()

        for key in (
            "total_events",
            "compliant_events",
            "non_compliant_events",
            "total_kde_errors",
            "total_rule_failures",
            "submission_blocked",
            "blocking_reasons",
            "events",
        ):
            assert key in body, f"missing {key!r} from the evaluate contract"

        assert body["total_events"] == 1
        assert isinstance(body["submission_blocked"], bool)
        assert isinstance(body["blocking_reasons"], list)
        assert len(body["events"]) == 1

        event = body["events"][0]
        for key in ("event_index", "cte_type", "traceability_lot_code", "compliant", "all_results"):
            assert key in event, f"missing {key!r} from the per-event contract"
        assert event["cte_type"] == "shipping"
        assert event["traceability_lot_code"] == MARKER

    def test_rules_actually_run(self, client):
        """A contract test that passed on an empty rule set would prove nothing."""
        resp = client.post(EVALUATE, json={"csv": SAMPLE_CSV})
        event = resp.json()["events"][0]

        assert event["rules_evaluated"] > 0
        # Tallies must account for every returned result. `skip` is a real
        # bucket alongside pass/fail/warn, so the counted three need not sum
        # to the total, but the result list must.
        assert event["rules_evaluated"] == len(event["all_results"])
        buckets = Counter(result["result"] for result in event["all_results"])
        assert buckets["pass"] == event["rules_passed"]
        assert buckets["fail"] == event["rules_failed"]
        assert buckets["warn"] == event["rules_warned"]
        assert set(buckets) <= {"pass", "fail", "warn", "skip"}, f"unknown verdict in {dict(buckets)}"

        # Real rule content, not placeholders.
        assert any(result["rule_title"] for result in event["all_results"])
        assert any(result.get("citation") for result in event["all_results"])

    def test_trace_returns_the_graph_shape(self, client):
        resp = client.post(TRACE, json={"csv": SAMPLE_CSV, "tlc": MARKER})
        assert resp.status_code == 200
        body = resp.json()

        assert set(body) == {
            "seed_tlc",
            "direction",
            "nodes",
            "edges",
            "lots_touched",
            "facilities",
            "max_depth",
            "total_quantity",
        }
        assert body["seed_tlc"] == MARKER
        assert [node["traceability_lot_code"] for node in body["nodes"]] == [MARKER]
        assert body["edges"] == []
        assert body["total_quantity"] == 100.0


# ---------------------------------------------------------------------------
# Failure modes for invalid input
# ---------------------------------------------------------------------------


class TestFailureModes:
    def test_neither_events_nor_csv_is_rejected(self, client):
        resp = client.post(EVALUATE, json={})
        assert resp.status_code == 400
        assert "events" in resp.json()["detail"].lower()

    def test_csv_without_cte_type_is_rejected(self, client):
        resp = client.post(EVALUATE, json={"csv": "product_description,quantity\nRomaine,100\n"})
        assert resp.status_code == 400
        assert "cte_type" in resp.json()["detail"]

    @pytest.mark.parametrize("path", [EVALUATE, TRACE])
    def test_oversize_csv_is_rejected_before_parsing(self, client, monkeypatch, path):
        def no_parsing(*args, **kwargs):
            raise AssertionError("oversize text reached the parser")

        monkeypatch.setattr(sandbox_router_mod, "_parse_csv_to_events", no_parsing)
        monkeypatch.setattr(tracer_mod, "_parse_csv_to_events", no_parsing)

        resp = client.post(path, json={**BODIES[path], "csv": "x" * 2_000_001})

        assert resp.status_code == 413
        assert "2MB" in resp.json()["detail"]

    def test_evaluate_event_count_cap_is_enforced(self, client):
        header = "cte_type,traceability_lot_code\n"
        rows = "".join(f"shipping,TLC-{i}\n" for i in range(501))
        resp = client.post(EVALUATE, json={"csv": header + rows})
        assert resp.status_code == 400
        assert "500" in resp.json()["detail"]

    def test_trace_event_count_cap_is_enforced(self, client):
        header = "cte_type,traceability_lot_code\n"
        rows = "".join(f"shipping,TLC-{i}\n" for i in range(51))
        resp = client.post(TRACE, json={"csv": header + rows, "tlc": "TLC-1"})
        assert resp.status_code == 400
        assert "50" in resp.json()["detail"]

    @pytest.mark.parametrize("body", [{"csv": "", "tlc": "A"}, {"csv": "cte_type\nshipping\n", "tlc": "  "}])
    def test_trace_rejects_blank_input(self, client, body):
        assert client.post(TRACE, json=body).status_code == 400

    @pytest.mark.parametrize(
        ("path", "body"),
        [(EVALUATE, {"events": "not-a-list"}), (TRACE, {"csv": 5}), (TRACE, {"tlc": "A"})],
    )
    def test_malformed_body_is_a_422_not_a_500(self, client, path, body):
        assert client.post(path, json=body).status_code == 422

    def test_garbage_csv_does_not_crash_the_endpoint(self, client):
        resp = client.post(EVALUATE, json={"csv": "\x00\x01 not,really;csv\n\n"})
        assert resp.status_code in {400, 413}, f"unexpected {resp.status_code}: {resp.text[:200]}"
