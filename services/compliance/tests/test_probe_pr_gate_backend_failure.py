"""TEMPORARY probe for PR #3958. Do not merge.

This test fails on purpose. It shows on GitHub that a failing backend
test, run by Backend CI inside PR Gate, makes the required
`PR Gate: Backend` check fail. The pull request that carries it is closed
once the result is recorded.
"""


def test_probe_backend_failure_reaches_pr_gate() -> None:
    raise AssertionError("deliberate failure: probe for PR #3958, do not merge")
