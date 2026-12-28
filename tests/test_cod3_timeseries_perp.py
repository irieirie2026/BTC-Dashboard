"""Cold /api/stats/timeseries must answer fast; /api/market/perp prefers live Binance."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tests.isolation import claim_temp_dirs

claim_temp_dirs()

import pytest


def _suite(days: int, tag: str) -> dict:
    import timeseries_models as ts

    return {
        "asOf": "2026-12-28T00:00:00Z",
        "daysRequested": days,
        "models": [{"id": "naive", "status": "ok", "forecast1d": 1.0}],
        "marker": tag,
        "productVersion": ts._product_version(),
    }


class _SlowCompute:
    def __init__(self, delay: float, fail: bool = False):
        self.delay = delay
        self.fail = fail
        self.calls = 0
        self.release = threading.Event()

    def __call__(self, *, days, models=None):
        import timeseries_models as ts

        self.calls += 1
        self.release.wait(self.delay)
        if self.fail:
            raise RuntimeError("upstream down")
        version = ts._product_version()
        key = f"ts:suite:v14:{version}:{days}:{','.join(models or [])}"
        payload = _suite(days, "computed")
        ts._cache_set(key, payload)
        ts._disk_suite_save(key, payload)
        return payload


class _Patch:
    def __init__(self):
        self._undo = []

    def setattr(self, obj, name, value):
        self._undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self):
        for obj, name, old in reversed(self._undo):
            setattr(obj, name, old)


def _reset_ts():
    import timeseries_models as ts

    ts._CACHE.clear()
    for p in ts._ts_disk_dir().glob("ts-suite-*.json"):
        p.unlink()
    for ev in list(ts._ts_jobs.values()):
        ev.wait(5)


def _wait_jobs():
    import timeseries_models as ts

    for ev in list(ts._ts_jobs.values()):
        ev.wait(5)


def _key(days):
    import timeseries_models as ts

    return f"ts:suite:v14:{ts._product_version()}:{days}:"


def test_timeseries_cold_slow_compute_is_bounded(monkeypatch):
    import timeseries_models as ts
    from api_dispatch import dispatch_api

    _reset_ts()
    monkeypatch.setattr(ts, "TS_COLD_WAIT_SEC", 0.3)
    slow = _SlowCompute(delay=30)
    monkeypatch.setattr(ts, "_compute_timeseries_suite_payload", slow)
    try:
        for path, query, days in (
            ("/api/stats/timeseries", {}, 3650),
            ("/api/stats/timeseries", {"days": ["365"]}, 365),
        ):
            t0 = time.time()
            out = dispatch_api(path, query)
            assert time.time() - t0 < 3.0
            assert out["computing"] is True
            assert out["models"] == []
            assert out["daysRequested"] == days
            assert "computing" in out["error"]
        # Single flight: repeated cold reads do not start duplicate computes.
        assert slow.calls == 2
    finally:
        slow.release.set()
        _wait_jobs()
    _reset_ts()


def test_timeseries_cold_failing_compute_is_bounded(monkeypatch):
    import timeseries_models as ts

    _reset_ts()
    monkeypatch.setattr(ts, "TS_COLD_WAIT_SEC", 0.3)
    bad = _SlowCompute(delay=0, fail=True)
    monkeypatch.setattr(ts, "_compute_timeseries_suite_payload", bad)
    t0 = time.time()
    out = ts.get_timeseries_suite_payload(days=365)
    assert time.time() - t0 < 3.0
    assert out["models"] == []
    assert out.get("computing") is True
    _wait_jobs()
    _reset_ts()


def test_timeseries_cold_fast_compute_returns_result(monkeypatch):
    import timeseries_models as ts

    _reset_ts()
    fast = _SlowCompute(delay=0)
    monkeypatch.setattr(ts, "_compute_timeseries_suite_payload", fast)
    out = ts.get_timeseries_suite_payload(days=365)
    assert out["marker"] == "computed"
    assert out["models"]
    _wait_jobs()
    _reset_ts()


def test_timeseries_disk_cache_survives_restart_and_expiry(monkeypatch):
    import timeseries_models as ts

    _reset_ts()
    for days in (3650, 365):
        ts._disk_suite_save(_key(days), _suite(days, f"disk{days}"))
    slow = _SlowCompute(delay=30)
    monkeypatch.setattr(ts, "_compute_timeseries_suite_payload", slow)
    try:
        # Restart: memory empty, disk holds the suite.
        ts._CACHE.clear()
        t0 = time.time()
        bare = ts.get_timeseries_suite_payload(days=3650)
        year = ts.get_timeseries_suite_payload(days=365)
        assert time.time() - t0 < 2.0
        assert bare["marker"] == "disk3650" and bare["fromCache"] is True
        assert year["marker"] == "disk365" and year["fromCache"] is True
        assert slow.calls == 0

        # Expired copy: served at once, marked stale, recomputed in background.
        ts._CACHE[_key(365)] = (time.time() - ts._CACHE_TTL - 5, _suite(365, "old"))
        t0 = time.time()
        old = ts.get_timeseries_suite_payload(days=365)
        assert time.time() - t0 < 2.0
        assert old["marker"] == "old"
        assert old["stale"] is True
        time.sleep(0.1)
        assert slow.calls == 1
    finally:
        slow.release.set()
        _wait_jobs()
    fresh = ts.get_timeseries_suite_payload(days=365)
    assert fresh["marker"] == "computed"
    assert "stale" not in fresh
    _reset_ts()


def test_timeseries_refresh_computes_inline(monkeypatch):
    import timeseries_models as ts

    _reset_ts()
    fast = _SlowCompute(delay=0)
    monkeypatch.setattr(ts, "_compute_timeseries_suite_payload", fast)
    out = ts.get_timeseries_suite_payload(days=365, refresh=True)
    assert out["marker"] == "computed"
    assert fast.calls == 1
    _reset_ts()


def _binance_row():
    return {
        "venue": "Binance",
        "fallback": False,
        "lastPrice": 48000.0,
        "markPrice": 48001.0,
        "indexPrice": 48010.0,
        "openInterest": 100.0,
        "fundingRate": 0.0001,
    }


def _okx_row():
    return {"venue": "OKX", "fallback": True, "lastPrice": 47990.0, "markPrice": 47991.0}


def _no_call(*_a, **_k):
    raise AssertionError("venue must not be called")


def test_perp_prefers_binance_and_caches_fresh(monkeypatch):
    import market_feed
    from api_dispatch import dispatch_api

    market_feed._CACHE.pop("market:perp:v3", None)
    monkeypatch.setattr(market_feed, "_binance_perp", lambda timeout=3.5: _binance_row())
    monkeypatch.setattr(market_feed, "_okx_perp", _no_call)
    monkeypatch.setattr(market_feed, "_hl_perp", _no_call)
    monkeypatch.setattr(market_feed, "_bybit_perp", _no_call)
    live = market_feed.get_perp_snapshot(refresh=True)
    assert live["venue"] == "Binance"
    assert live["fallback"] is False
    assert live["markPrice"] == 48001.0
    idle = dispatch_api("/api/market/perp", {})
    assert idle["venue"] == "Binance"
    assert idle["fromCache"] is True
    assert "stale" not in idle
    market_feed._CACHE.pop("market:perp:v3", None)


def test_perp_falls_back_to_okx_when_binance_fails(monkeypatch):
    import market_feed

    market_feed._CACHE.pop("market:perp:v3", None)

    def binance_down(timeout=3.5):
        raise OSError("HTTP 451")

    monkeypatch.setattr(market_feed, "_binance_perp", binance_down)
    monkeypatch.setattr(market_feed, "_okx_perp", lambda timeout=3.5: _okx_row())
    out = market_feed.get_perp_snapshot(refresh=True)
    assert out["venue"] == "OKX"
    assert out["fallback"] is True
    assert out["lastPrice"] == 47990.0
    assert any(e.startswith("binance perp") for e in out["errors"])

    # Binance answering without a price is also a failure.
    market_feed._CACHE.pop("market:perp:v3", None)
    monkeypatch.setattr(market_feed, "_binance_perp", lambda timeout=3.5: None)
    out2 = market_feed.get_perp_snapshot(refresh=True)
    assert out2["venue"] == "OKX" and out2["fallback"] is True
    market_feed._CACHE.pop("market:perp:v3", None)


def test_perp_refresh_replaces_stale_okx_copy(monkeypatch):
    import market_feed
    from api_dispatch import dispatch_api

    key = "market:perp:v3"
    market_feed._CACHE[key] = (
        time.time() - market_feed.CACHE_TTL - 60,
        {"venue": "OKX", "fallback": True, "lastPrice": 47000.0, "fetchedAt": "2026-12-28T19:00:00Z"},
    )
    monkeypatch.setattr(market_feed, "_binance_perp", _no_call)
    idle = dispatch_api("/api/market/perp", {})
    assert idle["stale"] is True and idle["venue"] == "OKX"

    monkeypatch.setattr(market_feed, "_binance_perp", lambda timeout=3.5: _binance_row())
    market_feed.get_perp_snapshot(refresh=True)  # what the perp refresh loop does
    fresh = dispatch_api("/api/market/perp", {})
    assert fresh["venue"] == "Binance"
    assert "stale" not in fresh
    market_feed._CACHE.pop(key, None)


def test_binance_perp_parses_public_endpoints(monkeypatch):
    import market_feed

    bodies = {
        "premiumIndex": {
            "markPrice": "48417.60",
            "indexPrice": "48438.30",
            "lastFundingRate": "0.00003992",
            "nextFundingTime": 1798502400000,
        },
        "ticker/24hr": {
            "lastPrice": "48417.70",
            "highPrice": "50297.70",
            "lowPrice": "47616.20",
            "openPrice": "50133.60",
            "volume": "248645.142",
            "quoteVolume": "12097695469.69",
        },
        "openInterest": {"openInterest": "117843.073"},
    }

    def fake(url, timeout=8):
        for k, v in bodies.items():
            if k in url:
                return v
        raise AssertionError(url)

    monkeypatch.setattr(market_feed, "_fetch_json", fake)
    row = market_feed._binance_perp()
    assert row["venue"] == "Binance" and row["fallback"] is False
    assert row["lastPrice"] == 48417.70
    assert row["markPrice"] == 48417.60
    assert row["indexPrice"] == 48438.30
    assert row["fundingRate"] == 0.00003992
    assert row["openInterest"] == 117843.073
    assert row["nextFundingTime"] == 1798502400000


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
