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
        <div className="mx-auto max-w-5xl">
          <p className="mb-4 text-sm font-semibold">HydroCompress</p>
          <LoadingRows count={4} />
        </div>
      </div>
    );
  }

  const activeOpsCount = operations?.counts?.active ?? overview?.queue?.active ?? 0;

  return (
    <div className="min-h-[var(--tg-vp-height,100dvh)] bg-[var(--tg-bg)] text-[var(--tg-text)]">
      {/* Cabecera compacta (48px) dentro del límite móvil */}
      <header className="sticky top-0 z-30 border-b border-[var(--tg-border)] bg-[var(--tg-bg)]/95 pt-[env(safe-area-inset-top)] backdrop-blur-md">
        <div className="mx-auto flex h-12 max-w-5xl items-center justify-between gap-3 px-4">
          <div className="flex min-w-0 items-baseline gap-2">
            <h1 className="truncate text-sm font-semibold tracking-tight text-[var(--tg-text)]">
              HydroCompress
            </h1>
            <span aria-hidden="true" className="text-xs text-[var(--tg-hint)]">
              ·
            </span>
            <span className="truncate text-xs text-[var(--tg-hint)]">{TAB_TITLES[activeTab]}</span>
          </div>
          <span className="shrink-0 text-[11px] font-medium text-[var(--tg-hint)]">
            {isOwner ? 'Propietario' : user.first_name || 'Autorizado'}
          </span>
        </div>
      </header>

      <main className="mx-auto max-w-5xl px-4 pb-[calc(5.5rem+env(safe-area-inset-bottom))] pt-4">
        {activeTab === 'panel' && (
          <PanelScreen
            overview={overview}
            loading={dataLoading}
            error={overviewError}
            isOwner={isOwner}
            liveState={liveState}
            onRetry={() => loadInitialData()}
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
