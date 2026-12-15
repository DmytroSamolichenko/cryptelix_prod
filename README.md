# Cryptelix

Cryptelix is a post-trade workspace for crypto traders: a deal journal (Deal Base), a drag-and-drop dashboard, and an AI assistant that explains what already happened in the journal. It does not place orders and it does not tell the user what to buy.

The product is aimed at **Solana**. **CoinGecko** is the new market-data layer for the dashboard and the assistant.

Stack: React (Vite) in `crptelix_web`, FastAPI + PostgreSQL in `cryptelix_app`.

## Already in the product

This was in place before the CoinGecko work:

- **Deal Base** — the user’s own trades, PnL, commissions, and a split across Spot, USDT-M, and COIN-M.
- **Dashboard** — journal widgets (table, portfolio, PnL calendar, symbol scorecard, session heatmap, charts) plus venue widgets that still call public exchange APIs directly: funding, position impact, perp coverage, venue spread, and fee comparison (Binance, Phoenix, and others).
- **AI chat** — three tools only: `get_user_trades`, `get_trade_stats`, and `get_binance_market_data` for a live Binance spot quote. A short Deal Base summary is injected into every turn.
- **Solana wallet sign-in** — register and sign in with a Solana wallet (single-use nonce, ed25519). The same flow also accepts EVM wallets.

## Added now — CoinGecko

This drop wires CoinGecko Pro (`COINGECKO_API_KEY`, `pro-api.coingecko.com`) into the dashboard and the assistant. Responses are cached in Redis when `REDIS_URL` is set, otherwise in process memory, with a short TTL and one in-flight fetch per key. Market data is not stored in Postgres.

The first on-chain market tool is Solana-first: **DEX Liquidity** defaults to Solana, with SOL, BONK, and WIF as presets. Pools come from CoinGecko’s on-chain API (GeckoTerminal). The same widget can switch to Ethereum, Base, BNB Chain, or Arbitrum, and it stays on the network the user picked.

### Widgets

**Asset Context — relay.** A normalized snapshot of one coin from `/coins/{id}`: price, market cap, FDV, 24h change, distance from ATH, and categories. Search is alphanumeric only. Cached for about 15 minutes. Fundamentals are not recomputed.

**Market Pulse — mixed.** Gainers, losers, and new listings are relayed lists (`/coins/top_gainers_losers` and the new-coin feed), trimmed to a fixed row count. The ATH tab is computed: a market universe is ranked by drawdown from the all-time high. The assistant’s overview also joins `/global` (total market cap, 24h change, BTC dominance) with top movers and leading categories, skipping categories under a market-cap floor.

**DEX Liquidity — computed.** Several pages of pools for the token on the chosen network, pools under $1k TVL removed, both tokens must be verified on CoinGecko, then sort by 24h volume or TVL. Cache is about two minutes; refresh bypasses it. Each row has the DEX name, reserve, volume, and a GeckoTerminal link.

### AI tool hierarchy

CoinGecko is added as its own rung. The assistant still has no raw MCP access. The system prompt picks the rung:

1. **Deal journal** (unchanged) — `get_user_trades`, `get_trade_stats`.
2. **Binance spot** (unchanged) — `get_binance_market_data`.
3. **CoinGecko product tools** (new):
   - `search_coins` — resolve a name to a `coin_id`.
   - `get_asset_profile` — Asset Context plus FDV/market-cap ratio and an unlock-risk flag (circulating vs total supply, and supply breakdown when CoinGecko has it).
   - `get_trade_market_context` — the trade’s own window, max 90 days: token change, BTC change, peak up/down versus the start price, volume spike.
   - `get_dex_liquidity_check` — top pools, `is_thin_liquidity` when aggregate TVL is under $50k, and the CEX/DEX price gap.
   - `get_market_pulse` — overview, gainers, losers, ATH drawdowns, or new listings.
4. **One escape hatch** (new) — `coingecko_verify` with `kind=coin` or `kind=global`, at most once per turn.

Up to five tool rounds per reply. Journal numbers stay on the journal tools.

## Next

- **Richer AI tools.** Tighten the CoinGecko rung: fewer redundant calls, clearer routing between product tools and the escape hatch, and more post-trade checks (how a position sat versus BTC, sector, and pool depth) without opening a raw API to the model.
- **Widgets on CoinGecko.** Move market widgets that still call each venue’s own API onto CoinGecko endpoints where the coverage is good enough — prices, markets, categories, and on-chain pools — so the dashboard shares one cached client with the assistant. Venue-specific widgets (funding intervals, fee schedules) stay on the venue API until CoinGecko can replace that slice.

## Run

1. Secrets live in `cryptelix_app/.env` (gitignored): the Postgres URL, `COINGECKO_API_KEY`, and `REDIS_URL` in production. Without Redis, the CoinGecko cache stays in the API process.
2. Backend, from `cryptelix_app` (dependencies in `requirements.txt`):

   ```bash
   python -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload
   ```

3. Frontend, from `crptelix_web`: `npm install`, then `npm run dev`. Vite proxies `/api` to port 8000.
