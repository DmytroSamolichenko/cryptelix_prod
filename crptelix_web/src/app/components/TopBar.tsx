import { TrendingUp, Wallet, Bot, User } from 'lucide-react';
import { useCallback, useEffect, useState } from 'react';
import { cn } from './ui/utils';
import { CryptelixLogo } from './CryptelixLogo';
import { ConnectBrokerModal } from './modals/ConnectBrokerModal';
import { UserProfileModal } from './UserProfileModal';
import { motion } from 'motion/react';
import { apiFetch } from '../lib/apiClient';
import { OPEN_BROKER_EVENT } from './PromoTicker';

interface TopBarProps {
  userEmail: string | null;
  userSignedInAt: string;
  onLogout: () => void;
  currentView: 'constructor' | 'database';
  onViewChange: (view: 'constructor' | 'database') => void;
  onWidgetsToggle: () => void;
  onChatToggle: () => void;
  isChatOpen: boolean;
  isWidgetsOpen: boolean;
}

export function TopBar({
  userEmail,
  userSignedInAt,
  onLogout,
  currentView,
  onViewChange,
  onWidgetsToggle: _onWidgetsToggle,
  onChatToggle,
  isChatOpen,
}: TopBarProps) {
  const [connectedExchangeCount, setConnectedExchangeCount] = useState(0);
  const [connections, setConnections] = useState({
    broker: false,
  });

  const [modals, setModals] = useState({
    broker: false,
  });

  const [isUserProfileOpen, setIsUserProfileOpen] = useState(false);

  const refreshConnectionStatus = useCallback(async () => {
    try {
      const res = await apiFetch('/api/v1/exchanges/credentials/status');
      if (!res.ok) return;
      const payload = (await res.json()) as {
        connected_exchanges?: string[];
        binance_connected?: boolean;
      };
      const count = payload.connected_exchanges?.length ?? 0;
      setConnectedExchangeCount(count);
      setConnections((prev) => ({
        ...prev,
        broker: count > 0 || Boolean(payload.binance_connected),
      }));
    } catch {
      // keep local fallback state if API is unavailable
    }
  }, []);

  useEffect(() => {
    void refreshConnectionStatus();
  }, [refreshConnectionStatus]);

  // The first fetch can fail silently (e.g. token refresh or API restart); re-check whenever the profile opens.
  useEffect(() => {
    if (isUserProfileOpen) void refreshConnectionStatus();
  }, [isUserProfileOpen, refreshConnectionStatus]);

  useEffect(() => {
    const onCredentialsChanged = () => {
      void refreshConnectionStatus();
    };
    window.addEventListener('cryptelix:credentials-changed', onCredentialsChanged);
    window.addEventListener('cryptelix:trades-synced', onCredentialsChanged);
    return () => {
      window.removeEventListener('cryptelix:credentials-changed', onCredentialsChanged);
      window.removeEventListener('cryptelix:trades-synced', onCredentialsChanged);
    };
  }, [refreshConnectionStatus]);

  const openModal = (type: 'broker') => {
    setModals((prev) => ({ ...prev, [type]: true }));
  };

  useEffect(() => {
    const onOpenBroker = () => openModal('broker');
    window.addEventListener(OPEN_BROKER_EVENT, onOpenBroker);
    return () => window.removeEventListener(OPEN_BROKER_EVENT, onOpenBroker);
  }, []);

  const closeModal = (type: 'broker') => {
    setModals((prev) => ({ ...prev, [type]: false }));
    if (type === 'broker') {
      void refreshConnectionStatus();
    }
  };

  const handleBrokerConnect = () => {
    void refreshConnectionStatus();
  };

  const totalConnections = connectedExchangeCount;
  const isWalletAccount = !userEmail;

  return (
    <>
      <div className="flex h-12 shrink-0 items-center border-b border-zinc-900/80 bg-black px-2 sm:px-3">
        <div className="flex shrink-0 items-center self-center">
          <CryptelixLogo showAlpha={false} />
        </div>

        <div className="scrollbar-hidden ml-auto flex min-w-0 flex-1 items-center justify-end gap-1 overflow-x-auto sm:gap-2">
            <div className="flex shrink-0 items-center gap-1 sm:gap-2">
              <motion.button
                data-guide="broker"
                onClick={() => openModal('broker')}
                className={cn(
                  'group flex h-8 min-w-8 shrink-0 items-center justify-center gap-1 rounded-lg border px-1.5 sm:h-9 sm:min-w-9',
                  connectedExchangeCount > 0
                    ? 'border-green-500/40 bg-green-500/10 shadow-[0_0_12px_rgba(34,197,94,0.15)]'
                    : 'border-zinc-700/50 bg-zinc-900/40 hover:border-yellow-500/40 hover:bg-zinc-800/40'
                )}
                title="Connect Broker"
                whileHover={{ scale: 1.05 }}
                whileTap={{ scale: 0.95 }}
              >
                <TrendingUp
                  className={cn(
                    'h-3.5 w-3.5 shrink-0',
                    connectedExchangeCount > 0
                      ? 'text-green-400'
                      : 'text-gray-400 group-hover:text-yellow-400'
                  )}
                />
                {connectedExchangeCount > 0 && (
                  <span className="text-[11px] font-bold leading-none tabular-nums text-green-400">
                    {connectedExchangeCount}
                  </span>
                )}
              </motion.button>

              {/* Wallet accounts have no email (see UserProfileModal); show how the account was registered. */}
              <div
                role="img"
                aria-label={
                  isWalletAccount
                    ? 'Signed in with a wallet'
                    : 'Your account was registered with the email'
                }
                title={isWalletAccount ? 'Signed in with your wallet' : 'Your account was registered with the email'}
                className={cn(
                  'flex h-8 min-w-8 shrink-0 select-none items-center justify-center rounded-lg border px-1.5 sm:h-9 sm:min-w-9',
                  isWalletAccount
                    ? 'border-green-500/40 bg-green-500/10 shadow-[0_0_12px_rgba(34,197,94,0.15)]'
                    : 'cursor-not-allowed border-zinc-800/50 bg-zinc-900/20 opacity-70'
                )}
              >
                <Wallet
                  className={cn(
                    'h-3.5 w-3.5 shrink-0',
                    isWalletAccount ? 'text-green-400' : 'text-gray-600'
                  )}
                />
              </div>
            </div>

            <div className="mx-1 hidden h-6 w-px shrink-0 bg-zinc-700/50 sm:block" />

            <div className="flex shrink-0 items-center gap-0.5 rounded-lg border border-zinc-700/50 bg-zinc-900/50 p-0.5 sm:gap-1 sm:p-1">
              <motion.button
                data-guide="constructor"
                onClick={() => onViewChange('constructor')}
                className={cn(
                  'rounded-md px-2 py-1 text-xs font-medium transition-all sm:px-3 sm:py-1.5 sm:text-sm',
                  currentView === 'constructor'
                    ? 'bg-yellow-500 text-black shadow-lg shadow-yellow-500/50'
                    : 'text-gray-400 hover:bg-zinc-800/50 hover:text-white'
                )}
                whileHover={{ scale: 1.05 }}
                whileTap={{ scale: 0.95 }}
              >
                <span className="sm:hidden">Build</span>
                <span className="hidden sm:inline">Constructor</span>
              </motion.button>
              <motion.button
                data-guide="deal-base"
                onClick={() => onViewChange('database')}
                className={cn(
                  'rounded-md px-2 py-1 text-xs font-medium transition-all sm:px-3 sm:py-1.5 sm:text-sm',
                  currentView === 'database'
                    ? 'bg-yellow-500 text-black shadow-lg shadow-yellow-500/50'
                    : 'text-gray-400 hover:bg-zinc-800/50 hover:text-white'
                )}
                whileHover={{ scale: 1.05 }}
                whileTap={{ scale: 0.95 }}
              >
                <span className="sm:hidden">Deals</span>
                <span className="hidden sm:inline">Deal Base</span>
              </motion.button>
            </div>

            <div className="mx-1 hidden h-6 w-px shrink-0 bg-zinc-700/50 md:block" />

            <motion.button
              data-guide="ai-assistant"
              onClick={onChatToggle}
              className={cn(
                'flex h-8 shrink-0 items-center justify-center rounded-lg border px-2 text-xs font-medium transition-all sm:h-9 sm:px-3 sm:text-sm',
                isChatOpen
                  ? 'border-yellow-500/50 bg-yellow-500/10 text-yellow-400'
                  : 'border-zinc-700/50 bg-zinc-900/40 text-gray-400 hover:border-yellow-500/40 hover:bg-zinc-800/40 hover:text-white'
              )}
              whileHover={{ scale: 1.05 }}
              whileTap={{ scale: 0.95 }}
              title="AI Assistant"
            >
              <Bot className="h-4 w-4 shrink-0" />
              <span className="ml-1.5 hidden lg:inline">AI Assistant</span>
            </motion.button>

            <div className="mx-1 hidden h-6 w-px shrink-0 bg-zinc-700/50 md:block" />

            <motion.button
              data-guide="profile"
              onClick={() => setIsUserProfileOpen(true)}
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-zinc-700/50 bg-zinc-900/40 transition-all hover:border-yellow-500/40 hover:bg-zinc-800/40 sm:h-9 sm:w-9"
              whileHover={{ scale: 1.1 }}
              whileTap={{ scale: 0.95 }}
              title="User profile"
            >
              <User className="h-4 w-4 text-gray-400" />
            </motion.button>
        </div>
      </div>

      <ConnectBrokerModal
        isOpen={modals.broker}
        onClose={() => closeModal('broker')}
        onConnect={handleBrokerConnect}
      />
      <UserProfileModal
        isOpen={isUserProfileOpen}
        onClose={() => setIsUserProfileOpen(false)}
        email={userEmail}
        signedInAt={userSignedInAt}
        onLogout={onLogout}
        totalConnections={totalConnections}
        connections={connections}
      />
    </>
  );
}
