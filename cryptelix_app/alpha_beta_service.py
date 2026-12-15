"""Per-trade alpha vs BTC with a beta matched to the trade's holding horizon.

alpha = R_trade - s * beta * R_btc, where R_trade is the side-adjusted price
return (no leverage, no fees) and beta is an OLS slope of coin log-returns on
BTC log-returns in a window that ends before entry. Short holds use Binance
bars; swing/position holds use CoinGecko history. Values are persisted on
`trades` and filled in the background, like MFE/MAE.
"""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

from binance_market_service import BinanceMarketError, get_klines
from coingecko_service import CoinGeckoError, get_market_chart_range_cached, resolve_coin_id
from database import SessionLocal
from models import Trade

logger = logging.getLogger("cryptelix")

ALPHA_VERSION = 1
MIN_POINTS = 30
LOW_QUALITY_R2 = 0.2
MIN_DURATION = timedelta(minutes=2)
BINANCE_BETA_BARS = 500
BINANCE_MAX_LIMIT = 500
FILL_BATCH_LIMIT = 200
COMMIT_EVERY = 25

_MS = 1000
_HOUR_MS = 3_600_000
_DAY_MS = 86_400_000

STABLE_BASES = frozenset({"USDT", "USDC", "FDUSD", "DAI", "BUSD", "TUSD", "USD", "USDE", "PYUSD"})
_QUOTES = ("USDT", "USDC", "FDUSD", "BUSD", "TUSD", "USD", "BTC", "ETH", "BNB", "EUR", "TRY")

_BAR_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": _HOUR_MS,
    "4h": 4 * _HOUR_MS,
    "1d": _DAY_MS,
    "1w": 7 * _DAY_MS,
}


@dataclass(frozen=True)
class Horizon:
    label: str  # stored alpha_horizon
    source: str  # binance | coingecko
    beta_interval: str  # Binance bar or CoinGecko hourly/daily
    beta_lookback: timedelta | None  # CoinGecko only; Binance uses BINANCE_BETA_BARS
    btc_interval: str  # Binance bar for the trade-window BTC return


def pick_horizon(duration: timedelta) -> Horizon | None:
    """Beta scale grows with holding time; None means too short to measure."""
    if duration < MIN_DURATION:
        return None
    if duration < timedelta(minutes=15):
        return Horizon("scalp", "binance", "1m", None, "1m")
    if duration < timedelta(hours=1):
        return Horizon("scalp", "binance", "5m", None, "5m")
    if duration < timedelta(hours=24):
        return Horizon("intraday", "binance", "15m", None, "15m")
    if duration < timedelta(days=14):
        return Horizon("swing", "coingecko", "hourly", timedelta(days=30), "1h")
    days = duration.total_seconds() / 86_400.0
    return Horizon(
        "position",
        "coingecko",
        "daily",
        timedelta(days=90),
        "1d" if days <= BINANCE_MAX_LIMIT - 2 else "1w",
    )


def side_sign(side: object) -> int:
    """+1 for long/buy, -1 for short/sell (same rule as MFE/MAE)."""
    return -1 if str(side or "").strip().lower().startswith("s") else 1


def trade_return_pct(entry: float, exit_: float, sign: int) -> float | None:
    if entry is None or exit_ is None or entry <= 0 or exit_ <= 0:
        return None
    return sign * (exit_ - entry) / entry * 100.0


def base_asset(pair: object) -> str | None:
    """SOL/USDT, SOL/USDT:USDT, SOL/USD:SOL, SOLUSDT → SOL."""
    raw = str(pair or "").strip().upper()
    if not raw:
        return None
    raw = raw.split(":", 1)[0]
    if "/" in raw:
        base = raw.split("/", 1)[0]
    else:
        for ch in ("-", "_", " "):
            raw = raw.replace(ch, "")
        base = raw
        for quote in _QUOTES:
            if raw.endswith(quote) and len(raw) > len(quote):
                base = raw[: -len(quote)]
                break
    base = base.strip()
    if not base or not base.isalnum():
        return None
    return base


def ols_beta(
    coin: dict[int, float],
    btc: dict[int, float],
) -> tuple[float | None, float | None, int]:
    """OLS slope of coin log-returns on BTC log-returns over shared buckets → (beta, r2, n)."""
    keys = sorted(k for k in coin.keys() & btc.keys() if coin[k] > 0 and btc[k] > 0)
    xs: list[float] = []
    ys: list[float] = []
    for prev, cur in zip(keys, keys[1:]):
        xs.append(math.log(btc[cur] / btc[prev]))
        ys.append(math.log(coin[cur] / coin[prev]))
    n = len(xs)
    if n < MIN_POINTS:
        return None, None, n
    mx = sum(xs) / n
    my = sum(ys) / n
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    var_x = sum((x - mx) ** 2 for x in xs)
    var_y = sum((y - my) ** 2 for y in ys)
    if var_x <= 0:
        return None, None, n
    beta = cov / var_x
    r2 = (cov * cov) / (var_x * var_y) if var_y > 0 else 0.0
    return beta, min(1.0, max(0.0, r2)), n


def window_return(candles: list[dict], start_ms: int, end_ms: int) -> float | None:
    """% move from the open of the bar containing start to the close of the bar containing end."""
    rows = sorted(
        (c for c in candles if c.get("open_time_ms") is not None),
        key=lambda c: int(c["open_time_ms"]),
    )
    if not rows:
        return None
    start_bar = None
    end_bar = None
    for c in rows:
        open_ms = int(c["open_time_ms"])
        if open_ms <= start_ms:
            start_bar = c
        if open_ms <= end_ms:
            end_bar = c
    if start_bar is None:
        start_bar = rows[0]
    if end_bar is None:
        return None
    try:
        first = float(start_bar["open"])
        last = float(end_bar["close"])
    except (KeyError, TypeError, ValueError):
        return None
    if first <= 0:
        return None
    return (last / first - 1.0) * 100.0


def compute_alpha(r_trade: float, sign: int, beta: float, r_btc: float) -> tuple[float, float]:
    """→ (market_return_pct, alpha_pct)."""
    market = sign * beta * r_btc
    return market, r_trade - market


def status_for_r2(r2: float | None) -> str:
    return "low_quality" if r2 is None or r2 < LOW_QUALITY_R2 else "ok"


# ---------------------------------------------------------------------------
# Data fetch (transient failures leave the row NULL so it is retried later)
# ---------------------------------------------------------------------------


class _Transient(Exception):
    """Rate limit / network / missing key — retry on a later fill."""


class _NoData(Exception):
    """The market simply has no usable series for this trade."""


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _floor_ms(ms: int, step: int) -> int:
    return ms - (ms % step)


def _binance_candles(symbol: str, interval: str, start_ms: int, end_ms: int, limit: int) -> list[dict]:
    try:
        payload = get_klines(
            symbol,
            interval=interval,
            limit=limit,
            start_time_ms=start_ms,
            end_time_ms=end_ms,
        )
    except BinanceMarketError as exc:
        if "HTTP 400" in str(exc):
            raise _NoData(str(exc)) from exc
        raise _Transient(str(exc)) from exc
    candles = list(payload.get("candles") or [])
    if not candles:
        raise _NoData(f"no klines for {symbol}")
    return candles


def _closes_by_bucket(candles: Iterable[dict]) -> dict[int, float]:
    out: dict[int, float] = {}
    for c in candles:
        try:
            out[int(c["open_time_ms"])] = float(c["close"])
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _cg_series(coin_id: str, start_ts: int, end_ts: int, interval: str) -> dict[int, float]:
    try:
        points = get_market_chart_range_cached(coin_id, start_ts, end_ts, interval)
    except CoinGeckoError as exc:
        if exc.status_code in (429, 502, 503):
            raise _Transient(exc.detail) from exc
        raise _NoData(exc.detail) from exc
    bucket = _HOUR_MS if interval == "hourly" else _DAY_MS
    return {_floor_ms(ts, bucket): px for ts, px in points}


@dataclass
class _Ctx:
    """Per-run memo so trades sharing a day/hour reuse the same series."""

    beta_cache: dict[tuple, tuple[float | None, float | None, int]]
    coin_ids: dict[str, str | None]


def _coin_id_for(base: str, ctx: _Ctx) -> str | None:
    if base in ctx.coin_ids:
        return ctx.coin_ids[base]
    try:
        cid = resolve_coin_id(base)
    except CoinGeckoError as exc:
        if exc.status_code in (429, 502, 503):
            raise _Transient(exc.detail) from exc
        cid = None
    ctx.coin_ids[base] = cid
    return cid


def _beta_for(base: str, horizon: Horizon, opened: datetime, ctx: _Ctx) -> tuple[float | None, float | None, int]:
    opened_ms = int(opened.timestamp() * _MS)
    if horizon.source == "binance":
        bar = _BAR_MS[horizon.beta_interval]
        end_ms = _floor_ms(opened_ms, _HOUR_MS)
        key = ("binance", base, horizon.beta_interval, end_ms)
        if key not in ctx.beta_cache:
            start_ms = end_ms - BINANCE_BETA_BARS * bar
            coin = _binance_candles(f"{base}USDT", horizon.beta_interval, start_ms, end_ms, BINANCE_BETA_BARS)
            btc = _binance_candles("BTCUSDT", horizon.beta_interval, start_ms, end_ms, BINANCE_BETA_BARS)
            ctx.beta_cache[key] = ols_beta(_closes_by_bucket(coin), _closes_by_bucket(btc))
        return ctx.beta_cache[key]

    coin_id = _coin_id_for(base, ctx)
    if not coin_id:
        raise _NoData(f"no CoinGecko id for {base}")
    end_ms = _floor_ms(opened_ms, _DAY_MS)
    key = ("coingecko", coin_id, horizon.beta_interval, end_ms)
    if key not in ctx.beta_cache:
        assert horizon.beta_lookback is not None
        end_ts = end_ms // _MS
        start_ts = end_ts - int(horizon.beta_lookback.total_seconds())
        coin = _cg_series(coin_id, start_ts, end_ts, horizon.beta_interval)
        btc = _cg_series("bitcoin", start_ts, end_ts, horizon.beta_interval)
        ctx.beta_cache[key] = ols_beta(coin, btc)
    return ctx.beta_cache[key]


def _btc_window_return(horizon: Horizon, opened: datetime, closed: datetime) -> float | None:
    bar = _BAR_MS[horizon.btc_interval]
    start_ms = _floor_ms(int(opened.timestamp() * _MS), bar)
    end_ms = int(closed.timestamp() * _MS)
    bars = int((end_ms - start_ms) // bar) + 2
    candles = _binance_candles("BTCUSDT", horizon.btc_interval, start_ms, end_ms, min(bars, BINANCE_MAX_LIMIT))
    return window_return(candles, int(opened.timestamp() * _MS), end_ms)


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return None if n != n else n


def _reset(trade: Trade) -> None:
    for col in (
        "alpha_pct",
        "beta",
        "beta_r2",
        "trade_return_pct",
        "btc_return_pct",
        "market_return_pct",
        "alpha_horizon",
        "alpha_source",
    ):
        setattr(trade, col, None)


def _mark(trade: Trade, status: str, now: datetime) -> None:
    trade.alpha_status = status
    trade.alpha_version = ALPHA_VERSION
    trade.alpha_computed_at = now


def compute_trade_alpha(trade: Trade, ctx: _Ctx, now: datetime) -> None:
    """Fill alpha columns on one closed trade. Raises _Transient to leave it pending."""
    _reset(trade)
    opened = _as_utc(trade.date)
    closed = _as_utc(trade.closed_at)
    entry = _to_float(trade.entry_price)
    exit_ = _to_float(trade.exit_price)
    sign = side_sign(trade.side)
    r_trade = trade_return_pct(entry, exit_, sign) if entry and exit_ else None
    base = base_asset(trade.pair)

    if opened is None or closed is None or r_trade is None or base is None or base in STABLE_BASES:
        _mark(trade, "unsupported", now)
        return
    trade.trade_return_pct = r_trade

    if base == "BTC":
        _mark(trade, "btc_pair", now)
        return

    horizon = pick_horizon(closed - opened)
    if horizon is None:
        _mark(trade, "too_short", now)
        return
    trade.alpha_horizon = horizon.label
    trade.alpha_source = horizon.source

    try:
        beta, r2, _n = _beta_for(base, horizon, opened, ctx)
        if beta is None:
            raise _NoData("not enough aligned points")
        r_btc = _btc_window_return(horizon, opened, closed)
        if r_btc is None:
            raise _NoData("no BTC window return")
    except _NoData:
        _mark(trade, "no_data", now)
        return

    market, alpha = compute_alpha(r_trade, sign, beta, r_btc)
    trade.beta = beta
    trade.beta_r2 = r2
    trade.btc_return_pct = r_btc
    trade.market_return_pct = market
    trade.alpha_pct = alpha
    _mark(trade, status_for_r2(r2), now)


# ---------------------------------------------------------------------------
# Background fill
# ---------------------------------------------------------------------------

_inflight: set[int] = set()
_inflight_lock = threading.Lock()


def needs_alpha_fill(trades: Iterable[Trade]) -> bool:
    return any(t.closed_at is not None and t.alpha_computed_at is None for t in trades)


def fill_alpha_beta_for_user(
    user_id: int,
    limit: int = FILL_BATCH_LIMIT,
    *,
    session_factory: Callable = SessionLocal,
) -> int:
    """Persist alpha for closed trades that still lack it. Returns rows written."""
    with _inflight_lock:
        if user_id in _inflight:
            return 0
        _inflight.add(user_id)

    db = session_factory()
    written = 0
    try:
        rows: list[Trade] = (
            db.query(Trade)
            .filter(
                Trade.user_id == user_id,
                Trade.closed_at.isnot(None),
                Trade.alpha_computed_at.is_(None),
            )
            .order_by(Trade.closed_at.desc())
            .limit(limit)
            .all()
        )
        ctx = _Ctx(beta_cache={}, coin_ids={})
        now = datetime.now(timezone.utc)
        for trade in rows:
            try:
                compute_trade_alpha(trade, ctx, now)
            except _Transient as exc:
                _reset(trade)
                logger.info("Alpha fill deferred for trade %s: %s", trade.id, exc)
                continue
            except Exception:
                _reset(trade)
                logger.exception("Alpha compute failed for trade %s", trade.id)
                continue
            written += 1
            if written % COMMIT_EVERY == 0:
                db.commit()
        if written:
            db.commit()
        return written
    except Exception:
        db.rollback()
        logger.exception("Alpha/beta fill failed for user_id=%s", user_id)
        return 0
    finally:
        db.close()
        with _inflight_lock:
            _inflight.discard(user_id)
