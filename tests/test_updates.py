"""The Update button's side of the image updater (deploy/update.sh).

The app never installs anything: it reads what the updater noted and leaves a
request file for it.
"""

from __future__ import annotations

import warnings

import pytest
from fastapi.testclient import TestClient

from smart_ai_router import updates


@pytest.fixture
def updir(tmp_path, monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_UPDATE_DIR", str(tmp_path))
    monkeypatch.setenv("SMART_ROUTER_VERSION", "aaaaaaa")
    return tmp_path


def test_newer_image_is_offered(updir):
    (updir / "latest").write_text("bbbbbbb\n")
    s = updates.source_update_status()
    assert (s["ok"], s["update_available"], s["behind"]) == (True, True, 1)
    assert (s["local"], s["remote"]) == ("aaaaaaa", "bbbbbbb")


def test_same_version_is_up_to_date(updir):
    (updir / "latest").write_text("aaaaaaa\n")
    s = updates.source_update_status()
    assert s["ok"] is True and s["update_available"] is False


def test_unknown_latest_is_not_ok(updir):
    s = updates.source_update_status()
    assert s["ok"] is False and s["update_available"] is False


def test_source_install_says_updates_are_not_managed(monkeypatch):
    monkeypatch.delenv("SMART_ROUTER_UPDATE_DIR", raising=False)
    for out in (updates.source_update_status(), updates.apply_source_update()):
        assert out["ok"] is False and "not managed" in out["detail"]


def test_apply_leaves_a_request_and_marks_updating(updir):
    (updir / "latest").write_text("bbbbbbb\n")
    out = updates.apply_source_update()
    assert out["ok"] is True and out["instance"] == updates.INSTANCE
    assert (updir / "request").exists()
    assert updates.source_update_status()["state"] == "updating"


def test_status_endpoint_carries_state_and_instance(updir, monkeypatch):
    from smart_ai_router.api.app import create_app
    from smart_ai_router.facade import CapabilityRouter
    from smart_ai_router.store.sqlite_store import SqliteStore

    monkeypatch.delenv("SMART_ROUTER_API_KEYS", raising=False)
    (updir / "status").write_text("failed: x\n")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        client = TestClient(create_app(CapabilityRouter(store=SqliteStore(":memory:"))))

    body = client.get("/api/updates?fetch=false").json()
    assert body["state"] == "failed: x"
    assert body["instance"] == updates.INSTANCE
