import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Clock,
  Film,
  History,
  Play,
  RefreshCw,
  Search,
  StopCircle,
  Trash2,
  X,
} from 'lucide-react';
import { ApiError, miniAppApi } from '../api';
import { actionKindLabel, formatBytes, formatDateTime, formatDuration } from '../format';
import { hapticImpact, hapticSelect } from '../telegram';
import type {
  HistoryItem,
  LiveConnectionState,
  MediaTaskItem,
  OperationItem,
  OperationsResponse,
} from '../types';
import { ActionNotice, ConfirmDialog } from '../components/ConfirmDialog';
import { EmptyState, ErrorBanner, LoadingRows } from '../components/StateViews';

type OpsSubTab = 'active' | 'pending' | 'history';

interface OperationsScreenProps {
  operations: OperationsResponse | null;
  loading: boolean;
  error: string | null;
  liveState: LiveConnectionState;
  isOwner: boolean;
  onRetry: () => void;
  onAuthError: (err: ApiError) => void;
}

function mediaTaskStatusLabel(status: string): { label: string; color: string } {
  const s = (status || '').toLowerCase();
  if (s === 'done' || s === 'completed') return { label: 'Completada', color: 'text-emerald-300' };
  if (s === 'running') return { label: 'En ejecución', color: 'text-[var(--tg-accent)]' };
  if (s === 'queued') return { label: 'En espera', color: 'text-amber-300' };
  if (s === 'cancelling') return { label: 'Cancelando', color: 'text-amber-300' };
  if (s === 'cancelled' || s === 'canceled') return { label: 'Cancelada', color: 'text-[var(--tg-hint)]' };
  if (s === 'failed' || s === 'error') return { label: 'Error', color: 'text-rose-300' };
  return { label: status || 'Desconocido', color: 'text-[var(--tg-hint)]' };
}

function OperationCard({
  item,
  isOwner,
  busy,
  onRequestCancel,
}: {
  item: OperationItem;
  isOwner: boolean;
  busy: boolean;
  onRequestCancel: (item: OperationItem) => void;
}) {
  const hasPct = item.progress_pct !== null && Number.isFinite(item.progress_pct);
  const pct = hasPct ? Math.max(0, Math.min(100, item.progress_pct as number)) : 0;
  const canCancel = item.is_mine || isOwner;
  const isActive = item.status === 'active';

  return (
    <article className="flex flex-col justify-between rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4 transition-colors hover:border-[var(--tg-border-strong,var(--tg-border))]">
      <div className="flex items-start justify-between gap-3">
        <div className="flex min-w-0 items-start gap-3">
          <div
            className={`mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-xl ${
              isActive
                ? 'bg-[var(--tg-accent)]/12 text-[var(--tg-accent)]'
                : 'bg-[var(--tg-surface-2)] text-[var(--tg-hint)]'
            }`}
          >
            {isActive ? <Play className="h-4 w-4" /> : <Clock className="h-4 w-4" />}
          </div>
          <div className="min-w-0">
            <h3 className="text-sm font-semibold leading-snug text-[var(--tg-text)] break-words">
              {item.filename || 'Tarea sin nombre'}
            </h3>
            <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-[var(--tg-hint)]">
              <span>{actionKindLabel(item.action_kind)}</span>
              <span aria-hidden="true">·</span>
              <span className={isActive ? 'text-[var(--tg-accent)] font-medium' : ''}>
                {isActive ? 'En proceso' : 'En espera'}
              </span>
              {item.expected_size > 0 && (
                <>
                  <span aria-hidden="true">·</span>
                  <span className="tabular-nums">{formatBytes(item.expected_size)}</span>
                </>
              )}
            </p>
          </div>
        </div>
        <span className="shrink-0 font-mono text-xs font-medium text-[var(--tg-hint)] tabular-nums">
          {formatDuration(item.elapsed_sec)}
        </span>
      </div>

      <div className="mt-3.5 border-t border-[var(--tg-border)] pt-3">
        <div className="flex items-center justify-between gap-2 text-xs">
          <span className="truncate text-[var(--tg-text)]/90">{item.stage || 'Sin etapa informada'}</span>
          {hasPct && (
            <span className="shrink-0 font-semibold text-[var(--tg-accent)] tabular-nums">
              {pct.toFixed(1)}%
            </span>
          )}
        </div>
        {hasPct && (
          <div
            className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-[var(--tg-surface-2)]"
            role="progressbar"
            aria-valuenow={Math.round(pct)}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-label={`Progreso de ${item.filename || 'tarea'}`}
          >
            <div
              className="h-full rounded-full bg-[var(--tg-accent)] transition-[width] duration-300 ease-out"
              style={{ width: `${pct}%` }}
            />
          </div>
        )}
        <div className="mt-3 flex items-center justify-between gap-2">
          <div className="min-w-0">
            {isOwner && item.user_label && (
              <p className="truncate text-[11px] text-[var(--tg-hint)] tabular-nums">
                Usuario: {item.user_label}
                {item.ffmpeg_pid ? ` · PID ${item.ffmpeg_pid}` : ''}
              </p>
            )}
          </div>
          {canCancel && (
            <button
              type="button"
              disabled={busy}
              onClick={() => onRequestCancel(item)}
              className="inline-flex min-h-[40px] shrink-0 items-center gap-1.5 rounded-xl border border-rose-500/35 bg-rose-950/35 px-3 text-xs font-medium text-rose-200 transition-colors hover:bg-rose-900/45 active:opacity-75 disabled:opacity-45 cursor-pointer"
            >
              <StopCircle className="h-3.5 w-3.5" />
              <span>Cancelar</span>
            </button>
          )}
        </div>
      </div>
    </article>
  );
}

export function OperationsScreen({
  operations,
  loading,
  error,
  liveState,
  isOwner,
  onRetry,
  onAuthError,
}: OperationsScreenProps) {
  const [subTab, setSubTab] = useState<OpsSubTab>('active');
  const [history, setHistory] = useState<HistoryItem[]>([]);
  const [historyFilter, setHistoryFilter] = useState('');
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [mediaTasks, setMediaTasks] = useState<MediaTaskItem[]>([]);
  const [notice, setNotice] = useState<{ kind: 'ok' | 'error'; message: string } | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [confirmState, setConfirmState] = useState<
    | { kind: 'single'; job: OperationItem }
    | { kind: 'mine' }
    | { kind: 'all' }
    | null
  >(null);

  const loadHistory = useCallback(async () => {
    if (!isOwner) return;
    setHistoryLoading(true);
    setHistoryError(null);
    try {
      const res = await miniAppApi.getHistory(30);
      setHistory(res.items);
    } catch (err) {
      if (err instanceof ApiError && (err.isUnauthorized || err.isForbidden)) {
        onAuthError(err);
        return;
      }
      setHistoryError(err instanceof Error ? err.message : 'No se pudo cargar el historial.');
    } finally {
      setHistoryLoading(false);
    }
  }, [isOwner, onAuthError]);

  const loadMediaTasks = useCallback(async () => {
    try {
      const res = await miniAppApi.getMediaTasks();
      setMediaTasks(res.tasks);
    } catch (err) {
      if (err instanceof ApiError && (err.isUnauthorized || err.isForbidden)) {
        onAuthError(err);
      }
    }
  }, [onAuthError]);

  useEffect(() => {
    if (!isOwner && subTab === 'history') {
      setSubTab('active');
    }
  }, [isOwner, subTab]);

  useEffect(() => {
    if (isOwner && subTab === 'history' && history.length === 0 && !historyLoading) {
      loadHistory();
    }
  }, [isOwner, subTab, history.length, historyLoading, loadHistory]);

  useEffect(() => {
    if (subTab !== 'active') return;
    loadMediaTasks();
  }, [subTab, loadMediaTasks]);

  const hasRunningMediaTask = mediaTasks.some(
    (t) => t.status === 'queued' || t.status === 'running' || t.status === 'cancelling'
  );
  useEffect(() => {
    if (!hasRunningMediaTask || subTab !== 'active') return;
    const id = window.setInterval(loadMediaTasks, 2500);
    return () => window.clearInterval(id);
  }, [hasRunningMediaTask, subTab, loadMediaTasks]);

  const activeItems = operations?.active ?? [];
  const pendingItems = operations?.pending ?? [];
  const totalVisible = activeItems.length + pendingItems.length;
  const myVisible = [...activeItems, ...pendingItems].filter((j) => j.is_mine).length;

  const filteredHistory = useMemo(() => {
    const q = historyFilter.trim().toLowerCase();
    if (!q) return history;
    return history.filter((h) =>
      [h.title, h.item_key, h.action_kind, h.category, h.source_site]
        .filter(Boolean)
        .some((v) => String(v).toLowerCase().includes(q))
    );
  }, [history, historyFilter]);

  const executeConfirm = async () => {
    if (!confirmState) return;
    const actionKey =
      confirmState.kind === 'single' ? `job:${confirmState.job.job_id}` : confirmState.kind;
    setBusyKey(actionKey);
    setNotice(null);
    try {
      if (confirmState.kind === 'single') {
        const res = await miniAppApi.cancelJob(confirmState.job.job_id);
        setNotice({
          kind: 'ok',
          message: res.cancelled
            ? `Cancelación solicitada para ${confirmState.job.filename || confirmState.job.job_id}.`
            : 'La tarea ya había finalizado.',
        });
      } else if (confirmState.kind === 'mine') {
        const res = await miniAppApi.cancelMyJobs();
        setNotice({ kind: 'ok', message: `Se cancelaron ${res.cancelled_count} tarea(s) propias.` });
      } else if (confirmState.kind === 'all') {
        const res = await miniAppApi.cancelAllJobs();
        setNotice({ kind: 'ok', message: `Cancelación global ejecutada (${res.cancelled_count} tarea(s)).` });
      }
      hapticImpact('medium');
      onRetry();
    } catch (err) {
      if (err instanceof ApiError && (err.isUnauthorized || err.isForbidden)) {
        if (err.code === 'forbidden_other_job') {
          setNotice({ kind: 'error', message: err.message });
          setConfirmState(null);
          return;
        }
        onAuthError(err);
        return;
      }
      setNotice({ kind: 'error', message: err instanceof Error ? err.message : 'No se pudo cancelar.' });
    } finally {
      setBusyKey(null);
      setConfirmState(null);
    }
  };

  const handleCancelMediaTask = async (taskId: string) => {
    setBusyKey(`mt:${taskId}`);
    try {
      await miniAppApi.cancelMediaTask(taskId);
      setNotice({ kind: 'ok', message: 'Cancelación multimedia solicitada.' });
      loadMediaTasks();
    } catch (err) {
      setNotice({ kind: 'error', message: err instanceof Error ? err.message : 'No se pudo cancelar la tarea.' });
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <div className="space-y-4">
      {notice && <ActionNotice kind={notice.kind} message={notice.message} onDismiss={() => setNotice(null)} />}

      <div className="flex items-center justify-between gap-3">
        <div
          className={`grid flex-1 gap-1 rounded-xl bg-[var(--tg-surface)] p-1 border border-[var(--tg-border)] ${
            isOwner ? 'grid-cols-3' : 'grid-cols-2'
          }`}
        >
          {(
            [
              { id: 'active', label: `Activas (${activeItems.length})` },
              { id: 'pending', label: `Cola (${pendingItems.length})` },
              ...(isOwner ? [{ id: 'history' as const, label: 'Historial' }] : []),
            ] as const
          ).map((tab) => {
            const active = subTab === tab.id;
            return (
              <button
                key={tab.id}
                type="button"
                onClick={() => {
                  if (subTab !== tab.id) {
                    hapticSelect();
                    setSubTab(tab.id);
                  }
                }}
                className={`min-h-[40px] rounded-lg px-2 text-xs font-medium whitespace-nowrap transition-colors tabular-nums cursor-pointer ${
                  active
                    ? 'bg-[var(--tg-surface-2)] text-[var(--tg-text)]'
                    : 'text-[var(--tg-hint)] hover:text-[var(--tg-text)]'
                }`}
              >
                {tab.label}
              </button>
            );
          })}
        </div>
        <button
          type="button"
          onClick={() => {
            if (subTab === 'history') loadHistory();
            else {
              onRetry();
              if (subTab === 'active') loadMediaTasks();
            }
          }}
          aria-label="Actualizar operaciones"
          className="flex min-h-[44px] min-w-[44px] shrink-0 items-center justify-center rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] text-[var(--tg-text)] active:opacity-75 cursor-pointer"
        >
          <RefreshCw className="h-4 w-4" />
        </button>
      </div>

      {subTab !== 'history' && (myVisible > 0 || (isOwner && totalVisible > 0)) && (
        <div className="flex flex-wrap gap-2">
          {myVisible > 0 && (
            <button
              type="button"
              disabled={busyKey !== null}
              onClick={() => setConfirmState({ kind: 'mine' })}
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] px-3.5 text-xs font-medium text-[var(--tg-text)] disabled:opacity-45 cursor-pointer"
            >
              <StopCircle className="h-3.5 w-3.5 text-rose-300" />
              <span>Cancelar mis tareas ({myVisible})</span>
            </button>
          )}
          {isOwner && totalVisible > 0 && (
            <button
              type="button"
              disabled={busyKey !== null}
              onClick={() => setConfirmState({ kind: 'all' })}
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-xl border border-rose-500/40 bg-rose-950/40 px-3.5 text-xs font-medium text-rose-200 disabled:opacity-45 cursor-pointer"
            >
              <Trash2 className="h-3.5 w-3.5" />
              <span>Cancelar toda la cola ({totalVisible})</span>
            </button>
          )}
        </div>
      )}

      {subTab !== 'history' && error && <ErrorBanner message={error} onRetry={onRetry} />}

      {subTab !== 'history' && (
        <p className="text-xs text-[var(--tg-hint)]">
          {liveState === 'live'
            ? 'Actualización en vivo conectada.'
            : liveState === 'polling'
            ? 'Usando actualización periódica de respaldo.'
            : liveState === 'reconnecting'
            ? 'Reconectando con el flujo en vivo...'
            : liveState === 'paused'
            ? 'Actualizaciones en pausa mientras la app está en segundo plano.'
            : 'Consultando cola actual.'}
        </p>
      )}

      {subTab === 'active' && (
        <div className="space-y-4">
          {loading && !operations ? (
            <LoadingRows count={3} />
          ) : activeItems.length === 0 ? (
            <EmptyState
              title="Sin operaciones activas"
              description="Cuando el bot inicie una descarga, compresión o conversión aparecerá aquí automáticamente."
            />
          ) : (
            <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
              {activeItems.map((item) => (
                <OperationCard
                  key={item.job_id}
                  item={item}
                  isOwner={isOwner}
                  busy={busyKey === `job:${item.job_id}` || busyKey === 'all' || busyKey === 'mine'}
                  onRequestCancel={(job) => setConfirmState({ kind: 'single', job })}
                />
              ))}
            </div>
          )}

          {mediaTasks.length > 0 && (
            <section className="space-y-2.5 pt-1">
              <div className="flex items-center gap-2">
                <Film className="h-3.5 w-3.5 text-[var(--tg-hint)]" />
                <h3 className="text-xs font-semibold text-[var(--tg-hint)]">
                  Herramientas multimedia recientes
                </h3>
              </div>
              <div className="divide-y divide-[var(--tg-border)] overflow-hidden rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)]">
                {mediaTasks.slice(0, 8).map((mt) => {
                  const st = mediaTaskStatusLabel(mt.status);
                  return (
                    <div key={mt.task_id} className="flex items-start justify-between gap-3 p-4 text-xs">
                      <div className="min-w-0">
                        <p className="truncate font-medium text-[var(--tg-text)]">{mt.source_path}</p>
                        <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[var(--tg-hint)]">
                          <span>{actionKindLabel(mt.kind)}</span>
                          <span aria-hidden="true">·</span>
                          <span className={`font-medium ${st.color}`}>{st.label}</span>
                          {mt.message && (
                            <>
                              <span aria-hidden="true">·</span>
                              <span>{mt.message}</span>
                            </>
                          )}
                        </p>
                      </div>
                      {(mt.status === 'queued' || mt.status === 'running') &&
                        (mt.kind.startsWith('remux_') || mt.kind.startsWith('audio_')) && (
                        <button
                          type="button"
                          disabled={busyKey === `mt:${mt.task_id}`}
                          onClick={() => handleCancelMediaTask(mt.task_id)}
                          className="min-h-[38px] shrink-0 rounded-xl border border-rose-500/35 bg-rose-950/35 px-3 font-medium text-rose-200 disabled:opacity-45 cursor-pointer"
                        >
                          Cancelar
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>
            </section>
          )}
        </div>
      )}

      {subTab === 'pending' &&
        (loading && !operations ? (
          <LoadingRows count={3} />
        ) : pendingItems.length === 0 ? (
          <EmptyState
            icon={<Clock className="h-5 w-5" strokeWidth={1.75} />}
            title="Cola vacía"
            description="No hay tareas esperando turno en este momento."
          />
        ) : (
          <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
            {pendingItems.map((item) => (
              <OperationCard
                key={item.job_id}
                item={item}
                isOwner={isOwner}
                busy={busyKey === `job:${item.job_id}` || busyKey === 'all' || busyKey === 'mine'}
                onRequestCancel={(job) => setConfirmState({ kind: 'single', job })}
              />
            ))}
          </div>
        ))}

      {isOwner && subTab === 'history' && (
        <div className="space-y-3">
          {history.length > 0 && (
            <div className="relative">
              <Search className="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-[var(--tg-hint)]" />
              <input
                type="search"
                value={historyFilter}
                onChange={(e) => setHistoryFilter(e.target.value)}
                placeholder="Buscar en el historial..."
                aria-label="Buscar en el historial"
                className="h-11 w-full rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] pl-10 pr-11 text-sm text-[var(--tg-text)] placeholder:text-[var(--tg-hint)] focus:border-[var(--tg-accent)] focus:outline-none"
              />
              {historyFilter && (
                <button
                  type="button"
                  onClick={() => setHistoryFilter('')}
                  aria-label="Limpiar búsqueda"
                  className="absolute right-1.5 top-1/2 flex h-9 w-9 -translate-y-1/2 items-center justify-center rounded-lg text-[var(--tg-hint)] cursor-pointer"
                >
                  <X className="h-4 w-4" />
                </button>
              )}
            </div>
          )}
          {historyError && <ErrorBanner message={historyError} onRetry={loadHistory} />}
          {historyLoading && history.length === 0 ? (
            <LoadingRows count={4} />
          ) : filteredHistory.length === 0 ? (
            <EmptyState
              icon={<History className="h-5 w-5" strokeWidth={1.75} />}
              title={historyFilter.trim() ? 'Sin coincidencias en el historial' : 'Historial sin registros'}
              description={
                historyFilter.trim()
                  ? 'Prueba con otro término de búsqueda.'
                  : 'Las tareas completadas por HydroCompress aparecerán en esta lista.'
              }
              actionLabel={historyFilter.trim() ? 'Limpiar búsqueda' : 'Recargar'}
              onAction={historyFilter.trim() ? () => setHistoryFilter('') : loadHistory}
            />
          ) : (
            <div className="divide-y divide-[var(--tg-border)] overflow-hidden rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)]">
              {filteredHistory.map((h) => (
                <div key={`${h.item_key}-${h.created_at}`} className="p-4 transition-colors hover:bg-[var(--tg-surface-2)]/35">
                  <p className="text-sm font-medium text-[var(--tg-text)] break-words">
                    {h.title || h.item_key}
                  </p>
                  <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-[var(--tg-hint)] tabular-nums">
                    <span>{actionKindLabel(h.action_kind)}</span>
                    {h.category && (
                      <>
                        <span aria-hidden="true">·</span>
                        <span>{h.category}</span>
                      </>
                    )}
                    {h.file_size > 0 && (
                      <>
                        <span aria-hidden="true">·</span>
                        <span>{formatBytes(h.file_size)}</span>
                      </>
                    )}
                    {h.source_site && (
                      <>
                        <span aria-hidden="true">·</span>
                        <span>{h.source_site}</span>
                      </>
                    )}
                    <span aria-hidden="true">·</span>
                    <span>{formatDateTime(h.created_at)}</span>
                  </p>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {confirmState && (
        <ConfirmDialog
          title={
            confirmState.kind === 'single'
              ? 'Cancelar tarea'
              : confirmState.kind === 'mine'
              ? 'Cancelar todas tus tareas'
              : 'Cancelar toda la cola global'
          }
          description={
            confirmState.kind === 'single'
              ? `¿Seguro que deseas detener "${confirmState.job.filename || confirmState.job.job_id}"?`
              : confirmState.kind === 'mine'
              ? `Se detendrán tus ${myVisible} tarea(s) activas o en espera.`
              : `Esta acción detendrá las ${totalVisible} tarea(s) activas y pendientes de todos los usuarios.`
          }
          confirmLabel="Sí, cancelar"
          danger
          busy={busyKey !== null}
          onConfirm={executeConfirm}
          onCancel={() => setConfirmState(null)}
        />
      )}
    </div>
  );
}
