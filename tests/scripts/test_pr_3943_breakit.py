"""Break-it tests for PR #3943: verify no bypass paths remain for engine review."""

import json
import shutil
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SHA = "b" * 40


def evaluate_gate(
    *, branch="remediation/test", engine=None, labels=None,
    permission="admin", author_association="OWNER",
):
    """Execute the engine-review-pass gate script with synthetic inputs."""
    script = yaml.safe_load((ROOT / ".github/workflows/pr-guards.yml").read_text())[
        "jobs"
    ]["engine-review-pass"]["steps"][0]["with"]["script"]
    
    reviews = []
    if engine:
        reviews.append({
            "id": 1,
            "state": "COMMENTED",
            "submitted_at": "2026-12-08T00:00:01Z",
            "author_association": author_association,
            "user": {"login": "synthetic-reviewer"},
            "body": f"REVIEW: PASS {engine} {SHA}",
        })
    
    payload = {
        "script": script,
        "permission": permission,
        "reviews": reviews,
        "current_labels": labels or [],
        "pr": {
            "number": 3943,
            "head": {"sha": SHA, "ref": branch},
            "labels": labels or [],
        },
        "events": [],
    }
    
    runner = r"""
const fs = require('node:fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const failures = [], statuses = [];
const core = {
  info() {},
  warning() {},
  error() {},
  setFailed(message) { failures.push(message); }
};
const rest = {
  repos: {
    createCommitStatus: async value => { statuses.push(value.state); },
    getCollaboratorPermissionLevel: async () => ({data: {permission: input.permission}}),
  },
  pulls: {get: async () => ({data: input.pr}), listReviews() {}},
  issues: {listEventsForTimeline() {}, listLabelsOnIssue() {}},
  actions: {listWorkflowRunsForRepo() {}},
};
const github = {
  rest,
  paginate: async fn => {
    if (fn === rest.pulls.listReviews) return input.reviews;
    if (fn === rest.issues.listEventsForTimeline) return input.events;
    if (fn === rest.issues.listLabelsOnIssue) return input.current_labels;
    if (fn === rest.actions.listWorkflowRunsForRepo) return [];
    throw new Error('Unexpected GitHub method in gate test');
  }
};
const context = {
  repo: {owner: 'regengine', repo: 'RegEngine'},
  payload: {pull_request: input.pr},
  runId: 1,
  workflow: 'PR Guards'
};
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
new AsyncFunction('github', 'core', 'context', input.script)(github, core, context)
  .then(() => console.log(JSON.stringify({failures, statuses})))
  .catch(error => { console.error(error.message); process.exitCode = 1; });
"""
    node = shutil.which("node")
    assert node, "Node is required to exercise the real workflow script"
    result = subprocess.run(
        [node, "-e", runner],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )
    return json.loads(result.stdout)


# Break-it test 1: Verify author-engine:warp label no longer bypasses review requirement
def test_warp_label_cannot_bypass_review():
    """An admin-applied author-engine:warp label must not waive review."""
    result = evaluate_gate(
        branch="remediation/test",
        engine=None,  # No review
        labels=[{"name": "author-engine:warp"}],
    )
    assert result["statuses"] == ["failure"], (
        "BREAK-IT FAILURE: author-engine:warp label allowed PR without review"
    )


def test_warp_label_cannot_allow_self_approval():
    """author-engine:warp with warp engine review must not pass."""
    result = evaluate_gate(
        branch="remediation/test",
        engine="warp",
        labels=[{"name": "author-engine:warp"}],
    )
    assert result["statuses"] == ["failure"], (
        "BREAK-IT FAILURE: author-engine:warp label allowed warp self-approval"
    )


# Break-it test 2: Verify only recognized branch prefixes work
def test_unrecognized_prefix_fails():
    """Branch without recognized engine prefix must fail."""
    result = evaluate_gate(branch="unknown/test", engine="claude")
    assert result["statuses"] == ["failure"], (
        "BREAK-IT FAILURE: unrecognized branch prefix was accepted"
    )


def test_no_prefix_fails():
    """Branch without slash prefix must fail."""
    result = evaluate_gate(branch="test-branch", engine="claude")
    assert result["statuses"] == ["failure"], (
        "BREAK-IT FAILURE: branch with no prefix was accepted"
    )


# Break-it test 3: Verify different-engine review requirement
def test_same_engine_review_fails():
    """Author engine cannot approve its own PR."""
    result = evaluate_gate(branch="claude/test", engine="claude")
    assert result["statuses"] == ["failure"], (
        "BREAK-IT FAILURE: same-engine review was accepted"
    )


def test_different_engine_review_passes():
    """Different engine review must pass the gate."""
    result = evaluate_gate(branch="claude/test", engine="gemini")
    assert result["statuses"] == ["success"], (
        "BREAK-IT FAILURE: different-engine review was rejected"
    )


# Break-it test 4: Verify no admin override paths
def test_admin_cannot_self_approve_via_label():
    """Admin applying label and reviewing should not create bypass."""
    result = evaluate_gate(
        branch="claude/test",
        engine="claude",
        labels=[{"name": "bypass-review"}],  # Made-up label
        permission="admin",
    )
    assert result["statuses"] == ["failure"], (
        "BREAK-IT FAILURE: admin was able to self-approve via label"
    )


# Break-it test 5: Verify ALLOWED_ENGINES set is non-empty and documented
def test_allowed_engines_are_documented():
    """Verify ALLOWED_ENGINES is defined and non-empty."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/pr-guards.yml").read_text())
    script = workflow["jobs"]["engine-review-pass"]["steps"][0]["with"]["script"]
    
    # Extract ALLOWED_ENGINES from script
    import re
    match = re.search(r'const ALLOWED_ENGINES = new Set\(\[(.*?)\]\)', script, re.DOTALL)
    assert match, "Could not find ALLOWED_ENGINES in script"
    
    engines_str = match.group(1)
    engines = [e.strip().strip('"').strip("'") for e in engines_str.split(",") if e.strip()]
    
    assert len(engines) > 0, "ALLOWED_ENGINES is empty - no valid branch prefixes"
    assert "claude" in engines, "claude must be in ALLOWED_ENGINES"
    assert "cursor" in engines, "cursor must be in ALLOWED_ENGINES"


# Break-it test 6: Verify case normalization works correctly
def test_case_normalization():
    """Case normalization should allow uppercase branch names to work."""
    # Script normalizes to lowercase, so CLAUDE/test should work same as claude/test
    result = evaluate_gate(branch="CLAUDE/test", engine="gemini")
    # Should pass because script converts CLAUDE to claude
    assert result["statuses"] == ["success"], (
        "BREAK-IT FAILURE: case normalization not working correctly"
    )
    
    # But same-engine review should still fail even with case variation
    result = evaluate_gate(branch="CLAUDE/test", engine="claude")
    assert result["statuses"] == ["failure"], (
        "BREAK-IT FAILURE: case variation allowed same-engine approval"
    )


if __name__ == "__main__":
    import sys
    
    tests = [
        ("author-engine:warp label bypass", test_warp_label_cannot_bypass_review),
        ("author-engine:warp self-approval", test_warp_label_cannot_allow_self_approval),
        ("unrecognized prefix rejection", test_unrecognized_prefix_fails),
        ("no-prefix rejection", test_no_prefix_fails),
        ("same-engine rejection", test_same_engine_review_fails),
        ("different-engine acceptance", test_different_engine_review_passes),
        ("admin override rejection", test_admin_cannot_self_approve_via_label),
        ("ALLOWED_ENGINES verification", test_allowed_engines_are_documented),
        ("case normalization check", test_case_normalization),
    ]
    
    print("Running PR #3943 break-it tests...\n")
    failed = []
    
    for name, test_fn in tests:
        try:
            test_fn()
            print(f"✓ {name}")
        except AssertionError as e:
            print(f"✗ {name}: {e}")
            failed.append(name)
        except Exception as e:
            print(f"✗ {name}: EXCEPTION: {e}")
            failed.append(name)
    
    print(f"\n{len(tests) - len(failed)}/{len(tests)} tests passed")
    
    if failed:
        print("\nFailed tests:")
        for name in failed:
            print(f"  - {name}")
        sys.exit(1)
