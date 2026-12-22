import { AlertTriangle, CheckCircle2, X } from 'lucide-react';

export function ConfirmDialog({
  title,
  description,
  confirmLabel = 'Confirmar',
  danger = false,
  busy = false,
  onConfirm,
  onCancel,
}: {
  title: string;
  description: string;
  confirmLabel?: string;
  danger?: boolean;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="confirm-dialog-title"
      className="fixed inset-0 z-50 flex items-end justify-center bg-slate-950/75 p-4 pb-[calc(1rem+env(safe-area-inset-bottom))] backdrop-blur-sm sm:items-center"
    >
      <div className="max-h-[90dvh] w-full max-w-sm overflow-y-auto rounded-3xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-5 shadow-2xl">
        <div className="flex items-start gap-3">
          <div
            className={`flex h-10 w-10 shrink-0 items-center justify-center rounded-xl ${
              danger ? 'bg-rose-500/15 text-rose-300' : 'bg-[var(--tg-surface-2)] text-[var(--tg-accent)]'
            }`}
          >
            <AlertTriangle className="h-5 w-5" />
          </div>
          <div className="min-w-0">
            <h2 id="confirm-dialog-title" className="text-sm font-semibold text-[var(--tg-text)]">
              {title}
            </h2>
            <p className="mt-1 text-xs leading-relaxed text-[var(--tg-hint)]">{description}</p>
          </div>
        </div>
        <div className="mt-5 grid grid-cols-2 gap-2.5">
          <button
            type="button"
            disabled={busy}
            onClick={onCancel}
            className="min-h-[44px] rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface-2)] px-4 text-xs font-semibold text-[var(--tg-text)] disabled:opacity-50 cursor-pointer"
          >
            Cancelar
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={onConfirm}
            className={`min-h-[44px] rounded-xl px-4 text-xs font-semibold disabled:opacity-50 cursor-pointer ${
              danger
                ? 'bg-rose-600 text-white active:bg-rose-700'
                : 'bg-[var(--tg-accent)] text-[var(--tg-accent-text)] active:opacity-85'
            }`}
          >
            {busy ? 'Procesando...' : confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}

export function ActionNotice({
  kind,
  message,
  onDismiss,
}: {
  kind: 'ok' | 'error';
  message: string;
  onDismiss: () => void;
}) {
  const isOk = kind === 'ok';
  return (
    <div
      role={isOk ? 'status' : 'alert'}
      className={`flex items-start justify-between gap-2.5 rounded-2xl border px-3.5 py-2.5 text-xs ${
        isOk
          ? 'border-emerald-500/30 bg-emerald-950/35 text-emerald-100'
          : 'border-rose-500/30 bg-rose-950/35 text-rose-100'
      }`}
    >
      <div className="flex items-start gap-2 min-w-0">
        {isOk ? (
          <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-300" />
        ) : (
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-rose-300" />
        )}
        <span className="leading-relaxed break-words">{message}</span>
      </div>
      <button
        type="button"
        onClick={onDismiss}
        aria-label="Cerrar aviso"
        className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg opacity-80 hover:opacity-100 cursor-pointer"
      >
        <X className="h-3.5 w-3.5" />
      </button>
    </div>
  );
}
