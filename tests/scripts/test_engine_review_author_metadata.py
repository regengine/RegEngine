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


def test_admin_metadata_accepts_warp_only_with_an_independent_approved_engine():
    assert evaluate()["statuses"] == ["success"]


def test_warp_metadata_does_not_waive_review_or_allow_warp_self_approval():
    assert evaluate(engine=None)["statuses"] == ["failure"]
    assert evaluate(engine="warp")["statuses"] == ["failure"]


def test_non_admin_or_unattributed_author_label_fails_closed():
    assert evaluate(permission="write")["statuses"] == ["failure"]
    assert evaluate(events=[])["statuses"] == ["failure"]


def test_missing_metadata_keeps_existing_branch_policy():
    assert evaluate(labels=False)["statuses"] == ["failure"]
    assert evaluate(labels=False, branch="claude/test", engine="claude")["statuses"] == ["failure"]
    assert evaluate(labels=False, branch="claude/test", engine="gemini")["statuses"] == ["success"]


def test_stale_warp_label_cannot_override_a_later_removal():
    event = {
        "id": 2, "event": "unlabeled", "label": {"name": "author-engine:warp"},
        "actor": {"login": "synthetic-admin"}, "created_at": "2026-12-01T00:00:02Z",
    }
    assert evaluate(events=[event])["statuses"] == ["failure"]


def test_warp_metadata_does_not_reclassify_an_already_recognized_author():
    assert evaluate(branch="claude/test", engine="claude")["statuses"] == ["failure"]
    assert evaluate(branch="claude/test", engine="gemini")["statuses"] == ["success"]


def test_rerun_reads_admin_label_added_after_original_event():
    assert evaluate(labels=False, current_labels=True)["statuses"] == ["success"]
    assert evaluate(labels=False, current_labels=True, permission="write")["statuses"] == ["failure"]


def test_rerun_rejects_label_removed_after_original_event():
    assert evaluate(labels=True, current_labels=False)["statuses"] == ["failure"]
