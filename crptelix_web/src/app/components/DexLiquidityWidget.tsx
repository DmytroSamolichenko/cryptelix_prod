import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Copy, ExternalLink, Search } from 'lucide-react';

import { apiFetch } from '../lib/apiClient';
import { Chip, CoinAvatar, RefreshButton, Tile, MwShell, mw } from './marketWidgetUi';
import { Dropdown } from './WidgetDropdown';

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
    <MwShell>
      <div className="flex items-center gap-1.5">
        <div ref={wrapRef} className="relative min-w-0 flex-1">
          <div className={mw.input}>
            <Search className="h-3.5 w-3.5 shrink-0 text-zinc-500" />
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
              className="min-w-0 flex-1 bg-transparent text-[1.083em] text-[#e8e4d9] outline-none placeholder:text-zinc-500"
            />
          </div>
          {searchOpen && query.length > 0 && (
            <div className={mw.menu}>
              {searchLoading && (
                <div className="px-2.5 py-2 text-[1em] text-zinc-500">Searching…</div>
              )}
              {!searchLoading && hits.length === 0 && (
                <div className="px-2.5 py-2 text-[1em] text-zinc-500">No matches</div>
              )}
              {!searchLoading &&
                hits.map((hit) => (
                  <button
                    key={hit.coin_id}
                    type="button"
                    onClick={() => selectHit(hit)}
                    className="flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left hover:bg-[#161616]"
                  >
                    <span className="min-w-0 flex-1 truncate text-[1em] text-[#e8e4d9]">
                      {hit.name}
                      <span className="text-zinc-500"> · {hit.symbol}</span>
                    </span>
                  </button>
                ))}
            </div>
          )}
        </div>
        <Dropdown<DexNetwork>
          title="Network"
          value={network}
          onChange={setNetwork}
          options={NETWORKS.map((n) => ({ value: n.id, label: n.label }))}
        />
        <RefreshButton
          loading={loading}
          onClick={() => void fetchLiquidity({ fresh: true })}
          title="Force refresh" aria-label="Force refresh"
        />
      </div>

      <div className="flex flex-wrap gap-1.5">
        {QUICK_COINS.map((c) => (
          <Chip key={c.coinId} small active={coinId === c.coinId} onClick={() => pickQuick(c)}>
            {c.symbol}
          </Chip>
        ))}
      </div>

      <div className="flex flex-wrap items-center gap-1.5">
        <Chip small active={sort === 'volume'} onClick={() => setSort('volume')}>
          Volume
        </Chip>
        <Chip small active={sort === 'tvl'} onClick={() => setSort('tvl')}>
          TVL
        </Chip>
        <label className="ml-auto inline-flex cursor-pointer items-center gap-2 text-[1em] text-zinc-500 hover:text-zinc-300">
          <input
            type="checkbox"
            checked={!verifiedOnly}
            onChange={(e) => setVerifiedOnly(!e.target.checked)}
            className="h-3.5 w-3.5 accent-yellow-500"
          />
          Show unverified
        </label>
      </div>

      {copied && (
        <div className="rounded-lg border border-yellow-500/30 bg-yellow-500/[0.08] px-3 py-1.5 text-[1em] text-yellow-300">
          Copied {copied}
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-y-auto">
        {error && <div className={mw.error}>{error}</div>}
        {!error && loading && !data && (
          <div className="flex h-24 items-center justify-center text-zinc-500">Loading…</div>
        )}
        {!error && data && (
          <div className="flex flex-col gap-3">
            <div className="flex items-center gap-3">
              <CoinAvatar src={data.image} size={36} label={data.symbol} />
              <div className="min-w-0 flex-1">
                <div className="truncate text-[1.25em] font-medium text-[#f5f1e6]">
                  {data.name || data.symbol}
                </div>
                <div className="flex items-center gap-1.5 text-[1em] text-zinc-500">
                  <span className="capitalize">{data.network}</span>
                  <span aria-hidden>·</span>
                  <span className="font-mono">{data.token_address.slice(0, 6)}…</span>
                  <button
                    type="button"
                    className="rounded p-1.5 text-zinc-500 transition-colors hover:text-zinc-200"
                    title="Copy token address" aria-label="Copy token address"
                    onClick={() => void copyText(data.token_address, 'token')}
                  >
                    <Copy className="h-3.5 w-3.5" />
                  </button>
                  {data.geckoterminal_token_url && (
                    <a
                      href={data.geckoterminal_token_url}
                      target="_blank"
                      rel="noreferrer"
                      className="rounded p-1.5 text-zinc-500 transition-colors hover:text-yellow-400"
                      title="Open on GeckoTerminal" aria-label="Open on GeckoTerminal"
                    >
                      <ExternalLink className="h-3.5 w-3.5" />
                    </a>
                  )}
                </div>
              </div>
            </div>

            <div className="grid grid-cols-2 gap-2">
              <Tile
                label="Shown liquidity"
                value={formatUsd(data.pools_reserve_usd)}
                valueClass={mw.accent}
              />
              <Tile label="Shown vol 24h" value={formatUsd(data.pools_volume_24h_usd)} />
            </div>

            <ul className="flex flex-col gap-2">
              {data.pools.length === 0 && (
                <li className={mw.empty}>{verifiedOnly ? 'No verified pools' : 'No pools'}</li>
              )}
              {data.pools.map((pool) => (
                <li key={pool.pool_address} className={mw.row}>
                  <div className="flex items-start gap-3">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <a
                          href={gtPoolUrl(String(data.network), pool.pool_address)}
                          target="_blank"
                          rel="noreferrer"
                          className="truncate text-[1.083em] font-medium text-[#e8e4d9] transition-colors hover:text-yellow-400"
                        >
                          {pool.name}
                        </a>
                        {pool.fee_pct != null && (
                          <span className="rounded bg-zinc-800/80 px-1.5 py-0.5 text-[0.917em] text-zinc-400">
                            {pool.fee_pct}%
                          </span>
                        )}
                        {!pool.verified && (
                          <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[0.917em] text-amber-300">
                            unverified
                          </span>
                        )}
                      </div>
                      <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[0.917em] text-zinc-500">
                        <span>{pool.dex || 'DEX'}</span>
                        <span className="tabular-nums">px {formatPrice(pool.price_usd)}</span>
                        <span className="tabular-nums">vol/tvl {formatRatio(pool.vol_tvl)}</span>
                        <span className="tabular-nums">
                          B/S {pool.buys_24h ?? '—'}/{pool.sells_24h ?? '—'}
                        </span>
                      </div>
                    </div>
                    <div className="shrink-0 text-right">
                      <div className="text-[1.083em] font-medium tabular-nums text-yellow-400">
                        {formatUsd(pool.reserve_usd)}
                      </div>
                      <div className="text-[0.917em] tabular-nums text-zinc-500">
                        vol {formatUsd(pool.volume_24h_usd)}
                      </div>
                      <div className="mt-1 flex justify-end gap-1">
                        <button
                          type="button"
                          className="rounded p-1.5 text-zinc-500 transition-colors hover:text-zinc-200"
                          title="Copy pool address" aria-label="Copy pool address"
                          onClick={() => void copyText(pool.pool_address, 'pool')}
                        >
                          <Copy className="h-3.5 w-3.5" />
                        </button>
                        <a
                          href={gtPoolUrl(String(data.network), pool.pool_address)}
                          target="_blank"
                          rel="noreferrer"
                          className="rounded p-1.5 text-zinc-500 transition-colors hover:text-yellow-400"
                          title="Open pool" aria-label="Open pool"
                        >
                          <ExternalLink className="h-3.5 w-3.5" />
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

      <p className={mw.footnote}>
        Min TVL $1k · verified = both tokens on CG · cache ~2m · Refresh = fresh
      </p>
    </MwShell>
  );
}
