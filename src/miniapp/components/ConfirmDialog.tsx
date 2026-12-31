import { useEffect, useId, useRef, type ReactNode, type RefObject } from 'react';
import { AlertTriangle, CheckCircle2, X } from 'lucide-react';

const FOCUSABLE_SELECTOR = [
  'a[href]',
  'button:not([disabled])',
  'input:not([disabled])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  '[tabindex]:not([tabindex="-1"])',
].join(', ');

// Pila global de diálogos abiertos para evitar cierres dobles con Escape
// y limitar la captura de foco al diálogo superior.
const openDialogStack: symbol[] = [];

function getFocusableElements(container: HTMLElement): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter(
    (el) => el.offsetParent !== null || el === document.activeElement
  );
}

function useDialogAccessibility(
  panelRef: RefObject<HTMLDivElement | null>,
  onClose: () => void,
  disableClose: boolean
) {
  const onCloseRef = useRef(onClose);
  const disableCloseRef = useRef(disableClose);
  onCloseRef.current = onClose;
  disableCloseRef.current = disableClose;

  useEffect(() => {
    const dialogId = Symbol('hydrocompress-dialog');
    const previousFocus =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    openDialogStack.push(dialogId);

    const panel = panelRef.current;
    if (panel) {
      const focusable = getFocusableElements(panel);
      const target = focusable[0] ?? panel;
      target.focus({ preventScroll: true });
    }

    const handleKeyDown = (e: KeyboardEvent) => {
      if (openDialogStack[openDialogStack.length - 1] !== dialogId) return;

      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        if (!disableCloseRef.current) {
          onCloseRef.current();
        }
        return;
      }

      if (e.key === 'Tab' && panelRef.current) {
        const focusable = getFocusableElements(panelRef.current);
        if (focusable.length === 0) {
          e.preventDefault();
          panelRef.current.focus({ preventScroll: true });
          return;
        }
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        const active = document.activeElement;
        if (e.shiftKey) {
          if (active === first || !panelRef.current.contains(active)) {
            e.preventDefault();
            last.focus({ preventScroll: true });
          }
        } else if (active === last || !panelRef.current.contains(active)) {
          e.preventDefault();
          first.focus({ preventScroll: true });
        }
      }
    };

    window.addEventListener('keydown', handleKeyDown, true);
    return () => {
      window.removeEventListener('keydown', handleKeyDown, true);
      const idx = openDialogStack.lastIndexOf(dialogId);
      if (idx !== -1) {
        openDialogStack.splice(idx, 1);
      }
      if (previousFocus && document.contains(previousFocus)) {
        previousFocus.focus({ preventScroll: true });
      }
    };
  }, [panelRef]);
}

export function ModalSheet({
  title,
  subtitle,
  onClose,
  maxWidth = 'max-w-sm',
  closeLabel = 'Cerrar',
  disableClose = false,
  children,
}: {
  title: string;
  subtitle?: string;
  onClose: () => void;
  maxWidth?: 'max-w-sm' | 'max-w-md' | 'max-w-lg';
  closeLabel?: string;
  disableClose?: boolean;
  children: ReactNode;
}) {
  const panelRef = useRef<HTMLDivElement | null>(null);
  const titleId = useId();
  const descriptionId = useId();
  useDialogAccessibility(panelRef, onClose, disableClose);

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      aria-describedby={subtitle ? descriptionId : undefined}
      onClick={(e) => {
        if (!disableClose && e.target === e.currentTarget) onClose();
      }}
      className="hc-backdrop fixed inset-0 z-50 flex items-end justify-center bg-slate-950/75 p-3 pb-[calc(0.75rem+env(safe-area-inset-bottom))] backdrop-blur-sm sm:items-center sm:p-4"
    >
      <div
        ref={panelRef}
        tabIndex={-1}
        className={`hc-sheet max-h-[88dvh] w-full ${maxWidth} overflow-y-auto rounded-3xl border border-[var(--tg-border-strong,var(--tg-border))] bg-[var(--tg-surface)] p-5 shadow-2xl shadow-black/50 space-y-4 focus:outline-none`}
      >
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <h2 id={titleId} className="text-sm font-semibold leading-snug text-[var(--tg-text)] break-words">
              {title}
            </h2>
            {subtitle && (
              <p id={descriptionId} className="mt-0.5 text-xs text-[var(--tg-hint)] break-words">
                {subtitle}
              </p>
            )}
          </div>
          <button
            type="button"
            disabled={disableClose}
            onClick={onClose}
            aria-label={closeLabel}
            className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[var(--tg-surface-2)] text-[var(--tg-hint)] transition-colors hover:text-[var(--tg-text)] disabled:opacity-40 cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        {children}
      </div>
    </div>
  );
}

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
  const panelRef = useRef<HTMLDivElement | null>(null);
  const titleId = useId();
  const descriptionId = useId();
  useDialogAccessibility(panelRef, onCancel, busy);

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      aria-describedby={description ? descriptionId : undefined}
      onClick={(e) => {
        if (!busy && e.target === e.currentTarget) onCancel();
      }}
      className="hc-backdrop fixed inset-0 z-[60] flex items-end justify-center bg-slate-950/75 p-3 pb-[calc(0.75rem+env(safe-area-inset-bottom))] backdrop-blur-sm sm:items-center sm:p-4"
    >
      <div
        ref={panelRef}
        tabIndex={-1}
        className="hc-sheet max-h-[90dvh] w-full max-w-sm overflow-y-auto rounded-3xl border border-[var(--tg-border-strong,var(--tg-border))] bg-[var(--tg-surface)] p-5 shadow-2xl shadow-black/50 focus:outline-none"
      >
        <div className="flex items-start gap-3">
          <div
            className={`flex h-10 w-10 shrink-0 items-center justify-center rounded-xl ${
              danger ? 'bg-rose-500/15 text-rose-300' : 'bg-[var(--tg-surface-2)] text-[var(--tg-accent)]'
            }`}
          >
            <AlertTriangle className="h-5 w-5" />
          </div>
          <div className="min-w-0 flex-1">
            <h2 id={titleId} className="text-sm font-semibold text-[var(--tg-text)]">
              {title}
            </h2>
            {description && (
              <p id={descriptionId} className="mt-1 text-xs leading-relaxed text-[var(--tg-hint)]">
                {description}
              </p>
            )}
          </div>
          <button
            type="button"
            disabled={busy}
            onClick={onCancel}
            aria-label="Cerrar confirmación"
            className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-[var(--tg-hint)] transition-colors hover:bg-[var(--tg-surface-2)] hover:text-[var(--tg-text)] disabled:opacity-40 cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="mt-5 grid grid-cols-2 gap-2.5">
          <button
            type="button"
            disabled={busy}
            onClick={onCancel}
            className="min-h-[44px] rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface-2)] px-4 text-xs font-semibold text-[var(--tg-text)] transition-colors hover:bg-[var(--tg-surface-3,var(--tg-surface-2))] disabled:opacity-50 cursor-pointer"
          >
            Cancelar
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={onConfirm}
            className={`min-h-[44px] rounded-xl px-4 text-xs font-semibold transition-opacity disabled:opacity-50 cursor-pointer ${
              danger
                ? 'bg-rose-600 text-white hover:bg-rose-500 active:bg-rose-700'
                : 'bg-[var(--tg-accent)] text-[var(--tg-accent-text)] hover:opacity-95 active:opacity-85'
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
      className={`hc-sheet flex items-start justify-between gap-2.5 rounded-2xl border px-3.5 py-2.5 text-xs ${
        isOk
          ? 'border-emerald-500/35 bg-emerald-950/40 text-emerald-100'
          : 'border-rose-500/35 bg-rose-950/40 text-rose-100'
      }`}
    >
      <div className="flex min-w-0 items-start gap-2">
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
        className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg opacity-80 transition-opacity hover:opacity-100 cursor-pointer"
      >
        <X className="h-3.5 w-3.5" />
      </button>
    </div>
  );
}
