"""Shared pytest fixtures."""

import pytest

# Keeps tests off a gbrain installed on this machine (autouse).
from scripts.offline_test_isolation import isolate_default_proxy_memory  # noqa: F401
from smart_ai_router import profile_cache as _profile_cache
from smart_ai_router import settings as _settings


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
