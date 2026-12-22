import { RefreshCw } from 'lucide-react';
import { formatBytes, formatDateTime, formatDuration } from '../format';
import type { LiveConnectionState, OverviewResponse } from '../types';
import { EmptyState, ErrorBanner, LoadingRows } from '../components/StateViews';

interface PanelScreenProps {
  overview: OverviewResponse | null;
  loading: boolean;
  error: string | null;
  isOwner: boolean;
  liveState: LiveConnectionState;
  onRetry: () => void;
}

const LIVE_LABELS: Record<LiveConnectionState, string> = {
  live: 'Sincronización en vivo',
  polling: 'Actualización periódica',
  connecting: 'Conectando',
  reconnecting: 'Reconectando',
  paused: 'En pausa',
  error: 'Sin conexión en vivo',
};

function MetricCard({
  label,
  value,
  sub,
  pct,
}: {
  label: string;
  value: string;
  sub?: string;
  pct?: number | null;
}) {
  const clamped = pct !== undefined && pct !== null && Number.isFinite(pct) ? Math.max(0, Math.min(100, pct)) : null;
  return (
    <div className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4">
      <p className="text-xs font-medium text-[var(--tg-hint)]">{label}</p>
      <p className="mt-1.5 text-xl font-semibold tracking-tight text-[var(--tg-text)] tabular-nums truncate">
        {value}
      </p>
      {sub && <p className="mt-1 text-xs text-[var(--tg-hint)] tabular-nums truncate">{sub}</p>}
      {clamped !== null && (
        <div className="mt-3 h-1.5 w-full overflow-hidden rounded-full bg-[var(--tg-surface-2)]">
          <div
            className="h-full rounded-full bg-[var(--tg-accent)] transition-opacity duration-200"
            style={{ width: `${clamped}%` }}
          />
        </div>
      )}
    </div>
  );
}

export function PanelScreen({
  overview,
  loading,
  error,
  isOwner,
  liveState,
  onRetry,
}: PanelScreenProps) {
  if (loading && !overview) {
    return <LoadingRows count={4} />;
  }

  if (error && !overview) {
    return <ErrorBanner message={error} onRetry={onRetry} />;
  }

  if (!overview) {
    return (
      <EmptyState
        title="Sin datos del servidor"
        description="Aún no se recibió información del estado de HydroCompress."
        actionLabel="Actualizar"
        onAction={onRetry}
      />
    );
  }

  const res = overview.resources ?? null;
  const ramPct =
    res && res.ram_total_bytes > 0 ? Math.round((res.ram_used_bytes / res.ram_total_bytes) * 100) : null;
  const diskUsed =
    res && res.disk_total_bytes > 0 ? Math.max(0, res.disk_total_bytes - res.disk_free_bytes) : null;
  const diskPct =
    res && res.disk_total_bytes > 0 && diskUsed !== null
      ? Math.round((diskUsed / res.disk_total_bytes) * 100)
      : null;

  return (
    <div className="space-y-4">
      {error && <ErrorBanner message={error} onRetry={onRetry} />}

      {/* Resumen principal */}
      <section className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-5">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <h2 className="text-base font-semibold text-[var(--tg-text)]">
              {overview.status === 'ok' ? 'Bot operativo' : 'Estado del servicio'}
            </h2>
            <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-[var(--tg-hint)] tabular-nums">
              <span>Activo {formatDuration(overview.uptime_sec)}</span>
              <span aria-hidden="true">·</span>
              <span>{LIVE_LABELS[liveState]}</span>
              <span aria-hidden="true">·</span>
              <span>{formatDateTime(overview.server_time)}</span>
            </p>
          </div>
          <button
            type="button"
            onClick={onRetry}
            aria-label="Actualizar panel"
            className="flex min-h-[44px] min-w-[44px] shrink-0 items-center justify-center rounded-xl bg-[var(--tg-surface-2)] text-[var(--tg-text)] transition-opacity active:opacity-75 cursor-pointer"
          >
            <RefreshCw className="h-4 w-4" />
          </button>
        </div>

        <div className="mt-4 grid grid-cols-3 gap-3 border-t border-[var(--tg-border)] pt-4">
          <div>
            <p className="text-xs text-[var(--tg-hint)]">Activas</p>
            <p className="mt-0.5 text-lg font-semibold text-[var(--tg-text)] tabular-nums">
              {overview.queue.active}
            </p>
          </div>
          <div>
            <p className="text-xs text-[var(--tg-hint)]">En cola</p>
            <p className="mt-0.5 text-lg font-semibold text-[var(--tg-text)] tabular-nums">
              {overview.queue.pending}
            </p>
          </div>
          <div>
            <p className="text-xs text-[var(--tg-hint)]">Concurrencia</p>
            <p className="mt-0.5 text-lg font-semibold text-[var(--tg-text)] tabular-nums">
              {overview.queue.concurrency}
            </p>
          </div>
        </div>
      </section>

      {/* Recursos del servidor (solo owner recibe overview.resources) */}
      {isOwner && (
        <section aria-label="Recursos del servidor" className="grid grid-cols-2 gap-3 lg:grid-cols-4">
          <MetricCard
            label="CPU del servidor"
            value={res ? `${res.cpu_pct.toFixed(1)}%` : 'No disponible'}
            sub={res ? `${res.active_threads} hilos activos` : 'Sin lectura'}
            pct={res ? res.cpu_pct : null}
          />
          <MetricCard
            label="Memoria RAM"
            value={res ? formatBytes(res.ram_used_bytes) : 'No disponible'}
            sub={res ? `de ${formatBytes(res.ram_total_bytes)}` : 'Sin lectura'}
            pct={ramPct}
          />
          <MetricCard
            label="Almacenamiento libre"
            value={res ? formatBytes(res.disk_free_bytes) : 'No disponible'}
            sub={res ? `de ${formatBytes(res.disk_total_bytes)}` : 'Sin lectura'}
            pct={diskPct}
          />
          <MetricCard
            label="RAM del bot"
            value={res ? formatBytes(res.bot_ram_bytes) : 'No disponible'}
            sub={overview.user_session ? `Sesión: ${overview.user_session}` : 'Sesión no disponible'}
          />
        </section>
      )}

      {/* Actividad y almacenamiento /ls */}
      <section className="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4">
          <h3 className="text-sm font-semibold text-[var(--tg-text)]">Espacio de archivos (/ls)</h3>
          <div className="mt-3 flex items-baseline justify-between gap-2">
            <span className="text-xl font-semibold text-[var(--tg-text)] tabular-nums">
              {formatBytes(overview.workspace.used_bytes)}
            </span>
            <span className="text-xs text-[var(--tg-hint)] tabular-nums">
              {overview.workspace.file_count} archivos
            </span>
          </div>
          {isOwner && overview.queue.threads_per_job > 0 && (
            <p className="mt-2 text-xs text-[var(--tg-hint)] tabular-nums">
              Hilos por trabajo: {overview.queue.threads_per_job} · Total cola global: {overview.queue.total_active} activas / {overview.queue.total_pending} en espera
            </p>
          )}
        </div>

        <div className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4">
          <h3 className="text-sm font-semibold text-[var(--tg-text)]">Actividad acumulada</h3>
          <div className="mt-3 grid grid-cols-2 gap-3 text-xs">
            <div>
              <p className="text-[var(--tg-hint)]">Trabajos completados</p>
              <p className="mt-0.5 text-base font-semibold text-[var(--tg-text)] tabular-nums">
                {overview.stats.total_jobs}
              </p>
            </div>
            <div>
              <p className="text-[var(--tg-hint)]">Entregas por enlace</p>
              <p className="mt-0.5 text-base font-semibold text-[var(--tg-text)] tabular-nums">
                {overview.stats.total_link_deliveries}
              </p>
            </div>
            <div>
              <p className="text-[var(--tg-hint)]">Entrada procesada</p>
              <p className="mt-0.5 font-medium text-[var(--tg-text)] tabular-nums">
                {formatBytes(overview.stats.total_input_bytes)}
              </p>
            </div>
            <div>
              <p className="text-[var(--tg-hint)]">Espacio ahorrado</p>
              <p className="mt-0.5 font-medium text-[var(--tg-text)] tabular-nums">
                {formatBytes(overview.stats.total_saved_bytes)}
              </p>
            </div>
          </div>
        </div>
      </section>
    </div>
  );
}
