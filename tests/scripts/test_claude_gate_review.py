"""Tests for scripts/claude_gate_review.py: what it posts to GitHub, and when it refuses."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_SCRIPT = _REPO_ROOT / "scripts" / "claude_gate_review.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("claude_gate_review", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_mod = _load_module()

HEAD = "a" * 40


class _Resp:
    def __init__(self, payload: dict):
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def github_calls(monkeypatch):
    """Record every GitHub request; the PR's head is HEAD unless a test changes it."""
    calls: list = []
    state = {"head": HEAD}

    def fake_urlopen(req, timeout):
        calls.append(req)
        if req.get_method() == "GET":
            return _Resp({"head": {"sha": state["head"]}})
        return _Resp({"id": 1})

    monkeypatch.setattr(_mod.urllib.request, "urlopen", fake_urlopen)
    return calls, state


def test_review_post_sends_json_content_type(github_calls):
    calls, _ = github_calls
    assert _mod.post_review("o/r", "7", HEAD, "tok", "satisfied", "# Review\nall gates pass") is None
    post = calls[-1]
    assert post.get_method() == "POST"
    assert post.full_url == "https://api.github.com/repos/o/r/pulls/7/reviews"
    assert post.get_header("Content-type") == "application/json"
    assert json.loads(post.data) == {"commit_id": HEAD, "event": "COMMENT", "body": "# Review\nall gates pass"}


def test_get_request_has_no_body_or_content_type(github_calls):
    calls, _ = github_calls
    _mod.github("GET", "/repos/o/r/pulls/7", "tok")
    assert calls[-1].data is None
    assert calls[-1].get_header("Content-type") is None


@pytest.mark.parametrize("result", [None, "needs_revision", "max_iterations_reached", "failed"])
def test_nothing_posted_unless_rubric_satisfied(github_calls, result):
    calls, _ = github_calls
    msg = _mod.post_review("o/r", "7", HEAD, "tok", result, "# Review")
    assert "rubric not met" in msg
    assert calls == []


def test_nothing_posted_without_review_file(github_calls):
    calls, _ = github_calls
    assert "not found" in _mod.post_review("o/r", "7", HEAD, "tok", "satisfied", None)
    assert calls == []


@pytest.mark.parametrize("leak", ["/workspace/RegEngine/x.py", "see /mnt/session/outputs", "/tmp/a", "/home/user"])
def test_nothing_posted_when_review_leaks_sandbox_path(github_calls, leak):
    calls, _ = github_calls
    msg = _mod.post_review("o/r", "7", HEAD, "tok", "satisfied", f"fail at {leak}")
    assert "sandbox path" in msg
    assert calls == []


@pytest.mark.parametrize("ok", ["services/ingestion/app/workspace/x.py", "docs/tmp/notes.md", "https://example.com/home/x"])
def test_relative_and_url_paths_are_not_leaks(github_calls, ok):
    assert _mod.post_review("o/r", "7", HEAD, "tok", "satisfied", f"see {ok}") is None


def test_stale_head_is_not_reviewed(github_calls):
    calls, state = github_calls
    state["head"] = "b" * 40
    assert _mod.post_review("o/r", "7", HEAD, "tok", "satisfied", "# Review") is None
    assert [c.get_method() for c in calls] == ["GET"]


def _post_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("PR_NUMBER", "7")
    monkeypatch.setenv("HEAD_SHA", HEAD)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("REVIEW_DIR", str(tmp_path))


def test_post_command_posts_saved_review(github_calls, monkeypatch, tmp_path):
    calls, _ = github_calls
    _post_env(monkeypatch, tmp_path)
    (tmp_path / "review.md").write_text("# Review\nok", encoding="utf-8")
    (tmp_path / "result.txt").write_text("satisfied", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        _mod.post()
    assert exc.value.code is None
    assert json.loads(calls[-1].data)["body"] == "# Review\nok"


def test_post_command_refuses_without_saved_result(github_calls, monkeypatch, tmp_path):
    calls, _ = github_calls
    _post_env(monkeypatch, tmp_path)
    (tmp_path / "review.md").write_text("# Review", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        _mod.post()
    assert "rubric not met" in exc.value.code
    assert calls == []


def test_unknown_command_exits_with_usage():
    with pytest.raises(SystemExit) as exc:
        _mod.main(["claude_gate_review.py", "both"])
    assert "usage" in exc.value.code


def test_workspace_header_sent_when_set(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_WORKSPACE_ID", "wrkspc_test")
    assert _mod.workspace_headers() == {"anthropic-workspace-id": "wrkspc_test"}


def test_no_workspace_header_when_unset(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_WORKSPACE_ID", raising=False)
    assert _mod.workspace_headers() == {}


def _files_api(monkeypatch, pages: list[list[dict]]):
    """Serve the PR files API one page at a time and record the pages asked for."""
    asked: list[str] = []

    def fake_github(method, path, token, body=None):
        asked.append(path)
        page = int(path.rsplit("page=", 1)[1])
        return pages[page - 1] if page <= len(pages) else []

    monkeypatch.setattr(_mod, "github", fake_github)
    return asked


def test_skill_files_found_by_new_and_old_name(monkeypatch):
    _files_api(
        monkeypatch,
        [[
            {"filename": "services/api.py"},
            {"filename": ".claude/skills/verify/SKILL.md"},
            {"filename": "docs/verify.md", "previous_filename": ".claude/skills/old/SKILL.md"},
        ]],
    )
    assert _mod.changed_skill_files("o/r", "1", "t") == [
        ".claude/skills/verify/SKILL.md",
        ".claude/skills/old/SKILL.md",
    ]


def test_no_skill_files_reads_every_page(monkeypatch):
    full = [{"filename": f"src/f{i}.py"} for i in range(100)]
    asked = _files_api(monkeypatch, [full, [{"filename": "README.md"}]])
    assert _mod.changed_skill_files("o/r", "1", "t") == []
    assert len(asked) == 2


def test_skills_elsewhere_do_not_count(monkeypatch):
    _files_api(monkeypatch, [[{"filename": "packages/x/.claude/skills/a/SKILL.md"}]])
    assert _mod.changed_skill_files("o/r", "1", "t") == []


def test_file_list_past_the_api_limit_is_unknown(monkeypatch):
    full = [{"filename": f"src/f{i}.py"} for i in range(100)]
    _files_api(monkeypatch, [full] * (_mod.FILES_PAGE_LIMIT + 1))
    assert _mod.changed_skill_files("o/r", "1", "t") is None


def test_run_refuses_without_starting_a_session(monkeypatch, tmp_path):
    for name, value in {
        "GITHUB_REPOSITORY": "o/r",
        "PR_NUMBER": "7",
        "HEAD_SHA": HEAD,
        "BASE_REF": "main",
        "REVIEW_DIR": str(tmp_path),
        "PR_GATE_READ_TOKEN": "t",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(_mod, "changed_skill_files", lambda *a: [".claude/skills/verify/SKILL.md"])
    # A session would need these; the refusal must return before reading them.
    for name in ("ANTHROPIC_API_KEY", "PR_GATE_AGENT_ID", "PR_GATE_ENV_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setitem(sys.modules, "anthropic", None)  # importing it would fail

    _mod.run()

    assert (tmp_path / "result.txt").read_text() == "skills_changed"
    assert "`.claude/skills/verify/SKILL.md`" in (tmp_path / "review.md").read_text()


class _SessionCreated(Exception):
    """Raised by the fake client so run() stops right after it starts the session."""


def test_run_starts_the_session_with_a_budget(monkeypatch, tmp_path):
    for name, value in {
        "GITHUB_REPOSITORY": "o/r",
        "PR_NUMBER": "7",
        "HEAD_SHA": HEAD,
        "BASE_REF": "main",
        "REVIEW_DIR": str(tmp_path),
        "PR_GATE_READ_TOKEN": "t",
        "PR_GATE_AGENT_ID": "agent_test",
        "PR_GATE_ENV_ID": "env_test",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(_mod, "changed_skill_files", lambda *a: [])
    created: list[dict] = []

    def create(**kwargs):
        created.append(kwargs)
        raise _SessionCreated

    client = type(sys)("client")
    client.beta = type(sys)("beta")
    client.beta.sessions = type(sys)("sessions")
    client.beta.sessions.create = create
    # run() imports anthropic only to build the client; a stub keeps the SDK out of the test.
    fake_sdk = type(sys)("anthropic")
    fake_sdk.Anthropic = lambda **_: client
    monkeypatch.setitem(sys.modules, "anthropic", fake_sdk)

    with pytest.raises(_SessionCreated):
        _mod.run()

    assert len(created) == 1
    budget = created[0]["budget"]
    assert budget["type"] == "limit"
    assert budget["max_list_cost"]["currency"] == "USD"
    # The amount is a string of whole cents: "200" is $2.00.
    assert budget["max_list_cost"]["amount"] == "200"


def test_refusal_is_postable_and_names_the_files(github_calls):
    calls, _ = github_calls
    body = _mod.skills_refusal(HEAD, [".claude/skills/verify/SKILL.md"])
    assert HEAD in body and "`.claude/skills/verify/SKILL.md`" in body
    assert _mod.post_review("o/r", "7", HEAD, "t", "skills_changed", body) is None
    assert json.loads(calls[-1].data)["event"] == "COMMENT"


def test_refusal_when_the_list_is_too_long():
    assert "too many files" in _mod.skills_refusal(HEAD, None)


class _NotFoundError(Exception):
    """Stands in for anthropic.NotFoundError; the SDK is not installed where these tests run."""


class _Download:
    def __init__(self, text: str):
        self._text = text

    def write_to_file(self, path: str) -> None:
        Path(path).write_text(self._text, encoding="utf-8")


class _FilesClient:
    """A client whose files API lists `listed` and answers each download from `downloads` in order."""

    def __init__(self, listed: list[str], downloads: list):
        self._listed = listed
        self._downloads = iter(downloads)
        self.list_calls = 0
        self.download_ids: list[str] = []
        self.beta = self
        self.files = self

    def list(self, scope_id, betas):
        self.list_calls += 1
        return type("Page", (), {"data": [type("F", (), {"filename": n, "id": f"file_{n}"}) for n in self._listed]})

    def download(self, file_id):
        self.download_ids.append(file_id)
        answer = next(self._downloads)
        if isinstance(answer, Exception):
            raise answer
        return _Download(answer)


@pytest.fixture
def no_sleep(monkeypatch):
    """Stub the SDK's error type and record sleeps instead of waiting."""
    monkeypatch.setitem(sys.modules, "anthropic", type(sys)("anthropic"))
    sys.modules["anthropic"].NotFoundError = _NotFoundError
    naps: list[float] = []
    monkeypatch.setattr(_mod.time, "sleep", naps.append)
    return naps


@pytest.fixture
def scratch(monkeypatch, tmp_path):
    """Send the script's temporary files to a directory the test can inspect."""
    monkeypatch.setattr(_mod.tempfile, "tempdir", str(tmp_path))
    return tmp_path


def test_download_is_retried_when_a_listed_file_is_not_served_yet(no_sleep):
    client = _FilesClient(["review.md"], [_NotFoundError("404"), "# Review\nok"])
    assert _mod.download_output(client, "sesn_1", "review.md") == "# Review\nok"
    assert client.download_ids == ["file_review.md", "file_review.md"]
    assert no_sleep == [2]


def test_download_gives_up_with_none_when_the_file_is_never_served(no_sleep):
    client = _FilesClient(["review.md"], [_NotFoundError("404")] * 5)
    assert _mod.download_output(client, "sesn_1", "review.md") is None
    assert len(client.download_ids) == 5
    assert client.list_calls == 5


def test_waits_only_between_attempts(no_sleep):
    client = _FilesClient(["review.md"], [_NotFoundError("404")] * 5)
    _mod.download_output(client, "sesn_1", "review.md")
    assert no_sleep == [2, 2, 2, 2]


def test_no_temporary_files_remain_after_a_download(no_sleep, scratch):
    client = _FilesClient(["review.md"], [_NotFoundError("404"), "# Review\nok"])
    assert _mod.download_output(client, "sesn_1", "review.md") == "# Review\nok"
    assert list(scratch.iterdir()) == []


def test_no_temporary_files_remain_when_the_file_is_never_served(no_sleep, scratch):
    client = _FilesClient(["review.md"], [_NotFoundError("404")] * 5)
    assert _mod.download_output(client, "sesn_1", "review.md") is None
    assert list(scratch.iterdir()) == []


def test_download_returns_none_when_the_file_is_never_listed(no_sleep):
    client = _FilesClient(["review.json"], [])
    assert _mod.download_output(client, "sesn_1", "review.md") is None
    assert client.download_ids == []
    assert client.list_calls == 5
    assert no_sleep == [2, 2, 2, 2]


def test_other_download_errors_are_not_swallowed(no_sleep):
    client = _FilesClient(["review.md"], [PermissionError("403")])
    with pytest.raises(PermissionError):
        _mod.download_output(client, "sesn_1", "review.md")
    assert no_sleep == []


def test_run_exits_with_a_message_when_the_review_cannot_be_downloaded(monkeypatch, tmp_path):
    for name, value in {
        "GITHUB_REPOSITORY": "o/r",
        "PR_NUMBER": "7",
        "HEAD_SHA": HEAD,
        "BASE_REF": "main",
        "REVIEW_DIR": str(tmp_path),
        "PR_GATE_READ_TOKEN": "t",
        "PR_GATE_AGENT_ID": "agent_1",
        "PR_GATE_ENV_ID": "env_1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("PR_GATE_SMOKE_TEST", raising=False)

    class _Client:
        def __init__(self, **kwargs):
            self.beta = self
            self.sessions = self

        def create(self, **kwargs):
            return type("Session", (), {"id": "sesn_1"})

    sdk = type(sys)("anthropic")
    sdk.Anthropic = _Client
    monkeypatch.setitem(sys.modules, "anthropic", sdk)
    monkeypatch.setattr(_mod, "changed_skill_files", lambda *a: [])
    monkeypatch.setattr(_mod.signal, "signal", lambda *a: None)
    monkeypatch.setattr(_mod, "drain", lambda *a: "satisfied")
    monkeypatch.setattr(_mod, "download_output", lambda *a: None)

    with pytest.raises(SystemExit) as exc:
        _mod.run()

    assert "review.md not found" in exc.value.code
    assert not (tmp_path / "review.md").exists()


class _APIError(Exception):
    """Stands in for anthropic.APIError, the base class of the SDK's request errors."""


class _GateClient:
    """The Managed Agents calls run() makes outside the event stream: it creates one session and may delete it.

    It is shaped like the SDK client where these tests depend on it. with_options() exists only on the
    client and returns a copy with its own retry count. sessions.delete() takes the SDK's parameters,
    so a misspelt keyword is a TypeError here as it would be in the workflow.
    """

    def __init__(self, review_dir: Path, delete_error: Exception | None, max_retries: int = 2, copied_from=None):
        self.max_retries = max_retries  # the SDK's default is 2
        self._review_dir = review_dir
        self._delete_error = delete_error
        # A copy records into the same lists as the client it was made from.
        self.deleted: list[str] = copied_from.deleted if copied_from else []
        self.delete_options: list[dict] = copied_from.delete_options if copied_from else []
        self.saved_at_delete: list[list[str]] = copied_from.saved_at_delete if copied_from else []
        self.beta = SimpleNamespace(sessions=SimpleNamespace(create=self._create, delete=self._delete))

    def with_options(self, *, max_retries: int) -> _GateClient:
        return _GateClient(self._review_dir, self._delete_error, max_retries, copied_from=self)

    def _create(self, **kwargs):
        return SimpleNamespace(id="sesn_1")

    def _delete(
        self,
        session_id,
        *,
        betas=None,
        workspace_id=None,
        extra_headers=None,
        extra_query=None,
        extra_body=None,
        timeout=None,
    ):
        self.deleted.append(session_id)
        # The retry count of the client the call was made through, and the timeout of the call.
        self.delete_options.append({"max_retries": self.max_retries, "timeout": timeout})
        # What run() had written to REVIEW_DIR when it asked for the delete.
        self.saved_at_delete.append(sorted(p.name for p in self._review_dir.iterdir()))
        if self._delete_error is not None:
            raise self._delete_error
        return SimpleNamespace(id=session_id, type="session_deleted")


@pytest.fixture
def gate_session(monkeypatch, tmp_path):
    """Set up run() past the event stream. Call it with the grader's result, the downloaded
    review.md (None when it is missing) and an optional delete error; it returns the fake client."""
    for name, value in {
        "GITHUB_REPOSITORY": "o/r",
        "PR_NUMBER": "7",
        "HEAD_SHA": HEAD,
        "BASE_REF": "main",
        "REVIEW_DIR": str(tmp_path),
        "PR_GATE_READ_TOKEN": "t",
        "PR_GATE_AGENT_ID": "agent_1",
        "PR_GATE_ENV_ID": "env_1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("PR_GATE_SMOKE_TEST", raising=False)
    monkeypatch.setattr(_mod, "changed_skill_files", lambda *a: [])
    monkeypatch.setattr(_mod.signal, "signal", lambda *a: None)

    def make(result: str | None, review: str | None, delete_error: Exception | None = None) -> _GateClient:
        client = _GateClient(tmp_path, delete_error)
        # run() imports anthropic only to build the client and to name its errors.
        sdk = type(sys)("anthropic")
        sdk.Anthropic = lambda **_: client
        sdk.APIError = _APIError
        monkeypatch.setitem(sys.modules, "anthropic", sdk)
        monkeypatch.setattr(_mod, "drain", lambda *a: result)
        monkeypatch.setattr(_mod, "download_output", lambda *a: review)
        return client

    return make


def test_run_deletes_the_session_once_the_review_is_saved(gate_session, tmp_path, capsys):
    client = gate_session("satisfied", "# Review\nok")

    _mod.run()

    assert client.deleted == ["sesn_1"]
    # Both files were on disk before the session that produced them was deleted.
    assert client.saved_at_delete == [["result.txt", "review.md"]]
    assert (tmp_path / "review.md").read_text(encoding="utf-8") == "# Review\nok"
    assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "satisfied"
    # One attempt with a 30-second timeout. The artifact upload waits for this call, and the SDK's
    # own retries sleep for as long as a Retry-After header asks.
    assert client.delete_options == [{"max_retries": 0, "timeout": 30}]
    lines = capsys.readouterr().out.splitlines()
    assert len([line for line in lines if "sesn_1 deleted" in line]) == 1
    assert not [line for line in lines if line.startswith("::warning::")]


@pytest.mark.parametrize("result", [None, "needs_revision", "max_iterations_reached", "failed"])
def test_run_keeps_the_session_when_the_rubric_is_not_met(gate_session, tmp_path, result):
    client = gate_session(result, "# Review")

    with pytest.raises(SystemExit) as exc:
        _mod.run()

    assert "rubric not met" in exc.value.code
    assert client.deleted == []
    assert not (tmp_path / "review.md").exists()


def test_run_keeps_the_session_when_the_review_is_missing(gate_session, tmp_path):
    client = gate_session("satisfied", None)

    with pytest.raises(SystemExit) as exc:
        _mod.run()

    assert "review.md not found" in exc.value.code
    assert client.deleted == []
    assert not (tmp_path / "review.md").exists()


def test_a_failed_delete_still_passes_the_run_with_the_review_saved(gate_session, tmp_path, capsys):
    client = gate_session("satisfied", "# Review\nok", delete_error=_APIError("500 internal error"))

    # run() returns normally: the step passes, so the artifact is uploaded and the post job runs.
    _mod.run()

    assert client.deleted == ["sesn_1"]
    assert (tmp_path / "review.md").read_text(encoding="utf-8") == "# Review\nok"
    assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "satisfied"
    # The delete was tried once, not retried.
    assert client.delete_options == [{"max_retries": 0, "timeout": 30}]
    # The leftover session is flagged in the Actions log so someone can delete it by hand.
    lines = capsys.readouterr().out.splitlines()
    warnings = [line for line in lines if line.startswith("::warning::")]
    assert len(warnings) == 1 and "sesn_1" in warnings[0]
    # The log must not also say that the session is gone.
    assert not [line for line in lines if "sesn_1 deleted" in line]
