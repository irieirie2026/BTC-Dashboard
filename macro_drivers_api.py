"""
Chunked Macro Drivers API — meta, snapshot, map, series endpoints.
"""

from __future__ import annotations

import time
from typing import Any

from macro_data.config import (
    DEFAULT_YEAR,
    HISTORY_START_YEAR,
    INDICATORS,
    INDICATOR_TABS,
    METHODOLOGY,
    PROJECTION_END_YEAR,
    data_years,
)
from macro_data.hierarchy import clear_all, filter_countries, get_cell, get_store, get_store_if_ready
from macro_data.bis_credit_gap import clear_bis_credit_gap_cache
from macro_data.liquidity import clear_liquidity_cache, get_liquidity_map_payload, get_liquidity_payload
from macro_drivers_worldbank import classify_regime


def clear_all_caches() -> None:
    clear_all()
    clear_liquidity_cache()
    clear_bis_credit_gap_cache()


def _indicator_list() -> list[dict]:
    return [
        {
            "key": k,
            "label": v["label"],
            "unit": v["unit"],
            "tab": v["tab"],
            "format": v["format"],
            "wbCode": v["wb_code"],
            "imfCode": v.get("imf_code"),
        }
        for k, v in INDICATORS.items()
    ]


def _kpis_for_year(store: dict, year: int) -> dict[str, Any]:
    country_by_id = {c["id"]: c for c in store["countries"]}
    kpis: dict[str, Any] = {}
    for ind_key, meta in INDICATORS.items():
        vals = []
        for cid, row in store["cells"].items():
            c = country_by_id.get(cid)
            if not c or c.get("isAggregate"):
                continue
            cell = (row.get(ind_key) or {}).get(str(year))
            if cell and cell.get("value") is not None:
                vals.append(cell["value"])
        if vals:
            vals.sort()
            kpis[ind_key] = {
                "median": vals[len(vals) // 2],
                "count": len(vals),
                "label": meta["label"],
            }
    return kpis


def _observations(store: dict, year: int) -> list[str]:
    bullets: list[str] = []
    kpis = _kpis_for_year(store, year)
    gdp = kpis.get("gdp_growth")
    cpi = kpis.get("cpi_inflation")
    unemp = kpis.get("unemployment")
    if gdp:
        bullets.append(
            f"Global median GDP growth {gdp['median']:.1f}% ({year}, n={gdp['count']} countries)."
        )
    if cpi:
        bullets.append(
            f"Global median CPI inflation {cpi['median']:.1f}% ({year})."
        )
    if unemp:
        bullets.append(
            f"Global median unemployment {unemp['median']:.1f}% ({year})."
        )
    if not bullets:
        bullets.append("Insufficient cross-country coverage for automated observations.")
    return bullets


def _equity_implications(regime: dict) -> list[str]:
    label = regime.get("label", "")
    if "High inflation" in label or "Restrictive" in label:
        return [
            "Higher discount rates pressure long-duration growth; BTC can trade as liquidity-sensitive risk asset.",
            "Favor monitoring real yields and DXY for cross-asset pressure.",
        ]
    if "Tight financial" in label:
        return [
            "Wide lending spreads signal tighter credit — risk assets including BTC may face headwinds until conditions ease.",
        ]
    if "Disinflation" in label:
        return [
            "Falling inflation supports multiple expansion if growth holds — constructive for risk assets when liquidity stabilizes.",
        ]
    if "Contraction" in label:
        return [
            "Recession risk raises earnings downgrades and liquidity withdrawal — BTC correlation to equities often rises in stress.",
        ]
    return [
        "Mixed macro backdrop — BTC may follow liquidity and USD more than single-indicator prints.",
        "Cross-check with BTC on-chain flows and funding rates on the Derivatives tab.",
    ]


def _us_regime(store: dict, year: int) -> dict:
    us = None
    for c in store["countries"]:
        if c["id"] == "US":
            us = c
            break
    if not us:
        return {"label": "Insufficient data", "color": "secondary"}
    cid = us["id"]
    row = store["cells"].get(cid) or {}
    def _val(key: str) -> float | None:
        cell = (row.get(key) or {}).get(str(year))
        return cell.get("value") if cell else None

    return classify_regime(
        {
            "cpi": _val("cpi_inflation"),
            "unemployment": _val("unemployment"),
            "interest_spread": None,
            "gdp_real": _val("gdp_growth"),
        }
    )


def get_meta_payload(*, refresh: bool = False) -> dict[str, Any]:
    from macro_data.worldbank import fetch_countries

    countries = fetch_countries(refresh=refresh)
    years = data_years()
    store = get_store_if_ready()
    default_year = store["defaultYear"] if store else DEFAULT_YEAR
    fetched_at = store["fetchedAt"] if store else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return {
        "title": "Macro Drivers",
        "countries": countries,
        "indicators": _indicator_list(),
        "tabs": INDICATOR_TABS,
        "years": years,
        "defaultYear": default_year,
        "stats": {
            "countryCount": sum(1 for c in countries if not c["isAggregate"]),
            "aggregateCount": sum(1 for c in countries if c["isAggregate"]),
            "totalEntities": len(countries),
        },
        "methodology": METHODOLOGY,
        "source": "World Bank → IMF WEO → OECD EO → Eurostat → DBnomics → Proxy",
        "projectionEndYear": PROJECTION_END_YEAR,
        "projectionSources": store.get("projectionSources") if store else None,
        "oecdPublication": store.get("oecdPublication") if store else None,
        "fetchedAt": fetched_at,
        "liquidityAvailable": True,
    }


def get_snapshot_payload(
    *,
    year: int | None = None,
    region: str = "",
    income: str = "",
    show_aggregates: bool = True,
    featured_only: bool = False,
    search: str = "",
    tab: str = "",
    refresh: bool = False,
) -> dict[str, Any]:
    store = get_store(refresh=refresh)
    yr = year if year in store["years"] else store["defaultYear"]
    countries = filter_countries(
        store,
        region=region,
        income=income,
        show_aggregates=show_aggregates,
        featured_only=featured_only,
        search=search,
    )

    indicators = _indicator_list()
    if tab and tab in INDICATOR_TABS:
        indicators = [i for i in indicators if i["tab"] == tab]

    rows = []
    for c in countries:
        ind_map: dict[str, dict] = {}
        sources: set[str] = set()
        for ind in indicators:
            cell = get_cell(store, c["id"], ind["key"], yr)
            if cell:
                ind_map[ind["key"]] = cell
                if cell.get("source"):
                    sources.add(cell["source"])
        rows.append(
            {
                "id": c["id"],
                "name": c["name"],
                "iso3": c.get("iso3") or "",
                "region": c.get("region") or "",
                "income": c.get("income") or "",
                "isAggregate": c.get("isAggregate", False),
                "featured": c.get("featured", False),
                "indicators": ind_map,
                "sources": sorted(sources),
            }
        )

    regime = _us_regime(store, yr)
    return {
        "year": yr,
        "tab": tab or "overview",
        "rows": rows,
        "kpis": _kpis_for_year(store, yr),
        "regime": regime,
        "observations": _observations(store, yr),
        "equityImplications": _equity_implications(regime),
        "fetchedAt": store["fetchedAt"],
        "methodology": store["methodology"],
    }


def get_map_payload(
    *,
    metric: str,
    year: int | None = None,
    region: str = "",
    income: str = "",
    refresh: bool = False,
) -> dict[str, Any]:
    store = get_store(refresh=refresh)
    if metric not in INDICATORS:
        metric = "gdp_growth"
    yr = year if year in store["years"] else store["defaultYear"]
    meta = INDICATORS[metric]

    points = []
    for c in filter_countries(store, region=region, income=income, show_aggregates=False):
        iso3 = c.get("iso3")
        if not iso3 or len(iso3) != 3:
            continue
        cell = get_cell(store, c["id"], metric, yr)
        if not cell or cell.get("value") is None:
            continue
        points.append(
            {
                "id": c["id"],
                "name": c["name"],
                "iso3": iso3,
                "value": cell["value"],
                "source": cell.get("source"),
                "vintage": cell.get("vintage"),
            }
        )

    return {
        "metric": metric,
        "label": meta["label"],
        "unit": meta["unit"],
        "format": meta["format"],
        "year": yr,
        "points": points,
        "fetchedAt": store["fetchedAt"],
    }


def get_series_payload(
    *,
    indicator: str,
    entities: list[str],
    start_year: int | None = None,
    end_year: int | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    store = get_store(refresh=refresh)
    if indicator not in INDICATORS:
        indicator = "gdp_growth"
    meta = INDICATORS[indicator]
    years = store["years"]
    s = start_year or years[0]
    e = end_year or years[-1]
    year_range = [y for y in years if s <= y <= e]

    country_by_id = {c["id"]: c for c in store["countries"]}
    series: dict[str, Any] = {}
    for eid in entities[:24]:
        c = country_by_id.get(eid)
        if not c:
            continue
        pts = []
        for yr in year_range:
            cell = get_cell(store, eid, indicator, yr)
            if cell and cell.get("value") is not None:
                pts.append(
                    {
                        "year": yr,
                        "value": cell["value"],
                        "source": cell.get("source"),
                    }
                )
        if pts:
            series[eid] = {"name": c["name"], "points": pts}

    return {
        "indicator": indicator,
        "label": meta["label"],
        "format": meta["format"],
        "unit": meta["unit"],
        "startYear": s,
        "endYear": e,
        "series": series,
        "fetchedAt": store["fetchedAt"],
    }


def get_liquidity_api_payload(
    *,
    entity: str = "WLD",
    year: int | None = None,
    overlay: bool = False,
    refresh: bool = False,
) -> dict[str, Any]:
    return get_liquidity_payload(entity=entity, year=year, overlay=overlay, refresh=refresh)


def get_liquidity_map_api_payload(
    *,
    metric: str = "proxy",
    year: int | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    return get_liquidity_map_payload(metric=metric, year=year, refresh=refresh)


# US overview series. CPI-U NSA is the BLS headline. CPIAUCSL is the SA index and will not match it.
# YoY uses the same calendar month a year earlier: (v_t / v_{t-12m} - 1) * 100.
_US_FRED_SPECS = (
    {"id": "CPIAUCNS", "label": "CPI-U NSA YoY (BLS headline)", "unit": "%", "transform": "yoy"},
    {"id": "PCEPILFE", "label": "Core PCE YoY", "unit": "%", "transform": "yoy"},
    {"id": "UNRATE", "label": "Unemployment", "unit": "%", "transform": "level"},
    {"id": "DGS2", "label": "2-Year", "unit": "%", "transform": "level"},
    {"id": "DGS10", "label": "10-Year", "unit": "%", "transform": "level"},
    {"id": "DFII5", "label": "5y Real", "unit": "%", "transform": "level"},
    {"id": "DFII10", "label": "10y Real", "unit": "%", "transform": "level"},
)


def _fred_display_points(obs: list[tuple[str, float]], transform: str) -> list[dict[str, Any]]:
    rows = sorted(obs, key=lambda item: item[0])
    if transform != "yoy":
        return [{"date": date, "value": round(float(value), 4)} for date, value in rows]
    by_month: dict[str, float] = {}
    for date, value in rows:
        by_month[str(date)[:7]] = float(value)
    points: list[dict[str, Any]] = []
    for date, value in rows:
        ym = str(date)[:7]
        if len(ym) < 7 or ym[4] != "-":
            continue
        try:
            prev_key = f"{int(ym[:4]) - 1}-{ym[5:7]}"
        except ValueError:
            continue
        prev = by_month.get(prev_key)
        if not prev:
            continue
        yoy = (float(value) / prev - 1.0) * 100.0
        points.append({"date": date, "value": round(yoy, 4)})
    return points


_BLS_SERIES = "CUUR0000SA0"
# Tests set this to a callable. Production leaves it None and POSTs the public API once.
_BLS_FETCH = None


def _bls_points_from_payload(payload: dict) -> list[tuple[str, float]]:
    """BLS period M09 is September. M13 is an annual average and is left out."""
    points: list[tuple[str, float]] = []
    series = ((payload or {}).get("Results") or {}).get("series") or []
    for item in series:
        if not isinstance(item, dict):
            continue
        for row in item.get("data") or []:
            if not isinstance(row, dict):
                continue
            period = str(row.get("period") or "")
            if not period.startswith("M") or period == "M13":
                continue
            try:
                month = int(period[1:])
                year_i = int(row["year"])
                value = float(str(row["value"]).replace(",", ""))
            except (TypeError, ValueError, KeyError):
                continue
            if month < 1 or month > 12:
                continue
            points.append((f"{year_i:04d}-{month:02d}-01", value))
    return points


def _fetch_bls_cpi_nsa() -> list[tuple[str, float]]:
    """One public BLS request for CPI-U NSA (CUUR0000SA0). No second FRED client."""
    if _BLS_FETCH is not None:
        fetched = _BLS_FETCH()
        return list(fetched or [])
    import json
    import urllib.request

    year = time.gmtime().tm_year
    body = json.dumps(
        {
            "seriesid": [_BLS_SERIES],
            "startyear": str(year - 3),
            "endyear": str(year),
        }
    ).encode()
    req = urllib.request.Request(
        "https://api.bls.gov/publicAPI/v1/timeseries/data/",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "BTC-MacroDrivers/2.0",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    status = str((payload or {}).get("status") or "")
    if status and status != "REQUEST_SUCCEEDED":
        messages = (payload or {}).get("message") or []
        detail = "; ".join(str(item) for item in messages) or status
        raise RuntimeError(detail)
    return _bls_points_from_payload(payload if isinstance(payload, dict) else {})



def _http_text(url: str, *, data: bytes | None = None, timeout: float = 15) -> str:
    import urllib.request

    headers = {"User-Agent": "Mozilla/5.0", "Accept": "*/*"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _treasury_curve_points(kind: str, column: str, years: int = 3) -> list[tuple[str, float]]:
    """U.S. Treasury daily par yield curve CSV (free, no key). Dates ascending."""
    import csv
    import io

    this_year = time.gmtime().tm_year
    out: dict[str, float] = {}
    for year in range(this_year - years + 1, this_year + 1):
        url = (
            f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
            f"daily-treasury-rates.csv/{year}/all?type={kind}&field_tdr_date_value={year}&page&_format=csv"
        )
        try:
            text = _http_text(url, timeout=12)
        except Exception:
            continue
        reader = csv.DictReader(io.StringIO(text))
        for row in reader:
            raw_date = (row.get("Date") or "").strip()
            raw_val = (row.get(column) or "").strip()
            if not raw_date or not raw_val:
                continue
            try:
                month, day, yyyy = raw_date.split("/")
                out[f"{int(yyyy):04d}-{int(month):02d}-{int(day):02d}"] = float(raw_val)
            except ValueError:
                continue
    return sorted(out.items())


def _bls_series_points(series_id: str) -> list[tuple[str, float]]:
    """BLS public API v1 (free, no key). Monthly observations, ascending."""
    import json

    year = time.gmtime().tm_year
    body = json.dumps(
        {"seriesid": [series_id], "startyear": str(year - 3), "endyear": str(year)}
    ).encode()
    payload = json.loads(
        _http_text("https://api.bls.gov/publicAPI/v1/timeseries/data/", data=body, timeout=15)
    )
    return sorted(_bls_points_from_payload(payload if isinstance(payload, dict) else {}))


def _bea_core_pce_points() -> list[tuple[str, float]]:
    """BEA NIPA monthly table file, series DPCCRG (core PCE price index)."""
    text = _http_text("https://apps.bea.gov/national/Release/TXT/NipaDataM.txt", timeout=25)
    out: list[tuple[str, float]] = []
    for line in text.splitlines():
        if not line.startswith("DPCCRG,"):
            continue
        parts = line.split(",")
        if len(parts) < 3:
            continue
        period = parts[1].strip()
        if len(period) != 7 or period[4] != "M":
            continue
        try:
            value = float(",".join(parts[2:]).replace('"', "").strip())
        except ValueError:
            continue
        out.append((f"{period[:4]}-{period[5:7]}-01", value))
    return sorted(out)


_US_FALLBACKS = {
    "CPIAUCNS": ("BLS", lambda: _fetch_bls_cpi_nsa()),
    "UNRATE": ("BLS", lambda: _bls_series_points("LNS14000000")),
    "PCEPILFE": ("BEA", _bea_core_pce_points),
    "DGS2": ("U.S. Treasury", lambda: _treasury_curve_points("daily_treasury_yield_curve", "2 Yr")),
    "DGS10": ("U.S. Treasury", lambda: _treasury_curve_points("daily_treasury_yield_curve", "10 Yr")),
    "DFII5": ("U.S. Treasury", lambda: _treasury_curve_points("daily_treasury_real_yield_curve", "5 YR")),
    "DFII10": ("U.S. Treasury", lambda: _treasury_curve_points("daily_treasury_real_yield_curve", "10 YR")),
}


def get_us_fred_payload(*, refresh: bool = False) -> dict[str, Any]:
    """US macro drivers from the public FRED CSV (no API key).

    CPI-U falls back to the BLS public API when FRED returns no points.
    Other series stay NO DATA. 3.7 is never hardcoded.
    """
    from macro_data.fred_csv import fetch_fred_csv, fred_last_error

    # One series at a time. A parallel fan-out is what this host resets.
    fetched: dict[str, list[tuple[str, float]]] = {}
    fallback_source: dict[str, str] = {}
    fred_stalled = False
    deadline = time.monotonic() + 15.0
    for spec in _US_FRED_SPECS:
        sid = spec["id"]
        remaining = deadline - time.monotonic()
        if fred_stalled or remaining <= 0.5:
            fetched[sid] = []
            continue
        try:
            fetched[sid] = fetch_fred_csv(
                sid, refresh=refresh, timeout=min(5.0, remaining), budget=remaining
            ) or []
        except Exception:
            fetched[sid] = []
        if not fetched[sid] and "timed out" in str(fred_last_error(sid) or ""):
            # FRED is stalling; the remaining series would each burn the budget.
            fred_stalled = True

    missing = [spec["id"] for spec in _US_FRED_SPECS if not fetched.get(spec["id"])]
    missing = [sid for sid in missing if sid in _US_FALLBACKS]
    if missing:
        from concurrent.futures import ThreadPoolExecutor

        def _fallback(sid: str):
            label, fn = _US_FALLBACKS[sid]
            try:
                return sid, label, list(fn() or [])
            except Exception:
                return sid, label, []

        with ThreadPoolExecutor(max_workers=len(missing)) as pool:
            for sid, label, rows in pool.map(_fallback, missing):
                if rows:
                    fetched[sid] = rows
                    fallback_source[sid] = label

    series: dict[str, Any] = {}
    latest: dict[str, Any] = {}
    for spec in _US_FRED_SPECS:
        points = _fred_display_points(fetched.get(spec["id"]) or [], spec["transform"])
        reason = None if points else (fred_last_error(spec["id"]) or "FRED returned no observations")
        src_name = fallback_source.get(spec["id"], "FRED")
        series[spec["id"]] = {
            "id": spec["id"],
            "seriesId": spec["id"],
            "label": spec["label"],
            "unit": spec["unit"],
            "transform": spec["transform"],
            "source": src_name,
            "points": points,
            "status": "ok" if points else "NO DATA",
            "reason": reason,
        }
        last = points[-1] if points else None
        latest[spec["id"]] = {
            "id": spec["id"],
            "seriesId": spec["id"],
            "label": spec["label"],
            "unit": spec["unit"],
            "source": src_name,
            "date": last["date"] if last else None,
            "value": last["value"] if last else None,
            "status": "ok" if last else "NO DATA",
            "reason": reason,
        }

    cpi_source = fallback_source.get("CPIAUCNS", "FRED")
    cpi_series_id = _BLS_SERIES if cpi_source == "BLS" else "CPIAUCNS"
    bls_error = None
    cpi_points = series["CPIAUCNS"]["points"]
    if not cpi_points:
        try:
            bls_obs = _fetch_bls_cpi_nsa()
            bls_points = _fred_display_points(bls_obs, "yoy")
            if bls_points:
                cpi_points = bls_points
                cpi_source = "BLS"
                cpi_series_id = _BLS_SERIES
            else:
                bls_error = "BLS returned no CPI observations"
        except Exception as exc:
            bls_error = f"BLS fetch failed: {type(exc).__name__}: {exc}"
    if cpi_points and cpi_source == "BLS":
        cpi_reason = None
        cpi_status = "ok"
    elif cpi_points:
        cpi_reason = None
        cpi_status = "ok"
    else:
        bits = [bit for bit in (series["CPIAUCNS"]["reason"], bls_error) if bit]
        cpi_reason = " · ".join(bits) if bits else "FRED returned no observations"
        cpi_status = "NO DATA"
        cpi_points = []
    cpi_last = cpi_points[-1] if cpi_points else None
    series["CPIAUCNS"].update(
        {
            "points": cpi_points,
            "status": cpi_status,
            "reason": cpi_reason,
            "source": cpi_source,
            "seriesId": cpi_series_id,
        }
    )
    latest["CPIAUCNS"].update(
        {
            "date": cpi_last["date"] if cpi_last else None,
            "value": cpi_last["value"] if cpi_last else None,
            "status": cpi_status,
            "reason": cpi_reason,
            "source": cpi_source,
            "seriesId": cpi_series_id,
        }
    )

    fetched_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for spec in _US_FRED_SPECS:
        row = latest[spec["id"]]
        print(
            f"FRED {spec['id']} source={row.get('source')} series={row.get('seriesId')} "
            f"status={row['status']} value={row['value']} "
            f"date={row['date']} points={len(series[spec['id']]['points'])} "
            f"reason={row['reason']}",
            flush=True,
        )
    return {
        "country": "US",
        "source": "FRED+BLS" if cpi_source == "BLS" else "FRED",
        "series": series,
        "latest": latest,
        "fetchedAt": fetched_at,
    }