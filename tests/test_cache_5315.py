"""Offline 3x-ui cache checks. All API reads and the wall clock are synthetic."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import importlib.util
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import pytest


@pytest.fixture
def panel(monkeypatch):
    app = Path(__file__).resolve().parents[1] / "app"
    monkeypatch.syspath_prepend(str(app))
    spec = importlib.util.spec_from_file_location("config", app / "config.example.py")
    config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    monkeypatch.setitem(sys.modules, "config", config)
    from services import xui_api as api

    config.XUI_CACHE_SECONDS = 15
    config.XUI_INBOUND_CACHE_SECONDS = 60
    state = SimpleNamespace(
        api=api, now=2_000_000_000, calls=Counter(), client="mock",
        inbounds=[{"id": 1, "port": 443, "protocol": "VLESS", "settings": "{}"},
                  {"id": 2, "enable": False}], error="", hook=None,
    )

    def request(method, path, **kwargs):
        endpoint = path.removeprefix("panel/api/")
        state.calls[endpoint] += 1
        if state.error == endpoint:
            raise TimeoutError("mock timeout")
        rows = []
        if endpoint == "clients/list":
            rows = [{"email": state.client, "expiryTime": 0}]
        if endpoint == "inbounds/list":
            rows = deepcopy(state.inbounds)
        if state.hook:
            state.hook(endpoint)
        return {"success": True, "obj": rows}

    monkeypatch.setattr(api, "config", config)
    monkeypatch.setattr(api, "_CACHE", {})
    monkeypatch.setattr(api, "_INTERNAL_BASE_CACHE", {})
    monkeypatch.setattr(api, "request_json_sync", request)
    monkeypatch.setattr(api, "time", SimpleNamespace(time=lambda: state.now, monotonic=time.monotonic))
    return state


def test_repeated_dashboard_polls_use_one_inbound_list_per_refresh(panel):
    api = panel.api
    for _ in range(60):
        assert not api.fetch_snapshot_sync()["stale"]
        rows = api.fetch_inbounds_sync()
        assert rows == [{"id": 1, "enable": True, "port": 443, "protocol": "vless", "remark": "Inbound 1"}]
        rows[0]["id"] = 100
        panel.now += 5
    assert panel.calls["clients/list"] == panel.calls["inbounds/list"] == 20
    assert sum(panel.calls.values()) == 100


def test_ttl_force_invalidation_and_allowlist(panel):
    api = panel.api
    assert api.inbound_ids_sync() == [1]
    panel.inbounds = [{"id": 3}, {"id": 4}]
    panel.now += 59
    assert api.inbound_ids_sync() == [1]
    panel.now += 1
    assert api.inbound_ids_sync() == [3, 4]
    api.config.XUI_MANAGED_INBOUND_IDS = [3]
    assert api.inbound_ids_sync() == [3]
    panel.inbounds = [{"id": 4}]
    status = api.inbound_selection_status_sync(force=True)
    assert status["missing"] == [3] and status["selected"] == []
    panel.inbounds = [{"id": 3}]
    assert not api.fetch_snapshot_sync(force=True)["stale"]
    assert api.inbound_ids_sync() == [3]
    api.invalidate_snapshot_cache()
    assert not api.snapshot_cache_status()["cache_fresh"]
    panel.inbounds = []
    assert api.fetch_inbounds_sync() == []
    assert panel.calls["inbounds/list"] == 5


@pytest.mark.parametrize("age", [1, 7200])
def test_timeout_throttles_retries_but_never_makes_stale_data_fresh(panel, age):
    api = panel.api
    success = api.fetch_snapshot_sync()
    panel.now += age
    panel.error = "clients/list"
    assert api.fetch_snapshot_sync(force=True)["stale"]
    status = api.snapshot_cache_status()
    assert status["last_attempt_ts"] == panel.now
    assert status["ts"] == success["ts"] and status["cache_age_seconds"] == age
    assert status["stale"] and not status["cache_fresh"] and status["clients"] == success["clients"]
    for _ in range(50):
        assert api.fetch_and_sync()["stale"]
    assert panel.calls["clients/list"] == 2
    panel.error = ""
    panel.now += 15
    assert not api.fetch_snapshot_sync()["stale"]
    assert api.snapshot_cache_status()["cache_fresh"]


def test_first_failure_has_no_success_timestamp_and_force_can_recover(panel):
    api = panel.api
    panel.error = "clients/list"
    assert api.fetch_snapshot_sync()["stale"]
    status = api.snapshot_cache_status()
    assert not status["ts"] and not status["cache_fresh"] and status["cache_age_seconds"] is None
    panel.error = ""
    assert not api.fetch_snapshot_sync(force=True)["stale"]


@pytest.mark.parametrize("key", ["BASE_URL", "XUI_PANEL_URL", "XUI_INTERNAL_BASE_URL",
                                 "MASTER_API_TOKEN", "XUI_PASSWORD", "XUI_DB_PATH"])
def test_changed_panel_does_not_inherit_results_or_retry_window(panel, key):
    api = panel.api
    assert not api.fetch_snapshot_sync()["stale"]
    assert api.inbound_ids_sync() == [1]
    setattr(api.config, key, "changed")
    assert api.snapshot_cache_status()["clients"] == []
    panel.inbounds = [{"id": 3}]
    assert api.inbound_ids_sync() == [3]
    panel.error = "clients/list"
    assert api.fetch_snapshot_sync()["clients"] == []
    setattr(api.config, key, "another")
    panel.error = ""
    panel.client = "another"
    assert api.fetch_snapshot_sync()["clients"][0]["email"] == "another"


def test_auto_detected_url_is_scoped_to_settings(panel, monkeypatch):
    api = panel.api
    api.config.XUI_INTERNAL_BASE_URL = ""
    api.config.XUI_INTERNAL_AUTO_DETECT = True
    monkeypatch.setattr(api, "_db_xui_internal_base_url", lambda: "http://localhost/one")
    assert api._base_url() == "http://localhost/one"
    api.config.XUI_DB_PATH = "other"
    monkeypatch.setattr(api, "_db_xui_internal_base_url", lambda: "http://localhost/two")
    assert api._base_url() == "http://localhost/two"


def test_forced_timeout_never_reuses_previous_inbounds(panel):
    api = panel.api
    assert api.inbound_ids_sync() == [1]
    panel.error = "inbounds/list"
    with pytest.raises(TimeoutError):
        api.fetch_inbounds_sync(force=True)
    panel.error = ""
    panel.inbounds = [{"id": 9}]
    assert api.inbound_ids_sync() == [9]


def test_simultaneous_cold_inbound_reads_wait_for_one_result(panel):
    api = panel.api
    entered, finish = threading.Event(), threading.Event()

    def hold(endpoint):
        entered.set()
        assert finish.wait(5)

    panel.hook = hold
    with ThreadPoolExecutor(max_workers=24) as pool:
        jobs = [pool.submit(api.fetch_inbounds_sync) for _ in range(24)]
        assert entered.wait(5)
        finish.set()
        assert [job.result(timeout=5)[0]["id"] for job in jobs] == [1] * 24
    assert panel.calls["inbounds/list"] == 1


@pytest.mark.parametrize("snapshot", [True, False])
def test_invalidation_during_refresh_discards_late_results(panel, snapshot):
    api = panel.api
    entered, finish = threading.Event(), threading.Event()

    def hold(endpoint):
        if endpoint == "inbounds/list":
            entered.set()
            assert finish.wait(5)

    panel.hook = hold
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(api.fetch_snapshot_sync if snapshot else api.fetch_inbounds_sync)
        assert entered.wait(5)
        panel.hook = None
        api.invalidate_snapshot_cache()
        panel.inbounds = [{"id": 8}]
        try:
            assert api.inbound_ids_sync() == [8]
        finally:
            finish.set()
        if snapshot:
            assert job.result(timeout=5)["stale"]
        else:
            with pytest.raises(RuntimeError, match="сброшен"):
                job.result(timeout=5)
    assert api.inbound_ids_sync() == [8]
    assert api.snapshot_cache_status()["clients"] == []


def test_new_snapshot_uses_fresh_client_stats_even_when_selection_is_cached(panel):
    api = panel.api
    row = panel.inbounds[0]
    row["clientStats"] = [{"email": "mock", "up": 77}]
    assert api.fetch_snapshot_sync()["clients"][0]["up"] == 77
    row["clientStats"][0]["up"] = 99
    panel.now += 15
    assert api.fetch_snapshot_sync()["clients"][0]["up"] == 99
    assert api.inbound_ids_sync() == [1]
    assert panel.calls["inbounds/list"] == 2


def test_partial_metadata_never_replaces_selection_with_an_incomplete_list(panel):
    api = panel.api
    assert api.inbound_ids_sync() == [1]
    panel.inbounds = [{"id": 8}, {}]
    assert not api.inbound_selection_status_sync(force=True)["ok"]
    panel.inbounds = [{"id": 9}]
    assert api.inbound_ids_sync() == [9]


def test_cross_panel_control_and_subscription_caches_are_separate(panel, monkeypatch):
    api = panel.api
    monkeypatch.setattr(api, "_SUB_SETTINGS_CACHE", {})
    monkeypatch.setattr(api, "_CONTROL_CACHE", {})
    for n in range(1, 3):
        api.config.BASE_URL = f"https://panel-{n}.example.test"
        for _ in range(2):
            api.fetch_control_snapshot_sync()
            api.fetch_subscription_settings_sync()
        assert panel.calls["server/status"] == n
        assert panel.calls["setting/defaultSettings"] == n


def test_concurrent_refresh_and_menu_share_live_response_and_return_different_shapes(panel, monkeypatch):
    api = panel.api
    entered, waiter = threading.Event(), threading.Event()

    class WatchFuture(api.Future):
        def result(self, timeout=None):
            waiter.set()
            return super().result(timeout=timeout)

    def hold(endpoint):
        if endpoint == "inbounds/list":
            entered.set()
            assert waiter.wait(5)

    monkeypatch.setattr(api, "Future", WatchFuture)
    panel.hook = hold
    panel.inbounds[0]["clientStats"] = [{"email": "mock", "up": 42}]
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(api.fetch_snapshot_sync)
        assert entered.wait(5)
        for _ in range(20):
            assert api.fetch_snapshot_sync()["stale"]
        rows = api.fetch_inbounds_sync(force=True)
        assert "clientStats" not in rows[0] and "settings" not in rows[0]
        assert job.result(timeout=5)["clients"][0]["up"] == 42
    assert panel.calls["inbounds/list"] == panel.calls["clients/list"] == 1
