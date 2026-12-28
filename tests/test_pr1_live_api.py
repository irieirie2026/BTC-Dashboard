"""PR 1: live API breakage — macro 502s, liquidity timeout, cold-start snapshot, null RV.

All upstreams are stubbed. No network.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.isolation import claim_temp_dirs

claim_temp_dirs()


# ---------------------------------------------------------------- macro quotes


def _chart_result(symbol, price=100.0, prev=98.0):
    now = int(time.time())
    return {
        "meta": {
            "symbol": symbol,
            "regularMarketPrice": price,
            "shortName": f"{symbol} name",
            "currency": "USD",
        },
        "timestamp": [now - 2 * 86400, now - 86400, now],
        "indicators": {"quote": [{"close": [97.0, prev, price]}]},
    }


def test_macro_sections_use_yahoo_chart_when_yfinance_missing(monkeypatch):
    import server

    monkeypatch.setattr(server, "YFINANCE_AVAILABLE", False)
    monkeypatch.setattr(server, "yf", None)

    def fake_chart(symbol, range_="3mo", timeout=8):
        return _chart_result(symbol)

    monkeypatch.setattr(server, "_yahoo_chart_result", fake_chart)
    for section in ("rates", "dollar", "commodities"):
        payload = server._fetch_macro_section(section)
        assert payload["heroes"], section
        assert all(row["price"] is not None for row in payload["heroes"])
        assert payload["chart"]["points"], section
        quote = payload["heroes"][0]
        assert quote["previousClose"] == 98.0
        assert abs(quote["change"] - 2.0) < 1e-9


def test_macro_route_returns_null_rows_not_error_when_yahoo_down(monkeypatch):
    import server

    monkeypatch.setattr(server, "YFINANCE_AVAILABLE", False)

    def down(*_a, **_k):
        raise OSError("yahoo unreachable")

    monkeypatch.setattr(server, "_yahoo_chart_result", down)
    payload = server._fetch_macro_section("rates")
    assert payload["heroes"] == []
    assert payload["chart"]["points"] == []


def test_macro_dispatch_does_not_raise_without_yfinance(monkeypatch):
    import server
    from api_dispatch import dispatch_api

    monkeypatch.setattr(server, "YFINANCE_AVAILABLE", False)
    monkeypatch.setattr(server, "_yahoo_chart_result", lambda s, range_="3mo", timeout=8: _chart_result(s))
    for section in ("rates", "dollar", "commodities"):
        out = dispatch_api(f"/api/macro/{section}", {"refresh": ["1"]})
        assert out["section"] == section
        assert out["heroes"]


# ---------------------------------------------------------------- drivers


def test_drivers_import_without_requests_or_pandas():
    import subprocess

    code = (
        "import sys\n"
        "class B:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] in ('requests', 'pandas', 'numpy', 'yfinance'):\n"
        "            raise ModuleNotFoundError(name)\n"
        "sys.meta_path.insert(0, B())\n"
        "import api_dispatch\n"
        "import macro_drivers_api\n"
        "print('ok')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    assert "ok" in proc.stdout


def test_drivers_fall_back_to_treasury_bls_bea_when_fred_stalls(monkeypatch):
    import macro_data.fred_csv as fred
    import macro_drivers_api as api

    calls = {"fred": 0}

    def stalled(series_id, refresh=False, **_kw):
        calls["fred"] += 1
        fred._LAST_ERROR[series_id] = f"FRED timed out for {series_id}"
        return []

    monkeypatch.setattr(fred, "fetch_fred_csv", stalled)
    monkeypatch.setattr(api, "_BLS_FETCH", lambda: [("2025-11-01", 100.0), ("2026-11-01", 103.0)])
    monkeypatch.setitem(api._US_FALLBACKS, "UNRATE", ("BLS", lambda: [("2026-11-01", 4.1)]))
    monkeypatch.setitem(
        api._US_FALLBACKS, "PCEPILFE", ("BEA", lambda: [("2025-11-01", 120.0), ("2026-11-01", 123.6)])
    )
    for sid in ("DGS2", "DGS10", "DFII5", "DFII10"):
        monkeypatch.setitem(api._US_FALLBACKS, sid, ("U.S. Treasury", lambda: [("2026-12-24", 4.5)]))

    body = api.get_us_fred_payload(refresh=True)
    latest = body["latest"]
    assert latest["CPIAUCNS"]["source"] == "BLS"
    assert abs(latest["CPIAUCNS"]["value"] - 3.0) < 1e-9
    assert latest["UNRATE"]["value"] == 4.1 and latest["UNRATE"]["source"] == "BLS"
    assert latest["PCEPILFE"]["source"] == "BEA"
    assert abs(latest["PCEPILFE"]["value"] - 3.0) < 1e-9
    for sid in ("DGS2", "DGS10", "DFII5", "DFII10"):
        assert latest[sid]["value"] == 4.5
        assert latest[sid]["source"] == "U.S. Treasury"
    # A stalled FRED is not retried for every remaining series.
    assert calls["fred"] == 1


def test_drivers_all_sources_down_is_no_data_not_zero(monkeypatch):
    import macro_data.fred_csv as fred
    import macro_drivers_api as api

    monkeypatch.setattr(fred, "fetch_fred_csv", lambda *a, **k: [])

    def down():
        raise OSError("down")

    monkeypatch.setattr(api, "_BLS_FETCH", down)
    for sid in list(api._US_FALLBACKS):
        label = api._US_FALLBACKS[sid][0]
        monkeypatch.setitem(api._US_FALLBACKS, sid, (label, down))
    body = api.get_us_fred_payload(refresh=True)
    for sid, row in body["latest"].items():
        assert row["value"] is None, sid
        assert row["status"] == "NO DATA", sid


def test_treasury_csv_parser(monkeypatch):
    import macro_drivers_api as api

    year = time.gmtime().tm_year
    csv_text = 'Date,"2 Yr","10 Yr"\n12/24/{y},4.85,5.04\n12/23/{y},4.86,5.03\n'.format(y=year)
    monkeypatch.setattr(api, "_http_text", lambda url, data=None, timeout=15: csv_text)
    rows = api._treasury_curve_points("daily_treasury_yield_curve", "10 Yr", years=1)
    assert rows == [(f"{year}-12-23", 5.03), (f"{year}-12-24", 5.04)]


# ---------------------------------------------------------------- liquidity


def _fred_like():
    days = [f"2026-11-{d:02d}" for d in (4, 11, 18, 25)]
    return {
        "WALCL": [(d, 6_700_000.0 + i) for i, d in enumerate(days)],
        "RRPONTSYD": [(d, 5.0) for d in days],
        "WTREGEN": [(d, 900_000.0) for d in days],
    }


def test_liquidity_uses_h41_when_fred_stalls(monkeypatch):
    import server
    import macro_data.fred_csv as fred

    monkeypatch.setattr(fred, "fetch_fred_csv", lambda *a, **k: [])
    monkeypatch.setattr(server, "_fetch_h41_net_liquidity_series", _fred_like)
    out = server.get_macro_payload("liquidity", refresh=True)
    assert out["source"] == "Federal Reserve H.4.1"
    assert len(out["points"]) == 4
    assert abs(out["latest"]["net"] - (6700.003 - 5.0 - 900.0)) < 1e-6


def test_liquidity_fred_budget_is_bounded(monkeypatch):
    import server
    import macro_data.fred_csv as fred

    seen = []

    def slow(series_id, refresh=False, timeout=25, budget=None, **_k):
        seen.append((timeout, budget))
        time.sleep(0.05)
        return []

    monkeypatch.setattr(fred, "fetch_fred_csv", slow)
    monkeypatch.setattr(server, "_fetch_h41_net_liquidity_series", _fred_like)
    server._fetch_macro_liquidity(server.MACRO_SECTIONS["liquidity"])
    assert seen and all(t <= 6.0 and b is not None and b <= 12.0 for t, b in seen)


def test_liquidity_last_good_when_all_sources_fail(monkeypatch):
    import server
    import macro_data.fred_csv as fred

    monkeypatch.setattr(fred, "fetch_fred_csv", lambda *a, **k: [])
    monkeypatch.setattr(server, "_fetch_h41_net_liquidity_series", _fred_like)
    good = server._fetch_macro_liquidity(server.MACRO_SECTIONS["liquidity"])
    assert good["points"]

    def boom():
        raise OSError("h41 down")

    monkeypatch.setattr(server, "_fetch_h41_net_liquidity_series", boom)
    out = server._fetch_macro_liquidity(server.MACRO_SECTIONS["liquidity"])
    assert out["points"] == good["points"]
    assert out["status"] == "STALE LAST-GOOD"
    assert out["fromCache"] is True


def test_liquidity_no_data_is_explicit_when_nothing_saved(monkeypatch):
    import server
    import macro_data.fred_csv as fred

    monkeypatch.setattr(fred, "fetch_fred_csv", lambda *a, **k: [])
    monkeypatch.setattr(server, "_fetch_h41_net_liquidity_series", lambda: {})
    monkeypatch.setattr(server, "_macro_liquidity_last_good", lambda: None)
    out = server._fetch_macro_liquidity(server.MACRO_SECTIONS["liquidity"])
    assert out["points"] == []
    assert "unavailable" in out["error"]


def test_fred_timeout_does_not_try_second_url(monkeypatch):
    import macro_data.fred_csv as fred

    calls = []

    def timeout(url, timeout=25):
        calls.append(url)
        raise TimeoutError("read timed out")

    monkeypatch.setattr(fred, "_fetch_one", timeout)
    monkeypatch.setattr(fred, "cache_get", lambda *a, **k: None)
    assert fred.fetch_fred_csv("WALCL", refresh=True, timeout=1) == []
    assert len(calls) == 1
    assert "timed out" in (fred.fred_last_error("WALCL") or "")


# ---------------------------------------------------------------- snapshot


def test_cold_start_snapshot_returns_live_cells(monkeypatch):
    import btc_indicators_api as api

    monkeypatch.setattr(api, "cache_get", lambda *a, **k: None)
    monkeypatch.setattr(api, "cache_get_stale", lambda _k: None)
    kicked = {"n": 0}
    monkeypatch.setattr(api, "_kick_snapshot_build", lambda: kicked.__setitem__("n", kicked["n"] + 1))
    monkeypatch.setattr(
        api,
        "_fill_missing_snapshot_cells",
        lambda cells: {
            "fear_greed": {"value": 13, "source": "Alternative.me"},
            "btc_dominance": {"value": 54.4, "source": "CoinGecko"},
        },
    )
    monkeypatch.setattr(api, "cache_set", lambda *a, **k: None)
    out = api.get_snapshot_payload(refresh=False)
    assert out["cells"]["fear_greed"]["value"] == 13
    assert out.get("reason") != "cold start, warming"
    assert out.get("unavailable") is not True
    assert kicked["n"] == 0


def test_cold_start_snapshot_shell_only_when_fill_empty(monkeypatch):
    import btc_indicators_api as api

    monkeypatch.setattr(api, "cache_get", lambda *a, **k: None)
    monkeypatch.setattr(api, "cache_get_stale", lambda _k: None)
    monkeypatch.setattr(api, "_fill_missing_snapshot_cells", lambda cells: {})
    out = api.get_snapshot_payload(refresh=False)
    assert out["reason"] == "cold start, warming"


# ---------------------------------------------------------------- RV


def _closes(n=40, start=50000.0):
    return [start * (1.0 + 0.01 * ((i % 5) - 2)) for i in range(n)]


def test_rv_uses_live_closes_when_history_file_missing(monkeypatch, tmp_path):
    import server

    monkeypatch.setattr(server, "_stats_history_disk_path", lambda: tmp_path / "missing.json")
    monkeypatch.setattr(server, "_cget", lambda *a, **k: None)
    saved = {}
    monkeypatch.setattr(server, "_cset", lambda k, v, ttl: saved.update({k: v}))
    monkeypatch.setattr(server, "_live_daily_closes", lambda: (_closes(), "Coinbase"))
    term = server._options_term_rv_30d()
    assert isinstance(term["closeToCloseRv30d"], float) and term["closeToCloseRv30d"] > 0
    assert term["closeToCloseSource"] == "30d close-to-close RV"
    # HAR term is not silently replaced by close-to-close.
    assert term["termRv30d"] is None or term["termRvSource"] == "model term RV (HAR)"
    assert saved


def test_rv_falls_through_geo_blocked_coinbase(monkeypatch):
    import server

    today = server._normalize_day_ms(int(time.time() * 1000))
    rows = [[(today // 1000) - (40 - i) * 86400, 1, 1, 1, c, 1] for i, c in enumerate(_closes())]

    def fetch(url, timeout=6):
        if "coinbase" in url:
            raise OSError("HTTP 451 geo blocked")
        if "bitstamp" in url:
            raise OSError("timeout")
        return {"result": {"XXBTZUSD": [[r[0], "1", "1", "1", str(r[4]), "1", "1", 1] for r in rows]}}

    monkeypatch.setattr(server, "_fetch_json_url_short", fetch)
    closes, source = server._live_daily_closes()
    assert source == "Kraken"
    assert len(closes) >= 16


def test_rv_null_when_all_venues_fail(monkeypatch, tmp_path):
    import server

    monkeypatch.setattr(server, "_stats_history_disk_path", lambda: tmp_path / "missing.json")
    monkeypatch.setattr(server, "_cget", lambda *a, **k: None)

    def down(url, timeout=6):
        raise OSError("down")

    monkeypatch.setattr(server, "_fetch_json_url_short", down)
    assert server._close_to_close_rv_30d() is None


def test_rv_prefers_disk_history_when_present(monkeypatch, tmp_path):
    import server

    path = tmp_path / "stats-btc-history-cache.json"
    path.write_text(json.dumps({"days": [{"close": c} for c in _closes()]}), encoding="utf-8")
    monkeypatch.setattr(server, "_stats_history_disk_path", lambda: path)

    def no_live():
        raise AssertionError("live fetch must not run when disk history is usable")

    monkeypatch.setattr(server, "_live_daily_closes", no_live)
    assert server._close_to_close_rv_30d() > 0
