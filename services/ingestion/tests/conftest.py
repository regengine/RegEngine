"""Ensure ``services/ingestion`` is on sys.path so bare ``from app.X`` imports
resolve correctly when pytest collects from the repo root.

The root conftest.py provides a ``pytest_collectstart`` hook for this, but
``--import-mode=importlib`` can race ahead of the hook when conftest files are
imported.  Placing an explicit sys.path insert here runs at conftest-import
time, which is guaranteed to precede any test-module import in this directory.
"""

from __future__ import annotations

import sys
from contextlib import suppress
from pathlib import Path
from types import ModuleType

import pytest

_service_dir = str(Path(__file__).resolve().parents[1])  # services/ingestion
if _service_dir not in sys.path:
    sys.path.insert(0, _service_dir)

_shared_dir = str(Path(__file__).resolve().parents[2] / "shared")
_regengine_ingestion_dir = str(Path(_service_dir) / "regengine_ingestion")
_REAL_MODULES: dict[str, ModuleType] = {}
_MODULE_ROOTS = (
    ("app", _service_dir),
    ("shared", _shared_dir),
    ("regengine_ingestion", _regengine_ingestion_dir),
    ("redis", ""),
)


def _evict_module(name: str) -> None:
    """Remove a module and detach it from its parent package, if any."""
    sys.modules.pop(name, None)

    parent_name, _, child_name = name.rpartition(".")
    if not parent_name:
        return

    parent = sys.modules.get(parent_name)
    if parent is None or not hasattr(parent, child_name):
        return

    with suppress(AttributeError):
        delattr(parent, child_name)


def _bind_module(name: str, module: ModuleType) -> None:
    """Install a module into sys.modules and reattach it to its parent."""
    sys.modules[name] = module

    parent_name, _, child_name = name.rpartition(".")
    if not parent_name:
        return

    parent = sys.modules.get(parent_name)
    if parent is not None:
        setattr(parent, child_name, module)


def _remember_real_module(name: str, module: ModuleType | None, expected_root: str) -> bool:
    """Cache real service/shared modules so we can restore them after stubs."""
    mod_file = str(getattr(module, "__file__", "") or "")
    mod_spec = getattr(module, "__spec__", None)
    if module is None or mod_spec is None:
        return False
    if expected_root:
        try:
            Path(mod_file).resolve().relative_to(Path(expected_root).resolve())
        except (OSError, ValueError):
            return False
    _REAL_MODULES[name] = module
    return True


def _repair_package_links(prefix: str) -> None:
    """Reattach live submodules to their parent packages."""
    names = sorted(
        [k for k in sys.modules if k == prefix or k.startswith(f"{prefix}.")],
        key=lambda value: value.count("."),
    )
    for name in names:
        if "." not in name:
            continue
        parent_name, _, child_name = name.rpartition(".")
        parent = sys.modules.get(parent_name)
        child = sys.modules.get(name)
        if parent is not None and child is not None:
            setattr(parent, child_name, child)


def _purge_stale_modules() -> None:
    """Keep ingestion tests bound to the real ingestion ``app`` package.

    Some ingestion tests install synthetic ``app.*`` modules into sys.modules
    at import time. Those stubs are fine for the test module that created them,
    but they can poison later tests that expect the real ingestion package.
    We evict:
    - any ``app`` / ``shared`` module imported from outside the expected tree
    - synthetic stubs with no import spec
    """
    for prefix, expected_root in _MODULE_ROOTS:
        names = sorted(
            [k for k in sys.modules if k == prefix or k.startswith(f"{prefix}.")],
            key=lambda value: value.count("."),
            reverse=True,
        )
        for name in names:
            mod = sys.modules.get(name)
            if _remember_real_module(name, mod, expected_root):
                continue

            cached = _REAL_MODULES.get(name)
            if cached is not None:
                _bind_module(name, cached)
                continue

            _evict_module(name)

    for prefix, _expected_root in _MODULE_ROOTS:
        cached = _REAL_MODULES.get(prefix)
        if prefix not in sys.modules and cached is not None:
            _bind_module(prefix, cached)
        _repair_package_links(prefix)


_purge_stale_modules()


# ``app/authz.py`` is importable under both names. Each import is a separate
# module object with its own limiter.
_AUTHZ_MODULE_NAMES = ("app.authz", "services.ingestion.app.authz")
_AUTHZ_FILE = Path(_service_dir, "app", "authz.py")


def _loaded_authz_modules() -> list[ModuleType]:
    """Return the real ``app/authz.py`` modules that are imported right now."""
    loaded = []
    for name in _AUTHZ_MODULE_NAMES:
        module = sys.modules.get(name)
        mod_file = getattr(module, "__file__", None)
        if not isinstance(mod_file, str):
            continue  # not imported, or a stub
        with suppress(OSError, ValueError):
            if Path(mod_file).resolve() == _AUTHZ_FILE:
                loaded.append(module)
    return loaded


@pytest.fixture(autouse=True)
def _isolated_auth_failure_limiter():
    """Give each test its own auth-failure budget.

    ``app.authz`` blocks a client after ``_AUTH_FAIL_MAX`` failed
    authentications within ``_AUTH_FAIL_WINDOW`` seconds. Every ``TestClient``
    request comes from the client ``testclient``, and with a reachable
    ``REDIS_URL`` the count lives in Redis. All tests, all xdist workers and
    any other run inside the window would then share one budget, and a test
    that expects 401 gets 429 for failures it did not cause.

    The replacement is a real ``BruteForceLimiter`` with the product's
    thresholds, so a test can still spend the whole budget and see 429. A
    test module's own fixture that sets ``_auth_limiter`` runs after this one
    and wins. ``test_auth_failure_limiter_isolation.py`` fails if this stops
    working.

    Uses its own MonkeyPatch for the reason given in
    ``services/ingestion/conftest.py``.
    """
    modules = _loaded_authz_modules()
    if not modules:
        yield
        return

    from shared.rate_limit import BruteForceLimiter

    limiter = BruteForceLimiter(
        namespace="ingestion_auth_fail",
        max_failures=modules[0]._AUTH_FAIL_MAX,
        window_seconds=modules[0]._AUTH_FAIL_WINDOW,
        # A placeholder client skips the constructor's Redis lookup, which
        # would open a connection and send a PING for every test.
        redis_client=object(),
    )
    limiter._redis = None  # count in this process only

    with pytest.MonkeyPatch.context() as patch:
        for module in modules:
            patch.setattr(module, "_auth_limiter", limiter)
        yield


def pytest_runtest_setup(item):  # type: ignore[no-untyped-def]
    _purge_stale_modules()
