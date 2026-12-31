import { useCallback, useEffect, useState } from 'react';
import { ApiError, miniAppApi } from './api';
import { BottomNav } from './components/BottomNav';
import { AccessGate, LoadingRows, type GateKind } from './components/StateViews';
import { AdminScreen } from './screens/AdminScreen';
import { FilesScreen } from './screens/FilesScreen';
import { OperationsScreen } from './screens/OperationsScreen';
import { PanelScreen } from './screens/PanelScreen';
import { bindBackButton, initTelegramApp, isRunningInsideTelegram } from './telegram';
import type {
  MiniAppTab,
  OperationsResponse,
  OverviewResponse,
  SseSnapshotPayload,
  WebAppUser,
} from './types';
import { useLiveEvents } from './useLiveEvents';

const TAB_TITLES: Record<MiniAppTab, string> = {
  panel: 'Panel',
  operations: 'Operaciones',
  files: 'Archivos',
  admin: 'Administración',
};

export function MiniApp() {
  const [booting, setBooting] = useState(true);
  const [gate, setGate] = useState<{ kind: GateKind; message?: string } | null>(null);
  const [user, setUser] = useState<WebAppUser | null>(null);
  const [pollingFallbackSec, setPollingFallbackSec] = useState(5);

  const [activeTab, setActiveTab] = useState<MiniAppTab>('panel');
  const [filesPath, setFilesPath] = useState('');
  const [filesParentPath, setFilesParentPath] = useState('');

  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [operations, setOperations] = useState<OperationsResponse | null>(null);
  const [dataLoading, setDataLoading] = useState(false);
  const [overviewError, setOverviewError] = useState<string | null>(null);
  const [opsError, setOpsError] = useState<string | null>(null);

  // Inicializa el SDK oficial de Telegram Web App y escucha cambios de tema/viewport.
  useEffect(() => {
    return initTelegramApp();
  }, []);

  const handleAuthError = useCallback((err: ApiError) => {
    if (err.isExpired) {
      setGate({ kind: 'expired', message: err.message });
    } else if (err.isForbidden) {
      setGate({ kind: 'forbidden', message: err.message });
    } else {
      setGate({ kind: 'unauthorized', message: err.message });
    }
  }, []);

  const handleAdminForbidden = useCallback((err: ApiError) => {
    // Oculta la sección de administración si el backend revoca o niega acceso owner.
    setUser((prev) =>
      prev && prev.role === 'owner'
        ? { ...prev, role: 'authorized', permissions: prev.permissions.filter((p) => !p.startsWith('admin')) }
        : prev
    );
    setActiveTab('panel');
    setOverviewError(err.message || 'No tienes permisos de administración.');
  }, []);

  const loadInitialData = useCallback(
    async (signal?: AbortSignal) => {
      setDataLoading(true);
      setOverviewError(null);
      setOpsError(null);
      try {
        const [ovRes, opRes] = await Promise.allSettled([
          miniAppApi.getOverview(signal),
          miniAppApi.getOperations(signal),
        ]);
        if (signal?.aborted) return;

        if (ovRes.status === 'fulfilled') {
          setOverview(ovRes.value);
          if (ovRes.value.polling_fallback_sec > 0) {
            setPollingFallbackSec(ovRes.value.polling_fallback_sec);
          }
        } else {
          const err = ovRes.reason;
          if (err instanceof ApiError && (err.isUnauthorized || err.isForbidden)) {
            handleAuthError(err);
            return;
          }
          setOverviewError(err instanceof Error ? err.message : 'No se pudo cargar el panel.');
        }

        if (opRes.status === 'fulfilled') {
          setOperations(opRes.value);
        } else {
          const err = opRes.reason;
          if (err instanceof ApiError && (err.isUnauthorized || err.isForbidden)) {
            handleAuthError(err);
            return;
          }
          setOpsError(err instanceof Error ? err.message : 'No se pudieron cargar las operaciones.');
        }
      } finally {
        if (!signal?.aborted) setDataLoading(false);
      }
    },
    [handleAuthError]
  );

  const bootstrap = useCallback(
    async (signal?: AbortSignal) => {
      setBooting(true);
      setGate(null);

      if (!isRunningInsideTelegram()) {
        setGate({ kind: 'outside_telegram' });
        setBooting(false);
        return;
      }

      try {
        const me = await miniAppApi.getMe(signal);
        if (signal?.aborted) return;
        if (me.user.role === 'denied') {
          setGate({ kind: 'forbidden' });
          setBooting(false);
          return;
        }
        setUser(me.user);
        if (me.features?.polling_fallback_sec > 0) {
          setPollingFallbackSec(me.features.polling_fallback_sec);
        }
        setBooting(false);
        await loadInitialData(signal);
      } catch (err) {
        if (signal?.aborted || (err instanceof DOMException && err.name === 'AbortError')) return;
        if (err instanceof ApiError) {
          if (err.isExpired) setGate({ kind: 'expired', message: err.message });
          else if (err.isUnauthorized) setGate({ kind: 'unauthorized', message: err.message });
          else if (err.isForbidden) setGate({ kind: 'forbidden', message: err.message });
          else setGate({ kind: 'network', message: err.message });
        } else {
          setGate({ kind: 'network' });
        }
        setBooting(false);
      }
    },
    [loadInitialData]
  );

  useEffect(() => {
    const ctrl = new AbortController();
    bootstrap(ctrl.signal);
    return () => ctrl.abort();
  }, [bootstrap]);

  const handleSnapshot = useCallback((snapshot: SseSnapshotPayload) => {
    setOverview(snapshot.overview);
    setOperations(snapshot.operations);
    setOverviewError(null);
    setOpsError(null);
  }, []);

  const isOwner = user?.role === 'owner';
  const liveEnabled = !booting && !gate && Boolean(user);

  const liveState = useLiveEvents({
    enabled: liveEnabled,
    pollingFallbackSec,
    onSnapshot: handleSnapshot,
    onAuthError: handleAuthError,
  });

  // Protección adicional: si pierde el rol owner, nunca permanece en admin.
  useEffect(() => {
    if (!isOwner && activeTab === 'admin') {
      setActiveTab('panel');
    }
  }, [isOwner, activeTab]);

  const handleNavigateFiles = useCallback((nextPath: string, parentPath?: string) => {
    setFilesPath(nextPath);
    if (parentPath !== undefined) {
      setFilesParentPath(parentPath);
    }
  }, []);

  // Vincula el botón Atrás nativo de Telegram Android.
  const canGoBack = (activeTab === 'files' && filesPath !== '') || activeTab !== 'panel';
  useEffect(() => {
    if (!user || gate) return bindBackButton(false, () => {});
    return bindBackButton(canGoBack, () => {
      if (activeTab === 'files' && filesPath !== '') {
        setFilesPath(filesParentPath);
      } else {
        setActiveTab('panel');
      }
    });
  }, [user, gate, canGoBack, activeTab, filesPath, filesParentPath]);

  if (gate) {
    return (
      <AccessGate
        kind={gate.kind}
        message={gate.message}
        onRetry={gate.kind === 'outside_telegram' ? undefined : () => bootstrap()}
      />
    );
  }

  if (booting || !user) {
    return (
      <div className="min-h-[var(--tg-vp-height,100dvh)] bg-[var(--tg-bg)] px-4 py-6 pt-[calc(1.5rem+env(safe-area-inset-top))] text-[var(--tg-text)]">
        <div className="mx-auto max-w-6xl space-y-5">
          <div className="flex items-center gap-2.5">
            <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-[var(--tg-accent)]/15 text-[var(--tg-accent)]">
              <svg viewBox="0 0 24 24" className="h-4 w-4" fill="none" stroke="currentColor" strokeWidth="2.1" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M12 2.5 4.5 11.2a7.5 7.5 0 1 0 15 0L12 2.5Z" />
                <path d="M9.5 14.5h5" />
              </svg>
            </span>
            <p className="text-sm font-semibold tracking-tight">HydroCompress</p>
          </div>
          <LoadingRows count={4} />
        </div>
      </div>
    );
  }

  const activeOpsCount = operations?.counts?.active ?? overview?.queue?.active ?? 0;

  const liveDotClass =
    liveState === 'live'
      ? 'bg-emerald-400'
      : liveState === 'polling'
      ? 'bg-sky-400'
      : liveState === 'connecting' || liveState === 'reconnecting'
      ? 'bg-amber-400 animate-pulse'
      : liveState === 'error'
      ? 'bg-rose-400'
      : 'bg-slate-500';

  const liveShortLabel =
    liveState === 'live'
      ? 'En vivo'
      : liveState === 'polling'
      ? 'Respaldo'
      : liveState === 'connecting'
      ? 'Conectando'
      : liveState === 'reconnecting'
      ? 'Reconectando'
      : liveState === 'paused'
      ? 'En pausa'
      : liveState === 'error'
      ? 'Sin conexión en vivo'
      : 'Desconectado';

  return (
    <div className="min-h-[var(--tg-vp-height,100dvh)] bg-[var(--tg-bg)] text-[var(--tg-text)]">
      {/* Cabecera compacta (52px) con identidad HydroCompress y estado real del flujo */}
      <header className="sticky top-0 z-30 border-b border-[var(--tg-border)] bg-[var(--tg-bg)]/88 pt-[env(safe-area-inset-top)] backdrop-blur-xl">
        <div className="mx-auto flex h-[52px] max-w-6xl items-center justify-between gap-3 px-4">
          <div className="flex min-w-0 items-center gap-2.5">
            <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg border border-[var(--tg-accent)]/25 bg-[var(--tg-accent)]/12 text-[var(--tg-accent)]">
              <svg viewBox="0 0 24 24" className="h-4 w-4" fill="none" stroke="currentColor" strokeWidth="2.1" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M12 2.5 4.5 11.2a7.5 7.5 0 1 0 15 0L12 2.5Z" />
                <path d="M9.5 14.5h5" />
              </svg>
            </span>
            <div className="flex min-w-0 items-baseline gap-2">
              <h1 className="truncate text-sm font-semibold tracking-tight text-[var(--tg-text)] whitespace-nowrap shrink-0">
                HydroCompress
              </h1>
              <span aria-hidden="true" className="text-xs text-[var(--tg-hint)]/60">
                ·
              </span>
              <span className="truncate text-xs font-medium text-[var(--tg-hint)]">
                {TAB_TITLES[activeTab]}
              </span>
            </div>
          </div>
          <div className="flex shrink-0 items-center gap-3 text-[11px] text-[var(--tg-hint)]">
            <span
              className="inline-flex items-center gap-1.5 whitespace-nowrap"
              title={`Estado del flujo: ${liveShortLabel}`}
            >
              <span className={`h-1.5 w-1.5 rounded-full ${liveDotClass}`} aria-hidden="true" />
              <span className="hidden sm:inline">{liveShortLabel}</span>
            </span>
            <span aria-hidden="true" className="hidden sm:inline text-[var(--tg-hint)]/40">
              ·
            </span>
            <span className="font-medium text-[var(--tg-text)]/80 whitespace-nowrap">
              {isOwner ? 'Propietario' : user.first_name || 'Autorizado'}
            </span>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-6xl px-4 pb-[calc(5.75rem+env(safe-area-inset-bottom))] pt-4 sm:pt-5">
        {activeTab === 'panel' && (
          <PanelScreen
            overview={overview}
            loading={dataLoading}
            error={overviewError}
            isOwner={isOwner}
            liveState={liveState}
            onRetry={() => loadInitialData()}
            onNavigateTab={setActiveTab}
          />
        )}

        {activeTab === 'operations' && (
          <OperationsScreen
            operations={operations}
            loading={dataLoading}
            error={opsError}
            liveState={liveState}
            isOwner={isOwner}
            onRetry={() => loadInitialData()}
            onAuthError={handleAuthError}
          />
        )}

        {activeTab === 'files' && (
          <FilesScreen
            currentPath={filesPath}
            onNavigatePath={handleNavigateFiles}
            onAuthError={handleAuthError}
          />
        )}

        {activeTab === 'admin' && isOwner && (
          <AdminScreen onForbidden={handleAdminForbidden} onAuthError={handleAuthError} />
        )}
      </main>

      <BottomNav
        activeTab={activeTab}
        isOwner={isOwner}
        activeOpsCount={activeOpsCount}
        onSelect={setActiveTab}
      />
    </div>
  );
}

export default MiniApp;
