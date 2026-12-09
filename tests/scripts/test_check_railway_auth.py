import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci/check_railway_auth.py"
spec = importlib.util.spec_from_file_location("check_railway_auth", SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

ENV, SVC = "env-1", "svc-1"


def project(envs=(ENV, "env-2"), services=(SVC, "svc-2")):
    return {
        "data": {
            "project": {
                "id": "proj-1",
                "environments": {"edges": [{"node": {"id": e}} for e in envs]},
                "services": {"edges": [{"node": {"id": s}} for s in services]},
            }
        }
    }


def test_token_that_sees_the_target_passes():
    assert module.evaluate(200, project(), ENV, SVC) is None


def test_rejected_token_names_the_secret():
    # Shape Railway returns for a revoked token: HTTP 200 with an error and no data.
    body = {"errors": [{"message": "Not Authorized", "path": ["project"]}], "data": None}
    assert "RAILWAY_API_TOKEN" in module.evaluate(200, body, ENV, SVC)
    assert "RAILWAY_API_TOKEN" in module.evaluate(401, None, ENV, SVC)


def test_wrong_ids_name_the_wrong_secret():
    body = {"errors": [{"message": "Project not found"}], "data": None}
    assert "RAILWAY_PROJECT_ID" in module.evaluate(200, body, ENV, SVC)
    assert "RAILWAY_ENVIRONMENT_ID" in module.evaluate(200, project(envs=("other",)), ENV, SVC)
    assert "RAILWAY_SERVICE_ID" in module.evaluate(200, project(services=("other",)), ENV, SVC)


TRANSIENT = {
    "errors": [{"message": "Problem processing request", "extensions": {"code": "INTERNAL_SERVER_ERROR"}}],
    "data": None,
}


@pytest.mark.parametrize(
    "status,body",
    [(500, None), (403, None), (200, None), (200, []), (200, {}), (200, {"data": {"project": None}}), (200, TRANSIENT)],
)
def test_no_verdict_from_railway_warns_and_passes(status, body, monkeypatch, capsys):
    # 403 with a non-JSON body is Railway's edge block, not a token verdict.
    with pytest.raises(module.Inconclusive):
        module.evaluate(status, body, ENV, SVC)
    for name in module.REQUIRED:
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr(module, "fetch", lambda token, project_id: (status, body))
    assert module.main() == 0
    assert "::warning::" in capsys.readouterr().out


def test_request_sends_a_user_agent_railway_accepts(monkeypatch):
    seen = {}

    class Response:
        status = 200

        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout):
        seen.update(request.header_items())
        return Response()

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)
    assert module.fetch("tok", "proj-1") == (200, {})
    assert seen["User-agent"] == "regengine-deploy-preflight"


def test_missing_secrets_fail_without_calling_railway(monkeypatch, capsys):
    for name in module.REQUIRED:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RAILWAY_PROJECT_ID", "proj-1")
    monkeypatch.setattr(module, "fetch", lambda *a, **k: pytest.fail("must not call Railway"))
    assert module.main() == 1
    out = capsys.readouterr().out
    assert "RAILWAY_API_TOKEN" in out and "RAILWAY_PROJECT_ID" not in out


def test_main_never_prints_the_token_or_ids(monkeypatch, capsys):
    values = {
        "RAILWAY_API_TOKEN": "tok-secret",
        "RAILWAY_PROJECT_ID": "proj-1",
        "RAILWAY_ENVIRONMENT_ID": ENV,
        "RAILWAY_SERVICE_ID": "svc-missing",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(module, "fetch", lambda token, project_id: (200, project()))
    assert module.main() == 1
    out = capsys.readouterr().out
    assert not any(value in out for value in values.values())


def test_deploy_waits_for_the_token_check():
    import yaml

    jobs = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text())["jobs"]
    assert jobs["railway-auth"]["needs"] == ["confirm-gate"]
    assert "railway-auth" in jobs["deploy"]["needs"]
    assert {"wait-for-ci", "wait-for-security"} <= set(jobs["deploy"]["needs"])
    # A rejected token skips the long waits instead of holding runners for them.
    assert "railway-auth" in jobs["wait-for-ci"]["needs"]
    assert "railway-auth" in jobs["wait-for-security"]["needs"]


@pytest.mark.parametrize(
    "error",
    [
        __import__("http.client").client.IncompleteRead(b"{"),
        ConnectionResetError("reset"),
        module.urllib.error.URLError("unreachable"),
        TimeoutError(),
    ],
)
def test_a_failed_or_interrupted_request_warns_and_passes(error, monkeypatch, capsys):
    def boom(token, project_id):
        raise error

    for name in module.REQUIRED:
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr(module, "fetch", boom)
    assert module.main() == 0
    assert "::warning::" in capsys.readouterr().out


def test_a_malformed_project_body_warns_and_passes(monkeypatch, capsys):
    body = {"data": {"project": {"id": "p", "environments": {"edges": ["not-an-edge"]}, "services": 7}}}
    for name in module.REQUIRED:
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr(module, "fetch", lambda token, project_id: (200, body))
    assert module.main() == 0
    assert "::warning::" in capsys.readouterr().out


@pytest.mark.parametrize(
    "partial",
    [
        {"id": "proj-1"},
        {"id": "proj-1", "environments": None, "services": None},
        {"id": "proj-1", "environments": {}, "services": {"edges": None}},
        {"id": "proj-1", "environments": {"edges": [{"node": {"id": ENV}}]}},
    ],
)
def test_a_project_without_its_membership_lists_is_no_verdict(partial):
    with pytest.raises(module.Inconclusive):
        module.evaluate(200, {"data": {"project": partial}}, ENV, SVC)


def test_an_empty_membership_list_is_still_a_mismatch():
    assert "RAILWAY_ENVIRONMENT_ID" in module.evaluate(200, project(envs=()), ENV, SVC)
    assert "RAILWAY_SERVICE_ID" in module.evaluate(200, project(services=()), ENV, SVC)


@pytest.mark.parametrize(
    "edge",
    [None, "edge", {}, {"node": None}, {"node": {}}, {"node": {"id": None}}, {"node": {"id": 7}}],
)
def test_a_malformed_membership_entry_is_no_verdict(edge):
    body = project()
    body["data"]["project"]["environments"]["edges"].append(edge)
    with pytest.raises(module.Inconclusive):
        module.evaluate(200, body, "env-missing", SVC)
    body = project()
    body["data"]["project"]["services"]["edges"].append(edge)
    with pytest.raises(module.Inconclusive):
        module.evaluate(200, body, ENV, "svc-missing")
