import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { apiFetch } from '../lib/apiClient';
import { Chip, CoinAvatar, RefreshButton, MwShell, mw } from './marketWidgetUi';

export type MarketPulseTab = 'gainers' | 'losers' | 'ath' | 'new';

export type MarketPulsePrefs = {
  tab: MarketPulseTab;
};

type PulseRow = {
  coin_id: string;
  symbol: string;
  name: string;
  thumb?: string | null;
  market_cap_rank?: number | null;
  metric?: number | null;
  metric_kind?: string;
  price_usd?: number | null;
  activated_at?: number | null;
};

type PulsePayload = {
  tab: MarketPulseTab;
  rows: PulseRow[];
  universe?: number;
  cached?: boolean;
  fetched_at?: string;
};

const TABS: { id: MarketPulseTab; label: string }[] = [
  { id: 'gainers', label: 'Gainers' },
  { id: 'losers', label: 'Losers' },
  { id: 'ath', label: 'From ATH' },
  { id: 'new', label: 'New' },
];

const DEFAULT_PREFS: MarketPulsePrefs = { tab: 'gainers' };

function isPulseTab(v: unknown): v is MarketPulseTab {
  return v === 'gainers' || v === 'losers' || v === 'ath' || v === 'new';
}

export function parseMarketPulsePrefs(raw: unknown): MarketPulsePrefs {
  const d = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  return { tab: isPulseTab(d.tab) ? d.tab : DEFAULT_PREFS.tab };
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

function formatPct(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n)) return '—';
  const sign = n > 0 ? '+' : '';
  return `${sign}${n.toFixed(2)}%`;
}

function formatListed(ts: number | null | undefined): string {
  if (ts == null || !Number.isFinite(ts)) return '—';
  // CoinGecko activated_at is unix seconds.
  const ms = ts > 1e12 ? ts : ts * 1000;
  try {
    return new Date(ms).toLocaleDateString('en-GB', {
      day: '2-digit',
      month: 'short',
    });
  } catch {
    return '—';
  }
}

/** Alphanumeric ticker for Asset Context search paste. */
function copySymbol(symbol: string): string {
  return symbol.replace(/[^a-zA-Z0-9]/g, '').slice(0, 24);
}

interface MarketPulseWidgetProps {
  initialData?: unknown;
  onPersistPrefs?: (prefs: MarketPulsePrefs) => void;
}

export function MarketPulseWidget({ initialData, onPersistPrefs }: MarketPulseWidgetProps) {
  const initial = useMemo(() => parseMarketPulsePrefs(initialData), [initialData]);
  const [tab, setTab] = useState<MarketPulseTab>(initial.tab);
  const [payload, setPayload] = useState<PulsePayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState<string | null>(null);
  const skipPersist = useRef(true);
  const onPersistRef = useRef(onPersistPrefs);
  onPersistRef.current = onPersistPrefs;

  const prefs: MarketPulsePrefs = useMemo(() => ({ tab }), [tab]);

  useEffect(() => {
    if (skipPersist.current) {
      skipPersist.current = false;
      return;
    }
    onPersistRef.current?.(prefs);
  }, [prefs]);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const qs = new URLSearchParams({ tab });
      const res = await apiFetch(`/api/v1/market/pulse?${qs}`);
      if (!res.ok) throw new Error(parseApiError(await res.text(), res.status));
      setPayload((await res.json()) as PulsePayload);
    } catch (e) {
      setPayload(null);
      setError(e instanceof Error ? e.message : 'Failed to load market pulse');
    } finally {
      setLoading(false);
    }
  }, [tab]);

  useEffect(() => {
    void load();
  }, [load]);

  const copyForContext = async (row: PulseRow) => {
    const text = copySymbol(row.symbol) || row.coin_id;
    try {
      await navigator.clipboard.writeText(text);
      setCopied(text);
      window.setTimeout(() => setCopied(null), 1600);
    } catch {
      setCopied(null);
    }
  };

  const footnote =
    tab === 'ath'
      ? `Furthest below ATH among top ${payload?.universe ?? 250} by mcap · educational`
      : tab === 'new'
        ? 'Recently activated on CoinGecko · educational'
        : '24h among top ~300 by mcap · CoinGecko Pro · cached ~15m';

  return (
    <MwShell>
      <div className="flex items-center gap-1.5">
        <div className="flex min-w-0 flex-1 flex-wrap gap-1.5">
          {TABS.map((t) => (
            <Chip key={t.id} active={tab === t.id} onClick={() => setTab(t.id)}>
              {t.label}
            </Chip>
          ))}
        </div>
        <RefreshButton loading={loading} onClick={() => void load()} />
      </div>

      {copied && (
        <div className="rounded-lg border border-yellow-500/30 bg-yellow-500/[0.08] px-3 py-1.5 text-[1em] text-yellow-300">
          Copied {copied} — paste in Asset Context search
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-y-auto">
        {error && <div className={mw.error}>{error}</div>}
        {!error && loading && !payload && (
          <div className="flex h-24 items-center justify-center text-zinc-500">Loading…</div>
        )}
        {!error && payload && (
          <ul className="flex flex-col gap-1">
            {payload.rows.length === 0 && <li className={mw.empty}>No rows</li>}
            {payload.rows.map((row, idx) => {
              const metricClass =
                row.metric == null
                  ? 'text-zinc-500'
                  : row.metric < 0
                    ? mw.neg
                    : mw.pos;
              return (
                <li key={`${row.coin_id}-${idx}`}>
                  <button
                    type="button"
                    onClick={() => void copyForContext(row)}
                    className="flex w-full items-center gap-3 rounded-lg border border-transparent px-2.5 py-2 text-left transition-colors hover:border-zinc-800 hover:bg-[#111] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-yellow-500/50"
                    title="Copy ticker for Asset Context"
                  >
                    <CoinAvatar src={row.thumb} size={24} label={row.symbol} />
                    <span className="min-w-0 flex-1">
                      <span className="flex items-baseline gap-1.5 truncate">
                        <span className="text-[1.083em] font-medium text-[#e8e4d9]">
                          {row.symbol}
                        </span>
                        <span className="truncate text-[1em] text-zinc-500">{row.name}</span>
                      </span>
                      {row.market_cap_rank != null && (
                        <span className="text-[0.917em] tabular-nums text-zinc-500">
                          #{row.market_cap_rank}
                        </span>
                      )}
                    </span>
                    <span
                      className={`shrink-0 text-[1.083em] font-medium tabular-nums ${metricClass}`}
                    >
                      {tab === 'new' ? formatListed(row.activated_at) : formatPct(row.metric)}
                    </span>
                  </button>
                </li>
              );
            })}
          </ul>
        )}
      </div>

      <p className={mw.footnote}>{footnote}</p>
    </MwShell>
  );
}
