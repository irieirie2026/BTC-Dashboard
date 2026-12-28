#!/usr/bin/env python3
"""Static file server with BTC market, ETF, and treasury data APIs (Bitbo)."""

import json
import os
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FutTimeout
from urllib.parse import parse_qs, urlparse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).parent


def _load_dotenv_files() -> None:
    """Load .env.local and .env without overriding existing env vars."""
    for name in (".env.local", ".env"):
        path = ROOT / name
        if not path.is_file():
            continue
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            if not key:
                continue
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1]
            os.environ.setdefault(key, val)


_load_dotenv_files()

CACHE_TTL = 900  # 15 minutes
STATS_HISTORY_CACHE_TTL = 21_600  # 6 hours
SYMBOL_NAME_CACHE_TTL = 604800  # 7 days


def _cget(key, ttl, *, refresh=False):
    from cache.legacy import legacy_cache_get

    return legacy_cache_get(key, ttl, refresh=refresh)


def _cset(key, data, ttl):
    from cache.legacy import legacy_cache_set

    legacy_cache_set(key, data, ttl)


def clear_server_caches(*, prefix="legacy:"):
    from cache.legacy import clear_legacy_cache

    return clear_legacy_cache(prefix)

ETF_TICKERS = [
    "IBIT", "FBTC", "GBTC", "BTC", "BITB", "ARKB", "HODL",
    "BTCO", "BRRR", "EZBC", "MSBT", "BTCW", "DEFI",
]

USER_AGENT = (
    "Mozilla/5.0 (compatible; BTCDashboard/1.0; +https://localhost)"
)

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

NITTER_MIRRORS = [
    "https://nitter.perennialte.ch",
    "https://nt.vern.cc",
    "https://nitter.net",
    "https://xcancel.com",
]
X_RSS_USER_AGENT = "Feedly/1.0 (+https://github.com/irieirie2026/BTC-Dashboard)"
X_RSS_TIMEOUT = 10
X_FEED_STALE_TTL = 86400  # 24 hours
X_FEED_CACHE_PATH = ROOT / "data" / "x-feed-cache.json"
NITTER_MIRROR_HOSTS = (
    "nitter.perennialte.ch",
    "nitter.net",
    "xcancel.com",
    "rss.xcancel.com",
    "nitter.poast.org",
    "nitter.privacyredirect.com",
    "nt.vern.cc",
    "twitter.com",
)


def fetch_html(url, timeout=30, user_agent=None):
    req = urllib.request.Request(url, headers={"User-Agent": user_agent or USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def cached_fetch(key, url, parser, *, refresh=False, user_agent=None):
    cached = _cget(f"scrape:{key}", CACHE_TTL, refresh=refresh)
    if cached is not None:
        return cached
    data = parser(fetch_html(url, user_agent=user_agent))
    if isinstance(data, dict) and data.get("rows") == [] and data.get("status") == "NO DATA":
        return data
    _cset(f"scrape:{key}", data, CACHE_TTL)
    return data


def parse_holdings(html):
    etfs = []
    total_btc = None
    total_usd = None
    pct_21m = None
    updated = None

    for row in re.finditer(r"<tr>\s*(.*?)</tr>", html, re.S):
        chunk = row.group(1)
        if "td-company" not in chunk or "td-symbol" not in chunk:
            continue

        name_match = re.search(
            r'td-company[^>]*>.*?<a[^>]*>\s*([^<]+?)\s*</a>', chunk, re.S
        )
        symbol_match = re.search(
            r'td-symbol[^>]*>([A-Z]{2,5}):(NASDAQ|NYSE|CBOE)</td>', chunk
        )
        btc_match = re.search(r'td-company_btc[^>]*>([^<]+)</td>', chunk)
        usd_match = re.search(r'td-value[^>]*>([^<]+)</td>', chunk)
        pct_match = re.search(r'td-company_percent[^>]*>([^<]+)</td>', chunk)

        if not all([name_match, symbol_match, btc_match, usd_match, pct_match]):
            continue

        try:
            etfs.append({
                "name": re.sub(r"\s+", " ", name_match.group(1)).strip(),
                "ticker": symbol_match.group(1),
                "exchange": symbol_match.group(2),
                "btc": float(btc_match.group(1).replace(",", "").strip()),
                "usd": float(
                    usd_match.group(1).replace(",", "").replace("$", "").strip()
                ),
                "pct21m": float(pct_match.group(1).replace("%", "").strip()),
            })
        except ValueError:
            continue

    summary = re.search(
        r'top-table-data-row.*?td-company_btc[^>]*>\s*([\d,]+).*?'
        r'td-value[^>]*>\s*\$?([\d,]+).*?'
        r'td-company_percent[^>]*>\s*([\d.]+%).*?'
        r'td-last-updated[^>]*>\s*([^<]+)',
        html,
        re.S,
    )
    if summary:
        total_btc = float(summary.group(1).replace(",", ""))
        total_usd = float(summary.group(2).replace(",", ""))
        pct_21m = float(summary.group(3).replace("%", ""))
        updated = summary.group(4).strip()

    etfs.sort(key=lambda e: e["btc"], reverse=True)
    return {
        "etfs": etfs,
        "totalBtc": total_btc or sum(e["btc"] for e in etfs),
        "totalUsd": total_usd or sum(e["usd"] for e in etfs),
        "pct21m": pct_21m,
        "updated": updated,
        "source": "bitbo.io/treasuries/us-etfs",
    }


def _sum_by_etf(rows, predicate=None):
    totals = {ticker: 0.0 for ticker in ETF_TICKERS}
    for row in rows:
        if predicate and not predicate(row):
            continue
        for ticker in ETF_TICKERS:
            value = row["flows"].get(ticker, 0.0)
            totals[ticker] += 0.0 if value is None else value
    return totals


def compute_flow_summaries(rows):
    if not rows:
        return []

    last_5 = rows[:5]
    five_day_total = sum(r["totalUsdM"] for r in last_5)
    daily_avg = sum(r["totalUsdM"] for r in rows) / len(rows)
    inflow_total = sum(r["totalUsdM"] for r in rows if r["totalUsdM"] > 0)
    outflow_total = sum(r["totalUsdM"] for r in rows if r["totalUsdM"] < 0)

    return [
        {
            "label": "5 trading days",
            "totalUsdM": five_day_total,
            "byEtf": _sum_by_etf(last_5),
        },
        {
            "label": "Daily average",
            "totalUsdM": daily_avg,
            "byEtf": {
                ticker: total / len(rows)
                for ticker, total in _sum_by_etf(rows).items()
            },
        },
        {
            "label": "Inflow days total",
            "totalUsdM": inflow_total,
            "byEtf": _sum_by_etf(rows, lambda r: r["totalUsdM"] > 0),
        },
        {
            "label": "Outflow days total",
            "totalUsdM": outflow_total,
            "byEtf": _sum_by_etf(rows, lambda r: r["totalUsdM"] < 0),
        },
    ]


_FLOW_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
FARSIDE_FLOW_URL = "https://farside.co.uk/btc/"
FARSIDE_TICKERS = (
    "IBIT", "FBTC", "BITB", "ARKB", "BTCO", "EZBC", "BRRR", "HODL",
    "BTCW", "MSBT", "GBTC", "BTC",
)


def _flow_date_iso(label: str) -> str | None:
    text = re.sub(r"\s+", " ", str(label or "")).strip()
    day_first = re.match(r"(\d{1,2}) ([A-Za-z]{3}) (\d{4})$", text)
    if day_first:
        mon = _FLOW_MONTHS.get(day_first.group(2).lower())
        if mon:
            return f"{int(day_first.group(3)):04d}-{mon:02d}-{int(day_first.group(1)):02d}"
    month_first = re.match(r"([A-Za-z]{3}) (\d{1,2}), (\d{4})$", text)
    if month_first:
        mon = _FLOW_MONTHS.get(month_first.group(1).lower())
        if mon:
            return f"{int(month_first.group(3)):04d}-{mon:02d}-{int(month_first.group(2)):02d}"
    iso = re.match(r"(\d{4})-(\d{2})-(\d{2})$", text)
    if iso:
        return text
    return None


def _flow_number(text: str) -> float | None:
    raw = re.sub(r"\s+", "", str(text or ""))
    if raw in ("", "-", "—", "–"):
        return None
    neg = raw.startswith("(") and raw.endswith(")")
    raw = raw.strip("()").replace(",", "").replace("$", "")
    if raw.endswith("%"):
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    return -val if neg else val


def _flow_rows_by_iso(payload: dict | None) -> dict[str, dict]:
    out = {}
    for row in (payload or {}).get("rows") or []:
        iso = row.get("dateIso") or _flow_date_iso(row.get("date") or "")
        if iso:
            out[iso] = row
    return out


def _flow_diffs(primary: dict, other: dict | None) -> list[dict]:
    """Recent dates where bitbo is missing or the total disagrees with Farside."""
    if not other or not other.get("rows"):
        return []
    other_rows = _flow_rows_by_iso(other)
    diffs = []
    for row in (primary.get("rows") or [])[:10]:
        iso = row.get("dateIso") or _flow_date_iso(row.get("date") or "")
        if not iso:
            continue
        peer = other_rows.get(iso)
        if peer is None:
            diffs.append({
                "date": iso,
                "farsideUsdM": row.get("totalUsdM"),
                "bitboUsdM": None,
                "note": "missing on bitbo",
            })
            continue
        try:
            gap = abs(float(row.get("totalUsdM")) - float(peer.get("totalUsdM")))
        except (TypeError, ValueError):
            continue
        if gap > 0.05:
            diffs.append({
                "date": iso,
                "farsideUsdM": row.get("totalUsdM"),
                "bitboUsdM": peer.get("totalUsdM"),
                "note": "totals differ",
            })
    return diffs


def parse_farside_flows(html):
    """US spot-Bitcoin ETF flows from the free Farside table. Totals are $ millions."""
    if not html:
        return {
            "tickers": list(FARSIDE_TICKERS),
            "rows": [],
            "summaries": [],
            "source": "farside.co.uk/btc",
            "status": "NO DATA",
            "reason": "Farside returned an empty page",
        }
    thead = ""
    head_match = re.search(r"<thead[\s\S]*?</thead>", html, re.I)
    if head_match:
        thead = head_match.group(0)

    def _header_token(cell):
        plain = re.sub(r"<[^>]+>", " ", cell)
        plain = (
            plain.replace("&nbsp;", " ")
            .replace("&#160;", " ")
            .replace("\xa0", " ")
        )
        plain = re.sub(r"&[a-z]+;", " ", plain, flags=re.I)
        return re.sub(r"[^A-Za-z]", "", plain).upper()

    # The logo row, the ticker row, and the fee row share one thead.
    # Keep the row with the most ticker symbols. Logo alts are not that row.
    tickers = []
    header_rows = re.findall(r"<tr[\s\S]*?</tr>", thead, re.I) or [thead]
    for row in header_rows:
        found = []
        for cell in re.findall(r"<t[hd][^>]*>([\s\S]*?)</t[hd]>", row, re.I):
            token = _header_token(cell)
            if token in ("", "DATE", "FEE", "TOTAL"):
                continue
            if 2 <= len(token) <= 6 and token not in found:
                found.append(token)
        if len(found) > len(tickers):
            tickers = found
    if len(tickers) < 4:
        tickers = list(FARSIDE_TICKERS)
    body = html
    body_match = re.search(r"<tbody[\s\S]*?</tbody>", html, re.I)
    if body_match:
        body = body_match.group(0)
    rows = []
    for tr in re.finditer(r"<tr[\s\S]*?</tr>", body, re.I):
        cells = re.findall(r'class="tabletext">([\s\S]*?)</span>', tr.group(0))
        if not cells:
            continue
        label = re.sub(r"<[^>]+>", "", cells[0])
        label = re.sub(r"\s+", " ", label).strip()
        iso = _flow_date_iso(label)
        if not iso:
            continue
        numbers = []
        for cell in cells[1:]:
            plain = re.sub(r"<[^>]+>", "", cell)
            numbers.append(_flow_number(plain))
        # Keep blank and dash cells. Dropping them shifts later tickers left.
        if sum(1 for n in numbers if n is not None) < 2:
            continue
        total = numbers[-1]
        flow_vals = numbers[:-1]
        if total is None:
            continue
        flows = {}
        for i, ticker in enumerate(tickers):
            flows[ticker] = flow_vals[i] if i < len(flow_vals) else None
        rows.append({
            "date": iso,
            "dateIso": iso,
            "flows": flows,
            "totalUsdM": total,
        })
    rows.sort(key=lambda row: row["dateIso"], reverse=True)
    if not rows:
        return {
            "tickers": tickers,
            "rows": [],
            "summaries": [],
            "source": "farside.co.uk/btc",
            "status": "NO DATA",
            "reason": "Farside table had no dated flow rows",
        }
    return {
        "tickers": tickers,
        "rows": rows,
        "summaries": compute_flow_summaries(rows),
        "source": "farside.co.uk/btc",
        "status": "ok",
    }


def parse_flows(html):
    rows = []

    for match in re.finditer(
        r'<tr>\s*<td class="cell right-align">\s*<span>([^<]+)</span>\s*</td>(.*?)</tr>',
        html,
        re.S,
    ):
        label = match.group(1).strip()
        body = match.group(2)
        values = re.findall(r"<span>(-?[\d.]+)</span>", body)

        if not values:
            continue

        if re.match(r"[A-Za-z]{3} \d+, \d{4}", label) and len(values) >= len(ETF_TICKERS):
            flows = {}
            for i, ticker in enumerate(ETF_TICKERS):
                if i < len(values):
                    flows[ticker] = float(values[i])
            total = float(values[-1]) if values else sum(flows.values())
            rows.append({"date": label, "flows": flows, "totalUsdM": total})

    summaries = compute_flow_summaries(rows)

    return {
        "tickers": ETF_TICKERS,
        "rows": rows,
        "summaries": summaries,
        "source": "bitbo.io/treasuries/etf-flows",
    }


DERIBIT_API = "https://www.deribit.com/api/v2/public"

BT_HOME_URL = "https://bitcointreasuries.net"
BT_DATA_URL = "https://bitcointreasuries.net/__data.json"
BT_STRATEGY_URL = "https://bitcointreasuries.net/public-companies/strategy/__data.json"
BITBO_STRATEGY_URL = "https://bitbo.io/treasuries/microstrategy/"
DOMINANCE_KEYS = ["BTC", "ETH", "SOL", "BNB", "XRP"]


def _resolve_bt_value(arr, ref, depth=0, cache=None):
    if cache is None:
        cache = {}
    if depth > 30:
        return None
    if isinstance(ref, bool):
        return ref
    if isinstance(ref, (str, float)):
        return ref
    if isinstance(ref, list):
        return [_resolve_bt_value(arr, x, depth + 1, cache) for x in ref]
    if isinstance(ref, dict):
        return {
            k: _resolve_bt_value(arr, v, depth + 1, cache)
            for k, v in ref.items()
        }
    if not isinstance(ref, int):
        return ref
    if ref in cache:
        return cache[ref]
    if ref < 0 or ref >= len(arr):
        return ref
    val = arr[ref]
    if isinstance(val, dict):
        resolved = {
            k: _resolve_bt_value(arr, v, depth + 1, cache)
            for k, v in val.items()
        }
    elif isinstance(val, list):
        resolved = [_resolve_bt_value(arr, x, depth + 1, cache) for x in val]
    else:
        resolved = val
    cache[ref] = resolved
    return resolved


def _bt_num(value):
    """Coerce BitcoinTreasuries numeric fields (plain, BigDecimal, or nested dict)."""
    try:
        if value is None:
            return None
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            s = value.strip().replace(",", "").replace(" ", "")
            if not s:
                return None
            return float(s)
        if isinstance(value, dict):
            for key in ("display_value", "native", "value", "btc", "amount", "balance"):
                if key in value and value[key] is not None:
                    nested = _bt_num(value[key])
                    if nested is not None:
                        return nested
            return None
        if isinstance(value, list) and len(value) == 2 and value[0] == "BigDecimal":
            return float(value[1])
        return None
    except (TypeError, ValueError, KeyError, IndexError, OverflowError):
        return None


def _parse_compact_btc(label):
    """Parse homepage labels like '1.270M' / '640K' into BTC."""
    if label is None:
        return None
    s = str(label).strip().replace(",", "").replace(" ", "")
    if not s:
        return None
    m = re.match(r"^([\d.]+)\s*([KMB])?$", s, re.I)
    if not m:
        return _bt_num(s)
    try:
        n = float(m.group(1))
    except ValueError:
        return None
    suf = (m.group(2) or "").upper()
    if suf == "K":
        n *= 1_000.0
    elif suf == "M":
        n *= 1_000_000.0
    elif suf == "B":
        n *= 1_000_000_000.0
    return n if n > 0 else None


def _bt_parse_map(raw):
    if isinstance(raw, list) and len(raw) > 1 and raw[0] == "Map":
        return {raw[i]: raw[i + 1] for i in range(1, len(raw), 2)}
    return raw if isinstance(raw, dict) else {}


def _bt_parse_quotes(quotes_raw):
    quotes = {}
    if not isinstance(quotes_raw, list):
        return quotes
    items = quotes_raw
    if quotes_raw and quotes_raw[0] == "Map":
        items = list(_bt_parse_map(quotes_raw).values())
    for item in items:
        if isinstance(item, dict) and item.get("symbol"):
            price = _bt_num(item.get("price"))
            if price is not None:
                quotes[item["symbol"]] = price
    return quotes


def _bt_normalize_company(ent, btc_price):
    if not isinstance(ent, dict):
        return None
    ent_type = str(ent.get("type") or "").upper().replace(" ", "_")
    blocked = {
        "ETF",
        "GOVERNMENT",
        "NATION",
        "COUNTRY",
        "PRIVATE_COMPANY",
        "DAO",
        "INDEX_FUND",
        "EXCHANGE",
    }
    if ent_type in blocked or ent_type.endswith("_ETF"):
        return None

    raw_btc = ent.get("btc_balance")
    if raw_btc is None:
        raw_btc = ent.get("btc") or ent.get("total_btc") or ent.get("bitcoin_balance")
    btc = _bt_num(raw_btc)
    # Strategy / large DATCOs can exceed 900k; 2.5M still filters garbage
    if btc is None or btc <= 0 or btc > 2_500_000:
        return None

    ticker = ent.get("ticker") or {}
    country = ent.get("country") or {}
    industries = ent.get("industries") or []
    industry = None
    if industries and isinstance(industries[0], dict):
        industry = industries[0].get("name")

    mcap = _bt_num(ent.get("market_cap_fully_diluted"))
    if mcap is None:
        mcap = _bt_num(ent.get("market_cap_basic"))

    usd = btc * btc_price if btc_price else None
    mnav = round(mcap / usd, 2) if mcap and usd else None
    ch7n = _bt_num(ent.get("btc_balance_change_7d"))

    return {
        "name": ent.get("name"),
        "slug": ent.get("slug"),
        "ticker": ticker.get("symbol") if isinstance(ticker, dict) else None,
        "countryCode": country.get("alpha2") if isinstance(country, dict) else None,
        "countryFlag": country.get("flag") if isinstance(country, dict) else None,
        "countryName": country.get("name") if isinstance(country, dict) else None,
        "btc": btc,
        "btcChange7d": ch7n,
        "usd": usd,
        "pct21m": (btc / 21_000_000) * 100,
        "costBasis": _bt_num(ent.get("cost_basis")),
        "stockPrice": _bt_num(ent.get("stock_price")),
        "marketCap": mcap,
        "enterpriseValue": _bt_num(ent.get("enterprise_value")),
        "mnav": mnav,
        "btcPerShare": _bt_num(ent.get("btc_per_share_fully_diluted"))
        or _bt_num(ent.get("btc_per_share_basic")),
        "industry": industry,
        "subtype": ent.get("subtype"),
        "rank": ent.get("group_ranking"),
        "url": (
            f"https://bitcointreasuries.net/public-companies/{ent.get('slug')}"
            if ent.get("slug")
            else None
        ),
    }


def _bt_asset_dominance(alt_map, quotes, btc_usd):
    alt_usd = {}
    for item in alt_map.values():
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol")
        if not symbol:
            continue
        balance = sum(
            float(e.get("balance", 0))
            for e in item.get("entities", [])
            if isinstance(e, dict)
        )
        price = quotes.get(f"{symbol}USD", 0)
        alt_usd[symbol] = balance * price

    total = btc_usd + sum(alt_usd.values())
    if total <= 0:
        return {"BTC": 100.0}

    dominance = {"BTC": round(btc_usd / total * 100, 1)}
    for symbol, value in alt_usd.items():
        dominance[symbol] = round(value / total * 100, 2)
    return dominance


def _fetch_bt_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _parse_homepage_summary(html):
    summary = {}

    def _section(label):
        idx = html.find(label)
        return html[idx : idx + 900] if idx >= 0 else ""

    btc_chunk = _section("BTC Held by Public Companies")
    btc_label = re.search(r"([\d.]+M)", btc_chunk)
    usd_label = re.search(r"\$([\d.]+)B", btc_chunk)
    if btc_label:
        summary["totalBtcLabel"] = btc_label.group(1)
    if usd_label:
        summary["totalUsdLabel"] = f"${usd_label.group(1)}B"

    count_chunk = _section("Number of Public Companies")
    count_match = re.search(r">(\d{1,4})</", count_chunk)
    if count_match:
        summary["count"] = int(count_match.group(1))

    price_chunk = _section("BTC Price")
    price_match = re.search(r"\$([\d,]+)</", price_chunk)
    if price_match:
        summary["btcPriceLabel"] = "$" + price_match.group(1)
        summary["btcPrice"] = float(price_match.group(1).replace(",", ""))

    dom_chunk = _section("Asset Dominance")
    dom_match = re.search(r"([\d.]+)%", dom_chunk)
    widths = re.findall(r"width:\s*([\d.]+)%", html)
    if dom_match:
        summary["btcDominanceLabel"] = dom_match.group(1) + "%"
    if widths:
        dominance = {}
        for i, key in enumerate(DOMINANCE_KEYS):
            if i < len(widths):
                dominance[key] = round(float(widths[i]), 2)
        summary["assetDominance"] = dominance

    return summary


def _bt_walk_public_companies(data_arr, data_root, limit=400):
    """SvelteKit payloads sometimes store entities as nested maps, not an index list."""
    found = []

    def walk(obj, depth=0):
        if len(found) >= limit or obj is None or depth > 6:
            return
        if isinstance(obj, dict):
            if obj.get("type") == "PUBLIC_COMPANY" or (
                obj.get("name") and obj.get("btc_balance") is not None
            ):
                found.append(obj)
            for v in list(obj.values())[:80]:
                walk(v, depth + 1)
        elif isinstance(obj, list):
            for x in obj[:300]:
                walk(x, depth + 1)

    walk(data_root)
    if len(found) < 10:
        walk(data_arr[: min(len(data_arr), 400)] if isinstance(data_arr, list) else data_arr)
    return found


def _parse_homepage_companies(html, btc_price):
    """Fallback scrape when the JSON entity graph is empty."""
    if not html:
        return []
    out = []
    seen = set()
    # Table rows: name link, ticker in its own span, BTC in the primary cell.
    for row in re.finditer(r"<tr\b[^>]*>(.*?)</tr>", html, re.S | re.I):
        chunk = row.group(1)
        m = re.search(
            r'href="/public-companies/([a-z0-9-]+)"[^>]*>\s*([^<]{2,80})',
            chunk,
            re.I,
        )
        if not m:
            continue
        slug = m.group(1)
        if slug in seen:
            continue
        name = re.sub(r"\s+", " ", m.group(2)).strip()
        ticker_m = re.search(r"<span>([A-Z][A-Z0-9.\-]{0,7})</span>", chunk)
        btc_m = re.search(
            r'class="text-primary[^"]*"[^>]*>\s*([\d][\d,]*(?:\.\d+)?)',
            chunk,
        )
        btc = _bt_num(btc_m.group(1)) if btc_m else None
        if btc is None or btc <= 0 or btc > 2_500_000:
            continue
        seen.add(slug)
        out.append(
            {
                "name": name,
                "slug": slug,
                "ticker": ticker_m.group(1) if ticker_m else None,
                "btc": btc,
                "usd": btc * btc_price if btc_price else None,
                "pct21m": (btc / 21_000_000) * 100,
                "url": f"https://bitcointreasuries.net/public-companies/{slug}",
            }
        )
        if len(out) >= 250:
            break
    return out


def _usd_billions_label(amount):
    """Three decimals so the hero matches the summed holdings, e.g. $105.007B."""
    return f"${float(amount) / 1e9:.3f}B"


def parse_bitcointreasuries(_html=""):
    homepage_html = fetch_html(BT_HOME_URL)
    homepage_summary = _parse_homepage_summary(homepage_html)
    payload = _fetch_bt_json(BT_DATA_URL)
    nodes = payload.get("nodes") or []
    # The feed sometimes leads with null slots. Only dict nodes carry a data array,
    # and a single array now holds both the meta root and the entity graph.
    data_nodes = [
        n for n in nodes
        if isinstance(n, dict) and isinstance(n.get("data"), list)
    ]
    if not data_nodes:
        raise ValueError("Unexpected bitcointreasuries.net payload")

    if len(data_nodes) >= 2:
        meta_arr = data_nodes[0]["data"]
        data_arr = data_nodes[1]["data"]
    else:
        meta_arr = data_arr = data_nodes[0]["data"]
    meta_root = meta_arr[0] if meta_arr and isinstance(meta_arr[0], dict) else {}
    data_root = data_arr[0] if data_arr and isinstance(data_arr[0], dict) else {}

    metrics = _resolve_bt_value(
        meta_arr, meta_root.get("initialBitcoinMetrics"), cache={}
    )
    btc_price = metrics.get("price") if isinstance(metrics, dict) else None
    btc_change_24h = metrics.get("change_pct_24h") if isinstance(metrics, dict) else None

    quotes = _bt_parse_quotes(
        _resolve_bt_value(
            data_arr, data_root.get("initialAltcoinQuotes"), cache={}
        )
    )
    alt_map = _bt_parse_map(
        _resolve_bt_value(data_arr, data_root.get("altcoinHoldings"), cache={})
    )

    entities_ref = data_root.get("entities")
    raw_entities = []
    if isinstance(entities_ref, int) and entities_ref < len(data_arr):
        raw_entities = data_arr[entities_ref]
    elif isinstance(entities_ref, list):
        raw_entities = entities_ref
    companies = []
    seen_slugs: set = set()
    for item in raw_entities or []:
        if isinstance(item, int):
            ent = _resolve_bt_value(data_arr, item, cache={})
        elif isinstance(item, dict):
            ent = _resolve_bt_value(data_arr, item, cache={})
        else:
            continue
        company = _bt_normalize_company(ent, btc_price)
        if not company:
            continue
        key = company.get("slug") or company.get("name")
        if key and key in seen_slugs:
            continue
        if key:
            seen_slugs.add(key)
        companies.append(company)
    if len(companies) < 10:
        for ent in _bt_walk_public_companies(data_arr, data_root):
            company = _bt_normalize_company(ent, btc_price)
            if not company:
                continue
            key = company.get("slug") or company.get("name")
            if key and key in seen_slugs:
                continue
            if key:
                seen_slugs.add(key)
            companies.append(company)
    if len(companies) < 10:
        for company in _parse_homepage_companies(homepage_html, btc_price):
            key = company.get("slug") or company.get("name")
            if key and key in seen_slugs:
                continue
            if key:
                seen_slugs.add(key)
            companies.append(company)

    companies.sort(key=lambda c: c["btc"], reverse=True)
    for i, company in enumerate(companies, start=1):
        company["rank"] = i

    holders = [c for c in companies if c["btc"] > 0]
    # One source for the hero: the same top-100 rows that make the dollar total.
    shown = holders[:100]
    total_btc = sum(c["btc"] for c in shown)
    total_usd = sum(c.get("usd") or 0 for c in shown)
    homepage_btc = _parse_compact_btc(homepage_summary.get("totalBtcLabel"))
    if total_btc <= 0 and homepage_btc:
        total_btc = homepage_btc
        if btc_price:
            total_usd = total_btc * btc_price
        elif homepage_summary.get("totalUsdLabel"):
            usd_n = _parse_compact_btc(
                str(homepage_summary.get("totalUsdLabel") or "").replace("$", "")
            )
            if usd_n:
                total_usd = usd_n
    # Hero label, integer total, and share-of-21M use the summed company holdings.
    pct21m = (total_btc / 21_000_000.0) * 100.0 if total_btc else 0.0
    if total_btc > 0:
        total_btc_label = f"{total_btc / 1e6:.3f}M"
    else:
        total_btc_label = homepage_summary.get("totalBtcLabel") or "0"

    strategy = next((c for c in companies if c.get("slug") == "strategy"), None)

    strategy_extras = {}
    try:
        strategy_payload = _fetch_bt_json(BT_STRATEGY_URL)
        s_nodes = [
            n for n in (strategy_payload.get("nodes") or [])
            if isinstance(n, dict) and isinstance(n.get("data"), list)
        ]
        if s_nodes:
            s_arr = s_nodes[-1]["data"]
            s_root = s_arr[0] if s_arr and isinstance(s_arr[0], dict) else {}
            peers = (
                _resolve_bt_value(s_arr, s_root.get("peerHolders"), cache={}) or []
            )
            digital = (
                _resolve_bt_value(
                    s_arr, s_root.get("digitalCreditInstruments"), cache={}
                )
                or []
            )
            strategy_extras = {
                "peers": [
                    {
                        "name": p.get("name"),
                        "ticker": (p.get("ticker") or {}).get("symbol"),
                        "btc": _bt_num(p.get("btc_balance")),
                        "rank": p.get("group_ranking"),
                    }
                    for p in peers
                    if isinstance(p, dict)
                ],
                "digitalCredit": [
                    {
                        "symbol": d.get("symbol"),
                        "name": d.get("name"),
                        "dividendPct": d.get("current_dividend_pct"),
                        "notional": d.get("notional"),
                    }
                    for d in digital
                    if isinstance(d, dict)
                ],
            }
    except Exception:
        strategy_extras = {}

    try:
        strategy_html = fetch_html(BITBO_STRATEGY_URL)
        bitbo_strategy = parse_strategy(strategy_html)
    except Exception:
        bitbo_strategy = {"purchases": [], "holdingsHistory": []}

    if strategy:
        strategy = {
            **strategy,
            "avgCostUsd": (
                strategy["costBasis"] / strategy["btc"]
                if strategy.get("costBasis") and strategy.get("btc")
                else bitbo_strategy.get("avgCostUsd")
            ),
            "totalCostB": (
                strategy["costBasis"] / 1e9 if strategy.get("costBasis") else None
            ),
            "purchases": bitbo_strategy.get("purchases", []),
            "holdingsHistory": bitbo_strategy.get("holdingsHistory", []),
            **strategy_extras,
        }

    computed_dominance = _bt_asset_dominance(alt_map, quotes, total_usd)
    asset_dominance = homepage_summary.get("assetDominance") or computed_dominance

    return {
        "btcPrice": homepage_summary.get("btcPrice") or btc_price,
        "btcChange24h": btc_change_24h,
        "summary": {
            "totalBtc": total_btc,
            "totalBtcLabel": total_btc_label,
            "totalUsd": total_usd,
            "totalUsdLabel": (
                _usd_billions_label(total_usd)
                if total_usd and total_usd > 0
                else homepage_summary.get("totalUsdLabel")
            ),
            "count": len(shown),
            "countLabel": "Top 100 companies" if len(shown) >= 100 else f"{len(shown)} companies",
            "scope": "Company treasuries",
            "homepageCount": homepage_summary.get("count"),
            "pct21m": pct21m,
            "btcPriceLabel": homepage_summary.get("btcPriceLabel"),
            "btcDominanceLabel": homepage_summary.get("btcDominanceLabel"),
            "assetDominance": asset_dominance,
        },
        "companies": companies,
        "strategy": strategy,
        "source": "bitcointreasuries.net",
        "sourceUrl": BT_HOME_URL,
    }


def parse_strategy(html):
    pairs = re.findall(r"\(\s*(\d+)\s*\),\s*truncate\(([\d.]+)", html)
    holdings_history = [
        {"time": int(ts), "btc": float(btc)} for ts, btc in pairs
    ]
    holdings_history.sort(key=lambda x: x["time"])

    purchases = []
    table_start = html.find("MicroStrategy Bitcoin Purchase History")
    if table_start >= 0:
        section = html[table_start : table_start + 200000]
        for row in re.finditer(r"<tr>(.*?)</tr>", section, re.S):
            cells = re.findall(r"<span>([^<]*)</span>", row.group(1))
            if len(cells) < 5:
                continue
            date, btc_bought, amount, total_btc, total_usd = cells[:5]
            if not re.match(r"\d{1,2}/\d{1,2}/\d{4}", date.strip()):
                continue
            btc_clean = btc_bought.replace(",", "").replace("(", "-").replace(")", "")
            try:
                purchases.append({
                    "date": date.strip(),
                    "btcBought": float(btc_clean),
                    "amount": amount.strip(),
                    "totalBtc": float(total_btc.replace(",", "")),
                    "totalUsd": total_usd.strip(),
                })
            except ValueError:
                continue

    avg_match = re.search(
        r"average purchase price as \$([\d,]+\.?\d*)", html, re.I
    )
    cost_match = re.search(r"total cost of \$([\d.]+) billion", html, re.I)
    current = holdings_history[-1]["btc"] if holdings_history else None

    return {
        "name": "Strategy (MicroStrategy)",
        "ticker": "MSTR",
        "exchange": "NASDAQ",
        "btc": current,
        "avgCostUsd": float(avg_match.group(1).replace(",", "")) if avg_match else None,
        "totalCostB": float(cost_match.group(1)) if cost_match else None,
        "holdingsHistory": holdings_history[-120:],
        "purchases": purchases[:60],
    }


def _fetch_treasury_payload(_html=""):
    payload = parse_bitcointreasuries()
    payload["fetchedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return payload


def get_treasury_payload(*, refresh=False):
    return cached_fetch("treasury", BT_DATA_URL, _fetch_treasury_payload, refresh=refresh)


def _fetch_json_url(url):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _fetch_deribit_dvol():
    """BTC DVOL as percent (e.g. 37.3). Index name is btcdvol_usdc, not btc_dvol."""
    try:
        raw = _fetch_json_url(f"{DERIBIT_API}/get_index_price?index_name=btcdvol_usdc")
        n = float((raw.get("result") or {}).get("index_price") or 0)
        if n > 0:
            return n
    except Exception:
        pass
    try:
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - 4 * 3600 * 1000
        raw = _fetch_json_url(
            f"{DERIBIT_API}/get_volatility_index_data?currency=BTC&resolution=3600"
            f"&start_timestamp={start_ms}&end_timestamp={now_ms}"
        )
        rows = (raw.get("result") or {}).get("data") or []
        if rows:
            close = float(rows[-1][4])
            if close > 0:
                return close
    except Exception:
        pass
    return None


def _utc_day_ms(ms: int) -> int:
    dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    midnight = datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc)
    return int(midnight.timestamp() * 1000)


def _options_strike_stats(contracts, index_price=None):
    """Max pain + top strikes from Deribit book summary (OI-weighted)."""
    from collections import defaultdict

    by: dict[int, list] = defaultdict(list)
    now = int(time.time() * 1000)
    for c in contracts:
        if not isinstance(c, dict):
            continue
        try:
            strike = float(c.get("strike"))
            exp = int(c.get("expiration_timestamp") or 0)
        except (TypeError, ValueError):
            continue
        if strike <= 0 or exp <= 0:
            continue
        if exp < 1e12:
            exp = int(exp * 1000)
        side = str(c.get("option_type") or "C")[:1].upper()
        if side not in ("C", "P"):
            side = "C"
        day = _utc_day_ms(exp)
        by[day].append(
            {
                "strike": strike,
                "side": side,
                "oi": float(c.get("open_interest") or 0),
                "vol": float(c.get("volume") or 0),
            }
        )
    days = sorted(d for d in by if d + 86_400_000 > now)
    if not days:
        days = sorted(by)
    nearest = days[0] if days else None
    pain_rows = list(by.get(nearest) or [])
    if len({r["strike"] for r in pain_rows}) < 4:
        pain_rows = [r for rows in by.values() for r in rows]
    strikes = sorted({r["strike"] for r in pain_rows})
    max_pain = None
    min_pain = None
    for test in strikes:
        pain = 0.0
        for r in pain_rows:
            w = r["oi"] or r["vol"] or 0.001
            if r["side"] == "C":
                pain += w * max(0.0, test - r["strike"])
            else:
                pain += w * max(0.0, r["strike"] - test)
        if min_pain is None or pain < min_pain:
            min_pain = pain
            max_pain = test
    agg: dict[float, dict] = {}
    for rows in by.values():
        for r in rows:
            slot = agg.setdefault(
                r["strike"],
                {"strike": r["strike"], "callOi": 0.0, "putOi": 0.0, "call": 0.0, "put": 0.0},
            )
            if r["side"] == "C":
                slot["callOi"] += r["oi"]
                slot["call"] += r["vol"]
            else:
                slot["putOi"] += r["oi"]
                slot["put"] += r["vol"]
    top = sorted(
        (
            {
                **v,
                "totalOi": v["callOi"] + v["putOi"],
                "total": v["call"] + v["put"],
            }
            for v in agg.values()
        ),
        key=lambda x: x["totalOi"],
        reverse=True,
    )[:12]
    return {
        "maxPainStrike": max_pain,
        "topStrikes": top,
        "nearestExpiry": nearest,
        "indexPrice": index_price,
    }


def _rv_from_closes(closes: list[float]) -> float | None:
    import math

    closes = [float(c) for c in closes][-31:]
    rets = [
        math.log(closes[i] / closes[i - 1])
        for i in range(1, len(closes))
        if closes[i - 1] > 0 and closes[i] > 0
    ]
    if len(rets) < 15:
        return None
    mean = sum(rets) / len(rets)
    var = sum((ret - mean) ** 2 for ret in rets) / (len(rets) - 1)
    ann = math.sqrt(var) * math.sqrt(365.0)
    if not (ann > 0):
        return None
    return ann


_RV_LIVE_CACHE_KEY = "options:rv-closes:v1"
_RV_LIVE_TTL = 6 * 3600


def _live_daily_closes() -> tuple[list[float], str | None]:
    """Completed UTC daily BTC/USD closes from free public venues. Coinbase → Bitstamp → Kraken."""
    today_ms = _normalize_day_ms(int(time.time() * 1000))

    def coinbase():
        rows = _fetch_json_url_short("https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=86400")
        # [time, low, high, open, close, volume]
        return sorted(
            (int(r[0]) * 1000, float(r[4])) for r in rows if isinstance(r, list) and len(r) >= 5
        )

    def bitstamp():
        data = _fetch_json_url_short("https://www.bitstamp.net/api/v2/ohlc/btcusd/?step=86400&limit=45")
        rows = ((data or {}).get("data") or {}).get("ohlc") or []
        return sorted((int(r["timestamp"]) * 1000, float(r["close"])) for r in rows)

    def kraken():
        data = _fetch_json_url_short("https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=1440")
        result = (data or {}).get("result") or {}
        rows = next((v for k, v in result.items() if k != "last" and isinstance(v, list)), [])
        return sorted((int(r[0]) * 1000, float(r[4])) for r in rows)

    for name, fn in (("Coinbase", coinbase), ("Bitstamp", bitstamp), ("Kraken", kraken)):
        try:
            rows = fn()
        except Exception:
            continue
        closes = [c for day, c in rows if day < today_ms and c > 0]
        if len(closes) >= 16:
            return closes, name
    return [], None


def _fetch_json_url_short(url, timeout=6):
    req = urllib.request.Request(
        url, headers={"User-Agent": BROWSER_UA, "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _close_to_close_rv_30d() -> float | None:
    """Annualized 30d close-to-close RV from the daily-close cache. Does not fit a model.

    The disk history file is gitignored, so Vercel does not ship it. Fall back to
    live daily closes from free public venues, cached for 6h.
    """
    try:
        raw = json.loads(_stats_history_disk_path().read_text(encoding="utf-8"))
        closes = [
            float(day["close"])
            for day in (raw.get("days") or [])
            if isinstance(day, dict) and day.get("close")
        ]
        rv = _rv_from_closes(closes)
        if rv is not None:
            return rv
    except Exception:
        pass
    try:
        cached = _cget(_RV_LIVE_CACHE_KEY, _RV_LIVE_TTL)
        if isinstance(cached, dict) and isinstance(cached.get("rv"), (int, float)):
            return float(cached["rv"])
        closes, source = _live_daily_closes()
        rv = _rv_from_closes(closes) if closes else None
        if rv is not None:
            _cset(_RV_LIVE_CACHE_KEY, {"rv": rv, "source": source}, _RV_LIVE_TTL)
        return rv
    except Exception:
        return None


def _options_term_rv_30d() -> dict:
    """Both IV gaps. Close-to-close and HAR term stay separate. No silent swap.

    The model term is the HAR run for the active 5Y suite key. A miss stays
    unavailable. An old run is returned with its age and a stale flag.
    """
    close_rv = _close_to_close_rv_30d()
    model = {
        "modelTermRv30d": None,
        "modelTermAsOf": None,
        "modelTermStale": False,
        "modelTermAgeSec": None,
        "modelTermKey": None,
        "modelTermModel": None,
    }
    try:
        from volatility_models import lookup_active_har_term

        found = lookup_active_har_term() or {}
        term = found.get("term")
        if isinstance(term, (int, float)) and term == term and float(term) > 0:
            model = {
                "modelTermRv30d": float(term),
                "modelTermAsOf": found.get("asOf"),
                "modelTermStale": bool(found.get("stale")),
                "modelTermAgeSec": found.get("ageSec"),
                "modelTermKey": found.get("cacheKey"),
                "modelTermModel": "har_rv",
            }
    except Exception:
        pass
    return {
        "closeToCloseRv30d": close_rv,
        "closeToCloseSource": "30d close-to-close RV" if close_rv else None,
        # termRv30d is the model term only. Close-to-close is the other field.
        "termRv30d": model.get("modelTermRv30d"),
        "termRvSource": "model term RV (HAR)" if model.get("modelTermRv30d") else None,
        "termRvModel": model.get("modelTermModel"),
        **model,
    }


def _fetch_options_payload(_html=""):
    summary = _fetch_json_url(
        f"{DERIBIT_API}/get_book_summary_by_currency?currency=BTC&kind=option"
    )
    index = _fetch_json_url(
        f"{DERIBIT_API}/get_index_price?index_name=btc_usd"
    )
    contracts = []
    for row in summary.get("result") or []:
        if not isinstance(row, dict):
            continue
        parsed = _parse_deribit_option_name(row.get("instrument_name") or "")
        if parsed:
            exp_ms, strike, opt_type = parsed
            row = {
                **row,
                "strike": strike,
                "expiration_timestamp": exp_ms,
                "option_type": "C" if opt_type == "call" else "P",
            }
        contracts.append(row)
    idx = index.get("result") or {}
    try:
        index_px = float(idx.get("index_price") or idx.get("indexPrice") or 0) or None
    except (TypeError, ValueError):
        index_px = None
    surface = _options_strike_stats(contracts, index_px)
    from options_skew import risk_reversal_25d

    skew = risk_reversal_25d(contracts, index_px)
    term = _options_term_rv_30d()
    return {
        "contracts": contracts,
        "index": idx,
        "dvol": _fetch_deribit_dvol(),
        "dvolTenor": "30d",
        "dvolSource": "Deribit DVOL",
        "maxPainStrike": surface.get("maxPainStrike"),
        "topStrikes": surface.get("topStrikes") or [],
        "nearestExpiry": surface.get("nearestExpiry"),
        "indexPrice": index_px,
        "skew25": skew.get("skew25"),
        "skewMethod": skew.get("method"),
        "skewExpiry": skew.get("expiry"),
        "skewLegs": skew.get("legs") or [],
        "skewTieOut": skew.get("tieOut"),
        "skewDeltaConvention": skew.get("deltaConvention") or "forward",
        "termRv30d": term.get("termRv30d"),
        "termRvSource": term.get("termRvSource"),
        "termRvModel": term.get("termRvModel"),
        "closeToCloseRv30d": term.get("closeToCloseRv30d"),
        "closeToCloseSource": term.get("closeToCloseSource"),
        "modelTermRv30d": term.get("modelTermRv30d"),
        "modelTermAsOf": term.get("modelTermAsOf"),
        "modelTermStale": term.get("modelTermStale"),
        "modelTermAgeSec": term.get("modelTermAgeSec"),
        "modelTermKey": term.get("modelTermKey"),
        "modelTermModel": term.get("modelTermModel"),
        "source": "deribit.com",
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }



OPTIONS_PARTIAL_TTL = 30


def _options_payload_missing_har(data) -> bool:
    if not isinstance(data, dict):
        return True
    term = data.get("modelTermRv30d")
    return not isinstance(term, (int, float)) or not (term == term and float(term) > 0)


def _merge_options_har(data: dict) -> dict | None:
    """Fill a cached options payload once HAR is on disk. Does not refit HAR."""
    term = _options_term_rv_30d()
    if _options_payload_missing_har(term):
        return None
    merged = dict(data)
    for field in (
        "closeToCloseRv30d",
        "closeToCloseSource",
        "termRv30d",
        "termRvSource",
        "termRvModel",
        "modelTermRv30d",
        "modelTermAsOf",
        "modelTermStale",
        "modelTermAgeSec",
        "modelTermKey",
        "modelTermModel",
    ):
        if field in term:
            merged[field] = term.get(field)
    merged["fetchedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return merged


def _decorate_options(data: dict, *, ttl: int) -> dict:
    out = dict(data)
    age = _iso_age_sec(out.get("fetchedAt"))
    out["ageSec"] = age
    out["stale"] = age is None or age > ttl
    return out


def get_options_payload(*, refresh=False):
    cached = None if refresh else _cget("options:v3", CACHE_TTL, refresh=False)
    if isinstance(cached, dict) and not _options_payload_missing_har(cached):
        return _decorate_options(cached, ttl=CACHE_TTL)
    if isinstance(cached, dict):
        rebuilt = _merge_options_har(cached)
        if rebuilt is not None:
            _cset("options:v3", rebuilt, CACHE_TTL)
            return _decorate_options(rebuilt, ttl=CACHE_TTL)
        age = _iso_age_sec(cached.get("fetchedAt"))
        if age is not None and age <= OPTIONS_PARTIAL_TTL:
            return _decorate_options(cached, ttl=OPTIONS_PARTIAL_TTL)
    data = _fetch_options_payload()
    ttl = OPTIONS_PARTIAL_TTL if _options_payload_missing_har(data) else CACHE_TTL
    _cset("options:v3", data, ttl)
    out = dict(data)
    out["ageSec"] = 0
    out["stale"] = False
    return out


_MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}


def _parse_deribit_option_name(name: str):
    """BTC-27JUN25-100000-C → (expiry_ms, strike, call|put) or None."""
    parts = (name or "").split("-")
    if len(parts) < 4:
        return None
    type_char = parts[-1].upper()
    if type_char not in ("C", "P"):
        return None
    try:
        strike = float(parts[-2])
    except ValueError:
        return None
    date_token = parts[1].upper()  # 27JUN25 or 4SEP26
    m = re.match(r"^(\d{1,2})([A-Z]{3})(\d{2,4})$", date_token)
    if not m:
        return None
    try:
        day = int(m.group(1))
        mon = _MONTHS.get(m.group(2))
        year = int(m.group(3))
        if mon is None:
            return None
        if year < 100:
            year += 2000
        dt = datetime(year, mon, day, 8, 0, 0, tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000), strike, ("call" if type_char == "C" else "put")
    except Exception:
        return None


def _quote_from_summary(row: dict) -> dict:
    iv = row.get("mark_iv") or 0
    try:
        iv = float(iv)
    except (TypeError, ValueError):
        iv = 0.0
    # Deribit mark_iv is percent
    iv_dec = iv / 100.0 if iv > 3 else iv
    return {
        "instrumentName": row.get("instrument_name") or "",
        "bid": row.get("bid_price"),
        "ask": row.get("ask_price"),
        "mark": float(row.get("mark_price") or 0),
        "iv": iv_dec,
        "openInterest": float(row.get("open_interest") or 0),
        "volume": float(row.get("volume") or 0),
    }


def get_options_chain_payload(*, refresh=False):
    """
    Options chain shaped for the BTC OptionStrat React island:
    { indexPrice, fetchedAt, expirations[], quotesByInstrument }
    """
    cache_key = "options-chain-v1"
    ttl = 25  # seconds — live-ish for strategy UI
    cached = _cget(cache_key, ttl, refresh=refresh)
    if cached is not None:
        return cached

    summary = _fetch_json_url(
        f"{DERIBIT_API}/get_book_summary_by_currency?currency=BTC&kind=option"
    )
    index = _fetch_json_url(
        f"{DERIBIT_API}/get_index_price?index_name=btc_usd"
    )
    rows = summary.get("result") or []
    index_price = float((index.get("result") or {}).get("index_price") or 0)
    if not index_price:
        for r in rows:
            up = r.get("underlying_price")
            if up:
                index_price = float(up)
                break

    now_ms = int(time.time() * 1000)
    by_expiry = {}
    quotes_by_instrument = {}

    for row in rows:
        name = row.get("instrument_name") or ""
        parsed = _parse_deribit_option_name(name)
        if not parsed:
            continue
        exp_ms, strike, opt_type = parsed
        if exp_ms < now_ms - 60_000:
            continue
        quote = _quote_from_summary(row)
        if not by_expiry.get(exp_ms):
            by_expiry[exp_ms] = {}
        if strike not in by_expiry[exp_ms]:
            by_expiry[exp_ms][strike] = {"call": None, "put": None}
        by_expiry[exp_ms][strike][opt_type] = quote
        quotes_by_instrument[name] = {
            **quote,
            "type": opt_type,
            "strike": strike,
            "expirationTimestamp": exp_ms,
        }

    expirations = []
    for exp_ms in sorted(by_expiry.keys()):
        strikes_map = by_expiry[exp_ms]
        strikes = []
        for strike in sorted(strikes_map.keys()):
            sides = strikes_map[strike]
            strikes.append({
                "strike": strike,
                "call": sides.get("call"),
                "put": sides.get("put"),
            })
        if len(strikes) < 3:
            continue
        dte = max(0, (exp_ms - now_ms) / 86_400_000)
        day = datetime.fromtimestamp(exp_ms / 1000, tz=timezone.utc)
        expirations.append({
            "expirationDate": day.strftime("%Y-%m-%d"),
            "expirationTimestamp": exp_ms,
            "daysToExpiration": dte,
            "strikes": strikes,
        })

    dvol = None
    dvol_as_of = None
    try:
        end_ts = now_ms
        start_ts = now_ms - 6 * 3600 * 1000
        vd = _fetch_json_url(
            f"{DERIBIT_API}/get_volatility_index_data"
            f"?currency=BTC&resolution=3600&start_timestamp={start_ts}&end_timestamp={end_ts}"
        )
        rows = (vd.get("result") or {}).get("data") or vd.get("result") or []
        # Each row is typically [timestamp, open, high, low, close]
        last = None
        if isinstance(rows, list) and rows:
            last = rows[-1]
        if isinstance(last, (list, tuple)) and len(last) >= 5:
            close = float(last[4])
            # Deribit DVOL is in percent (e.g. 48.2)
            dvol = close / 100.0 if close > 3 else close
            dvol_as_of = int(last[0])
        elif isinstance(last, dict) and last.get("close") is not None:
            close = float(last["close"])
            dvol = close / 100.0 if close > 3 else close
            dvol_as_of = int(last.get("timestamp") or now_ms)
    except Exception:
        dvol = None

    data = {
        "indexPrice": index_price,
        "fetchedAt": now_ms,
        "expirations": expirations,
        "quotesByInstrument": quotes_by_instrument,
        "dvol": dvol,
        "dvolAsOf": dvol_as_of,
    }
    _cset(cache_key, data, ttl)
    return data



ONCHAIN_CHART_NAMES = frozenset({
    "avg-block-size",
    "estimated-transaction-volume",
    "hash-rate",
    "miners-revenue",
    "n-transactions",
    "n-unique-addresses",
    "total-bitcoins",
    "transaction-fees",
})


def get_onchain_chart_payload(name, timespan="30days"):
    if name not in ONCHAIN_CHART_NAMES:
        raise ValueError(f"Unknown on-chain chart: {name}")
    from api_errors import canonical_timespan

    timespan = canonical_timespan(timespan, kind="onchain")
    key = f"onchain-chart:{name}:{timespan}"
    cached = _cget(key, CACHE_TTL)
    if cached is not None:
        return cached
    url = (
        f"https://api.blockchain.info/charts/{name}"
        f"?timespan={timespan}&format=json"
    )
    data = fetch_json(url)
    _cset(key, data, CACHE_TTL)
    return data


BITSTAMP_OHLC_URL = "https://www.bitstamp.net/api/v2/ohlc/btcusd/"
BLOCKCHAIN_MARKET_PRICE_URL = (
    "https://api.blockchain.info/charts/market-price?timespan=all&format=json"
)
def _stats_history_disk_path() -> Path:
    """History cache path. Tests and scripts can point BTC_DASH_DATA_DIR at a tmp dir."""
    explicit = (os.environ.get("BTC_DASH_DATA_DIR") or "").strip()
    if explicit:
        return Path(explicit) / "stats-btc-history-cache.json"
    return ROOT / "data" / "stats-btc-history-cache.json"
DAY_MS = 86_400_000


def _normalize_day_ms(ts_ms):
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
    midnight = datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc)
    return int(midnight.timestamp() * 1000)


def fetch_json_retry(url, retries=3, timeout=45, backoff=1.2):
    last_err = None
    for attempt in range(retries):
        try:
            return fetch_json(url, timeout=timeout)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
            last_err = exc
            if attempt < retries - 1:
                time.sleep(backoff * (attempt + 1))
    raise last_err


def _fetch_bitstamp_daily_btc():
    step = 86_400
    limit = 1000
    start = int(datetime(2011, 8, 1, tzinfo=timezone.utc).timestamp())
    now_ts = int(time.time())
    by_day = {}

    while start < now_ts:
        end = min(start + step * limit, now_ts + step)
        url = (
            f"{BITSTAMP_OHLC_URL}?step={step}&limit={limit}"
            f"&start={start}&end={end}"
        )
        payload = fetch_json_retry(url, retries=3, timeout=45)
        ohlc = payload.get("data", {}).get("ohlc", [])
        if not ohlc:
            break

        for row in ohlc:
            close = float(row["close"])
            if close <= 0:
                continue
            day = _normalize_day_ms(int(row["timestamp"]) * 1000)
            by_day[day] = {
                "date": day,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": close,
                "volume": float(row.get("volume") or 0),
                "source": "bitstamp",
            }

        last_ts = int(ohlc[-1]["timestamp"])
        if last_ts <= start:
            break
        start = last_ts + step
        time.sleep(0.08)

    if not by_day:
        raise RuntimeError("Bitstamp returned no daily OHLC rows")
    return [by_day[k] for k in sorted(by_day)]


def _fetch_blockchain_market_price():
    data = fetch_json_retry(BLOCKCHAIN_MARKET_PRICE_URL, retries=3, timeout=60)
    rows = []
    for point in data.get("values", []):
        close = float(point["y"])
        if close <= 0:
            continue
        day = _normalize_day_ms(int(point["x"]) * 1000)
        rows.append({
            "date": day,
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": 0,
            "source": "blockchain.info",
        })
    if not rows:
        raise RuntimeError("Blockchain.info returned no positive market prices")
    return rows


def _stitch_btc_stats_sources():
    errors = []
    bitstamp = []
    blockchain = []

    with ThreadPoolExecutor(max_workers=2) as pool:
        bitstamp_future = pool.submit(_fetch_bitstamp_daily_btc)
        blockchain_future = pool.submit(_fetch_blockchain_market_price)
        try:
            bitstamp = bitstamp_future.result(timeout=55)
        except Exception as exc:
            errors.append(f"Bitstamp: {exc}")
        try:
            blockchain = blockchain_future.result(timeout=55)
        except Exception as exc:
            errors.append(f"Blockchain.info: {exc}")

    if not bitstamp and not blockchain:
        raise RuntimeError("; ".join(errors) or "Both BTC history sources failed")

    first_bitstamp = bitstamp[0]["date"] if bitstamp else None
    merged = {}
    sources = []

    for row in blockchain:
        if first_bitstamp and row["date"] >= first_bitstamp:
            continue
        merged[row["date"]] = row
    if blockchain:
        sources.append("Blockchain.info")

    for row in bitstamp:
        merged[row["date"]] = row
    if bitstamp:
        sources.append("Bitstamp")

    stitched = [merged[k] for k in sorted(merged)]
    return stitched, errors, sources


def _fill_daily_gaps(rows):
    valid = [r for r in rows if float(r.get("close") or 0) > 0]
    if not valid:
        return [], 0

    valid.sort(key=lambda r: r["date"])
    known_dates = [r["date"] for r in valid]
    by_day = {r["date"]: r for r in valid}
    start_ms = known_dates[0]
    end_ms = known_dates[-1]
    filled = []
    interpolated = 0
    day = start_ms

    while day <= end_ms:
        if day in by_day:
            filled.append(by_day[day])
        else:
            prev_date = next((d for d in reversed(known_dates) if d < day), None)
            next_date = next((d for d in known_dates if d > day), None)
            if prev_date and next_date:
                prev_row = by_day[prev_date]
                next_row = by_day[next_date]
                gap_days = (next_date - prev_date) // DAY_MS
                offset = (day - prev_date) // DAY_MS
                frac = offset / gap_days
                close = prev_row["close"] + (next_row["close"] - prev_row["close"]) * frac
                filled.append({
                    "date": day,
                    "open": close,
                    "high": close,
                    "low": close,
                    "close": close,
                    "volume": 0,
                    "source": "interpolated",
                })
                interpolated += 1
            elif prev_date:
                prev_row = by_day[prev_date]
                filled.append({
                    "date": day,
                    "open": prev_row["close"],
                    "high": prev_row["close"],
                    "low": prev_row["close"],
                    "close": prev_row["close"],
                    "volume": 0,
                    "source": "interpolated",
                })
                interpolated += 1
        day += DAY_MS

    return filled, interpolated


def _stats_history_payload_from_days(days, meta=None):
    meta = meta or {}
    sources = meta.get("sources") or ["Bitstamp", "Blockchain.info"]
    payload = {
        "pair": "BTC/USD",
        "source": " + ".join(sources) if len(sources) > 1 else sources[0],
        "startDate": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(days[0]["date"] / 1000)
        ),
        "endDate": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(days[-1]["date"] / 1000)
        ),
        "count": len(days),
        "days": days,
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "stale": bool(meta.get("stale")),
        "warnings": list(meta.get("warnings") or []),
        "interpolatedDays": int(meta.get("interpolatedDays") or 0),
    }
    return payload


def _load_stats_history_disk_cache():
    path = _stats_history_disk_path()
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _save_stats_history_disk_cache(payload):
    path = _stats_history_disk_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, separators=(",", ":")),
            encoding="utf-8",
        )
    except OSError:
        pass


def _build_btc_stats_history():
    stitched, errors, sources = _stitch_btc_stats_sources()
    days, interpolated = _fill_daily_gaps(stitched)
    if not days:
        raise ValueError("No BTC history data available after gap fill")
    return days, {
        "sources": sources,
        "warnings": errors,
        "interpolatedDays": interpolated,
        "stale": False,
    }


def get_stats_btc_history_payload(*, refresh=False):
    key = "stats:btc-history"
    cached = _cget(key, STATS_HISTORY_CACHE_TTL, refresh=refresh)
    if cached is not None:
        return cached

    try:
        days, meta = _build_btc_stats_history()
        payload = _stats_history_payload_from_days(days, meta)
        _cset(key, payload, STATS_HISTORY_CACHE_TTL)
        _save_stats_history_disk_cache(payload)
        return payload
    except Exception as exc:
        stale_payload = _cget(key, STATS_HISTORY_CACHE_TTL * 7) or _load_stats_history_disk_cache()
        if stale_payload and stale_payload.get("days"):
            fallback = dict(stale_payload)
            fallback["stale"] = True
            warnings = list(fallback.get("warnings") or [])
            warnings.insert(0, str(exc))
            fallback["warnings"] = warnings
            return fallback
        raise RuntimeError(
            f"BTC history update failed ({exc}). No cached fallback available."
        ) from exc


def get_etf_payload(*, refresh=False):
    holdings = cached_fetch(
        "holdings", "https://bitbo.io/treasuries/us-etfs/", parse_holdings, refresh=refresh
    )
    farside_error = None
    flows = None
    try:
        flows = cached_fetch(
            "flows:farside:v3",
            FARSIDE_FLOW_URL,
            parse_farside_flows,
            refresh=refresh,
            user_agent=BROWSER_UA,
        )
    except Exception as exc:
        farside_error = f"{type(exc).__name__}: {exc}"
        flows = None
    bitbo_flows = None
    try:
        bitbo_flows = cached_fetch(
            "flows", "https://bitbo.io/treasuries/etf-flows/", parse_flows, refresh=refresh
        )
    except Exception:
        bitbo_flows = None
    if isinstance(flows, dict) and flows.get("rows"):
        flows = {
            **flows,
            "diffs": _flow_diffs(flows, bitbo_flows),
            "compareSource": "bitbo.io/treasuries/etf-flows" if bitbo_flows else None,
        }
    elif isinstance(bitbo_flows, dict) and bitbo_flows.get("rows"):
        flows = {
            **bitbo_flows,
            "source": "bitbo.io/treasuries/etf-flows",
            "status": "ok",
            "note": "Farside unavailable. These rows are bitbo and can differ from Farside.",
            "farsideError": farside_error,
            "diffs": [],
        }
    else:
        flows = {
            "tickers": list(FARSIDE_TICKERS),
            "rows": [],
            "summaries": [],
            "source": "farside.co.uk/btc",
            "status": "NO DATA",
            "reason": farside_error or "Farside and bitbo returned no flow rows",
            "diffs": [],
        }
    return {
        "holdings": holdings,
        "flows": flows,
        "source": flows.get("source"),
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


try:
    import yfinance as yf

    YFINANCE_AVAILABLE = True
except ImportError:
    yf = None
    YFINANCE_AVAILABLE = False

SYMBOL_LABELS = {
    "^GSPC": "S&P 500",
    "^DJI": "Dow Jones",
    "^IXIC": "Nasdaq Composite",
    "^RUT": "Russell 2000",
    "^VIX": "VIX",
    "^STOXX50E": "Euro Stoxx 50",
    "^N225": "Nikkei 225",
    "^HSI": "Hang Seng",
    "^FTSE": "FTSE 100",
    "^GDAXI": "DAX",
    "^FCHI": "CAC 40",
    "^AXJO": "ASX 200",
    "^BSESN": "S&P BSE Sensex",
    "^KS11": "KOSPI",
    "^TWII": "Taiwan Weighted",
    "^TNX": "10-Year Treasury",
    "^FVX": "5-Year Treasury",
    "^TYX": "30-Year Treasury",
    "^IRX": "13-Week Treasury",
    "DX-Y.NYB": "US Dollar Index",
    "EURUSD=X": "EUR / USD",
    "USDJPY=X": "USD / JPY",
    "GBPUSD=X": "GBP / USD",
    "AUDUSD=X": "AUD / USD",
    "USDCAD=X": "USD / CAD",
    "USDCHF=X": "USD / CHF",
    "USDCNH=X": "USD / CNH",
    "EURJPY=X": "EUR / JPY",
    "EURGBP=X": "EUR / GBP",
    "NZDUSD=X": "NZD / USD",
    "ES=F": "S&P 500 E-mini",
    "NQ=F": "Nasdaq E-mini",
    "YM=F": "Dow E-mini",
    "RTY=F": "Russell E-mini",
    "CL=F": "WTI Crude",
    "BZ=F": "Brent Crude",
    "GC=F": "Gold",
    "SI=F": "Silver",
    "NG=F": "Natural Gas",
    "HG=F": "Copper",
    "ZB=F": "30Y T-Bond Future",
    "ZN=F": "10Y T-Note Future",
    "ZF=F": "5Y T-Note Future",
    "6E=F": "Euro FX Future",
    "6J=F": "Yen FX Future",
}

TRADFI_SECTIONS = {
    "stocks-indices": {
        "title": "Global Indices",
        "heroes": ["^GSPC", "^DJI", "^IXIC", "^RUT"],
        "table": [
            "^VIX", "^STOXX50E", "^FTSE", "^GDAXI", "^FCHI",
            "^N225", "^HSI", "^AXJO", "^BSESN", "^KS11", "^TWII",
        ],
        "chart": "^GSPC",
        "chartLabel": "S&P 500",
        "charts": [
            {"symbol": "^GSPC", "label": "S&P 500"},
            {"symbol": "^DJI", "label": "Dow Jones"},
            {"symbol": "^IXIC", "label": "Nasdaq Composite"},
            {"symbol": "^RUT", "label": "Russell 2000"},
            {"symbol": "^GDAXI", "label": "DAX"},
            {"symbol": "^FTSE", "label": "FTSE 100"},
            {"symbol": "^STOXX50E", "label": "Euro Stoxx 50"},
            {"symbol": "^N225", "label": "Nikkei 225"},
            {"symbol": "^HSI", "label": "Hang Seng"},
            {"symbol": "^AXJO", "label": "ASX 200"},
        ],
        "priceMode": "price",
    },
    "stocks-companies": {
        "title": "Bellwethers",
        "heroes": ["AAPL", "MSFT", "NVDA", "AMZN"],
        "table": [
            "GOOGL", "META", "TSLA", "BRK-B", "JPM", "V",
            "UNH", "XOM", "WMT", "LLY",
        ],
        "chart": "SPY",
        "chartLabel": "S&P 500 (SPY)",
        "priceMode": "price",
    },
    "futures": {
        "title": "Futures",
        "heroes": ["ES=F", "NQ=F", "YM=F", "RTY=F"],
        "table": ["CL=F", "GC=F", "SI=F", "NG=F", "ZB=F", "ZN=F", "ZF=F", "6E=F", "6J=F"],
        "chart": "ES=F",
        "chartLabel": "S&P 500 E-mini",
        "charts": [
            {"symbol": "ES=F", "label": "S&P 500 E-mini"},
            {"symbol": "NQ=F", "label": "Nasdaq E-mini"},
            {"symbol": "CL=F", "label": "WTI Crude"},
            {"symbol": "GC=F", "label": "Gold"},
            {"symbol": "ZN=F", "label": "10Y T-Note"},
            {"symbol": "6E=F", "label": "Euro FX"},
        ],
        "priceMode": "price",
    },
    "rates": {
        "title": "Rates & Bonds",
        "heroes": ["^TNX", "^FVX", "^TYX", "^IRX"],
        "table": ["TLT", "IEF", "SHY", "LQD", "HYG", "TIP", "AGG", "BND"],
        "chart": "^TNX",
        "chartLabel": "10-Year Treasury Yield",
        "charts": [
            {"symbol": "^TNX", "label": "10-Year Treasury"},
            {"symbol": "^FVX", "label": "5-Year Treasury"},
            {"symbol": "^TYX", "label": "30-Year Treasury"},
            {"symbol": "TLT", "label": "20+ Year Treasuries"},
            {"symbol": "IEF", "label": "7-10 Year Treasuries"},
            {"symbol": "HYG", "label": "High Yield"},
        ],
        "priceMode": "yield",
    },
    "currencies": {
        "title": "Currencies",
        "heroes": ["DX-Y.NYB", "EURUSD=X", "USDJPY=X", "GBPUSD=X"],
        "table": [
            "AUDUSD=X", "USDCAD=X", "USDCHF=X", "USDCNH=X",
            "EURJPY=X", "EURGBP=X", "NZDUSD=X",
        ],
        "chart": "DX-Y.NYB",
        "chartLabel": "US Dollar Index",
        "charts": [
            {"symbol": "DX-Y.NYB", "label": "US Dollar Index"},
            {"symbol": "EURUSD=X", "label": "EUR / USD"},
            {"symbol": "USDJPY=X", "label": "USD / JPY"},
            {"symbol": "GBPUSD=X", "label": "GBP / USD"},
            {"symbol": "AUDUSD=X", "label": "AUD / USD"},
            {"symbol": "USDCNH=X", "label": "USD / CNH"},
        ],
        "priceMode": "fx",
    },
    "commodities": {
        "title": "Commodities",
        "heroes": ["CL=F", "BZ=F", "GC=F", "SI=F"],
        "table": ["HG=F", "NG=F", "ZC=F", "ZS=F", "KC=F", "CT=F", "PL=F", "PA=F"],
        "chart": "CL=F",
        "chartLabel": "WTI Crude",
        "charts": [
            {"symbol": "CL=F", "label": "WTI Crude"},
            {"symbol": "BZ=F", "label": "Brent Crude"},
            {"symbol": "GC=F", "label": "Gold"},
            {"symbol": "SI=F", "label": "Silver"},
            {"symbol": "HG=F", "label": "Copper"},
            {"symbol": "NG=F", "label": "Natural Gas"},
        ],
        "priceMode": "price",
    },
    "sectors": {
        "title": "Sectors",
        "heroes": ["XLK", "XLF", "XLE", "XLV"],
        "table": [
            "XLK", "XLF", "XLE", "XLV", "XLI", "XLP", "XLY", "XLU",
            "XLRE", "XLB", "XLC",
        ],
        "chart": "SPY",
        "chartLabel": "S&P 500 (SPY)",
        "charts": [
            {"symbol": "SPY", "label": "S&P 500"},
            {"symbol": "XLK", "label": "Technology"},
            {"symbol": "XLF", "label": "Financials"},
            {"symbol": "XLE", "label": "Energy"},
            {"symbol": "XLV", "label": "Health Care"},
            {"symbol": "XLU", "label": "Utilities"},
        ],
        "priceMode": "price",
    },
    "energy": {
        "title": "Energy",
        "heroes": ["CL=F", "BZ=F", "NG=F", "XLE"],
        "table": ["USO", "UNG", "XOM", "CVX", "COP", "OXY", "SLB", "HAL"],
        "chart": "CL=F",
        "chartLabel": "WTI Crude",
        "charts": [
            {"symbol": "CL=F", "label": "WTI Crude"},
            {"symbol": "BZ=F", "label": "Brent Crude"},
            {"symbol": "NG=F", "label": "Natural Gas"},
            {"symbol": "XLE", "label": "Energy Sector"},
            {"symbol": "USO", "label": "US Oil Fund"},
            {"symbol": "XOM", "label": "Exxon Mobil"},
        ],
        "priceMode": "price",
    },
}

TRADFI_WATCHLIST_SECTIONS = frozenset(
    {
        "stocks-companies",
        "stocks-indices",
        "futures",
        "rates",
        "currencies",
        "commodities",
        "sectors",
        "energy",
    }
)

TRADFI_CHART_CFG_SECTIONS = frozenset(
    {
        "stocks-indices",
        "futures",
        "rates",
        "currencies",
        "commodities",
        "sectors",
        "energy",
    }
)

SECTOR_LABELS = {
    "XLK": "Technology",
    "XLF": "Financials",
    "XLE": "Energy",
    "XLV": "Health Care",
    "XLI": "Industrials",
    "XLP": "Consumer Staples",
    "XLY": "Consumer Disc.",
    "XLU": "Utilities",
    "XLRE": "Real Estate",
    "XLB": "Materials",
    "XLC": "Comm. Services",
}


def _yahoo_quote_label(raw):
    symbol = raw.get("symbol") or ""
    name = (
        raw.get("shortName")
        or raw.get("longName")
        or SECTOR_LABELS.get(symbol)
        or symbol
    )
    return name


def _symbol_label(symbol, fallback=None):
    return (
        SYMBOL_LABELS.get(symbol)
        or SECTOR_LABELS.get(symbol)
        or fallback
        or symbol
    )


def _closes_for_symbol(data, symbol, multi):
    if data is None or getattr(data, "empty", True):
        return None
    try:
        cols = getattr(data, "columns", None)
        if cols is not None and getattr(cols, "nlevels", 1) > 1:
            level0 = cols.get_level_values(0)
            level1 = cols.get_level_values(1)
            if symbol in level0:
                return data[symbol]["Close"].dropna()
            if symbol in level1:
                return data.xs("Close", axis=1, level=0)[symbol].dropna()
        if "Close" in data:
            close = data["Close"]
            if getattr(close, "ndim", 1) > 1 and symbol in getattr(close, "columns", []):
                return close[symbol].dropna()
            return close.dropna()
    except Exception:
        return None
    return None


def _as_float(value):
    if value is None:
        return None
    if hasattr(value, "item"):
        return float(value.item())
    return float(value)


def _quote_from_closes(symbol, closes):
    if closes is None or closes.empty:
        return None
    price = _as_float(closes.iloc[-1])
    prev = _as_float(closes.iloc[-2]) if len(closes) >= 2 else price
    change = price - prev
    change_pct = (change / prev) * 100 if prev else None
    return {
        "symbol": symbol,
        "name": _symbol_label(symbol),
        "price": price,
        "change": change,
        "changePct": change_pct,
        "currency": "USD",
        "marketState": "REGULAR",
        "previousClose": prev,
    }


def _cached_symbol_name(symbol):
    return _cget(f"name:{symbol}", SYMBOL_NAME_CACHE_TTL)


def _store_symbol_name(symbol, name):
    if symbol and name:
        _cset(f"name:{symbol}", name, SYMBOL_NAME_CACHE_TTL)


def _enrich_quote_names(by_symbol):
    """Attach human-readable names for equities (yfinance shortName/longName)."""
    if not YFINANCE_AVAILABLE or not by_symbol:
        return

    need = [
        sym
        for sym, quote in by_symbol.items()
        if sym and (not quote.get("name") or quote["name"] == sym)
    ]
    if not need:
        return

    still_need = []
    for sym in need:
        cached = _cached_symbol_name(sym)
        if cached:
            by_symbol[sym]["name"] = cached
        else:
            still_need.append(sym)

    if not still_need:
        return

    for sym in still_need:
        try:
            info = yf.Ticker(sym).info or {}
            name = info.get("shortName") or info.get("longName")
            if name:
                by_symbol[sym]["name"] = name
                _store_symbol_name(sym, name)
        except Exception:
            continue


def _enrich_quote_rows(rows):
    by_symbol = {q["symbol"]: q for q in rows if q.get("symbol")}
    _enrich_quote_names(by_symbol)


def _quote_from_ticker_history(symbol):
    try:
        hist = yf.Ticker(symbol).history(period="5d", auto_adjust=True)
        closes = hist["Close"].dropna() if hist is not None and not hist.empty else None
        return _quote_from_closes(symbol, closes)
    except Exception:
        return None


def fetch_yfinance_quotes(symbols):
    if not YFINANCE_AVAILABLE:
        raise RuntimeError("yfinance is not installed — run: pip3 install yfinance")

    unique = [sym for sym in dict.fromkeys(symbols) if sym]
    by_symbol = {}
    chunk_size = 6

    for i in range(0, len(unique), chunk_size):
        chunk = unique[i : i + chunk_size]
        try:
            data = yf.download(
                chunk,
                period="5d",
                group_by="ticker",
                threads=False,
                progress=False,
                auto_adjust=True,
            )
            multi = len(chunk) > 1
            for sym in chunk:
                if sym in by_symbol:
                    continue
                closes = _closes_for_symbol(data, sym, multi)
                quote = _quote_from_closes(sym, closes)
                if quote:
                    by_symbol[sym] = quote
        except Exception:
            pass

    for sym in unique:
        if sym in by_symbol:
            continue
        quote = _quote_from_ticker_history(sym)
        if quote:
            by_symbol[sym] = quote

    _enrich_quote_names(by_symbol)
    return by_symbol


def _index_year(idx):
    if hasattr(idx, "year"):
        return idx.year
    try:
        return int(str(idx)[:4])
    except (TypeError, ValueError):
        return None


def _perf_from_closes(closes):
    if closes is None or closes.empty:
        return None
    closes = closes.dropna()
    count = len(closes)
    if count < 2:
        return None

    current = _as_float(closes.iloc[-1])

    def ret_at(offset):
        pos = count - 1 - offset
        if pos < 0:
            return None
        base = _as_float(closes.iloc[pos])
        if not base:
            return None
        return ((current / base) - 1) * 100

    ytd = None
    last_year = _index_year(closes.index[-1])
    if last_year is not None:
        base = None
        for i in range(count):
            year = _index_year(closes.index[i])
            if year is not None and year >= last_year:
                if i > 0:
                    base = _as_float(closes.iloc[i - 1])
                break
        if base:
            ytd = ((current / base) - 1) * 100

    return {
        "w1": ret_at(5),
        "m1": ret_at(21),
        "m3": ret_at(63),
        "m12": ret_at(252),
        "ytd": ytd,
    }


def _history_points_from_closes(closes, days=90):
    if closes is None or closes.empty:
        return []
    tail = closes.dropna().tail(days)
    points = []
    for idx, close in tail.items():
        date = idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10]
        points.append({"date": date, "close": _as_float(close)})
    return points


def _news_url_from_item(item):
    content = item.get("content") or item
    for key in ("canonicalUrl", "clickThroughUrl", "previewUrl"):
        obj = content.get(key)
        if isinstance(obj, dict) and obj.get("url"):
            return obj["url"]
        if isinstance(obj, str) and obj:
            return obj
    return content.get("link") or content.get("url") or item.get("link") or item.get("url")


def _news_published_at(item):
    content = item.get("content") or item
    raw = (
        content.get("pubDate")
        or content.get("displayTime")
        or item.get("providerPublishTime")
    )
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(raw)))
        except (TypeError, ValueError, OSError):
            return None
    return str(raw)


def _news_source_name(item):
    content = item.get("content") or item
    provider = content.get("provider") or item.get("provider")
    if isinstance(provider, dict):
        return provider.get("displayName") or "Yahoo Finance"
    return item.get("publisher") or "Yahoo Finance"


def _fetch_stock_news(symbols, per_symbol=4, max_total=30):
    if not YFINANCE_AVAILABLE:
        return []

    by_key = {}
    for sym in symbols:
        if not sym:
            continue
        try:
            items = yf.Ticker(sym).news or []
        except Exception:
            continue
        for item in items[:per_symbol]:
            content = item.get("content") or item
            link = _news_url_from_item(item)
            key = link or content.get("id") or item.get("id")
            if not key:
                continue
            if key in by_key:
                if sym not in by_key[key]["symbols"]:
                    by_key[key]["symbols"].append(sym)
                continue
            by_key[key] = {
                "title": content.get("title") or item.get("title") or "Untitled",
                "link": link or "#",
                "source": _news_source_name(item),
                "publishedAt": _news_published_at(item),
                "symbols": [sym],
            }

    articles = sorted(
        by_key.values(),
        key=lambda a: a.get("publishedAt") or "",
        reverse=True,
    )
    return articles[:max_total]


def _watchlist_chart_symbols(hero_symbols, table_symbols):
    return list(dict.fromkeys([s for s in hero_symbols + table_symbols if s]))


def _quote_label_from_rows(symbol, heroes, table):
    for row in heroes + table:
        if row.get("symbol") == symbol:
            name = row.get("name")
            if name and name != symbol:
                return name
    return _symbol_label(symbol)


def fetch_yfinance_history_batch(symbols, period="1y"):
    if not YFINANCE_AVAILABLE:
        raise RuntimeError("yfinance is not installed — run: pip3 install yfinance")

    unique = [sym for sym in dict.fromkeys(symbols) if sym]
    by_symbol = {}
    chunk_size = 6

    for i in range(0, len(unique), chunk_size):
        chunk = unique[i : i + chunk_size]
        try:
            data = yf.download(
                chunk,
                period=period,
                group_by="ticker",
                threads=False,
                progress=False,
                auto_adjust=True,
            )
            multi = len(chunk) > 1
            for sym in chunk:
                if sym in by_symbol:
                    continue
                closes = _closes_for_symbol(data, sym, multi)
                if closes is not None and not closes.empty:
                    by_symbol[sym] = closes
        except Exception:
            pass

    for sym in unique:
        if sym in by_symbol:
            continue
        try:
            hist = yf.Ticker(sym).history(period=period, auto_adjust=True)
            closes = hist["Close"].dropna() if hist is not None and not hist.empty else None
            if closes is not None and not closes.empty:
                by_symbol[sym] = closes
        except Exception:
            continue

    return by_symbol


def fetch_yfinance_chart(symbol, range_="3mo"):
    if not YFINANCE_AVAILABLE:
        raise RuntimeError("yfinance is not installed — run: pip3 install yfinance")

    period = "3mo" if range_ == "3mo" else "5d"
    data = yf.download(
        symbol,
        period=period,
        progress=False,
        auto_adjust=True,
    )
    closes = _closes_for_symbol(data, symbol, multi=False)
    points = _history_points_from_closes(closes, days=90 if range_ == "3mo" else 5)
    return {
        "symbol": symbol,
        "label": _symbol_label(symbol),
        "currency": "USD",
        "points": points,
    }


def _normalize_yahoo_quote(raw):
    price = raw.get("regularMarketPrice")
    change = raw.get("regularMarketChange")
    change_pct = raw.get("regularMarketChangePercent")
    if change_pct is None and price and raw.get("regularMarketPreviousClose"):
        prev = raw.get("regularMarketPreviousClose")
        if prev:
            change = price - prev
            change_pct = (change / prev) * 100

    return {
        "symbol": raw.get("symbol"),
        "name": _yahoo_quote_label(raw),
        "price": price,
        "change": change,
        "changePct": change_pct,
        "currency": raw.get("currency"),
        "marketState": raw.get("marketState"),
        "previousClose": raw.get("regularMarketPreviousClose"),
    }


def _yahoo_chart_result(symbol, range_="3mo", timeout=8):
    """Yahoo public chart JSON via stdlib. Works where yfinance is not installed (Vercel)."""
    from urllib.parse import quote

    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        + quote(str(symbol), safe="")
        + f"?range={range_}&interval=1d"
    )
    # Yahoo answers 429 to full browser UA strings from some egress; plain UA passes.
    last = None
    data = None
    for host in ("query1", "query2"):
        req = urllib.request.Request(
            url.replace("query1.finance", host + ".finance"),
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            break
        except Exception as exc:
            last = exc
    if data is None:
        raise last
    result = ((data or {}).get("chart") or {}).get("result") or []
    return result[0] if result else None


def _yahoo_chart_rows(result):
    ts = (result or {}).get("timestamp") or []
    quote_rows = (((result or {}).get("indicators") or {}).get("quote") or [{}])[0]
    closes = quote_rows.get("close") or []
    rows = []
    for stamp, close in zip(ts, closes):
        if close is None:
            continue
        try:
            day = datetime.fromtimestamp(int(stamp), tz=timezone.utc).strftime("%Y-%m-%d")
            rows.append((day, float(close)))
        except (TypeError, ValueError, OSError, OverflowError):
            continue
    return rows


def _quote_from_yahoo_chart_result(symbol, result):
    meta = (result or {}).get("meta") or {}
    rows = _yahoo_chart_rows(result)
    price = meta.get("regularMarketPrice")
    try:
        price = float(price) if price is not None else None
    except (TypeError, ValueError):
        price = None
    if price is None and rows:
        price = rows[-1][1]
    if price is None:
        return None
    # Previous session close: the daily bar before the latest one.
    prev = rows[-2][1] if len(rows) >= 2 else None
    if prev is None and meta.get("chartPreviousClose") is not None:
        try:
            prev = float(meta.get("chartPreviousClose"))
        except (TypeError, ValueError):
            prev = None
    change = (price - prev) if prev is not None else None
    change_pct = (change / prev) * 100.0 if prev not in (None, 0) and change is not None else None
    return {
        "symbol": symbol,
        "name": meta.get("shortName") or meta.get("longName") or _symbol_label(symbol),
        "price": price,
        "change": change,
        "changePct": change_pct,
        "currency": meta.get("currency") or "USD",
        "marketState": meta.get("marketState") or "REGULAR",
        "previousClose": prev,
    }


def fetch_yahoo_chart_quotes(symbols):
    unique = [sym for sym in dict.fromkeys(symbols) if sym]

    def one(sym):
        try:
            result = _yahoo_chart_result(sym, "5d", timeout=8)
            return sym, (_quote_from_yahoo_chart_result(sym, result) if result else None)
        except Exception:
            return sym, None

    out = {}
    if not unique:
        return out
    with ThreadPoolExecutor(max_workers=min(8, len(unique))) as pool:
        for sym, quote_row in pool.map(one, unique):
            if quote_row:
                out[sym] = quote_row
    return out


def fetch_yahoo_chart_series(symbol, range_="3mo"):
    try:
        result = _yahoo_chart_result(symbol, range_ or "3mo", timeout=10)
    except Exception:
        result = None
    rows = _yahoo_chart_rows(result) if result else []
    days = 90 if range_ == "3mo" else 5
    meta = (result or {}).get("meta") or {}
    return {
        "symbol": symbol,
        "label": meta.get("shortName") or _symbol_label(symbol),
        "currency": meta.get("currency") or "USD",
        "points": [{"date": day, "close": close} for day, close in rows[-days:]],
    }


def fetch_yahoo_quotes(symbols):
    if YFINANCE_AVAILABLE:
        try:
            quotes = fetch_yfinance_quotes(symbols)
            if quotes:
                return quotes
        except Exception:
            pass
    return fetch_yahoo_chart_quotes(symbols)


def fetch_yahoo_chart(symbol, range_="3mo"):
    if YFINANCE_AVAILABLE:
        try:
            chart = fetch_yfinance_chart(symbol, range_=range_)
            if chart and chart.get("points"):
                return chart
        except Exception:
            pass
    return fetch_yahoo_chart_series(symbol, range_=range_)


_SYMBOL_RE = re.compile(r"^[A-Za-z0-9.\-=^]{1,12}$")


def _parse_tradfi_symbol_list(raw, max_count=None):
    if not raw:
        return []
    out = []
    seen = set()
    for part in raw.split(","):
        sym = part.strip().upper()
        if not sym or sym in seen:
            continue
        if not _SYMBOL_RE.match(sym):
            continue
        seen.add(sym)
        out.append(sym)
        if max_count and len(out) >= max_count:
            break
    return out


def _quote_or_stub(symbol, quotes):
    if not symbol:
        return {
            "symbol": "",
            "name": "",
            "price": None,
            "change": None,
            "changePct": None,
            "currency": "USD",
            "marketState": "REGULAR",
            "previousClose": None,
        }
    q = quotes.get(symbol)
    if q:
        return q
    cached_name = _cached_symbol_name(symbol)
    return {
        "symbol": symbol,
        "name": cached_name or _symbol_label(symbol),
        "price": None,
        "change": None,
        "changePct": None,
        "currency": "USD",
        "marketState": "REGULAR",
        "previousClose": None,
    }


def _fetch_tradfi_section(section, heroes_override=None, symbols_override=None):
    cfg = TRADFI_SECTIONS.get(section)
    if not cfg:
        raise ValueError(f"Unknown TradFi section: {section}")

    hero_symbols = (
        list(heroes_override)
        if heroes_override is not None
        else list(cfg["heroes"])
    )
    table_symbols = (
        list(symbols_override)
        if symbols_override is not None
        else list(cfg["table"])
    )

    fetch_symbols = list(
        dict.fromkeys([s for s in hero_symbols + table_symbols if s])
    )
    quotes = fetch_yahoo_quotes(fetch_symbols) if fetch_symbols else {}

    heroes = []
    for sym in hero_symbols:
        if not sym:
            heroes.append(_quote_or_stub("", quotes))
            continue
        heroes.append(_quote_or_stub(sym, quotes))

    table = []
    for sym in table_symbols:
        if not sym:
            table.append(_quote_or_stub("", quotes))
            continue
        table.append(_quote_or_stub(sym, quotes))

    if section in TRADFI_WATCHLIST_SECTIONS:
        _enrich_quote_rows(heroes + [row for row in table if row.get("symbol")])

    has_override = heroes_override is not None or symbols_override is not None
    if section == "sectors" and not has_override:
        table.sort(
            key=lambda x: x.get("changePct") if x.get("changePct") is not None else 0,
            reverse=True,
        )
        heroes = table[:4] if len(table) >= 4 else heroes

    charts = None
    news = None
    if section in TRADFI_WATCHLIST_SECTIONS:
        watchlist_custom = section == "stocks-companies" or (
            has_override and section in TRADFI_WATCHLIST_SECTIONS
        )
        charts_cfg = cfg.get("charts") or [
            {"symbol": cfg["chart"], "label": cfg.get("chartLabel", cfg["chart"])}
        ]
        if watchlist_custom:
            perf_symbols = _watchlist_chart_symbols(hero_symbols, table_symbols)
            chart_symbol_order = perf_symbols[:8]
        else:
            perf_symbols = list(
                dict.fromkeys(
                    [s for s in hero_symbols + table_symbols if s]
                    + [c["symbol"] for c in charts_cfg if c.get("symbol")]
                )
            )
            chart_symbol_order = [c["symbol"] for c in charts_cfg if c.get("symbol")]

        history = fetch_yfinance_history_batch(perf_symbols, period="2y")

        def _attach_perf(row):
            sym = row.get("symbol")
            if sym and sym in history:
                perf = _perf_from_closes(history[sym])
                if perf:
                    row["perf"] = perf
            return row

        heroes = [_attach_perf(row) for row in heroes]
        table = [_attach_perf(row) for row in table]

        charts = []
        use_chart_cfg_labels = (
            not watchlist_custom and section in TRADFI_CHART_CFG_SECTIONS
        )
        for sym in chart_symbol_order:
            if not sym:
                continue
            if use_chart_cfg_labels:
                entry = next(
                    (c for c in charts_cfg if c.get("symbol") == sym),
                    {"symbol": sym},
                )
                label = entry.get("label") or _symbol_label(sym)
            else:
                label = _quote_label_from_rows(sym, heroes, table)
            closes = history.get(sym)
            if closes is None:
                chart_obj = fetch_yahoo_chart(sym)
                charts.append(chart_obj)
                continue
            charts.append(
                {
                    "symbol": sym,
                    "label": label,
                    "currency": "USD",
                    "points": _history_points_from_closes(closes, days=90),
                }
            )
        chart = charts[0] if charts else fetch_yahoo_chart(cfg["chart"])
        if section in ("stocks-companies", "stocks-indices"):
            news = _fetch_stock_news(perf_symbols)
    else:
        chart = fetch_yahoo_chart(cfg["chart"])

    payload = {
        "section": section,
        "title": cfg["title"],
        "priceMode": cfg.get("priceMode", "price"),
        "heroes": heroes,
        "table": table,
        "chart": chart,
        "chartLabel": cfg.get("chartLabel", cfg["chart"]),
        "source": "Yahoo Finance via yfinance",
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if charts is not None:
        payload["charts"] = charts
    if news is not None:
        payload["news"] = news
    return payload


def get_tradfi_payload(section, heroes_override=None, symbols_override=None, *, refresh=False):
    key = f"tradfi:{section}"
    if section in TRADFI_WATCHLIST_SECTIONS and (
        heroes_override is not None or symbols_override is not None
    ):
        hero_key = ",".join(heroes_override or [])
        sym_key = ",".join(symbols_override or [])
        key = f"tradfi:{section}:heroes={hero_key}:symbols={sym_key}"
    cached = _cget(key, CACHE_TTL, refresh=refresh)
    if cached is not None:
        return cached
    data = _fetch_tradfi_section(section, heroes_override, symbols_override)
    _cset(key, data, CACHE_TTL)
    return data


MACRO_SECTIONS = {
    "rates": {
        "title": "Rates",
        "heroes": ["^TNX", "^FVX", "^IRX", "^TYX"],
        "table": ["TLT", "IEF", "SHY", "TIP", "AGG", "BND"],
        "chart": "^TNX",
        "chartLabel": "10-Year Treasury Yield",
        "priceMode": "yield",
    },
    "dollar": {
        "title": "US Dollar",
        "heroes": ["DX-Y.NYB", "EURUSD=X", "USDJPY=X", "GBPUSD=X"],
        "table": ["UUP", "FXE", "FXY", "USDCNH=X", "AUDUSD=X", "USDCHF=X"],
        "chart": "DX-Y.NYB",
        "chartLabel": "US Dollar Index (DXY)",
        "priceMode": "fx",
    },
    "liquidity": {
        "title": "Net Liquidity",
        "heroes": [],
        "table": [],
        "chart": "NETLIQ",
        "chartLabel": "Fed net liquidity (USD billions)",
        "priceMode": "price",
        "unit": "USD billions",
        "formula": "net = WALCL/1000 - RRPONTSYD - WTREGEN/1000",
    },
    "risk": {
        "title": "Risk Sentiment",
        "heroes": ["^VIX", "^GSPC", "^IXIC", "HYG"],
        "table": ["SPY", "QQQ", "IWM", "XLK", "XLF", "TLT"],
        "chart": "^VIX",
        "chartLabel": "VIX Volatility Index",
        "priceMode": "price",
    },
    "inflation": {
        "title": "Inflation",
        "heroes": ["TIP", "GLD", "^TNX", "USO"],
        "table": ["VTIP", "SCHP", "DBC", "XLE", "CPER", "WEAT"],
        "chart": "TIP",
        "chartLabel": "TIPS ETF (TIP)",
        "priceMode": "price",
    },
    "commodities": {
        "title": "Commodities",
        "heroes": ["GC=F", "SI=F", "CL=F", "HG=F"],
        "table": ["GLD", "SLV", "USO", "UNG", "DBA", "PALL"],
        "chart": "GC=F",
        "chartLabel": "Gold Futures",
        "priceMode": "price",
    },
}


def _asof_backward(obs, dates):
    """Last observation on or before each date. Dates and obs are YYYY-MM-DD ascending."""
    out = {}
    j = 0
    last = None
    n = len(obs)
    for day in dates:
        while j < n and obs[j][0] <= day:
            last = obs[j][1]
            j += 1
        out[day] = last
    return out


def _fetch_fed_net_liquidity(cfg):
    """WALCL (millions → billions) minus RRP and TGA, aligned on WALCL dates."""
    return _fetch_macro_liquidity(cfg)


def _assemble_fed_net_liquidity(cfg, fetched):
    walcl = fetched["WALCL"]
    dates = [day for day, _ in walcl]
    rrp_at = _asof_backward(fetched["RRPONTSYD"], dates)
    tga_at = _asof_backward(fetched["WTREGEN"], dates)

    points = []
    for day, raw in walcl:
        rrp = rrp_at.get(day)
        tga = tga_at.get(day)
        if raw is None or rrp is None or tga is None:
            continue
        walcl_b = raw / 1000.0
        # WTREGEN is published in millions of dollars; WALCL and RRP are billions.
        tga_b = float(tga) / 1000.0
        net = walcl_b - float(rrp) - tga_b
        points.append(
            {
                "date": day,
                "walcl": round(walcl_b, 4),
                "rrp": round(float(rrp), 4),
                "tga": round(tga_b, 4),
                "net": round(net, 4),
            }
        )

    latest = points[-1] if points else None
    prev = points[-2] if len(points) > 1 else None

    def _quote(name, symbol, key):
        price = latest.get(key) if latest else None
        change = None
        change_pct = None
        base = prev.get(key) if prev else None
        if price is not None and base not in (None, 0):
            change = price - base
            change_pct = (change / base) * 100.0
        return {
            "symbol": symbol,
            "name": name,
            "price": price,
            "change": change,
            "changePct": change_pct,
            "currency": "USD",
        }

    rows = []
    if latest:
        rows = [
            _quote("Net liquidity", "NET", "net"),
            _quote("Fed assets (WALCL)", "WALCL", "walcl"),
            _quote("Reverse repo (RRP)", "RRP", "rrp"),
            _quote("Treasury General Account", "TGA", "tga"),
        ]

    formula = cfg.get("formula") or "net = WALCL/1000 - RRPONTSYD - WTREGEN/1000"
    unit = cfg.get("unit") or "USD billions"
    label = cfg.get("chartLabel") or "Fed net liquidity (USD billions)"
    chart_points = [
        {
            "date": row["date"],
            "close": row["net"],
            "walcl": row["walcl"],
            "rrp": row["rrp"],
            "tga": row["tga"],
            "net": row["net"],
        }
        for row in points
    ]
    return {
        "section": "liquidity",
        "title": cfg.get("title") or "Net Liquidity",
        "priceMode": cfg.get("priceMode") or "price",
        "heroes": rows,
        "table": rows,
        "chart": {"symbol": "NETLIQ", "label": label, "points": chart_points},
        "chartLabel": label,
        "points": points,
        "latest": latest,
        "unit": unit,
        "formula": formula,
        "source": "FRED",
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


_H41_ZIP_URL = "https://www.federalreserve.gov/datadownload/Output.aspx?rel=H41&filetype=zip"
# Wednesday level, not seasonally adjusted, millions of dollars.
_H41_NET_LIQ_SERIES = {
    "WALCL": "RESPPMA_N.WW",  # Total assets
    "RRPO": "RESPPLLRD_N.WW",  # Reverse repos: others (ON RRP counterparties ex foreign official)
    "WTREGEN": "RESPPLLDT_XAW_N.WW",  # U.S. Treasury general account, weekly average (= FRED WTREGEN)
}
_MACRO_LIQ_LAST_GOOD_KEY = "macro:liquidity:lastgood:v1"


def _fetch_h41_net_liquidity_series(timeout=25):
    """Fed H.4.1 Data Download package (free, no key). Returns FRED-unit series."""
    import io
    import zipfile

    req = urllib.request.Request(_H41_ZIP_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        blob = resp.read()
    wanted = {v: k for k, v in _H41_NET_LIQ_SERIES.items()}
    found = {k: [] for k in _H41_NET_LIQ_SERIES}
    current = None
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        member = next(n for n in zf.namelist() if n.endswith("H41_data.xml"))
        with zf.open(member) as fh:
            for event, elem in ET.iterparse(fh, events=("start", "end")):
                tag = elem.tag.rsplit("}", 1)[-1]
                if event == "start" and tag == "Series":
                    current = wanted.get(elem.attrib.get("SERIES_NAME"))
                elif event == "end" and tag == "Obs":
                    if current:
                        try:
                            found[current].append(
                                (elem.attrib["TIME_PERIOD"][:10], float(elem.attrib["OBS_VALUE"]))
                            )
                        except (KeyError, TypeError, ValueError):
                            pass
                    elem.clear()
                elif event == "end" and tag == "Series":
                    current = None
                    elem.clear()
    for key in found:
        found[key].sort(key=lambda row: row[0])
    # FRED RRPONTSYD is in billions; H.4.1 is in millions.
    rrp = dict(found["RRPO"])
    return {
        "WALCL": found["WALCL"],
        "WTREGEN": found["WTREGEN"],
        "RRPONTSYD": sorted((day, val / 1000.0) for day, val in rrp.items()),
    }


def _macro_liquidity_last_good():
    try:
        from cache.service import get_stale

        hit = get_stale(_MACRO_LIQ_LAST_GOOD_KEY)
    except Exception:
        hit = None
    if hit and isinstance(hit[0], dict) and hit[0].get("points"):
        return hit
    return None


def _fetch_macro_liquidity(cfg):
    """FRED first with a short budget; Fed H.4.1 package when FRED stalls; then last-good."""
    from macro_data.fred_csv import fetch_fred_csv

    series_ids = ("WALCL", "RRPONTSYD", "WTREGEN")
    fetched = {}
    deadline = time.monotonic() + 12.0
    for sid in series_ids:
        remaining = deadline - time.monotonic()
        if remaining <= 0.5:
            fetched[sid] = []
            continue
        try:
            fetched[sid] = sorted(
                fetch_fred_csv(sid, timeout=min(6.0, remaining), budget=remaining) or [],
                key=lambda row: row[0],
            )
        except Exception:
            fetched[sid] = []
    source = "FRED"
    if not all(fetched.get(sid) for sid in series_ids):
        try:
            h41 = _fetch_h41_net_liquidity_series()
        except Exception:
            h41 = {}
        if isinstance(h41, dict) and all(h41.get(sid) for sid in series_ids):
            fetched = h41
            source = "Federal Reserve H.4.1"
    payload = _assemble_fed_net_liquidity(cfg, fetched)
    if payload.get("points"):
        payload["source"] = source
        try:
            from cache.service import set as cache_set_any

            cache_set_any(_MACRO_LIQ_LAST_GOOD_KEY, payload, ttl=30 * 86400)
        except Exception:
            pass
        return payload
    last = _macro_liquidity_last_good()
    if last:
        data, age = last
        out = dict(data)
        out["stale"] = True
        out["fromCache"] = True
        out["status"] = "STALE LAST-GOOD"
        out["ageSec"] = round(float(age), 1)
        return out
    payload["error"] = "Net liquidity unavailable: FRED and Federal Reserve H.4.1 returned no data"
    payload["partial"] = True
    payload["stale"] = True
    return payload

def _fetch_macro_section(section):
    cfg = MACRO_SECTIONS.get(section)
    if not cfg:
        raise ValueError(f"Unknown Macro section: {section}")

    if section == "liquidity":
        return _fetch_fed_net_liquidity(cfg)

    symbols = list(dict.fromkeys(cfg["heroes"] + cfg["table"]))
    quotes = fetch_yahoo_quotes(symbols)

    heroes = []
    for sym in cfg["heroes"]:
        q = quotes.get(sym)
        if q:
            heroes.append(q)

    table = []
    for sym in cfg["table"]:
        q = quotes.get(sym)
        if q:
            table.append(q)

    chart = fetch_yahoo_chart(cfg["chart"])

    return {
        "section": section,
        "title": cfg["title"],
        "priceMode": cfg.get("priceMode", "price"),
        "heroes": heroes,
        "table": table,
        "chart": chart,
        "chartLabel": cfg.get("chartLabel", cfg["chart"]),
        "source": "Yahoo Finance via yfinance" if YFINANCE_AVAILABLE else "Yahoo Finance chart API",
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


MACRO_SECTION_CACHE_TTL = 3 * 24 * 3600  # 3 days — Yahoo quotes; refresh on request


def get_macro_payload(section, *, refresh=False):
    # v2 drops a pre-scale body that stored WTREGEN in millions for three days.
    key = "macro:liquidity:v2" if section == "liquidity" else f"macro:{section}"
    cached = _cget(key, MACRO_SECTION_CACHE_TTL, refresh=refresh)
    # An empty FRED assemble is a timeout, not a reading. Do not keep it for 3 days.
    if cached is not None and not (section == "liquidity" and not cached.get("points")):
        return cached
    data = _fetch_macro_section(section)
    if section == "liquidity" and not data.get("points"):
        return data
    _cset(key, data, MACRO_SECTION_CACHE_TTL)
    return data


NEWS_FEEDS = [
    ("Bitcoin Magazine", "https://bitcoinmagazine.com/.rss/full/"),
    ("Cointelegraph", "https://cointelegraph.com/rss/tag/bitcoin"),
    ("Decrypt", "https://decrypt.co/feed"),
    ("Bitcoin.com", "https://news.bitcoin.com/feed/"),
]

NEWS_CATEGORIES = {
    "all": {
        "title": "All Headlines",
        "keywords": [],
    },
    "market": {
        "title": "Market",
        "keywords": [
            "price", "trading", "rally", "crash", "surge", "drop", "bull", "bear",
            "volatility", "liquidation", "support", "resistance", "correction",
            "ath", "all-time", "record high", "record low", "market cap",
        ],
    },
    "regulation": {
        "title": "Regulation",
        "keywords": [
            "sec", "regulation", "regulatory", "law", "legal", "ban", "policy",
            "congress", "senate", "court", "lawsuit", "compliance", "cftc",
            "treasury", "legislation", "bill", "hearing",
        ],
    },
    "institutions": {
        "title": "Institutions",
        "keywords": [
            "etf", "institutional", "microstrategy", "strategy", "blackrock",
            "fidelity", "grayscale", "corporate", "fund", "wall street", "bank",
            "public company", "ibit", "custody", "adoption",
        ],
    },
    "mining": {
        "title": "Mining",
        "keywords": [
            "mining", "miner", "hashrate", "hash rate", "halving", "difficulty",
            "asic", "energy", "electricity", "mara", "riot", "core scientific",
            "proof of work", "pow", "block reward", "hash power",
        ],
    },
    "technology": {
        "title": "Technology",
        "keywords": [
            "protocol", "upgrade", "lightning", "taproot", "ordinals", "layer 2",
            "l2", "node", "core", "development", "wallet", "privacy", "soft fork",
            "hard fork", "script", "segwit",
        ],
    },
    "onchain": {
        "title": "On-Chain",
        "keywords": [
            "defi", "on-chain", "onchain", "whale", "exchange flow", "stablecoin",
            "bridge", "wrapped", "staking", "mempool", "utxo", "inscription",
            "runes", "l2", "lightning network", "blockchain", "transfer",
            "wallet", "exchange", "flows", "supply",
        ],
    },
    "x": {
        "title": "X",
        "keywords": [],
    },
}

X_AUTHORS = [
    {
        "handle": "saylor",
        "name": "Michael Saylor",
        "role": "MicroStrategy · BTC treasury",
        "btcFocused": True,
    },
    {
        "handle": "lopp",
        "name": "Jameson Lopp",
        "role": "Casa · Bitcoin security",
        "btcFocused": True,
    },
    {
        "handle": "nic_carter",
        "name": "Nic Carter",
        "role": "Castle Island · Bitcoin research",
        "btcFocused": True,
    },
    {
        "handle": "DocumentingBTC",
        "name": "Documenting Bitcoin",
        "role": "BTC history & culture",
        "btcFocused": True,
    },
    {
        "handle": "BitcoinMagazine",
        "name": "Bitcoin Magazine",
        "role": "Bitcoin media",
        "btcFocused": True,
    },
    {
        "handle": "BitcoinArchives",
        "name": "Bitcoin Archives",
        "role": "Historical BTC content",
        "btcFocused": True,
    },
    {
        "handle": "tier10k",
        "name": "Tier10K",
        "role": "Crypto market wire",
        "btcFocused": True,
    },
    {
        "handle": "ericbalchunas",
        "name": "Eric Balchunas",
        "role": "Bloomberg · BTC ETF analyst",
        "btcFocused": False,
    },
    {
        "handle": "JSeyff",
        "name": "James Seyff",
        "role": "Bloomberg · ETF research",
        "btcFocused": False,
    },
    {
        "handle": "APompliano",
        "name": "Anthony Pompliano",
        "role": "Investor · macro & BTC",
        "btcFocused": False,
    },
    {
        "handle": "CryptoHayes",
        "name": "Arthur Hayes",
        "role": "BitMEX co-founder · macro",
        "btcFocused": False,
    },
    {
        "handle": "lookonchain",
        "name": "Lookonchain",
        "role": "On-chain intelligence",
        "btcFocused": False,
    },
]


def _strip_html(text):
    if not text:
        return ""
    clean = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", clean).strip()


def _parse_rss_date(value):
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_rss_feed(xml_text, source):
    items = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return items

    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_raw = (
            item.findtext("pubDate")
            or item.findtext("{http://purl.org/dc/elements/1.1/}date")
            or ""
        ).strip()
        summary = _strip_html(item.findtext("description") or "")[:320]
        if not title or not link:
            continue
        published = _parse_rss_date(pub_raw)
        items.append({
            "title": title,
            "link": link,
            "source": source,
            "summary": summary,
            "publishedAt": published.isoformat() if published else None,
            "publishedTs": published.timestamp() if published else 0,
        })
    return items


BTC_NEWS_KEYWORDS = [
    "bitcoin", "btc", "satoshi", "sats", "lightning", "halving",
    "microstrategy", "saylor", "etf", "wbtc", "cbbtc",
]

BTC_SENTIMENT_BULLISH_PHRASES = [
    "all-time high", "record high", "new high", "etf inflow", "etf flows",
    "etf approval", "spot etf", "institutional demand", "whale accumulation",
    "good entry", "support holds", "buy signal", "rate cut",
]

BTC_SENTIMENT_BEARISH_PHRASES = [
    "sell-off", "sell off", "all-time low", "record low", "new low",
    "etf outflow", "etf outflows", "death cross", "lower low",
    "rate hike", "hawkish fed", "exchange hack", "rug pull",
]

BTC_SENTIMENT_BULLISH_WORDS = [
    "surge", "surges", "surged", "rally", "rallies", "rallied", "soar", "soars",
    "jump", "jumps", "jumped", "climb", "climbs", "rise", "rises", "rose",
    "gain", "gains", "gained", "bullish", "breakout", "inflow", "inflows",
    "accumulation", "accumulate", "adoption", "approved", "approval",
    "greenlight", "buying", "bought", "purchase", "purchased", "rebound",
    "recovery", "outperform", "demand", "optimistic", "upgrade", "partnership",
    "undervalued", "uptrend", "uptick", "milestone", "halving", "scarcity",
    "accumulating", "hodl", "hodling",
]

BTC_SENTIMENT_BEARISH_WORDS = [
    "drop", "drops", "dropped", "fall", "falls", "fell", "plunge", "plunges",
    "crash", "crashes", "dump", "dumps", "selloff", "decline", "declines",
    "bearish", "liquidation", "liquidations", "outflow", "outflows", "ban",
    "banned", "crackdown", "hack", "hacked", "exploit", "fraud", "scam", "fud",
    "warning", "warns", "lawsuit", "sued", "subpoena", "seized", "collapse",
    "bankrupt", "bankruptcy", "default", "underperform", "fear", "concern",
    "concerns", "selling", "sold", "rejection", "rejected", "denied", "denial",
    "delay", "delayed", "investigation", "probe", "fine", "penalty",
    "restriction", "restrictions", "downtrend", "capitulation", "fails",
    "failure", "overvalued", "bubble", "correction", "tumble", "tumbles",
    "slump", "slumps", "weakness", "weak", "risk-off",
]


def _classify_btc_sentiment(title, summary=""):
    blob = f"{title or ''} {summary or ''}".lower()
    bull_score = 0
    bear_score = 0

    for phrase in BTC_SENTIMENT_BULLISH_PHRASES:
        if phrase in blob:
            bull_score += 2

    for phrase in BTC_SENTIMENT_BEARISH_PHRASES:
        if phrase in blob:
            bear_score += 2

    for word in BTC_SENTIMENT_BULLISH_WORDS:
        if re.search(rf"\b{re.escape(word)}\b", blob):
            bull_score += 1

    for word in BTC_SENTIMENT_BEARISH_WORDS:
        if re.search(rf"\b{re.escape(word)}\b", blob):
            bear_score += 1

    if bull_score > bear_score:
        return "bullish"
    if bear_score > bull_score:
        return "bearish"
    return "neutral"


def _sentiment_summary(articles):
    counts = {"bullish": 0, "bearish": 0, "neutral": 0}
    for art in articles:
        label = art.get("sentiment") or "neutral"
        counts[label] = counts.get(label, 0) + 1
    return counts


def _is_bitcoin_article(article):
    blob = f"{article.get('title', '')} {article.get('summary', '')}".lower()
    return any(kw in blob for kw in BTC_NEWS_KEYWORDS)


def fetch_rss_xml(url):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": BROWSER_UA,
            "Accept": "application/rss+xml, application/xml, text/xml, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_x_rss_xml(url):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": X_RSS_USER_AGENT,
            "Accept": "application/rss+xml, application/xml, text/xml, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=X_RSS_TIMEOUT) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _normalize_mirror_url(link):
    if not link:
        return link
    normalized = link.replace("twitter.com", "x.com")
    for host in NITTER_MIRROR_HOSTS:
        normalized = normalized.replace(host, "x.com")
    if normalized.startswith("http://x.com"):
        normalized = "https://" + normalized[len("http://") :]
    return normalized


def _is_valid_tweet_link(link):
    if not link:
        return False
    normalized = _normalize_mirror_url(link)
    if normalized.rstrip("/").endswith("/rss"):
        return False
    return "/status/" in normalized


def _clean_tweet_text(title):
    text = (title or "").strip()
    text = re.sub(r"^RT by @\w+:\s*", "", text)
    return _strip_html(text)


def _parse_nitter_feed(xml_text, author):
    tweets = []
    cleaned = (xml_text or "").strip()
    if "<?xml" in cleaned:
        cleaned = cleaned[cleaned.find("<?xml") :]
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError:
        return tweets

    handle = author["handle"]
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = _normalize_mirror_url((item.findtext("link") or "").strip())
        pub_raw = (item.findtext("pubDate") or "").strip()
        summary = _strip_html(item.findtext("description") or "")[:280]
        text = _clean_tweet_text(title) or summary
        if not text or not link or not _is_valid_tweet_link(link):
            continue
        published = _parse_rss_date(pub_raw)
        is_rt = title.lower().startswith("rt by @")
        tweets.append({
            "title": text[:280],
            "link": link,
            "source": f"@{handle}",
            "authorName": author.get("name"),
            "authorRole": author.get("role"),
            "summary": summary if summary != text else "",
            "publishedAt": published.isoformat() if published else None,
            "publishedTs": published.timestamp() if published else 0,
            "category": "x",
            "isTweet": True,
            "isRetweet": is_rt,
        })
    return tweets


def _fetch_author_tweets(author, mirrors=None):
    for mirror in mirrors or NITTER_MIRRORS:
        url = f"{mirror.rstrip('/')}/{author['handle']}/rss"
        try:
            xml_text = fetch_x_rss_xml(url)
            tweets = _parse_nitter_feed(xml_text, author)
            if tweets:
                return tweets, mirror
        except Exception:
            continue
    return [], None


def _working_nitter_mirrors(verbose=False):
    """Probe RSS once and return mirrors that currently yield real tweet items."""
    probe_author = X_AUTHORS[0]
    working = []
    for mirror in NITTER_MIRRORS:
        url = f"{mirror.rstrip('/')}/{probe_author['handle']}/rss"
        try:
            xml_text = fetch_x_rss_xml(url)
            tweets = _parse_nitter_feed(xml_text, probe_author)
            if tweets:
                working.append(mirror)
                if verbose:
                    print(
                        f"X feed mirror OK: {mirror} "
                        f"({len(tweets)} tweets for @{probe_author['handle']})"
                    )
            elif verbose:
                print(f"X feed mirror empty/stub: {mirror}")
        except Exception as exc:
            if verbose:
                print(f"X feed mirror fail: {mirror} ({exc})")
    return working


def _fetch_x_tweets_live(verbose=False):
    seen = set()
    tweets = []
    mirror_used = None
    mirrors = _working_nitter_mirrors(verbose=verbose)
    if not mirrors:
        if verbose:
            print("X feed: no Nitter RSS mirror returned tweets.")
        return [], None

    for index, author in enumerate(X_AUTHORS):
        author_tweets, mirror = _fetch_author_tweets(author, mirrors)
        if mirror and not mirror_used:
            mirror_used = mirror
            if verbose:
                print(f"X feed: fetching authors via {mirror}")
        elif verbose and not author_tweets:
            print(f"X feed: no tweets for @{author['handle']}")
        for tweet in author_tweets:
            if not author.get("btcFocused") and not _is_bitcoin_article(tweet):
                continue
            link = tweet["link"]
            if link in seen:
                continue
            seen.add(link)
            tweets.append(tweet)
        if index < len(X_AUTHORS) - 1:
            time.sleep(0.25)

    tweets.sort(key=lambda t: t.get("publishedTs") or 0, reverse=True)
    mirror_host = urlparse(mirror_used).netloc if mirror_used else None
    return tweets, mirror_host


def _load_x_feed_cache():
    try:
        data = json.loads(X_FEED_CACHE_PATH.read_text(encoding="utf-8"))
        tweets = data.get("tweets") or []
        if tweets:
            return {
                "tweets": tweets,
                "fetchedAt": data.get("fetchedAt"),
                "source": data.get("source") or "cache",
            }
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        pass
    return None


def _format_cache_age(fetched_at_iso):
    if not fetched_at_iso:
        return None
    try:
        fetched = datetime.fromisoformat(fetched_at_iso.replace("Z", "+00:00"))
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=timezone.utc)
        age_seconds = max(0, int(time.time() - fetched.timestamp()))
    except (TypeError, ValueError, OverflowError):
        return None

    if age_seconds < 3600:
        minutes = max(1, age_seconds // 60)
        return f"{minutes}m ago"
    if age_seconds < 86400:
        hours = max(1, age_seconds // 3600)
        return f"{hours}h ago"
    days = max(1, age_seconds // 86400)
    return f"{days}d ago"


def _x_feed_bundle(tweets, feed_mode, mirror_source=None, cache_fetched_at=None):
    return {
        "tweets": tweets,
        "feedMode": feed_mode,
        "mirrorSource": mirror_source,
        "cacheFetchedAt": cache_fetched_at,
        "cacheAge": _format_cache_age(cache_fetched_at),
    }


def _fetch_all_x_tweets():
    key = "news:x-tweets"
    cached = _cget(key, CACHE_TTL)
    if cached is not None:
        return cached

    stale_cached = _cget(f"{key}:stale", X_FEED_STALE_TTL)
    tweets, mirror_host = _fetch_x_tweets_live()
    if tweets:
        bundle = _x_feed_bundle(
            tweets,
            "live",
            mirror_source=mirror_host,
        )
        _cset(key, bundle, CACHE_TTL)
        _cset(f"{key}:stale", bundle, X_FEED_STALE_TTL)
        return bundle

    if stale_cached is not None:
        return stale_cached

    disk_cache = _load_x_feed_cache()
    if disk_cache:
        bundle = _x_feed_bundle(
            disk_cache["tweets"],
            "cached",
            mirror_source=disk_cache.get("source"),
            cache_fetched_at=disk_cache.get("fetchedAt"),
        )
        _cset(key, bundle, CACHE_TTL)
        return bundle

    bundle = _x_feed_bundle([], "empty")
    _cset(key, bundle, CACHE_TTL)
    return bundle


def write_x_feed_cache(tweets, mirror_source=None):
    if not tweets:
        return False

    X_FEED_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": mirror_source or NITTER_MIRRORS[0].replace("https://", ""),
        "tweets": tweets,
    }
    X_FEED_CACHE_PATH.write_text(
        json.dumps(payload, indent=2, default=str),
        encoding="utf-8",
    )
    return True


def _build_x_commentary(articles, feed_meta=None):
    lines = []
    feed_meta = feed_meta or {}
    if not articles:
        return [
            "No Bitcoin-related posts available from tracked X accounts. "
            "The Nitter RSS mirror may be temporarily unavailable.",
        ]

    if feed_meta.get("feedMode") == "cached":
        cache_age = feed_meta.get("cacheAge") or "recently"
        lines.append(
            f"Showing cached X posts (last refreshed {cache_age}). "
            "Live Nitter mirrors are unavailable from this server.",
        )

    lines.append(
        f"X wire: {len(articles)} BTC-relevant posts from "
        f"{len(X_AUTHORS)} curated accounts with established reputations "
        "in Bitcoin, ETFs, and on-chain research.",
    )

    authors = {}
    for art in articles:
        authors[art.get("source")] = authors.get(art.get("source"), 0) + 1
    top = sorted(authors.items(), key=lambda x: x[1], reverse=True)[:4]
    if top:
        lines.append(
            "Most active: "
            + " · ".join(f"{src} ({n})" for src, n in top)
            + ".",
        )

    counts = _sentiment_summary(articles)
    lines.append(
        f"BTC price sentiment: {counts['bullish']} bullish · "
        f"{counts['bearish']} bearish · {counts['neutral']} neutral.",
    )

    lead = articles[0]
    lines.append(
        f"Latest from {lead.get('authorName')} ({lead.get('source')}): "
        f"\"{_strip_html(lead.get('title', ''))[:120]}\".",
    )
    lines.append(
        "Posts are sourced via public RSS mirrors and filtered for Bitcoin relevance. "
        "Click through to read the full thread on X.",
    )
    return lines


def _fetch_x_section():
    cfg = NEWS_CATEGORIES["x"]
    feed_bundle = _fetch_all_x_tweets()
    all_tweets = feed_bundle.get("tweets") or []
    feed_mode = feed_bundle.get("feedMode") or "empty"
    articles = []
    for tweet in all_tweets[:25]:
        articles.append({
            "title": tweet.get("title"),
            "link": tweet.get("link"),
            "source": tweet.get("source"),
            "authorName": tweet.get("authorName"),
            "authorRole": tweet.get("authorRole"),
            "summary": tweet.get("summary"),
            "publishedAt": tweet.get("publishedAt"),
            "category": "x",
            "isTweet": True,
            "isRetweet": tweet.get("isRetweet"),
            "sentiment": _classify_btc_sentiment(
                tweet.get("title"), tweet.get("summary")
            ),
        })

    authors = {}
    for art in articles:
        authors[art.get("source")] = authors.get(art.get("source"), 0) + 1
    top_author = max(authors.items(), key=lambda x: x[1])[0] if authors else "—"

    heroes = [
        {"name": "Posts", "value": len(articles), "sub": "BTC-filtered"},
        {"name": "Authors", "value": len(X_AUTHORS), "sub": "Curated voices"},
        {"name": "Top Voice", "value": top_author, "sub": f"{authors.get(top_author, 0)} posts"},
    ]
    if articles:
        heroes.append({
            "name": articles[0].get("authorName") or "Latest",
            "value": articles[0].get("source"),
            "sub": _strip_html(articles[0].get("title", ""))[:72],
        })

    if feed_mode == "cached":
        source = "X cached snapshot · curated BTC accounts"
    elif feed_mode == "live":
        mirror = feed_bundle.get("mirrorSource") or "Nitter RSS"
        source = f"X via {mirror} · curated BTC accounts"
    else:
        source = "X via Nitter RSS · curated BTC accounts"

    return {
        "section": "x",
        "title": cfg["title"],
        "heroes": heroes[:4],
        "articles": articles,
        "commentary": _build_x_commentary(articles, feed_bundle),
        "authors": [
            {"handle": a["handle"], "name": a["name"], "role": a["role"]}
            for a in X_AUTHORS
        ],
        "feeds": [f"@{a['handle']}" for a in X_AUTHORS],
        "source": source,
        "feedMode": feed_mode,
        "cacheAge": feed_bundle.get("cacheAge"),
        "cacheFetchedAt": feed_bundle.get("cacheFetchedAt"),
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def _classify_news_article(article):
    blob = f"{article.get('title', '')} {article.get('summary', '')}".lower()
    best_cat = "market"
    best_score = 0
    for cat, cfg in NEWS_CATEGORIES.items():
        if cat in {"all", "x"}:
            continue
        score = sum(1 for kw in cfg["keywords"] if kw in blob)
        if score > best_score:
            best_score = score
            best_cat = cat
    return best_cat


def _fetch_one_news_feed(source, url):
    xml_text = fetch_html(url, timeout=6)
    return source, _parse_rss_feed(xml_text, source)


def _fetch_all_news_articles():
    key = "news:all-articles"
    cached = _cget(key, CACHE_TTL)
    if cached is not None:
        return cached

    seen = set()
    articles = []
    errors = []
    pool = ThreadPoolExecutor(max_workers=4)
    futs = {pool.submit(_fetch_one_news_feed, source, url): source for source, url in NEWS_FEEDS}
    try:
        for fut in as_completed(futs, timeout=8):
            source = futs[fut]
            try:
                _source, items = fut.result()
            except Exception as exc:
                errors.append(f"{source}: {exc}")
                continue
            for item in items:
                if not _is_bitcoin_article(item):
                    continue
                link = item["link"]
                if link in seen:
                    continue
                seen.add(link)
                item["category"] = _classify_news_article(item)
                articles.append(item)
    except FutTimeout:
        for fut, source in futs.items():
            if not fut.done():
                errors.append(f"{source}: timeout")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    articles.sort(key=lambda a: a.get("publishedTs") or 0, reverse=True)
    if articles:
        _cset(key, articles, CACHE_TTL)
    elif errors:
        return []
    return articles


def _build_news_commentary(section, articles, cfg):
    lines = []
    if not articles:
        return ["No headlines available for this category."]

    lead = articles[0]
    lines.append(
        f"{cfg['title']}: {len(articles)} Bitcoin-related stories in the feed. "
        f"Latest from {lead.get('source')}: \"{lead.get('title')}\".",
    )

    sources = {}
    for art in articles:
        sources[art.get("source")] = sources.get(art.get("source"), 0) + 1
    top_sources = sorted(sources.items(), key=lambda x: x[1], reverse=True)[:3]
    if top_sources:
        lines.append(
            "Top sources: "
            + " · ".join(f"{name} ({count})" for name, count in top_sources)
            + ".",
        )

    counts = _sentiment_summary(articles)
    lines.append(
        f"BTC price sentiment: {counts['bullish']} bullish · "
        f"{counts['bearish']} bearish · {counts['neutral']} neutral.",
    )

    if section == "regulation":
        lines.append(
            "Regulatory headlines often move BTC risk premia — watch for SEC, "
            "CFTC, and congressional actions affecting custody and spot products.",
        )
    elif section == "institutions":
        lines.append(
            "Institutional flow narratives (ETFs, treasury companies) correlate "
            "with medium-term BTC demand and exchange supply dynamics.",
        )
    elif section == "mining":
        lines.append(
            "Mining news affects hash rate, security budget, and energy policy "
            "debates — relevant for long-horizon supply and network health.",
        )
    elif section == "onchain":
        lines.append(
            "On-chain and DeFi headlines flag whale activity, bridge flows, and "
            "infrastructure shifts that can front-run spot moves.",
        )
    elif section == "market":
        lines.append(
            "Market wires focus on price action, liquidations, and positioning — "
            "useful for near-term volatility and sentiment context.",
        )
    elif section == "technology":
        lines.append(
            "Protocol and wallet upgrades shape Bitcoin's utility layer — "
            "Lightning, ordinals, and core releases affect the L1/L2 stack.",
        )

    return lines


def _fetch_news_section(section):
    cfg = NEWS_CATEGORIES.get(section)
    if not cfg:
        raise ValueError(f"Unknown News section: {section}")

    if section == "x":
        return _fetch_x_section()

    all_articles = _fetch_all_news_articles()
    if section == "all":
        filtered = all_articles
    else:
        filtered = [a for a in all_articles if a.get("category") == section]

    articles = []
    for art in filtered[:25]:
        articles.append({
            "title": art.get("title"),
            "link": art.get("link"),
            "source": art.get("source"),
            "summary": art.get("summary"),
            "publishedAt": art.get("publishedAt"),
            "category": art.get("category"),
            "sentiment": _classify_btc_sentiment(
                art.get("title"), art.get("summary")
            ),
        })

    sources = {}
    for art in articles:
        sources[art.get("source")] = sources.get(art.get("source"), 0) + 1
    top_source = max(sources.items(), key=lambda x: x[1])[0] if sources else "—"

    heroes = [
        {
            "name": "Stories",
            "value": len(articles),
            "sub": cfg["title"],
        },
        {
            "name": "Top Source",
            "value": top_source,
            "sub": f"{sources.get(top_source, 0)} in feed" if sources else "",
        },
    ]
    if articles:
        heroes.append({
            "name": "Latest",
            "value": articles[0].get("source"),
            "sub": _strip_html(articles[0].get("title", ""))[:72],
        })
    if len(articles) >= 2:
        heroes.append({
            "name": "Prior",
            "value": articles[1].get("source"),
            "sub": _strip_html(articles[1].get("title", ""))[:72],
        })

    return {
        "section": section,
        "title": cfg["title"],
        "heroes": heroes[:4],
        "articles": articles,
        "commentary": _build_news_commentary(section, articles, cfg),
        "feeds": [name for name, _ in NEWS_FEEDS],
        "source": "RSS · Bitcoin Magazine · Cointelegraph · Decrypt · Bitcoin.com",
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def get_news_payload(section, *, refresh=False):
    key = f"news:{section}"
    cached = _cget(key, CACHE_TTL, refresh=refresh)
    if cached is not None:
        return cached
    data = _fetch_news_section(section)
    _cset(key, data, CACHE_TTL)
    return data


FEAR_GREED_API = "https://api.alternative.me/fng/"
FEAR_GREED_CACHE_TTL = 14_400  # 4 hours — index updates daily

FEAR_GREED_ZONES = [
    {"max": 24, "label": "Extreme Fear", "color": "#ea3943"},
    {"max": 44, "label": "Fear", "color": "#ea8c00"},
    {"max": 55, "label": "Neutral", "color": "#f3d42f"},
    {"max": 75, "label": "Greed", "color": "#93d900"},
    {"max": 100, "label": "Extreme Greed", "color": "#16c784"},
]


def _fear_greed_zone(value: int) -> dict:
    for zone in FEAR_GREED_ZONES:
        if value <= zone["max"]:
            return zone
    return FEAR_GREED_ZONES[-1]


def _fetch_fear_greed_index(*, limit: int = 0) -> dict:
    url = f"{FEAR_GREED_API}?limit={limit}"
    raw = fetch_json(url, timeout=45)
    rows = raw.get("data") or []
    if not rows and int(limit or 0) == 0:
        raw = fetch_json(f"{FEAR_GREED_API}?limit=1", timeout=45)
        rows = raw.get("data") or []
    points = []
    for row in rows:
        try:
            val = int(row.get("value"))
            ts = int(row.get("timestamp"))
        except (TypeError, ValueError):
            continue
        points.append(
            {
                "timestamp": ts,
                "date": time.strftime("%Y-%m-%d", time.gmtime(ts)),
                "value": val,
                "classification": row.get("value_classification") or _fear_greed_zone(val)["label"],
            }
        )
    latest = points[0] if points else None
    if latest:
        zone = _fear_greed_zone(latest["value"])
        latest = {**latest, "zone": zone["label"], "color": zone["color"]}
    chronological = list(reversed(points))
    return {
        "latest": latest,
        "series": chronological,
        "zones": FEAR_GREED_ZONES,
        "source": "Alternative.me · Crypto Fear & Greed Index",
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def get_fear_greed_payload(*, refresh: bool = False) -> dict:
    key = "misc:fear-greed"
    cached = _cget(key, FEAR_GREED_CACHE_TTL, refresh=refresh)
    if cached is not None:
        return cached
    data = _fetch_fear_greed_index(limit=0)
    _cset(key, data, FEAR_GREED_CACHE_TTL)
    return data


def fetch_json(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _fetch_json_browser(url, timeout=8):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": BROWSER_UA,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


EXCHANGES_CATEGORIES = {
    "overview": {"title": "Overview"},
    "spot": {"title": "Spot"},
    "perp": {"title": "Perp"},
    "volume": {"title": "Volume"},
}


def _ex_float(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _ex_pct_change(price, open_price):
    if price is None or open_price in (None, 0):
        return None
    return (price - open_price) / open_price * 100


def _open_about_24h_ago(points):
    """Open of the hourly bar 24 bars back, counting the in-progress hour.

    The latest bar has just opened, so that open is 23 hours before the latest
    timestamp. That is the rolling 24h open the other venues publish.
    """
    rows = []
    for ts, op in points:
        ts_f = _ex_float(ts)
        op_f = _ex_float(op)
        if ts_f is None or op_f is None or op_f <= 0:
            continue
        rows.append((ts_f, op_f))
    if not rows:
        return None
    rows.sort()
    target = rows[-1][0] - 23 * 3600
    chosen = None
    for ts, op in rows:
        if ts <= target + 90:
            chosen = op
        else:
            break
    return chosen if chosen is not None else rows[0][1]


def _binance_spot_row(data):
    price = _ex_float(data.get("lastPrice"))
    open_p = _ex_float(data.get("openPrice"))
    if price is None:
        return None
    return {
        "exchange": "Binance",
        "pair": "BTC/USDT",
        "type": "spot",
        "price": price,
        "changePct": _ex_float(data.get("priceChangePercent")) or _ex_pct_change(price, open_p),
        "volume": _ex_float(data.get("quoteVolume")),
        "bid": _ex_float(data.get("bidPrice")),
        "ask": _ex_float(data.get("askPrice")),
        "high": _ex_float(data.get("highPrice")),
        "low": _ex_float(data.get("lowPrice")),
    }


def _fetch_binance_spot():
    urls = (
        "https://data-api.binance.vision/api/v3/ticker/24hr?symbol=BTCUSDT",
        "https://api.binance.us/api/v3/ticker/24hr?symbol=BTCUSDT",
        "https://api.binance.com/api/v3/ticker/24hr?symbol=BTCUSDT",
    )
    last_exc = None
    for url in urls:
        try:
            row = _binance_spot_row(_fetch_json_browser(url, timeout=8))
            if row:
                return row
        except Exception as exc:
            last_exc = exc
    raise RuntimeError(f"binance spot unavailable: {last_exc}")


def _fetch_binance_perp():
    # data-api.binance.vision has no /fapi routes (HTTP 404) and burns the venue budget.
    host = "https://fapi.binance.com"
    try:
        prem = _fetch_json_browser(f"{host}/fapi/v1/premiumIndex?symbol=BTCUSDT", timeout=8)
        ticker = _fetch_json_browser(f"{host}/fapi/v1/ticker/24hr?symbol=BTCUSDT", timeout=8)
    except Exception as exc:
        raise RuntimeError(f"binance perp unavailable: {exc}") from exc
    if not prem or not ticker:
        raise RuntimeError("binance perp unavailable: empty body")
    mark = _ex_float(prem.get("markPrice"))
    index = _ex_float(prem.get("indexPrice"))
    price = mark or _ex_float(ticker.get("lastPrice"))
    open_p = _ex_float(ticker.get("openPrice"))
    basis = (mark - index) if mark is not None and index is not None else None
    basis_pct = (basis / index * 100) if basis is not None and index else None
    return {
        "exchange": "Binance",
        "pair": "BTC/USDT Perp",
        "type": "perp",
        "price": price,
        "mark": mark,
        "index": index,
        "basisPct": basis_pct,
        "changePct": _ex_float(ticker.get("priceChangePercent")) or _ex_pct_change(price, open_p),
        "volume": _ex_float(ticker.get("quoteVolume")),
        "fundingRate": _ex_float(prem.get("lastFundingRate")),
        "nextFundingTime": prem.get("nextFundingTime"),
    }


def _fetch_coinbase_spot():
    ticker = fetch_json(
        "https://api.exchange.coinbase.com/products/BTC-USD/ticker"
    )
    stats = fetch_json(
        "https://api.exchange.coinbase.com/products/BTC-USD/stats"
    )
    price = _ex_float(ticker.get("price"))
    open_p = _ex_float(stats.get("open"))
    vol = _ex_float(stats.get("volume"))
    return {
        "exchange": "Coinbase",
        "pair": "BTC/USD",
        "type": "spot",
        "price": price,
        "changePct": _ex_pct_change(price, open_p),
        "volume": vol * price if vol and price else None,
        "bid": _ex_float(ticker.get("bid")),
        "ask": _ex_float(ticker.get("ask")),
        "high": _ex_float(stats.get("high")),
        "low": _ex_float(stats.get("low")),
    }


def _fetch_kraken_spot():
    data = fetch_json(
        "https://api.kraken.com/0/public/Ticker?pair=XBTUSD"
    )
    result = data.get("result") or {}
    if not result:
        return None
    key = next(iter(result))
    t = result[key]
    price = _ex_float(t.get("c", [None])[0])
    open_p = _ex_float(t.get("o"))
    high = _ex_float(t.get("h", [None])[0])
    low = _ex_float(t.get("l", [None])[0])
    vol = _ex_float(t.get("v", [None, None])[1])
    return {
        "exchange": "Kraken",
        "pair": "BTC/USD",
        "type": "spot",
        "price": price,
        "changePct": _ex_pct_change(price, open_p),
        "volume": vol * price if vol and price else None,
        "bid": _ex_float(t.get("b", [None])[0]),
        "ask": _ex_float(t.get("a", [None])[0]),
        "high": high,
        "low": low,
    }


def _fetch_okx_spot():
    data = fetch_json(
        "https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT"
    )
    rows = data.get("data") or []
    if not rows:
        return None
    t = rows[0]
    price = _ex_float(t.get("last"))
    open_p = _ex_float(t.get("open24h"))
    return {
        "exchange": "OKX",
        "pair": "BTC/USDT",
        "type": "spot",
        "price": price,
        "changePct": _ex_pct_change(price, open_p),
        "volume": _ex_float(t.get("volCcy24h")),
        "bid": _ex_float(t.get("bidPx")),
        "ask": _ex_float(t.get("askPx")),
        "high": _ex_float(t.get("high24h")),
        "low": _ex_float(t.get("low24h")),
    }


def _okx_swap_quote_volume(ticker):
    """OKX USDT-swap volCcy24h is BTC. Quote USD is that size times last."""
    vol_ccy = _ex_float(ticker.get("volCcy24h"))
    last_px = _ex_float(ticker.get("last"))
    contracts = _ex_float(ticker.get("vol24h"))
    quote = None
    if vol_ccy and last_px:
        scaled = vol_ccy * last_px
        quote = scaled if scaled >= 1_000_000 else (vol_ccy if vol_ccy >= 1_000_000 else scaled)
    if (quote is None or quote < 1_000_000) and contracts and last_px:
        # BTC-USDT-SWAP contract size is 0.01 BTC.
        quote = contracts * 0.01 * last_px
    return quote


def _fetch_okx_perp():
    ticker_data = fetch_json(
        "https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT-SWAP"
    )
    fund_data = fetch_json(
        "https://www.okx.com/api/v5/public/funding-rate?instId=BTC-USDT-SWAP"
    )
    mark_data = fetch_json(
        "https://www.okx.com/api/v5/public/mark-price?instId=BTC-USDT-SWAP"
    )
    index_data = fetch_json(
        "https://www.okx.com/api/v5/market/index-tickers?instId=BTC-USDT"
    )
    rows = ticker_data.get("data") or []
    if not rows:
        return None
    t = rows[0]
    mark_rows = mark_data.get("data") or []
    index_rows = index_data.get("data") or []
    mark = _ex_float(mark_rows[0].get("markPx")) if mark_rows else None
    index = _ex_float(index_rows[0].get("idxPx")) if index_rows else None
    price = mark or _ex_float(t.get("last"))
    open_p = _ex_float(t.get("open24h"))
    basis_pct = None
    if price is not None and index:
        basis_pct = (price - index) / index * 100
    funding = None
    fund_rows = fund_data.get("data") or []
    if fund_rows:
        funding = _ex_float(fund_rows[0].get("fundingRate"))
    return {
        "exchange": "OKX",
        "pair": "BTC/USDT Swap",
        "type": "perp",
        "price": price,
        "index": index,
        "basisPct": basis_pct,
        "changePct": _ex_pct_change(price, open_p),
        "volume": _okx_swap_quote_volume(t),
        "fundingRate": funding,
    }


def _bybit_ticker_row(category):
    """Bybit first, then the bytick mirror. Do not invent a price if both fail."""
    hosts = ("https://api.bybit.com", "https://api.bytick.com")
    last_exc = None
    for host in hosts:
        try:
            data = _fetch_json_browser(
                f"{host}/v5/market/tickers?category={category}&symbol=BTCUSDT",
                timeout=8,
            )
            rows = (data.get("result") or {}).get("list") or []
            if rows:
                return rows[0]
        except Exception as exc:
            last_exc = exc
    raise RuntimeError(f"bybit {category} unavailable: {last_exc}")


def _fetch_bybit_spot():
    t = _bybit_ticker_row("spot")
    price = _ex_float(t.get("lastPrice"))
    open_p = _ex_float(t.get("prevPrice24h"))
    return {
        "exchange": "Bybit",
        "pair": "BTC/USDT",
        "type": "spot",
        "price": price,
        "changePct": _ex_pct_change(price, open_p),
        "volume": _ex_float(t.get("turnover24h")),
        "bid": _ex_float(t.get("bid1Price")),
        "ask": _ex_float(t.get("ask1Price")),
        "high": _ex_float(t.get("highPrice24h")),
        "low": _ex_float(t.get("lowPrice24h")),
    }


def _fetch_bybit_perp():
    t = _bybit_ticker_row("linear")
    price = _ex_float(t.get("markPrice")) or _ex_float(t.get("lastPrice"))
    index = _ex_float(t.get("indexPrice"))
    open_p = _ex_float(t.get("prevPrice24h"))
    basis_pct = None
    if price is not None and index:
        basis_pct = (price - index) / index * 100
    return {
        "exchange": "Bybit",
        "pair": "BTC/USDT Perp",
        "type": "perp",
        "price": price,
        "index": index,
        "basisPct": basis_pct,
        "changePct": _ex_pct_change(price, open_p),
        "volume": _ex_float(t.get("turnover24h")),
        "fundingRate": _ex_float(t.get("fundingRate")),
    }


def _fetch_bitfinex_spot():
    data = fetch_json("https://api-pub.bitfinex.com/v2/ticker/tBTCUSD")
    if not isinstance(data, list) or len(data) < 10:
        return None
    price = _ex_float(data[6])
    open_p = price - _ex_float(data[4]) if price is not None else None
    vol_btc = _ex_float(data[7])
    return {
        "exchange": "Bitfinex",
        "pair": "BTC/USD",
        "type": "spot",
        "price": price,
        "changePct": _ex_float(data[5]) * 100 if data[5] is not None else _ex_pct_change(price, open_p),
        "volume": vol_btc * price if vol_btc and price else None,
        "bid": _ex_float(data[0]),
        "ask": _ex_float(data[2]),
        "high": _ex_float(data[8]),
        "low": _ex_float(data[9]),
    }


def _fetch_kucoin_spot():
    data = fetch_json("https://api.kucoin.com/api/v1/market/stats?symbol=BTC-USDT")
    row = data.get("data") or {}
    price = _ex_float(row.get("last"))
    change = _ex_float(row.get("changeRate"))
    return {
        "exchange": "KuCoin",
        "pair": "BTC/USDT",
        "type": "spot",
        "price": price,
        "changePct": change * 100 if change is not None else None,
        "volume": _ex_float(row.get("volValue")),
        "bid": _ex_float(row.get("buy")),
        "ask": _ex_float(row.get("sell")),
        "high": _ex_float(row.get("high")),
        "low": _ex_float(row.get("low")),
    }


def _fetch_htx_spot():
    data = fetch_json("https://api.huobi.pro/market/detail/merged?symbol=btcusdt")
    tick = data.get("tick") or {}
    price = _ex_float(tick.get("close"))
    open_p = _ex_float(tick.get("open"))
    bid = tick.get("bid")
    ask = tick.get("ask")
    return {
        "exchange": "HTX",
        "pair": "BTC/USDT",
        "type": "spot",
        "price": price,
        "changePct": _ex_pct_change(price, open_p),
        "volume": _ex_float(tick.get("vol")),
        "bid": _ex_float(bid[0] if isinstance(bid, list) else bid),
        "ask": _ex_float(ask[0] if isinstance(ask, list) else ask),
        "high": _ex_float(tick.get("high")),
        "low": _ex_float(tick.get("low")),
    }


def _fetch_gemini_spot():
    pub = fetch_json("https://api.gemini.com/v1/pubticker/btcusd")
    price = _ex_float(pub.get("last"))
    open_p = None
    high = None
    low = None

    try:
        ticker = fetch_json("https://api.gemini.com/v2/ticker/btcusd")
        price = _ex_float(ticker.get("close")) or price
        open_p = _ex_float(ticker.get("open"))
        high = _ex_float(ticker.get("high"))
        low = _ex_float(ticker.get("low"))
    except Exception:
        pass

    if open_p is None or high is None or low is None:
        try:
            candles = fetch_json("https://api.gemini.com/v2/candles/btcusd/1day")
            if candles:
                day = candles[0]
                if open_p is None:
                    open_p = _ex_float(day[1])
                if high is None:
                    high = _ex_float(day[2])
                if low is None:
                    low = _ex_float(day[3])
                if price is None:
                    price = _ex_float(day[4])
        except Exception:
            pass

    vol = pub.get("volume") or {}
    quote_vol = _ex_float(vol.get("USD"))
    if quote_vol is None:
        vol_btc = _ex_float(vol.get("BTC"))
        if vol_btc and price:
            quote_vol = vol_btc * price

    return {
        "exchange": "Gemini",
        "pair": "BTC/USD",
        "type": "spot",
        "price": price,
        "changePct": _ex_pct_change(price, open_p),
        "volume": quote_vol,
        "bid": _ex_float(pub.get("bid")),
        "ask": _ex_float(pub.get("ask")),
        "high": high,
        "low": low,
    }


def _fetch_bitstamp_spot():
    data = fetch_json("https://www.bitstamp.net/api/v2/ticker/btcusd/")
    price = _ex_float(data.get("last"))
    open_p = _ex_float(data.get("open"))
    vol_btc = _ex_float(data.get("volume"))
    return {
        "exchange": "Bitstamp",
        "pair": "BTC/USD",
        "type": "spot",
        "price": price,
        "changePct": _ex_pct_change(price, open_p),
        "volume": vol_btc * price if vol_btc and price else None,
        "bid": _ex_float(data.get("bid")),
        "ask": _ex_float(data.get("ask")),
        "high": _ex_float(data.get("high")),
        "low": _ex_float(data.get("low")),
    }


def _fetch_bitget_spot():
    data = fetch_json(
        "https://api.bitget.com/api/v2/spot/market/tickers?symbol=BTCUSDT"
    )
    rows = data.get("data") or []
    if not rows:
        return None
    t = rows[0]
    price = _ex_float(t.get("lastPr"))
    open_p = _ex_float(t.get("open"))
    change = _ex_float(t.get("change24h"))
    return {
        "exchange": "Bitget",
        "pair": "BTC/USDT",
        "type": "spot",
        "price": price,
        "changePct": change * 100 if change is not None else _ex_pct_change(price, open_p),
        "volume": _ex_float(t.get("quoteVolume")),
        "bid": _ex_float(t.get("bidPr")),
        "ask": _ex_float(t.get("askPr")),
        "high": _ex_float(t.get("high24h")),
        "low": _ex_float(t.get("low24h")),
    }


def _fetch_mexc_spot():
    data = fetch_json("https://api.mexc.com/api/v3/ticker/24hr?symbol=BTCUSDT")
    price = _ex_float(data.get("lastPrice"))
    open_p = _ex_float(data.get("openPrice")) or _ex_float(data.get("prevClosePrice"))
    return {
        "exchange": "MEXC",
        "pair": "BTC/USDT",
        "type": "spot",
        "price": price,
        "changePct": _ex_pct_change(price, open_p),
        "volume": _ex_float(data.get("quoteVolume")),
        "bid": _ex_float(data.get("bidPrice")),
        "ask": _ex_float(data.get("askPrice")),
        "high": _ex_float(data.get("highPrice")),
        "low": _ex_float(data.get("lowPrice")),
    }


def _fetch_cryptocom_spot():
    data = fetch_json(
        "https://api.crypto.com/exchange/v1/public/get-tickers?instrument_name=BTC_USDT"
    )
    rows = (data.get("result") or {}).get("data") or []
    if not rows:
        return None
    t = rows[0]
    price = _ex_float(t.get("a"))
    change = _ex_float(t.get("c"))
    return {
        "exchange": "Crypto.com",
        "pair": "BTC/USDT",
        "type": "spot",
        "price": price,
        "changePct": change * 100 if change is not None else None,
        "volume": _ex_float(t.get("vv")),
        "bid": _ex_float(t.get("b")),
        "ask": _ex_float(t.get("k")),
        "high": _ex_float(t.get("h")),
        "low": _ex_float(t.get("l")),
    }


def _fetch_gate_spot():
    data = fetch_json(
        "https://api.gateio.ws/api/v4/spot/tickers?currency_pair=BTC_USDT"
    )
    if isinstance(data, list):
        rows = data
    else:
        rows = [data] if data else []
    if not rows:
        return None
    t = rows[0]
    price = _ex_float(t.get("last"))
    change = _ex_float(t.get("change_percentage"))
    return {
        "exchange": "Gate.io",
        "pair": "BTC/USDT",
        "type": "spot",
        "price": price,
        "changePct": change,
        "volume": _ex_float(t.get("quote_volume")),
        "bid": _ex_float(t.get("highest_bid")),
        "ask": _ex_float(t.get("lowest_ask")),
        "high": _ex_float(t.get("high_24h")),
        "low": _ex_float(t.get("low_24h")),
    }


def _fetch_kucoin_perp():
    contract = fetch_json(
        "https://api-futures.kucoin.com/api/v1/contracts/XBTUSDTM"
    )
    c = contract.get("data") or {}
    price = _ex_float(c.get("markPrice")) or _ex_float(c.get("lastTradePrice"))
    index = _ex_float(c.get("indexPrice"))
    change = _ex_float(c.get("priceChgPct"))
    funding = _ex_float(c.get("fundingFeeRate"))
    basis_pct = None
    if price is not None and index:
        basis_pct = (price - index) / index * 100
    return {
        "exchange": "KuCoin",
        "pair": "BTC/USDT Perp",
        "type": "perp",
        "price": price,
        "index": index,
        "basisPct": basis_pct,
        "changePct": change * 100 if change is not None else None,
        "volume": _ex_float(c.get("turnoverOf24h")),
        "fundingRate": funding,
    }


def _fetch_htx_perp():
    data = fetch_json(
        "https://api.hbdm.com/linear-swap-ex/market/detail/batch_merged?contract_code=BTC-USDT"
    )
    funding_data = fetch_json(
        "https://api.hbdm.com/linear-swap-api/v1/swap_funding_rate?contract_code=BTC-USDT"
    )
    index_data = fetch_json(
        "https://api.hbdm.com/linear-swap-api/v1/swap_index?contract_code=BTC-USDT"
    )
    ticks = data.get("ticks") or []
    if not ticks:
        return None
    t = ticks[0]
    price = _ex_float(t.get("close"))
    open_p = _ex_float(t.get("open"))
    index_rows = index_data.get("data") or []
    index = _ex_float(index_rows[0].get("index_price")) if index_rows else None
    basis_pct = None
    if price is not None and index:
        basis_pct = (price - index) / index * 100
    funding = _ex_float((funding_data.get("data") or {}).get("funding_rate"))
    change = _ex_pct_change(price, open_p)
    try:
        kline = fetch_json(
            "https://api.hbdm.com/linear-swap-ex/market/history/kline?contract_code=BTC-USDT&period=60min&size=30",
            timeout=8,
        )
        rows = kline.get("data") or []
        open_24h = _open_about_24h_ago((row.get("id"), row.get("open")) for row in rows if isinstance(row, dict))
        rolled = _ex_pct_change(price, open_24h)
        if rolled is not None:
            change = rolled
    except Exception:
        pass
    return {
        "exchange": "HTX",
        "pair": "BTC/USDT Perp",
        "type": "perp",
        "price": price,
        "index": index,
        "basisPct": basis_pct,
        "changePct": change,
        "volume": _ex_float(t.get("trade_turnover")),
        "fundingRate": funding,
    }


def _fetch_bitget_perp():
    data = fetch_json(
        "https://api.bitget.com/api/v2/mix/market/ticker?symbol=BTCUSDT&productType=USDT-FUTURES"
    )
    rows = data.get("data") or []
    if not rows:
        return None
    t = rows[0]
    price = _ex_float(t.get("markPrice")) or _ex_float(t.get("lastPr"))
    index = _ex_float(t.get("indexPrice"))
    open_p = _ex_float(t.get("open24h"))
    change = _ex_float(t.get("change24h"))
    basis_pct = None
    if price is not None and index:
        basis_pct = (price - index) / index * 100
    return {
        "exchange": "Bitget",
        "pair": "BTC/USDT Perp",
        "type": "perp",
        "price": price,
        "index": index,
        "basisPct": basis_pct,
        "changePct": change * 100 if change is not None else _ex_pct_change(price, open_p),
        "volume": _ex_float(t.get("quoteVolume")),
        "fundingRate": _ex_float(t.get("fundingRate")),
    }


def _fetch_deribit_perp():
    data = fetch_json(
        "https://www.deribit.com/api/v2/public/ticker?instrument_name=BTC-PERPETUAL"
    )
    result = data.get("result") or {}
    stats = result.get("stats") or {}
    price = _ex_float(result.get("mark_price")) or _ex_float(result.get("last_price"))
    index = _ex_float(result.get("index_price"))
    basis_pct = None
    if price is not None and index:
        basis_pct = (price - index) / index * 100
    funding = _ex_float(result.get("current_funding"))
    if funding is None:
        funding = _ex_float(result.get("funding_8h"))
    return {
        "exchange": "Deribit",
        "pair": "BTC Perp",
        "type": "perp",
        "price": price,
        "index": index,
        "basisPct": basis_pct,
        "changePct": _ex_float(stats.get("price_change")),
        "volume": _ex_float(stats.get("volume_usd")),
        "fundingRate": funding,
    }


def _fetch_mexc_perp():
    data = fetch_json("https://contract.mexc.com/api/v1/contract/ticker?symbol=BTC_USDT")
    row = data.get("data") or {}
    if not row:
        return None
    price = _ex_float(row.get("fairPrice")) or _ex_float(row.get("lastPrice"))
    index = _ex_float(row.get("indexPrice"))
    basis_pct = None
    if price is not None and index:
        basis_pct = (price - index) / index * 100
    change = _ex_float(row.get("riseFallRate"))
    change_pct = change * 100 if change is not None else None
    try:
        kline = fetch_json(
            "https://contract.mexc.com/api/v1/contract/kline/BTC_USDT?interval=Min60",
            timeout=8,
        )
        payload = kline.get("data") or {}
        opens = payload.get("open") if isinstance(payload, dict) else None
        times = payload.get("time") if isinstance(payload, dict) else None
        if isinstance(opens, list) and isinstance(times, list) and opens and times:
            open_24h = _open_about_24h_ago(zip(times, opens))
            rolled = _ex_pct_change(price, open_24h)
            if rolled is not None:
                change_pct = rolled
    except Exception:
        pass
    return {
        "exchange": "MEXC",
        "pair": "BTC/USDT Perp",
        "type": "perp",
        "price": price,
        "index": index,
        "basisPct": basis_pct,
        "changePct": change_pct,
        "volume": _ex_float(row.get("amount24")),
        "fundingRate": _ex_float(row.get("fundingRate")),
    }


def _fetch_gate_perp():
    data = fetch_json(
        "https://api.gateio.ws/api/v4/futures/usdt/tickers?contract=BTC_USDT"
    )
    if isinstance(data, list):
        rows = data
    else:
        rows = [data] if data else []
    if not rows:
        return None
    t = rows[0]
    price = _ex_float(t.get("mark_price")) or _ex_float(t.get("last"))
    index = _ex_float(t.get("index_price"))
    basis_pct = None
    if price is not None and index:
        basis_pct = (price - index) / index * 100
    return {
        "exchange": "Gate.io",
        "pair": "BTC/USDT Perp",
        "type": "perp",
        "price": price,
        "index": index,
        "basisPct": basis_pct,
        "changePct": _ex_float(t.get("change_percentage")),
        "volume": _ex_float(t.get("volume_24h_quote")),
        "fundingRate": _ex_float(t.get("funding_rate")),
    }


_VENUE_LABELS = {
    "_fetch_binance_spot": ("Binance", "BTC/USDT", "spot"),
    "_fetch_coinbase_spot": ("Coinbase", "BTC/USD", "spot"),
    "_fetch_kraken_spot": ("Kraken", "BTC/USD", "spot"),
    "_fetch_okx_spot": ("OKX", "BTC/USDT", "spot"),
    "_fetch_bybit_spot": ("Bybit", "BTC/USDT", "spot"),
    "_fetch_bitfinex_spot": ("Bitfinex", "BTC/USD", "spot"),
    "_fetch_kucoin_spot": ("KuCoin", "BTC/USDT", "spot"),
    "_fetch_htx_spot": ("HTX", "BTC/USDT", "spot"),
    "_fetch_gemini_spot": ("Gemini", "BTC/USD", "spot"),
    "_fetch_bitstamp_spot": ("Bitstamp", "BTC/USD", "spot"),
    "_fetch_bitget_spot": ("Bitget", "BTC/USDT", "spot"),
    "_fetch_mexc_spot": ("MEXC", "BTC/USDT", "spot"),
    "_fetch_cryptocom_spot": ("Crypto.com", "BTC/USDT", "spot"),
    "_fetch_gate_spot": ("Gate.io", "BTC/USDT", "spot"),
    "_fetch_binance_perp": ("Binance", "BTC/USDT Perp", "perp"),
    "_fetch_okx_perp": ("OKX", "BTC/USDT Swap", "perp"),
    "_fetch_bybit_perp": ("Bybit", "BTC/USDT Perp", "perp"),
    "_fetch_kucoin_perp": ("KuCoin", "BTC/USDT Perp", "perp"),
    "_fetch_htx_perp": ("HTX", "BTC/USDT Perp", "perp"),
    "_fetch_bitget_perp": ("Bitget", "BTC/USDT Perp", "perp"),
    "_fetch_deribit_perp": ("Deribit", "BTC-PERPETUAL", "perp"),
    "_fetch_mexc_perp": ("MEXC", "BTC/USDT Perp", "perp"),
    "_fetch_gate_perp": ("Gate.io", "BTC/USDT Perp", "perp"),
}


def _http_status(exc):
    code = getattr(exc, "code", None)
    if code is None:
        resp = getattr(exc, "response", None)
        code = getattr(resp, "status_code", None) if resp is not None else None
    try:
        if code is not None:
            return int(code)
    except (TypeError, ValueError):
        pass
    text = str(exc)
    for token in ("451", "403"):
        if token in text:
            return int(token)
    return None


def _geo_blocked(exc):
    """451/403 from this host. An SSL failure is not a geo-block."""
    return _http_status(exc) in (403, 451)


def _geo_placeholder(fn):
    meta = _VENUE_LABELS.get(getattr(fn, "__name__", ""))
    if not meta:
        return None
    exchange, pair, kind = meta
    return {
        "exchange": exchange,
        "pair": pair,
        "type": kind,
        "price": None,
        "status": "UNAVAILABLE (geo-blocked)",
        "unavailable": True,
    }


def _run_venue_fetchers(fetchers, timeout=10):
    rows = []
    errors = []
    pool = ThreadPoolExecutor(max_workers=8)
    futs = {pool.submit(fn): fn for fn in fetchers}
    try:
        for fut in as_completed(futs, timeout=timeout):
            fn = futs[fut]
            try:
                row = fut.result()
                if row and row.get("price") is not None:
                    rows.append(row)
                elif row and row.get("unavailable"):
                    rows.append(row)
            except Exception as exc:
                if _geo_blocked(exc):
                    placeholder = _geo_placeholder(fn)
                    if placeholder:
                        rows.append(placeholder)
                        continue
                errors.append(f"{fn.__name__}: {exc}")
    except FutTimeout:
        for fut, fn in futs.items():
            if not fut.done():
                errors.append(f"{fn.__name__}: timeout")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return rows, errors


def _fetch_all_exchange_data(refresh=False):
    key = "exchanges:raw:v6"
    if not refresh:
        cached = _cget(key, CACHE_TTL)
        if cached is not None:
            return cached

    spot_fetchers = [
        _fetch_binance_spot,
        _fetch_coinbase_spot,
        _fetch_kraken_spot,
        _fetch_okx_spot,
        _fetch_bybit_spot,
        _fetch_bitfinex_spot,
        _fetch_kucoin_spot,
        _fetch_htx_spot,
        _fetch_gemini_spot,
        _fetch_bitstamp_spot,
        _fetch_bitget_spot,
        _fetch_mexc_spot,
        _fetch_cryptocom_spot,
        _fetch_gate_spot,
    ]
    perp_fetchers = [
        _fetch_binance_perp,
        _fetch_okx_perp,
        _fetch_bybit_perp,
        _fetch_kucoin_perp,
        _fetch_htx_perp,
        _fetch_bitget_perp,
        _fetch_deribit_perp,
        _fetch_mexc_perp,
        _fetch_gate_perp,
    ]

    with ThreadPoolExecutor(max_workers=2) as pool:
        spot_fut = pool.submit(_run_venue_fetchers, spot_fetchers)
        perp_fut = pool.submit(_run_venue_fetchers, perp_fetchers)
        spot, spot_errors = spot_fut.result()
        perp, perp_errors = perp_fut.result()
    errors = spot_errors + perp_errors

    data = {
        "spot": spot,
        "perp": perp,
        "errors": errors,
        "spotErrors": spot_errors,
        "perpErrors": perp_errors,
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _cset(key, data, CACHE_TTL)
    return data


def _fmt_usd(n):
    if n is None:
        return "—"
    if n >= 1e9:
        return f"${n / 1e9:.2f}B"
    if n >= 1e6:
        return f"${n / 1e6:.2f}M"
    if n >= 1e3:
        return f"${n / 1e3:.1f}K"
    return f"${n:,.0f}"


def _median(values):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2


def _build_exchanges_chart(section, table):
    if not table:
        return {"title": "No data", "signed": False, "items": []}

    if section == "overview":
        rows = sorted(
            [r for r in table if r.get("spreadVsMedian") is not None],
            key=lambda x: abs(x["spreadVsMedian"]),
            reverse=True,
        )[:10]
        return {
            "title": "Price vs Median",
            "signed": True,
            "items": [
                {
                    "label": r.get("exchange"),
                    "value": r.get("spreadVsMedian"),
                    "display": f"{r.get('spreadVsMedian'):+.2f}%",
                }
                for r in rows
            ],
        }

    if section == "spot":
        rows = sorted(
            [r for r in table if not r.get("unavailable")],
            key=lambda x: x.get("volume") or 0,
            reverse=True,
        )[:10]
        return {
            "title": "Spot 24h Volume",
            "signed": False,
            "items": [
                {
                    "label": r.get("exchange"),
                    "value": r.get("volume") or 0,
                    "display": _fmt_usd(r.get("volume")),
                }
                for r in rows
            ],
        }

    if section == "perp":
        rows = sorted(
            [r for r in table if r.get("fundingPct") is not None and not r.get("unavailable")],
            key=lambda x: x.get("fundingPct") if x.get("fundingPct") is not None else float("-inf"),
            reverse=True,
        )[:8]
        return {
            "title": "Funding Rates",
            "signed": True,
            "items": [
                {
                    "label": r.get("exchange"),
                    "value": r.get("fundingPct"),
                    "display": f"{r.get('fundingPct'):+.4f}%",
                }
                for r in rows
            ],
        }

    rows = sorted(
        [r for r in table if not r.get("unavailable") and r.get("sharePct") is not None],
        key=lambda x: x.get("sharePct") or 0,
        reverse=True,
    )[:10]
    return {
        "title": "Volume Share",
        "signed": False,
        "items": [
            {
                "label": f"{r.get('exchange')} {r.get('market', '')}".strip(),
                "value": r.get("sharePct") or 0,
                "display": f"{r.get('sharePct'):.1f}%" if r.get("sharePct") is not None else "—",
            }
            for r in rows
        ],
    }


def _exchange_error_names(errors):
    return ", ".join(e.split(":", 1)[0].removeprefix("_fetch_") for e in (errors or [])) or "none"


def _live_rows(rows):
    return [r for r in (rows or []) if r.get("price") is not None and not r.get("unavailable")]


def _build_exchanges_overview(spot, perp, errors, spot_errors=None, perp_errors=None):
    from market_feed import spot_median_from_rows

    live = _live_rows(spot)
    comp = spot_median_from_rows(live)
    med = comp.get("median")
    high_row = max(live, key=lambda r: r.get("price") or 0) if live else None
    low_row = min(live, key=lambda r: r.get("price") or float("inf")) if live else None
    spread = None
    if high_row and low_row and high_row.get("price") and low_row.get("price"):
        spread = high_row["price"] - low_row["price"]
    total_vol = sum(r.get("volume") or 0 for r in live)

    table = []
    ordered = sorted(live, key=lambda x: x.get("price") or 0, reverse=True)
    ordered += [r for r in spot if r.get("unavailable")]
    for r in ordered:
        dist = None
        if med and r.get("price") is not None and not r.get("unavailable"):
            dist = (r["price"] - med) / med * 100
        table.append({
            "exchange": r.get("exchange"),
            "pair": r.get("pair"),
            "price": r.get("price"),
            "changePct": r.get("changePct"),
            "volume": r.get("volume"),
            "spreadVsMedian": dist,
            "type": "spot",
            "status": r.get("status"),
            "unavailable": bool(r.get("unavailable")),
        })

    heroes = [
        {
            "name": "Median Spot",
            "value": f"${med:,.2f}" if med else "—",
            "sub": comp.get("label") or f"{len(live)} venues",
        },
        {"name": "Cross Spread", "value": f"${spread:,.2f}" if spread is not None else "—", "sub": "High − low spot"},
        {"name": "Leader", "value": high_row.get("exchange") if high_row else "—", "sub": f"${high_row.get('price'):,.2f}" if high_row and high_row.get("price") else ""},
        {"name": "24h Spot Vol", "value": _fmt_usd(total_vol), "sub": "Quote volume sum"},
    ]

    lines = []
    if not spot:
        lines.append("No exchange spot data available. Public APIs may be temporarily unreachable.")
    else:
        lines.append(
            f"Cross-exchange spot: {comp.get('label') or str(len(live)) + ' venues'} · "
            f"spread ${spread:,.2f} ({(spread / med * 100):.3f}% of median)." if spread and med else
            f"Cross-exchange spot: {len(live)} live venues.",
        )
        if high_row and low_row:
            lines.append(
                f"Leader {high_row.get('exchange')} (${high_row.get('price'):,.2f}) vs "
                f"laggard {low_row.get('exchange')} (${low_row.get('price'):,.2f}).",
            )
        if perp:
            pos = sum(1 for p in perp if (p.get("fundingRate") or 0) > 0)
            lines.append(
                f"Perp funding: {pos}/{len(perp)} venues positive — "
                f"{'contango / long-biased' if pos >= len(perp) / 2 else 'mixed funding skew'}.",
            )
    spot_failed = errors if spot_errors is None else spot_errors
    perp_failed = [] if perp_errors is None else perp_errors
    if spot_failed or perp_failed:
        lines.append(
            f"Spot: {len(spot_failed)} failed ({_exchange_error_names(spot_failed)}). "
            f"Perp: {len(perp_failed)} failed ({_exchange_error_names(perp_failed)})."
        )
    lines.append(
        "Roadmap: depth ladders, arb matrix, exchange in/out flows — extend as you build out this hub.",
    )
    return heroes[:4], table, lines


def _build_exchanges_spot(spot, errors):
    live = _live_rows(spot)
    table = []
    ordered = sorted(live, key=lambda x: x.get("volume") or 0, reverse=True)
    ordered += [r for r in spot if r.get("unavailable")]
    for r in ordered:
        spread_ba = None
        if r.get("bid") and r.get("ask"):
            spread_ba = r["ask"] - r["bid"]
        table.append({
            "exchange": r.get("exchange"),
            "pair": r.get("pair"),
            "price": r.get("price"),
            "bid": r.get("bid"),
            "ask": r.get("ask"),
            "spread": spread_ba,
            "changePct": r.get("changePct"),
            "high": r.get("high"),
            "low": r.get("low"),
            "volume": r.get("volume"),
            "type": "spot",
            "status": r.get("status"),
            "unavailable": bool(r.get("unavailable")),
        })

    total_vol = sum(r.get("volume") or 0 for r in live)
    top = table[0] if table else None
    heroes = [
        {"name": "Venues", "value": len(live), "sub": "Live spot BTC pairs"},
        {"name": "Top Volume", "value": top.get("exchange") if top else "—", "sub": _fmt_usd(top.get("volume")) if top else ""},
        {"name": "Aggregate Vol", "value": _fmt_usd(total_vol), "sub": "24h quote vol"},
    ]
    if table:
        tight = [t for t in table if t.get("spread") is not None]
        if tight:
            best = min(tight, key=lambda t: t["spread"])
            heroes.append({
                "name": "Tightest Spread",
                "value": best.get("exchange"),
                "sub": f"${best.get('spread'):,.2f} bid-ask",
            })

    lines = []
    if not spot:
        lines.append("Spot venue data unavailable.")
    else:
        lines.append(f"Spot liquidity across {len(live)} live exchanges · aggregate 24h volume {_fmt_usd(total_vol)}.")
        if top:
            lines.append(f"Highest spot volume: {top.get('exchange')} ({_fmt_usd(top.get('volume'))}).")
    if errors:
        lines.append(f"Spot: {len(errors)} failed ({_exchange_error_names(errors)}).")
    lines.append("Roadmap: depth ladders, arb matrix, exchange in/out flows — extend as needed.")
    return heroes[:4], table, lines


def _build_exchanges_perp(perp, errors):
    live = _live_rows(perp)
    table = []
    for r in list(live) + [row for row in perp if row.get("unavailable")]:
        fr = r.get("fundingRate")
        fr_pct = fr * 100 if fr is not None else None
        table.append({
            "exchange": r.get("exchange"),
            "pair": r.get("pair"),
            "price": r.get("price"),
            "mark": r.get("mark"),
            "index": r.get("index"),
            "basisPct": r.get("basisPct"),
            "changePct": r.get("changePct"),
            "fundingRate": fr,
            "fundingPct": fr_pct,
            "volume": r.get("volume"),
            "type": "perp",
            "status": r.get("status"),
            "unavailable": bool(r.get("unavailable")),
        })

    pos = [p for p in live if (p.get("fundingRate") or 0) > 0]
    avg_fund = None
    rates = [p["fundingRate"] for p in live if p.get("fundingRate") is not None]
    if rates:
        avg_fund = sum(rates) / len(rates)

    heroes = [
        {"name": "Perp Venues", "value": len(live), "sub": "Live BTC linear swaps"},
        {"name": "Avg Funding", "value": f"{avg_fund * 100:.4f}%" if avg_fund is not None else "—", "sub": "Last published rate"},
        {"name": "Positive Funding", "value": f"{len(pos)}/{len(live)}" if live else "—", "sub": "Longs pay shorts"},
    ]
    rated = [p for p in live if p.get("fundingRate") is not None]
    if rated:
        highest = max(rated, key=lambda p: p.get("fundingRate"))
        lowest = min(rated, key=lambda p: p.get("fundingRate"))
        hi = highest.get("fundingRate")
        heroes.append({
            "name": "Highest Funding",
            "value": highest.get("exchange"),
            "sub": f"{hi * 100:.4f}%",
        })
        lo = lowest.get("fundingRate")
        if lowest.get("exchange") != highest.get("exchange"):
            heroes.append({
                "name": "Lowest Funding",
                "value": lowest.get("exchange"),
                "sub": f"{lo * 100:.4f}%",
            })

    lines = []
    if not live:
        lines.append("No perp venue data available.")
    else:
        lines.append(
            f"Perp snapshot: {len(live)} live venues · average funding "
            f"{avg_fund * 100:.4f}%." if avg_fund is not None else
            f"Perp snapshot: {len(live)} live venues.",
        )
        for row in sorted(
            rated,
            key=lambda x: x.get("fundingRate") if x.get("fundingRate") is not None else float("-inf"),
            reverse=True,
        )[:2]:
            fr = row.get("fundingRate")
            if fr is not None:
                lines.append(
                    f"{row.get('exchange')}: funding {(fr * 100):.4f}% · "
                    f"mark ${row.get('price'):,.2f}.",
                )
    if errors:
        lines.append(f"Perp: {len(errors)} failed ({_exchange_error_names(errors)}).")
    lines.append("Roadmap: OI breakdown, basis time series, cross-venue funding arb — extend as needed.")
    return heroes[:5], table, lines


def _build_exchanges_volume(spot, perp, errors):
    combined = []
    for r in spot:
        combined.append({**r, "market": "Spot"})
    for r in perp:
        combined.append({**r, "market": "Perp"})

    live_combined = [r for r in combined if not r.get("unavailable") and r.get("price") is not None]
    blocked = [r for r in combined if r.get("unavailable")]
    total = sum(r.get("volume") or 0 for r in live_combined)
    ranked = sorted(live_combined, key=lambda x: x.get("volume") or 0, reverse=True)

    table = []
    for r in ranked:
        vol = r.get("volume") or 0
        share = (vol / total * 100) if total else None
        table.append({
            "exchange": r.get("exchange"),
            "pair": r.get("pair"),
            "market": r.get("market"),
            "volume": vol,
            "sharePct": share,
            "price": r.get("price"),
            "type": r.get("type"),
            "unavailable": False,
        })
    for r in blocked:
        table.append({
            "exchange": r.get("exchange"),
            "pair": r.get("pair"),
            "market": r.get("market"),
            "volume": None,
            "sharePct": None,
            "price": None,
            "type": r.get("type"),
            "status": r.get("status") or "UNAVAILABLE (geo-blocked)",
            "unavailable": True,
        })

    heroes = []
    if ranked:
        heroes.append({
            "name": "#1 Venue",
            "value": ranked[0].get("exchange"),
            "sub": f"{ranked[0].get('market')} · {_fmt_usd(ranked[0].get('volume'))}",
        })
    heroes.append({"name": "Total Volume", "value": _fmt_usd(total), "sub": "Spot + perp sum"})
    spot_share = sum(r.get("volume") or 0 for r in spot)
    perp_share = sum(r.get("volume") or 0 for r in perp)
    if total:
        heroes.append({
            "name": "Spot Share",
            "value": f"{spot_share / total * 100:.1f}%",
            "sub": _fmt_usd(spot_share),
        })
        heroes.append({
            "name": "Perp Share",
            "value": f"{perp_share / total * 100:.1f}%",
            "sub": _fmt_usd(perp_share),
        })

    lines = []
    if not ranked:
        lines.append("Volume data unavailable.")
    else:
        lines.append(
            f"Combined 24h volume {_fmt_usd(total)} across {len(ranked)} spot/perp listings.",
        )
        top3 = ranked[:3]
        lines.append(
            "Top venues: "
            + " · ".join(
                f"{r.get('exchange')} {r.get('market')} ({r.get('volume') / total * 100:.1f}%)"
                for r in top3 if total
            )
            + ".",
        )
    if errors:
        lines.append(f"Partial volume picture — {len(errors)} venue error(s).")
    lines.append("Roadmap: historical volume share, venue dominance trends — extend as needed.")
    return heroes[:4], table, lines


def _fetch_exchanges_section(section, *, refresh=False):
    cfg = EXCHANGES_CATEGORIES.get(section)
    if not cfg:
        raise ValueError(f"Unknown Exchanges section: {section}")

    raw = _fetch_all_exchange_data(refresh=refresh)
    spot = raw.get("spot") or []
    perp = raw.get("perp") or []
    live_spot = _live_rows(spot)
    live_perp = _live_rows(perp)
    errors = raw.get("errors") or []
    spot_errors = raw.get("spotErrors") if raw.get("spotErrors") is not None else errors
    perp_errors = raw.get("perpErrors") if raw.get("perpErrors") is not None else errors

    if section == "overview":
        heroes, table, commentary = _build_exchanges_overview(
            spot, perp, errors, spot_errors, perp_errors
        )
        columns = ["exchange", "pair", "price", "changePct", "spreadVsMedian", "volume"]
    elif section == "spot":
        heroes, table, commentary = _build_exchanges_spot(spot, spot_errors)
        columns = ["exchange", "pair", "price", "bid", "ask", "spread", "changePct", "high", "low", "volume"]
    elif section == "perp":
        heroes, table, commentary = _build_exchanges_perp(perp, perp_errors)
        columns = ["exchange", "pair", "price", "basisPct", "fundingPct", "changePct", "volume"]
    else:
        heroes, table, commentary = _build_exchanges_volume(spot, perp, errors)
        columns = ["exchange", "pair", "market", "volume", "sharePct", "price"]

    return {
        "section": section,
        "title": cfg["title"],
        "heroes": heroes,
        "table": table,
        "columns": columns,
        "chart": _build_exchanges_chart(section, table),
        "commentary": commentary,
        "venueCount": len(live_spot) if section in ("overview", "spot") else len(live_perp),
        "spotVenueCount": len(live_spot),
        "perpVenueCount": len(live_perp),
        "venueCountLabel": f"{len(live_spot)} spot · {len(live_perp)} perp",
        "source": "Public exchange APIs · live scaffold",
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "errors": errors,
        "spotErrors": spot_errors,
        "perpErrors": perp_errors,
    }


def _iso_age_sec(stamp):
    """Age in seconds. Accepts Z, offsets, and fractional seconds. None if unparseable."""
    if not stamp or not isinstance(stamp, str):
        return None
    text = stamp.strip()
    if not text:
        return None
    parsed = None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        parsed = None
    if parsed is None:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0, int(time.time() - parsed.timestamp()))


def _stamp_exchange_payload(data, *, age, stale, refreshing, from_cache):
    out = dict(data or {})
    out["ageSec"] = age
    out["stale"] = bool(stale)
    out["refreshing"] = bool(refreshing)
    out["fromCache"] = bool(from_cache)
    return out


_exchange_refresh_lock = None
_exchange_refresh_running = False


def _write_all_exchange_sections():
    _fetch_all_exchange_data(refresh=True)
    written = {}
    for section in EXCHANGES_CATEGORIES:
        data = _fetch_exchanges_section(section, refresh=False)
        _cset(f"exchanges:{section}:v6", data, CACHE_TTL)
        written[section] = data
    return written


def _kick_exchange_refresh():
    global _exchange_refresh_lock, _exchange_refresh_running
    import threading

    if _exchange_refresh_lock is None:
        _exchange_refresh_lock = threading.Lock()
    with _exchange_refresh_lock:
        if _exchange_refresh_running:
            return
        _exchange_refresh_running = True

    def _run():
        global _exchange_refresh_running
        try:
            _write_all_exchange_sections()
        except Exception as exc:
            print(f"Exchange refresh failed: {exc}")
        finally:
            with _exchange_refresh_lock:
                _exchange_refresh_running = False

    threading.Thread(target=_run, daemon=True).start()


def get_exchanges_payload(section, *, refresh=False):
    if section not in EXCHANGES_CATEGORIES:
        raise ValueError(f"Unknown Exchanges section: {section}")
    key = f"exchanges:{section}:v6"
    if refresh:
        written = _write_all_exchange_sections()
        data = written.get(section) or {}
        return _stamp_exchange_payload(data, age=0, stale=False, refreshing=False, from_cache=False)
    cached = _cget(key, CACHE_TTL * 48)
    if cached is not None:
        age = _iso_age_sec(cached.get("fetchedAt"))
        # Client poll is 5 minutes. STALE only past 2× that interval.
        stale = age is None or age > 600
        if stale:
            _kick_exchange_refresh()
        return _stamp_exchange_payload(
            cached,
            age=age,
            stale=stale,
            refreshing=stale,
            from_cache=True,
        )
    written = _write_all_exchange_sections()
    data = written.get(section) or {}
    return _stamp_exchange_payload(data, age=0, stale=False, refreshing=False, from_cache=False)


def get_defi_payload(section, *, refresh=False):
    from defi_models import get_defi_payload as _inner
    return _inner(section, refresh=refresh)



class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    # Client-side routes only — never rewrite static assets (relative URLs under /law/…)
    _SPA_ASSET_SUFFIXES = (
        ".js",
        ".css",
        ".map",
        ".json",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".svg",
        ".ico",
        ".woff",
        ".woff2",
        ".ttf",
        ".eot",
        ".txt",
        ".xml",
        ".pdf",
        ".html",
        ".wasm",
        ".mp3",
        ".mp4",
        ".webm",
    )

    def do_GET(self):
        if self.path.startswith("/api/"):
            from api_dispatch import handle_api

            handle_api(self)
            return

        # SPA deep links (e.g. /law/united-states) — serve index.html for nav routes only.
        # Do NOT rewrite /law/dashboard.js etc.; that returns HTML as JS and kills the app.
        raw = self.path.split("?", 1)[0]
        try:
            from urllib.parse import unquote

            raw = unquote(raw)
        except Exception:
            pass
        if raw not in ("", "/") and not raw.startswith("/api/"):
            rel = raw.lstrip("/")
            lower = rel.lower()
            if ".." not in rel.split("/") and rel:
                if any(lower.endswith(suf) for suf in self._SPA_ASSET_SUFFIXES):
                    # Missing asset → real 404 (do not fall back to index.html)
                    pass
                else:
                    candidate = ROOT / rel
                    if not candidate.is_file():
                        self.path = "/index.html"
        return super().do_GET()

    def do_POST(self):
        if self.path.startswith("/api/"):
            from api_dispatch import handle_api

            handle_api(self)
            return
        self.send_error(405)

    def log_message(self, fmt, *args):
        if self.path.startswith("/api/"):
            super().log_message(fmt, *args)


def _warm_macro_caches() -> None:
    try:
        from macro_data.hierarchy import get_store
        from macro_data.liquidity import _load_component_store

        get_store()
        _load_component_store()
        print("Macro Drivers caches warmed")
    except Exception as exc:
        print(f"Macro cache warm skipped: {exc}")


def _warm_btc_series() -> None:
    try:
        from btc_data.scheduler import run_background_tick

        run_background_tick(max_fetches=2)
    except Exception as exc:
        print(f"BTC series prefetch skipped: {exc}")


_workers_lock = None
_workers_started = False


# Snapshot and whales warm first. Quote, candles, depth, and perp follow
# so a cold start does not leave the books until the end of the pass.
# Macro, series, and the HAR refit run on side threads so this order stays short.
WARM_STEP_ORDER = (
    "snapshot",
    "whales",
    "quote",
    "klines",
    "depth",
    "perp",
    "futures",
    "options",
    "exchanges",
    "metrics",
    "macro",
    "series",
)
# Start-to-start. Shorter than the snapshot TTL (900s) and the market TTLs.
WARM_LOOP_SEC = 75
_SIDE_WARM_STARTED = False


def _refresh_har_if_due() -> None:
    """Fit har_rv only, and only when the saved term is older than a day.

    The 24-model suite and tsRun stay off this path.
    """
    from volatility_models import (
        DESK_VOL_DAYS,
        DESK_VOL_DIST,
        get_volatility_suite_payload,
        lookup_active_har_term,
    )

    row = lookup_active_har_term()
    age = None if not isinstance(row, dict) else row.get("ageSec")
    if isinstance(age, (int, float)) and float(age) <= 24 * 3600:
        print("HAR term fresh", flush=True)
        return
    print("HAR term older than 24h; fitting har_rv", flush=True)
    get_volatility_suite_payload(
        days=DESK_VOL_DAYS,
        dist=DESK_VOL_DIST,
        models=["har_rv"],
        refresh=True,
    )
    print("HAR term refit", flush=True)


def _har_warm_loop() -> None:
    while True:
        try:
            _refresh_har_if_due()
        except Exception as exc:
            print(f"HAR warm skipped: {exc}", flush=True)
        time.sleep(3600)


def _start_side_warmers() -> None:
    """Macro, series, and HAR once. They must not stretch the market loop past its TTLs."""
    global _SIDE_WARM_STARTED
    import threading

    if _SIDE_WARM_STARTED:
        return
    _SIDE_WARM_STARTED = True
    threading.Thread(target=_warm_macro_caches, daemon=True, name="btc-warm-macro").start()
    threading.Thread(target=_warm_btc_series, daemon=True, name="btc-warm-series").start()
    threading.Thread(target=_har_warm_loop, daemon=True, name="btc-har").start()


def _warm_startup_caches() -> None:
    # One market thread. Macro, series, and HAR are side threads.
    # Parallel import of the whole app at startup can deadlock Python 3.14;
    # these side threads start after this module has finished importing.
    # The 24-model time-series suite is not on this loop.
    # Whale note_* wraps only the whale call so a long scan does not block the books.
    from macro_data.misc_whales import (
        get_misc_whales_payload,
        note_whale_warm_done,
        note_whale_warm_start,
    )

    _start_side_warmers()
    import threading

    threading.Thread(target=_perp_refresh_loop, daemon=True, name="btc-perp-refresh").start()
    threading.Thread(target=_warm_timeseries_suites, daemon=True, name="btc-warm-ts").start()
    while True:
        started = time.time()
        try:
            from btc_indicators_api import get_snapshot_payload

            get_snapshot_payload(refresh=True)
            print("Snapshot cache warmed", flush=True)
        except Exception as exc:
            print(f"Snapshot cache warm skipped: {exc}", flush=True)
        note_whale_warm_start()
        try:
            get_misc_whales_payload(refresh=True, from_warm=True)
            print("Whale cache warmed key=misc:whales:v3", flush=True)
        except Exception as exc:
            print(f"Whale cache warm skipped: {exc}", flush=True)
        finally:
            note_whale_warm_done()
        try:
            from market_feed import (
                get_depth,
                get_futures_snapshot,
                get_klines,
                get_perp_snapshot,
                get_spot_quote,
            )

            get_spot_quote(refresh=True)
            print("Spot quote cache warmed", flush=True)
            get_klines(interval="1m", limit=500, refresh=True)
            print("1m candle cache warmed", flush=True)
            get_depth(limit=40, refresh=True)
            print("Order book cache warmed", flush=True)
            get_perp_snapshot(refresh=True)
            print("Perp cache warmed", flush=True)
            get_futures_snapshot(refresh=True)
            print("Futures cache warmed", flush=True)
        except Exception as exc:
            print(f"Market cache warm skipped: {exc}", flush=True)
        try:
            get_options_payload(refresh=True)
            print("Options cache warmed", flush=True)
        except Exception as exc:
            print(f"Options cache warm skipped: {exc}", flush=True)
        try:
            _write_all_exchange_sections()
            print("Exchanges cache warmed", flush=True)
        except Exception as exc:
            print(f"Exchanges cache warm skipped: {exc}", flush=True)
        try:
            from macro_data.misc_metrics import get_misc_metrics_payload

            get_misc_metrics_payload(refresh=True)
            print("Metrics cache warmed", flush=True)
        except Exception as exc:
            print(f"Metrics cache warm skipped: {exc}", flush=True)
        elapsed = time.time() - started
        time.sleep(max(1.0, WARM_LOOP_SEC - elapsed))


# The shared warm loop can stall behind a slow step (whale scan, snapshot),
# and /api/market/perp idle reads serve the cached copy without fetching.
# This loop keeps that copy inside CACHE_TTL on its own.
PERP_REFRESH_SEC = 45


def _warm_timeseries_suites() -> None:
    """Fill the time-series suite disk cache so /api/stats/timeseries never computes inline."""
    try:
        from timeseries_models import warm_timeseries_suites

        warm_timeseries_suites()
        print("Time-series suite cache warmed", flush=True)
    except Exception as exc:
        print(f"Time-series suite warm skipped: {exc}", flush=True)


def _perp_refresh_loop() -> None:
    from market_feed import get_perp_snapshot

    while True:
        try:
            get_perp_snapshot(refresh=True)
        except Exception as exc:
            print(f"Perp refresh skipped: {exc}", flush=True)
        time.sleep(PERP_REFRESH_SEC)


def start_background_workers() -> None:
    """Start the single warm thread. Idempotent. Call from __main__ or run_local only."""
    global _workers_lock, _workers_started
    import threading

    if _workers_lock is None:
        _workers_lock = threading.Lock()
    with _workers_lock:
        if _workers_started:
            return
        _workers_started = True
    threading.Thread(target=_warm_startup_caches, daemon=True, name="btc-warm").start()


def serve_forever_app() -> None:
    port = 5173
    host = (os.environ.get("HOST") or "127.0.0.1").strip() or "127.0.0.1"
    try:
        httpd = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        if exc.errno in (48, 98):  # Address already in use (macOS, Linux)
            print(f"Port {port} is already in use — dashboard likely running at http://{host}:{port}")
            raise SystemExit(0)
        raise
    start_background_workers()
    print(f"Serving at http://{host}:{port}")
    httpd.serve_forever()


if __name__ == "__main__":
    serve_forever_app()