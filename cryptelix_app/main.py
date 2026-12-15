from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path

from dotenv import load_dotenv

# Bootstrap env before any other cryptelix_app imports (import order loads database via analytics).
_ENV_FILE = (Path(__file__).resolve().parent / ".env").resolve()
load_dotenv(_ENV_FILE, override=True)

from collections import defaultdict
from datetime import datetime, date as date_type, time, timedelta
from typing import Any, Dict, List
from uuid import UUID, uuid4

import io
import logging

import pandas as pd
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from starlette.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from sqlalchemy import func, text
from sqlalchemy.orm import Session
from analytics_service import get_user_financial_summary
from ai_quota import AiQuotaExceeded, reserve_analyze
from ai_service import AIAnalysisError, analyze_trade_sync
from turnstile import verify_turnstile
import chat_service as chat_svc
from trade_visibility import (
    connected_exchange_names,
    visible_trades_sqlalchemy_filter,
)
from auth import (
    activate_user,
    check_email_status,
    create_access_token,
    get_current_user,
    login_user,
    user_to_public,
)
from sessions import (
    REFRESH_COOKIE_NAME,
    clear_csrf_cookie,
    clear_refresh_cookie,
    create_session,
    issue_csrf,
    revoke_session,
    rotate_session,
    set_refresh_cookie,
    validate_csrf,
)
from wallet_auth import issue_nonce, verify_and_get_user
from database import SessionLocal, get_db
from binance_connect_service import run_binance_connect_pipeline
from exchange_service import (
    ApiKeyPermissionError,
    ExchangeService,
    assert_binance_key_is_read_only,
)
from futures_sync_service import backfill_futures_trades
from futures_aggregator import process_all_unprocessed_fills as process_futures_fills
from futures_ws_listener import get_futures_ws_status, start_futures_ws
from binance_ws_listener import get_ws_status, stop_binance_ws
from portfolio_snapshot_service import (
    capture_binance_portfolio,
    get_binance_portfolio_payload,
    portfolio_daily_loop,
)
from binance_market_service import (
    BinanceMarketError,
    get_klines,
    get_ticker_overview,
    pair_to_spot_symbol,
)
from coingecko_service import (
    CoinGeckoError,
    get_asset_context,
    get_dex_liquidity,
    get_market_pulse,
    search_coins,
)
from venue_funding_service import (
    SUPPORTED_VENUES,
    VenueFundingError,
    compare_venue_funding,
    get_venue_funding,
)
from venue_price_impact_service import (
    VenuePriceImpactError,
    calculate_position_impact,
)
from venue_markets_service import (
    VenueMarketsError,
    get_markets_coverage,
    get_venue_markets,
)
from venue_spread_service import (
    VenueSpreadError,
    compare_venue_spreads,
    get_venue_spread,
)
from venue_fees_service import (
    VenueFeesError,
    compare_venue_fees,
)
from constructor_board_service import (
    ConstructorBoardError,
    get_board as get_constructor_board,
    upsert_board as upsert_constructor_board,
)
from mfe_mae_service import fill_mfe_mae_for_user, trade_mfe_mae
from alpha_beta_service import fill_alpha_beta_for_user, needs_alpha_fill
from models import ChatMessage as ChatMessageModel  # noqa: F401 — register ORM mapper
from models import APIKey as APIKeyModel
from models import BinanceWs as BinanceWsModel
from models import ChatSession as ChatSessionModel
from models import Feedback as FeedbackModel  # noqa: F401 — register ORM mapper
from models import PairInventory as PairInventoryModel  # noqa: F401
from models import Trade as TradeModel
from models import User as UserModel
from models import WalletIdentity as WalletIdentityModel  # noqa: F401 — register ORM mapper
from schemas import ChatSendRequest
from schemas import (
    AuthActivateRequest,
    AuthEmailRequest,
    AuthLoginRequest,
    AuthTokenResponse,
    CheckEmailResponse,
    WalletNonceResponse,
    WalletVerifyRequest,
    ConstructorBoardPutRequest,
    ConstructorBoardResponse,
    ExchangeCredentialsUpsertRequest,
    ExchangeSyncTradesRequest,
    FeedbackStatusResponse,
    FeedbackSubmitRequest,
    TradeCreate,
    TradeUpdate,
    Trade as TradeSchema,
    UserPublic,
)
from security import encrypt_data
import feedback_service as feedback_svc


logger = logging.getLogger("cryptelix")

ENVIRONMENT = (os.getenv("ENVIRONMENT") or "development").strip().lower()
IS_PRODUCTION = ENVIRONMENT in {"production", "prod"}

def _client_ip(request: Request) -> str | None:
    """Best-effort real client IP behind Railway/Cloudflare proxies.

    request.client.host is the proxy IP in production, which would bucket every
    user into one rate-limit key. The real client IP is forwarded in headers.
    """
    cf_ip = request.headers.get("cf-connecting-ip")
    if cf_ip:
        return cf_ip.strip()
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else None


def _rate_limit_key(request: Request) -> str:
    """Rate-limit bucket key = sha256 of the real client IP.

    We hash so raw IPs never sit in Redis — the counter still works because the
    hash is deterministic, but the store holds an opaque digest instead of a PII
    address. The real IP is resolved from forwarded headers (see _client_ip);
    request.client.host would be the shared proxy IP in production.
    """
    ip = _client_ip(request) or get_remote_address(request) or "unknown"
    return hashlib.sha256(ip.encode("utf-8")).hexdigest()


# C2: brute-force / abuse protection on sensitive endpoints, keyed by client IP.
# Storage: shared Redis in prod (REDIS_URL set) so limits are cross-instance and
# survive restarts; in-memory locally (dev has no Redis). swallow_errors keeps a
# Redis outage from breaking requests (fail-open, matches the agreed policy).
_RATE_LIMIT_STORAGE = (os.getenv("REDIS_URL") or "").strip() or "memory://"
limiter = Limiter(
    key_func=_rate_limit_key,
    storage_uri=_RATE_LIMIT_STORAGE,
    swallow_errors=True,
)

# H5: do not expose the interactive API docs / OpenAI schema in production.
app = FastAPI(
    title="Cryptelix API",
    version="1.0.0",
    docs_url=None if IS_PRODUCTION else "/docs",
    redoc_url=None if IS_PRODUCTION else "/redoc",
    openapi_url=None if IS_PRODUCTION else "/openapi.json",
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
_CONNECT_JOBS: Dict[str, Dict[str, Any]] = {}

_CONNECT_JOB_PUBLIC_ERROR = "Binance connect failed. Please try again later."
_CONNECT_JOB_WS_ERROR = (
    "Live sync could not be started. Your imported data may still be complete."
)


# H5: baseline security headers on every response.
@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if IS_PRODUCTION:
        response.headers.setdefault(
            "Strict-Transport-Security",
            "max-age=63072000; includeSubDomains",
        )
    return response


def _parse_cors_origins() -> tuple[list[str], str | None]:
    """H4: CORS origins come from the environment.

    In production set CORS_ALLOWED_ORIGINS (comma-separated) to the exact
    frontend origin(s). In development we fall back to localhost dev servers.
    """
    raw = (os.getenv("CORS_ALLOWED_ORIGINS") or "").strip()
    if raw:
        origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
        return origins, None
    dev_origins = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:4173",
        "http://127.0.0.1:4173",
    ]
    dev_regex = r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"
    return dev_origins, dev_regex


def _internal_error(exc: Exception) -> HTTPException:
    """Log the full error server-side, return a generic message to the client.

    Avoids leaking DB schema, stack traces, or internal details in production
    (H2). Outside production the real error is surfaced to speed up local
    debugging.
    """
    logger.exception("Internal server error: %s", type(exc).__name__)
    detail = (
        "Internal server error"
        if IS_PRODUCTION
        else f"[dev] {type(exc).__name__}: {exc}"
    )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=detail,
    )


def _job_error_detail(exc: Exception, fallback: str) -> str:
    """Generic error string in production, real detail for local debugging (H2)."""
    if IS_PRODUCTION:
        return fallback
    return f"[dev] {type(exc).__name__}: {exc}"


def _require_turnstile(request: Request, token: str | None) -> None:
    """Reject the request when Turnstile is enabled and the token is invalid."""
    if not verify_turnstile(token, _client_ip(request)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Captcha verification failed. Please try again.",
        )


# NOTE: Schema migrations are NOT applied automatically at startup. Apply the
# required DDL manually against dev/prod databases.


@app.on_event("startup")
async def _start_portfolio_daily_loop() -> None:
    asyncio.create_task(portfolio_daily_loop())


_CORS_ORIGINS, _CORS_ORIGIN_REGEX = _parse_cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_origin_regex=_CORS_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-CSRF-Token"],
    expose_headers=["Content-Disposition"],
)


@app.post("/api/v1/auth/check-email", response_model=CheckEmailResponse)
@limiter.limit("20/minute")
def post_auth_check_email(
    request: Request, body: AuthEmailRequest, db: Session = Depends(get_db)
):
    return check_email_status(db, body.email)


def _issue_session(
    response: Response, request: Request, db: Session, user: UserModel
) -> dict[str, Any]:
    """4.7: create a refresh session, set cookies, and build the access body."""
    raw = create_session(
        db,
        user,
        user_agent=request.headers.get("user-agent"),
        ip=_client_ip(request),
    )
    set_refresh_cookie(response, raw)
    csrf = issue_csrf(response)
    return {
        "access_token": create_access_token(user),
        "token_type": "bearer",
        "user": user_to_public(user),
        "csrf_token": csrf,
    }


@app.post("/api/v1/auth/activate", response_model=AuthTokenResponse)
@limiter.limit("10/minute")
def post_auth_activate(
    request: Request,
    body: AuthActivateRequest,
    response: Response,
    db: Session = Depends(get_db),
):
    _require_turnstile(request, body.turnstile_token)
    user = activate_user(db, body.email, body.password, body.invite_code)
    return _issue_session(response, request, db, user)


@app.post("/api/v1/auth/login", response_model=AuthTokenResponse)
@limiter.limit("10/minute")
def post_auth_login(
    request: Request,
    body: AuthLoginRequest,
    response: Response,
    db: Session = Depends(get_db),
):
    _require_turnstile(request, body.turnstile_token)
    user = login_user(db, body.email, body.password)
    return _issue_session(response, request, db, user)


@app.get("/api/v1/auth/wallet/nonce", response_model=WalletNonceResponse)
@limiter.limit("30/minute")
def get_auth_wallet_nonce(request: Request):
    """Issue a single-use nonce for SIWE / Solana sign-in."""
    return issue_nonce()


@app.post("/api/v1/auth/wallet/verify", response_model=AuthTokenResponse)
@limiter.limit("20/minute")
def post_auth_wallet_verify(
    request: Request,
    body: WalletVerifyRequest,
    response: Response,
    db: Session = Depends(get_db),
):
    """Verify an EVM or Solana signature and issue the same session as email login."""
    # Local frontend often has no Turnstile sitekey; still enforce in production.
    if IS_PRODUCTION or body.turnstile_token:
        _require_turnstile(request, body.turnstile_token)
    user = verify_and_get_user(
        db,
        chain=body.chain,
        address=body.address,
        message=body.message,
        signature=body.signature,
    )
    return _issue_session(response, request, db, user)


@app.post("/api/v1/auth/refresh", response_model=AuthTokenResponse)
@limiter.limit("60/minute")
def post_auth_refresh(
    request: Request, response: Response, db: Session = Depends(get_db)
):
    """4.7: rotate the refresh cookie and mint a fresh access token."""
    validate_csrf(request)
    raw = request.cookies.get(REFRESH_COOKIE_NAME)
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated"
        )
    user, new_raw = rotate_session(
        db,
        raw,
        user_agent=request.headers.get("user-agent"),
        ip=_client_ip(request),
    )
    set_refresh_cookie(response, new_raw)
    csrf = issue_csrf(response)
    return {
        "access_token": create_access_token(user),
        "token_type": "bearer",
        "user": user_to_public(user),
        "csrf_token": csrf,
    }


@app.get("/api/v1/auth/me", response_model=UserPublic)
def get_auth_me(current_user: UserModel = Depends(get_current_user)):
    return user_to_public(current_user)


@app.get("/api/v1/constructor/board", response_model=ConstructorBoardResponse)
def get_constructor_board_endpoint(
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """Load personal Constructor board (text-field content decrypted)."""
    try:
        result = get_constructor_board(db, current_user.id)
        return ConstructorBoardResponse(
            revision=result["revision"],
            payload=result["payload"],
            exists=result["exists"],
        )
    except ConstructorBoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.put("/api/v1/constructor/board", response_model=ConstructorBoardResponse)
def put_constructor_board_endpoint(
    body: ConstructorBoardPutRequest,
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """Save personal Constructor board (encrypts text-field content at rest)."""
    try:
        result = upsert_constructor_board(
            db,
            current_user.id,
            body.payload,
            expected_revision=body.revision,
        )
        return ConstructorBoardResponse(
            revision=result["revision"],
            payload=result["payload"],
            exists=result["exists"],
        )
    except ConstructorBoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/v1/auth/logout")
def post_auth_logout(
    request: Request, response: Response, db: Session = Depends(get_db)
):
    """4.7: revoke the current refresh session and clear the auth cookies.

    Cookie-authenticated (no Authorization needed) so logout still works after
    the short access token has expired. CSRF-protected via double-submit.
    """
    validate_csrf(request)
    raw = request.cookies.get(REFRESH_COOKIE_NAME)
    if raw:
        revoke_session(db, raw)
    clear_refresh_cookie(response)
    clear_csrf_cookie(response)
    return {"status": "ok"}


def _summary_to_dict(summary) -> Dict[str, Any]:
    """
    Convert FinancialSummary dataclass to a JSON-serialisable dict.
    """
    return {
        "start_balance": str(summary.start_balance),
        "net_trading_pnl": str(summary.net_trading_pnl),
        "net_transfers": str(summary.net_transfers),
        "current_equity": str(summary.current_equity),
        "period_change_percent": (
            float(summary.period_change_percent)
            if summary.period_change_percent is not None
            else None
        ),
    }


@app.get("/api/v1/summary")
async def get_financial_summary(
    start_date: datetime | None = None,
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Return the user's financial summary as JSON.
    """
    try:
        summary = get_user_financial_summary(
            db=db, user_id=current_user.id, start_date=start_date
        )
    except Exception as exc:
        raise _internal_error(exc) from exc

    return _summary_to_dict(summary)


@app.get("/api/v1/market/klines")
async def get_market_klines(
    symbol: str = Query(..., description="Pair or Binance symbol, e.g. BTC/USDT"),
    interval: str = Query("1h"),
    limit: int = Query(200, ge=1, le=500),
    current_user: UserModel = Depends(get_current_user),
):
    """Public Binance spot klines (cached ~60s). Does not use the user's API key."""
    try:
        pair_to_spot_symbol(symbol)
        return get_klines(symbol, interval=interval, limit=limit)
    except BinanceMarketError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.get("/api/v1/market/ticker")
async def get_market_ticker(
    symbol: str = Query(..., description="Pair or Binance symbol, e.g. BTC/USDT"),
    current_user: UserModel = Depends(get_current_user),
):
    """Public 24h ticker plus optional market cap. Does not use the user's API key."""
    try:
        pair_to_spot_symbol(symbol)
        return get_ticker_overview(symbol)
    except BinanceMarketError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.get("/api/v1/market/coin-search")
@limiter.limit("30/minute")
async def get_market_coin_search(
    request: Request,
    q: str = Query(..., min_length=1, max_length=24, description="Letters/digits only"),
    current_user: UserModel = Depends(get_current_user),
):
    """CoinGecko /search proxy. Alphanumeric query only; cached ~15m."""
    try:
        return await run_in_threadpool(search_coins, q)
    except CoinGeckoError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@app.get("/api/v1/market/asset-context")
@limiter.limit("30/minute")
async def get_market_asset_context(
    request: Request,
    symbol: str | None = Query(None, description="Base symbol, letters/digits"),
    coin_id: str | None = Query(None, description="CoinGecko coin id, e.g. solana"),
    current_user: UserModel = Depends(get_current_user),
):
    """
    CoinGecko Pro asset snapshot (rank, mcap, ATH, categories).
    Prefer coin_id when known; else resolve symbol. Cached ~15m.
    """
    try:
        return await run_in_threadpool(
            lambda: get_asset_context(symbol, coin_id_raw=coin_id),
        )
    except CoinGeckoError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@app.get("/api/v1/market/pulse")
@limiter.limit("30/minute")
async def get_market_pulse_endpoint(
    request: Request,
    tab: str = Query(
        "gainers",
        description="gainers | losers | ath | new",
    ),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Market Pulse tops (gainers/losers/ATH drawdowns/new listings).
    Cached ~15m via Redis when REDIS_URL is set, else process memory.
    """
    try:
        return await run_in_threadpool(get_market_pulse, tab)
    except CoinGeckoError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@app.get("/api/v1/market/dex-liquidity")
@limiter.limit("30/minute")
async def get_market_dex_liquidity(
    request: Request,
    network: str = Query("solana", description="solana | eth | base | bsc | arbitrum"),
    symbol: str | None = Query(None, description="Base symbol, letters/digits"),
    coin_id: str | None = Query(None, description="CoinGecko coin id, e.g. bonk"),
    sort: str = Query("volume", description="volume | tvl"),
    verified_only: bool = Query(True, description="Require coingecko_coin_id on both tokens"),
    fresh: bool = Query(False, description="Bypass cache and refetch from CoinGecko"),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Top DEX pools / liquidity for a coin on a network (GeckoTerminal via Pro API).
    Cached ~2m. Strict network (no silent fallback). Refresh with fresh=1.
    """
    try:
        return await run_in_threadpool(
            lambda: get_dex_liquidity(
                coin_id_raw=coin_id,
                symbol_raw=symbol,
                network_raw=network,
                sort_raw=sort,
                verified_only=verified_only,
                fresh=fresh,
            ),
        )
    except CoinGeckoError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@app.get("/api/v1/venue/funding")
async def get_venue_funding_endpoint(
    venue: str = Query(
        "binance",
        description="binance | phoenix | backpack | pacifica",
    ),
    symbol: str = Query("BTC", description="Base or pair, e.g. BTC or BTCUSDT"),
    notional: float = Query(10_000, ge=1, le=10_000_000),
    position_side: str = Query("long", description="long | short"),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Live perpetual funding snapshot from a public venue API (cached ~30s).
    Does not use the user's exchange API keys.
    """
    side = (position_side or "long").strip().lower()
    if side not in ("long", "short"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="position_side must be long or short",
        )
    try:
        return await run_in_threadpool(
            get_venue_funding,
            venue,
            symbol,
            notional=notional,
            position_side=side,
        )
    except VenueFundingError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.get("/api/v1/venue/funding/compare")
async def compare_venue_funding_endpoint(
    symbol: str = Query("BTC"),
    venues: str = Query(
        "binance,phoenix",
        description="Comma-separated venues, e.g. binance,phoenix",
    ),
    notional: float = Query(10_000, ge=1, le=10_000_000),
    position_side: str = Query("long"),
    current_user: UserModel = Depends(get_current_user),
):
    """Compare normalized 24h funding cost estimates across public venues."""
    side = (position_side or "long").strip().lower()
    if side not in ("long", "short"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="position_side must be long or short",
        )
    venue_list = [p.strip() for p in (venues or "").split(",") if p.strip()]
    if not venue_list:
        venue_list = list(SUPPORTED_VENUES)
    try:
        return await run_in_threadpool(
            compare_venue_funding,
            symbol,
            venue_list,
            notional=notional,
            position_side=side,
        )
    except VenueFundingError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.get("/api/v1/venue/price-impact")
async def get_venue_price_impact_endpoint(
    venue: str = Query("phoenix", description="phoenix (binance later)"),
    symbol: str = Query("SOL", description="Base or pair, e.g. SOL or SOLUSDT"),
    side: str = Query("long", description="long | short"),
    margin: float = Query(1_000, gt=0, le=10_000_000),
    leverage: float = Query(10, gt=0, le=200),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Snapshot L2 walk: slippage vs best touch + simulated book (new best) impact.
    notional = margin × leverage. Public venue APIs only; no user exchange keys.
    """
    side_norm = (side or "long").strip().lower()
    if side_norm not in ("long", "short"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="side must be long or short",
        )
    try:
        return await run_in_threadpool(
            calculate_position_impact,
            venue=venue,
            symbol=symbol,
            side=side_norm,
            margin=margin,
            leverage=leverage,
        )
    except VenuePriceImpactError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.get("/api/v1/venue/markets")
async def get_venue_markets_endpoint(
    venue: str = Query("phoenix", description="phoenix | backpack | pacifica"),
    current_user: UserModel = Depends(get_current_user),
):
    """List perpetual markets for a venue (cached ~10m)."""
    try:
        return await run_in_threadpool(get_venue_markets, venue)
    except VenueMarketsError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.get("/api/v1/venue/markets/coverage")
async def get_markets_coverage_endpoint(
    bases: str = Query(
        "BTC,ETH,SOL",
        max_length=200,
        description="Comma-separated base symbols (A-Z0-9, max 12)",
    ),
    venues: str = Query(
        "phoenix,backpack,pacifica",
        max_length=80,
        description="Comma-separated venues",
    ),
    current_user: UserModel = Depends(get_current_user),
):
    """Matrix of whether each base is listed on each venue."""
    base_list = [p.strip() for p in (bases or "").split(",") if p.strip()]
    venue_list = [p.strip() for p in (venues or "").split(",") if p.strip()]
    try:
        return await run_in_threadpool(
            get_markets_coverage,
            bases=base_list,
            venues=venue_list or None,
        )
    except VenueMarketsError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.get("/api/v1/venue/spread")
async def get_venue_spread_endpoint(
    venue: str = Query("phoenix", description="phoenix | backpack | pacifica"),
    symbol: str = Query("SOL"),
    current_user: UserModel = Depends(get_current_user),
):
    """Touch L2 spread for a symbol on one venue."""
    try:
        return await run_in_threadpool(get_venue_spread, venue, symbol)
    except VenueSpreadError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.get("/api/v1/venue/spread/compare")
async def compare_venue_spread_endpoint(
    symbol: str = Query("SOL"),
    venues: str = Query(
        "phoenix,backpack,pacifica",
        description="Comma-separated venues",
    ),
    current_user: UserModel = Depends(get_current_user),
):
    """Compare touch spreads across venues."""
    venue_list = [p.strip() for p in (venues or "").split(",") if p.strip()]
    try:
        return await run_in_threadpool(
            compare_venue_spreads,
            symbol,
            venue_list or None,
        )
    except VenueSpreadError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.get("/api/v1/venue/fees/compare")
async def compare_venue_fees_endpoint(
    venues: str = Query(
        "phoenix,backpack,pacifica,binance",
        description="Comma-separated venues",
    ),
    notional: float = Query(10_000, gt=0, le=10_000_000),
    side: str = Query("taker", description="maker | taker | round_trip"),
    current_user: UserModel = Depends(get_current_user),
):
    """Compare perp maker/taker fee cost for a notional."""
    venue_list = [p.strip() for p in (venues or "").split(",") if p.strip()]
    try:
        return await run_in_threadpool(
            compare_venue_fees,
            venues=venue_list or None,
            notional=notional,
            side=side,
        )
    except VenueFeesError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


_PROFIT_TREND_PERIOD_TRUNC = {
    "days": "day",
    "weeks": "week",
    "months": "month",
}


@app.get("/api/metrics/profit-trend")
async def get_profit_trend(
    period: str = Query(
        "trades",
        description="trades: one point per trade; days/weeks/months: DATE_TRUNC buckets, cumulative.",
    ),
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Cumulative PnL from trades (pnl - commission), ordered in time.

    - period=trades: one row per trade, running cumulative balance.
    - period=days|weeks|months: SQL DATE_TRUNC groups, net PnL per bucket,
      then cumulative balance across buckets (still includes all prior periods).
    """
    user_id = current_user.id
    allowed = frozenset({"trades", "days", "weeks", "months"})
    if period not in allowed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"period must be one of: {', '.join(sorted(allowed))}",
        )

    connected = connected_exchange_names(db, user_id)

    if period == "trades":
        try:
            rows: List[TradeModel] = (
                db.query(TradeModel)
                .filter(
                    TradeModel.user_id == user_id,
                    visible_trades_sqlalchemy_filter(connected),
                )
                .order_by(TradeModel.date.asc())
                .all()
            )
        except Exception as exc:
            raise _internal_error(exc) from exc

        cumulative_balance = 0.0
        out: List[Dict[str, Any]] = []
        for t in rows:
            if t.date is None:
                continue
            pnl = float(t.pnl) if t.pnl is not None else 0.0
            commission = float(t.commission) if t.commission is not None else 0.0
            cumulative_balance += pnl - commission
            out.append(
                {
                    "date": t.date.strftime("%Y-%m-%d"),
                    "balance": cumulative_balance,
                }
            )
        return out

    trunc_sql = _PROFIT_TREND_PERIOD_TRUNC[period]
    # Hide exchange trades when that exchange API key is disconnected.
    if connected:
        exchange_list = ", ".join(f"'{name}'" for name in sorted(connected))
        visibility_sql = f"""
            AND (
                COALESCE(is_manual, false) = true
                OR exchange_name IS NULL
                OR TRIM(exchange_name) = ''
                OR LOWER(TRIM(exchange_name)) IN ({exchange_list})
            )
        """
    else:
        visibility_sql = """
            AND (
                COALESCE(is_manual, false) = true
                OR exchange_name IS NULL
                OR TRIM(exchange_name) = ''
            )
        """
    sql = text(
        f"""
        SELECT date_trunc('{trunc_sql}', date) AS bucket,
               SUM(COALESCE(pnl, 0) - COALESCE(commission, 0)) AS period_net
        FROM trades
        WHERE user_id = :user_id
        {visibility_sql}
        GROUP BY 1
        ORDER BY 1
        """
    )
    try:
        result = db.execute(sql, {"user_id": user_id})
        grouped = result.mappings().all()
    except Exception as exc:
        raise _internal_error(exc) from exc

    cumulative_balance = 0.0
    out: List[Dict[str, Any]] = []
    for row in grouped:
        bucket = row["bucket"]
        period_net = row["period_net"]
        net = float(period_net) if period_net is not None else 0.0
        cumulative_balance += net
        if isinstance(bucket, datetime):
            date_str = bucket.strftime("%Y-%m-%d")
        else:
            date_str = str(bucket)[:10]
        out.append({"date": date_str, "balance": cumulative_balance})
    return out


def _normalize_ai_report_for_api(value: Any) -> str | None:
    """Expose null when there is no stored analysis (legacy placeholder treated as empty)."""
    if value is None:
        return None
    if not isinstance(value, str):
        return str(value).strip() or None
    s = value.strip()
    if not s or s == "Analysis pending...":
        return None
    return s


def _is_legacy_raw_fill_row(trade: TradeModel) -> bool:
    """Old per-fill sync rows (Buy/Sell without exit/pnl) — superseded by WAC journal trades."""
    if trade.pnl is not None or trade.exit_price is not None:
        return False
    side = (trade.side or "").strip().lower()
    if side not in {"buy", "sell"}:
        return False
    ext = (trade.exchange_trade_id or "").strip()
    if not ext or ext.startswith("mock-") or ext.startswith("wac-"):
        return False
    return True


def _trade_to_dict(trade: TradeModel) -> Dict[str, Any]:
    """JSON aligned with DB columns (snake_case). Frontend maps to React camelCase."""
    return {
        "id": str(trade.id),
        "date": trade.date.isoformat() if trade.date else None,
        "pair": trade.pair,
        "side": trade.side,
        "entry_price": str(trade.entry_price) if trade.entry_price is not None else None,
        "exit_price": str(trade.exit_price) if trade.exit_price is not None else None,
        "quantity": str(trade.quantity) if trade.quantity is not None else None,
        "pnl": str(trade.pnl) if trade.pnl is not None else None,
        "commission": str(trade.commission) if trade.commission is not None else None,
        "notes": trade.notes,
        "ai_report": _normalize_ai_report_for_api(trade.ai_report),
        "is_manual": bool(trade.is_manual),
        "exchange_trade_id": trade.exchange_trade_id,
        "exchange_name": trade.exchange_name,
        "account_type": trade.account_type or "spot",
        "market_type": trade.market_type,
        "funding": str(trade.funding) if trade.funding is not None else None,
        "net_pnl_ex_funding": (
            str(trade.net_pnl_ex_funding)
            if trade.net_pnl_ex_funding is not None
            else None
        ),
        "leverage": trade.leverage,
        "margin_mode": trade.margin_mode,
        "liquidation_price": (
            str(trade.liquidation_price)
            if trade.liquidation_price is not None
            else None
        ),
        "custom_fields": trade.custom_fields or {},
        "alpha_pct": _str_or_none(trade.alpha_pct),
        "beta": _str_or_none(trade.beta),
        "beta_r2": _str_or_none(trade.beta_r2),
        "trade_return_pct": _str_or_none(trade.trade_return_pct),
        "btc_return_pct": _str_or_none(trade.btc_return_pct),
        "market_return_pct": _str_or_none(trade.market_return_pct),
        "alpha_horizon": trade.alpha_horizon,
        "alpha_source": trade.alpha_source,
        "alpha_status": trade.alpha_status,
        "alpha_pending": trade.closed_at is not None and trade.alpha_computed_at is None,
    }


def _str_or_none(value: Any) -> str | None:
    return str(value) if value is not None else None


def _normalize_exchange_name(name: str) -> str:
    value = (name or "").strip().lower()
    aliases = {
        "binance": "binance",
    }
    if value not in aliases:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported exchange. For now only Binance is available.",
        )
    return aliases[value]


def _normalize_account_type(value: str | None) -> str:
    account_type = (value or "spot").strip().lower()
    if account_type == "futures":
        account_type = "future"
    allowed = {"spot", "future"}
    if account_type not in allowed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported account_type. Supported: 'spot', 'future'.",
        )
    return account_type


def _get_connect_job_for_user(job_id: str, user_id: int) -> Dict[str, Any]:
    job = _CONNECT_JOBS.get(job_id)
    if job is None or job.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="Connect job not found")
    return job


@app.post("/api/v1/exchanges/credentials")
async def upsert_exchange_credentials(
    payload: ExchangeCredentialsUpsertRequest,
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    exchange_name = _normalize_exchange_name(payload.exchange_name)

    api_key_value = payload.api_key.strip()
    api_secret_value = payload.api_secret.strip()

    # C3: reject keys that can trade or withdraw before storing anything.
    try:
        await assert_binance_key_is_read_only(api_key_value, api_secret_value)
    except ApiKeyPermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    encrypted_key = encrypt_data(api_key_value)
    encrypted_secret = encrypt_data(api_secret_value)

    try:
        row: APIKeyModel | None = (
            db.query(APIKeyModel)
            .filter(
                APIKeyModel.user_id == current_user.id,
                APIKeyModel.exchange_name == exchange_name,
            )
            .first()
        )
        if row is None:
            row = APIKeyModel(
                user_id=current_user.id,
                exchange_name=exchange_name,
                api_key_encrypted=encrypted_key,
                api_secret_encrypted=encrypted_secret,
            )
            db.add(row)
            action = "created"
        else:
            row.api_key_encrypted = encrypted_key
            row.api_secret_encrypted = encrypted_secret
            action = "updated"
            db.add(row)

        db.commit()
    except Exception as exc:
        db.rollback()
        raise _internal_error(exc) from exc

    job_id = str(uuid4())
    _CONNECT_JOBS[job_id] = {
        "user_id": current_user.id,
        "status": "queued",
        "phase": "queued",
        "exchange_name": exchange_name,
        "account_type": "spot",
        "created_at": datetime.utcnow().isoformat() + "Z",
        "phases": {},
        "error": None,
    }
    asyncio.create_task(_run_binance_connect_job(job_id=job_id, account_type="spot"))

    return {
        "status": "ok",
        "action": action,
        "exchange_name": exchange_name,
        "connect_job_id": job_id,
    }


@app.get("/api/v1/exchanges/credentials/status")
async def get_exchange_credentials_status(
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    rows: list[APIKeyModel] = (
        db.query(APIKeyModel)
        .filter(APIKeyModel.user_id == current_user.id)
        .all()
    )
    connected = {str(row.exchange_name).strip().lower() for row in rows if row.exchange_name}
    return {
        "connected_exchanges": sorted(connected),
        "binance_connected": "binance" in connected,
    }


@app.get("/api/v1/feedback/status", response_model=FeedbackStatusResponse)
def get_feedback_status(
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    # The row is created on first status poll after login — the active-usage
    # countdown starts from app entry, not from connecting an API key.
    user_id = current_user.id
    try:
        feedback_svc.ensure_feedback_row(db, user_id)
    except Exception as exc:
        db.rollback()
        logger.exception("Failed to ensure feedback row for user %s: %s", user_id, exc)
    return feedback_svc.build_status_payload(db, user_id)


@app.post("/api/v1/feedback/skip", response_model=FeedbackStatusResponse)
@limiter.limit("10/minute")
def post_feedback_skip(
    request: Request,
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    return feedback_svc.skip_feedback(db, current_user.id)


@app.post("/api/v1/feedback/submit")
@limiter.limit("10/minute")
def post_feedback_submit(
    request: Request,
    body: FeedbackSubmitRequest,
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    return feedback_svc.submit_feedback(
        db,
        current_user.id,
        q1=body.q1,
        q2=body.q2,
        q3=body.q3,
        comment=body.comment,
    )


@app.delete("/api/v1/exchanges/credentials/{exchange_name}")
async def delete_exchange_credentials(
    exchange_name: str,
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    normalized = _normalize_exchange_name(exchange_name)
    row: APIKeyModel | None = (
        db.query(APIKeyModel)
        .filter(
            APIKeyModel.user_id == current_user.id,
            APIKeyModel.exchange_name == normalized,
        )
        .first()
    )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No credentials found for exchange '{normalized}'.",
        )

    try:
        await stop_binance_ws(current_user.id, "spot")
        db.query(BinanceWsModel).filter(
            BinanceWsModel.user_id == current_user.id,
            BinanceWsModel.account_type == "spot",
        ).delete()
        db.delete(row)
        db.commit()
    except Exception as exc:
        db.rollback()
        raise _internal_error(exc) from exc

    return {
        "status": "ok",
        "exchange_name": normalized,
    }


@app.post("/api/v1/exchanges/binance/connect")
async def start_binance_connect(
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    cred_exists = (
        db.query(APIKeyModel)
        .filter(
            APIKeyModel.user_id == current_user.id,
            APIKeyModel.exchange_name == "binance",
        )
        .first()
    )
    if cred_exists is None:
        raise HTTPException(
            status_code=400,
            detail="No API credentials found for exchange 'binance'.",
        )

    job_id = str(uuid4())
    _CONNECT_JOBS[job_id] = {
        "user_id": current_user.id,
        "status": "queued",
        "phase": "queued",
        "exchange_name": "binance",
        "account_type": "spot",
        "created_at": datetime.utcnow().isoformat() + "Z",
        "phases": {},
        "error": None,
    }
    asyncio.create_task(_run_binance_connect_job(job_id=job_id, account_type="spot"))
    return {
        "status": "accepted",
        "job_id": job_id,
        "exchange_name": "binance",
        "account_type": "spot",
    }


@app.post("/api/v1/exchanges/binance/futures/connect")
async def start_binance_futures_connect(
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """Import raw USDT-M futures fills using the already-stored Binance key."""
    cred_exists = (
        db.query(APIKeyModel)
        .filter(
            APIKeyModel.user_id == current_user.id,
            APIKeyModel.exchange_name == "binance",
        )
        .first()
    )
    if cred_exists is None:
        raise HTTPException(
            status_code=400,
            detail="No API credentials found for exchange 'binance'.",
        )

    job_id = str(uuid4())
    _CONNECT_JOBS[job_id] = {
        "user_id": current_user.id,
        "status": "queued",
        "phase": "queued",
        "exchange_name": "binance",
        "account_type": "future",
        "created_at": datetime.utcnow().isoformat() + "Z",
        "phases": {},
        "error": None,
    }
    asyncio.create_task(_run_binance_futures_job(job_id=job_id))
    return {
        "status": "accepted",
        "job_id": job_id,
        "connect_job_id": job_id,
        "exchange_name": "binance",
        "account_type": "future",
    }


@app.get("/api/v1/exchanges/binance/connect/{job_id}")
async def get_binance_connect_status(
    job_id: str,
    current_user: UserModel = Depends(get_current_user),
):
    return _get_connect_job_for_user(job_id, current_user.id)


@app.get("/api/v1/exchanges/binance/ws-status")
async def get_binance_ws_status(
    current_user: UserModel = Depends(get_current_user),
):
    return get_ws_status(current_user.id, "spot")


@app.get("/api/v1/exchanges/binance/futures/ws-status")
async def get_binance_futures_ws_status(
    current_user: UserModel = Depends(get_current_user),
):
    return get_futures_ws_status(current_user.id)


@app.get("/api/v1/exchanges/binance/portfolio")
async def get_binance_portfolio(
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """Latest combined Binance allocation (spot + futures) and daily equity history."""
    payload = get_binance_portfolio_payload(db, current_user.id)
    needs_capture = bool(payload.pop("needs_capture", False))
    if needs_capture:
        await capture_binance_portfolio(current_user.id)
        db.expire_all()
        payload = get_binance_portfolio_payload(db, current_user.id)
        payload.pop("needs_capture", None)
    return payload


async def _run_binance_connect_job(job_id: str, account_type: str) -> None:
    def on_phase(phase: str, data: dict) -> None:
        _CONNECT_JOBS[job_id]["phase"] = phase
        _CONNECT_JOBS[job_id]["phases"][phase] = data
        if data.get("status") == "running":
            _CONNECT_JOBS[job_id]["status"] = "running"

    job = _CONNECT_JOBS.get(job_id) or {}
    user_id = int(job.get("user_id") or 0)

    try:
        _CONNECT_JOBS[job_id]["status"] = "running"
        result = await run_binance_connect_pipeline(
            user_id=user_id,
            account_type=account_type,
            on_phase=on_phase,
        )
        wac_phase = (result.get("phases") or {}).get("wac") or {}
        job_update = {
            "status": "done",
            "phase": "done",
            "orphans": result.get("orphans", []),
            "trades_created": wac_phase.get("trades_created", 0),
            "fills_processed": wac_phase.get("fills_processed", 0),
            "finished_at": datetime.utcnow().isoformat() + "Z",
        }
        if result.get("ws_error"):
            job_update["ws_error"] = _CONNECT_JOB_WS_ERROR
            job_update["ws_status"] = "failed"
        else:
            job_update["ws_status"] = "connected"
        _CONNECT_JOBS[job_id].update(job_update)
        try:
            await capture_binance_portfolio(user_id)
        except Exception:
            logger.warning("Portfolio snapshot after spot connect failed for user %s", user_id)
    except Exception as exc:
        logger.exception("Binance connect job %s failed", job_id)
        _CONNECT_JOBS[job_id].update(
            {
                "status": "failed",
                "phase": "failed",
                "error": _job_error_detail(exc, _CONNECT_JOB_PUBLIC_ERROR),
                "finished_at": datetime.utcnow().isoformat() + "Z",
            }
        )


async def _run_binance_futures_job(job_id: str) -> None:
    """Import raw USDT-M futures fills for the job's user (no WAC)."""
    job = _CONNECT_JOBS.get(job_id) or {}
    user_id = int(job.get("user_id") or 0)
    db = SessionLocal()
    try:
        _CONNECT_JOBS[job_id]["status"] = "running"
        _CONNECT_JOBS[job_id]["phase"] = "futures"
        _CONNECT_JOBS[job_id]["phases"]["futures"] = {"status": "running"}

        service = ExchangeService.from_db_credentials("binance", db, user_id=user_id)
        try:
            service.enable_futures_mode()
            await service.client.load_markets()
            await service._prepare_client_time()
            stats = await backfill_futures_trades(db, service.client, user_id)
        finally:
            await service.close()

        # Aggregate raw fills into closed trades (flat-to-flat, long + short).
        agg_stats = process_futures_fills(db, user_id)
        stats = {**stats, **agg_stats}

        # Start the live futures user-data streams (USDT-M + COIN-M). Best-effort:
        # the REST import above already succeeded, so a WS failure must not fail
        # the whole job.
        try:
            await start_futures_ws(user_id)
            stats["ws_status"] = "connected"
        except Exception as ws_exc:
            logger.warning("Futures WS start failed for user %s: %s", user_id, ws_exc)
            stats["ws_status"] = "failed"

        _CONNECT_JOBS[job_id]["phases"]["futures"] = {"status": "done", **stats}
        _CONNECT_JOBS[job_id].update(
            {
                "status": "done",
                "phase": "done",
                "trades_created": stats.get("trades_created", 0),
                "fills_created": stats.get("fills_created", 0),
                "symbols_synced": stats.get("symbols_synced", 0),
                "ws_status": stats.get("ws_status", "unknown"),
                "finished_at": datetime.utcnow().isoformat() + "Z",
            }
        )
        try:
            await capture_binance_portfolio(user_id)
        except Exception:
            logger.warning("Portfolio snapshot after futures connect failed for user %s", user_id)
    except Exception as exc:
        logger.exception("Binance futures job %s failed", job_id)
        _CONNECT_JOBS[job_id].update(
            {
                "status": "failed",
                "phase": "failed",
                "error": _job_error_detail(exc, _CONNECT_JOB_PUBLIC_ERROR),
                "finished_at": datetime.utcnow().isoformat() + "Z",
            }
        )
    finally:
        db.close()


@app.post("/api/v1/exchanges/binance/sync-trades")
async def sync_binance_trades(
    payload: ExchangeSyncTradesRequest,
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """Legacy alias — runs full connect pipeline (balance + backfill + WAC + WS)."""
    _normalize_account_type(payload.account_type)
    return await start_binance_connect(db=db, current_user=current_user)


@app.get("/api/v1/exchanges/binance/sync-trades/{job_id}")
async def get_binance_sync_status(
    job_id: str,
    current_user: UserModel = Depends(get_current_user),
):
    """Legacy alias for connect job status."""
    return _get_connect_job_for_user(job_id, current_user.id)


@app.get("/api/v1/trades")
async def get_trades(
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Return all trades as a list of objects with date, pair, type, entry, exit, quantity, pnl, commission.
    """
    try:
        connected = connected_exchange_names(db, current_user.id)
        trades: List[TradeModel] = (
            db.query(TradeModel)
            .filter(
                TradeModel.user_id == current_user.id,
                visible_trades_sqlalchemy_filter(connected),
            )
            .order_by(TradeModel.date.desc())
            .all()
        )
    except Exception as exc:
        raise _internal_error(exc) from exc

    visible = [t for t in trades if not _is_legacy_raw_fill_row(t)]
    if needs_alpha_fill(visible):
        asyncio.create_task(run_in_threadpool(fill_alpha_beta_for_user, current_user.id))
    return [_trade_to_dict(t) for t in visible]


@app.get("/api/v1/trades/wvl")
async def get_trades_wvl(
    start_date: date_type = Query(
        ...,
        description="Week start (Monday), YYYY-MM-DD",
    ),
    end_date: date_type = Query(
        ...,
        description="Week end (Sunday), YYYY-MM-DD",
    ),
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Wins vs Losses: trade counts per calendar day (Mon–Sun window).
    Win = pnl > 0, Loss = pnl < 0 (pnl == 0 or null excluded).
    """
    if end_date < start_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="end_date must be on or after start_date",
        )
    expected_week_end = start_date + timedelta(days=6)
    if end_date != expected_week_end:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="end_date must be start_date + 6 days (Monday–Sunday WvL week)",
        )

    start_dt = datetime.combine(start_date, time.min)
    end_exclusive = datetime.combine(start_date + timedelta(days=7), time.min)

    try:
        connected = connected_exchange_names(db, current_user.id)
        rows: List[TradeModel] = (
            db.query(TradeModel)
            .filter(
                TradeModel.user_id == current_user.id,
                TradeModel.date >= start_dt,
                TradeModel.date < end_exclusive,
                visible_trades_sqlalchemy_filter(connected),
            )
            .all()
        )
    except Exception as exc:
        raise _internal_error(exc) from exc

    counts: dict[date_type, dict[str, int]] = defaultdict(lambda: {"wins": 0, "losses": 0})
    for t in rows:
        if t.date is None or t.pnl is None:
            continue
        try:
            pnl_f = float(t.pnl)
        except (TypeError, ValueError):
            continue
        day = t.date.date() if isinstance(t.date, datetime) else t.date
        if day < start_date or day > start_date + timedelta(days=6):
            continue
        if pnl_f > 0:
            counts[day]["wins"] += 1
        elif pnl_f < 0:
            counts[day]["losses"] += 1

    weekday_labels = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    series: List[Dict[str, Any]] = []
    for i in range(7):
        day = start_date + timedelta(days=i)
        c = counts.get(day, {"wins": 0, "losses": 0})
        series.append(
            {
                "date": day.isoformat(),
                "label": weekday_labels[day.weekday()],
                "wins": c["wins"],
                "losses": c["losses"],
            }
        )

    return {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "series": series,
    }


def _trade_float(value: Any) -> float:
    if value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _naive_trade_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo is not None else value
    if isinstance(value, date_type):
        return datetime.combine(value, time.min)
    return None


def _pct_change(curr: float | None, prev: float | None) -> float | None:
    if curr is None or prev is None:
        return None
    if not (isinstance(curr, (int, float)) and isinstance(prev, (int, float))):
        return None
    if abs(prev) < 1e-12:
        return None
    return (float(curr) - float(prev)) / abs(float(prev)) * 100.0


def _compute_key_metrics(rows: List[TradeModel]) -> Dict[str, Any]:
    total_trades = len(rows)
    sum_pnl = 0.0
    sum_commission = 0.0
    sum_positive_pnl = 0.0
    sum_negative_pnl = 0.0
    winners = 0
    losers = 0

    for t in rows:
        pnl = _trade_float(t.pnl)
        comm = _trade_float(t.commission)
        sum_pnl += pnl
        sum_commission += comm
        if t.pnl is not None:
            if pnl > 0:
                winners += 1
                sum_positive_pnl += pnl
            elif pnl < 0:
                losers += 1
                sum_negative_pnl += pnl

    total_net_profit = sum_pnl - sum_commission

    loss_magnitude = abs(sum_negative_pnl)
    profit_factor: float | None
    if loss_magnitude > 1e-12:
        profit_factor = sum_positive_pnl / loss_magnitude
    else:
        profit_factor = None

    cumulative = 0.0
    peak = 0.0
    max_drawdown = 0.0
    for t in rows:
        net = _trade_float(t.pnl) - _trade_float(t.commission)
        cumulative += net
        peak = max(peak, cumulative)
        max_drawdown = max(max_drawdown, peak - cumulative)

    if peak > max(max_drawdown * 0.05, 1e-6):
        max_drawdown_percent = max_drawdown / peak * 100.0
    elif max_drawdown > 1e-12:
        max_drawdown_percent = 100.0
    else:
        max_drawdown_percent = 0.0

    percent_profitable = (
        (winners / total_trades * 100.0) if total_trades > 0 else 0.0
    )
    avg_trade = (total_net_profit / total_trades) if total_trades > 0 else 0.0
    avg_winning_trade = (sum_positive_pnl / winners) if winners > 0 else 0.0
    avg_losing_trade = (sum_negative_pnl / losers) if losers > 0 else 0.0
    realized_rr: float | None
    if losers > 0 and abs(avg_losing_trade) > 1e-12:
        realized_rr = avg_winning_trade / abs(avg_losing_trade)
    else:
        realized_rr = None

    return {
        "total_net_profit": total_net_profit,
        "profit_factor": profit_factor,
        "total_trades": total_trades,
        "winners": winners,
        "losers": losers,
        "max_drawdown": max_drawdown,
        "max_drawdown_percent": max_drawdown_percent,
        "percent_profitable": percent_profitable,
        "avg_trade": avg_trade,
        "avg_winning_trade": avg_winning_trade,
        "avg_losing_trade": avg_losing_trade,
        "realized_rr": realized_rr,
    }


@app.get("/api/v1/trades/stats")
async def get_trades_stats(
    period: str = Query("all"),
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Key Metrics / Stats for dashboard: TNP, profit factor, trade counts, max drawdown, etc.
    period: 1w | 1m | all
    """
    key = (period or "all").strip().lower()
    if key not in {"1w", "1m", "all"}:
        key = "all"

    try:
        connected = connected_exchange_names(db, current_user.id)
        rows: List[TradeModel] = (
            db.query(TradeModel)
            .filter(
                TradeModel.user_id == current_user.id,
                visible_trades_sqlalchemy_filter(connected),
            )
            .order_by(TradeModel.date.asc())
            .all()
        )
    except Exception as exc:
        raise _internal_error(exc) from exc

    today = date_type.today()
    if key == "1w":
        current_start = today - timedelta(days=6)
        previous_start = today - timedelta(days=13)
        previous_end = current_start
    elif key == "1m":
        current_start = today - timedelta(days=29)
        previous_start = today - timedelta(days=59)
        previous_end = current_start
    else:
        current_start = None
        previous_start = None
        previous_end = None

    def _day(trade: TradeModel) -> date_type | None:
        dt = _naive_trade_dt(trade.date)
        return dt.date() if dt is not None else None

    current_rows = [
        t
        for t in rows
        if current_start is None or ((d := _day(t)) is not None and d >= current_start)
    ]
    previous_rows = [
        t
        for t in rows
        if previous_start is not None
        and previous_end is not None
        and (d := _day(t)) is not None
        and previous_start <= d < previous_end
    ]

    stats = _compute_key_metrics(current_rows)
    prev = _compute_key_metrics(previous_rows) if current_start is not None else None
    stats["period"] = key
    stats["total_net_profit_change_pct"] = (
        _pct_change(stats["total_net_profit"], prev["total_net_profit"]) if prev else None
    )
    stats["avg_trade_change_pct"] = (
        _pct_change(stats["avg_trade"], prev["avg_trade"]) if prev else None
    )
    stats["realized_rr_change_pct"] = (
        _pct_change(stats["realized_rr"], prev["realized_rr"]) if prev else None
    )
    return stats


@app.get("/api/v1/trades/ftr-report")
async def get_trades_ftr_report(
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Full Trading Report: extended metrics for the FTR widget.
    MFE/MAE prefer kline high/low persisted on the trade; otherwise entry/exit proxy.
    """
    try:
        connected = connected_exchange_names(db, current_user.id)
        rows: List[TradeModel] = (
            db.query(TradeModel)
            .filter(
                TradeModel.user_id == current_user.id,
                visible_trades_sqlalchemy_filter(connected),
            )
            .order_by(TradeModel.date.asc())
            .all()
        )
    except Exception as exc:
        raise _internal_error(exc) from exc

    total_trades = len(rows)
    sum_pnl = 0.0
    sum_commission = 0.0
    sum_positive_pnl = 0.0
    sum_negative_pnl = 0.0
    winners = 0
    losers = 0
    gross_profit = 0.0
    gross_loss = 0.0
    largest_win = 0.0
    largest_loss = 0.0

    max_win_streak = 0
    max_loss_streak = 0
    cur_win = 0
    cur_loss = 0

    mfe_pts_list: List[float] = []
    mae_pts_list: List[float] = []
    mfe_pct_list: List[float] = []
    mae_pct_list: List[float] = []
    duration_seconds: List[float] = []

    dates_for_span: List[datetime] = []

    for t in rows:
        pnl = _trade_float(t.pnl)
        comm = _trade_float(t.commission)
        sum_pnl += pnl
        sum_commission += comm
        if t.pnl is not None:
            if pnl > 0:
                winners += 1
                gross_profit += pnl
                sum_positive_pnl += pnl
                largest_win = max(largest_win, pnl)
                cur_win += 1
                cur_loss = 0
                max_win_streak = max(max_win_streak, cur_win)
            elif pnl < 0:
                losers += 1
                gross_loss += pnl
                sum_negative_pnl += pnl
                largest_loss = min(largest_loss, pnl)
                cur_loss += 1
                cur_win = 0
                max_loss_streak = max(max_loss_streak, cur_loss)
            else:
                cur_win = 0
                cur_loss = 0
        else:
            cur_win = 0
            cur_loss = 0

        if t.date is not None:
            dates_for_span.append(t.date if isinstance(t.date, datetime) else datetime.combine(t.date, time.min))

        stored = trade_mfe_mae(t)
        if stored is not None:
            mfe, mae, mfe_pct, mae_pct = stored
            mfe_pts_list.append(mfe)
            mae_pts_list.append(mae)
            mfe_pct_list.append(mfe_pct)
            mae_pct_list.append(mae_pct)
        else:
            ep = t.entry_price
            xp = t.exit_price
            if ep is not None and xp is not None:
                try:
                    e = float(ep)
                    x = float(xp)
                except (TypeError, ValueError):
                    e = x = None
                if e is not None and x is not None and e != 0:
                    side = (t.side or "").strip().lower()
                    if side.startswith("s"):
                        mfe = max(0.0, e - x)
                        mae = max(0.0, x - e)
                    else:
                        mfe = max(0.0, x - e)
                        mae = max(0.0, e - x)
                    mfe_pts_list.append(mfe)
                    mae_pts_list.append(mae)
                    mfe_pct_list.append((mfe / abs(e)) * 100.0)
                    mae_pct_list.append((mae / abs(e)) * 100.0)

        if t.date is not None and t.closed_at is not None:
            d0 = t.date if isinstance(t.date, datetime) else datetime.combine(t.date, time.min)
            c0 = t.closed_at if isinstance(t.closed_at, datetime) else datetime.combine(t.closed_at, time.min)
            delta = (c0 - d0).total_seconds()
            if delta >= 0:
                duration_seconds.append(delta)

    total_net_profit = sum_pnl - sum_commission
    total_profit_gross_minus_loss = gross_profit + gross_loss

    loss_magnitude = abs(sum_negative_pnl)
    profit_factor: float | None
    if loss_magnitude > 1e-12:
        profit_factor = sum_positive_pnl / loss_magnitude
    else:
        profit_factor = None

    cumulative = 0.0
    peak = float("-inf")
    max_drawdown = 0.0
    for t in rows:
        net = _trade_float(t.pnl) - _trade_float(t.commission)
        cumulative += net
        peak = max(peak, cumulative)
        max_drawdown = max(max_drawdown, peak - cumulative)

    max_drawdown_percent = (max_drawdown / peak * 100.0) if peak > 1e-12 else 0.0

    percent_profitable = (
        (winners / total_trades * 100.0) if total_trades > 0 else 0.0
    )
    avg_trade = (total_net_profit / total_trades) if total_trades > 0 else 0.0

    avg_winning_trade = (gross_profit / winners) if winners > 0 else 0.0
    avg_losing_trade = (gross_loss / losers) if losers > 0 else 0.0

    avg_win_lose_ratio: float | None
    if losers > 0 and avg_losing_trade != 0:
        avg_win_lose_ratio = avg_winning_trade / abs(avg_losing_trade)
    else:
        avg_win_lose_ratio = None

    if dates_for_span:
        first_d = min(dates_for_span)
        last_d = max(dates_for_span)
        span_days = max(1, (last_d - first_d).days + 1)
    else:
        span_days = 1

    weeks = span_days / 7.0
    months = span_days / 30.0
    profit_per_day = total_net_profit / span_days
    profit_per_week = total_net_profit / weeks if weeks > 0 else total_net_profit
    profit_per_month = total_net_profit / months if months > 0 else total_net_profit
    trades_per_day = total_trades / span_days

    def _avg(xs: List[float]) -> float:
        return sum(xs) / len(xs) if xs else 0.0

    avg_time_seconds = _avg(duration_seconds)
    avg_mfe_points = _avg(mfe_pts_list)
    avg_mae_points = _avg(mae_pts_list)
    avg_mfe_percent = _avg(mfe_pct_list)
    avg_mae_percent = _avg(mae_pct_list)

    if any(getattr(t, "mfe_points", None) is None for t in rows):
        asyncio.create_task(run_in_threadpool(fill_mfe_mae_for_user, current_user.id))

    return {
        "total_profit_gross_minus_loss": total_profit_gross_minus_loss,
        "total_net_profit": total_net_profit,
        "total_trades": total_trades,
        "profit_per_week": profit_per_week,
        "profit_per_month": profit_per_month,
        "profit_per_day": profit_per_day,
        "profit_factor": profit_factor,
        "percent_profitable": percent_profitable,
        "max_drawdown": max_drawdown,
        "max_drawdown_percent": max_drawdown_percent,
        "max_consecutive_winners": max_win_streak,
        "max_consecutive_losers": max_loss_streak,
        "largest_winning_trade": largest_win,
        "largest_losing_trade": largest_loss,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "commission_total": sum_commission,
        "avg_winning_trade": avg_winning_trade,
        "avg_win_lose_ratio": avg_win_lose_ratio,
        "avg_trade": avg_trade,
        "avg_time_in_market_seconds": avg_time_seconds,
        "avg_mfe_points": avg_mfe_points,
        "avg_mfe_percent": avg_mfe_percent,
        "avg_mae_points": avg_mae_points,
        "avg_mae_percent": avg_mae_percent,
        "avg_losing_trade": avg_losing_trade,
        "winning_trades_count": winners,
        "losing_trades_count": losers,
        "trades_per_day": trades_per_day,
    }


@app.post("/api/v1/trades", response_model=TradeSchema, status_code=status.HTTP_201_CREATED)
async def create_trade(
    request: Request,
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Create a new trade record in the database and return it.
    """
    body_bytes = await request.body()
    trade_in = TradeCreate.model_validate_json(body_bytes)

    try:
        # Treat trades created via the UI as manual by default; user_id always from server
        trade = TradeModel(
            **trade_in.model_dump(),
            is_manual=True,
            user_id=current_user.id,
        )
        db.add(trade)
        db.commit()
        db.refresh(trade)
    except Exception as exc:
        db.rollback()
        raise _internal_error(exc) from exc

    return trade


@app.delete("/api/v1/trades/{trade_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_trade(
    trade_id: UUID,
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Delete a trade by ID if it is marked as manual.
    """
    trade: TradeModel | None = db.get(TradeModel, trade_id)
    if trade is None:
        raise HTTPException(status_code=404, detail="Trade not found")
    if trade.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Trade not found")

    if not trade.is_manual:
        raise HTTPException(
            status_code=403, detail="Cannot delete API-integrated trades"
        )

    try:
        db.delete(trade)
        db.commit()
    except Exception as exc:
        db.rollback()
        raise _internal_error(exc) from exc


@app.patch("/api/v1/trades/{trade_id}", response_model=TradeSchema)
async def update_trade(
    trade_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Partial update of trade fields (notes, prices, quantities, custom_fields, etc.).
    """
    body_bytes = await request.body()
    trade_in = TradeUpdate.model_validate_json(body_bytes)

    trade: TradeModel | None = db.get(TradeModel, trade_id)
    if trade is None:
        raise HTTPException(status_code=404, detail="Trade not found")
    if trade.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Trade not found")

    update_data = trade_in.model_dump(exclude_unset=True)
    update_data.pop("user_id", None)

    field_names = (
        "date",
        "pair",
        "side",
        "entry_price",
        "exit_price",
        "quantity",
        "pnl",
        "commission",
        "notes",
        "ai_report",
        "custom_fields",
    )
    for key in field_names:
        if key in update_data:
            setattr(trade, key, update_data[key])

    try:
        db.add(trade)
        db.commit()
        db.refresh(trade)
    except Exception as exc:
        db.rollback()
        raise _internal_error(exc) from exc

    return trade


@app.post("/api/v1/trades/{trade_id}/analyze")
async def analyze_trade_endpoint(
    trade_id: UUID,
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Run GPT-4o-mini analysis for a trade and persist the result in ai_report.
    """
    trade: TradeModel | None = db.get(TradeModel, trade_id)
    if trade is None:
        raise HTTPException(status_code=404, detail="Trade not found")
    if trade.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Trade not found")

    try:
        reserve_analyze(current_user.id)
    except AiQuotaExceeded as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=exc.detail,
        ) from exc

    try:
        report = await run_in_threadpool(analyze_trade_sync, trade, current_user.id)
    except AIAnalysisError as exc:
        logger.exception("AI analysis failed")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="AI analysis is temporarily unavailable. Please try again later.",
        ) from exc

    trade.ai_report = report
    try:
        db.add(trade)
        db.commit()
        db.refresh(trade)
    except Exception as exc:
        db.rollback()
        raise _internal_error(exc) from exc

    return {
        "id": str(trade.id),
        "ai_report": _normalize_ai_report_for_api(trade.ai_report),
    }


@app.get("/api/v1/chat/sessions")
def list_chat_sessions(
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """Sidebar: chat history for the authenticated user."""
    try:
        return chat_svc.list_sessions(db, current_user.id)
    except Exception as exc:
        raise _internal_error(exc) from exc


@app.get("/api/v1/chat/sessions/{session_id}/messages")
def list_chat_session_messages(
    session_id: UUID,
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    try:
        session: ChatSessionModel | None = db.get(ChatSessionModel, session_id)
        if session is None or session.user_id != current_user.id:
            raise HTTPException(status_code=404, detail="Session not found")
        return chat_svc.list_session_messages(db, session_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise _internal_error(exc) from exc


@app.post("/api/v1/chat/send")
def post_chat_send(
    body: ChatSendRequest,
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    print(
        "[chat/send] start session_id=",
        body.session_id,
        "msg_len=",
        len(body.message or ""),
        "user_id=",
        current_user.id,
        flush=True,
    )
    try:
        result = chat_svc.send_chat(
            db,
            current_user.id,
            body.session_id,
            body.message,
        )
        print("[chat/send] OK session_id=", result.get("session_id"), flush=True)
        return result
    except AiQuotaExceeded as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=exc.detail,
        ) from exc
    except chat_svc.ChatServiceError as exc:
        detail = str(exc)
        if detail == "Empty message":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=detail,
            ) from exc
        if detail == "Session not found":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=detail,
            ) from exc
        logger.exception("Chat service error")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The assistant is temporarily unavailable. Please try again later.",
        ) from exc
    except Exception as exc:
        logger.exception("Chat send internal error")
        print("[chat/send] INTERNAL ERROR:", repr(exc), flush=True)
        # In development surface a short reason so the UI is debuggable.
        if (os.getenv("ENVIRONMENT") or "").strip().lower() == "development":
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Chat internal error: {type(exc).__name__}: {exc}",
            ) from exc
        raise _internal_error(exc) from exc


def get_db_sync():
    """
    Synchronous DB dependency using SessionLocal directly.
    This is provided in case you prefer not to use the async
    context manager from database.get_db in some contexts.
    """
    db: Session = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@app.get("/api/v1/trades/export")
async def export_trades(
    db: Session = Depends(get_db),
    current_user: UserModel = Depends(get_current_user),
):
    """
    Export all trades to an Excel file.
    """
    try:
        connected = connected_exchange_names(db, current_user.id)
        trades: List[TradeModel] = (
            db.query(TradeModel)
            .filter(
                TradeModel.user_id == current_user.id,
                visible_trades_sqlalchemy_filter(connected),
            )
            .order_by(TradeModel.date.desc())
            .all()
        )
    except Exception as exc:
        raise _internal_error(exc) from exc

    if not trades:
        raise HTTPException(
            status_code=404, detail="No trades available to export."
        )

    rows: List[Dict[str, Any]] = []
    for t in trades:
        rows.append(
            {
                "Date": t.date.isoformat() if t.date else None,
                "Pair": t.pair,
                "Type": t.side,
                "Entry Price": float(t.entry_price) if t.entry_price is not None else None,
                "Exit Price": float(t.exit_price) if t.exit_price is not None else None,
                "Quantity": float(t.quantity) if t.quantity is not None else None,
                "P&L": float(t.pnl) if t.pnl is not None else None,
                "Commission": float(t.commission) if t.commission is not None else None,
                "Notes": t.notes,
                "AI Insights": t.ai_report
                if t.ai_report and str(t.ai_report).strip() not in ("", "Analysis pending...")
                else "",
            }
        )

    df = pd.DataFrame(rows)

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Trades")

    buf.seek(0)

    today_str = date_type.today().isoformat()
    filename = f"cryptelix_trades_{today_str}.xlsx"

    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"'
    }

    return StreamingResponse(
        buf,
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers=headers,
    )

