"""Unit tests for Phase 2 performance optimizations:

1. AitherBrowser HTTP offload (AITHER_BROWSER_URL) instead of local Playwright Chromium.
2. Viewer-gated idle pause (SHADOWBROKER_IDLE_PAUSE_S) for GDELT, LiveUAMap, and CCTV.
3. SHADOWBROKER_MESH_TOR_ENABLED=false guard to stop dead .onion SOCKS5 retry churn.
"""

from __future__ import annotations

import builtins
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

import main
from services import config as sb_config
from services import data_fetcher
from services import liveuamap_scraper as scraper
from services import liveuamap_settings as lua_settings
from services.fetchers import _store
from services.fetchers import geo as geo_fetcher
from services.mesh import mesh_swarm_runtime


class _FakeResp:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        return self._payload


@pytest.fixture(autouse=True)
def _reset_phase2_state(monkeypatch: pytest.MonkeyPatch):
    """Reset module-level circuit breaker and viewer idle state between tests."""
    scraper._record_browser_success()
    _store.reset_viewer_activity()
    monkeypatch.delenv("AITHER_BROWSER_URL", raising=False)
    monkeypatch.delenv("AITHER_BROWSER_TOKEN", raising=False)
    monkeypatch.delenv("AITHER_BROWSER_ENGINE", raising=False)
    monkeypatch.delenv("SHADOWBROKER_IDLE_PAUSE_S", raising=False)
    monkeypatch.delenv("SHADOWBROKER_MESH_TOR_ENABLED", raising=False)
    yield
    scraper._record_browser_success()
    _store.reset_viewer_activity()


# ---------------------------------------------------------------------------
# 1. AitherBrowser HTTP offload (AITHER_BROWSER_URL)
# ---------------------------------------------------------------------------


def test_aither_browser_url_validation(monkeypatch: pytest.MonkeyPatch):
    assert lua_settings.aither_browser_url() == ""
    assert lua_settings.aither_browser_configured() is False

    monkeypatch.setenv("AITHER_BROWSER_URL", "http://aitheros-browser:8132/")
    assert lua_settings.aither_browser_url() == "http://aitheros-browser:8132"
    assert lua_settings.aither_browser_configured() is True
    assert lua_settings.liveuamap_scraper_status()["aither_browser_configured"] is True

    # Reject embedded credentials and non-http schemes
    monkeypatch.setenv("AITHER_BROWSER_URL", "http://user:pass@aitheros-browser:8132")
    assert lua_settings.aither_browser_url() == ""

    monkeypatch.setenv("AITHER_BROWSER_URL", "file:///etc/passwd")
    assert lua_settings.aither_browser_url() == ""


def test_aither_browser_offload_scrapes_via_http_without_importing_playwright(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("AITHER_BROWSER_URL", "http://aitheros-browser:8132")
    monkeypatch.setenv("AITHER_BROWSER_TOKEN", "test-bearer-token")
    monkeypatch.setenv("AITHER_BROWSER_ENGINE", "obscura")
    monkeypatch.setattr(
        scraper,
        "_REGIONS",
        ({"name": "Ukraine", "url": "https://liveuamap.com"},),
    )

    # Poison playwright imports to prove local Chromium is never touched
    real_import = builtins.__import__

    def _forbid_playwright(name, *args, **kwargs):
        if name.startswith("playwright"):
            raise AssertionError("Local playwright must not be imported when AITHER_BROWSER_URL is set")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _forbid_playwright)

    calls: list[tuple[str, dict | None, dict]] = []
    ovens_json = json.dumps(
        [
            {
                "id": "ua-1",
                "lat": 50.45,
                "lng": 30.52,
                "s": "Test event from AitherBrowser",
                "link": "/en/2026/test",
            }
        ]
    )

    def _fake_post(url: str, json=None, headers=None, timeout=None):
        calls.append((url, json, dict(headers or {})))
        if url.endswith("/session/open"):
            return _FakeResp({"session_id": "sess_abc123", "engine": "obscura"})
        if url.endswith("/session/sess_abc123/act"):
            action = (json or {}).get("action")
            if action == "eval":
                return _FakeResp({"ok": True, "action": "eval", "value": ovens_json})
            return _FakeResp({"ok": True, "action": action})
        if url.endswith("/session/sess_abc123/close"):
            return _FakeResp({"closed": True, "session_id": "sess_abc123"})
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(scraper.requests, "post", _fake_post)

    markers = scraper._fetch_liveuamap_browser()

    assert len(markers) == 1
    assert markers[0]["id"] == "ua-1"
    assert markers[0]["lat"] == 50.45
    assert markers[0]["lng"] == 30.52
    assert markers[0]["provider"] == "aither_browser"
    assert markers[0]["link"] == "https://liveuamap.com/en/2026/test"

    # Verify exact HTTP lifecycle: open -> goto -> wait -> eval -> close
    assert calls[0][0] == "http://aitheros-browser:8132/session/open"
    assert (calls[0][1] or {})["engine"] == "obscura"
    assert calls[0][2]["Authorization"] == "Bearer test-bearer-token"
    assert [(c[1] or {})["action"] for c in calls[1:4]] == ["goto", "wait", "eval"]
    assert calls[-1][0] == "http://aitheros-browser:8132/session/sess_abc123/close"


def test_aither_browser_offload_falls_back_to_outer_html_and_closes_session_on_error(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("AITHER_BROWSER_URL", "http://aitheros-browser:8132")
    monkeypatch.setattr(
        scraper,
        "_REGIONS",
        ({"name": "Syria", "url": "https://syria.liveuamap.com"},),
    )

    closed = False
    eval_calls = 0

    def _fake_post(url: str, json=None, headers=None, timeout=None):
        nonlocal closed, eval_calls
        if url.endswith("/session/open"):
            return _FakeResp({"session_id": "sess_html1"})
        if url.endswith("/session/sess_html1/act"):
            action = (json or {}).get("action")
            if action == "eval":
                eval_calls += 1
                if eval_calls == 1:
                    return _FakeResp({"ok": True, "value": None})
                html = '<html><script>var ovens = [{"id":"sy-1","lat":33.5,"lng":36.3,"s":"HTML fallback"}];</script></html>'
                return _FakeResp({"ok": True, "value": html})
            return _FakeResp({"ok": True})
        if url.endswith("/session/sess_html1/close"):
            closed = True
            return _FakeResp({"closed": True})
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(scraper.requests, "post", _fake_post)

    markers = scraper._fetch_liveuamap_browser()
    assert closed is True
    assert len(markers) == 1
    assert markers[0]["id"] == "sy-1"
    assert markers[0]["provider"] == "aither_browser"


def test_aither_browser_circuit_breaker_opens_after_repeated_failures(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("AITHER_BROWSER_URL", "http://aitheros-browser:8132")
    attempts = 0

    def _boom(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise requests.ConnectionError("aitheros-browser unreachable")

    monkeypatch.setattr(scraper.requests, "post", _boom)

    for _ in range(scraper._BROWSER_FAILURE_THRESHOLD):
        assert scraper._fetch_liveuamap_browser() == []

    assert attempts == scraper._BROWSER_FAILURE_THRESHOLD
    # Next call should short-circuit without making an HTTP request
    assert scraper._fetch_liveuamap_browser() == []
    assert attempts == scraper._BROWSER_FAILURE_THRESHOLD


# ---------------------------------------------------------------------------
# 2. Viewer-gated idle pause (SHADOWBROKER_IDLE_PAUSE_S)
# ---------------------------------------------------------------------------


def test_viewer_idle_gate_disabled_by_default():
    assert _store.get_idle_pause_seconds() == 0.0
    assert _store.is_viewer_active() is True


def test_viewer_idle_gate_pauses_until_viewer_seen_and_expires(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("SHADOWBROKER_IDLE_PAUSE_S", "300")
    assert _store.get_idle_pause_seconds() == 300.0
    assert _store.is_viewer_active(now=1000.0) is False

    _store.record_viewer_activity(now=1000.0)
    assert _store.is_viewer_active(now=1200.0) is True
    assert _store.is_viewer_active(now=1300.0) is True
    assert _store.is_viewer_active(now=1300.1) is False


def test_heavy_scrapers_pause_when_idle_and_run_when_viewer_active(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("SHADOWBROKER_IDLE_PAUSE_S", "300")
    monkeypatch.setattr(_store, "is_any_active", lambda *_layers: True)
    monkeypatch.setattr(geo_fetcher, "liveuamap_scraper_enabled", lambda: True)

    gdelt_mock = MagicMock(return_value=[])
    lua_mock = MagicMock(return_value=[])
    cctv_ingestor = SimpleNamespace(ingest=MagicMock())
    cctv_fetch_mock = MagicMock()

    monkeypatch.setattr("services.geopolitics.fetch_global_military_incidents", gdelt_mock)
    monkeypatch.setattr("services.liveuamap_scraper.fetch_liveuamap", lua_mock)
    monkeypatch.setattr("services.fetchers.infrastructure.fetch_cctv", cctv_fetch_mock)
    monkeypatch.setattr("services.cctv_pipeline.get_all_cameras", lambda: [])

    # 0 viewers -> all 3 heavy scrapers skip
    geo_fetcher.fetch_gdelt()
    geo_fetcher.update_liveuamap()
    ran_idle = data_fetcher._execute_cctv_ingest_cycle([(cctv_ingestor, "mock_cctv")])

    assert gdelt_mock.call_count == 0
    assert lua_mock.call_count == 0
    assert cctv_ingestor.ingest.call_count == 0
    assert ran_idle is False

    # Viewer opens the board -> all 3 heavy scrapers run
    _store.record_viewer_activity()
    geo_fetcher.fetch_gdelt()
    geo_fetcher.update_liveuamap()
    ran_active = data_fetcher._execute_cctv_ingest_cycle([(cctv_ingestor, "mock_cctv")])

    assert gdelt_mock.call_count == 1
    assert lua_mock.call_count == 1
    assert cctv_ingestor.ingest.call_count == 1
    assert ran_active is True


def test_viewer_activity_middleware_records_board_reads_not_health_probes(
    client, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SHADOWBROKER_IDLE_PAUSE_S", "300")
    assert _store.is_viewer_active() is False

    # Health check must NOT wake up heavy scrapers
    health_resp = client.get("/api/health")
    assert health_resp.status_code == 200
    assert _store.is_viewer_active() is False

    # Viewer hitting /api/layers wakes up the active window
    layers_resp = client.get("/api/layers")
    assert layers_resp.status_code == 200
    assert _store.is_viewer_active() is True


# ---------------------------------------------------------------------------
# 3. SHADOWBROKER_MESH_TOR_ENABLED=false guard
# ---------------------------------------------------------------------------


def test_mesh_tor_enabled_env_parsing(monkeypatch: pytest.MonkeyPatch):
    assert sb_config.mesh_tor_enabled() is True
    for falsy in ("false", "0", "no", "off", "FALSE"):
        monkeypatch.setenv("SHADOWBROKER_MESH_TOR_ENABLED", falsy)
        assert sb_config.mesh_tor_enabled() is False
    for truthy in ("true", "1", "yes", "on"):
        monkeypatch.setenv("SHADOWBROKER_MESH_TOR_ENABLED", truthy)
        assert sb_config.mesh_tor_enabled() is True


def test_mesh_tor_disabled_filters_onion_peers_and_blocks_socks5_churn(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("SHADOWBROKER_MESH_TOR_ENABLED", "false")
    onion_peer = "http://gqpbunqbgtkcqilvclm3xrkt3zowjyl3s62kkktvojgvxzizamvbrqid.onion:8000"
    clearnet_peer = "https://relay.example.test"

    # Even with clearnet allowed, .onion peers are stripped
    monkeypatch.setattr(main, "_infonet_private_transport_required", lambda: False)
    assert main._infonet_peer_url_allowed(onion_peer) is False
    assert main._infonet_peer_url_allowed(clearnet_peer) is True
    assert main._filter_infonet_peer_urls([onion_peer, clearnet_peer]) == [clearnet_peer]

    # With private transport required, .onion peers are still stripped
    monkeypatch.setattr(main, "_infonet_private_transport_required", lambda: True)
    assert main._filter_infonet_peer_urls([onion_peer]) == []

    # Sync records with transport="onion" are dropped
    records = [
        SimpleNamespace(peer_url=onion_peer, transport="onion"),
        SimpleNamespace(peer_url="rns://abc", transport="rns"),
    ]
    filtered = main._filter_infonet_sync_records(records)
    assert [r.transport for r in filtered] == ["rns"]

    # Proxy resolver fails fast without touching Arti readiness checks
    arti_probe = MagicMock(side_effect=AssertionError("_check_arti_ready should not be called"))
    monkeypatch.setattr("services.wormhole_supervisor._check_arti_ready", arti_probe)
    with pytest.raises(RuntimeError, match="SHADOWBROKER_MESH_TOR_ENABLED=false"):
        main._infonet_peer_requests_proxies(onion_peer)

    # Warmup short-circuits without launching Tor
    tor_start = MagicMock(side_effect=AssertionError("tor_service.start should not be called"))
    monkeypatch.setattr("services.tor_hidden_service.tor_service.start", tor_start)
    assert main._ensure_infonet_private_transport_ready("startup") is False


def test_swarm_manifest_pull_skips_onion_seeds_when_mesh_tor_disabled(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("SHADOWBROKER_MESH_TOR_ENABLED", "false")
    monkeypatch.setattr(
        mesh_swarm_runtime,
        "_configured_seed_peer_urls",
        lambda: ["http://gqpbunqbgtkcqilvclm3xrkt3zowjyl3s62kkktvojgvxzizamvbrqid.onion:8000"],
    )
    fetch_mock = MagicMock(side_effect=AssertionError("must not fetch .onion manifest when Tor disabled"))
    monkeypatch.setattr(mesh_swarm_runtime, "fetch_remote_bootstrap_manifest", fetch_mock)

    assert mesh_swarm_runtime._seed_manifest_peers() == []
    result = mesh_swarm_runtime.refresh_swarm_manifest_from_seeds(force=True)
    assert result == {"ok": True, "skipped": True, "reason": "mesh_tor_disabled"}
    assert fetch_mock.call_count == 0
