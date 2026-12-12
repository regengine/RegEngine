"""Execute the actual engine gate script against in-memory GitHub responses."""

import json
import shutil
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SHA = "a" * 40


def evaluate(
    *, labels=True, current_labels=None, permission="admin", engine="claude",
    branch="remediation/test", events=None,
):
    script = yaml.safe_load((ROOT / ".github/workflows/pr-guards.yml").read_text())[
        "jobs"
    ]["engine-review-pass"]["steps"][0]["with"]["script"]
    review = {
        "id": 1, "state": "COMMENTED", "submitted_at": "2026-12-01T00:00:01Z",
        "author_association": "OWNER", "user": {"login": "synthetic-reviewer"},
        "body": f"REVIEW: PASS {engine} {SHA}",
    }
    payload = {
        "script": script, "permission": permission, "reviews": [review] if engine else [],
        "current_labels": [{"name": "author-engine:warp"}] if (
            labels if current_labels is None else current_labels
        ) else [],
        "pr": {"number": 3938, "head": {"sha": SHA, "ref": branch},
               "labels": [{"name": "author-engine:warp"}] if labels else []},
        "events": events if events is not None else [{
            "id": 1, "event": "labeled", "label": {"name": "author-engine:warp"},
            "actor": {"login": "synthetic-admin"}, "created_at": "2026-12-01T00:00:00Z",
        }],
    }
    runner = r"""
const fs = require('node:fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const failures = [], statuses = [];
const core = {info() {}, warning() {}, error() {}, setFailed(message) { failures.push(message); }};
const rest = {
  repos: {
    createCommitStatus: async value => { statuses.push(value.state); },
    getCollaboratorPermissionLevel: async () => ({data: {permission: input.permission}}),
  },
  pulls: {get: async () => ({data: input.pr}), listReviews() {}},
  issues: {listEventsForTimeline() {}, listLabelsOnIssue() {}},
  actions: {listWorkflowRunsForRepo() {}},
};
const github = {rest, paginate: async fn => {
  if (fn === rest.pulls.listReviews) return input.reviews;
  if (fn === rest.issues.listEventsForTimeline) return input.events;
  if (fn === rest.issues.listLabelsOnIssue) return input.current_labels;
  if (fn === rest.actions.listWorkflowRunsForRepo) return [];
  throw new Error('Unexpected GitHub method in gate test');
}};
const context = {repo: {owner: 'regengine', repo: 'RegEngine'}, payload: {pull_request: input.pr},
                 runId: 1, workflow: 'PR Guards'};
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
new AsyncFunction('github', 'core', 'context', input.script)(github, core, context)
  .then(() => console.log(JSON.stringify({failures, statuses})))
  .catch(error => { console.error(error.message); process.exitCode = 1; });
"""
    node = shutil.which("node")
    assert node, "Node is required to exercise the real workflow script"
    result = subprocess.run(
        [node, "-e", runner], input=json.dumps(payload), text=True,
        capture_output=True, timeout=15, check=True,
    )
    return json.loads(result.stdout)


def test_label_cannot_bypass_branch_prefix_requirement():
    """Labels cannot stand in for a recognized engine prefix in the branch name."""
    assert evaluate()["statuses"] == ["failure"]
    assert evaluate(labels=False, current_labels=True)["statuses"] == ["failure"]


def test_label_does_not_waive_review_or_allow_self_approval():
    """Labels cannot waive the independent review requirement."""
    assert evaluate(engine=None)["statuses"] == ["failure"]
    assert evaluate(engine="warp")["statuses"] == ["failure"]


def test_label_with_insufficient_permission_fails():
    """Non-admin label application does not change gate behavior."""
    assert evaluate(permission="write")["statuses"] == ["failure"]
    assert evaluate(events=[])["statuses"] == ["failure"]


def test_branch_prefix_policy_unaffected_by_labels():
    """The branch prefix policy continues to work as designed."""
    assert evaluate(labels=False)["statuses"] == ["failure"]
    assert evaluate(labels=False, branch="claude/test", engine="claude")["statuses"] == ["failure"]
    assert evaluate(labels=False, branch="claude/test", engine="gemini")["statuses"] == ["success"]


def test_removed_label_cannot_grant_bypass():
    """A label that was removed cannot grant any bypass."""
    event = {
        "id": 2, "event": "unlabeled", "label": {"name": "author-engine:warp"},
        "actor": {"login": "synthetic-admin"}, "created_at": "2026-12-01T00:00:02Z",
    }
    assert evaluate(events=[event])["statuses"] == ["failure"]
    assert evaluate(labels=True, current_labels=False)["statuses"] == ["failure"]


def test_label_does_not_reclassify_recognized_branch_author():
    """Labels cannot override a recognized branch prefix."""
    assert evaluate(branch="claude/test", engine="claude")["statuses"] == ["failure"]
    assert evaluate(branch="claude/test", engine="gemini")["statuses"] == ["success"]
