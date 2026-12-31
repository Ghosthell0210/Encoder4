import type { ReactNode } from 'react';
import {
  Activity,
  ArrowRight,
  Cpu,
  FolderOpen,
  HardDrive,
  MemoryStick,
  RefreshCw,
  Server,
  Shield,
  TrendingDown,
} from 'lucide-react';
import { formatBytes, formatDateTime, formatDuration } from '../format';
import { hapticSelect } from '../telegram';
import type { LiveConnectionState, MiniAppTab, OverviewResponse } from '../types';
import { EmptyState, ErrorBanner, LoadingRows } from '../components/StateViews';

interface PanelScreenProps {
  overview: OverviewResponse | null;
  loading: boolean;
  error: string | null;
  isOwner: boolean;
  liveState: LiveConnectionState;
  onRetry: () => void;
  onNavigateTab?: (tab: MiniAppTab) => void;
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
  detail,
  pct,
  icon,
}: {
  label: string;
  value: string;
  sub?: string;
  detail?: string;
  pct?: number | null;
  icon: ReactNode;
}) {
  const clamped =
    pct !== undefined && pct !== null && Number.isFinite(pct) ? Math.max(0, Math.min(100, pct)) : null;

  const barColor =
    clamped === null
      ? 'bg-[var(--tg-accent)]'
      : clamped >= 90
      ? 'bg-rose-400'
      : clamped >= 75
      ? 'bg-amber-400'
      : 'bg-[var(--tg-accent)]';

  const pctColor =
    clamped === null
      ? 'text-[var(--tg-hint)]'
      : clamped >= 90
      ? 'text-rose-300'
      : clamped >= 75
      ? 'text-amber-300'
      : 'text-[var(--tg-accent)]';

  return (
    <div className="flex flex-col justify-between rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4 transition-colors hover:border-[var(--tg-border-strong,var(--tg-border))]">
      <div>
        <div className="flex items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2 text-[var(--tg-hint)]">
            <span className="shrink-0 opacity-90">{icon}</span>
            <p className="truncate text-xs font-medium">{label}</p>
          </div>
          {clamped !== null && (
            <span className={`shrink-0 text-[11px] font-semibold tabular-nums ${pctColor}`}>
              {Math.round(clamped)}%
            </span>
          )}
        </div>
        <p className="mt-2.5 text-xl font-semibold tracking-tight text-[var(--tg-text)] tabular-nums truncate">
          {value}
        </p>
        {sub && <p className="mt-1 text-xs text-[var(--tg-hint)] tabular-nums truncate">{sub}</p>}
        {detail && <p className="mt-0.5 text-[11px] text-[var(--tg-hint)]/80 truncate">{detail}</p>}
      </div>
      {clamped !== null && (
        <div
          className="mt-3.5 h-1.5 w-full overflow-hidden rounded-full bg-[var(--tg-surface-2)]"
          role="progressbar"
          aria-valuenow={Math.round(clamped)}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-label={label}
        >
          <div
            className={`h-full rounded-full transition-[width] duration-300 ease-out ${barColor}`}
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
  onNavigateTab,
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
  const containerRamLimit =
    res && res.container_ram_limit_bytes !== null && res.container_ram_limit_bytes > 0
      ? res.container_ram_limit_bytes
      : null;
  const containerRamPct =
    res && res.container_ram_bytes !== null && containerRamLimit !== null
      ? Math.round((res.container_ram_bytes / containerRamLimit) * 100)
      : null;
  const botRamBytes = res && res.bot_ram_available && res.bot_ram_bytes !== null ? res.bot_ram_bytes : null;
  const botRamPct =
    botRamBytes !== null && containerRamLimit !== null
      ? Math.round((botRamBytes / containerRamLimit) * 100)
      : null;
  const botDiskLimit =
    res && res.bot_disk_limit_bytes !== null && res.bot_disk_limit_bytes > 0 ? res.bot_disk_limit_bytes : null;
  const botDiskPct =
    res && res.bot_disk_used_bytes !== null && botDiskLimit !== null
      ? Math.round((res.bot_disk_used_bytes / botDiskLimit) * 100)
      : null;

  const isServiceOk = overview.status === 'ok';
  const savedPct =
    overview.stats.total_input_bytes > 0 && overview.stats.total_saved_bytes > 0
      ? Math.min(100, Math.round((overview.stats.total_saved_bytes / overview.stats.total_input_bytes) * 100))
      : null;

  const containerRamDetail =
    res && res.container_ram_bytes === null && res.container_ram_source
      ? `Origen: ${res.container_ram_source}`
      : undefined;

  const botDiskDetail = (() => {
    if (!res) return undefined;
    const parts: string[] = [];
    if (res.bot_disk_cached && typeof res.bot_disk_age_sec === 'number' && res.bot_disk_age_sec >= 0) {
      parts.push(`Caché ${Math.round(res.bot_disk_age_sec)}s`);
    }
    if (res.bot_disk_error) {
      parts.push(res.bot_disk_error);
    }
    return parts.length > 0 ? parts.join(' · ') : undefined;
  })();

  const goTab = (tab: MiniAppTab) => {
    if (!onNavigateTab) return;
    hapticSelect();
    onNavigateTab(tab);
  };

  return (
    <div className="space-y-4">
      {error && <ErrorBanner message={error} onRetry={onRetry} />}

      {/* Resumen principal y accesos rápidos */}
      <section className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-5">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <span
                aria-hidden="true"
                className={`h-2 w-2 shrink-0 rounded-full ${isServiceOk ? 'bg-emerald-400' : 'bg-amber-400'}`}
              />
              <h2 className="text-base font-semibold tracking-tight text-[var(--tg-text)]">
                {isServiceOk ? 'Bot operativo' : 'Estado del servicio'}
              </h2>
            </div>
            <p className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-[var(--tg-hint)] tabular-nums">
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
            className="flex min-h-[44px] min-w-[44px] shrink-0 items-center justify-center rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface-2)] text-[var(--tg-text)] transition-colors hover:bg-[var(--tg-surface-3,var(--tg-surface-2))] active:opacity-75 cursor-pointer"
          >
            <RefreshCw className="h-4 w-4" />
          </button>
        </div>

        <div className="mt-4 grid grid-cols-3 divide-x divide-[var(--tg-border)] rounded-xl border border-[var(--tg-border)] bg-[var(--tg-bg)]/55 py-3">
          <div className="px-3 text-center sm:text-left sm:px-4">
            <p className="text-[11px] font-medium text-[var(--tg-hint)]">Activas</p>
            <p className="mt-0.5 text-xl font-semibold text-[var(--tg-text)] tabular-nums">
              {overview.queue.active}
            </p>
          </div>
          <div className="px-3 text-center sm:text-left sm:px-4">
            <p className="text-[11px] font-medium text-[var(--tg-hint)]">En cola</p>
            <p className="mt-0.5 text-xl font-semibold text-[var(--tg-text)] tabular-nums">
              {overview.queue.pending}
            </p>
          </div>
          <div className="px-3 text-center sm:text-left sm:px-4">
            <p className="text-[11px] font-medium text-[var(--tg-hint)]">Concurrencia</p>
            <p className="mt-0.5 text-xl font-semibold text-[var(--tg-text)] tabular-nums">
              {overview.queue.concurrency}
            </p>
          </div>
        </div>

        {onNavigateTab && (
          <div className="mt-4 flex flex-wrap gap-2">
            <button
              type="button"
              onClick={() => goTab('operations')}
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface-2)] px-3.5 text-xs font-medium text-[var(--tg-text)] transition-colors hover:border-[var(--tg-accent)]/45 hover:text-[var(--tg-accent)] cursor-pointer"
            >
              <Activity className="h-3.5 w-3.5" />
              <span>Operaciones</span>
            </button>
            <button
              type="button"
              onClick={() => goTab('files')}
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface-2)] px-3.5 text-xs font-medium text-[var(--tg-text)] transition-colors hover:border-[var(--tg-accent)]/45 hover:text-[var(--tg-accent)] cursor-pointer"
            >
              <FolderOpen className="h-3.5 w-3.5" />
              <span>Archivos (/ls)</span>
            </button>
            {isOwner && (
              <button
                type="button"
                onClick={() => goTab('admin')}
                className="inline-flex min-h-[40px] items-center gap-1.5 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface-2)] px-3.5 text-xs font-medium text-[var(--tg-text)] transition-colors hover:border-[var(--tg-accent)]/45 hover:text-[var(--tg-accent)] cursor-pointer"
              >
                <Shield className="h-3.5 w-3.5" />
                <span>Administración</span>
              </button>
            )}
          </div>
        )}
      </section>

      {/* Recursos del bot y contenedor (solo owner recibe overview.resources) */}
      {isOwner && (
        <section aria-label="Recursos del bot y contenedor" className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <MetricCard
            label="RAM del contenedor"
            icon={<Server className="h-3.5 w-3.5" />}
            value={res && res.container_ram_bytes !== null ? formatBytes(res.container_ram_bytes) : 'No disponible'}
            sub={
              res
                ? containerRamLimit !== null
                  ? `de ${formatBytes(containerRamLimit)}`
                  : 'Sin límite de contenedor detectado'
                : 'Sin lectura'
            }
            detail={containerRamDetail}
            pct={containerRamPct}
          />
          <MetricCard
            label="RAM del bot (procesos)"
            icon={<MemoryStick className="h-3.5 w-3.5" />}
            value={botRamBytes !== null ? formatBytes(botRamBytes) : 'No disponible'}
            sub={
              botRamPct !== null
                ? `${botRamPct}% del límite asignado`
                : botRamBytes !== null
                  ? 'Árbol de procesos activo'
                  : 'Sin lectura de procesos'
            }
            pct={botRamPct}
          />
          <MetricCard
            label="Almacenamiento del bot"
            icon={<HardDrive className="h-3.5 w-3.5" />}
            value={res && res.bot_disk_used_bytes !== null ? formatBytes(res.bot_disk_used_bytes) : 'No disponible'}
            sub={
              res
                ? res.bot_disk_error && res.bot_disk_used_bytes === null
                  ? 'Error al leer directorios'
                  : botDiskLimit !== null
                    ? `de ${formatBytes(botDiskLimit)}${res.bot_disk_error ? ' · lectura parcial' : ''}`
                    : res.bot_disk_error
                      ? 'Lectura parcial · sin cuota'
                      : 'Cuota individual no expuesta'
                : 'Sin lectura'
            }
            detail={botDiskDetail}
            pct={botDiskPct}
          />
          <MetricCard
            label="Ejecución del bot"
            icon={<Cpu className="h-3.5 w-3.5" />}
            value={res ? `${res.active_threads} hilos` : 'No disponible'}
            sub="Hilos de trabajos activos"
            detail={overview.user_session ? `Sesión: ${overview.user_session}` : 'Sesión no disponible'}
          />
        </section>
      )}

      {/* Actividad y almacenamiento /ls */}
      <section className="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div className="flex flex-col justify-between rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-5">
          <div>
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <FolderOpen className="h-4 w-4 text-[var(--tg-accent)]" />
                <h3 className="text-sm font-semibold text-[var(--tg-text)]">Espacio de archivos (/ls)</h3>
              </div>
              {onNavigateTab && (
                <button
                  type="button"
                  onClick={() => goTab('files')}
                  className="inline-flex min-h-[32px] items-center gap-1 text-xs font-medium text-[var(--tg-accent)] hover:underline cursor-pointer"
                >
                  <span>Abrir</span>
                  <ArrowRight className="h-3.5 w-3.5" />
                </button>
              )}
            </div>
            <div className="mt-3 flex items-baseline justify-between gap-2">
              <span className="text-2xl font-semibold tracking-tight text-[var(--tg-text)] tabular-nums">
                {formatBytes(overview.workspace.used_bytes)}
              </span>
              <span className="text-xs text-[var(--tg-hint)] tabular-nums">
                {overview.workspace.file_count} archivo{overview.workspace.file_count === 1 ? '' : 's'}
              </span>
            </div>
          </div>
          {isOwner && overview.queue.threads_per_job > 0 && (
            <p className="mt-3 border-t border-[var(--tg-border)] pt-3 text-xs text-[var(--tg-hint)] tabular-nums">
              {overview.queue.threads_per_job} hilos/trabajo · Cola global: {overview.queue.total_active} activas / {overview.queue.total_pending} en espera
            </p>
          )}
        </div>

        <div className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-5">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <TrendingDown className="h-4 w-4 text-emerald-400" />
              <h3 className="text-sm font-semibold text-[var(--tg-text)]">Actividad acumulada</h3>
            </div>
            {savedPct !== null && (
              <span className="text-xs font-semibold text-emerald-300 tabular-nums">
                −{savedPct}% tamaño
              </span>
            )}
          </div>
          <div className="mt-3 grid grid-cols-2 gap-x-4 gap-y-3 text-xs">
            <div>
              <p className="text-[var(--tg-hint)]">Trabajos completados</p>
              <p className="mt-0.5 text-lg font-semibold text-[var(--tg-text)] tabular-nums">
                {overview.stats.total_jobs}
              </p>
            </div>
            <div>
              <p className="text-[var(--tg-hint)]">Entregas por enlace</p>
              <p className="mt-0.5 text-lg font-semibold text-[var(--tg-text)] tabular-nums">
                {overview.stats.total_link_deliveries}
              </p>
            </div>
            <div className="border-t border-[var(--tg-border)] pt-2.5">
              <p className="text-[var(--tg-hint)]">Entrada procesada</p>
              <p className="mt-0.5 text-sm font-semibold text-[var(--tg-text)] tabular-nums">
                {formatBytes(overview.stats.total_input_bytes)}
              </p>
            </div>
            <div className="border-t border-[var(--tg-border)] pt-2.5">
              <p className="text-[var(--tg-hint)]">Espacio ahorrado</p>
              <p className="mt-0.5 text-sm font-semibold text-emerald-300 tabular-nums">
                {formatBytes(overview.stats.total_saved_bytes)}
              </p>
            </div>
          </div>
        </div>
      </section>
    </div>
  );
}
