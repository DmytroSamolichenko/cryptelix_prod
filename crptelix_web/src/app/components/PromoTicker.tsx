/** TopBar listens for this and opens the Connect Broker panel. */
export const OPEN_BROKER_EVENT = 'cryptelix:open-broker';

type TickerItem = { text: string; logo: string; href?: string; onClick?: () => void };

const ITEMS: TickerItem[] = [
  { text: 'Powered by CoinGecko API', logo: '/coingecko-logo.svg', href: 'https://www.coingecko.com' },
  {
    text: 'Connect your Binance API',
    logo: '/binance-mark.png',
    onClick: () => window.dispatchEvent(new Event(OPEN_BROKER_EVENT)),
  },
  { text: 'Register through up to 500+ crypto wallets', logo: '/walletconnect-logo.png' },
];

// Each half must be wider than the screen or the loop shows a gap.
const REPEATS_PER_HALF = 3;

const TEXT = 'whitespace-nowrap pl-2 pr-10';
const CLICKABLE = `${TEXT} cursor-pointer underline-offset-4 hover:text-[#e8c766] hover:underline focus-visible:text-[#e8c766] focus-visible:underline focus-visible:outline-none`;

function TickerText({ item, hidden }: { item: TickerItem; hidden?: boolean }) {
  // The duplicate half stays clickable by mouse but is skipped by the keyboard.
  const tabIndex = hidden ? -1 : undefined;

  if (item.href) {
    return (
      <a href={item.href} target="_blank" rel="noopener noreferrer" tabIndex={tabIndex} className={CLICKABLE}>
        {item.text}
      </a>
    );
  }
  if (item.onClick) {
    return (
      <button type="button" onClick={item.onClick} tabIndex={tabIndex} className={`${CLICKABLE} text-[13px] font-medium`}>
        {item.text}
      </button>
    );
  }
  return <span className={TEXT}>{item.text}</span>;
}

function TickerHalf({ hidden }: { hidden?: boolean }) {
  return (
    <div className="flex shrink-0 items-center" aria-hidden={hidden || undefined}>
      {Array.from({ length: REPEATS_PER_HALF }, (_, i) =>
        ITEMS.map((item) => (
          <span key={`${i}-${item.text}`} className="flex shrink-0 items-center pl-10">
            <img src={item.logo} alt="" className="h-[18px] w-[18px] shrink-0 object-contain" draggable={false} />
            <TickerText item={item} hidden={hidden || i > 0} />
          </span>
        ))
      )}
    </div>
  );
}

export function PromoTicker() {
  return (
    <div
      className="promo-ticker relative h-8 shrink-0 select-none overflow-hidden border-y border-[#C9A84C]/60 bg-[#09090b] text-[13px] font-medium text-[#C9A84C]"
      role="region"
      aria-label="Announcements"
    >
      <div className="promo-ticker-track flex h-full w-max items-center">
        <TickerHalf />
        <TickerHalf hidden />
      </div>
    </div>
  );
}
