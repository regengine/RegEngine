"""Fail-closed wait for security workflows on one exact commit and event."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

WORKFLOWS = ("security.yml", "supply-chain.yml")


def _attempt_started_at(run: dict) -> datetime | None:
    """GitHub's run_started_at is the latest attempt's clock, unlike run ID."""
    try:
        # REST workflow-run.run_started_at resets on rerun. Missing/naive
        # timestamps do not establish an ordering and must not clear a gate.
        value = datetime.fromisoformat(run["run_started_at"].replace("Z", "+00:00"))
        if value.tzinfo is None:
            return None
        return value.astimezone(timezone.utc)
    except (KeyError, TypeError, AttributeError, ValueError):
        return None


def latest_result(runs: list[dict], sha: str, event: str) -> str:
    """Never let an older success override a newer failed or pending attempt."""
    matching = [run for run in runs if run.get("head_sha") == sha and run.get("event") == event]
    if not matching:
        return "pending"
    # A queued rerun may not have its new start time yet. Waiting for every
    # matching active execution is conservative and prevents a stale timestamp
    # on an older run ID from hiding a newly requested attempt.
    by_id = {}
    for run in matching:
        previous = by_id.get(run["id"])
        if previous is None or int(run.get("run_attempt", 1)) >= int(previous.get("run_attempt", 1)):
            by_id[run["id"]] = run
    matching = list(by_id.values())
    if any(run.get("status") != "completed" for run in matching):
        return "pending"
    started = [_attempt_started_at(run) for run in matching]
    if any(moment is None for moment in started):
        return "pending"
    latest_start = max(started)
    latest = [run for run, moment in zip(matching, started) if moment == latest_start]
    # Equal timestamps cannot justify choosing a success over a failure.
    return "success" if all(run.get("conclusion") == "success" for run in latest) else "failure"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--event", required=True, choices=("pull_request", "push", "merge_group"))
    parser.add_argument("--timeout", type=int, default=7200)
    args = parser.parse_args()
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        parser.error("GITHUB_REPOSITORY must name the repository")
    if not re.fullmatch(r"[0-9a-f]{40}", args.sha) or not 1 <= args.timeout <= 7200:
        parser.error("A full commit SHA and timeout between 1 and 7200 seconds are required")

    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        states = {}
        for workflow in WORKFLOWS:
            query = urlencode({"head_sha": args.sha, "event": args.event, "per_page": 100})
            # gh reads authentication from the environment; never copy tokens
            # to command arguments, output, or artifacts.
            result = subprocess.run(
                ["gh", "api", "--paginate", "--slurp",
                 f"repos/{repository}/actions/workflows/{workflow}/runs?{query}"],
                capture_output=True, text=True, timeout=45, check=False,
            )
            if result.returncode:
                raise RuntimeError(f"Cannot establish security status for {workflow}")
            pages = json.loads(result.stdout)
            runs = [run for page in pages for run in page["workflow_runs"]]
            if any(page["total_count"] > len(runs) for page in pages):
                raise RuntimeError(f"Incomplete workflow history for {workflow}")
            states[workflow] = latest_result(runs, args.sha, args.event)
        print(json.dumps(states), flush=True)
        if "failure" in states.values():
            return 1
        if all(state == "success" for state in states.values()):
            return 0
        time.sleep(min(30, max(0, deadline - time.monotonic())))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
