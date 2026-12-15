import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Copy, ExternalLink, RefreshCw, Search } from 'lucide-react';

import { apiFetch } from '../lib/apiClient';

export type DexNetwork = 'solana' | 'eth' | 'base' | 'bsc' | 'arbitrum';
export type DexSort = 'volume' | 'tvl';

export type DexLiquidityPrefs = {
  symbol: string;
  coinId: string;
  network: DexNetwork;
  sort: DexSort;
  verifiedOnly: boolean;
};

type PoolRow = {
  pool_address: string;
  name: string;
  dex?: string | null;
  reserve_usd?: number | null;
  volume_24h_usd?: number | null;
  vol_tvl?: number | null;
  price_usd?: number | null;
  fee_pct?: number | null;
  buys_24h?: number | null;
  sells_24h?: number | null;
  verified?: boolean;
};

type DexLiquidityPayload = {
  coin_id: string;
  symbol: string;
  name: string;
  image?: string | null;
  network: DexNetwork | string;
  token_address: string;
  sort?: DexSort;
  verified_only?: boolean;
  pools: PoolRow[];
  pools_reserve_usd?: number | null;
  pools_volume_24h_usd?: number | null;
  geckoterminal_token_url?: string | null;
  cached?: boolean;
  fetched_at?: string;
};

type SearchHit = {
  coin_id: string;
  symbol: string;
  name: string;
  market_cap_rank?: number | null;
  thumb?: string | null;
};

const NETWORKS: { id: DexNetwork; label: string }[] = [
  { id: 'solana', label: 'Solana' },
  { id: 'eth', label: 'Ethereum' },
  { id: 'base', label: 'Base' },
  { id: 'bsc', label: 'BNB' },
  { id: 'arbitrum', label: 'Arbitrum' },
];

const QUICK_COINS: { symbol: string; coinId: string; network: DexNetwork }[] = [
  { symbol: 'SOL', coinId: 'solana', network: 'solana' },
  { symbol: 'BONK', coinId: 'bonk', network: 'solana' },
  { symbol: 'WIF', coinId: 'dogwifcoin', network: 'solana' },
  { symbol: 'ETH', coinId: 'ethereum', network: 'eth' },
  { symbol: 'PEPE', coinId: 'pepe', network: 'eth' },
  { symbol: 'LINK', coinId: 'chainlink', network: 'eth' },
];

const MAX_QUERY_LEN = 24;
const SEARCH_DEBOUNCE_MS = 500;

const DEFAULT_PREFS: DexLiquidityPrefs = {
  symbol: 'BONK',
  coinId: 'bonk',
  network: 'solana',
  sort: 'volume',
  verifiedOnly: true,
};

/** Letters + digits only; keep mixed case; strip specials. */
export function sanitizeSearchInput(raw: string): string {
  return raw.replace(/[^a-zA-Z0-9]/g, '').slice(0, MAX_QUERY_LEN);
}

function isSafeCoinId(raw: string): boolean {
  return /^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(raw) && raw.length <= 64;
}

function isDexNetwork(v: unknown): v is DexNetwork {
  return (
    v === 'solana' || v === 'eth' || v === 'base' || v === 'bsc' || v === 'arbitrum'
  );
}

function isDexSort(v: unknown): v is DexSort {
  return v === 'volume' || v === 'tvl';
}

export function parseDexLiquidityPrefs(raw: unknown): DexLiquidityPrefs {
  const d = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  const symbol =
    sanitizeSearchInput(String(d.symbol ?? DEFAULT_PREFS.symbol)) || DEFAULT_PREFS.symbol;
  const coinIdRaw = String(d.coinId ?? d.coin_id ?? '').trim().toLowerCase();
  const coinId = isSafeCoinId(coinIdRaw)
    ? coinIdRaw
    : symbol.toUpperCase() === DEFAULT_PREFS.symbol
      ? DEFAULT_PREFS.coinId
      : '';
  return {
    symbol,
    coinId,
    network: isDexNetwork(d.network) ? d.network : DEFAULT_PREFS.network,
    sort: isDexSort(d.sort) ? d.sort : DEFAULT_PREFS.sort,
    verifiedOnly: d.verifiedOnly === undefined ? true : Boolean(d.verifiedOnly),
  };
}

function parseApiError(text: string, status: number): string {
  try {
    const j = JSON.parse(text) as { detail?: unknown };
    if (typeof j.detail === 'string') return j.detail;
  } catch {
    /* plain */
  }
  return text || `HTTP ${status}`;
}

function formatUsd(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n)) return '—';
  if (Math.abs(n) >= 1e9) return `$${(n / 1e9).toFixed(2)}B`;
  if (Math.abs(n) >= 1e6) return `$${(n / 1e6).toFixed(2)}M`;
  if (Math.abs(n) >= 1e3) return `$${(n / 1e3).toFixed(1)}K`;
  return `$${n.toFixed(2)}`;
}

function formatPrice(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n)) return '—';
  if (n >= 1) return `$${n.toFixed(4)}`;
  if (n >= 0.0001) return `$${n.toFixed(6)}`;
  return `$${n.toExponential(2)}`;
}

function formatRatio(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n) || n < 0) return '—';
  if (n > 999) return '>999x';
  if (n >= 100) return `${n.toFixed(0)}x`;
  return `${n.toFixed(2)}x`;
}

function gtPoolUrl(network: string, poolAddress: string): string {
  return `https://www.geckoterminal.com/${network}/pools/${poolAddress}`;
}

interface DexLiquidityWidgetProps {
  initialData?: unknown;
  onPersistPrefs?: (prefs: DexLiquidityPrefs) => void;
}

export function DexLiquidityWidget({ initialData, onPersistPrefs }: DexLiquidityWidgetProps) {
  const initial = useMemo(() => parseDexLiquidityPrefs(initialData), [initialData]);
  const [symbol, setSymbol] = useState(initial.symbol);
  const [coinId, setCoinId] = useState(initial.coinId);
  const [network, setNetwork] = useState<DexNetwork>(initial.network);
  const [sort, setSort] = useState<DexSort>(initial.sort);
  const [verifiedOnly, setVerifiedOnly] = useState(initial.verifiedOnly);
  const [query, setQuery] = useState(initial.symbol);
  const [hits, setHits] = useState<SearchHit[]>([]);
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchLoading, setSearchLoading] = useState(false);
  const [data, setData] = useState<DexLiquidityPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState<string | null>(null);
  const skipPersist = useRef(true);
  const onPersistRef = useRef(onPersistPrefs);
  const searchSeq = useRef(0);
  const wrapRef = useRef<HTMLDivElement | null>(null);
  onPersistRef.current = onPersistPrefs;

  const prefs: DexLiquidityPrefs = useMemo(
    () => ({ symbol, coinId, network, sort, verifiedOnly }),
    [symbol, coinId, network, sort, verifiedOnly]
  );

  useEffect(() => {
    if (skipPersist.current) {
      skipPersist.current = false;
      return;
    }
    onPersistRef.current?.(prefs);
  }, [prefs]);

  const fetchLiquidity = useCallback(
    async (opts?: { fresh?: boolean }) => {
      setLoading(true);
      setError(null);
      try {
        const qs = new URLSearchParams({
          network,
          sort,
          verified_only: verifiedOnly ? 'true' : 'false',
        });
        if (opts?.fresh) qs.set('fresh', 'true');
        if (coinId) qs.set('coin_id', coinId);
        else qs.set('symbol', symbol);
        const res = await apiFetch(`/api/v1/market/dex-liquidity?${qs}`);
        if (!res.ok) throw new Error(parseApiError(await res.text(), res.status));
        setData((await res.json()) as DexLiquidityPayload);
      } catch (e) {
        setData(null);
        setError(e instanceof Error ? e.message : 'Failed to load DEX liquidity');
      } finally {
        setLoading(false);
      }
    },
    [coinId, network, sort, symbol, verifiedOnly]
  );

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      setLoading(true);
      setError(null);
      try {
        const qs = new URLSearchParams({
          network,
          sort,
          verified_only: verifiedOnly ? 'true' : 'false',
        });
        if (coinId) qs.set('coin_id', coinId);
        else qs.set('symbol', symbol);
        const res = await apiFetch(`/api/v1/market/dex-liquidity?${qs}`);
        if (cancelled) return;
        if (!res.ok) throw new Error(parseApiError(await res.text(), res.status));
        setData((await res.json()) as DexLiquidityPayload);
      } catch (e) {
        if (cancelled) return;
        setData(null);
        setError(e instanceof Error ? e.message : 'Failed to load DEX liquidity');
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [coinId, network, sort, symbol, verifiedOnly]);

  useEffect(() => {
    const q = sanitizeSearchInput(query);
    if (q.length < 1 || !searchOpen) {
      if (!searchOpen) setSearchLoading(false);
      return;
    }
    if (q.toLowerCase() === symbol.toLowerCase() && coinId) {
      setHits([]);
      setSearchLoading(false);
      return;
    }
    const seq = ++searchSeq.current;
    setSearchLoading(true);
    const timer = window.setTimeout(async () => {
      try {
        const res = await apiFetch(
          `/api/v1/market/coin-search?${new URLSearchParams({ q })}`
        );
        if (seq !== searchSeq.current) return;
        if (!res.ok) {
          setHits([]);
          return;
        }
        const body = (await res.json()) as { results?: SearchHit[] };
        setHits(Array.isArray(body.results) ? body.results : []);
      } catch {
        if (seq === searchSeq.current) setHits([]);
      } finally {
        if (seq === searchSeq.current) setSearchLoading(false);
      }
    }, SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [query, searchOpen, symbol, coinId]);

  useEffect(() => {
    const onDoc = (ev: MouseEvent) => {
      if (!wrapRef.current?.contains(ev.target as Node)) setSearchOpen(false);
    };
    document.addEventListener('mousedown', onDoc);
    return () => document.removeEventListener('mousedown', onDoc);
  }, []);

  const selectHit = (hit: SearchHit) => {
    if (!isSafeCoinId(hit.coin_id)) return;
    const label = sanitizeSearchInput(hit.symbol) || sanitizeSearchInput(hit.name) || 'COIN';
    setCoinId(hit.coin_id);
    setSymbol(label);
    setQuery(label);
    setHits([]);
    setSearchOpen(false);
  };

  const pickQuick = (item: (typeof QUICK_COINS)[number]) => {
    setCoinId(item.coinId);
    setSymbol(item.symbol);
    setQuery(item.symbol);
    setNetwork(item.network);
    setHits([]);
    setSearchOpen(false);
  };

  const copyText = async (text: string, label: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(label);
      window.setTimeout(() => setCopied(null), 1400);
    } catch {
      setCopied(null);
    }
  };

  return (
    <div className="flex h-full min-h-0 flex-col gap-2 p-1 text-xs text-gray-300">
      <div className="flex flex-wrap items-center gap-1.5">
        <div ref={wrapRef} className="relative min-w-0 flex-1">
          <div className="flex items-center gap-1 rounded border border-zinc-700 bg-zinc-900 px-2 py-1 focus-within:border-yellow-500/50">
            <Search className="h-3.5 w-3.5 shrink-0 text-gray-500" />
            <input
              type="text"
              value={query}
              maxLength={MAX_QUERY_LEN}
              autoComplete="off"
              spellCheck={false}
              placeholder="Search coin"
              aria-label="Search coin alphanumeric only"
              onFocus={() => setSearchOpen(true)}
              onChange={(e) => {
                setQuery(sanitizeSearchInput(e.target.value));
                setSearchOpen(true);
              }}
              onKeyDown={(e) => {
                if (e.key === 'Escape') setSearchOpen(false);
                if (e.key === 'Enter' && hits[0]) {
                  e.preventDefault();
                  selectHit(hits[0]);
                }
              }}
              className="min-w-0 flex-1 bg-transparent text-xs text-white outline-none placeholder:text-gray-600"
            />
          </div>
          {searchOpen && query.length > 0 && (
            <div className="absolute left-0 right-0 top-full z-20 mt-1 max-h-44 overflow-y-auto rounded border border-zinc-700 bg-zinc-950 shadow-lg">
              {searchLoading && (
                <div className="px-2 py-2 text-[11px] text-gray-500">Searching…</div>
              )}
              {!searchLoading && hits.length === 0 && (
                <div className="px-2 py-2 text-[11px] text-gray-500">No matches</div>
              )}
              {!searchLoading &&
                hits.map((hit) => (
                  <button
                    key={hit.coin_id}
                    type="button"
                    onClick={() => selectHit(hit)}
                    className="flex w-full items-center gap-2 px-2 py-1.5 text-left hover:bg-zinc-900"
                  >
                    <span className="min-w-0 flex-1 truncate text-[11px] text-white">
                      {hit.name}
                      <span className="text-gray-500"> · {hit.symbol}</span>
                    </span>
                  </button>
                ))}
            </div>
          )}
        </div>
        <select
          value={network}
          onChange={(e) => setNetwork(e.target.value as DexNetwork)}
          className="rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-xs text-white outline-none focus:border-yellow-500/50"
        >
          {NETWORKS.map((n) => (
            <option key={n.id} value={n.id}>
              {n.label}
            </option>
          ))}
        </select>
        <button
          type="button"
          onClick={() => void fetchLiquidity({ fresh: true })}
          className="inline-flex items-center gap-1 rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-gray-400 hover:border-zinc-500 hover:text-white"
          title="Force refresh"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
        </button>
      </div>

      <div className="flex flex-wrap items-center gap-1">
        {QUICK_COINS.map((c) => (
          <button
            key={c.coinId}
            type="button"
            onClick={() => pickQuick(c)}
            className={`rounded border px-1.5 py-0.5 text-[10px] ${
              coinId === c.coinId
                ? 'border-yellow-500/40 bg-yellow-500/10 text-yellow-400'
                : 'border-zinc-800 bg-zinc-950 text-gray-500 hover:border-zinc-600 hover:text-gray-300'
            }`}
          >
            {c.symbol}
          </button>
        ))}
      </div>

      <div className="flex flex-wrap items-center gap-1.5">
        <button
          type="button"
          onClick={() => setSort('volume')}
          className={`rounded border px-2 py-0.5 text-[10px] ${
            sort === 'volume'
              ? 'border-yellow-500/40 bg-yellow-500/10 text-yellow-400'
              : 'border-zinc-800 text-gray-500'
          }`}
        >
          Volume
        </button>
        <button
          type="button"
          onClick={() => setSort('tvl')}
          className={`rounded border px-2 py-0.5 text-[10px] ${
            sort === 'tvl'
              ? 'border-yellow-500/40 bg-yellow-500/10 text-yellow-400'
              : 'border-zinc-800 text-gray-500'
          }`}
        >
          TVL
        </button>
        <label className="ml-auto inline-flex cursor-pointer items-center gap-1.5 text-[10px] text-gray-400">
          <input
            type="checkbox"
            checked={!verifiedOnly}
            onChange={(e) => setVerifiedOnly(!e.target.checked)}
            className="rounded border-zinc-600"
          />
          Show unverified
        </label>
      </div>

      {copied && (
        <div className="rounded border border-yellow-500/30 bg-yellow-500/10 px-2 py-1 text-[10px] text-yellow-300">
          Copied {copied}
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-y-auto">
        {error && (
          <div className="rounded border border-red-500/30 bg-red-500/10 px-2 py-2 text-[11px] text-red-300">
            {error}
          </div>
        )}
        {!error && loading && !data && (
          <div className="flex h-24 items-center justify-center text-gray-500">Loading…</div>
        )}
        {!error && data && (
          <div className="flex flex-col gap-2">
            <div className="flex items-center gap-2">
              {data.image ? (
                <img
                  src={data.image}
                  alt=""
                  className="h-7 w-7 rounded-full bg-zinc-800"
                  width={28}
                  height={28}
                />
              ) : (
                <div className="h-7 w-7 rounded-full bg-zinc-800" />
              )}
              <div className="min-w-0 flex-1">
                <div className="truncate text-sm font-medium text-white">
                  {data.name || data.symbol}
                </div>
                <div className="flex items-center gap-1 truncate text-[10px] text-gray-500">
                  <span>{data.network}</span>
                  <span>·</span>
                  <span className="font-mono">{data.token_address.slice(0, 6)}…</span>
                  <button
                    type="button"
                    className="rounded p-0.5 text-gray-500 hover:text-white"
                    title="Copy token address"
                    onClick={() => void copyText(data.token_address, 'token')}
                  >
                    <Copy className="h-3 w-3" />
                  </button>
                  {data.geckoterminal_token_url && (
                    <a
                      href={data.geckoterminal_token_url}
                      target="_blank"
                      rel="noreferrer"
                      className="rounded p-0.5 text-gray-500 hover:text-yellow-400"
                      title="Open on GeckoTerminal"
                    >
                      <ExternalLink className="h-3 w-3" />
                    </a>
                  )}
                </div>
              </div>
            </div>

            <div className="grid grid-cols-2 gap-1.5 text-[10px]">
              <div className="rounded border border-zinc-800 bg-zinc-950/80 px-2 py-1.5">
                <div className="text-gray-500">Shown liquidity</div>
                <div className="mt-0.5 tabular-nums text-yellow-400/90">
                  {formatUsd(data.pools_reserve_usd)}
                </div>
              </div>
              <div className="rounded border border-zinc-800 bg-zinc-950/80 px-2 py-1.5">
                <div className="text-gray-500">Shown vol 24h</div>
                <div className="mt-0.5 tabular-nums text-gray-200">
                  {formatUsd(data.pools_volume_24h_usd)}
                </div>
              </div>
            </div>

            <ul className="flex flex-col gap-1">
              {data.pools.length === 0 && (
                <li className="px-1 py-3 text-center text-gray-500">
                  {verifiedOnly ? 'No verified pools' : 'No pools'}
                </li>
              )}
              {data.pools.map((pool) => (
                <li
                  key={pool.pool_address}
                  className="rounded border border-zinc-800/80 bg-zinc-950/60 px-2 py-1.5"
                >
                  <div className="flex items-start gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1">
                        <a
                          href={gtPoolUrl(String(data.network), pool.pool_address)}
                          target="_blank"
                          rel="noreferrer"
                          className="truncate text-[11px] text-white hover:text-yellow-400"
                        >
                          {pool.name}
                        </a>
                        {pool.fee_pct != null && (
                          <span className="rounded bg-zinc-800 px-1 py-0.5 text-[9px] text-gray-300">
                            {pool.fee_pct}%
                          </span>
                        )}
                        {!pool.verified && (
                          <span className="rounded bg-amber-500/15 px-1 py-0.5 text-[9px] text-amber-300">
                            unverified
                          </span>
                        )}
                      </div>
                      <div className="mt-0.5 flex flex-wrap items-center gap-x-2 text-[10px] text-gray-500">
                        <span>{pool.dex || 'DEX'}</span>
                        <span>px {formatPrice(pool.price_usd)}</span>
                        <span>vol/tvl {formatRatio(pool.vol_tvl)}</span>
                        <span>
                          B/S {pool.buys_24h ?? '—'}/{pool.sells_24h ?? '—'}
                        </span>
                      </div>
                    </div>
                    <div className="shrink-0 text-right">
                      <div className="tabular-nums text-[11px] text-yellow-400/90">
                        {formatUsd(pool.reserve_usd)}
                      </div>
                      <div className="tabular-nums text-[10px] text-gray-500">
                        vol {formatUsd(pool.volume_24h_usd)}
                      </div>
                      <div className="mt-0.5 flex justify-end gap-0.5">
                        <button
                          type="button"
                          className="rounded p-0.5 text-gray-600 hover:text-white"
                          title="Copy pool address"
                          onClick={() => void copyText(pool.pool_address, 'pool')}
                        >
                          <Copy className="h-3 w-3" />
                        </button>
                        <a
                          href={gtPoolUrl(String(data.network), pool.pool_address)}
                          target="_blank"
                          rel="noreferrer"
                          className="rounded p-0.5 text-gray-600 hover:text-yellow-400"
                          title="Open pool"
                        >
                          <ExternalLink className="h-3 w-3" />
                        </a>
                      </div>
                    </div>
                  </div>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>

      <p className="border-t border-zinc-800 pt-1.5 text-[10px] leading-snug text-gray-600">
        Min TVL $1k · verified = both tokens on CG · cache ~2m · Refresh = fresh
      </p>
    </div>
  );
}
