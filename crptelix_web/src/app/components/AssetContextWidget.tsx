import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Search } from 'lucide-react';

import { apiFetch } from '../lib/apiClient';
import { Chip, CoinAvatar, RefreshButton, Tile, MwShell, mw } from './marketWidgetUi';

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
                    <CoinAvatar src={hit.thumb} size={16} label={hit.symbol} />
                    <span className="min-w-0 flex-1 truncate text-[1em] text-[#e8e4d9]">
                      {hit.name}
                      <span className="text-zinc-500"> · {hit.symbol}</span>
                    </span>
                    {hit.market_cap_rank != null && (
                      <span className="shrink-0 text-[0.917em] tabular-nums text-zinc-500">
                        #{hit.market_cap_rank}
                      </span>
                    )}
                  </button>
                ))}
            </div>
          )}
        </div>
        <RefreshButton loading={loading} onClick={refresh} />
      </div>

      <div className="flex flex-wrap gap-1.5">
        {QUICK_COINS.map((c) => (
          <Chip
            key={c.coinId}
            small
            active={coinId === c.coinId}
            onClick={() => pickQuick(c.symbol, c.coinId)}
          >
            {c.symbol}
          </Chip>
        ))}
      </div>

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
                <div className="text-[1em] text-zinc-500">
                  {data.symbol}
                  {data.market_cap_rank != null ? ` · Rank #${data.market_cap_rank}` : ''}
                </div>
              </div>
              <div className="shrink-0 text-right">
                <div className="text-[1.667em] font-semibold leading-tight tabular-nums text-yellow-400">
                  {formatUsd(data.price_usd, 4)}
                </div>
                <div
                  className={`text-[1em] font-medium tabular-nums ${
                    change24 == null ? 'text-zinc-500' : changePositive ? mw.pos : mw.neg
                  }`}
                >
                  {formatPct(change24)} · 24h
                </div>
              </div>
            </div>

            <div className="grid grid-cols-3 gap-2">
              <Tile label="Mcap" value={formatUsd(data.market_cap_usd)} />
              <Tile label="FDV" value={formatUsd(data.fdv_usd)} />
              <Tile label="Vol 24h" value={formatUsd(data.total_volume_usd)} />
            </div>

            <div className="grid grid-cols-2 gap-2">
              <Tile label="Circ. supply" value={formatSupply(data.circulating_supply)} />
              <Tile label="Total supply" value={formatSupply(data.total_supply)} />
              <Tile label="ATH" value={formatUsd(data.ath_usd, 4)} />
              <Tile
                label="From ATH"
                value={formatPct(data.ath_change_percentage)}
                valueClass={
                  data.ath_change_percentage != null && data.ath_change_percentage < 0
                    ? mw.neg
                    : undefined
                }
              />
            </div>

            {data.categories && data.categories.length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {data.categories.slice(0, 6).map((cat) => (
                  <span
                    key={cat}
                    className="rounded-md border border-zinc-800 px-2 py-1 text-[0.917em] text-zinc-500"
                  >
                    {cat}
                  </span>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      <p className={mw.footnote}>Search letters/digits · CoinGecko Pro · cached ~15m</p>
    </MwShell>
  );
}
