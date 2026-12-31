import type { ReactNode } from 'react';
import { AlertTriangle, Inbox, Lock, RefreshCw, ShieldAlert, Smartphone } from 'lucide-react';
import { getTelegramWebApp } from '../telegram';

export function LoadingRows({ count = 4 }: { count?: number }) {
  return (
    <div className="space-y-3" aria-busy="true" aria-label="Cargando datos">
      {Array.from({ length: count }).map((_, idx) => (
        <div
          key={idx}
          className="flex items-center gap-3.5 rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4 animate-pulse"
        >
          <div className="h-10 w-10 shrink-0 rounded-xl bg-[var(--tg-surface-2)]" />
          <div className="min-w-0 flex-1 space-y-2">
            <div className="h-3.5 w-2/5 rounded-md bg-[var(--tg-surface-2)]" />
            <div className="h-2.5 w-3/4 rounded-md bg-[var(--tg-surface-2)]/70" />
          </div>
          <div className="h-6 w-12 shrink-0 rounded-lg bg-[var(--tg-surface-2)]/60" />
        </div>
      ))}
    </div>
  );
}

export function EmptyState({
  title,
  description,
  icon,
  actionLabel,
  onAction,
}: {
  title: string;
  description: string;
  icon?: ReactNode;
  actionLabel?: string;
  onAction?: () => void;
}) {
  return (
    <div className="rounded-2xl border border-dashed border-[var(--tg-border-strong,var(--tg-border))] bg-[var(--tg-surface)]/75 px-5 py-9 text-center">
      <div className="mx-auto flex h-11 w-11 items-center justify-center rounded-2xl bg-[var(--tg-surface-2)] text-[var(--tg-hint)]">
        {icon ?? <Inbox className="h-5 w-5" strokeWidth={1.75} />}
      </div>
      <p className="mt-3.5 text-sm font-semibold text-[var(--tg-text)]">{title}</p>
      <p className="mx-auto mt-1 max-w-xs text-xs leading-relaxed text-[var(--tg-hint)]">{description}</p>
      {actionLabel && onAction && (
        <button
          type="button"
          onClick={onAction}
          className="mt-4 inline-flex min-h-[44px] items-center justify-center rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface-2)] px-4 text-xs font-semibold text-[var(--tg-text)] transition-colors hover:bg-[var(--tg-surface-3,var(--tg-surface-2))] active:opacity-80 cursor-pointer"
        >
          {actionLabel}
        </button>
      )}
    </div>
  );
}

export function ErrorBanner({
  message,
  onRetry,
}: {
  message: string;
  onRetry?: () => void;
}) {
  return (
    <div
      role="alert"
      className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-rose-500/35 bg-rose-950/40 px-4 py-3 text-xs text-rose-100"
    >
      <div className="flex min-w-0 flex-1 items-start gap-2.5">
        <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-rose-300" />
        <span className="leading-relaxed break-words">{message}</span>
      </div>
      {onRetry && (
        <button
          type="button"
          onClick={onRetry}
          className="inline-flex min-h-[38px] shrink-0 items-center gap-1.5 rounded-xl border border-rose-400/30 bg-rose-500/20 px-3 text-xs font-medium text-rose-100 transition-colors hover:bg-rose-500/30 active:opacity-80 whitespace-nowrap cursor-pointer"
        >
          <RefreshCw className="h-3.5 w-3.5" />
          <span>Reintentar</span>
        </button>
      )}
    </div>
  );
}

export type GateKind = 'outside_telegram' | 'unauthorized' | 'expired' | 'forbidden' | 'network';

export function AccessGate({
  kind,
  message,
  onRetry,
}: {
  kind: GateKind;
  message?: string;
  onRetry?: () => void;
}) {
  const tg = getTelegramWebApp();
  const canClose = Boolean(tg?.initData);

  const config: Record<GateKind, { title: string; body: string; icon: typeof Smartphone; tone: string }> = {
    outside_telegram: {
      title: 'Abre HydroCompress desde Telegram',
      body: 'Esta Mini App solo funciona dentro del chat del bot oficial HydroCompress. No admite acceso directo desde un navegador externo.',
      icon: Smartphone,
      tone: 'text-[var(--tg-accent)]',
    },
    expired: {
      title: 'Sesión de Telegram caducada',
      body: message || 'Por seguridad, la firma de inicio ha expirado. Cierra y vuelve a abrir la Mini App desde el bot.',
      icon: ShieldAlert,
      tone: 'text-amber-300',
    },
    unauthorized: {
      title: 'No se pudo verificar tu sesión',
      body: message || 'Telegram no envió una firma válida para acceder a los datos de HydroCompress.',
      icon: Lock,
      tone: 'text-rose-300',
    },
    forbidden: {
      title: 'Acceso restringido',
      body: message || 'Tu cuenta no está autorizada para utilizar la Mini App de HydroCompress.',
      icon: Lock,
      tone: 'text-rose-300',
    },
    network: {
      title: 'Sin conexión con el servidor',
      body: message || 'El bot no respondió en este momento. Verifica tu red e intenta de nuevo.',
      icon: AlertTriangle,
      tone: 'text-amber-300',
    },
  };

  const info = config[kind];
  const Icon = info.icon;

  return (
    <div className="flex min-h-screen items-center justify-center bg-[var(--tg-bg)] px-6 py-10 text-[var(--tg-text)]">
      <div className="hc-sheet w-full max-w-sm rounded-3xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-6 text-center shadow-2xl shadow-black/40">
        <div
          className={`mx-auto flex h-13 w-13 items-center justify-center rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface-2)] ${info.tone}`}
        >
          <Icon className="h-6 w-6" strokeWidth={1.85} />
        </div>
        <h1 className="mt-4 text-lg font-semibold tracking-tight text-balance">{info.title}</h1>
        <p className="mt-2 text-sm leading-relaxed text-[var(--tg-hint)]">{info.body}</p>
        <div className="mt-6 flex flex-col gap-2.5">
          {onRetry && (kind === 'network' || kind === 'unauthorized' || kind === 'expired') && (
            <button
              type="button"
              onClick={onRetry}
              className="flex min-h-[46px] w-full items-center justify-center gap-2 rounded-xl bg-[var(--tg-accent)] px-4 text-sm font-semibold text-[var(--tg-accent-text)] transition-opacity hover:opacity-95 active:opacity-85 cursor-pointer"
            >
              <RefreshCw className="h-4 w-4" />
              <span>Reintentar</span>
            </button>
          )}
          {canClose && (
            <button
              type="button"
              onClick={() => tg?.close()}
              className="flex min-h-[44px] w-full items-center justify-center rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface-2)] px-4 text-sm font-medium text-[var(--tg-text)] transition-opacity active:opacity-85 cursor-pointer"
            >
              Cerrar Mini App
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
