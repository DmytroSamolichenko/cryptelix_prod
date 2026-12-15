"""Alpha vs BTC: horizon pick, math, statuses (market data mocked)."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import alpha_beta_service as ab
from chat_service import _alpha_block


def _series(betas: float, n: int = 60, step: int = 3_600_000) -> tuple[dict[int, float], dict[int, float]]:
    btc: dict[int, float] = {}
    coin: dict[int, float] = {}
    b = c = 100.0
    for i in range(n):
        r = 0.01 * math.sin(i * 1.7)
        b *= math.exp(r)
        c *= math.exp(betas * r)
        btc[i * step] = b
        coin[i * step] = c
    return coin, btc


def _trade(**kw):
    opened = datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc)
    base = dict(
        id="t1",
        date=opened,
        closed_at=opened + timedelta(hours=3),
        entry_price=100,
        exit_price=102,
        side="Long",
        pair="SOL/USDT",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _ctx() -> ab._Ctx:
    return ab._Ctx(beta_cache={}, coin_ids={})


NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def test_pick_horizon_buckets() -> None:
    assert ab.pick_horizon(timedelta(minutes=1)) is None
    assert ab.pick_horizon(timedelta(minutes=10)).beta_interval == "1m"
    h = ab.pick_horizon(timedelta(minutes=30))
    assert (h.label, h.beta_interval, h.source) == ("scalp", "5m", "binance")
    assert ab.pick_horizon(timedelta(hours=5)).label == "intraday"
    h = ab.pick_horizon(timedelta(days=3))
    assert (h.label, h.source, h.beta_interval) == ("swing", "coingecko", "hourly")
    h = ab.pick_horizon(timedelta(days=40))
    assert (h.label, h.beta_interval, h.btc_interval) == ("position", "daily", "1d")
    assert ab.pick_horizon(timedelta(days=700)).btc_interval == "1w"


def test_side_and_trade_return() -> None:
    assert ab.side_sign("Long") == 1
    assert ab.side_sign("buy") == 1
    assert ab.side_sign("Short") == -1
    assert ab.trade_return_pct(100, 110, 1) == pytest.approx(10.0)
    assert ab.trade_return_pct(100, 110, -1) == pytest.approx(-10.0)
    assert ab.trade_return_pct(0, 110, 1) is None


@pytest.mark.parametrize(
    "pair,expected",
    [
        ("SOL/USDT", "SOL"),
        ("SOL/USDT:USDT", "SOL"),
        ("SOL/USD:SOL", "SOL"),
        ("SOLUSDT", "SOL"),
        ("SOLUSD", "SOL"),
        ("eth-usdc", "ETH"),
        ("", None),
    ],
)
def test_base_asset(pair: str, expected: str | None) -> None:
    assert ab.base_asset(pair) == expected


def test_ols_beta_recovers_slope() -> None:
    coin, btc = _series(1.5)
    beta, r2, n = ab.ols_beta(coin, btc)
    assert n == 59
    assert beta == pytest.approx(1.5, rel=1e-6)
    assert r2 == pytest.approx(1.0, rel=1e-6)


def test_ols_beta_needs_min_points() -> None:
    coin, btc = _series(1.2, n=20)
    assert ab.ols_beta(coin, btc) == (None, None, 19)


def test_window_return_uses_bar_open_and_close() -> None:
    candles = [
        {"open_time_ms": 0, "open": 100, "close": 101},
        {"open_time_ms": 60, "open": 101, "close": 103},
        {"open_time_ms": 120, "open": 103, "close": 110},
    ]
    assert ab.window_return(candles, 10, 70) == pytest.approx(3.0)


def test_compute_alpha_short() -> None:
    market, alpha = ab.compute_alpha(-0.068, -1, 1.12, -0.563)
    assert market == pytest.approx(0.63056)
    assert alpha == pytest.approx(-0.69856)


def test_status_btc_pair_and_stable_and_short() -> None:
    t = _trade(pair="BTC/USDT")
    ab.compute_trade_alpha(t, _ctx(), NOW)
    assert t.alpha_status == "btc_pair"
    assert t.trade_return_pct == pytest.approx(2.0)
    assert t.alpha_pct is None

    t = _trade(pair="USDC/USDT")
    ab.compute_trade_alpha(t, _ctx(), NOW)
    assert t.alpha_status == "unsupported"

    t = _trade(closed_at=_trade().date + timedelta(seconds=30))
    ab.compute_trade_alpha(t, _ctx(), NOW)
    assert t.alpha_status == "too_short"
    assert t.alpha_version == ab.ALPHA_VERSION
    assert t.alpha_computed_at == NOW


def test_ok_intraday_with_mocked_binance(monkeypatch: pytest.MonkeyPatch) -> None:
    coin, btc = _series(2.0, n=80, step=900_000)

    def fake_candles(symbol, interval, start_ms, end_ms, limit):
        if limit < 100:
            return [
                {"open_time_ms": start_ms, "open": 100, "close": 100},
                {"open_time_ms": end_ms, "open": 100, "close": 101},
            ]
        src = btc if symbol == "BTCUSDT" else coin
        return [{"open_time_ms": k, "open": v, "close": v} for k, v in src.items()]

    monkeypatch.setattr(ab, "_binance_candles", fake_candles)
    t = _trade(side="Long", entry_price=100, exit_price=103)
    ab.compute_trade_alpha(t, _ctx(), NOW)
    assert t.alpha_status == "ok"
    assert t.alpha_horizon == "intraday"
    assert t.beta == pytest.approx(2.0, rel=1e-6)
    assert t.btc_return_pct == pytest.approx(1.0)
    assert t.market_return_pct == pytest.approx(2.0)
    assert t.alpha_pct == pytest.approx(1.0)


def test_low_quality_when_r2_small(monkeypatch: pytest.MonkeyPatch) -> None:
    btc = {i * 900_000: 100 * math.exp(0.01 * math.sin(i * 1.7)) for i in range(80)}
    coin = {i * 900_000: 100 * math.exp(0.01 * math.cos(i * 0.9 + 1)) for i in range(80)}

    def fake_candles(symbol, interval, start_ms, end_ms, limit):
        if limit < 100:
            return [{"open_time_ms": start_ms, "open": 100, "close": 101}]
        src = btc if symbol == "BTCUSDT" else coin
        return [{"open_time_ms": k, "open": v, "close": v} for k, v in src.items()]

    monkeypatch.setattr(ab, "_binance_candles", fake_candles)
    t = _trade()
    ab.compute_trade_alpha(t, _ctx(), NOW)
    assert t.alpha_status == "low_quality"
    assert t.beta_r2 < ab.LOW_QUALITY_R2


def test_swing_uses_coingecko_and_caches_beta(monkeypatch: pytest.MonkeyPatch) -> None:
    coin, btc = _series(1.3, n=200)
    calls: list[str] = []

    def fake_cg(coin_id, start_ts, end_ts, interval):
        calls.append(coin_id)
        assert interval == "hourly"
        assert end_ts % 86_400 == 0
        return btc if coin_id == "bitcoin" else coin

    monkeypatch.setattr(ab, "_cg_series", fake_cg)
    monkeypatch.setattr(ab, "resolve_coin_id", lambda s: "solana")
    monkeypatch.setattr(ab, "_btc_window_return", lambda h, o, c: 2.0)

    ctx = _ctx()
    opened = datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc)
    for _ in range(2):
        t = _trade(date=opened, closed_at=opened + timedelta(days=3), exit_price=105)
        ab.compute_trade_alpha(t, ctx, NOW)
        assert t.alpha_status == "ok"
        assert t.alpha_source == "coingecko"
        assert t.alpha_pct == pytest.approx(5.0 - 1.3 * 2.0, rel=1e-6)
    assert calls == ["solana", "bitcoin"]


def test_no_data_and_transient(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_data(*_a, **_k):
        raise ab._NoData("missing")

    monkeypatch.setattr(ab, "_binance_candles", no_data)
    t = _trade()
    ab.compute_trade_alpha(t, _ctx(), NOW)
    assert t.alpha_status == "no_data"

    def transient(*_a, **_k):
        raise ab._Transient("429")

    monkeypatch.setattr(ab, "_binance_candles", transient)
    t = _trade(alpha_status=None, alpha_computed_at=None)
    with pytest.raises(ab._Transient):
        ab.compute_trade_alpha(t, _ctx(), NOW)
    assert t.alpha_computed_at is None


def test_alpha_block_skips_low_quality() -> None:
    rows = [
        SimpleNamespace(alpha_horizon="intraday", alpha_status="ok", alpha_pct=1.0, market_return_pct=0.5),
        SimpleNamespace(alpha_horizon="intraday", alpha_status="ok", alpha_pct=-0.5, market_return_pct=0.1),
        SimpleNamespace(alpha_horizon="intraday", alpha_status="low_quality", alpha_pct=9.0, market_return_pct=0.0),
        SimpleNamespace(alpha_horizon="swing", alpha_status="low_quality", alpha_pct=1.0, market_return_pct=0.0),
        SimpleNamespace(alpha_horizon=None, alpha_status=None, alpha_pct=None, market_return_pct=None),
    ]
    text = "\n".join(_alpha_block(rows))
    assert "[intraday] trades=2 avg_alpha=+0.250%" in text
    assert "alpha_positive_share=50%" in text
    assert "low_quality_excluded=1" in text
    assert "[swing] only low-R² trades (1)" in text
    assert _alpha_block([]) == []
