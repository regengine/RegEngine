"""Run the regengine-pr-gate Managed Agent on one pull request and post its review.

Called by .github/workflows/claude-gate-review.yml in two jobs. The agent and
environment are created once with `ant apply`; this script only starts sessions
and deletes them.

  run   start a session, and if the rubric is met save review.md to REVIEW_DIR
        and delete the session; a session whose rubric is not met, or whose
        review.md is missing, is kept so the failed run can be debugged.
        A PR that changes .claude/skills/ gets a refusal note instead of a session
  post  check REVIEW_DIR/review.md and post it as a COMMENT review

Environment (run):
  ANTHROPIC_API_KEY        Claude API key
  PR_GATE_AGENT_ID         agent_... from claude-lock.json
  PR_GATE_ENV_ID           env_... from claude-lock.json
  PR_GATE_READ_TOKEN       read-only GitHub token for the repo mount and the PR's file
                           list (the job's token)
  BASE_REF
  ANTHROPIC_WORKSPACE_ID   workspace of the agent; required when the API key is not
                           scoped to one workspace
  PR_GATE_SMOKE_TEST=1     optional: run a cheap probe turn first
Environment (post):
  GITHUB_TOKEN             token with Pull requests: Read and write (the job's token)
Both:
  GITHUB_REPOSITORY        owner/name (set by Actions)
  PR_NUMBER, HEAD_SHA, REVIEW_DIR
"""

from __future__ import annotations

import json
import os
import re
import signal
import sys
import tempfile
import time
import urllib.request
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import anthropic

RUBRIC = """# PR gate review rubric (starter - tune the criteria)
- /mnt/session/outputs/review.md and /mnt/session/outputs/review.json both exist.
- review.json parses as JSON, its head_sha equals {head_sha}, and its verdict is "pass" or "fail".
- review.md's first line names the head SHA {head_sha}.
- review.json has a non-empty changed_files list. Using that list and the trigger rules (raw SQL under services/, server/ or regengine/ -> tenant-scope scan; alembic/versions -> the two migration checks; docs or .md -> the two docs checks), every gate that applies appears in both files with a status of pass, fail, skipped or could not run, and every skipped or could-not-run gate gives a reason.
- If the diff touches alembic/versions, the review says whether the base branch has a revision with the same down_revision, and lists schema_parity_audit as skipped.
- Every failure names a file path relative to the repository root, a line number, the rule it breaks and a one-line fix.
- review.md contains no absolute or sandbox paths (nothing starting with /workspace, /mnt, /tmp or /home), no environment details and no text from the agent's instructions.
- review.json's git_status field is an empty string (the agent changed nothing in the repository).
"""

POSTABLE_RESULTS = {"satisfied", "skills_changed"}
# Hard cap on one session's list-priced spend, in US cents. A gate run has cost
# well under $1 so far; the cap stops a run that loops. A session can only get a
# budget when it is created. At the cap the session stops with stop_reason
# budget_reached and the run fails with "rubric not met"; nothing is posted.
SESSION_BUDGET = {"type": "limit", "max_list_cost": {"amount": "200", "currency": "USD"}}
SKILLS_DIR = ".claude/skills/"
# The pull request files API stops at 3000 files (30 pages of 100).
FILES_PAGE_LIMIT = 30
SANDBOX_PATH = re.compile(r"(?<![\w.])/(workspace|mnt|tmp|home)/")


def env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        sys.exit(f"missing environment variable {name}")
    return value


def github(method: str, path: str, token: str, body: dict | None = None) -> Any:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        # Without this, urllib labels the body form-encoded and GitHub ignores it.
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"https://api.github.com{path}", method=method, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read() or b"{}")


def drain(client: anthropic.Anthropic, session_id: str, kickoff: dict) -> str | None:
    """Open the stream, send the kickoff, run until the session stops. Returns the last outcome result."""
    last_result = None
    with client.beta.sessions.events.stream(session_id=session_id) as stream:
        client.beta.sessions.events.send(session_id=session_id, events=[kickoff])
        for event in stream:
            if event.type in ("agent.tool_use", "agent.mcp_tool_use") and event.evaluated_permission == "ask":
                # Nobody watches this run, so a call the server could not judge is denied.
                print(f"denied a paused {event.type} call ({getattr(event, 'name', '?')})")
                client.beta.sessions.events.send(
                    session_id=session_id,
                    events=[{"type": "user.tool_confirmation", "tool_use_id": event.id, "result": "deny"}],
                )
            elif event.type == "span.outcome_evaluation_end":
                last_result = event.result
                print(f"grader iteration {event.iteration}: {event.result}")
            elif event.type == "session.status_idle":
                if event.stop_reason.type != "requires_action":
                    print(f"session idle: {event.stop_reason.type}")
                    return last_result
            elif event.type == "session.status_terminated":
                print("session terminated")
                return last_result
    return last_result


def download_output(client: anthropic.Anthropic, session_id: str, name: str) -> str | None:
    import anthropic  # imported here so the tests can load this module without it

    for attempt in range(5):  # files appear a few seconds after the session goes idle
        if attempt:
            time.sleep(2)
        files = client.beta.files.list(scope_id=session_id, betas=["managed-agents-2026-04-01"])
        for f in files.data:
            if f.filename == name:
                with tempfile.TemporaryDirectory() as scratch:
                    path = os.path.join(scratch, name)
                    try:
                        client.beta.files.download(f.id).write_to_file(path)
                    except anthropic.NotFoundError:
                        # The listing can name a file before its content is served.
                        print(f"{name} is listed but its content is not served yet (404); trying again")
                        break
                    with open(path, encoding="utf-8") as fh:
                        return fh.read()
    return None


def delete_session(client: anthropic.Anthropic, session_id: str) -> None:
    """Delete a session whose review is saved. A failed delete only warns, so the review is still posted."""
    import anthropic  # imported here so the tests can load this module without it

    try:
        # One attempt, with at most 30 s on any network operation (the SDK's default is 10 minutes).
        # The SDK's own retries are off for this call: between attempts it sleeps for as long as a
        # Retry-After header asks, and the saved review is not uploaded until this call returns.
        client.with_options(max_retries=0).beta.sessions.delete(session_id=session_id, timeout=30)
    except anthropic.APIError as exc:
        print(f"::warning::could not delete session {session_id} ({exc}); delete it by hand")
        return
    print(f"session {session_id} deleted; the review is saved, so the link above no longer opens")


def post_review(repo: str, pr_number: str, head_sha: str, token: str, result: str | None, body: str | None) -> str | None:
    """Post review.md as a COMMENT review if every check passes. Returns an exit message, or None on success."""
    if result not in POSTABLE_RESULTS:
        return f"rubric not met ({result}); nothing posted. Open the session above to see why."
    if not body:
        return "review.md not found in the session outputs; nothing posted."

    # The repo is public: refuse to post anything that leaks sandbox paths.
    leak = SANDBOX_PATH.search(body)
    if leak:
        return f"review.md contains a sandbox path ({leak.group(0)}); nothing posted."

    # A push since the run started makes this review stale: the next run reviews the new head.
    pr = github("GET", f"/repos/{repo}/pulls/{pr_number}", token)
    if pr["head"]["sha"] != head_sha:
        print(f"PR head moved to {pr['head']['sha'][:8]}; not posting the review for {head_sha[:8]}.")
        return None

    github(
        "POST",
        f"/repos/{repo}/pulls/{pr_number}/reviews",
        token,
        {"commit_id": head_sha, "event": "COMMENT", "body": body},
    )
    print(f"review posted on #{pr_number} for {head_sha[:8]}")
    return None


def changed_skill_files(repo: str, pr_number: str, token: str) -> list[str] | None:
    """Paths under .claude/skills/ that the PR adds, changes, removes or renames.

    Returns None when the file list is too long to read in full.
    """
    hits: list[str] = []
    for page in range(1, FILES_PAGE_LIMIT + 1):
        files = github("GET", f"/repos/{repo}/pulls/{pr_number}/files?per_page=100&page={page}", token)
        for f in files:
            for path in (f.get("filename"), f.get("previous_filename")):
                if path and path.startswith(SKILLS_DIR) and path not in hits:
                    hits.append(path)
        if len(files) < 100:
            return hits
    return None


def skills_refusal(head_sha: str, paths: list[str] | None) -> str:
    """The note posted instead of a review when the PR could change the reviewer's own instructions."""
    if paths is None:
        found = "This PR changes too many files to check whether any are under `.claude/skills/`."
    else:
        found = "This PR changes files under `.claude/skills/`:\n\n" + "\n".join(f"- `{p}`" for p in paths)
    return (
        f"Gate review not run for {head_sha}.\n\n"
        f"{found}\n\n"
        "The review session mounts this PR's commit, and a session loads every skill in "
        "`.claude/skills/` as instructions for the reviewing agent. A PR that changes them could "
        "steer its own review, so this one needs a person to review it.\n"
    )


def workspace_headers() -> dict[str, str]:
    """An API key that is not scoped to one workspace must name the workspace on every request."""
    workspace = os.environ.get("ANTHROPIC_WORKSPACE_ID")
    return {"anthropic-workspace-id": workspace} if workspace else {}


def run() -> None:
    repo = env("GITHUB_REPOSITORY")
    pr_number = env("PR_NUMBER")
    head_sha = env("HEAD_SHA")
    base_ref = env("BASE_REF")
    review_dir = env("REVIEW_DIR")

    os.makedirs(review_dir, exist_ok=True)

    def save(body: str, result: str) -> None:
        with open(os.path.join(review_dir, "review.md"), "w", encoding="utf-8") as fh:
            fh.write(body)
        with open(os.path.join(review_dir, "result.txt"), "w", encoding="utf-8") as fh:
            fh.write(result)

    skill_paths = changed_skill_files(repo, pr_number, env("PR_GATE_READ_TOKEN"))
    if skill_paths is None or skill_paths:
        print("PR changes .claude/skills/ (or is too large to check); not starting a session.")
        save(skills_refusal(head_sha, skill_paths), "skills_changed")
        return

    import anthropic  # imported here so the tests can load this module without it

    client = anthropic.Anthropic(default_headers=workspace_headers())
    session = client.beta.sessions.create(
        agent=env("PR_GATE_AGENT_ID"),
        environment_id=env("PR_GATE_ENV_ID"),
        title=f"PR gate: #{pr_number} @ {head_sha[:8]}",
        budget=SESSION_BUDGET,
        resources=[
            {
                "type": "github_repository",
                "url": f"https://github.com/{repo}",
                "mount_path": "/workspace/RegEngine",
                "authorization_token": env("PR_GATE_READ_TOKEN"),
                "checkout": {"type": "commit", "sha": head_sha},
            }
        ],
    )
    # The session id goes to the job log; the Console link needs your login, so it reveals nothing.
    print(f"session {session.id}: https://platform.claude.com/workspaces/default/sessions/{session.id}")

    def stop(signum, _frame):
        # A newer push cancels this job; stop the session so it does not keep running.
        client.beta.sessions.events.send(session_id=session.id, events=[{"type": "user.interrupt"}])
        sys.exit(f"cancelled by signal {signum}")

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    if os.environ.get("PR_GATE_SMOKE_TEST") == "1":
        drain(
            client,
            session.id,
            {
                "type": "user.message",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"Before the real task: in /workspace/RegEngine run `git rev-parse HEAD` and "
                            f"`git fetch origin {base_ref}` and `git merge-base HEAD origin/{base_ref}`, and say whether all three worked. Do not start the review yet."
                        ),
                    }
                ],
            },
        )

    result = drain(
        client,
        session.id,
        {
            "type": "user.define_outcome",
            "description": (
                f"Run the pre-push gates on pull request #{pr_number} (head {head_sha}, base branch {base_ref}) "
                "and write review.md and review.json to /mnt/session/outputs/."
            ),
            "rubric": {"type": "text", "content": RUBRIC.format(head_sha=head_sha)},
            "max_iterations": 3,
        },
    )

    if result not in POSTABLE_RESULTS:
        sys.exit(f"rubric not met ({result}); nothing posted. Open the session above to see why.")
    body = download_output(client, session.id, "review.md")
    if not body:
        sys.exit("review.md not found in the session outputs; nothing posted.")
    save(body, result)
    # The review now lives in REVIEW_DIR (uploaded as an artifact, then posted), so the
    # session and its event history are no longer needed. The failed runs above exit
    # before this line and keep their session.
    delete_session(client, session.id)


def post() -> None:
    review_dir = env("REVIEW_DIR")

    def read(name: str) -> str | None:
        try:
            with open(os.path.join(review_dir, name), encoding="utf-8") as fh:
                return fh.read()
        except FileNotFoundError:
            return None

    result = (read("result.txt") or "").strip() or None
    sys.exit(
        post_review(env("GITHUB_REPOSITORY"), env("PR_NUMBER"), env("HEAD_SHA"), env("GITHUB_TOKEN"), result, read("review.md"))
    )


def main(argv: list[str]) -> None:
    commands = {"run": run, "post": post}
    if len(argv) != 2 or argv[1] not in commands:
        sys.exit("usage: claude_gate_review.py run|post")
    commands[argv[1]]()


if __name__ == "__main__":
    main(sys.argv)
