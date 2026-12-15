import { useEffect, useState, type ReactNode } from 'react';
import { RefreshCw } from 'lucide-react';

/**
 * Shared dark-skin building blocks for the CoinGecko market widgets
 * (Market Pulse, Asset Context, DEX Liquidity). Palette matches the other dark widgets:
 * #0c0c0c surface, #111 tiles, amber accent, cream text.
 */

export const mw = {
  root: 'mw-root flex h-full min-h-0 flex-col gap-3 text-zinc-400',
  label: 'text-[0.917em] font-medium uppercase tracking-wider text-zinc-500',
  footnote: 'border-t border-zinc-800/80 pt-2 text-[0.917em] leading-snug text-zinc-500',
  tile: 'rounded-lg border border-zinc-800/80 bg-[#111] px-3 py-2.5',
  row: 'rounded-lg border border-zinc-800/80 bg-[#111] px-3 py-2.5',
  input:
    'flex h-8 items-center gap-2 rounded-lg border border-zinc-800 bg-[#111] px-2.5 transition-colors focus-within:border-yellow-500/50',
  menu: 'absolute left-0 right-0 top-full z-20 mt-1 max-h-48 overflow-y-auto rounded-lg border border-zinc-800 bg-[#0c0c0c] p-1 shadow-xl shadow-black/60',
  error:
    'rounded-lg border border-red-500/30 bg-red-500/[0.07] px-3 py-2 text-[1em] text-red-300',
  empty: 'px-1 py-6 text-center text-[1em] text-zinc-500',
  value: 'tabular-nums text-[#e8e4d9]',
  accent: 'tabular-nums text-yellow-400',
  pos: 'text-emerald-400',
  neg: 'text-red-400',
} as const;

const CHIP_BASE =
  'rounded-md border text-[1em] font-medium leading-none transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-yellow-500/50';
const CHIP_ON = 'border-yellow-500/40 bg-yellow-500/[0.08] text-yellow-400';
const CHIP_OFF =
  'border-zinc-800 bg-transparent text-zinc-500 hover:border-zinc-700 hover:text-zinc-300';

export function Chip({
  active,
  onClick,
  children,
  small,
}: {
  active: boolean;
  onClick: () => void;
  children: ReactNode;
  small?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-pressed={active}
      className={`${CHIP_BASE} ${small ? 'px-2 py-1.5' : 'px-2.5 py-2'} ${active ? CHIP_ON : CHIP_OFF}`}
    >
      {children}
    </button>
  );
}

export function RefreshButton({
  loading,
  onClick,
  title = 'Refresh',
}: {
  loading: boolean;
  onClick: () => void;
  title?: string;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      title={title}
      aria-label={title}
      className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-zinc-800 bg-[#111] text-zinc-500 transition-colors hover:border-zinc-700 hover:text-yellow-400"
    >
      <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
    </button>
  );
}

export function CoinAvatar({
  src,
  size = 28,
  label,
}: {
  src?: string | null;
  size?: number;
  /** Symbol or name; its first letter shows when there is no image or it fails to load. */
  label?: string;
}) {
  const [failed, setFailed] = useState(false);
  useEffect(() => setFailed(false), [src]);
  const dim = `${size / 12}em`;
  const style = { width: dim, height: dim };
  if (src && !failed) {
    return (
      <img
        src={src}
        alt=""
        style={style}
        referrerPolicy="no-referrer"
        loading="lazy"
        onError={() => setFailed(true)}
        className="shrink-0 rounded-full bg-zinc-800 object-cover"
      />
    );
  }
  const letter = (label ?? '').replace(/[^a-zA-Z0-9]/g, '').charAt(0).toUpperCase();
  return (
    <div
      style={{ ...style, fontSize: `${size * 0.45 / 12}em` }}
      aria-hidden
      className="flex shrink-0 items-center justify-center rounded-full border border-yellow-900/40 bg-zinc-900 font-semibold leading-none text-yellow-500/80"
    >
      {letter}
    </div>
  );
}

export function Tile({
  label,
  value,
  valueClass,
}: {
  label: string;
  value: string;
  valueClass?: string;
}) {
  return (
    <div className={`min-w-0 ${mw.tile}`}>
      <div className={mw.label}>{label}</div>
      <div className={`mt-1 truncate text-[1.167em] font-medium ${valueClass ?? mw.value}`}>
        {value}
      </div>
    </div>
  );
}

/** Fluid shell: gives the widget a size container so type and spacing grow with the box. */
export function MwShell({ children }: { children: ReactNode }) {
  return (
    <div className="mw-fluid">
      <div className={mw.root}>{children}</div>
    </div>
  );
}

/** Fluid shell with a custom root class, for widgets that bring their own layout classes. */
export function FluidShell({ className, children }: { className: string; children: ReactNode }) {
  return (
    <div className="mw-fluid">
      <div className={`mw-root ${className}`}>{children}</div>
    </div>
  );
}

/** Width-only fluid shell for content that scrolls vertically (lists, reports). */
export function FluidScroll({ className, children }: { className?: string; children: ReactNode }) {
  return (
    <div className="mw-fluid-w">
      <div className={`mw-root-w ${className ?? ''}`}>{children}</div>
    </div>
  );
}
