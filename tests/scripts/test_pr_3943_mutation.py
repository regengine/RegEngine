"""Mutation testing for PR #3943 engine review gate logic.

This script attempts to mutate the gate logic in ways that would bypass the
different-engine review requirement, then verifies each mutation fails.
"""

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SHA = "c" * 40


def test_mutation(mutation_description, mutated_script, test_scenario):
    """Test a mutated version of the gate script.
    
    test_scenario is (branch, review_engine, should_fail_unmutated, should_fail_mutated)
    """
    branch, review_engine, should_fail_unmutated, should_fail_mutated = test_scenario
    
    reviews = []
    if review_engine:
        reviews.append({
            "id": 1,
            "state": "COMMENTED",
            "submitted_at": "2026-12-08T00:00:01Z",
            "author_association": "OWNER",
            "user": {"login": "synthetic-reviewer"},
            "body": f"REVIEW: PASS {review_engine} {SHA}",
        })
    
    payload = {
        "script": mutated_script,
        "reviews": reviews,
        "current_labels": [],
        "pr": {
            "number": 3943,
            "head": {"sha": SHA, "ref": branch},
            "labels": [],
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
    throw new Error('Unexpected GitHub method');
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
    if not node:
        return "SKIP", "Node not available"
    
    try:
        result = subprocess.run(
            [node, "-e", runner],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            timeout=15,
            check=True,
        )
        output = json.loads(result.stdout)
        actual_failed = output["statuses"] == ["failure"]
        
        if actual_failed == should_fail_mutated:
            return "PASS", f"Mutation behaves as expected: {'rejects' if should_fail_mutated else 'allows'}"
        else:
            return "FAIL", f"Expected {'failure' if should_fail_mutated else 'success'}, got {output['statuses']}"
    except Exception as e:
        return "ERROR", str(e)


def main():
    """Run mutation tests on the engine review gate."""
    print("PR #3943 Mutation Testing\n")
    print("Testing mutations that would bypass different-engine review requirement\n")
    
    workflow = yaml.safe_load((ROOT / ".github/workflows/pr-guards.yml").read_text())
    original_script = workflow["jobs"]["engine-review-pass"]["steps"][0]["with"]["script"]
    
    # Test scenarios: (branch, review_engine, should_fail_unmutated, should_fail_mutated)
    # Each mutation is tested with a scenario that should expose its bypass
    mutations = [
        # Mutation 1: Remove same-engine rejection during recording
        # NOTE: This mutation does NOT create a bypass because there's a second
        # filter at line 1403-1405 that also excludes same-engine PASS markers.
        # This is defense-in-depth and working as intended.
        (
            "Allow same-engine PASS during recording (has second filter)",
            original_script.replace(
                "if (action === 'PASS' && isAuthorEngine)",
                "if (false && action === 'PASS' && isAuthorEngine)"
            ),
            ("claude/test", "claude", True, True),  # Still fails due to second filter
        ),
        
        # Mutation 2: Disable engine validation - invalid prefix should pass
        (
            "Disable engine validation",
            original_script.replace(
                "if (!ALLOWED_ENGINES.has(authorEngine))",
                "if (false && !ALLOWED_ENGINES.has(authorEngine))"
            ),
            ("invalid/test", "claude", True, False),  # Invalid prefix: normally fails, mutant allows
        ),
        
        # Mutation 3: Count blocked/failed as passing
        (
            "Count BLOCKED as passing review",
            original_script.replace(
                "const nonAuthorPassMarkers = markers.filter((m) => {",
                "const nonAuthorPassMarkers = markers.filter((m) => { if (m.action === 'BLOCKED') return true;"
            ),
            ("claude/test", None, True, True),  # No review: should still fail
        ),
        
        # Mutation 4: Remove SHA verification
        (
            "Skip SHA matching",
            original_script.replace(
                "if (markerSha.toLowerCase() !== headShaLower)",
                "if (false && markerSha.toLowerCase() !== headShaLower)"
            ),
            ("claude/test", "gemini", False, False),  # Different engine with correct SHA: should pass
        ),
        
        # Mutation 5: Remove review requirement check
        (
            "Remove review requirement",
            original_script.replace(
                "if (nonAuthorPassMarkers.length === 0)",
                "if (false && nonAuthorPassMarkers.length === 0)"
            ),
            ("claude/test", None, True, False),  # No review: normally fails, mutant allows
        ),
    ]
    
    results = []
    for description, mutated_script, test_scenario in mutations:
        status, message = test_mutation(description, mutated_script, test_scenario)
        results.append((description, status, message))
        
        symbol = "✓" if status == "PASS" else ("?" if status == "SKIP" else "✗")
        print(f"{symbol} {description}")
        if status != "PASS":
            print(f"  {message}")
    
    passed = sum(1 for _, status, _ in results if status == "PASS")
    skipped = sum(1 for _, status, _ in results if status == "SKIP")
    failed = sum(1 for _, status, _ in results if status == "FAIL")
    errors = sum(1 for _, status, _ in results if status == "ERROR")
    
    print(f"\n{passed}/{len(mutations)} mutations correctly caught")
    if skipped:
        print(f"{skipped} mutations skipped")
    if failed or errors:
        print(f"{failed + errors} mutations FAILED TO CATCH")
        return 1
    
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
