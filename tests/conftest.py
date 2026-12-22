"""Shared pytest fixtures."""

import pytest

from smart_ai_router import profile_cache as _profile_cache
from smart_ai_router import settings as _settings
from smart_ai_router.api import gbrain_routes as _gbrain_routes


@pytest.fixture(autouse=True)
def _no_local_gbrain(monkeypatch):
    """Keep tests off a gbrain installed on this machine.

    Chat no longer calls gbrain; only the Memory tab's routes do. A real gbrain
    takes seconds per call. Tests of those routes patch get_gbrain themselves.
    """

    def unavailable():
        raise RuntimeError("gbrain is off in tests")

    monkeypatch.setattr(_gbrain_routes, "get_gbrain", unavailable)


@pytest.fixture(autouse=True)
def _reset_settings_store():
    """Unbind the global settings store around every test.

    settings.bind_store() sets a module-global that create_app() populates. Left
    bound, a store from one test would leak into another (and env-fallback tests
    would unexpectedly read a prior test's saved DB value). Reset before and
    after so each test starts from clean env → default resolution unless it
    binds its own store.
    """
    _settings.bind_store(None)
    _profile_cache.reset()
    yield
    _settings.bind_store(None)
    _profile_cache.reset()
