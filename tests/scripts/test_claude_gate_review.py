"""Tests for scripts/claude_gate_review.py: what it posts to GitHub, and when it refuses."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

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
