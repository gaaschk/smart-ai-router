"""Mac development isolation: keep tests off a locally installed GBrain.

Chat no longer calls GBrain; only the Memory tab's routes do. A real gbrain
takes seconds per call. Tests of those routes patch get_gbrain themselves.
tests/conftest.py loads this same fixture for every test.
"""

import pytest


@pytest.fixture(autouse=True)
def isolate_default_proxy_memory(monkeypatch):
    from smart_ai_router.api import gbrain_routes

    def unavailable():
        raise RuntimeError("gbrain is off in tests")

    monkeypatch.setattr(gbrain_routes, "get_gbrain", unavailable)
