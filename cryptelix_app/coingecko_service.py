"""CoinGecko Pro helpers for dashboard market context widgets.

Uses pro-api + COINGECKO_API_KEY. Responses are cached via ttl_cache
(Redis in prod, in-memory in local dev without REDIS_URL).
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

from ttl_cache import get_json, get_or_load_json, set_json

logger = logging.getLogger("cryptelix")

PRO_API_BASE = "https://pro-api.coingecko.com/api/v3"
REQUEST_TIMEOUT_SEC = 15.0
ASSET_CONTEXT_TTL_SEC = 900.0
PROFILE_TTL_SEC = 900.0
RESOLVE_TTL_SEC = 86_400.0
SEARCH_TTL_SEC = 900.0
PULSE_TTL_SEC = 900.0
TRADE_CONTEXT_TTL_SEC = 3_600.0
MAX_SYMBOL_LEN = 24
MAX_SEARCH_RESULTS = 10
MAX_COIN_ID_LEN = 64
PULSE_ROW_LIMIT = 30
PULSE_ATH_UNIVERSE = 250
PULSE_OVERVIEW_TOP = 3
PULSE_SECTOR_MIN_MCAP_USD = 100_000_000.0
PULSE_TABS = frozenset({"gainers", "losers", "ath", "new", "overview"})
DEX_LIQUIDITY_TTL_SEC = 120.0
PLATFORMS_TTL_SEC = 86_400.0
DEX_POOL_PAGES = 3  # 20 pools/page before verified/TVL filters
DEX_DISPLAY_LIMIT = 15
DEX_CHECK_POOL_LIMIT = 3
DEX_MIN_RESERVE_USD = 1_000.0
DEX_THIN_LIQUIDITY_USD = 50_000.0
DEX_SORT_MODES = frozenset({"volume", "tvl"})
TRADE_CONTEXT_MAX_DAYS = 90
UNLOCK_RISK_CIRC_RATIO = 0.5
# GeckoTerminal network ids allowed in the widget.
DEX_NETWORKS = frozenset({"solana", "eth", "base", "bsc", "arbitrum"})
# CoinGecko asset_platform_id → GeckoTerminal network id.
_PLATFORM_TO_NETWORK: dict[str, str] = {
    "solana": "solana",
    "ethereum": "eth",
    "base": "base",
    "binance-smart-chain": "bsc",
    "arbitrum-one": "arbitrum",
    "polygon-pos": "polygon_pos",
    "optimistic-ethereum": "optimism",
    "avalanche": "avax",
}
# Native L1 coins have empty platforms — use wrapped token for DEX pools.
_NATIVE_WRAPPED: dict[str, tuple[str, str]] = {
    "solana": ("solana", "So11111111111111111111111111111111111111112"),
    "ethereum": ("eth", "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"),
    "binancecoin": ("bsc", "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c"),
}

# Common base symbols → CoinGecko coin ids (same spirit as binance_market_service).
_COINGECKO_IDS: dict[str, str] = {
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "SOL": "solana",
    "BNB": "binancecoin",
    "XRP": "ripple",
    "DOGE": "dogecoin",
    "ADA": "cardano",
    "AVAX": "avalanche-2",
    "DOT": "polkadot",
    "LINK": "chainlink",
    "LTC": "litecoin",
    "UNI": "uniswap",
    "ATOM": "cosmos",
    "NEAR": "near",
    "APT": "aptos",
    "SUI": "sui",
    "ARB": "arbitrum",
    "OP": "optimism",
    "PEPE": "pepe",
    "BONK": "bonk",
    "WIF": "dogwifcoin",
}


class CoinGeckoError(Exception):
    """Raised for client-facing CoinGecko failures."""

    def __init__(self, detail: str, *, status_code: int = 400) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


_ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
try:
    _env_mtime: float | None = os.path.getmtime(_ENV_FILE)
except OSError:
    _env_mtime = None


def _refresh_key_from_env_file() -> None:
    """Pick up COINGECKO_API_KEY edits in .env without a server restart."""
    global _env_mtime
    try:
        mtime = os.path.getmtime(_ENV_FILE)
    except OSError:
        return
    if _env_mtime == mtime:
        return
    _env_mtime = mtime
    try:
        from dotenv import dotenv_values

        value = dotenv_values(_ENV_FILE).get("COINGECKO_API_KEY")
    except Exception:
        return
    if value is not None:
        os.environ["COINGECKO_API_KEY"] = str(value).strip()


def _api_key() -> str:
    _refresh_key_from_env_file()
    return (os.getenv("COINGECKO_API_KEY") or "").strip()


def _require_api_key() -> str:
    key = _api_key()
    if not key:
        raise CoinGeckoError(
            "CoinGecko API key is not configured (COINGECKO_API_KEY).",
            status_code=503,
        )
    return key


def sanitize_symbol(raw: object) -> str:
    """Alphanumeric only (letters + digits), no special chars. Stored uppercase."""
    symbol = "".join(c for c in str(raw or "").strip() if c.isalnum())
    symbol = symbol.upper()
    if not symbol or len(symbol) > MAX_SYMBOL_LEN:
        raise CoinGeckoError(
            f"symbol must be 1–{MAX_SYMBOL_LEN} letters or digits",
            status_code=400,
        )
    return symbol


def sanitize_search_query(raw: object) -> str:
    """Search box: letters + digits, mixed case kept, no special chars."""
    query = "".join(c for c in str(raw or "").strip() if c.isalnum())
    if not query or len(query) > MAX_SYMBOL_LEN:
        raise CoinGeckoError(
            f"query must be 1–{MAX_SYMBOL_LEN} letters or digits",
            status_code=400,
        )
    return query


def sanitize_coin_id(raw: object) -> str:
    """CoinGecko ids are lowercase slug: letters, digits, hyphens."""
    coin_id = str(raw or "").strip().lower()
    if not coin_id or len(coin_id) > MAX_COIN_ID_LEN:
        raise CoinGeckoError(
            f"coin_id must be 1–{MAX_COIN_ID_LEN} characters",
            status_code=400,
        )
    if not all(c.isalnum() or c == "-" for c in coin_id):
        raise CoinGeckoError(
            "coin_id must be lowercase alphanumeric with hyphens",
            status_code=400,
        )
    if coin_id.startswith("-") or coin_id.endswith("-") or "--" in coin_id:
        raise CoinGeckoError("invalid coin_id format", status_code=400)
    return coin_id


def _http_get_json(path: str, params: dict[str, str] | None = None) -> Any:
    key = _require_api_key()
    qs = urllib.parse.urlencode(params or {})
    url = f"{PRO_API_BASE}{path}"
    if qs:
        url = f"{url}?{qs}"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "Cryptelix/1.0",
            "x-cg-pro-api-key": key,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SEC) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        if exc.code == 429:
            raise CoinGeckoError(
                "CoinGecko rate limit exceeded. Try again shortly.",
                status_code=429,
            ) from exc
        if exc.code == 404:
            raise CoinGeckoError("Coin not found on CoinGecko.", status_code=404) from exc
        if exc.code in (401, 403):
            logger.warning(
                "CoinGecko auth failed (%s, key_len=%s): %s",
                exc.code,
                len(key),
                body[:200],
            )
            raise CoinGeckoError(
                "CoinGecko API key rejected. Check COINGECKO_API_KEY.",
                status_code=503,
            ) from exc
        raise CoinGeckoError(
            f"CoinGecko error ({exc.code}): {body or exc.reason}",
            status_code=502,
        ) from exc
    except urllib.error.URLError as exc:
        raise CoinGeckoError(
            f"CoinGecko unreachable: {exc.reason}",
            status_code=502,
        ) from exc


def _search_coin_id(symbol: str) -> str | None:
    cache_key = f"cg:resolve:{symbol}"
    cached = get_json(cache_key)
    if cached is not None:
        coin_id = cached.get("coin_id")
        return str(coin_id) if coin_id else None

    payload = _http_get_json("/search", {"query": symbol})
    coins = payload.get("coins") if isinstance(payload, dict) else None
    if not isinstance(coins, list):
        set_json(cache_key, {"coin_id": None}, RESOLVE_TTL_SEC)
        return None

    symbol_l = symbol.lower()
    best: str | None = None
    for coin in coins:
        if not isinstance(coin, dict):
            continue
        sym = str(coin.get("symbol") or "").lower()
        if sym != symbol_l:
            continue
        cid = coin.get("id")
        if not cid:
            continue
        # Prefer exact symbol match with highest market-cap rank (lower number).
        rank = coin.get("market_cap_rank")
        if best is None:
            best = str(cid)
            if isinstance(rank, int) and rank > 0:
                break
            continue
        if isinstance(rank, int) and rank > 0:
            best = str(cid)
            break
    set_json(cache_key, {"coin_id": best}, RESOLVE_TTL_SEC)
    return best


def resolve_coin_id(symbol_raw: object) -> str:
    symbol = sanitize_symbol(symbol_raw)
    mapped = _COINGECKO_IDS.get(symbol)
    if mapped:
        return mapped
    found = _search_coin_id(symbol)
    if found:
        return found
    raise CoinGeckoError(f"Unknown symbol: {symbol}", status_code=404)


def _usd(obj: Any, key: str = "usd") -> float | None:
    if not isinstance(obj, dict):
        return None
    val = obj.get(key)
    try:
        return float(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def _num(val: Any) -> float | None:
    try:
        return float(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def _int_or_none(val: Any) -> int | None:
    try:
        return int(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def normalize_coin_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """Map CoinGecko /coins/{id} JSON to a stable Asset Context shape."""
    md = raw.get("market_data") if isinstance(raw.get("market_data"), dict) else {}
    image = raw.get("image") if isinstance(raw.get("image"), dict) else {}
    categories = raw.get("categories")
    if not isinstance(categories, list):
        categories = []
    cats = [str(c) for c in categories if c]

    return {
        "coin_id": str(raw.get("id") or ""),
        "symbol": str(raw.get("symbol") or "").upper(),
        "name": str(raw.get("name") or ""),
        "image": image.get("small") or image.get("thumb") or None,
        "market_cap_rank": _int_or_none(raw.get("market_cap_rank")),
        "categories": cats,
        "has_supply_breakdown": bool(raw.get("has_supply_breakdown")),
        "price_usd": _usd(md.get("current_price")),
        "price_change_percentage_24h": _num(md.get("price_change_percentage_24h")),
        "market_cap_usd": _usd(md.get("market_cap")),
        "fdv_usd": _usd(md.get("fully_diluted_valuation")),
        "total_volume_usd": _usd(md.get("total_volume")),
        "circulating_supply": _num(md.get("circulating_supply")),
        "total_supply": _num(md.get("total_supply")),
        "ath_usd": _usd(md.get("ath")),
        "ath_change_percentage": _usd(md.get("ath_change_percentage")),
        "atl_usd": _usd(md.get("atl")),
        "high_24h_usd": _usd(md.get("high_24h")),
        "low_24h_usd": _usd(md.get("low_24h")),
    }


def _fetch_coin(coin_id: str) -> dict[str, Any]:
    payload = _http_get_json(
        f"/coins/{urllib.parse.quote(coin_id, safe='')}",
        {
            "localization": "false",
            "tickers": "false",
            "market_data": "true",
            "community_data": "false",
            "developer_data": "false",
            "sparkline": "false",
        },
    )
    if not isinstance(payload, dict):
        raise CoinGeckoError("Unexpected CoinGecko response", status_code=502)
    return payload


def search_coins(query_raw: object) -> dict[str, Any]:
    """Search CoinGecko coins by alphanumeric query; cached ~15m."""
    query = sanitize_search_query(query_raw)
    cache_key = f"cg:search:{query.lower()}"
    cached = get_json(cache_key)
    if cached is not None and isinstance(cached.get("results"), list):
        out = dict(cached)
        out["cached"] = True
        return out

    payload = _http_get_json("/search", {"query": query})
    coins = payload.get("coins") if isinstance(payload, dict) else None
    results: list[dict[str, Any]] = []
    if isinstance(coins, list):
        for coin in coins:
            if not isinstance(coin, dict):
                continue
            cid = coin.get("id")
            if not cid:
                continue
            try:
                safe_id = sanitize_coin_id(cid)
            except CoinGeckoError:
                continue
            sym = str(coin.get("symbol") or "").upper()[:MAX_SYMBOL_LEN]
            results.append(
                {
                    "coin_id": safe_id,
                    "symbol": sym,
                    "name": str(coin.get("name") or "")[:80],
                    "market_cap_rank": _int_or_none(coin.get("market_cap_rank")),
                    "thumb": coin.get("thumb") or None,
                }
            )
            if len(results) >= MAX_SEARCH_RESULTS:
                break

    body = {"query": query, "results": results}
    set_json(cache_key, body, SEARCH_TTL_SEC)
    return {**body, "cached": False}


def _asset_context_for_coin_id(coin_id: str) -> dict[str, Any]:
    cache_key = f"cg:asset:{coin_id}"
    cached = get_json(cache_key)
    if cached is not None and cached.get("coin_id"):
        out = dict(cached)
        out["cached"] = True
        return out

    raw = _fetch_coin(coin_id)
    normalized = normalize_coin_payload(raw)
    if not normalized.get("coin_id"):
        raise CoinGeckoError("Coin not found on CoinGecko.", status_code=404)

    fetched_at = datetime.now(timezone.utc).isoformat()
    payload = {
        **normalized,
        "fetched_at": fetched_at,
        "cached": False,
    }
    to_store = {**normalized, "fetched_at": fetched_at}
    set_json(cache_key, to_store, ASSET_CONTEXT_TTL_SEC)
    return payload


def get_asset_context(
    symbol_raw: object | None = None,
    *,
    coin_id_raw: object | None = None,
) -> dict[str, Any]:
    """Resolve coin_id or symbol → cached /coins/{id} Asset Context payload."""
    if coin_id_raw is not None and str(coin_id_raw).strip():
        coin_id = sanitize_coin_id(coin_id_raw)
        return _asset_context_for_coin_id(coin_id)
    if symbol_raw is None or not str(symbol_raw).strip():
        raise CoinGeckoError("symbol or coin_id is required", status_code=400)
    coin_id = resolve_coin_id(symbol_raw)
    return _asset_context_for_coin_id(coin_id)


def sanitize_pulse_tab(raw: object) -> str:
    tab = str(raw or "").strip().lower()
    # Accept focus= as alias used by chat tool schemas.
    if tab.startswith("focus="):
        tab = tab.split("=", 1)[1].strip()
    if tab not in PULSE_TABS:
        raise CoinGeckoError(
            "tab/focus must be one of: gainers, losers, ath, new, overview",
            status_code=400,
        )
    return tab


def _pulse_row(
    *,
    coin_id: str,
    symbol: str,
    name: str,
    thumb: Any = None,
    market_cap_rank: Any = None,
    metric: float | None = None,
    metric_kind: str = "pct",
    price_usd: float | None = None,
    activated_at: int | None = None,
) -> dict[str, Any]:
    return {
        "coin_id": coin_id,
        "symbol": str(symbol or "").upper()[:MAX_SYMBOL_LEN],
        "name": str(name or "")[:80],
        "thumb": thumb or None,
        "market_cap_rank": _int_or_none(market_cap_rank),
        "metric": metric,
        "metric_kind": metric_kind,
        "price_usd": price_usd,
        "activated_at": activated_at,
    }


def _safe_coin_id(raw: Any) -> str | None:
    if not raw:
        return None
    try:
        return sanitize_coin_id(raw)
    except CoinGeckoError:
        return None


def _fetch_gainers_losers_bundle() -> dict[str, Any]:
    cache_key = "cg:pulse:gainers_losers"
    cached = get_json(cache_key)
    if cached is not None and isinstance(cached.get("gainers"), list):
        return {**cached, "cached": True}

    payload = _http_get_json(
        "/coins/top_gainers_losers",
        {
            "vs_currency": "usd",
            "duration": "24h",
            "top_coins": "300",
        },
    )
    if not isinstance(payload, dict):
        raise CoinGeckoError("Unexpected CoinGecko pulse response", status_code=502)

    def map_side(key: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        items = payload.get(key)
        if not isinstance(items, list):
            return rows
        for item in items:
            if not isinstance(item, dict):
                continue
            cid = _safe_coin_id(item.get("id"))
            if not cid:
                continue
            rows.append(
                _pulse_row(
                    coin_id=cid,
                    symbol=str(item.get("symbol") or ""),
                    name=str(item.get("name") or ""),
                    thumb=item.get("image") or item.get("thumb"),
                    market_cap_rank=item.get("market_cap_rank"),
                    metric=_num(item.get("usd_24h_change")),
                    metric_kind="pct_24h",
                    price_usd=_num(item.get("usd")),
                )
            )
            if len(rows) >= PULSE_ROW_LIMIT:
                break
        return rows

    body = {
        "gainers": map_side("top_gainers"),
        "losers": map_side("top_losers"),
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    set_json(cache_key, body, PULSE_TTL_SEC)
    return {**body, "cached": False}


def _fetch_ath_drawdowns() -> dict[str, Any]:
    cache_key = "cg:pulse:ath"
    cached = get_json(cache_key)
    if cached is not None and isinstance(cached.get("rows"), list):
        return {**cached, "cached": True}

    payload = _http_get_json(
        "/coins/markets",
        {
            "vs_currency": "usd",
            "order": "market_cap_desc",
            "per_page": str(PULSE_ATH_UNIVERSE),
            "page": "1",
            "sparkline": "false",
            "price_change_percentage": "24h",
        },
    )
    if not isinstance(payload, list):
        raise CoinGeckoError("Unexpected CoinGecko markets response", status_code=502)

    scored: list[tuple[float, dict[str, Any]]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        cid = _safe_coin_id(item.get("id"))
        if not cid:
            continue
        ath_chg = _num(item.get("ath_change_percentage"))
        if ath_chg is None:
            continue
        scored.append(
            (
                ath_chg,
                _pulse_row(
                    coin_id=cid,
                    symbol=str(item.get("symbol") or ""),
                    name=str(item.get("name") or ""),
                    thumb=item.get("image"),
                    market_cap_rank=item.get("market_cap_rank"),
                    metric=ath_chg,
                    metric_kind="pct_ath",
                    price_usd=_num(item.get("current_price")),
                ),
            )
        )

    # Most negative ATH change first (furthest below all-time high).
    scored.sort(key=lambda t: t[0])
    rows = [row for _, row in scored[:PULSE_ROW_LIMIT]]
    body = {
        "rows": rows,
        "universe": PULSE_ATH_UNIVERSE,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    set_json(cache_key, body, PULSE_TTL_SEC)
    return {**body, "cached": False}


def _fetch_new_coins() -> dict[str, Any]:
    cache_key = "cg:pulse:new"
    cached = get_json(cache_key)
    if cached is not None and isinstance(cached.get("rows"), list):
        return {**cached, "cached": True}

    payload = _http_get_json("/coins/list/new")
    if not isinstance(payload, list):
        raise CoinGeckoError("Unexpected CoinGecko new-coins response", status_code=502)

    rows: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        cid = _safe_coin_id(item.get("id"))
        if not cid:
            continue
        activated = _int_or_none(item.get("activated_at"))
        rows.append(
            _pulse_row(
                coin_id=cid,
                symbol=str(item.get("symbol") or ""),
                name=str(item.get("name") or ""),
                metric=None,
                metric_kind="listed",
                activated_at=activated,
            )
        )
        if len(rows) >= PULSE_ROW_LIMIT:
            break

    # /coins/list/new carries no images; look them up so the rows show coin icons.
    if rows:
        try:
            markets = _http_get_json(
                "/coins/markets",
                {
                    "vs_currency": "usd",
                    "ids": ",".join(r["coin_id"] for r in rows),
                    "per_page": str(len(rows)),
                    "page": "1",
                    "sparkline": "false",
                },
            )
            if isinstance(markets, list):
                images = {
                    m.get("id"): m.get("image")
                    for m in markets
                    if isinstance(m, dict) and m.get("image")
                }
                for r in rows:
                    r["thumb"] = images.get(r["coin_id"]) or r.get("thumb")
        except Exception:  # icons are cosmetic; never fail the tab because of them
            pass

    body = {
        "rows": rows,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    set_json(cache_key, body, PULSE_TTL_SEC)
    return {**body, "cached": False}


def get_market_pulse(tab_raw: object) -> dict[str, Any]:
    """Unified Market Pulse: gainers | losers | ath | new | overview."""
    tab = sanitize_pulse_tab(tab_raw)

    if tab == "overview":
        return _fetch_pulse_overview()

    if tab in ("gainers", "losers"):
        bundle = _fetch_gainers_losers_bundle()
        rows = bundle.get(tab)
        if not isinstance(rows, list):
            rows = []
        return {
            "tab": tab,
            "rows": rows,
            "cached": bool(bundle.get("cached")),
            "fetched_at": bundle.get("fetched_at"),
        }

    if tab == "ath":
        data = _fetch_ath_drawdowns()
        return {
            "tab": tab,
            "rows": data.get("rows") or [],
            "universe": data.get("universe"),
            "cached": bool(data.get("cached")),
            "fetched_at": data.get("fetched_at"),
        }

    data = _fetch_new_coins()
    return {
        "tab": tab,
        "rows": data.get("rows") or [],
        "cached": bool(data.get("cached")),
        "fetched_at": data.get("fetched_at"),
    }


def _fetch_pulse_overview() -> dict[str, Any]:
    cache_key = "cg:pulse:overview"
    cached = get_json(cache_key)
    if cached is not None and isinstance(cached.get("global"), dict):
        out = dict(cached)
        out["cached"] = True
        return out

    global_raw = _http_get_json("/global")
    gdata = global_raw.get("data") if isinstance(global_raw, dict) else None
    if not isinstance(gdata, dict):
        raise CoinGeckoError("Unexpected CoinGecko global response", status_code=502)

    total_mcap = gdata.get("total_market_cap")
    mcap_usd = _usd(total_mcap) if isinstance(total_mcap, dict) else _num(total_mcap)
    mcap_change = _num(gdata.get("market_cap_change_percentage_24h_usd"))
    btc_dom = None
    mcap_pct = gdata.get("market_cap_percentage")
    if isinstance(mcap_pct, dict):
        btc_dom = _num(mcap_pct.get("btc"))

    bundle = _fetch_gainers_losers_bundle()
    gainers = bundle.get("gainers") if isinstance(bundle.get("gainers"), list) else []
    losers = bundle.get("losers") if isinstance(bundle.get("losers"), list) else []

    cats_raw = _http_get_json(
        "/coins/categories",
        {"order": "market_cap_change_24h_desc"},
    )
    top_sectors: list[dict[str, Any]] = []
    if isinstance(cats_raw, list):
        for item in cats_raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            sector_mcap = _num(item.get("market_cap"))
            if sector_mcap is None or sector_mcap < PULSE_SECTOR_MIN_MCAP_USD:
                continue
            top_sectors.append(
                {
                    "id": str(item.get("id") or "")[:80] or None,
                    "name": name[:80],
                    "market_cap_change_24h": _num(
                        item.get("market_cap_change_24h")
                        or item.get("market_cap_change_percentage_24h")
                    ),
                    "market_cap": _num(item.get("market_cap")),
                }
            )
            if len(top_sectors) >= PULSE_OVERVIEW_TOP:
                break

    body = {
        "tab": "overview",
        "global": {
            "total_market_cap_usd": mcap_usd,
            "market_cap_change_percentage_24h": mcap_change,
            "btc_dominance_pct": btc_dom,
        },
        "top_gainers": gainers[:PULSE_OVERVIEW_TOP],
        "top_losers": losers[:PULSE_OVERVIEW_TOP],
        "top_sectors": top_sectors,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    set_json(cache_key, body, PULSE_TTL_SEC)
    return {**body, "cached": False}


def sanitize_dex_network(raw: object) -> str:
    network = str(raw or "").strip().lower()
    if network not in DEX_NETWORKS:
        raise CoinGeckoError(
            "network must be one of: solana, eth, base, bsc, arbitrum",
            status_code=400,
        )
    return network


def sanitize_token_address(raw: object, network: str) -> str:
    """Strict address shapes per network family (no free-form injection)."""
    addr = str(raw or "").strip()
    if network in ("eth", "base", "bsc", "arbitrum"):
        if not (addr.startswith("0x") and len(addr) == 42):
            raise CoinGeckoError("invalid EVM token address", status_code=400)
        hexpart = addr[2:]
        if not all(c in "0123456789abcdefABCDEF" for c in hexpart):
            raise CoinGeckoError("invalid EVM token address", status_code=400)
        return "0x" + hexpart.lower()
    # Solana base58-ish: alphanumeric, typical mint length.
    if not (32 <= len(addr) <= 44):
        raise CoinGeckoError("invalid Solana token address", status_code=400)
    if not all(c.isalnum() for c in addr):
        raise CoinGeckoError("invalid Solana token address", status_code=400)
    # Reject characters outside base58 alphabet loosely (no 0 O I l).
    forbidden = set("0OIl")
    if any(c in forbidden for c in addr):
        raise CoinGeckoError("invalid Solana token address", status_code=400)
    return addr


def _parse_platforms(raw_platforms: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(raw_platforms, dict):
        return out
    for platform, contract in raw_platforms.items():
        if not platform or not isinstance(contract, str):
            continue
        contract = contract.strip()
        if not contract:
            continue
        out[str(platform)] = contract
    return out


def _fetch_coin_platforms(coin_id: str) -> dict[str, Any]:
    cache_key = f"cg:platforms:{coin_id}"
    cached = get_json(cache_key)
    if cached is not None and isinstance(cached.get("platforms"), dict):
        return cached

    payload = _http_get_json(
        f"/coins/{urllib.parse.quote(coin_id, safe='')}",
        {
            "localization": "false",
            "tickers": "false",
            "market_data": "false",
            "community_data": "false",
            "developer_data": "false",
            "sparkline": "false",
        },
    )
    if not isinstance(payload, dict):
        raise CoinGeckoError("Unexpected CoinGecko coin response", status_code=502)

    platforms = _parse_platforms(payload.get("platforms"))
    body = {
        "coin_id": coin_id,
        "symbol": str(payload.get("symbol") or "").upper(),
        "name": str(payload.get("name") or ""),
        "image": None,
        "platforms": platforms,
    }
    image = payload.get("image")
    if isinstance(image, dict):
        body["image"] = image.get("small") or image.get("thumb")
    set_json(cache_key, body, PLATFORMS_TTL_SEC)
    return body


def _resolve_token_on_network(
    coin_id: str, preferred_network: str
) -> tuple[str, str, dict[str, Any]]:
    """Return (network, token_address, coin_meta) strictly on preferred_network."""
    meta = _fetch_coin_platforms(coin_id)
    platforms: dict[str, str] = meta.get("platforms") or {}

    wrapped = _NATIVE_WRAPPED.get(coin_id)
    if wrapped and preferred_network == wrapped[0]:
        return wrapped[0], wrapped[1], meta

    for platform, contract in platforms.items():
        net = _PLATFORM_TO_NETWORK.get(platform)
        if net != preferred_network:
            continue
        try:
            return net, sanitize_token_address(contract, net), meta
        except CoinGeckoError:
            continue

    raise CoinGeckoError(
        f"No DEX contract for {coin_id} on {preferred_network}",
        status_code=404,
    )


def _parse_fee_pct(name: str, attrs: dict[str, Any]) -> float | None:
    raw = attrs.get("pool_fee_percentage")
    fee = _num(raw)
    if fee is not None:
        return fee
    # Uni-style names often end with "0.05%" / "1%".
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", name or "")
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def sanitize_dex_sort(raw: object) -> str:
    mode = str(raw or "volume").strip().lower()
    if mode not in DEX_SORT_MODES:
        raise CoinGeckoError("sort must be volume or tvl", status_code=400)
    return mode


def _included_index(included: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(included, list):
        return out
    for item in included:
        if not isinstance(item, dict):
            continue
        iid = item.get("id")
        itype = item.get("type")
        if iid and itype:
            out[f"{itype}:{iid}"] = item
    return out


def _token_cg_id(index: dict[str, dict[str, Any]], rel_block: Any) -> str | None:
    if not isinstance(rel_block, dict):
        return None
    data = rel_block.get("data") if isinstance(rel_block.get("data"), dict) else {}
    tid = data.get("id")
    if not tid:
        return None
    tok = index.get(f"token:{tid}")
    if not tok:
        return None
    attrs = tok.get("attributes") if isinstance(tok.get("attributes"), dict) else {}
    cg = attrs.get("coingecko_coin_id")
    return str(cg) if cg else None


def _normalize_pool_row(item: dict[str, Any], index: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
    rel = item.get("relationships") if isinstance(item.get("relationships"), dict) else {}
    address = attrs.get("address")
    if not isinstance(address, str) or not address:
        return None

    dex_name = None
    dex_rel = rel.get("dex") if isinstance(rel.get("dex"), dict) else {}
    dex_data = dex_rel.get("data") if isinstance(dex_rel.get("data"), dict) else {}
    dex_id = dex_data.get("id")
    if dex_id:
        dex_obj = index.get(f"dex:{dex_id}")
        if dex_obj:
            dattrs = dex_obj.get("attributes") if isinstance(dex_obj.get("attributes"), dict) else {}
            dex_name = dattrs.get("name") or dex_id

    vol = attrs.get("volume_usd")
    vol_h24 = _num(vol.get("h24")) if isinstance(vol, dict) else None
    reserve = _num(attrs.get("reserve_in_usd"))
    vol_tvl = None
    # Ignore dust reserves for ratio — otherwise PumpSwap $0.01 pools explode to 1e9x.
    if (
        vol_h24 is not None
        and reserve is not None
        and reserve >= DEX_MIN_RESERVE_USD
    ):
        vol_tvl = vol_h24 / reserve

    txs = attrs.get("transactions") if isinstance(attrs.get("transactions"), dict) else {}
    txs_h24 = txs.get("h24") if isinstance(txs.get("h24"), dict) else {}
    buys = _int_or_none(txs_h24.get("buys"))
    sells = _int_or_none(txs_h24.get("sells"))

    base_cg = _token_cg_id(index, rel.get("base_token"))
    quote_cg = _token_cg_id(index, rel.get("quote_token"))
    verified = bool(base_cg and quote_cg)

    name = str(attrs.get("name") or "")[:80]
    fee_pct = _parse_fee_pct(name, attrs)

    return {
        "pool_address": address,
        "name": name,
        "dex": str(dex_name or "")[:40] or None,
        "reserve_usd": reserve,
        "volume_24h_usd": vol_h24,
        "vol_tvl": vol_tvl,
        "price_usd": _num(attrs.get("base_token_price_usd") or attrs.get("token_price_usd")),
        "fee_pct": fee_pct,
        "buys_24h": buys,
        "sells_24h": sells,
        "verified": verified,
        "base_coingecko_id": base_cg,
        "quote_coingecko_id": quote_cg,
    }


def _fetch_top_pools(network: str, token_address: str, *, force: bool = False) -> dict[str, Any]:
    # v2: multi-page fetch + dust filtering downstream.
    cache_key = f"cg:dexpools:v2:{network}:{token_address.lower()}"
    if not force:
        cached = get_json(cache_key)
        if cached is not None and isinstance(cached.get("pools"), list):
            return {**cached, "cached": True}

    path = (
        f"/onchain/networks/{urllib.parse.quote(network, safe='')}"
        f"/tokens/{urllib.parse.quote(token_address, safe='')}/pools"
    )
    pools: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(1, DEX_POOL_PAGES + 1):
        payload = _http_get_json(
            path,
            {
                "include": "base_token,quote_token,dex",
                "sort": "h24_volume_usd_desc",
                "page": str(page),
            },
        )
        if not isinstance(payload, dict):
            raise CoinGeckoError("Unexpected onchain pools response", status_code=502)

        index = _included_index(payload.get("included"))
        data = payload.get("data")
        if not isinstance(data, list) or not data:
            break
        for item in data:
            if not isinstance(item, dict):
                continue
            row = _normalize_pool_row(item, index)
            if not row:
                continue
            addr = str(row.get("pool_address") or "")
            if not addr or addr in seen:
                continue
            seen.add(addr)
            pools.append(row)

    body = {
        "network": network,
        "token_address": token_address,
        "pools": pools,
        "pages_fetched": DEX_POOL_PAGES,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    set_json(cache_key, body, DEX_LIQUIDITY_TTL_SEC)
    return {**body, "cached": False}


def _apply_pool_view(
    pools: list[dict[str, Any]],
    *,
    verified_only: bool,
    sort_by: str,
    min_reserve_usd: float = DEX_MIN_RESERVE_USD,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for p in pools:
        reserve = p.get("reserve_usd")
        try:
            reserve_f = float(reserve) if reserve is not None else 0.0
        except (TypeError, ValueError):
            reserve_f = 0.0
        if reserve_f < min_reserve_usd:
            continue
        if verified_only and not p.get("verified"):
            continue
        rows.append(p)
    if sort_by == "tvl":
        rows.sort(key=lambda p: float(p.get("reserve_usd") or 0), reverse=True)
    else:
        rows.sort(key=lambda p: float(p.get("volume_24h_usd") or 0), reverse=True)
    return rows[:DEX_DISPLAY_LIMIT]


def get_dex_liquidity(
    *,
    coin_id_raw: object | None = None,
    symbol_raw: object | None = None,
    network_raw: object = "solana",
    sort_raw: object = "volume",
    verified_only: bool = True,
    fresh: bool = False,
) -> dict[str, Any]:
    """Top DEX pools + liquidity snapshot for a coin on a network."""
    preferred = sanitize_dex_network(network_raw)
    sort_by = sanitize_dex_sort(sort_raw)
    if coin_id_raw is not None and str(coin_id_raw).strip():
        coin_id = sanitize_coin_id(coin_id_raw)
    elif symbol_raw is not None and str(symbol_raw).strip():
        coin_id = resolve_coin_id(symbol_raw)
    else:
        raise CoinGeckoError("symbol or coin_id is required", status_code=400)

    cache_key = f"cg:dexliq:v2:{coin_id}:{preferred}"

    def _load() -> dict[str, Any]:
        network, token_address, meta = _resolve_token_on_network(coin_id, preferred)
        pools_payload = _fetch_top_pools(network, token_address, force=fresh)
        return {
            "coin_id": coin_id,
            "symbol": meta.get("symbol") or "",
            "name": meta.get("name") or "",
            "image": meta.get("image"),
            "network": network,
            "token_address": token_address,
            "pools": pools_payload.get("pools") or [],
            "fetched_at": pools_payload.get("fetched_at")
            or datetime.now(timezone.utc).isoformat(),
        }

    if fresh:
        body = _load()
        set_json(cache_key, body, DEX_LIQUIDITY_TTL_SEC)
        cached = False
    else:
        body, cached = get_or_load_json(cache_key, DEX_LIQUIDITY_TTL_SEC, _load)

    view = _apply_pool_view(
        list(body.get("pools") or []),
        verified_only=verified_only,
        sort_by=sort_by,
    )
    total_reserve = 0.0
    total_vol = 0.0
    for p in view:
        if p.get("reserve_usd") is not None:
            total_reserve += float(p["reserve_usd"])
        if p.get("volume_24h_usd") is not None:
            total_vol += float(p["volume_24h_usd"])

    network = str(body.get("network") or preferred)
    token_address = str(body.get("token_address") or "")
    return {
        "coin_id": body.get("coin_id") or coin_id,
        "symbol": body.get("symbol") or "",
        "name": body.get("name") or "",
        "image": body.get("image"),
        "network": network,
        "token_address": token_address,
        "sort": sort_by,
        "verified_only": verified_only,
        "pools": view,
        "pools_reserve_usd": total_reserve if view else None,
        "pools_volume_24h_usd": total_vol if view else None,
        "geckoterminal_token_url": (
            f"https://www.geckoterminal.com/{network}/tokens/{token_address}"
            if token_address
            else None
        ),
        "cached": cached,
        "fetched_at": body.get("fetched_at"),
    }


# ---------------------------------------------------------------------------
# Chat AI helpers (curated payloads; no DB)
# ---------------------------------------------------------------------------


def _circ_total_ratio(circ: float | None, total: float | None) -> float | None:
    if circ is None or total is None or total <= 0:
        return None
    return circ / total


def _unlock_risk_from_ratio(circ_ratio: float | None, locked_share: float | None) -> bool | None:
    if locked_share is not None:
        return locked_share > UNLOCK_RISK_CIRC_RATIO
    if circ_ratio is None:
        return None
    return circ_ratio < UNLOCK_RISK_CIRC_RATIO


def _fetch_supply_breakdown_locked_share(coin_id: str) -> tuple[float | None, str | None]:
    """Return (locked_share 0..1, notes) or (None, None) on miss/error."""
    try:
        raw = _http_get_json(f"/coins/{urllib.parse.quote(coin_id, safe='')}/supply_breakdown")
    except CoinGeckoError:
        return None, None
    if not isinstance(raw, dict):
        return None, None

    supply = raw.get("supply") if isinstance(raw.get("supply"), dict) else {}
    locked = _num(
        raw.get("non_circulating_supply")
        or raw.get("locked_supply")
        or supply.get("non_circulating")
    )
    total = _num(raw.get("total_supply") or supply.get("total"))
    circ = _num(raw.get("circulating_supply") or supply.get("circulating"))
    locked_share: float | None = None
    if locked is not None and total is not None and total > 0:
        locked_share = locked / total
    elif circ is not None and total is not None and total > 0:
        locked_share = 1.0 - (circ / total)

    notes = None
    if locked_share is not None:
        notes = f"supply_breakdown locked_share={locked_share:.4f}"
    return locked_share, notes


def get_asset_profile(
    symbol_raw: object | None = None,
    *,
    coin_id_raw: object | None = None,
) -> dict[str, Any]:
    """Fundamental asset profile for chat (extends Asset Context)."""
    if coin_id_raw is not None and str(coin_id_raw).strip():
        coin_id = sanitize_coin_id(coin_id_raw)
    elif symbol_raw is not None and str(symbol_raw).strip():
        coin_id = resolve_coin_id(symbol_raw)
    else:
        raise CoinGeckoError("symbol or coin_id is required", status_code=400)

    cache_key = f"cg:profile:{coin_id}"
    cached = get_json(cache_key)
    if cached is not None and cached.get("coin_id"):
        out = dict(cached)
        out["cached"] = True
        return out

    ctx = _asset_context_for_coin_id(coin_id)
    mcap = ctx.get("market_cap_usd")
    fdv = ctx.get("fdv_usd")
    fdv_mcap: float | None = None
    try:
        if mcap is not None and fdv is not None and float(mcap) > 0:
            fdv_mcap = float(fdv) / float(mcap)
    except (TypeError, ValueError):
        fdv_mcap = None

    circ = _num(ctx.get("circulating_supply"))
    total = _num(ctx.get("total_supply"))
    circ_ratio = _circ_total_ratio(circ, total)

    locked_share: float | None = None
    supply_notes: str | None = None
    if ctx.get("has_supply_breakdown"):
        locked_share, supply_notes = _fetch_supply_breakdown_locked_share(coin_id)

    unlock_risk = _unlock_risk_from_ratio(circ_ratio, locked_share)

    body = {
        "coin_id": ctx.get("coin_id") or coin_id,
        "symbol": ctx.get("symbol") or "",
        "name": ctx.get("name") or "",
        "price_usd": ctx.get("price_usd"),
        "market_cap_usd": mcap,
        "fdv_usd": fdv,
        "fdv_mcap_ratio": fdv_mcap,
        "pct_from_ath": ctx.get("ath_change_percentage"),
        "categories": list(ctx.get("categories") or []),
        "circulating_supply": circ,
        "total_supply": total,
        "circ_total_ratio": circ_ratio,
        "unlock_risk": unlock_risk,
        "supply_notes": supply_notes,
        "market_cap_rank": ctx.get("market_cap_rank"),
        "price_change_percentage_24h": ctx.get("price_change_percentage_24h"),
        "fetched_at": ctx.get("fetched_at") or datetime.now(timezone.utc).isoformat(),
    }
    set_json(cache_key, body, PROFILE_TTL_SEC)
    return {**body, "cached": False}


def _parse_ts(raw: object, *, label: str) -> int:
    """Parse UNIX seconds/ms or ISO-8601 → UNIX seconds."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise CoinGeckoError(f"{label} is required", status_code=400)
    if isinstance(raw, (int, float)):
        ts = float(raw)
        if ts > 1e12:  # ms
            ts = ts / 1000.0
        return int(ts)
    s = str(raw).strip()
    if re.fullmatch(r"-?\d+(\.\d+)?", s):
        ts = float(s)
        if ts > 1e12:
            ts = ts / 1000.0
        return int(ts)
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError as exc:
        raise CoinGeckoError(
            f"{label} must be UNIX timestamp or ISO-8601 datetime",
            status_code=400,
        ) from exc


def _series_change_and_peaks(
    prices: list[Any],
) -> tuple[float | None, float | None, float | None]:
    """Return (change_pct, peak_up_pct, peak_down_pct) vs first price."""
    pts: list[float] = []
    for p in prices:
        if not isinstance(p, (list, tuple)) or len(p) < 2:
            continue
        v = _num(p[1])
        if v is not None:
            pts.append(v)
    if len(pts) < 2:
        return None, None, None
    start = pts[0]
    if start == 0:
        return None, None, None
    end = pts[-1]
    change = ((end - start) / start) * 100.0
    hi = max(pts)
    lo = min(pts)
    peak_up = ((hi - start) / start) * 100.0
    peak_down = ((lo - start) / start) * 100.0
    return change, peak_up, peak_down


def _volume_spike(volumes: list[Any]) -> float | None:
    vals: list[float] = []
    for row in volumes:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        v = _num(row[1])
        if v is not None and v >= 0:
            vals.append(v)
    if len(vals) < 3:
        return None
    ordered = sorted(vals)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        median = ordered[mid]
    else:
        median = (ordered[mid - 1] + ordered[mid]) / 2.0
    if median <= 0:
        return None
    return max(vals) / median


def _fetch_market_chart_range(coin_id: str, start_ts: int, end_ts: int) -> dict[str, Any]:
    payload = _http_get_json(
        f"/coins/{urllib.parse.quote(coin_id, safe='')}/market_chart/range",
        {
            "vs_currency": "usd",
            "from": str(start_ts),
            "to": str(end_ts),
        },
    )
    if not isinstance(payload, dict):
        raise CoinGeckoError("Unexpected market_chart/range response", status_code=502)
    return payload


CHART_RANGE_TTL_SEC = 86_400.0
CHART_RANGE_INTERVALS = frozenset({"hourly", "daily"})


def get_market_chart_range_cached(
    coin_id_raw: object,
    start_ts: int,
    end_ts: int,
    interval: str,
) -> list[tuple[int, float]]:
    """Historical [(ms, price_usd)] for a closed window; cached ~1 day (history is immutable)."""
    coin_id = sanitize_coin_id(coin_id_raw)
    if interval not in CHART_RANGE_INTERVALS:
        raise CoinGeckoError("interval must be hourly or daily", status_code=400)
    start_ts = int(start_ts)
    end_ts = int(end_ts)
    if end_ts <= start_ts:
        raise CoinGeckoError("end_ts must be greater than start_ts", status_code=400)

    cache_key = f"cg:mcr:{coin_id}:{start_ts}:{end_ts}:{interval}"

    def _load() -> dict[str, Any]:
        payload = _http_get_json(
            f"/coins/{urllib.parse.quote(coin_id, safe='')}/market_chart/range",
            {
                "vs_currency": "usd",
                "from": str(start_ts),
                "to": str(end_ts),
                "interval": interval,
            },
        )
        prices = payload.get("prices") if isinstance(payload, dict) else None
        points: list[list[float]] = []
        if isinstance(prices, list):
            for row in prices:
                if not isinstance(row, (list, tuple)) or len(row) < 2:
                    continue
                ts = _num(row[0])
                px = _num(row[1])
                if ts is None or px is None or px <= 0:
                    continue
                points.append([int(ts), px])
        return {"prices": points}

    body, _cached = get_or_load_json(cache_key, CHART_RANGE_TTL_SEC, _load)
    out: list[tuple[int, float]] = []
    for row in body.get("prices") or []:
        try:
            out.append((int(row[0]), float(row[1])))
        except (TypeError, ValueError, IndexError):
            continue
    return out


def get_trade_market_context(
    *,
    symbol_raw: object | None = None,
    coin_id_raw: object | None = None,
    start_ts_raw: object = None,
    end_ts_raw: object = None,
) -> dict[str, Any]:
    """Token vs BTC performance over a trade window (max 90d)."""
    if coin_id_raw is not None and str(coin_id_raw).strip():
        coin_id = sanitize_coin_id(coin_id_raw)
    elif symbol_raw is not None and str(symbol_raw).strip():
        coin_id = resolve_coin_id(symbol_raw)
    else:
        raise CoinGeckoError("symbol or coin_id is required", status_code=400)

    start_ts = _parse_ts(start_ts_raw, label="start_ts")
    end_ts = _parse_ts(end_ts_raw, label="end_ts")
    if end_ts <= start_ts:
        raise CoinGeckoError("end_ts must be greater than start_ts", status_code=400)
    span_sec = end_ts - start_ts
    if span_sec > TRADE_CONTEXT_MAX_DAYS * 86_400:
        raise CoinGeckoError(
            f"trade window must be <= {TRADE_CONTEXT_MAX_DAYS} days",
            status_code=400,
        )

    cache_key = f"cg:trade_ctx:{coin_id}:{start_ts}:{end_ts}"
    cached = get_json(cache_key)
    if cached is not None and cached.get("coin_id"):
        out = dict(cached)
        out["cached"] = True
        return out

    token_chart = _fetch_market_chart_range(coin_id, start_ts, end_ts)
    btc_chart = _fetch_market_chart_range("bitcoin", start_ts, end_ts)

    token_prices = token_chart.get("prices") if isinstance(token_chart.get("prices"), list) else []
    btc_prices = btc_chart.get("prices") if isinstance(btc_chart.get("prices"), list) else []
    token_vols = (
        token_chart.get("total_volumes")
        if isinstance(token_chart.get("total_volumes"), list)
        else []
    )

    token_change, peak_up, peak_down = _series_change_and_peaks(token_prices)
    btc_change, _, _ = _series_change_and_peaks(btc_prices)
    vol_spike = _volume_spike(token_vols)

    body = {
        "coin_id": coin_id,
        "start_ts": start_ts,
        "end_ts": end_ts,
        "token_change_pct": token_change,
        "btc_change_pct": btc_change,
        "peak_up_pct": peak_up,
        "peak_down_pct": peak_down,
        "volume_spike": vol_spike,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    set_json(cache_key, body, TRADE_CONTEXT_TTL_SEC)
    return {**body, "cached": False}


def get_dex_liquidity_check(
    *,
    coin_id_raw: object | None = None,
    symbol_raw: object | None = None,
    network_raw: object = "solana",
    sort_raw: object = "volume",
    verified_only: bool = True,
) -> dict[str, Any]:
    """DEX depth check for chat: top-3 pools + thin/gap flags."""
    liq = get_dex_liquidity(
        coin_id_raw=coin_id_raw,
        symbol_raw=symbol_raw,
        network_raw=network_raw,
        sort_raw=sort_raw,
        verified_only=verified_only,
        fresh=False,
    )
    pools = list(liq.get("pools") or [])[:DEX_CHECK_POOL_LIMIT]
    reserve = liq.get("pools_reserve_usd")
    try:
        reserve_f = float(reserve) if reserve is not None else 0.0
    except (TypeError, ValueError):
        reserve_f = 0.0
    # Recompute reserve for top-3 only when full view had more pools.
    top_reserve = 0.0
    for p in pools:
        if p.get("reserve_usd") is not None:
            top_reserve += float(p["reserve_usd"])
    # Prefer total filtered view reserve (same as widget) for thin flag.
    thin_basis = reserve_f if reserve is not None else top_reserve
    is_thin = thin_basis < DEX_THIN_LIQUIDITY_USD

    cg_price: float | None = None
    try:
        ctx = _asset_context_for_coin_id(str(liq.get("coin_id") or ""))
        cg_price = _num(ctx.get("price_usd"))
    except CoinGeckoError:
        cg_price = None

    dex_price = None
    if pools:
        dex_price = _num(pools[0].get("price_usd"))
    gap: float | None = None
    if cg_price is not None and cg_price > 0 and dex_price is not None:
        gap = ((dex_price - cg_price) / cg_price) * 100.0

    return {
        "coin_id": liq.get("coin_id"),
        "symbol": liq.get("symbol") or "",
        "name": liq.get("name") or "",
        "network": liq.get("network"),
        "token_address": liq.get("token_address"),
        "pools": pools,
        "pools_reserve_usd": reserve if reserve is not None else top_reserve,
        "pools_volume_24h_usd": liq.get("pools_volume_24h_usd"),
        "is_thin_liquidity": is_thin,
        "thin_threshold_usd": DEX_THIN_LIQUIDITY_USD,
        "cex_dex_gap_pct": gap,
        "cg_price_usd": cg_price,
        "dex_price_usd": dex_price,
        "geckoterminal_token_url": liq.get("geckoterminal_token_url"),
        "cached": bool(liq.get("cached")),
        "fetched_at": liq.get("fetched_at"),
    }


def coingecko_verify(
    *,
    kind_raw: object,
    coin_id_raw: object | None = None,
) -> dict[str, Any]:
    """Whitelist escape hatch: kind=coin|global only."""
    kind = str(kind_raw or "").strip().lower()
    if kind not in ("coin", "global"):
        raise CoinGeckoError(
            "coingecko_verify kind must be 'coin' or 'global'",
            status_code=400,
        )

    if kind == "global":
        cache_key = "cg:verify:global"
        cached = get_json(cache_key)
        if cached is not None and isinstance(cached.get("global"), dict):
            out = dict(cached)
            out["cached"] = True
            return out
        raw = _http_get_json("/global")
        gdata = raw.get("data") if isinstance(raw, dict) else None
        if not isinstance(gdata, dict):
            raise CoinGeckoError("Unexpected CoinGecko global response", status_code=502)
        total_mcap = gdata.get("total_market_cap")
        mcap_pct = gdata.get("market_cap_percentage")
        body = {
            "kind": "global",
            "global": {
                "total_market_cap_usd": (
                    _usd(total_mcap) if isinstance(total_mcap, dict) else _num(total_mcap)
                ),
                "market_cap_change_percentage_24h": _num(
                    gdata.get("market_cap_change_percentage_24h_usd")
                ),
                "btc_dominance_pct": (
                    _num(mcap_pct.get("btc")) if isinstance(mcap_pct, dict) else None
                ),
                "active_cryptocurrencies": _int_or_none(gdata.get("active_cryptocurrencies")),
            },
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
        set_json(cache_key, body, PULSE_TTL_SEC)
        return {**body, "cached": False}

    if coin_id_raw is None or not str(coin_id_raw).strip():
        raise CoinGeckoError("coin_id is required when kind=coin", status_code=400)
    coin_id = sanitize_coin_id(coin_id_raw)
    ctx = _asset_context_for_coin_id(coin_id)
    return {
        "kind": "coin",
        "coin_id": ctx.get("coin_id") or coin_id,
        "symbol": ctx.get("symbol") or "",
        "name": ctx.get("name") or "",
        "price_usd": ctx.get("price_usd"),
        "market_cap_usd": ctx.get("market_cap_usd"),
        "fdv_usd": ctx.get("fdv_usd"),
        "pct_from_ath": ctx.get("ath_change_percentage"),
        "categories": list(ctx.get("categories") or []),
        "price_change_percentage_24h": ctx.get("price_change_percentage_24h"),
        "cached": bool(ctx.get("cached")),
        "fetched_at": ctx.get("fetched_at"),
    }
