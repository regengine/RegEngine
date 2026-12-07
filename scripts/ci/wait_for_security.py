"""Fail-closed wait for security workflows on one exact commit and event."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from urllib.parse import urlencode

WORKFLOWS = ("security.yml", "supply-chain.yml")


def latest_result(runs: list[dict], sha: str, event: str) -> str:
    """Never let an older success override a newer failed or pending attempt."""
    matching = [run for run in runs if run.get("head_sha") == sha and run.get("event") == event]
    if not matching:
        return "pending"
    latest = max(matching, key=lambda run: (int(run["id"]), int(run.get("run_attempt", 1))))
    if latest.get("status") != "completed":
        return "pending"
    return "success" if latest.get("conclusion") == "success" else "failure"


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
                ["gh", "api", f"repos/{repository}/actions/workflows/{workflow}/runs?{query}"],
                capture_output=True, text=True, timeout=45, check=False,
            )
            if result.returncode:
                raise RuntimeError(f"Cannot establish security status for {workflow}")
            states[workflow] = latest_result(json.loads(result.stdout)["workflow_runs"], args.sha, args.event)
        print(json.dumps(states), flush=True)
        if "failure" in states.values():
            return 1
        if all(state == "success" for state in states.values()):
            return 0
        time.sleep(min(30, max(0, deadline - time.monotonic())))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
