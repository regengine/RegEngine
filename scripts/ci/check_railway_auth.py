"""Fail fast when the Railway deploy token cannot reach the deploy target.

Read-only: one GraphQL query for the project's environment and service IDs.
It deploys nothing and changes nothing. The token and the IDs are read from
the environment and never written to output.

Only a definite verdict fails the run: a missing secret, a token Railway
refuses, or IDs that do not belong together. When Railway cannot be asked
(network error, edge block, 5xx) the check warns and passes, because the
deploy step itself still fails on a bad token and an outage of this probe
must not block a production deploy.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

API_URL = "https://backboard.railway.com/graphql/v2"
QUERY = "query($id:String!){project(id:$id){id environments{edges{node{id}}} services{edges{node{id}}}}}"
REQUIRED = (
    "RAILWAY_API_TOKEN",
    "RAILWAY_PROJECT_ID",
    "RAILWAY_ENVIRONMENT_ID",
    "RAILWAY_SERVICE_ID",
)


class Inconclusive(Exception):
    """Railway gave no verdict on the token."""


def _ids(project: dict, key: str) -> set[str]:
    collection = project.get(key)
    edges = collection.get("edges") if isinstance(collection, dict) else None
    if not isinstance(edges, list):
        # A missing or null list says nothing about membership. Only a list
        # Railway actually returned (an empty one included) can show a mismatch.
        raise Inconclusive("Railway API returned the project without its %s" % key)
    ids = set()
    for edge in edges:
        node = edge.get("node") if isinstance(edge, dict) else None
        node_id = node.get("id") if isinstance(node, dict) else None
        if not isinstance(node_id, str) or not node_id:
            # One unreadable entry could be the ID being looked for.
            raise Inconclusive("Railway API returned a malformed entry in the project's %s" % key)
        ids.add(node_id)
    return ids


def evaluate(status: int, body: object, environment_id: str, service_id: str) -> str | None:
    """Return None when the token reaches the target, else the reason it does not.

    Raises Inconclusive when the answer says nothing about the token.
    """
    if status == 401:
        return (
            "Railway rejected RAILWAY_API_TOKEN (HTTP 401). Replace the secret with a valid account or workspace token."
        )
    if status != 200 or not isinstance(body, dict):
        # Includes an edge block (HTTP 403, non-JSON body), which is not a token verdict.
        raise Inconclusive("Railway API answered HTTP %d without a usable body" % status)
    errors = body.get("errors") or []
    project = (body.get("data") or {}).get("project")
    if errors or not isinstance(project, dict):
        messages = "; ".join(str(e.get("message", "unknown error")) for e in errors if isinstance(e, dict))
        lowered = messages.lower()
        if "not authorized" in lowered:
            return (
                "Railway rejected RAILWAY_API_TOKEN (Not Authorized). The token is revoked, expired, "
                "or cannot see the project. Replace the secret with a valid account or workspace token."
            )
        if "project not found" in lowered:
            return "Railway found no project for RAILWAY_PROJECT_ID (Project not found)."
        # Any other GraphQL error (a transient execution error, say) is not a
        # verdict on the token or the IDs.
        raise Inconclusive("Railway API returned no project: %s" % (messages or "no error message"))
    if environment_id not in _ids(project, "environments"):
        return "RAILWAY_ENVIRONMENT_ID is not an environment of the project in RAILWAY_PROJECT_ID."
    if service_id not in _ids(project, "services"):
        return "RAILWAY_SERVICE_ID is not a service of the project in RAILWAY_PROJECT_ID."
    return None


def fetch(token: str, project_id: str, timeout: int = 30) -> tuple[int, object]:
    request = urllib.request.Request(
        API_URL,
        data=json.dumps({"query": QUERY, "variables": {"id": project_id}}).encode(),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            # Railway's edge refuses urllib's default agent (HTTP 403, error 1010).
            "User-Agent": "regengine-deploy-preflight",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https URL
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, None


def main() -> int:
    missing = [name for name in REQUIRED if not os.environ.get(name)]
    if missing:
        print("::error::Railway deployment secrets are missing: " + " ".join(missing))
        return 1
    try:
        status, body = fetch(os.environ["RAILWAY_API_TOKEN"], os.environ["RAILWAY_PROJECT_ID"])
        problem = evaluate(status, body, os.environ["RAILWAY_ENVIRONMENT_ID"], os.environ["RAILWAY_SERVICE_ID"])
    except Exception as error:  # noqa: BLE001 - nothing raised here is a verdict on the token
        # Network errors, a response cut off mid-read (http.client.IncompleteRead,
        # ConnectionResetError), a malformed body: none of them says the token
        # is bad, so none may block the deploy. Verdicts are returned, not raised.
        detail = str(error) if isinstance(error, Inconclusive) else type(error).__name__
        print("::warning::Could not check the Railway token (%s). Continuing; the deploy step still tests it." % detail)
        return 0
    if problem:
        print("::error::" + problem)
        return 1
    print("Railway token can read the deploy project, environment and service.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
