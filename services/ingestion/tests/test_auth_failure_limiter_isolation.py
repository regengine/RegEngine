"""Each ingestion test gets its own auth-failure budget.

``app.authz`` blocks a client after ``_AUTH_FAIL_MAX`` failed authentications
within ``_AUTH_FAIL_WINDOW`` seconds, and every ``TestClient`` request comes
from the client ``testclient``. When ``REDIS_URL`` is reachable the product
limiter counts in Redis, so without isolation every test, every xdist worker
and every run inside the same window would spend one shared budget. When this
file was added, one full run of the suite used 12 of the 15 failures, and in a
second run started right after it four tests that expect 401 got 429.

The autouse fixture ``_isolated_auth_failure_limiter`` in ``conftest.py`` gives
each test a fresh in-process limiter. These tests fail if it stops doing so.
"""

from __future__ import annotations

import app.authz as authz
import pytest
from fastapi import HTTPException

import services.ingestion.app.authz as prod_path_authz

# Not ``testclient``: if isolation is ever lost, the budget this file spends
# must not be the one the rest of the suite depends on.
_PROBE_CLIENT = "auth-limiter-isolation-probe"


@pytest.mark.parametrize(
    "authz_module",
    [authz, prod_path_authz],
    ids=["app.authz", "services.ingestion.app.authz"],
)
def test_limiter_counts_in_this_process_only(authz_module):
    """Both import paths of the module hold a limiter no other process shares."""
    assert authz_module._get_auth_limiter().is_redis_backed is False


def test_a_test_can_spend_its_whole_budget():
    """The limiter is still the real one: enough failures block the client."""
    for _ in range(authz._AUTH_FAIL_MAX):
        authz._record_auth_failure(_PROBE_CLIENT)

    with pytest.raises(HTTPException) as blocked:
        authz._check_auth_rate_limit(_PROBE_CLIENT)
    assert blocked.value.status_code == 429


def test_the_next_test_starts_with_a_full_budget():
    """Runs after the test above, which left this client blocked."""
    authz._check_auth_rate_limit(_PROBE_CLIENT)  # must not raise


def test_product_builds_its_own_limiter_when_none_is_installed(monkeypatch):
    """The fixture always installs a limiter, so nothing else in the suite
    runs the code that builds the product's own."""
    from shared.rate_limit import BruteForceLimiter  # the class authz resolves at call time

    # Built without Redis: this test must not reach the shared counter either.
    monkeypatch.setattr(BruteForceLimiter, "_try_connect_redis", staticmethod(lambda: None))
    monkeypatch.setattr(authz, "_auth_limiter", None)

    limiter = authz._get_auth_limiter()

    assert isinstance(limiter, BruteForceLimiter)
    assert limiter._key("testclient") == "ingestion_auth_fail:testclient"
    assert limiter.max_failures == authz._AUTH_FAIL_MAX
    assert limiter.window_seconds == authz._AUTH_FAIL_WINDOW
    assert authz._get_auth_limiter() is limiter  # built once, then reused
