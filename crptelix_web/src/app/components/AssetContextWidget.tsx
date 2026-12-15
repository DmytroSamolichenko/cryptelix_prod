import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { RefreshCw, Search } from 'lucide-react';

import { apiFetch } from '../lib/apiClient';

export type AssetContextPrefs = {
  symbol: string;
  coinId: string;
};

type AssetContextPayload = {
  coin_id: string;
  symbol: string;
  name: string;
  image?: string | null;
  market_cap_rank?: number | null;
  categories?: string[];
  price_usd?: number | null;
  price_change_percentage_24h?: number | null;
  market_cap_usd?: number | null;
  fdv_usd?: number | null;
  total_volume_usd?: number | null;
  circulating_supply?: number | null;
  total_supply?: number | null;
  ath_usd?: number | null;
  ath_change_percentage?: number | null;
  atl_usd?: number | null;
  high_24h_usd?: number | null;
  low_24h_usd?: number | null;
  fetched_at?: string;
  cached?: boolean;
};

type SearchHit = {
  coin_id: string;
  symbol: string;
  name: string;
  market_cap_rank?: number | null;
  thumb?: string | null;
};

const QUICK_COINS: { symbol: string; coinId: string }[] = [
  { symbol: 'BTC', coinId: 'bitcoin' },
  { symbol: 'ETH', coinId: 'ethereum' },
  { symbol: 'SOL', coinId: 'solana' },
  { symbol: 'BNB', coinId: 'binancecoin' },
  { symbol: 'XRP', coinId: 'ripple' },
  { symbol: 'DOGE', coinId: 'dogecoin' },
  { symbol: 'AVAX', coinId: 'avalanche-2' },
  { symbol: 'LINK', coinId: 'chainlink' },
];
const MAX_QUERY_LEN = 24;
const SEARCH_DEBOUNCE_MS = 500;

const DEFAULT_PREFS: AssetContextPrefs = {
  symbol: 'SOL',
  coinId: 'solana',
};

/** Letters + digits only; keep mixed case; strip specials. */
export function sanitizeSearchInput(raw: string): string {
  return raw.replace(/[^a-zA-Z0-9]/g, '').slice(0, MAX_QUERY_LEN);
}

/** @deprecated use sanitizeSearchInput */
export function sanitizeLetterQuery(raw: string): string {
  return sanitizeSearchInput(raw).toUpperCase();
}

function isSafeCoinId(raw: string): boolean {
  return /^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(raw) && raw.length <= 64;
}

export function parseAssetContextPrefs(raw: unknown): AssetContextPrefs {
  const d = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  const symbol =
    sanitizeSearchInput(String(d.symbol ?? DEFAULT_PREFS.symbol)) || DEFAULT_PREFS.symbol;
  const coinIdRaw = String(d.coinId ?? d.coin_id ?? '').trim().toLowerCase();
  const coinId = isSafeCoinId(coinIdRaw)
    ? coinIdRaw
    : symbol.toUpperCase() === DEFAULT_PREFS.symbol
      ? DEFAULT_PREFS.coinId
      : '';
  return { symbol, coinId };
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

function formatUsd(n: number | null | undefined, digits = 2): string {
  if (n == null || !Number.isFinite(n)) return '—';
  if (Math.abs(n) >= 1e12) return `$${(n / 1e12).toFixed(2)}T`;
  if (Math.abs(n) >= 1e9) return `$${(n / 1e9).toFixed(2)}B`;
  if (Math.abs(n) >= 1e6) return `$${(n / 1e6).toFixed(2)}M`;
  if (Math.abs(n) >= 1e3) {
    return `$${n.toLocaleString('en-US', { maximumFractionDigits: digits })}`;
  }
  const d = n >= 1 ? digits : 6;
  return `$${n.toLocaleString('en-US', { maximumFractionDigits: d })}`;
}

function formatPct(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n)) return '—';
  const sign = n > 0 ? '+' : '';
  return `${sign}${n.toFixed(2)}%`;
}

function formatSupply(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n)) return '—';
  if (n >= 1e9) return `${(n / 1e9).toFixed(2)}B`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(2)}M`;
  return n.toLocaleString('en-US', { maximumFractionDigits: 0 });
}

interface AssetContextWidgetProps {
  initialData?: unknown;
  onPersistPrefs?: (prefs: AssetContextPrefs) => void;
}

export function AssetContextWidget({ initialData, onPersistPrefs }: AssetContextWidgetProps) {
  const initial = useMemo(() => parseAssetContextPrefs(initialData), [initialData]);
  const [symbol, setSymbol] = useState(initial.symbol);
  const [coinId, setCoinId] = useState(initial.coinId);
  const [query, setQuery] = useState(initial.symbol);
  const [hits, setHits] = useState<SearchHit[]>([]);
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchLoading, setSearchLoading] = useState(false);
  const [data, setData] = useState<AssetContextPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const skipPersist = useRef(true);
  const onPersistRef = useRef(onPersistPrefs);
  const searchSeq = useRef(0);
  const wrapRef = useRef<HTMLDivElement | null>(null);
  onPersistRef.current = onPersistPrefs;

  const prefs: AssetContextPrefs = useMemo(
    () => ({ symbol, coinId }),
    [symbol, coinId]
  );

  useEffect(() => {
    if (skipPersist.current) {
      skipPersist.current = false;
      return;
    }
    onPersistRef.current?.(prefs);
  }, [prefs]);

  useEffect(() => {
    let cancelled = false;
    const run = async () => {
      setLoading(true);
      setError(null);
      try {
        const qs = new URLSearchParams();
        if (coinId) qs.set('coin_id', coinId);
        else qs.set('symbol', symbol);
        const res = await apiFetch(`/api/v1/market/asset-context?${qs}`);
        if (cancelled) return;
        if (!res.ok) throw new Error(parseApiError(await res.text(), res.status));
        setData((await res.json()) as AssetContextPayload);
      } catch (e) {
        if (cancelled) return;
        setData(null);
        setError(e instanceof Error ? e.message : 'Failed to load asset context');
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    void run();
    return () => {
      cancelled = true;
    };
  }, [coinId, symbol]);

  const refresh = useCallback(() => {
    setLoading(true);
    setError(null);
    const qs = new URLSearchParams();
    if (coinId) qs.set('coin_id', coinId);
    else qs.set('symbol', symbol);
    void apiFetch(`/api/v1/market/asset-context?${qs}`)
      .then(async (res) => {
        if (!res.ok) throw new Error(parseApiError(await res.text(), res.status));
        setData((await res.json()) as AssetContextPayload);
      })
      .catch((e) => {
        setData(null);
        setError(e instanceof Error ? e.message : 'Failed to load asset context');
      })
      .finally(() => setLoading(false));
  }, [coinId, symbol]);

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
          `/api/v1/market/coin-search?${new URLSearchParams({ q: sanitizeSearchInput(q) })}`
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
      if (!wrapRef.current?.contains(ev.target as Node)) {
        setSearchOpen(false);
      }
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

  const pickQuick = (sym: string, id: string) => {
    const clean = sanitizeSearchInput(sym);
    setCoinId(id);
    setSymbol(clean);
    setQuery(clean);
    setHits([]);
    setSearchOpen(false);
  };

  const change24 = data?.price_change_percentage_24h;
  const changePositive = change24 != null && change24 >= 0;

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
                    {hit.thumb ? (
                      <img
                        src={hit.thumb}
                        alt=""
                        className="h-4 w-4 rounded-full bg-zinc-800"
                        width={16}
                        height={16}
                      />
                    ) : (
                      <div className="h-4 w-4 rounded-full bg-zinc-800" />
                    )}
                    <span className="min-w-0 flex-1 truncate text-[11px] text-white">
                      {hit.name}
                      <span className="text-gray-500"> · {hit.symbol}</span>
                    </span>
                    {hit.market_cap_rank != null && (
                      <span className="shrink-0 text-[10px] text-gray-600">
                        #{hit.market_cap_rank}
                      </span>
                    )}
                  </button>
                ))}
            </div>
          )}
        </div>
        <button
          type="button"
          onClick={() => refresh()}
          className="inline-flex items-center gap-1 rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-gray-400 hover:border-zinc-500 hover:text-white"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
        </button>
      </div>

      <div className="flex flex-wrap gap-1">
        {QUICK_COINS.map((c) => (
          <button
            key={c.coinId}
            type="button"
            onClick={() => pickQuick(c.symbol, c.coinId)}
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
          <div className="flex flex-col gap-2.5">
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
                <div className="text-[10px] text-gray-500">
                  {data.symbol}
                  {data.market_cap_rank != null ? ` · Rank #${data.market_cap_rank}` : ''}
                </div>
              </div>
            </div>

            <div>
              <div className="text-lg font-semibold tabular-nums text-yellow-400/90">
                {formatUsd(data.price_usd, 4)}
              </div>
              <div
                className={`text-[11px] tabular-nums ${
                  change24 == null
                    ? 'text-gray-500'
                    : changePositive
                      ? 'text-emerald-400'
                      : 'text-red-400'
                }`}
              >
                {formatPct(change24)} (24h)
              </div>
            </div>

            <div className="grid grid-cols-3 gap-1.5 text-[10px]">
              <Metric label="Mcap" value={formatUsd(data.market_cap_usd)} />
              <Metric label="FDV" value={formatUsd(data.fdv_usd)} />
              <Metric label="Vol 24h" value={formatUsd(data.total_volume_usd)} />
            </div>

            <div className="grid grid-cols-2 gap-1.5 text-[10px]">
              <Metric label="Circ. supply" value={formatSupply(data.circulating_supply)} />
              <Metric label="Total supply" value={formatSupply(data.total_supply)} />
              <Metric label="ATH" value={formatUsd(data.ath_usd, 4)} />
              <Metric
                label="From ATH"
                value={formatPct(data.ath_change_percentage)}
                valueClass={
                  data.ath_change_percentage != null && data.ath_change_percentage < 0
                    ? 'text-red-400'
                    : undefined
                }
              />
            </div>

            {data.categories && data.categories.length > 0 && (
              <div className="flex flex-wrap gap-1">
                {data.categories.slice(0, 6).map((cat) => (
                  <span
                    key={cat}
                    className="rounded border border-zinc-700 bg-zinc-900/80 px-1.5 py-0.5 text-[10px] text-gray-400"
                  >
                    {cat}
                  </span>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      <p className="border-t border-zinc-800 pt-1.5 text-[10px] leading-snug text-gray-600">
        Search letters/digits · CoinGecko Pro · cached ~15m
      </p>
    </div>
  );
}

function Metric({
  label,
  value,
  valueClass,
}: {
  label: string;
  value: string;
  valueClass?: string;
}) {
  return (
    <div className="rounded border border-zinc-800 bg-zinc-950/80 px-2 py-1.5">
      <div className="text-[10px] text-gray-500">{label}</div>
      <div className={`mt-0.5 tabular-nums text-gray-200 ${valueClass ?? ''}`}>{value}</div>
    </div>
  );
}
