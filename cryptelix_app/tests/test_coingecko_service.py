"""CoinGecko asset-context helpers (mocked HTTP, memory cache)."""

from __future__ import annotations

import pytest

import coingecko_service as cg
import ttl_cache


def setup_function() -> None:
    ttl_cache.clear_memory_for_tests()
    ttl_cache._redis_failed = False
    ttl_cache._redis_client = None


def test_resolve_sol_from_map() -> None:
    assert cg.resolve_coin_id("SOL") == "solana"
    assert cg.resolve_coin_id("btc") == "bitcoin"


def test_sanitize_symbol_rejects_bad() -> None:
    assert cg.sanitize_symbol("SOL/USDT") == "SOLUSDT"
    assert cg.sanitize_symbol("pepe2") == "PEPE2"
    assert cg.sanitize_search_query("Bonk100") == "Bonk100"
    with pytest.raises(cg.CoinGeckoError):
        cg.sanitize_search_query("!!!")
    with pytest.raises(cg.CoinGeckoError):
        cg.sanitize_coin_id("../etc/passwd")
    assert cg.sanitize_coin_id("avalanche-2") == "avalanche-2"


def test_search_coins_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COINGECKO_API_KEY", "test-key")
    calls = {"n": 0}

    def fake_http(path: str, params: dict | None = None) -> dict:
        calls["n"] += 1
        assert path == "/search"
        assert params is not None and params["query"].lower() == "sol"
        return {
            "coins": [
                {
                    "id": "solana",
                    "name": "Solana",
                    "symbol": "sol",
                    "market_cap_rank": 5,
                    "thumb": "https://example.com/sol.png",
                }
            ]
        }

    monkeypatch.setattr(cg, "_http_get_json", fake_http)
    first = cg.search_coins("sol")
    second = cg.search_coins("SOL")
    assert first["cached"] is False
    assert second["cached"] is True
    assert first["results"][0]["coin_id"] == "solana"
    assert calls["n"] == 1


def test_sanitize_pulse_tab() -> None:
    assert cg.sanitize_pulse_tab("ATH") == "ath"
    assert cg.sanitize_pulse_tab("overview") == "overview"
    with pytest.raises(cg.CoinGeckoError):
        cg.sanitize_pulse_tab("hack;drop")


def test_market_pulse_gainers_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COINGECKO_API_KEY", "test-key")
    calls = {"n": 0}

    def fake_http(path: str, params: dict | None = None) -> dict:
        calls["n"] += 1
        assert path == "/coins/top_gainers_losers"
        return {
            "top_gainers": [
                {
                    "id": "solana",
                    "symbol": "sol",
                    "name": "Solana",
                    "image": "https://example.com/sol.png",
                    "market_cap_rank": 5,
                    "usd": 140.0,
                    "usd_24h_change": 12.5,
                }
            ],
            "top_losers": [
                {
                    "id": "bitcoin",
                    "symbol": "btc",
                    "name": "Bitcoin",
                    "image": "https://example.com/btc.png",
                    "market_cap_rank": 1,
                    "usd": 90_000.0,
                    "usd_24h_change": -3.2,
                }
            ],
        }

    monkeypatch.setattr(cg, "_http_get_json", fake_http)
    g1 = cg.get_market_pulse("gainers")
    g2 = cg.get_market_pulse("losers")
    assert g1["cached"] is False
    assert g2["cached"] is True  # shared bundle cache
    assert g1["rows"][0]["coin_id"] == "solana"
    assert g2["rows"][0]["coin_id"] == "bitcoin"
    assert calls["n"] == 1


def test_market_pulse_ath_sort(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COINGECKO_API_KEY", "test-key")

    def fake_http(path: str, params: dict | None = None) -> list:
        assert path == "/coins/markets"
        return [
            {
                "id": "near",
                "symbol": "near",
                "name": "NEAR",
                "image": "",
                "market_cap_rank": 30,
                "current_price": 5.0,
                "ath_change_percentage": -40.0,
            },
            {
                "id": "solana",
                "symbol": "sol",
                "name": "Solana",
                "image": "",
                "market_cap_rank": 5,
                "current_price": 140.0,
                "ath_change_percentage": -80.0,
            },
        ]

    monkeypatch.setattr(cg, "_http_get_json", fake_http)
    out = cg.get_market_pulse("ath")
    assert out["rows"][0]["coin_id"] == "solana"
    assert out["rows"][0]["metric"] == -80.0


def test_sanitize_token_address() -> None:
    assert (
        cg.sanitize_token_address(
            "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2", "eth"
        )
        == "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
    )
    with pytest.raises(cg.CoinGeckoError):
        cg.sanitize_token_address("0xgg", "eth")
    with pytest.raises(cg.CoinGeckoError):
        cg.sanitize_token_address("../../../etc/passwd", "solana")


def test_dex_liquidity_pools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COINGECKO_API_KEY", "test-key")

    def fake_http(path: str, params: dict | None = None):
        if path.startswith("/coins/"):
            return {
                "id": "bonk",
                "symbol": "bonk",
                "name": "Bonk",
                "image": {"small": "https://example.com/bonk.png"},
                "platforms": {
                    "solana": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263",
                },
            }
        if "/pools" in path:
            assert params and params.get("include") == "base_token,quote_token,dex"
            assert params.get("sort") == "h24_volume_usd_desc"
            page = int((params or {}).get("page") or "1")
            if page > 1:
                return {"data": [], "included": []}
            return {
                "data": [
                    {
                        "attributes": {
                            "address": "5zpyutJu111111111111111111111111111111111",
                            "name": "Bonk / SOL",
                            "reserve_in_usd": "100000",
                            "volume_usd": {"h24": "50000"},
                            "base_token_price_usd": "0.00002",
                            "transactions": {
                                "h24": {"buys": 10, "sells": 12, "buyers": 5, "sellers": 6}
                            },
                        },
                        "relationships": {
                            "dex": {"data": {"id": "orca", "type": "dex"}},
                            "base_token": {"data": {"id": "tok_bonk", "type": "token"}},
                            "quote_token": {"data": {"id": "tok_sol", "type": "token"}},
                        },
                    },
                    {
                        "attributes": {
                            "address": "DustPool1111111111111111111111111111111111",
                            "name": "Bonk / DUST",
                            "reserve_in_usd": "0.38",
                            "volume_usd": {"h24": "5000000"},
                            "base_token_price_usd": "0.00002",
                            "transactions": {
                                "h24": {"buys": 100, "sells": 100, "buyers": 50, "sellers": 50}
                            },
                        },
                        "relationships": {
                            "dex": {"data": {"id": "orca", "type": "dex"}},
                            "base_token": {"data": {"id": "tok_bonk", "type": "token"}},
                            "quote_token": {"data": {"id": "tok_sol", "type": "token"}},
                        },
                    },
                    {
                        "attributes": {
                            "address": "ScamPool1111111111111111111111111111111111",
                            "name": "Bonk / SCAM",
                            "reserve_in_usd": "9999999",
                            "volume_usd": {"h24": "1"},
                            "base_token_price_usd": "0.00002",
                            "transactions": {
                                "h24": {"buys": 1, "sells": 1, "buyers": 1, "sellers": 1}
                            },
                        },
                        "relationships": {
                            "dex": {"data": {"id": "orca", "type": "dex"}},
                            "base_token": {"data": {"id": "tok_bonk", "type": "token"}},
                            "quote_token": {"data": {"id": "tok_scam", "type": "token"}},
                        },
                    },
                ],
                "included": [
                    {"id": "orca", "type": "dex", "attributes": {"name": "Orca"}},
                    {
                        "id": "tok_bonk",
                        "type": "token",
                        "attributes": {"symbol": "BONK", "coingecko_coin_id": "bonk"},
                    },
                    {
                        "id": "tok_sol",
                        "type": "token",
                        "attributes": {
                            "symbol": "SOL",
                            "coingecko_coin_id": "wrapped-solana",
                        },
                    },
                    {
                        "id": "tok_scam",
                        "type": "token",
                        "attributes": {"symbol": "SCAM", "coingecko_coin_id": None},
                    },
                ],
            }
        raise AssertionError(f"unexpected path {path}")

    monkeypatch.setattr(cg, "_http_get_json", fake_http)
    out = cg.get_dex_liquidity(coin_id_raw="bonk", network_raw="solana")
    assert out["network"] == "solana"
    assert len(out["pools"]) == 1
    assert out["pools"][0]["dex"] == "Orca"
    assert out["pools"][0]["verified"] is True
    assert out["pools"][0]["vol_tvl"] == 0.5
    assert out["pools_reserve_usd"] == 100000.0

    all_pools = cg.get_dex_liquidity(
        coin_id_raw="bonk", network_raw="solana", verified_only=False, sort_raw="tvl"
    )
    assert len(all_pools["pools"]) == 2
    assert all_pools["pools"][0]["name"] == "Bonk / SCAM"  # higher TVL first

    out2 = cg.get_dex_liquidity(coin_id_raw="bonk", network_raw="solana")
    assert out2["cached"] is True

    with pytest.raises(cg.CoinGeckoError) as exc:
        cg.get_dex_liquidity(coin_id_raw="bonk", network_raw="eth")
    assert exc.value.status_code == 404


def test_get_asset_context_by_coin_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COINGECKO_API_KEY", "test-key")

    def fake_fetch(coin_id: str) -> dict:
        return {
            "id": coin_id,
            "symbol": "bonk",
            "name": "Bonk",
            "image": {},
            "market_cap_rank": 50,
            "categories": [],
            "market_data": {
                "current_price": {"usd": 0.00002},
                "price_change_percentage_24h": 1.0,
                "market_cap": {"usd": 1.0},
                "fully_diluted_valuation": {"usd": 1.0},
                "total_volume": {"usd": 1.0},
                "circulating_supply": 1.0,
                "total_supply": 1.0,
                "ath": {"usd": 0.001},
                "ath_change_percentage": {"usd": -50.0},
                "atl": {"usd": 0.000001},
                "high_24h": {"usd": 0.00003},
                "low_24h": {"usd": 0.00001},
            },
        }

    monkeypatch.setattr(cg, "_fetch_coin", fake_fetch)
    out = cg.get_asset_context(coin_id_raw="bonk")
    assert out["coin_id"] == "bonk"
    assert out["cached"] is False


def test_missing_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COINGECKO_API_KEY", raising=False)
    with pytest.raises(cg.CoinGeckoError) as exc:
        cg.get_asset_context("SOL")
    assert exc.value.status_code == 503
    assert "COINGECKO_API_KEY" in exc.value.detail


def test_normalize_coin_payload() -> None:
    raw = {
        "id": "solana",
        "symbol": "sol",
        "name": "Solana",
        "image": {"small": "https://example.com/sol.png"},
        "market_cap_rank": 5,
        "categories": ["Smart Contract Platform", None, "Layer 1 (L1)"],
        "market_data": {
            "current_price": {"usd": 140.5},
            "price_change_percentage_24h": 2.5,
            "market_cap": {"usd": 70_000_000_000},
            "fully_diluted_valuation": {"usd": 80_000_000_000},
            "total_volume": {"usd": 2_000_000_000},
            "circulating_supply": 500_000_000,
            "total_supply": 600_000_000,
            "ath": {"usd": 260.0},
            "ath_change_percentage": {"usd": -46.0},
            "atl": {"usd": 0.5},
            "high_24h": {"usd": 145.0},
            "low_24h": {"usd": 138.0},
        },
    }
    out = cg.normalize_coin_payload(raw)
    assert out["coin_id"] == "solana"
    assert out["symbol"] == "SOL"
    assert out["price_usd"] == 140.5
    assert out["market_cap_rank"] == 5
    assert out["categories"] == ["Smart Contract Platform", "Layer 1 (L1)"]
    assert out["ath_change_percentage"] == -46.0


def test_get_asset_context_uses_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COINGECKO_API_KEY", "test-key")
    calls = {"n": 0}

    def fake_fetch(coin_id: str) -> dict:
        calls["n"] += 1
        return {
            "id": coin_id,
            "symbol": "sol",
            "name": "Solana",
            "image": {},
            "market_cap_rank": 5,
            "categories": [],
            "market_data": {
                "current_price": {"usd": 100.0},
                "price_change_percentage_24h": 1.0,
                "market_cap": {"usd": 1.0},
                "fully_diluted_valuation": {"usd": 1.0},
                "total_volume": {"usd": 1.0},
                "circulating_supply": 1.0,
                "total_supply": 1.0,
                "ath": {"usd": 200.0},
                "ath_change_percentage": {"usd": -50.0},
                "atl": {"usd": 1.0},
                "high_24h": {"usd": 110.0},
                "low_24h": {"usd": 90.0},
            },
        }

    monkeypatch.setattr(cg, "_fetch_coin", fake_fetch)

    first = cg.get_asset_context("SOL")
    second = cg.get_asset_context("SOL")
    assert first["cached"] is False
    assert second["cached"] is True
    assert second["coin_id"] == "solana"
    assert calls["n"] == 1


def test_get_asset_profile_unlock_risk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COINGECKO_API_KEY", "test-key")

    def fake_fetch(coin_id: str) -> dict:
        return {
            "id": coin_id,
            "symbol": "xyz",
            "name": "XYZ",
            "image": {},
            "market_cap_rank": 99,
            "categories": ["Meme"],
            "has_supply_breakdown": False,
            "market_data": {
                "current_price": {"usd": 1.0},
                "price_change_percentage_24h": 0.0,
                "market_cap": {"usd": 100.0},
                "fully_diluted_valuation": {"usd": 400.0},
                "total_volume": {"usd": 10.0},
                "circulating_supply": 25.0,
                "total_supply": 100.0,
                "ath": {"usd": 2.0},
                "ath_change_percentage": {"usd": -50.0},
                "atl": {"usd": 0.1},
                "high_24h": {"usd": 1.1},
                "low_24h": {"usd": 0.9},
            },
        }

    monkeypatch.setattr(cg, "_fetch_coin", fake_fetch)
    out = cg.get_asset_profile(coin_id_raw="xyz-token")
    assert out["fdv_mcap_ratio"] == 4.0
    assert out["unlock_risk"] is True
    assert out["pct_from_ath"] == -50.0
    assert out["categories"] == ["Meme"]
    cached = cg.get_asset_profile(coin_id_raw="xyz-token")
    assert cached["cached"] is True


def test_trade_market_context_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COINGECKO_API_KEY", "test-key")
    calls: list[str] = []

    def fake_http(path: str, params: dict | None = None) -> dict:
        calls.append(path)
        assert params is not None
        assert params["from"] == "1000"
        assert params["to"] == "2000"
        if path.endswith("/bitcoin/market_chart/range"):
            return {
                "prices": [[1000_000, 100.0], [1500_000, 110.0], [2000_000, 105.0]],
                "total_volumes": [],
            }
        return {
            "prices": [[1000_000, 10.0], [1500_000, 15.0], [2000_000, 12.0]],
            "total_volumes": [
                [1000_000, 100.0],
                [1500_000, 500.0],
                [2000_000, 120.0],
            ],
        }

    monkeypatch.setattr(cg, "_http_get_json", fake_http)
    monkeypatch.setattr(cg, "resolve_coin_id", lambda _s: "solana")
    out = cg.get_trade_market_context(
        symbol_raw="SOL",
        start_ts_raw=1000,
        end_ts_raw=2000,
    )
    assert out["token_change_pct"] == pytest.approx(20.0)
    assert out["btc_change_pct"] == pytest.approx(5.0)
    assert out["peak_up_pct"] == pytest.approx(50.0)
    assert out["peak_down_pct"] == pytest.approx(0.0)
    assert out["volume_spike"] == pytest.approx(500.0 / 120.0)
    assert any("solana" in p for p in calls)
    assert any("bitcoin" in p for p in calls)


def test_trade_market_context_rejects_wide_range() -> None:
    with pytest.raises(cg.CoinGeckoError) as exc:
        cg.get_trade_market_context(
            coin_id_raw="solana",
            start_ts_raw=0,
            end_ts_raw=91 * 86_400,
        )
    assert "90" in exc.value.detail


def test_dex_liquidity_check_thin_and_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COINGECKO_API_KEY", "test-key")

    def fake_liq(**kwargs: object) -> dict:
        return {
            "coin_id": "bonk",
            "symbol": "BONK",
            "name": "Bonk",
            "network": "solana",
            "token_address": "DezXaz...",
            "pools": [
                {
                    "pool_address": "p1",
                    "name": "BONK/SOL",
                    "dex": "Raydium",
                    "reserve_usd": 10_000.0,
                    "volume_24h_usd": 5_000.0,
                    "price_usd": 1.1,
                    "verified": True,
                }
            ],
            "pools_reserve_usd": 10_000.0,
            "pools_volume_24h_usd": 5_000.0,
            "geckoterminal_token_url": "https://www.geckoterminal.com/solana/tokens/x",
            "cached": False,
            "fetched_at": "2026-01-01T00:00:00+00:00",
        }

    monkeypatch.setattr(cg, "get_dex_liquidity", fake_liq)
    monkeypatch.setattr(
        cg,
        "_asset_context_for_coin_id",
        lambda _cid: {"price_usd": 1.0, "coin_id": "bonk"},
    )
    out = cg.get_dex_liquidity_check(coin_id_raw="bonk", network_raw="solana")
    assert out["is_thin_liquidity"] is True
    assert out["cex_dex_gap_pct"] == pytest.approx(10.0)
    assert len(out["pools"]) == 1


def test_market_pulse_overview(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COINGECKO_API_KEY", "test-key")

    def fake_http(path: str, params: dict | None = None) -> object:
        if path == "/global":
            return {
                "data": {
                    "total_market_cap": {"usd": 2_000_000_000_000},
                    "market_cap_change_percentage_24h_usd": 1.5,
                    "market_cap_percentage": {"btc": 52.0},
                }
            }
        if path == "/coins/top_gainers_losers":
            return {
                "top_gainers": [
                    {
                        "id": "solana",
                        "symbol": "sol",
                        "name": "Solana",
                        "usd_24h_change": 10.0,
                        "usd": 140.0,
                    }
                ],
                "top_losers": [
                    {
                        "id": "pepe",
                        "symbol": "pepe",
                        "name": "Pepe",
                        "usd_24h_change": -8.0,
                        "usd": 0.001,
                    }
                ],
            }
        if path == "/coins/categories":
            assert params == {"order": "market_cap_change_24h_desc"}
            return [
                {
                    "id": "tiny-junk",
                    "name": "Tiny Junk",
                    "market_cap_change_24h": 3000.0,
                    "market_cap": 50_000.0,
                },
                {
                    "id": "artificial-intelligence",
                    "name": "AI",
                    "market_cap_change_24h": 5.0,
                    "market_cap": 5e9,
                },
                {
                    "id": "meme-token",
                    "name": "Memes",
                    "market_cap_change_24h": 3.0,
                    "market_cap": 5e9,
                },
                {
                    "id": "decentralized-finance-defi",
                    "name": "DeFi",
                    "market_cap_change_24h": 2.0,
                    "market_cap": 5e9,
                },
            ]
        raise AssertionError(path)

    monkeypatch.setattr(cg, "_http_get_json", fake_http)
    out = cg.get_market_pulse("overview")
    assert out["tab"] == "overview"
    assert out["global"]["btc_dominance_pct"] == 52.0
    assert len(out["top_gainers"]) == 1
    assert [s["name"] for s in out["top_sectors"]] == ["AI", "Memes", "DeFi"]
    cached = cg.get_market_pulse("overview")
    assert cached["cached"] is True


def test_coingecko_verify_whitelist() -> None:
    with pytest.raises(cg.CoinGeckoError) as exc:
        cg.coingecko_verify(kind_raw="derivatives")
    assert "coin" in exc.value.detail or "global" in exc.value.detail


def test_coingecko_verify_global(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COINGECKO_API_KEY", "test-key")

    def fake_http(path: str, params: dict | None = None) -> dict:
        assert path == "/global"
        return {
            "data": {
                "total_market_cap": {"usd": 1.0},
                "market_cap_change_percentage_24h_usd": 0.5,
                "market_cap_percentage": {"btc": 50.0},
                "active_cryptocurrencies": 10000,
            }
        }

    monkeypatch.setattr(cg, "_http_get_json", fake_http)
    out = cg.coingecko_verify(kind_raw="global")
    assert out["kind"] == "global"
    assert out["global"]["btc_dominance_pct"] == 50.0
