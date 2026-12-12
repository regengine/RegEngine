# RegEngine Agent Guide

## Mission

RegEngine is a pre-production FSMA 204 traceability application. Agent work should strengthen the production spine:

```text
ingest -> normalize -> validate -> persist evidence -> export
```

If a change does not protect or improve that spine, mark it as experimental, docs-only, or out of scope.

## Workspace Map

- `repo/` (`~/Projects/RegEngine/repo`) is the production RegEngine application
  repository and the default target for all work.
- The directories beside it under `~/Projects/RegEngine/` are **git worktrees off
  this same repo**, plus `_archive/` (snapshots and backups, reference only) and
  `docs/` (founder/investor material). Many live worktrees exist across five
  locations. Read `~/Projects/RegEngine/AGENTS.md` for the map, and run
  `git worktree list` before editing so you know which checkout you are in.
- The Inflow Lab simulator lives at `~/inflow-lab` (github.com/regengine/inflow-lab),
  **not** beside this repo. A second checkout sits at
  `~/Projects/conductor/repos/inflow-lab`. Do not mix Inflow Lab code into
  `repo/` unless the task explicitly asks for an integration.

## Source Of Truth

Read these before large changes:

- `README.md`
- `REPO_PURPOSE.md`
- `ARCHITECTURE.md`
- `CANONICAL_OWNERSHIP.md`
- `docs/specs/FSMA_204_MVP_SPEC.md`
- `frontend/package.json` for frontend commands
- `.github/copilot-instructions.md` for editor-agent guidance

## Agent Roles

Only three agent roles are supported:

- `planner`: read-only research, path checks, and implementation plans.
- `implementer`: small scoped code or documentation changes.
- `security_review`: review for auth, tenant isolation, secrets, database fallback, logging, and deploy risk.

Use plain work lanes such as backend, frontend, security, QA, infra, or docs when triaging tasks. These are labels, not bot identities.

## Working Rules

- Verify files and commands before acting. Do not follow stale paths from old audit docs.
- Do not invent `.agent/` or `.agents/` directories to satisfy old instructions. Current agent specs live in `.github/agents/`.
- The legacy `regengine.swarm` autonomous runtime is archived under `docs/archive/retired-topology/swarm/` (2026-10-30) and is not importable. Do not restore it without an issue and an owner.
- Prefer existing patterns from nearby service/frontend code.
- Keep diffs small and tied to the assigned lane.
- Preserve tenant isolation, audit evidence, and schema validation on ingestion paths.
- Use `python3`, not `python`, in local commands unless a virtual environment explicitly provides `python`.
- Use `npm` in `frontend/`; `package-lock.json` is checked in.
- The repo has no `Makefile`, so do not suggest `make` commands.
- Agents do not decide product direction. They execute scoped engineering tasks against the FSMA production spine.

## Review Markers

`Engine Review Pass` is a required check. It reads `REVIEW:` markers from pull request reviews only, never from comments.

- A marker is one line, alone, in a review body: `REVIEW: <PASS|BLOCKED|FAIL> <engine> <full 40-char head SHA>`. A verdict without the engine and the SHA is not a marker, so `REVIEW: BLOCKED` on its own does not block.
- A PR merges only after a different engine posts a `PASS` marker. A `BLOCKED` or `FAIL` marker blocks it. For each engine, its latest marker for the current head is the one that counts.
- The gate counts a marker only if the review's author is an owner, member or collaborator of the repository and `<engine>` is in `ALLOWED_ENGINES` in the `engine-review-pass` job of `.github/workflows/pr-guards.yml`.
- Post the marker as a review: `gh api repos/regengine/RegEngine/pulls/<n>/reviews -f event=COMMENT -f body='REVIEW: PASS <engine> <sha>'`, or `gh pr review <n> --comment --body-file <file>` for a longer body. A marker in a comment is not read, so a blocking comment does not block.
- Do not post a marker under an engine name that is not yours. The author engine's own PASS is ignored. A push changes the SHA, so the marker must be posted again.

## Jev Sidecar

Consult TypeSafe Jev alongside the user's requests.

- When a request contains a judgment (which of these, is this true, how much), run `scripts/jev_ask.py` and report Jev's answer and confidence next to your own.
- Run it with a Python that has `requirements.lock` installed. In Claude Code sessions that is `venv/bin/python`.
- Follow `.claude/skills/jev-sidecar/SKILL.md` for when to ask, what never to send, and how to report.
- It needs `TYPESAFE_API_KEY` in the environment. Without the key the script exits 2 and sends nothing: say so once and continue.

## TypeSafe Skill

`.claude/skills/typesafe-ai/` holds TypeSafe's own agent skill for building on its API, copied unmodified from `typesafe-ai/skills` (plugin 0.6.2, commit `302eea6`). It is written for any application. Where it differs from a rule of this repository, the repository rule wins. These differences are known:

- **Request payloads stay out of logs.** The skill says to expose or log the exact request payload. Do not log it: the payload holds the state, and `services/shared/jev/client.py` logs metadata only (purpose, model, request id, latency, token usage, question count). Do not set `TYPESAFE_LOG_LEVEL=debug` on a deployed environment: the SDK then logs request bodies.
- **Secrets and customer data are never sent.** The skill says to ask the user for permission and disclose the data before sending test requests. Permission does not lift the **Never send** list in `.claude/skills/jev-sidecar/SKILL.md`. That list covers every request an agent session sends to TypeSafe, test requests included. It covers images too: do not send a photo or scan of a customer's label, shipping document or upload. The list also covers an example of a wrong answer shared with the TypeSafe team: do not put anything from the list in it. Sidecar questions follow the Jev Sidecar section above and need no separate go-ahead. Any other test request needs the user's go-ahead first, as the skill says.
- **A sidecar `--choice` keeps its no-match option.** The skill prefers a companion Noul over a "none of the above" option. In sidecar questions, give every `--choice` an `unclear` or `none_of_these` option, as the sidecar skill says.
- **A sidecar `--noul` reads as yes from 0.50.** The skill suggests 0.7 and 0.3 as thresholds. In sidecar replies, report yes when p(yes) is 0.50 or more, as `scripts/jev_ask.py` prints it.
- **The state holds only what the call site allows.** The skill says to give Jev what a person would look at, such as the full thread and names. Product code sends only what the docstring of the module that builds the state says may leave the process. For CSV uploads, that is "What leaves the process" in `docs/engineering/JEV_HEADER_MAPPING.md`. Build the state only from the tenant-scoped record, as `services/shared/jev/client.py` says. A sidecar state is the smallest state the question needs, and never the user's messages word for word.
- **A failed call falls back.** The skill says to surface a failed call as an error, not as an answer. In product code a failed call raises `JevUnavailable`, and the caller takes its deterministic path, so ingestion never blocks on Jev. In the sidecar, exit code 3 means: say "Jev unavailable (<reason>)" once and continue.
- **Confidence bands stay as written.** The skill says confidence is rarely the gate. The CSV apply policy in `services/shared/jev/header_mapping.py` gates on confidence, and nothing is applied below 0.85. Sidecar replies read confidence with the bands in the sidecar skill.

Before installing a newer copy of the skill, read its text against these rules and against the sidecar skill.

## Secrets

- Never ask the user to paste a key, token or password into chat, and never print, log or commit one.
- To put a secret on Railway (RegEngine production or staging), send the user the RegEngine Key Drop page: https://claude.ai/artifact/83mnC2gozimcQ87KJFLAFt. It writes from their browser to Railway through their own Railway connector, so the agent never receives the value. The Railway dashboard (Variables → New Variable) is the other direct path.
- After a secret is on Railway, ask the user to seal it (Variables → ⋯ → Seal). A sealed value reaches the app but cannot be read back through the UI or the API.
- Keys for agent sessions (for example `TYPESAFE_API_KEY` for `scripts/jev_ask.py`, or `LLAMA_CLOUD_API_KEY` for `scripts/extract_document.py`) go in the claude.ai cloud environment settings: the environment menu in the session title bar → Edit → Environment variables. A new session picks them up.
- Use one key per place (production, staging, agent sessions) so each can be revoked alone. A key that appeared in chat, a log or git history is exposed: revoke it and issue a new one.
- Verify a secret by its name or its effect, never by reading its value. For Jev, that is the `jev_configured ... key_present=` line in the deploy log. For LlamaIndex Extract, it is the `document_extract_configured ... key_present=` line.

## Verification

Choose the smallest useful verification for the changed surface:

```bash
python3 -m pytest services/ingestion/tests -q --no-cov
python3 -m pytest services/admin/tests -q --no-cov
cd frontend && npm run lint
cd frontend && npm run test:run
cd frontend && npm run build
```

`frontend/` has no `typecheck` script. Use `npm run lint` (eslint + design-lint)
and `npm run build` for type errors. Full script list is in
`frontend/package.json`.

Some integration tests require PostgreSQL, Redis, Neo4j, Docker, or live services. If a command is blocked by local infrastructure or secrets, say so explicitly.

A merge to `main` deploys Railway production and staging about a minute after the commit, and Vercel Production about two minutes after it. Each Railway deploy runs `alembic upgrade head` at container start, so a merged migration changes the production database then. A backend change is live only once `/health` reports its SHA in `.build.commit_sha` (see "Deploying the backend by CLI"). A CLI backend deploy goes through `scripts/railway_deploy.sh`, never a bare `railway up`. `.github/workflows/deploy.yml` runs only on `workflow_dispatch`, and its dispatches on 2026-10-29 and 2026-12-08 failed because Railway rejected the `RAILWAY_API_TOKEN` secret (`Unauthorized`).

## Deploying the backend by CLI

The Railway service `RegEngine` runs in two environments. Both deploy on every merge to `main`:

- **staging** (`regengine-staging.up.railway.app`) has a GitHub source: `regengine/RegEngine`, branch `main`. Railway deploys it on every merge to `main`, migrations included.
- **production** (`regengine-production.up.railway.app`) has the same GitHub source, so Railway deploys it on every merge to `main` too, migrations included, without waiting for CI. `.github/workflows/deploy.yml` is a second, manual path to it (`workflow_dispatch`; the operator must pass confirm=deploy-prod).

A CLI deploy of production from a checkout uses:

```bash
scripts/railway_deploy.sh
```

- Run it from a clean checkout whose HEAD is on `origin/main`. It refuses a dirty tree or an unmerged HEAD; `--allow-unmerged` overrides the second check on purpose.
- It stamps the HEAD SHA into `build-sha.txt` for the upload only and restores the tracked placeholder afterwards. Never commit a real SHA into that file.
- It runs `railway up --ci` with the service and environment from `RAILWAY_SERVICE_ID` / `RAILWAY_ENVIRONMENT_ID`, or from the linked project in `railway status`, plus `--project` when `RAILWAY_PROJECT_ID` is set, and attaches the message `<commit subject> @<short sha>`.
- Run it from the primary checkout, not a git worktree: `railway up` cannot index a checkout whose `.git` is a file, and the script refuses one.
- The default health URL belongs to one target: project RegEngine-Prod, environment production, service RegEngine, as `railway status` reports them. For anything else (an id picked by hand, or another linked project, environment or service) set `BACKEND_URL` to that target's public https URL; the script refuses otherwise, because the production default could pass while the real target never served the upload.
- It then polls `${BACKEND_URL:-https://regengine-production.up.railway.app}/health` for up to 900 s and exits non-zero unless `.build.commit_sha` equals the SHA it shipped. Quote that line, not the upload, when reporting that a change is live.
- Never run a bare `railway up`: the image it ships cannot say which commit it is, and `/health` answers `build.commit_sha: null`. The older `scripts/deploy_railway.sh` pushes `main`, which deploys production as any merge does, and it does not check which commit is serving; do not use it.
- Deploying is a production action. Do it only when Christopher asks for that deploy.

Merging a pull request to `main`, and turning on auto-merge for one, are production deploys too, because Railway deploys every merge. An agent does either only when Christopher asks for that merge.
