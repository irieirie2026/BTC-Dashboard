"""Chunked API for Misc → Bitcoin indicators."""

from __future__ import annotations

import calendar
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from btc_data.coinmetrics import (
    COINMETRICS_METRICS,
    _flag_netflow_preliminary,
    fetch_coinmetrics_series,
    fetch_exchange_netflow_series,
)
from btc_data.config import (
    BGEOMETRICS_TTL,
    BITINFO_TTL,
    CHART_INFO,
    INDICATORS,
    INTELLIGENCE_SERIES_KEYS,
    METHODOLOGY,
    MINER_SERIES_KEYS,
    NETWORK_SERIES_KEYS,
    TABS,
    VALUATION_SERIES_KEYS,
)
from btc_data.series_resolver import get_metric_data
from btc_data.registry import REGISTRY, registry_payload, refresh_registry
from btc_data.store import read_series_cached
from btc_data.scheduler import get_stored_metric, run_batch, status_payload
from btc_data.valuation_models import get_models_meta, get_tab_bundle
from macro_data.cache import cache_get, cache_get_stale, cache_set
from btc_data.fetchers import (
    BGEOMETRICS_SERIES,
    SNAPSHOT_KPI_METRICS,
    bgeometrics_status,
    compute_puell_multiple,
    fetch_bgeometrics_kpi_bundle,
    fetch_bgeometrics_series,
    fetch_binance_open_interest,
    fetch_bitinfo_snapshot,
    fetch_bitinfo_wallet_cohorts,
    fetch_blockchain_chart,
    fetch_coingecko_dominance,
    fetch_mempool_fees,
    hash_rate_to_ehs,
    normalize_hash_rate_ehs,
)
from cache.service import get_cache_service
from macro_data.cache import clear_cache as clear_disk_cache


def clear_all_caches() -> None:
    get_cache_service().invalidate_prefix("btc:bundle:")
    get_cache_service().invalidate_prefix("btc:series:")
    get_cache_service().invalidate_prefix("btc:fetch:")
    clear_disk_cache()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# Live snapshots / broken free-tier paths — keep in catalog but hide from Overview chart picker.
OVERVIEW_SNAPSHOT_ONLY = frozenset({
    "mempool_fees",
    "open_interest",
    "funding_rate",
})
FRAMEWORK_MODEL_IDS = frozenset({
    "stock_to_flow",
    "stock_to_flow_cross",
    "power_law",
    "delta_balanced_price",
    "pi_cycle_top",
    "rainbow_chart",
    "nvt_ratio",
    "metcalfe",
    "coin_days_destroyed",
    "difficulty_ribbon",
})

OVERVIEW_UNSUPPORTED = frozenset({
    "hashribbons",  # BGeometrics free path returns 404
    *FRAMEWORK_MODEL_IDS,
})


def _normalize_series_points(series: list[dict]) -> list[dict]:
    out: list[dict] = []
    for point in series:
        if not isinstance(point, dict):
            continue
        ts = point.get("timestamp")
        date = str(point.get("date") or "")[:10]
        if ts is not None:
            try:
                ts = int(ts)
                if ts > 10_000_000_000:
                    ts //= 1000
            except (TypeError, ValueError):
                ts = None
        if ts is None and date:
            try:
                ts = int(time.mktime(time.strptime(date, "%Y-%m-%d")))
            except (ValueError, OverflowError):
                ts = None
        out.append({**point, "timestamp": ts, "date": date or point.get("date", "")})
    out.sort(key=lambda p: p.get("timestamp") or 0)
    return out


def _series_supported(indicator: str) -> bool:
    """Whether ``get_series_payload`` can serve this indicator (no network I/O)."""
    from btc_data.registry import REGISTRY, refresh_registry

    refresh_registry()
    registry_key = "hodl_waves" if indicator == "hodl_waves_1y_plus" else indicator
    if registry_key in REGISTRY and REGISTRY[registry_key].enabled:
        return True
    if indicator in (
        "puell_multiple",
        "exchange_netflow",
        "active_addresses",
        "san_daily_active_addresses",
        "hash_rate",
        "market_price",
        "fear_greed",
        "btc_dominance",
        "open_interest",
        "funding_rate",
    ):
        return True
    if indicator in COINMETRICS_METRICS:
        return True
    if indicator in BGEOMETRICS_SERIES:
        return True
    return False


def _overview_chartable(indicator: str) -> bool:
    if indicator in OVERVIEW_SNAPSHOT_ONLY or indicator in OVERVIEW_UNSUPPORTED:
        return False
    return _series_supported(indicator)


def _finalize_series_payload(indicator: str, data: dict[str, Any]) -> dict[str, Any]:
    out = _strip_error_if_series({**data, "indicator": indicator})
    series = out.get("series")
    if isinstance(series, list) and series:
        out["series"] = _normalize_series_points(series)
        if out.get("latest") is None:
            out["latest"] = out["series"][-1]
    else:
        out["series"] = []
        out["latest"] = None
        out["stale"] = True
        out["unavailable"] = True
        out["status"] = "unavailable"
        if not out.get("error"):
            out["error"] = "NO DATA"
    return out


# Response window only. Never trim the widest series stored under data/btc-series/.
_TIMESPAN_DAYS = {
    "7days": 7,
    "30days": 30,
    "60days": 60,
    "90days": 90,
    "1year": 365,
    "2years": 730,
    "4years": 1460,
    "all": None,
}


def _series_point_seconds(point: dict[str, Any]) -> int | None:
    """Unix seconds for a series point. Millisecond stamps are scaled down."""
    ts = point.get("timestamp")
    if ts is not None and ts != "":
        try:
            n = float(ts)
        except (TypeError, ValueError):
            n = None
        if n is not None and n == n:
            sec = int(n)
            if sec > 10_000_000_000:
                sec //= 1000
            return sec
    date = str(point.get("date") or "")[:10]
    if not date:
        return None
    try:
        return int(calendar.timegm(time.strptime(date, "%Y-%m-%d")))
    except (ValueError, OverflowError):
        return None


def _apply_timespan(payload: dict[str, Any], timespan: str) -> dict[str, Any]:
    """Filter a response copy by timespan and recompute latest. Does not persist.

    30d, 1y, and 7days are aliases. Any other unknown value is a 400.
    """
    from api_errors import canonical_timespan

    span = canonical_timespan(timespan, kind="series")
    out = {**payload, "timespan": span}
    days = _TIMESPAN_DAYS.get(span)
    series = payload.get("series")
    if not days or not isinstance(series, list):
        return out
    cutoff = int(time.time()) - days * 86400
    filtered: list[dict] = []
    for point in series:
        if not isinstance(point, dict):
            continue
        ts = _series_point_seconds(point)
        if ts is None or ts >= cutoff:
            filtered.append(point)
    out["series"] = filtered
    if not filtered:
        # A fresh full series sliced down to an empty window is still NO DATA.
        # This copy is the HTTP response only. The stored series is left whole.
        out["latest"] = None
        out["stale"] = True
        out["unavailable"] = True
        out["status"] = "unavailable"
        if not out.get("error"):
            out["error"] = "NO DATA"
        return out
    out["latest"] = filtered[-1]
    return out


def _apply_timespan_to_charts(payload: dict[str, Any], timespan: str) -> dict[str, Any]:
    """Slice each chart on a bundle response. Stored series stay at full width."""
    span = timespan or "all"
    charts = payload.get("charts")
    if not isinstance(charts, dict):
        return {**payload, "timespan": span}
    sliced = {
        key: _apply_timespan(chart, span) if isinstance(chart, dict) else chart
        for key, chart in charts.items()
    }
    return {**payload, "charts": sliced, "timespan": span}


def _indicator_list() -> list[dict]:
    return [
        {
            "key": k,
            "label": v["label"],
            "unit": v["unit"],
            "tab": v["tab"],
            "format": v["format"],
            "source": v["source"],
            "update": v["update"],
            "help": v.get("help"),
            "mayProxy": v.get("mayProxy", False),
            "isEstimate": v.get("isEstimate", False),
            "chartable": _overview_chartable(k),
        }
        for k, v in INDICATORS.items()
    ]


def get_meta_payload(*, refresh: bool = False) -> dict[str, Any]:
    from btc_data.chart_education import build_chart_education

    if refresh:
        clear_all_caches()
    return {
        "tabs": TABS,
        "indicators": _indicator_list(),
        "chartEducation": build_chart_education(),
        "methodology": METHODOLOGY,
        "fetchedAt": _now_iso(),
        "sources": [
            "BitInfoCharts",
            "Blockchain.info",
            "BGeometrics",
            "Alternative.me",
            "CoinGecko",
            "Binance Futures",
            "Exchange APIs",
        ],
        "bgeometrics": bgeometrics_status(),
        "chartInfo": CHART_INFO,
        "prefetch": {
            "statusUrl": "/api/misc/btc/prefetch/status",
            "storedUrl": "/api/misc/btc/stored?metric=",
            "cli": "python3 scripts/btc_prefetch.py --once",
        },
    }


def _cell(value: Any, source: str, extra: dict | None = None) -> dict:
    cell = {"value": value, "source": source}
    if extra:
        cell.update(extra)
    return cell


_REGISTRY_SNAPSHOT_ALIASES = {
    "hodl_waves_1y_plus": "hodl_waves",
}


def _latest_from_series_data(data: dict[str, Any]) -> Any:
    latest = data.get("latest")
    if isinstance(latest, dict) and latest.get("value") is not None:
        return latest.get("value")
    series = data.get("series") or []
    if series:
        val = series[-1].get("value")
        if val is not None:
            return val
    return data.get("value")


def _data_as_of_from_series_data(data: dict[str, Any]) -> str | None:
    """Calendar date of the latest observation (not fetch wall-clock)."""
    latest = data.get("latest")
    if isinstance(latest, dict):
        if latest.get("date"):
            return str(latest["date"])[:10]
        ts = latest.get("timestamp")
        if ts is not None:
            try:
                t = float(ts)
                if t > 1e12:
                    t /= 1000.0
                return time.strftime("%Y-%m-%d", time.gmtime(t))
            except (TypeError, ValueError, OSError):
                pass
    series = data.get("series") or []
    if series:
        last = series[-1] or {}
        if last.get("date"):
            return str(last["date"])[:10]
        ts = last.get("timestamp")
        if ts is not None:
            try:
                t = float(ts)
                if t > 1e12:
                    t /= 1000.0
                return time.strftime("%Y-%m-%d", time.gmtime(t))
            except (TypeError, ValueError, OSError):
                pass
    return None


def _parse_iso_ts(iso: str | None) -> float | None:
    if not iso or not isinstance(iso, str):
        return None
    try:
        s = iso.strip().replace("Z", "+00:00")
        from datetime import datetime

        return datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return None


def _apply_cell_freshness(cell: dict[str, Any], *, ttl: int = 86_400) -> dict[str, Any]:
    """Mark cell stale when fetch is older than 1.5× TTL (or source already flagged)."""
    if not cell:
        return cell
    if cell.get("stale"):
        return cell
    fetched = _parse_iso_ts(cell.get("fetchedAt"))
    if fetched is None:
        return cell
    age = time.time() - fetched
    if age > max(ttl * 1.5, 36 * 3600):
        cell["stale"] = True
        cell["staleReason"] = "fetch_age"
    return cell


def _snapshot_value_usable(key: str, val: Any) -> bool:
    """True when a snapshot cell value should count as present (not a placeholder)."""
    if val is None:
        return False
    try:
        fval = float(val)
    except (TypeError, ValueError):
        return False
    if key == "hashprice":
        return fval > 0.0001
    if key in ("difficulty", "difficulty_ribbon"):
        return fval > 1.0
    if key == "open_interest":
        return fval > 0
    if key == "hash_rate":
        return 50 <= fval <= 5000
    if key.endswith("_pct"):
        return fval > 0
    return True


def _cell_value_missing(key: str, cell: dict | None) -> bool:
    if not cell:
        return True
    return not _snapshot_value_usable(key, cell.get("value"))


def _cell_from_series_data(data: dict[str, Any], default_source: str) -> dict:
    val = _latest_from_series_data(data)
    extra: dict[str, Any] = {}
    for field in (
        "fetchedAt",
        "error",
        "stale",
        "fromStore",
        "fromCache",
        "note",
        "mayProxy",
        "isEstimate",
        "preliminary",
    ):
        if data.get(field) is not None:
            extra[field] = data[field]
    if "preliminary" not in extra:
        if data.get("latestPreliminary") is not None:
            extra["preliminary"] = bool(data.get("latestPreliminary"))
        elif isinstance(data.get("latest"), dict) and data["latest"].get("preliminary") is not None:
            extra["preliminary"] = bool(data["latest"].get("preliminary"))
    as_of = _data_as_of_from_series_data(data)
    if as_of:
        extra["dataAsOf"] = as_of
    return _apply_cell_freshness(
        _cell(val, data.get("source") or default_source, extra or None)
    )


def _store_series_body(metric_id: str, *, ttl: int) -> dict[str, Any] | None:
    body = read_series_cached(metric_id, ttl=max(ttl * 7, ttl))
    if body and body.get("series"):
        return body
    return None


def _cached_series_body(cache_key: str, *, ttl: int) -> dict[str, Any] | None:
    cached = cache_get(cache_key, ttl=ttl)
    if cached and cached.get("series"):
        return cached
    return None


def _enrich_framework_snapshot_cells(cells: dict[str, dict], *, refresh: bool = False) -> None:
    """Fill snapshot cells for embedded valuation framework models."""
    from btc_data.valuation_models import TAB_MODELS, _fetch_model_series, get_tab_bundle

    for tab, model_ids in TAB_MODELS.items():
        bundle = None
        if refresh:
            try:
                bundle = get_tab_bundle(tab, refresh=refresh)
            except Exception:
                bundle = None
        for model_id in model_ids:
            if not _cell_value_missing(model_id, cells.get(model_id)):
                continue
            meta = INDICATORS.get(model_id, {})
            data: dict[str, Any] = {}
            if refresh:
                try:
                    data = _fetch_model_series(model_id, refresh=True)
                except Exception as exc:
                    data = {"series": [], "error": str(exc)[:200]}
            elif bundle:
                data = (bundle.get("charts") or {}).get(model_id) or {}
            if not data.get("series") and not refresh:
                cached_bundle = get_tab_bundle(tab, refresh=False)
                data = (cached_bundle.get("charts") or {}).get(model_id) or {}
            if not data.get("series") and refresh:
                continue
            if not data.get("series") and not refresh:
                data = _fetch_model_series(model_id, refresh=False)
            if _latest_from_series_data(data) is None:
                continue
            cells[model_id] = _cell_from_series_data(data, meta.get("source", "Framework"))


def _enrich_snapshot_cells(cells: dict[str, dict], *, refresh: bool = False) -> None:
    """Fill snapshot table cells for catalog metrics missing from the fast KPI fetch."""
    refresh_registry()
    _enrich_framework_snapshot_cells(cells, refresh=refresh)

    for key, meta in INDICATORS.items():
        if not _cell_value_missing(key, cells.get(key)):
            continue

        source = meta["source"]
        registry_key = _REGISTRY_SNAPSHOT_ALIASES.get(key, key)
        spec = REGISTRY.get(registry_key)

        if spec and spec.enabled:
            data = (
                get_metric_data(registry_key, refresh=True)
                if refresh
                else _store_series_body(registry_key, ttl=spec.ttl)
            )
            if data and _latest_from_series_data(data) is not None:
                cells[key] = _cell_from_series_data(data, source)
                continue

        if key == "exchange_netflow":
            if refresh:
                data = _safe_fetch(
                    "exchange_netflow",
                    fetch_exchange_netflow_series,
                    days_back=30,
                    refresh=True,
                )
            else:
                data = _cached_series_body("btc:cm:v1:exchange_netflow:30", ttl=43200 * 7)
            if data and _latest_from_series_data(data) is not None:
                cells[key] = _cell_from_series_data(data, source)
            continue

        if key in COINMETRICS_METRICS:
            cache_key = f"btc:cm:v2:{key}:30"
            if refresh:
                data = _safe_fetch(
                    key,
                    fetch_coinmetrics_series,
                    key,
                    days_back=30,
                    refresh=True,
                )
            else:
                data = _cached_series_body(cache_key, ttl=43200 * 7)
            if data and _latest_from_series_data(data) is not None:
                cells[key] = _cell_from_series_data(data, source)
            continue

        if refresh and _series_supported(key):
            try:
                data = get_series_payload(key, timespan="1year", refresh=True)
            except ValueError:
                continue
            if _latest_from_series_data(data) is not None:
                cells[key] = _cell_from_series_data(data, source)


def _safe_fetch(label: str, fn: Callable, *args, **kwargs) -> dict[str, Any]:
    try:
        result = fn(*args, **kwargs)
        if isinstance(result, dict):
            return result
        return {"value": result, "fetchedAt": _now_iso(), "source": label}
    except Exception as exc:
        return {"error": str(exc), "fetchedAt": _now_iso(), "source": label}


def _collect_errors(*payloads: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    for payload in payloads:
        if not payload:
            continue
        if payload.get("error"):
            src = payload.get("source") or "source"
            errors.append(f"{src}: {payload['error']}")
    return errors


_SNAPSHOT_JOB_TIMEOUTS: dict[str, int] = {
    "perp": 18,
    "bitinfo": 35,
    "dominance": 20,
    "oi": 20,
    "fng": 25,
    "puell": 35,
    "active_chart": 35,
    "hash_chart": 35,
    "netflow": 40,
    "mempool": 20,
}


def _fetch_netflow_snapshot(*, refresh: bool = False) -> dict[str, Any]:
    from btc_data.coinmetrics import _netflow_cached_body_invalid

    invalid = False
    for days in (90, 30, 7):
        cached = _cached_series_body(f"btc:cm:v1:exchange_netflow:{days}", ttl=43200 * 7)
        if not cached:
            continue
        if _netflow_cached_body_invalid(cached):
            invalid = True
            continue
        return _flag_netflow_preliminary(cached)
    if invalid or refresh:
        return fetch_exchange_netflow_series(days_back=90, refresh=True)
    return {
        "series": [],
        "latest": None,
        "source": "Coin Metrics Community",
        "error": "netflow cache miss",
        "fetchedAt": _now_iso(),
    }


def _fetch_bg_kpi_snapshot(*, refresh: bool = False) -> dict[str, dict[str, Any]]:
    if refresh:
        return fetch_bgeometrics_kpi_bundle(refresh=True)
    out: dict[str, dict[str, Any]] = {}
    for metric in SNAPSHOT_KPI_METRICS:
        body = _store_series_body(metric, ttl=86400)
        if not body:
            continue
        out[metric] = {
            "latest": body.get("latest") or ((body.get("series") or [None])[-1]),
            "source": body.get("source") or "BGeometrics",
            "fetchedAt": body.get("fetchedAt"),
            "stale": body.get("stale"),
            "fromStore": True,
        }
    if out:
        return out
    if refresh:
        return fetch_bgeometrics_kpi_bundle(refresh=True)
    return {}


def _fetch_perp_snapshot(*, refresh: bool = False) -> dict[str, Any]:
    from server import get_exchanges_payload

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(get_exchanges_payload, "perp", refresh=refresh)
        try:
            result = fut.result(timeout=18 if not refresh else 45)
        except Exception as exc:
            return {
                "table": [],
                "error": f"Exchanges snapshot timeout — {exc}",
                "fetchedAt": _now_iso(),
                "source": "Exchange APIs",
            }
    if isinstance(result, dict):
        return result
    return {"value": result, "fetchedAt": _now_iso(), "source": "Exchange APIs"}


def _hash_rate_snapshot_ehs(
    bitinfo: dict[str, Any],
    hash_chart: dict[str, Any],
    *,
    from_store: bool = False,
) -> float | None:
    zhs = bitinfo.get("hash_rate_zhs")
    if zhs is not None:
        return hash_rate_to_ehs(zhs)
    latest = (hash_chart.get("latest") or {}).get("value")
    return normalize_hash_rate_ehs(
        latest,
        unit=hash_chart.get("unit"),
        from_store=from_store,
    )


def _blockchair_difficulty_from_store() -> float | None:
    body = _store_series_body("blockchair_stats", ttl=86400)
    if not body:
        return None
    latest = body.get("latest") or {}
    snap = latest.get("snapshot") if isinstance(latest, dict) else None
    if isinstance(snap, dict) and snap.get("difficulty") is not None:
        return float(snap["difficulty"])
    for pt in reversed(body.get("series") or []):
        snap = pt.get("snapshot") if isinstance(pt, dict) else None
        if isinstance(snap, dict) and snap.get("difficulty") is not None:
            return float(snap["difficulty"])
    return None


def _mempool_difficulty(*, allow_live: bool = False) -> float | None:
    """Current difficulty from mempool.space. Live only while a snapshot is building."""
    key = "btc:mempool:difficulty:v1"
    cached = cache_get(key, ttl=900)
    if isinstance(cached, dict) and _snapshot_value_usable("difficulty", cached.get("difficulty")):
        return float(cached["difficulty"])
    if not allow_live:
        hit = cache_get_stale(key)
        if hit and isinstance(hit[0], dict) and _snapshot_value_usable("difficulty", hit[0].get("difficulty")):
            return float(hit[0]["difficulty"])
        return None
    try:
        from btc_data.fetchers import fetch_json

        raw = fetch_json(
            "https://mempool.space/api/v1/mining/difficulty-adjustments?interval=1m",
            timeout=8,
        )
        diff = None
        if isinstance(raw, list) and raw and isinstance(raw[0], (list, tuple)) and len(raw[0]) >= 3:
            diff = float(raw[0][2])
        if _snapshot_value_usable("difficulty", diff):
            cache_set(key, {"difficulty": diff, "fetchedAt": _now_iso(), "source": "Mempool.space"})
            return float(diff)
    except Exception:
        hit = cache_get_stale(key)
        if hit and isinstance(hit[0], dict) and _snapshot_value_usable("difficulty", hit[0].get("difficulty")):
            return float(hit[0]["difficulty"])
    return None


def _repair_snapshot_cells(cells: dict[str, dict], *, allow_live: bool = False) -> None:
    """Fix known bad cached snapshot values using disk store."""
    hr = cells.get("hash_rate") or {}
    val = hr.get("value")
    if val is not None:
        try:
            fval = float(val)
        except (TypeError, ValueError):
            fval = None
        if fval is not None and fval < 50:
            body = _store_series_body("hash_rate", ttl=86400)
            if body:
                fixed = normalize_hash_rate_ehs(
                    _latest_from_series_data(body),
                    unit=body.get("unit"),
                    from_store=True,
                )
                if fixed is not None and fixed >= 50:
                    cells["hash_rate"] = _cell(
                        fixed,
                        body.get("source") or hr.get("source") or "Blockchain.info",
                        {
                            "fetchedAt": body.get("fetchedAt") or hr.get("fetchedAt"),
                            "fromStore": True,
                            "stale": body.get("stale"),
                        },
                    )

    if _cell_value_missing("hashprice", cells.get("hashprice")):
        body = _store_series_body("hashprice", ttl=86400)
        if body:
            fixed = _latest_from_series_data(body)
            if _snapshot_value_usable("hashprice", fixed):
                cells["hashprice"] = _cell_from_series_data(body, body.get("source") or "BGeometrics")

    for diff_key in ("difficulty", "difficulty_ribbon"):
        if not _cell_value_missing(diff_key, cells.get(diff_key)):
            continue
        body = _store_series_body("difficulty", ttl=86400)
        if body and _latest_from_series_data(body) is not None:
            cells[diff_key] = _cell_from_series_data(
                body,
                cells.get(diff_key, {}).get("source") or body.get("source") or "BGeometrics",
            )
            continue
        fixed = _blockchair_difficulty_from_store()
        if _snapshot_value_usable("difficulty", fixed):
            cells["difficulty"] = _cell(
                fixed,
                "Blockchair",
                {"fromStore": True, "fetchedAt": _now_iso()},
            )

    if _cell_value_missing("funding_rate", cells.get("funding_rate")):
        try:
            from server import get_exchanges_payload

            perp = get_exchanges_payload("perp", refresh=False)
            med = _median_funding(perp.get("table") or [])
            if med is not None:
                cells["funding_rate"] = _cell(
                    med,
                    "Exchange APIs",
                    {
                        "fetchedAt": perp.get("fetchedAt"),
                        "venueCount": len(perp.get("table") or []),
                        "fromCache": True,
                    },
                )
        except Exception:
            pass

    for wealth_key, bitinfo_key in (
        ("wealth_top10_pct", "wealth_top10_pct"),
        ("rich_top100_pct", "rich_top100_pct"),
        ("rich_top1000_pct", "rich_top1000_pct"),
    ):
        if not _cell_value_missing(wealth_key, cells.get(wealth_key)):
            continue
        bitinfo = cache_get("btc:bitinfo:snapshot:v1", ttl=BITINFO_TTL) or {}
        fixed = bitinfo.get(bitinfo_key)
        if _snapshot_value_usable(wealth_key, fixed):
            wealth_sources = bitinfo.get("wealthSources") or {}
            cells[wealth_key] = _cell(
                fixed,
                wealth_sources.get(bitinfo_key) or bitinfo.get("wealthSource") or bitinfo.get("source") or "BitInfoCharts",
                {
                    "fetchedAt": bitinfo.get("fetchedAt"),
                    "stale": bitinfo.get("stale"),
                    "fromCache": True,
                },
            )

    for model_id in ("delta_balanced_price", "difficulty_ribbon"):
        if not _cell_value_missing(model_id, cells.get(model_id)):
            continue
        try:
            from btc_data.valuation_models import _fetch_model_series

            data = _fetch_model_series(model_id, refresh=False)
            if _latest_from_series_data(data) is not None:
                meta = INDICATORS.get(model_id, {})
                cells[model_id] = _cell_from_series_data(
                    data,
                    meta.get("source", "Framework"),
                )
        except Exception:
            continue

    if _cell_value_missing("difficulty_ribbon", cells.get("difficulty_ribbon")):
        diff_cell = cells.get("difficulty") or {}
        if _snapshot_value_usable("difficulty", diff_cell.get("value")):
            cells["difficulty_ribbon"] = {
                **diff_cell,
                "source": diff_cell.get("source") or "Blockchair",
                "note": "Latest difficulty (ribbon uses same base series when model cache is empty)",
            }

    # Blockchair 430 must not drop the cells. Mempool is the free fallback.
    if _cell_value_missing("difficulty", cells.get("difficulty")) or _cell_value_missing(
        "difficulty_ribbon", cells.get("difficulty_ribbon")
    ):
        fixed = (
            _mempool_difficulty(allow_live=allow_live)
            if _cell_value_missing("difficulty", cells.get("difficulty"))
            else (cells.get("difficulty") or {}).get("value")
        )
        if _snapshot_value_usable("difficulty", fixed):
            note = "mempool.space difficulty-adjustments"
            if _cell_value_missing("difficulty", cells.get("difficulty")):
                cells["difficulty"] = _cell(
                    fixed,
                    "Mempool.space",
                    {"fetchedAt": _now_iso(), "note": note},
                )
            if _cell_value_missing("difficulty_ribbon", cells.get("difficulty_ribbon")):
                cells["difficulty_ribbon"] = _cell(
                    fixed,
                    "Mempool.space",
                    {"fetchedAt": _now_iso(), "note": note},
                )
        else:
            reason = "Blockchair unavailable and mempool difficulty missing"
            for key in ("difficulty", "difficulty_ribbon"):
                if not _cell_value_missing(key, cells.get(key)):
                    continue
                cells[key] = _cell(
                    None,
                    "unavailable",
                    {
                        "unavailable": True,
                        "stale": True,
                        "status": "unavailable",
                        "error": reason,
                        "reason": reason,
                    },
                )


def _median_funding(perp_table: list[dict]) -> float | None:
    rates = []
    for row in perp_table:
        pct = row.get("fundingPct")
        if pct is not None:
            rates.append(float(pct))
    if not rates:
        return None
    rates.sort()
    mid = len(rates) // 2
    if len(rates) % 2:
        return rates[mid]
    return (rates[mid - 1] + rates[mid]) / 2


def _series_asof_epoch(data: dict[str, Any] | None) -> int | None:
    if not isinstance(data, dict):
        return None
    text = _data_as_of_from_series_data(data)
    if not text:
        return None
    try:
        return int(calendar.timegm(time.strptime(str(text)[:10], "%Y-%m-%d")))
    except (ValueError, OverflowError):
        return None


def _series_is_recent(data: dict[str, Any] | None, *, days: float = 3) -> bool:
    epoch = _series_asof_epoch(data)
    if epoch is None:
        return False
    return (time.time() - epoch) <= days * 86400


def _prefer_later_series(
    store: dict[str, Any] | None,
    live: dict[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    """Pick the later as-of series. The second value is True when that series is a stale store."""

    def usable(body: dict[str, Any] | None) -> bool:
        return isinstance(body, dict) and _latest_from_series_data(body) is not None

    store_ok = usable(store)
    live_ok = usable(live)
    if store_ok and live_ok:
        store_epoch = _series_asof_epoch(store) or 0
        live_epoch = _series_asof_epoch(live) or 0
        if store_epoch > live_epoch:
            return store, not _series_is_recent(store)
        if live_epoch > store_epoch:
            return live, False
        return live, False
    if live_ok:
        return live, False
    if store_ok:
        return store, not _series_is_recent(store)
    return {}, False


def _merge_address_series(store: dict[str, Any] | None, chart: dict[str, Any] | None) -> dict[str, Any]:
    """Keep the longer store history and the later chart point. Does not write the store."""
    store = store if isinstance(store, dict) else {}
    chart = chart if isinstance(chart, dict) else {}
    by_key: dict[str, dict] = {}

    def _put(point: dict) -> None:
        if not isinstance(point, dict):
            return
        sec = _series_point_seconds(point)
        key = str(point.get("date") or "")[:10] or (str(sec) if sec is not None else "")
        if key:
            by_key[key] = point

    for point in store.get("series") or []:
        _put(point)
    for point in chart.get("series") or []:
        _put(point)
    chart_latest = chart.get("latest") if isinstance(chart.get("latest"), dict) else None
    if chart_latest:
        _put(chart_latest)
    series = sorted(by_key.values(), key=lambda point: _series_point_seconds(point) or 0)
    latest = series[-1] if series else None
    return {
        "series": series,
        "latest": latest,
        "source": chart.get("source") or store.get("source") or "Blockchain.info",
        "fetchedAt": chart.get("fetchedAt") or store.get("fetchedAt"),
        "stale": bool(chart.get("stale")) and latest is None,
    }


def _active_address_series_body(*, refresh: bool = False) -> dict[str, Any]:
    """Series endpoint and the snapshot cell share the later active-address point."""
    from btc_data.store import read_series_cached as _read_store

    chart = _chart_active_address_series(refresh=refresh)
    store = _read_store("active_addresses", ttl=86400) or {}
    if not (store.get("series") or store.get("latest")):
        store = {}
    return _merge_address_series(store, chart)


def _chart_active_address_series(
    *,
    refresh: bool = False,
    live: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Latest active-address point the chart uses. Never calls write_series."""
    from btc_data.fetchers import fetch_blockchain_chart as _fetch_chart
    from btc_data.store import read_series_cached as _read_store

    store = _read_store("active_addresses", ttl=86400) or {}
    if not (store.get("series") or store.get("latest")):
        store = {}
    fetched = live
    store_recent = _series_is_recent(store)
    if fetched is None and (refresh or not store_recent):
        try:
            fetched = _fetch_chart(
                "n-unique-addresses",
                "30days",
                refresh=bool(refresh or not store_recent),
            )
        except Exception:
            fetched = None
    chosen, stale_store = _prefer_later_series(store or None, fetched)
    latest = chosen.get("latest") if isinstance(chosen, dict) else None
    series = (chosen.get("series") or []) if isinstance(chosen, dict) else []
    if not isinstance(latest, dict) and series:
        latest = series[-1]
    return {
        "latest": latest if isinstance(latest, dict) else None,
        "series": series,
        "source": (chosen.get("source") if isinstance(chosen, dict) else None) or "Blockchain.info",
        "fetchedAt": chosen.get("fetchedAt") if isinstance(chosen, dict) else None,
        "fromStore": bool(store) and chosen is store,
        "stale": bool(stale_store),
    }


def _active_address_cell(bitinfo: dict[str, Any], active_chart: dict[str, Any]) -> dict:
    """Snapshot cell uses the same series the chart reads, including its as-of date."""
    series_val = _latest_from_series_data(active_chart) if active_chart else None
    series_asof = _data_as_of_from_series_data(active_chart) if active_chart else None
    series_source = None
    if isinstance(active_chart, dict):
        series_source = active_chart.get("source")
        latest = active_chart.get("latest")
        if not series_source and isinstance(latest, dict):
            series_source = latest.get("source")
    if series_val is not None:
        extra = {
            "fetchedAt": active_chart.get("fetchedAt"),
            "dataAsOf": series_asof,
        }
        if active_chart.get("stale"):
            extra["stale"] = True
        return _cell(
            series_val,
            series_source or "Blockchain.info",
            extra,
        )
    bit_val = bitinfo.get("active_addresses_24h") if isinstance(bitinfo, dict) else None
    return _cell(
        bit_val,
        "BitInfoCharts" if bit_val is not None else "Blockchain.info",
        {"fetchedAt": (bitinfo or {}).get("fetchedAt"), "dataAsOf": None},
    )


def _assemble_snapshot_cells(
    *,
    bitinfo: dict[str, Any],
    dominance: dict[str, Any],
    oi: dict[str, Any],
    fng: dict[str, Any],
    perp: dict[str, Any],
    mvrv: dict[str, Any],
    mvrv_z: dict[str, Any],
    realized: dict[str, Any],
    hodl: dict[str, Any],
    puell: dict[str, Any],
    active_chart: dict[str, Any],
    hash_chart: dict[str, Any],
    netflow: dict[str, Any],
    mempool: dict[str, Any],
) -> dict[str, dict]:
    hodl_1y = _hodl_waves_1y_plus(hodl)
    bitinfo_extra = {"fetchedAt": bitinfo.get("fetchedAt")}
    if bitinfo.get("error"):
        bitinfo_extra["error"] = bitinfo.get("error")
    if bitinfo.get("stale"):
        bitinfo_extra["stale"] = True

    wealth_sources = bitinfo.get("wealthSources") or {}

    def _wealth_source(key: str) -> str:
        return wealth_sources.get(key) or bitinfo.get("wealthSource") or bitinfo.get("source") or "BitInfoCharts"

    return {
        "rich_top100_pct": _cell(bitinfo.get("rich_top100_pct"), _wealth_source("rich_top100_pct"), bitinfo_extra),
        "rich_top1000_pct": _cell(bitinfo.get("rich_top1000_pct"), _wealth_source("rich_top1000_pct"), bitinfo_extra),
        "wealth_top10_pct": _cell(bitinfo.get("wealth_top10_pct"), _wealth_source("wealth_top10_pct"), bitinfo_extra),
        "active_addresses": _active_address_cell(bitinfo, active_chart),
        "hash_rate": _cell(
            _hash_rate_snapshot_ehs(bitinfo, hash_chart, from_store=hash_chart.get("fromStore", False)),
            "BitInfoCharts" if bitinfo.get("hash_rate_zhs") else "Blockchain.info",
            {"fetchedAt": bitinfo.get("fetchedAt") or hash_chart.get("fetchedAt")},
        ),
        "exchange_netflow": _cell(
            (netflow.get("latest") or {}).get("value"),
            "Coin Metrics Community",
            {
                "fetchedAt": netflow.get("fetchedAt"),
                "error": netflow.get("error"),
                "stale": netflow.get("stale"),
                "note": netflow.get("note"),
                "preliminary": bool((netflow.get("latest") or {}).get("preliminary")),
            },
        ),
        "mempool_fees": _cell(
            mempool.get("value"),
            "Mempool.space",
            {
                "fetchedAt": mempool.get("fetchedAt"),
                "error": mempool.get("error"),
                "fastFee": mempool.get("fast_fee"),
                "hourFee": mempool.get("hour_fee"),
                "mempoolCount": mempool.get("mempool_count"),
            },
        ),
        "puell_multiple": _cell_from_series_data(
            {
                "latest": puell.get("latest"),
                "series": puell.get("series"),
                "fetchedAt": puell.get("fetchedAt"),
                "error": puell.get("error"),
                "isEstimate": (puell.get("source") or "").startswith("Computed"),
                "source": puell.get("source") or "Computed · Blockchain.info",
            },
            puell.get("source") or "Computed · Blockchain.info",
        ),
        "mvrv": _cell_from_series_data(
            {
                "latest": mvrv.get("latest"),
                "series": mvrv.get("series"),
                "fetchedAt": mvrv.get("fetchedAt"),
                "error": mvrv.get("error"),
                "stale": mvrv.get("stale"),
                "source": mvrv.get("source") or "BGeometrics",
            },
            "BGeometrics",
        ),
        "mvrv_z_score": _cell_from_series_data(
            {
                "latest": mvrv_z.get("latest"),
                "series": mvrv_z.get("series"),
                "fetchedAt": mvrv_z.get("fetchedAt"),
                "error": mvrv_z.get("error"),
                "stale": mvrv_z.get("stale"),
                "source": mvrv_z.get("source") or "BGeometrics",
            },
            "BGeometrics",
        ),
        "realized_price": _cell_from_series_data(
            {
                "latest": realized.get("latest"),
                "series": realized.get("series"),
                "fetchedAt": realized.get("fetchedAt"),
                "error": realized.get("error"),
                "stale": realized.get("stale"),
                "source": realized.get("source") or "BGeometrics",
            },
            "BGeometrics",
        ),
        "hodl_waves_1y_plus": _cell_from_series_data(
            {
                "latest": {"value": hodl_1y, "date": (hodl.get("latest") or {}).get("date")}
                if hodl_1y is not None
                else None,
                "series": hodl.get("series"),
                "fetchedAt": hodl.get("fetchedAt"),
                "error": hodl.get("error"),
                "mayProxy": True,
                "source": hodl.get("source") or "BGeometrics",
            },
            "BGeometrics",
        ),
        "fear_greed": _cell(
            (fng.get("latest") or {}).get("value"),
            "Alternative.me",
            {
                "fetchedAt": fng.get("fetchedAt"),
                "classification": (fng.get("latest") or {}).get("classification"),
            },
        ),
        "funding_rate": _cell(
            _median_funding(perp.get("table") or []),
            "Exchange APIs",
            {"fetchedAt": perp.get("fetchedAt"), "venueCount": len(perp.get("table") or [])},
        ),
        "open_interest": _cell(
            oi.get("value"),
            "Binance Futures",
            {"fetchedAt": oi.get("fetchedAt"), "error": oi.get("error")},
        ),
        "btc_dominance": _cell(
            dominance.get("value"),
            dominance.get("source") or "CoinGecko",
            {
                "fetchedAt": dominance.get("fetchedAt"),
                "error": dominance.get("error"),
                "note": "Snapshot from CoinGecko; chart uses BGeometrics history",
            },
        ),
    }


def _build_fast_snapshot_cells() -> dict[str, dict]:
    from cache.legacy import legacy_cache_get

    bitinfo = cache_get("btc:bitinfo:snapshot:v1", ttl=BITINFO_TTL) or {}
    dominance = cache_get("btc:coingecko:dominance:v1", ttl=3600) or {}
    oi = cache_get("btc:binance:oi:v2", ttl=900) or {}
    mempool = cache_get("btc:mempool:fees:v1", ttl=900) or {}
    puell = cache_get("btc:puell:computed:v1", ttl=86400) or {}
    fng = legacy_cache_get("misc:fear-greed", 14400) or {}
    perp: dict[str, Any] = {"table": [], "fetchedAt": _now_iso(), "source": "Exchange APIs"}
    try:
        from server import get_exchanges_payload

        perp = get_exchanges_payload("perp", refresh=False) or perp
    except Exception:
        pass
    netflow = _fetch_netflow_snapshot(refresh=False)
    bg_kpis = _fetch_bg_kpi_snapshot(refresh=False)

    hash_body = _store_series_body("hash_rate", ttl=86400) or {}
    active_chart = _chart_active_address_series(refresh=False)
    hash_chart = {
        "latest": hash_body.get("latest") or ((hash_body.get("series") or [None])[-1]),
        "fetchedAt": hash_body.get("fetchedAt"),
        "unit": hash_body.get("unit") or ("EH/s" if hash_body else None),
        "fromStore": bool(hash_body),
    }
    if not (puell.get("latest") or puell.get("series")):
        puell_body = _store_series_body("puell_multiple", ttl=86400) or {}
        puell = {
            "latest": puell_body.get("latest"),
            "source": puell_body.get("source"),
            "fetchedAt": puell_body.get("fetchedAt"),
            "error": puell_body.get("error"),
        }

    cells = _assemble_snapshot_cells(
        bitinfo=bitinfo,
        dominance=dominance,
        oi=oi,
        fng=fng,
        perp=perp,
        mvrv=bg_kpis.get("mvrv") or {},
        mvrv_z=bg_kpis.get("mvrv_z_score") or {},
        realized=bg_kpis.get("realized_price") or {},
        hodl=bg_kpis.get("hodl_waves") or {},
        puell=puell,
        active_chart=active_chart,
        hash_chart=hash_chart,
        netflow=netflow,
        mempool=mempool,
    )
    for metric in ("sopr", "nupl", "supply_in_profit", "mvrv", "hash_rate"):
        if not _cell_value_missing(metric, cells.get(metric)):
            continue
        body = _store_series_body(metric, ttl=86400) or {}
        if _latest_from_series_data(body) is None:
            continue
        cells[metric] = _cell_from_series_data(
            body, body.get("source") or "BGeometrics"
        )
    return cells


def _finalize_snapshot_payload(
    cells: dict[str, dict],
    *,
    source_chain: str,
    fast_path: bool = False,
    from_cache: bool = False,
    refresh: bool = False,
) -> dict[str, Any]:
    """Enrich from disk store, repair known bad values, refresh indicator catalog."""
    if not fast_path:
        _enrich_snapshot_cells(cells, refresh=refresh)
    try:
        _repair_snapshot_cells(cells, allow_live=refresh)
    except Exception:
        pass
    errors: list[str] = []
    stale_count = 0
    for key, cell in cells.items():
        if not isinstance(cell, dict):
            continue
        # Prefer registry TTL when available
        registry_key = _REGISTRY_SNAPSHOT_ALIASES.get(key, key)
        spec = REGISTRY.get(registry_key)
        ttl = int(getattr(spec, "ttl", 86_400) or 86_400)
        _apply_cell_freshness(cell, ttl=ttl)
        if cell.get("stale"):
            stale_count += 1
        if cell.get("error"):
            errors.append(f"{key}: {cell['error']}")
    return {
        "cells": cells,
        "indicators": _indicator_list(),
        "fetchedAt": _now_iso(),
        "errors": sorted(set(errors)),
        "partial": bool(errors),
        "staleCount": stale_count,
        "sourceChain": source_chain,
        "fastPath": fast_path,
        "fromCache": from_cache,
    }


_SNAPSHOT_LIVE_KEYS = (
    "rich_top100_pct",
    "rich_top1000_pct",
    "wealth_top10_pct",
    "exchange_netflow",
    "hodl_waves_1y_plus",
    "fear_greed",
    "open_interest",
    "btc_dominance",
    "mempool_fees",
)


def _fill_missing_snapshot_cells(cells: dict[str, dict]) -> dict[str, dict]:
    """Live-fetch snapshot cells the cold cache path otherwise leaves null."""
    from server import get_fear_greed_payload

    need = {key for key in _SNAPSHOT_LIVE_KEYS if _cell_value_missing(key, cells.get(key))}
    if not need:
        return cells
    jobs: dict[str, Callable] = {}
    if need & {"rich_top100_pct", "rich_top1000_pct", "wealth_top10_pct"}:
        jobs["bitinfo"] = lambda: fetch_bitinfo_snapshot(refresh=True)
    if "exchange_netflow" in need:
        jobs["netflow"] = lambda: _fetch_netflow_snapshot(refresh=True)
    if "hodl_waves_1y_plus" in need:
        jobs["hodl"] = lambda: _fetch_bg_kpi_snapshot(refresh=True)
    if "fear_greed" in need:
        jobs["fng"] = lambda: get_fear_greed_payload(refresh=True)
    if "open_interest" in need:
        jobs["oi"] = lambda: fetch_binance_open_interest(refresh=True)
    if "btc_dominance" in need:
        jobs["dom"] = lambda: fetch_coingecko_dominance(refresh=True)
    if "mempool_fees" in need:
        jobs["mempool"] = lambda: fetch_mempool_fees(refresh=True)

    data: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {key: pool.submit(fn) for key, fn in jobs.items()}
        for key, fut in futures.items():
            try:
                data[key] = fut.result(timeout=25)
            except Exception as exc:
                data[key] = {"error": str(exc), "fetchedAt": _now_iso()}

    bitinfo = data.get("bitinfo") or {}
    if bitinfo:
        extra = {"fetchedAt": bitinfo.get("fetchedAt")}
        if bitinfo.get("error"):
            extra["error"] = bitinfo.get("error")
        wealth_sources = bitinfo.get("wealthSources") or {}
        for key in ("rich_top100_pct", "rich_top1000_pct", "wealth_top10_pct"):
            if key not in need:
                continue
            src = wealth_sources.get(key) or bitinfo.get("wealthSource") or bitinfo.get("source") or "BitInfoCharts"
            if bitinfo.get(key) is not None:
                cells[key] = _cell(bitinfo.get(key), src, extra)
            elif bitinfo.get("error"):
                cells[key] = _cell(None, src, {**extra, "error": bitinfo.get("error")})

    netflow = data.get("netflow") or {}
    if "exchange_netflow" in need and (netflow.get("latest") or {}).get("value") is not None:
        cells["exchange_netflow"] = _cell(
            (netflow.get("latest") or {}).get("value"),
            "Coin Metrics Community",
            {"fetchedAt": netflow.get("fetchedAt"), "error": netflow.get("error")},
        )

    hodl_body = (data.get("hodl") or {}).get("hodl_waves") or {}
    hodl_1y = _hodl_waves_1y_plus(hodl_body) if hodl_body else None
    if hodl_1y is None and isinstance(hodl_body.get("latest"), dict):
        latest_val = hodl_body["latest"].get("value")
        if latest_val is not None:
            try:
                hodl_1y = float(latest_val)
            except (TypeError, ValueError):
                hodl_1y = None
    if "hodl_waves_1y_plus" in need and hodl_1y is not None:
        cells["hodl_waves_1y_plus"] = _cell(
            hodl_1y,
            hodl_body.get("source") or "BGeometrics",
            {"fetchedAt": hodl_body.get("fetchedAt")},
        )

    fng = data.get("fng") or {}
    fng_val = (fng.get("latest") or {}).get("value")
    if "fear_greed" in need and fng_val is not None:
        cells["fear_greed"] = _cell(
            fng_val,
            "Alternative.me",
            {
                "fetchedAt": fng.get("fetchedAt"),
                "classification": (fng.get("latest") or {}).get("classification"),
            },
        )

    oi = data.get("oi") or {}
    if "open_interest" in need and oi.get("value"):
        cells["open_interest"] = _cell(
            oi.get("value"),
            oi.get("source") or "Binance Futures",
            {"fetchedAt": oi.get("fetchedAt"), "error": oi.get("error")},
        )

    dominance = data.get("dom") or {}
    if "btc_dominance" in need and dominance.get("value") is not None:
        cells["btc_dominance"] = _cell(
            dominance.get("value"),
            dominance.get("source") or "CoinGecko",
            {"fetchedAt": dominance.get("fetchedAt"), "error": dominance.get("error")},
        )

    mempool = data.get("mempool") or {}
    # A real 0 sat/vB fee is a reading. Only a missing value is a hole.
    if "mempool_fees" in need and mempool.get("value") is not None:
        cells["mempool_fees"] = _cell(
            mempool.get("value"),
            "Mempool.space",
            {
                "fetchedAt": mempool.get("fetchedAt"),
                "error": mempool.get("error"),
                "fastFee": mempool.get("fast_fee"),
                "hourFee": mempool.get("hour_fee"),
                "mempoolCount": mempool.get("mempool_count"),
            },
        )
    return cells


_SNAPSHOT_CACHE_KEY = "btc:bundle:snapshot:v13"
_SNAPSHOT_TTL = 900
_SNAPSHOT_BUILD_LOCK = threading.Lock()


def _tag_stale_snapshot(payload: dict[str, Any], age_sec: float | None) -> dict[str, Any]:
    out = dict(payload)
    out["cells"] = dict(payload.get("cells") or {})
    out["stale"] = True
    out["status"] = "STALE"
    out["fromCache"] = True
    if age_sec is not None:
        out["ageSec"] = round(float(age_sec), 1)
    return out


def _empty_snapshot_shell() -> dict[str, Any]:
    """Immediate answer when nothing has been persisted yet. The build runs beside it."""
    return {
        "cells": {},
        "indicators": [],
        "fetchedAt": None,
        "errors": ["NO DATA"],
        "partial": True,
        "staleCount": 0,
        "sourceChain": "persisted snapshot",
        "fastPath": True,
        "fromCache": False,
        "stale": True,
        "unavailable": True,
        "reason": "cold start, warming",
        "warming": True,
        "status": "STALE",
        "error": "NO DATA",
    }


def _restamp_netflow_preliminary(payload: dict[str, Any]) -> dict[str, Any]:
    """Copy the flagged series bit onto a stored snapshot cell. No network, no rebuild."""
    cells = payload.get("cells")
    if not isinstance(cells, dict) or "exchange_netflow" not in cells:
        return payload
    cell = cells.get("exchange_netflow")
    if not isinstance(cell, dict):
        return payload
    try:
        body = _fetch_netflow_snapshot(refresh=False)
    except Exception:
        return payload
    latest = body.get("latest") if isinstance(body, dict) else None
    if not isinstance(latest, dict):
        return payload
    preliminary = bool(body.get("latestPreliminary")) if "latestPreliminary" in body else bool(latest.get("preliminary"))
    out = dict(payload)
    out_cells = dict(cells)
    out_cells["exchange_netflow"] = {**cell, "preliminary": preliminary}
    out["cells"] = out_cells
    return out


def _kick_snapshot_build() -> None:
    """One background rebuild. A warm-loop build that already holds the lock is left alone."""
    if not _SNAPSHOT_BUILD_LOCK.acquire(blocking=False):
        return

    def _run() -> None:
        try:
            _build_snapshot_refresh()
        except Exception as exc:
            print(f"Snapshot background build skipped: {exc}", flush=True)
        finally:
            _SNAPSHOT_BUILD_LOCK.release()

    threading.Thread(target=_run, daemon=True, name="btc-snapshot-refresh").start()


def _cold_start_snapshot() -> dict[str, Any] | None:
    """Inline snapshot for a cold instance with nothing persisted. None if no cell filled."""
    if not _SNAPSHOT_BUILD_LOCK.acquire(blocking=False):
        return None
    try:
        cells = _fill_missing_snapshot_cells({})
        cells = {k: v for k, v in (cells or {}).items() if isinstance(v, dict)}
        if not any(
            isinstance(cell, dict) and cell.get("value") is not None for cell in cells.values()
        ):
            return None
        payload = _finalize_snapshot_payload(
            cells,
            source_chain="Cold-start live fill · Alternative.me · CoinGecko · Coin Metrics · Mempool.space · exchanges",
            fast_path=True,
            from_cache=False,
            refresh=False,
        )
        payload["coldStart"] = True
        payload["warming"] = False
        missing = [k for k in _SNAPSHOT_LIVE_KEYS if _cell_value_missing(k, cells.get(k))]
        if missing:
            payload["partial"] = True
            payload["missingCells"] = missing
        if payload.get("cells"):
            cache_set(_SNAPSHOT_CACHE_KEY, payload, ttl=_SNAPSHOT_TTL)
        return _restamp_netflow_preliminary(payload)
    except Exception as exc:
        print(f"Cold-start snapshot skipped: {exc}", flush=True)
        return None
    finally:
        _SNAPSHOT_BUILD_LOCK.release()


def get_snapshot_payload(*, refresh: bool = False) -> dict[str, Any]:
    """Serve a stored snapshot at once. A refresh rebuilds under one shared lock.

    The previous copy stays readable until the new one is written. Requests do not
    wait on the warm pass.
    """
    if not refresh:
        cached = cache_get(_SNAPSHOT_CACHE_KEY, ttl=_SNAPSHOT_TTL)
        if isinstance(cached, dict):
            cells = dict(cached.get("cells") or {})
            if not any(_cell_value_missing(key, cells.get(key)) for key in _SNAPSHOT_LIVE_KEYS):
                # A complete snapshot is returned as stored. Freshness is not recomputed.
                out = dict(cached)
                out["fromCache"] = True
                out["cells"] = cells
                return _restamp_netflow_preliminary(out)
        stale = cache_get_stale(_SNAPSHOT_CACHE_KEY)
        if stale and isinstance(stale[0], dict):
            _kick_snapshot_build()
        elif isinstance(cached, dict):
            _kick_snapshot_build()
        if stale and isinstance(stale[0], dict):
            data, age = stale
            return _restamp_netflow_preliminary(_tag_stale_snapshot(data, age))
        if isinstance(cached, dict):
            return _restamp_netflow_preliminary(_tag_stale_snapshot(cached, 0.0))
        # Serverless freezes background threads once the response is sent, so the
        # warm-up thread never lands a snapshot. Build a bounded live snapshot inline.
        built = _cold_start_snapshot()
        if built is not None:
            return built
        return _empty_snapshot_shell()

    with _SNAPSHOT_BUILD_LOCK:
        return _build_snapshot_refresh()


def _build_snapshot_refresh() -> dict[str, Any]:
    from server import get_fear_greed_payload

    refresh = True
    cache_key = _SNAPSHOT_CACHE_KEY

    jobs: dict[str, tuple[Callable, tuple, dict]] = {
        "bitinfo": (fetch_bitinfo_snapshot, (), {"refresh": refresh}),
        "dominance": (fetch_coingecko_dominance, (), {"refresh": refresh}),
        "oi": (fetch_binance_open_interest, (), {"refresh": refresh}),
        "fng": (get_fear_greed_payload, (), {"refresh": refresh}),
        "perp": (_fetch_perp_snapshot, (), {"refresh": refresh}),
        "puell": (compute_puell_multiple, (), {"refresh": refresh}),
        "active_chart": (fetch_blockchain_chart, ("n-unique-addresses", "30days"), {"refresh": refresh}),
        "hash_chart": (fetch_blockchain_chart, ("hash-rate", "30days"), {"refresh": refresh}),
        "netflow": (_fetch_netflow_snapshot, (), {"refresh": refresh}),
        "mempool": (fetch_mempool_fees, (), {"refresh": refresh}),
    }

    data: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            key: pool.submit(_safe_fetch, key, fn, *args, **kwargs)
            for key, (fn, args, kwargs) in jobs.items()
        }
        for key, fut in futures.items():
            timeout = _SNAPSHOT_JOB_TIMEOUTS.get(key, 40)
            try:
                data[key] = fut.result(timeout=timeout)
            except Exception as exc:
                data[key] = {
                    "error": str(exc),
                    "fetchedAt": _now_iso(),
                    "source": key,
                }

    with ThreadPoolExecutor(max_workers=1) as pool:
        bg_fut = pool.submit(_safe_fetch, "bgeometrics", _fetch_bg_kpi_snapshot, refresh=refresh)
        try:
            bg_kpis = bg_fut.result(timeout=25)
        except Exception as exc:
            bg_kpis = {"error": str(exc), "fetchedAt": _now_iso(), "source": "BGeometrics"}

    bitinfo = data["bitinfo"]
    dominance = data["dominance"]
    oi = data["oi"]
    fng = data["fng"]
    perp = data["perp"]
    mvrv = bg_kpis.get("mvrv") or {}
    mvrv_z = bg_kpis.get("mvrv_z_score") or {}
    realized = bg_kpis.get("realized_price") or {}
    hodl = bg_kpis.get("hodl_waves") or {}
    puell = data["puell"]
    active_chart = _chart_active_address_series(refresh=True, live=data.get("active_chart"))
    hash_chart = data["hash_chart"]
    netflow = data["netflow"]
    mempool = data["mempool"]

    cells = _assemble_snapshot_cells(
        bitinfo=bitinfo,
        dominance=dominance,
        oi=oi,
        fng=fng,
        perp=perp,
        mvrv=mvrv,
        mvrv_z=mvrv_z,
        realized=realized,
        hodl=hodl,
        puell=puell,
        active_chart=active_chart,
        hash_chart=hash_chart,
        netflow=netflow,
        mempool=mempool,
    )

    errors = _collect_errors(
        bitinfo,
        dominance,
        oi,
        netflow,
        mempool,
        hodl,
        puell,
        active_chart,
        hash_chart,
    )
    for key in ("mvrv", "mvrv_z_score", "realized_price", "hodl_waves"):
        payload = bg_kpis.get(key) or {}
        if payload.get("error"):
            errors.append(f"{key}: {payload['error']}")
    payload = _finalize_snapshot_payload(
        cells,
        source_chain=(
            "BitInfoCharts → Blockchain.info → BGeometrics → "
            "Coin Metrics → Mempool.space → Exchanges · Santiment store"
        ),
        fast_path=False,
        from_cache=False,
        refresh=True,
    )
    payload["errors"] = sorted(set(errors + payload.get("errors", [])))
    payload["partial"] = bool(payload["errors"])
    cache_set(cache_key, payload, ttl=900)
    return payload


def _strip_error_if_series(data: dict[str, Any]) -> dict[str, Any]:
    if data.get("series") and data.get("error"):
        return {**data, "error": None}
    return data


def _rehydrate_bundle_charts(
    cached: dict[str, Any],
    series_keys: tuple[str, ...],
) -> dict[str, Any]:
    """Fill empty/error chart slots from disk store when a bundle cache entry is stale."""
    charts = dict(cached.get("charts") or {})
    errors = list(cached.get("errors") or [])
    patched = False
    refresh_registry()
    for key in series_keys:
        chart = charts.get(key) or {}
        if chart.get("series"):
            continue
        if key not in REGISTRY or not REGISTRY[key].enabled:
            continue
        data = get_metric_data(key, refresh=False)
        data = _strip_error_if_series(data)
        if not data.get("series"):
            continue
        charts[key] = _chart_from_payload(key, data)
        errors = [e for e in errors if not e.startswith(f"{key}:")]
        patched = True
    if not patched:
        return cached
    return {
        **cached,
        "charts": charts,
        "errors": sorted(set(errors)),
        "partial": bool(errors),
    }


def _chart_from_payload(key: str, data: dict[str, Any]) -> dict[str, Any]:
    data = _strip_error_if_series(data)
    return {
        "indicator": key,
        "series": data.get("series") or [],
        "latest": data.get("latest"),
        "source": data.get("source"),
        "fetchedAt": data.get("fetchedAt"),
        "error": data.get("error"),
        "stale": data.get("stale"),
        "fromCache": data.get("fromCache"),
        "fromStore": data.get("fromStore"),
        "note": data.get("note"),
    }


def get_flows_payload(*, timespan: str = "all", refresh: bool = False) -> dict[str, Any]:
    cache_key = f"btc:bundle:flows:v1:{timespan}"
    if not refresh:
        cached = cache_get(cache_key, ttl=BGEOMETRICS_TTL)
        if cached is not None:
            return _apply_timespan_to_charts({**cached, "fromCache": True}, timespan)

    charts: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    netflow = _safe_fetch("exchange_netflow", fetch_exchange_netflow_series, refresh=refresh)
    charts["exchange_netflow"] = _chart_from_payload("exchange_netflow", netflow)
    if netflow.get("error") and not netflow.get("series"):
        errors.append(f"exchange_netflow: {netflow['error']}")

    for key in ("exchange_inflow", "exchange_outflow", "exchange_balance"):
        data = _safe_fetch(key, fetch_coinmetrics_series, key, refresh=refresh)
        charts[key] = _chart_from_payload(key, data)
        if data.get("error") and not data.get("series"):
            errors.append(f"{key}: {data['error']}")

    etf = _safe_fetch("etf_flow_btc", fetch_bgeometrics_series, "etf_flow_btc", refresh=refresh)
    charts["etf_flow_btc"] = _chart_from_payload("etf_flow_btc", etf)
    if etf.get("error") and not etf.get("series"):
        errors.append(f"etf_flow_btc: {etf['error']}")

    payload = {
        "charts": charts,
        "timespan": timespan,
        "fetchedAt": _now_iso(),
        "errors": sorted(set(errors)),
        "partial": bool(errors),
        "chartInfo": CHART_INFO,
        "sourceChain": "Coin Metrics Community + BGeometrics (sequential)",
    }
    payload = _apply_timespan_to_charts(payload, timespan)
    cache_set(cache_key, payload)
    return payload


def get_network_payload(*, timespan: str = "all", refresh: bool = False) -> dict[str, Any]:
    cache_key = f"btc:bundle:network:v1:{timespan}"
    if not refresh:
        cached = cache_get(cache_key, ttl=BGEOMETRICS_TTL)
        if cached is not None:
            return _apply_timespan_to_charts({**cached, "fromCache": True}, timespan)

    charts: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for key in NETWORK_SERIES_KEYS:
        data = _safe_fetch(key, fetch_coinmetrics_series, key, refresh=refresh)
        charts[key] = _chart_from_payload(key, data)
        if data.get("error") and not data.get("series"):
            errors.append(f"{key}: {data['error']}")

    mempool = _safe_fetch("mempool", fetch_mempool_fees, refresh=refresh)
    if mempool.get("error"):
        errors.append(f"mempool: {mempool['error']}")

    payload = {
        "charts": charts,
        "mempool": mempool,
        "timespan": timespan,
        "fetchedAt": _now_iso(),
        "errors": sorted(set(errors)),
        "partial": bool(errors),
        "chartInfo": CHART_INFO,
        "sourceChain": "Coin Metrics Community + Mempool.space",
    }
    payload = _apply_timespan_to_charts(payload, timespan)
    cache_set(cache_key, payload)
    return payload


def _hodl_waves_1y_plus(hodl_payload: dict) -> float | None:
    series = hodl_payload.get("series") or []
    if not series:
        return None
    latest = series[-1]
    val = latest.get("value")
    if val is not None and val > 0:
        return float(val)
    return None


def get_distribution_payload(*, refresh: bool = False) -> dict[str, Any]:
    with ThreadPoolExecutor(max_workers=2) as pool:
        bitinfo_f = pool.submit(_safe_fetch, "bitinfo", fetch_bitinfo_snapshot, refresh=refresh)
        cohorts_f = pool.submit(_safe_fetch, "cohorts", fetch_bitinfo_wallet_cohorts, refresh=refresh)
        bitinfo = bitinfo_f.result()
        cohorts = cohorts_f.result()

    errors = _collect_errors(bitinfo, cohorts)
    return {
        "wealth": {
            "top10_pct": bitinfo.get("wealth_top10_pct"),
            "top100_pct": bitinfo.get("rich_top100_pct"),
            "top1000_pct": bitinfo.get("rich_top1000_pct"),
            "top10000_pct": bitinfo.get("wealth_top10000_pct"),
            "top100_btc": bitinfo.get("top100_btc"),
        },
        "cohorts": cohorts.get("cohorts") or [],
        "source": "BitInfoCharts",
        "fetchedAt": bitinfo.get("fetchedAt") or cohorts.get("fetchedAt"),
        "note": "Address-level distribution; not entity-adjusted. Exchange cold wallets may inflate whale counts.",
        "errors": errors,
        "partial": bool(errors),
    }


def get_intelligence_payload(
    *,
    timespan: str = "all",
    refresh: bool = False,
) -> dict[str, Any]:
    cache_key = f"btc:bundle:intelligence:v2:{timespan}"
    if not refresh:
        cached = cache_get(cache_key, ttl=BGEOMETRICS_TTL)
        if cached is not None:
            cached = _rehydrate_bundle_charts(cached, INTELLIGENCE_SERIES_KEYS)
            return _apply_timespan_to_charts({**cached, "fromCache": True}, timespan)

    charts: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for key in INTELLIGENCE_SERIES_KEYS:
        # Store-first: only hit live APIs when refresh=True or disk is empty/stale.
        data = get_metric_data(key, refresh=refresh)
        data = _strip_error_if_series(data)
        charts[key] = _chart_from_payload(key, data)
        if data.get("error") and not data.get("series"):
            errors.append(f"{key}: {data['error']}")

    payload = {
        "charts": charts,
        "timespan": timespan,
        "fetchedAt": _now_iso(),
        "errors": sorted(set(errors)),
        "partial": bool(errors),
        "chartInfo": CHART_INFO,
        "sourceChain": "BGeometrics + Santiment · store-first",
    }
    payload = _apply_timespan_to_charts(payload, timespan)
    cache_set(cache_key, payload)
    return payload


def get_miner_payload(
    *,
    timespan: str = "all",
    refresh: bool = False,
) -> dict[str, Any]:
    cache_key = f"btc:bundle:miner:v1:{timespan}"
    if not refresh:
        cached = cache_get(cache_key, ttl=BGEOMETRICS_TTL)
        if cached is not None:
            cached = _rehydrate_bundle_charts(cached, MINER_SERIES_KEYS)
            return _apply_timespan_to_charts({**cached, "fromCache": True}, timespan)

    charts: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for key in MINER_SERIES_KEYS:
        if key == "puell_multiple" and not refresh:
            stored = get_metric_data("puell_multiple", refresh=False)
            if stored.get("series"):
                data = stored
            else:
                data = _safe_fetch("puell", compute_puell_multiple, refresh=refresh)
        else:
            data = get_metric_data(key, refresh=refresh)
        data = _strip_error_if_series(data)
        charts[key] = _chart_from_payload(key, data)
        if data.get("error") and not data.get("series"):
            errors.append(f"{key}: {data['error']}")

    snapshot = charts.get("blockchair_stats") or {}
    snap = (snapshot.get("series") or [{}])[0].get("snapshot") if snapshot.get("series") else None
    if isinstance(snap, dict) and snap.get("hashrate_24h") is not None:
        snap = dict(snap)
        raw_hr = snap.get("hashrate_24h")
        snap["hashrate_24h_raw"] = raw_hr
        snap["hashrate_24h"] = normalize_hash_rate_ehs(raw_hr)
    payload = {
        "charts": charts,
        "snapshot": snap,
        "timespan": timespan,
        "fetchedAt": _now_iso(),
        "errors": sorted(set(errors)),
        "partial": bool(errors),
        "chartInfo": CHART_INFO,
        "sourceChain": "BGeometrics + Blockchain.info + Blockchair · store-first",
    }
    payload = _apply_timespan_to_charts(payload, timespan)
    cache_set(cache_key, payload)
    return payload


def get_valuation_payload(
    *,
    timespan: str = "all",
    refresh: bool = False,
) -> dict[str, Any]:
    """Fetch valuation charts sequentially to respect BGeometrics rate limits."""
    cache_key = f"btc:bundle:valuation:v2:{timespan}"
    if not refresh:
        cached = cache_get(cache_key, ttl=BGEOMETRICS_TTL)
        if cached is not None:
            cached = _rehydrate_bundle_charts(cached, VALUATION_SERIES_KEYS)
            return _apply_timespan_to_charts({**cached, "fromCache": True}, timespan)

    charts: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for key in VALUATION_SERIES_KEYS:
        refresh_registry()
        if key in REGISTRY and REGISTRY[key].enabled:
            data = get_metric_data(key, refresh=refresh)
        else:
            data = _safe_fetch("bgeometrics", fetch_bgeometrics_series, key, refresh=refresh)
        data = _strip_error_if_series(data)
        charts[key] = _chart_from_payload(key, data)
        if data.get("error") and not data.get("series"):
            errors.append(f"{key}: {data['error']}")

    payload = {
        "charts": charts,
        "timespan": timespan,
        "fetchedAt": _now_iso(),
        "errors": sorted(set(errors)),
        "partial": bool(errors),
        "chartInfo": CHART_INFO,
        "sourceChain": "BGeometrics · bitcoin-data.com (sequential fetch)",
    }
    payload = _apply_timespan_to_charts(payload, timespan)
    cache_set(cache_key, payload)
    return payload


def series_indicator_names() -> list[str]:
    """Indicators the series route accepts. Used by the 400 body."""
    names = set(INDICATORS)
    try:
        refresh_registry()
        names.update(REGISTRY)
    except Exception:
        pass
    names.update(COINMETRICS_METRICS)
    names.update(BGEOMETRICS_SERIES)
    names.update({
        "active_addresses",
        "san_daily_active_addresses",
        "hash_rate",
        "market_price",
        "exchange_netflow",
        "puell_multiple",
        "hodl_waves_1y_plus",
        "fear_greed",
        "btc_dominance",
        "open_interest",
        "funding_rate",
    })
    return sorted(names)


def _series_payload_unsliced(
    indicator: str,
    *,
    timespan: str = "all",
    refresh: bool = False,
) -> dict[str, Any]:
    try:
        from btc_data.registry import REGISTRY, refresh_registry

        refresh_registry()
        registry_key = indicator
        if indicator == "hodl_waves_1y_plus":
            registry_key = "hodl_waves"
        if indicator in ("active_addresses", "san_daily_active_addresses"):
            data = _active_address_series_body(refresh=refresh)
            if indicator == "san_daily_active_addresses":
                data = {
                    **data,
                    "source": (
                        "Blockchain.info · n-unique-addresses "
                        "(free daily active addresses)"
                    ),
                    "aliasOf": "active_addresses",
                    "note": "Santiment daily_active_addresses requires a key; this series is the free unique-address count.",
                }
            return _finalize_series_payload(indicator, data)

        if registry_key in REGISTRY and REGISTRY[registry_key].enabled:
            data = get_metric_data(registry_key, refresh=refresh)
            return _finalize_series_payload(indicator, data)

        if indicator == "puell_multiple":
            data = get_metric_data("puell_multiple", refresh=refresh)
            if data.get("series"):
                return _finalize_series_payload(indicator, data)
            data = _safe_fetch("puell", compute_puell_multiple, refresh=refresh)
            return _finalize_series_payload(indicator, data)

        if indicator == "hodl_waves_1y_plus":
            indicator = "hodl_waves"

        if indicator == "exchange_netflow":
            data = _safe_fetch("coinmetrics", fetch_exchange_netflow_series, refresh=refresh)
            return _finalize_series_payload(indicator, data)

        if indicator in COINMETRICS_METRICS:
            data = _safe_fetch("coinmetrics", fetch_coinmetrics_series, indicator, refresh=refresh)
            return _finalize_series_payload(indicator, data)

        if indicator in BGEOMETRICS_SERIES:
            data = _safe_fetch("bgeometrics", fetch_bgeometrics_series, indicator, refresh=refresh)
            return _finalize_series_payload(indicator, data)

        bc_map = {
            "active_addresses": "n-unique-addresses",
            "san_daily_active_addresses": "n-unique-addresses",
            "hash_rate": "hash-rate",
            "market_price": "market-price",
        }
        if indicator in bc_map:
            data = _safe_fetch(
                "blockchain",
                fetch_blockchain_chart,
                bc_map[indicator],
                timespan,
                refresh=refresh,
            )
            if indicator == "san_daily_active_addresses":
                data = {
                    **data,
                    "source": (
                        "Blockchain.info · n-unique-addresses "
                        "(free daily active addresses)"
                    ),
                    "aliasOf": "active_addresses",
                    "note": "Santiment daily_active_addresses requires a key; this series is the free unique-address count.",
                }
            return _finalize_series_payload(indicator, data)

        if indicator == "fear_greed":
            from server import get_fear_greed_payload

            fng = _safe_fetch("fear_greed", get_fear_greed_payload, refresh=refresh)
            series = [
                {"timestamp": p["timestamp"], "date": p["date"], "value": float(p["value"])}
                for p in (fng.get("series") or [])
            ]
            return _finalize_series_payload(indicator, {
                "series": series,
                "latest": series[-1] if series else None,
                "source": "Alternative.me",
                "fetchedAt": fng.get("fetchedAt"),
                "error": fng.get("error"),
            })

        if indicator == "btc_dominance":
            data = _safe_fetch(
                "bgeometrics",
                fetch_bgeometrics_series,
                "bitcoin_dominance",
                refresh=refresh,
            )
            return _finalize_series_payload(indicator, data)

        if indicator == "open_interest":
            oi = _safe_fetch("binance", fetch_binance_open_interest, refresh=refresh)
            return _finalize_series_payload(indicator, {
                "series": [{"timestamp": None, "date": "", "value": oi.get("value")}],
                "latest": {"value": oi.get("value")},
                "source": "Binance Futures",
                "fetchedAt": oi.get("fetchedAt"),
                "error": oi.get("error"),
                "note": "Snapshot only — use Derivatives tab for venue breakdown",
            })

        if indicator == "funding_rate":
            from server import get_exchanges_payload

            perp = _safe_fetch("exchanges", get_exchanges_payload, "perp")
            med = _median_funding(perp.get("table") or [])
            return _finalize_series_payload(indicator, {
                "series": [{"timestamp": None, "date": "", "value": med}],
                "latest": {"value": med},
                "source": "Exchange APIs",
                "fetchedAt": perp.get("fetchedAt"),
                "error": perp.get("error"),
                "note": "Cross-venue median snapshot — see Derivatives for history",
            })

        raise ValueError(f"Unknown indicator: {indicator}")
    except ValueError as exc:
        text = str(exc)
        if text.startswith("Unknown indicator"):
            from api_errors import BadRequest

            raise BadRequest(text, accepted=series_indicator_names()) from exc
        raise
    except Exception as exc:
        return _finalize_series_payload(indicator, {
            "series": [],
            "latest": None,
            "error": str(exc),
            "fetchedAt": _now_iso(),
        })


def get_series_payload(
    indicator: str,
    *,
    timespan: str = "all",
    refresh: bool = False,
) -> dict[str, Any]:
    """Serve a series. Timespan filters this response only, not the on-disk store."""
    payload = _series_payload_unsliced(indicator, timespan=timespan, refresh=refresh)
    return _apply_timespan(payload, timespan)


def get_valuation_models_meta_payload(*, refresh: bool = False) -> dict[str, Any]:
    if refresh:
        clear_all_caches()
    return get_models_meta()


def get_valuation_models_bundle_payload(
    tab: str,
    *,
    refresh: bool = False,
) -> dict[str, Any]:
    return get_tab_bundle(tab, refresh=refresh)


def get_prefetch_status_payload(*, refresh: bool = False) -> dict[str, Any]:
    refresh_registry()
    payload = status_payload()
    payload["catalog"] = registry_payload()
    if refresh:
        payload["refreshBatch"] = run_batch(max_fetches=2, dry_run=False)
    return payload


def get_stored_series_payload(metric_id: str) -> dict[str, Any]:
    stored = get_stored_metric(metric_id)
    if not stored:
        return {
            "metricId": metric_id,
            "series": [],
            "latest": None,
            "error": "Not in local series store — run scripts/btc_prefetch.py",
            "fetchedAt": _now_iso(),
        }
    return {"metricId": metric_id, **stored}