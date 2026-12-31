import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  Archive,
  CheckCircle2,
  Copy,
  Download,
  FileText,
  HardDriveDownload,
  Pencil,
  Power,
  RefreshCw,
  Search,
  Server,
  ShieldCheck,
  SlidersHorizontal,
  UserMinus,
  UserPlus,
  Users,
  X,
  XCircle,
} from 'lucide-react';
import { ApiError, miniAppApi } from '../api';
import { formatBytes, formatDateTime } from '../format';
import { hapticImpact, hapticSelect } from '../telegram';
import type {
  AdminAuditResponse,
  AdminIncidentsResponse,
  AdminLogsResponse,
  AdminSettingsResponse,
  AdminUsersResponse,
  BackupItem,
  EditableSettingMeta,
  SystemStatusResponse,
} from '../types';
import { ActionNotice, ConfirmDialog, ModalSheet } from '../components/ConfirmDialog';
import { EmptyState, ErrorBanner, LoadingRows } from '../components/StateViews';

type AdminSubTab = 'logs' | 'incidents' | 'audit' | 'settings' | 'users' | 'backups' | 'system';

interface AdminScreenProps {
  onForbidden: (err: ApiError) => void;
  onAuthError: (err: ApiError) => void;
}

const SUB_TABS: Array<{ id: AdminSubTab; label: string; icon: typeof FileText }> = [
  { id: 'logs', label: 'Registros', icon: FileText },
  { id: 'incidents', label: 'Incidentes', icon: AlertTriangle },
  { id: 'audit', label: 'Auditoría', icon: ShieldCheck },
  { id: 'settings', label: 'Ajustes', icon: SlidersHorizontal },
  { id: 'users', label: 'Usuarios', icon: Users },
  { id: 'backups', label: 'Respaldos', icon: Archive },
  { id: 'system', label: 'Sistema', icon: Server },
];

const LOG_LINE_OPTIONS = [60, 120, 200] as const;

function systemStateLabel(state: string | undefined): { label: string; color: string } {
  const s = (state || 'idle').toLowerCase();
  if (s === 'idle') return { label: 'En espera', color: 'text-[var(--tg-hint)]' };
  if (s === 'updating') return { label: 'Actualizando', color: 'text-[var(--tg-accent)]' };
  if (s === 'validating') return { label: 'Validando', color: 'text-amber-300' };
  if (s === 'restarting') return { label: 'Reiniciando', color: 'text-amber-300' };
  if (s === 'ok' || s === 'up_to_date' || s === 'updated') {
    return { label: s === 'up_to_date' ? 'Al día' : 'Completado', color: 'text-emerald-300' };
  }
  if (s === 'error' || s === 'failed') return { label: 'Error', color: 'text-rose-300' };
  return { label: state || 'Desconocido', color: 'text-[var(--tg-accent)]' };
}

function logLineClass(line: string): string {
  const upper = line.toUpperCase();
  if (
    upper.includes('ERROR') ||
    upper.includes('CRITICAL') ||
    upper.includes('TRACEBACK') ||
    upper.includes('EXCEPTION')
  ) {
    return 'text-rose-300';
  }
  if (upper.includes('WARNING') || upper.includes('WARN')) {
    return 'text-amber-300';
  }
  if (upper.includes('INFO')) {
    return 'text-slate-200';
  }
  return 'text-[var(--tg-hint)]';
}

export function AdminScreen({ onForbidden, onAuthError }: AdminScreenProps) {
  const [subTab, setSubTab] = useState<AdminSubTab>('logs');

  const [logFile, setLogFile] = useState<'bot' | 'incidents'>('bot');
  const [logLines, setLogLines] = useState<(typeof LOG_LINE_OPTIONS)[number]>(120);
  const [errorsOnly, setErrorsOnly] = useState(false);
  const [logs, setLogs] = useState<AdminLogsResponse | null>(null);

  const [incidents, setIncidents] = useState<AdminIncidentsResponse | null>(null);
  const [audit, setAudit] = useState<AdminAuditResponse | null>(null);
  const [settings, setSettings] = useState<AdminSettingsResponse | null>(null);
  const [settingsSchema, setSettingsSchema] = useState<EditableSettingMeta[]>([]);
  const [users, setUsers] = useState<AdminUsersResponse | null>(null);
  const [backups, setBackups] = useState<BackupItem[]>([]);
  const [systemStatus, setSystemStatus] = useState<SystemStatusResponse | null>(null);

  const [filterText, setFilterText] = useState('');
  const [incidentSeverityFilter, setIncidentSeverityFilter] = useState<'all' | 'error' | 'warn'>('all');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ kind: 'ok' | 'error'; message: string } | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [refreshTick, setRefreshTick] = useState(0);

  // Edición de ajuste
  const [editingSetting, setEditingSetting] = useState<EditableSettingMeta | null>(null);
  const [editValue, setEditValue] = useState('');

  // Usuarios
  const [newUserId, setNewUserId] = useState('');
  const [newUsername, setNewUsername] = useState('');

  // Actualización del sistema
  const [updateNote, setUpdateNote] = useState('');

  // Confirmación global
  const [confirmState, setConfirmState] = useState<
    | { kind: 'save_setting'; key: string; value: string; label: string }
    | { kind: 'remove_user'; userId: number; label: string }
    | { kind: 'create_backup' }
    | { kind: 'update_bot'; note: string }
    | { kind: 'restart_bot' }
    | null
  >(null);

  const handleApiError = useCallback(
    (err: unknown) => {
      if (err instanceof ApiError) {
        if (err.isForbidden) {
          if (err.code === 'forbidden_setting_key' || err.code === 'cannot_remove_owner') {
            setNotice({ kind: 'error', message: err.message });
            return;
          }
          onForbidden(err);
          return;
        }
        if (err.isUnauthorized) {
          onAuthError(err);
          return;
        }
      }
      setError(err instanceof Error ? err.message : 'No se pudo obtener la información administrativa.');
    },
    [onForbidden, onAuthError]
  );

  useEffect(() => {
    const ctrl = new AbortController();
    const run = async () => {
      setLoading(true);
      setError(null);
      try {
        if (subTab === 'logs') {
          const res = await miniAppApi.getAdminLogs(
            { file: logFile, lines: logLines, errors_only: errorsOnly },
            ctrl.signal
          );
          if (!ctrl.signal.aborted) setLogs(res);
        } else if (subTab === 'incidents') {
          const res = await miniAppApi.getAdminIncidents(25, ctrl.signal);
          if (!ctrl.signal.aborted) setIncidents(res);
        } else if (subTab === 'audit') {
          const res = await miniAppApi.getAdminAudit(ctrl.signal);
          if (!ctrl.signal.aborted) setAudit(res);
        } else if (subTab === 'settings') {
          const [res, sch] = await Promise.all([
            miniAppApi.getAdminSettings(ctrl.signal),
            miniAppApi.getAdminSettingsSchema(),
          ]);
          if (!ctrl.signal.aborted) {
            setSettings(res);
            setSettingsSchema(sch.editable);
          }
        } else if (subTab === 'users') {
          const res = await miniAppApi.getAdminUsers(ctrl.signal);
          if (!ctrl.signal.aborted) setUsers(res);
        } else if (subTab === 'backups') {
          const res = await miniAppApi.getAdminBackups();
          if (!ctrl.signal.aborted) setBackups(res.backups);
        } else if (subTab === 'system') {
          const res = await miniAppApi.getSystemStatus();
          if (!ctrl.signal.aborted) setSystemStatus(res);
        }
      } catch (err) {
        if (ctrl.signal.aborted || (err instanceof DOMException && err.name === 'AbortError')) return;
        handleApiError(err);
      } finally {
        if (!ctrl.signal.aborted) setLoading(false);
      }
    };
    run();
    return () => ctrl.abort();
  }, [subTab, logFile, logLines, errorsOnly, refreshTick, handleApiError]);

  // Refresco automático de estado mientras hay actualización o reinicio en curso
  const systemBusy =
    systemStatus?.state === 'updating' ||
    systemStatus?.state === 'validating' ||
    systemStatus?.state === 'restarting';
  useEffect(() => {
    if (subTab !== 'system' || !systemBusy) return;
    const id = window.setInterval(async () => {
      try {
        const res = await miniAppApi.getSystemStatus();
        setSystemStatus(res);
      } catch {
        // Durante un reinicio real la conexión puede caer brevemente.
      }
    }, 2000);
    return () => window.clearInterval(id);
  }, [subTab, systemBusy]);

  const executeConfirm = async () => {
    if (!confirmState) return;
    setBusyKey(confirmState.kind);
    setNotice(null);
    try {
      if (confirmState.kind === 'save_setting') {
        await miniAppApi.updateAdminSetting(confirmState.key, confirmState.value);
        setEditingSetting(null);
        setNotice({ kind: 'ok', message: `Ajuste "${confirmState.key}" guardado.` });
        setRefreshTick((t) => t + 1);
      } else if (confirmState.kind === 'remove_user') {
        await miniAppApi.removeAdminUser(confirmState.userId);
        setNotice({ kind: 'ok', message: `Autorización revocada para ${confirmState.label}.` });
        setRefreshTick((t) => t + 1);
      } else if (confirmState.kind === 'create_backup') {
        const res = await miniAppApi.createAdminBackup();
        setNotice({
          kind: 'ok',
          message: `Copia segura creada: ${res.name} (${res.summary.omitted_sensitive_keys_count} claves sensibles omitidas).`,
        });
        setRefreshTick((t) => t + 1);
      } else if (confirmState.kind === 'update_bot') {
        const res = await miniAppApi.triggerSystemUpdate(confirmState.note);
        setSystemStatus(res);
        setUpdateNote('');
        setNotice({ kind: 'ok', message: res.message });
      } else if (confirmState.kind === 'restart_bot') {
        const res = await miniAppApi.triggerSystemRestart();
        setSystemStatus(res);
        setNotice({ kind: 'ok', message: res.message });
      }
      hapticImpact('medium');
    } catch (err) {
      if (err instanceof ApiError && (err.isUnauthorized || err.isForbidden)) {
        if (err.code === 'forbidden_setting_key' || err.code === 'cannot_remove_owner') {
          setNotice({ kind: 'error', message: err.message });
          setConfirmState(null);
          return;
        }
        handleApiError(err);
        return;
      }
      setNotice({ kind: 'error', message: err instanceof Error ? err.message : 'La acción falló.' });
    } finally {
      setBusyKey(null);
      setConfirmState(null);
    }
  };

  const handleAddUser = async (e: React.FormEvent) => {
    e.preventDefault();
    const uid = Number(newUserId.trim());
    if (!Number.isInteger(uid) || uid <= 0) {
      setNotice({ kind: 'error', message: 'Introduce un ID numérico válido de Telegram.' });
      return;
    }
    setBusyKey('add_user');
    setNotice(null);
    try {
      await miniAppApi.addAdminUser(uid, newUsername.trim());
      setNewUserId('');
      setNewUsername('');
      setNotice({ kind: 'ok', message: `Usuario ${uid} autorizado.` });
      setRefreshTick((t) => t + 1);
    } catch (err) {
      handleApiError(err);
    } finally {
      setBusyKey(null);
    }
  };

  const handleDownloadBackup = async (backup: BackupItem) => {
    setBusyKey(`dl:${backup.name}`);
    try {
      const blob = await miniAppApi.fetchBlob(backup.download_url);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = backup.name;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      setNotice({ kind: 'ok', message: `Descarga iniciada: ${backup.name}` });
    } catch (err) {
      setNotice({ kind: 'error', message: err instanceof Error ? err.message : 'No se pudo descargar.' });
    } finally {
      setBusyKey(null);
    }
  };

  const copyText = async (text: string, label: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setNotice({ kind: 'ok', message: `${label} copiado al portapapeles.` });
    } catch {
      setNotice({ kind: 'error', message: 'No se pudo copiar automáticamente.' });
    }
  };

  const needle = filterText.trim().toLowerCase();

  const filteredLogLines = useMemo(() => {
    const raw = logs?.content ?? '';
    if (!raw) return [];
    const lines = raw.split(/\r?\n/);
    if (!needle) return lines;
    return lines.filter((line) => line.toLowerCase().includes(needle));
  }, [logs, needle]);

  const filteredIncidents = useMemo(() => {
    const list = incidents?.incidents ?? [];
    return list.filter((inc) => {
      if (incidentSeverityFilter !== 'all') {
        const sev = (inc.severity || '').toLowerCase();
        if (incidentSeverityFilter === 'error' && !['error', 'critical', 'fatal'].includes(sev)) {
          return false;
        }
        if (incidentSeverityFilter === 'warn' && !['warn', 'warning'].includes(sev)) {
          return false;
        }
      }
      if (!needle) return true;
      return [inc.summary, inc.module, inc.exception_type, inc.severity, inc.source, inc.incident_id]
        .filter(Boolean)
        .some((v) => String(v).toLowerCase().includes(needle));
    });
  }, [incidents, needle, incidentSeverityFilter]);

  const auditCounts = useMemo(() => {
    const checks = audit?.checks ?? [];
    let ok = 0;
    let warn = 0;
    let fail = 0;
    for (const c of checks) {
      const st = (c.status || '').toLowerCase();
      if (st === 'ok' || st === 'pass') ok += 1;
      else if (st === 'warn' || st === 'warning') warn += 1;
      else fail += 1;
    }
    return { ok, warn, fail };
  }, [audit]);

  const filteredAuditChecks = useMemo(() => {
    const checks = audit?.checks ?? [];
    if (!needle) return checks;
    return checks.filter((c) =>
      [c.name, c.status, c.detail].filter(Boolean).some((v) => String(v).toLowerCase().includes(needle))
    );
  }, [audit, needle]);

  const filteredSettingsEntries = useMemo(() => {
    const entries = Object.entries(settings?.settings ?? {});
    if (!needle) return entries;
    return entries.filter(
      ([k, v]) => k.toLowerCase().includes(needle) || String(v).toLowerCase().includes(needle)
    );
  }, [settings, needle]);

  const filteredUsers = useMemo(() => {
    const list = users?.users ?? [];
    if (!needle) return list;
    return list.filter(
      (u) => String(u.user_id).includes(needle) || (u.username || '').toLowerCase().includes(needle)
    );
  }, [users, needle]);

  const editableMap = useMemo(() => {
    const map = new Map<string, EditableSettingMeta>();
    for (const item of settingsSchema) map.set(item.key, item);
    return map;
  }, [settingsSchema]);

  const showSearch =
    subTab === 'logs' ||
    subTab === 'incidents' ||
    subTab === 'audit' ||
    subTab === 'settings' ||
    subTab === 'users';

  return (
    <div className="space-y-3.5">
      {notice && <ActionNotice kind={notice.kind} message={notice.message} onDismiss={() => setNotice(null)} />}

      {/* Subnavegación */}
      <div className="flex items-center gap-2">
        <div className="flex flex-1 gap-1 overflow-x-auto rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-1">
          {SUB_TABS.map((tab) => {
            const active = subTab === tab.id;
            const Icon = tab.icon;
            return (
              <button
                key={tab.id}
                type="button"
                onClick={() => {
                  if (subTab !== tab.id) {
                    hapticSelect();
                    setSubTab(tab.id);
                    setError(null);
                    setFilterText('');
                  }
                }}
                className={`inline-flex min-h-[40px] shrink-0 items-center gap-1.5 rounded-lg px-3 text-xs font-medium whitespace-nowrap transition-colors cursor-pointer ${
                  active
                    ? 'bg-[var(--tg-surface-2)] text-[var(--tg-text)]'
                    : 'text-[var(--tg-hint)] hover:text-[var(--tg-text)]'
                }`}
              >
                <Icon className="h-3.5 w-3.5" />
                <span>{tab.label}</span>
              </button>
            );
          })}
        </div>
        <button
          type="button"
          onClick={() => setRefreshTick((t) => t + 1)}
          aria-label="Actualizar sección administrativa"
          className="flex min-h-[44px] min-w-[44px] shrink-0 items-center justify-center rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] text-[var(--tg-text)] transition-colors hover:bg-[var(--tg-surface-2)] active:opacity-75 cursor-pointer"
        >
          <RefreshCw className="h-4 w-4" />
        </button>
      </div>

      {showSearch && (
        <div className="relative">
          <Search className="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-[var(--tg-hint)]" />
          <input
            type="search"
            value={filterText}
            onChange={(e) => setFilterText(e.target.value)}
            placeholder={
              subTab === 'logs'
                ? 'Filtrar líneas del registro...'
                : subTab === 'incidents'
                ? 'Filtrar incidentes...'
                : subTab === 'audit'
                ? 'Filtrar comprobaciones...'
                : subTab === 'settings'
                ? 'Filtrar ajustes...'
                : 'Buscar por ID o usuario...'
            }
            aria-label="Filtrar resultados"
            className="h-11 w-full rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] pl-10 pr-11 text-sm text-[var(--tg-text)] placeholder:text-[var(--tg-hint)] focus:border-[var(--tg-accent)] focus:outline-none"
          />
          {filterText && (
            <button
              type="button"
              onClick={() => setFilterText('')}
              aria-label="Limpiar filtro"
              className="absolute right-1.5 top-1/2 flex h-9 w-9 -translate-y-1/2 items-center justify-center rounded-lg text-[var(--tg-hint)] cursor-pointer"
            >
              <X className="h-4 w-4" />
            </button>
          )}
        </div>
      )}

      {error && <ErrorBanner message={error} onRetry={() => setRefreshTick((t) => t + 1)} />}

      {/* REGISTROS */}
      {subTab === 'logs' && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex gap-1 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-0.5">
              {(
                [
                  { id: 'bot', label: 'bot.log' },
                  { id: 'incidents', label: 'incidents.log' },
                ] as const
              ).map((opt) => (
                <button
                  key={opt.id}
                  type="button"
                  onClick={() => {
                    hapticSelect();
                    setLogFile(opt.id);
                  }}
                  className={`min-h-[36px] rounded-lg px-3 font-mono text-xs cursor-pointer ${
                    logFile === opt.id ? 'bg-[var(--tg-surface-2)] text-[var(--tg-text)]' : 'text-[var(--tg-hint)]'
                  }`}
                >
                  {opt.label}
                </button>
              ))}
            </div>

            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => {
                  hapticSelect();
                  setErrorsOnly((prev) => !prev);
                }}
                aria-pressed={errorsOnly}
                className={`min-h-[36px] rounded-xl border px-3 text-xs font-medium cursor-pointer ${
                  errorsOnly
                    ? 'border-rose-400/50 bg-rose-950/40 text-rose-200'
                    : 'border-[var(--tg-border)] bg-[var(--tg-surface)] text-[var(--tg-hint)]'
                }`}
              >
                Solo errores
              </button>
              <div className="flex gap-0.5 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-0.5">
                {LOG_LINE_OPTIONS.map((n) => (
                  <button
                    key={n}
                    type="button"
                    onClick={() => {
                      hapticSelect();
                      setLogLines(n);
                    }}
                    className={`min-h-[34px] rounded-lg px-2 text-xs tabular-nums cursor-pointer ${
                      logLines === n ? 'bg-[var(--tg-surface-2)] text-[var(--tg-text)] font-medium' : 'text-[var(--tg-hint)]'
                    }`}
                  >
                    {n}
                  </button>
                ))}
              </div>
            </div>
          </div>

          {loading && !logs ? (
            <LoadingRows count={3} />
          ) : !logs || !logs.content.trim() ? (
            <EmptyState
              icon={<FileText className="h-5 w-5" strokeWidth={1.75} />}
              title="Registro vacío"
              description={errorsOnly ? 'No se encontraron líneas de error.' : 'No hay contenido disponible.'}
            />
          ) : (
            <div className="overflow-hidden rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)]">
              <div className="flex items-center justify-between gap-2 border-b border-[var(--tg-border)] px-4 py-2 text-[11px] text-[var(--tg-hint)] tabular-nums">
                <div className="flex min-w-0 items-center gap-2">
                  <span className="truncate font-mono text-[var(--tg-text)]">{logs.file}</span>
                  <span aria-hidden="true">·</span>
                  <span className="shrink-0">
                    {needle
                      ? `${filteredLogLines.length} coincidencia${filteredLogLines.length === 1 ? '' : 's'}`
                      : `Últimas ${logs.lines_requested} líneas`}
                  </span>
                </div>
                <button
                  type="button"
                  onClick={() => copyText(needle ? filteredLogLines.join('\n') : logs.content, 'Registro')}
                  className="inline-flex min-h-[30px] shrink-0 items-center gap-1 rounded-lg bg-[var(--tg-surface-2)] px-2.5 text-[11px] font-medium text-[var(--tg-text)] transition-colors hover:bg-[var(--tg-surface-3,var(--tg-surface-2))] cursor-pointer"
                >
                  <Copy className="h-3 w-3" />
                  <span>Copiar</span>
                </button>
              </div>
              {filteredLogLines.length === 0 ? (
                <p className="p-4 text-xs text-[var(--tg-hint)]">
                  Ninguna línea coincide con &ldquo;{filterText}&rdquo;.
                </p>
              ) : (
                <pre className="max-h-[58vh] overflow-auto bg-[var(--tg-bg)]/55 p-3.5 font-mono text-[11px] leading-relaxed whitespace-pre-wrap break-words">
                  {filteredLogLines.map((line, i) => (
                    <div key={i} className={logLineClass(line)}>
                      {line || ' '}
                    </div>
                  ))}
                </pre>
              )}
            </div>
          )}
        </div>
      )}

      {/* INCIDENTES */}
      {subTab === 'incidents' && (
        <div className="space-y-3">
          {(incidents?.incidents?.length ?? 0) > 0 && (
            <div className="flex gap-1.5 overflow-x-auto pb-0.5">
              {(
                [
                  { id: 'all', label: 'Todos' },
                  { id: 'error', label: 'Error / Crítico' },
                  { id: 'warn', label: 'Advertencia' },
                ] as const
              ).map((opt) => (
                <button
                  key={opt.id}
                  type="button"
                  onClick={() => {
                    hapticSelect();
                    setIncidentSeverityFilter(opt.id);
                  }}
                  className={`min-h-[36px] shrink-0 rounded-xl border px-3 text-xs font-medium whitespace-nowrap transition-colors cursor-pointer ${
                    incidentSeverityFilter === opt.id
                      ? 'border-[var(--tg-accent)] bg-[var(--tg-surface-2)] text-[var(--tg-accent)]'
                      : 'border-[var(--tg-border)] bg-[var(--tg-surface)] text-[var(--tg-hint)]'
                  }`}
                >
                  {opt.label}
                </button>
              ))}
            </div>
          )}
          {loading && !incidents ? (
            <LoadingRows count={3} />
          ) : filteredIncidents.length === 0 ? (
            <EmptyState
              icon={<AlertTriangle className="h-5 w-5" strokeWidth={1.75} />}
              title="Sin incidentes"
              description={
                needle || incidentSeverityFilter !== 'all'
                  ? 'Ningún incidente coincide con el filtro actual.'
                  : 'No hay incidentes registrados.'
              }
            />
          ) : (
            <div className="space-y-3">
              {filteredIncidents.map((inc, idx) => {
                const sev = (inc.severity || '').toLowerCase();
                const isErr = sev === 'error' || sev === 'critical' || sev === 'fatal';
                return (
                  <article
                    key={inc.incident_id ?? `${inc.created_at ?? 'inc'}-${idx}`}
                    className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <p className="text-sm font-semibold text-[var(--tg-text)] break-words">
                        {inc.summary || inc.exception_type || 'Incidente registrado'}
                      </p>
                      {inc.severity && (
                        <span
                          className={`inline-flex shrink-0 items-center gap-1 text-[11px] font-semibold ${
                            isErr ? 'text-rose-300' : 'text-amber-300'
                          }`}
                        >
                          {isErr ? <XCircle className="h-3.5 w-3.5" /> : <AlertTriangle className="h-3.5 w-3.5" />}
                          <span className="capitalize">{inc.severity}</span>
                        </span>
                      )}
                    </div>
                    <div className="mt-1 flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--tg-hint)] tabular-nums">
                      <p className="flex flex-wrap items-center gap-x-2">
                        {inc.module && <span className="font-mono">{inc.module}</span>}
                        {inc.module && <span aria-hidden="true">·</span>}
                        <span>{formatDateTime(inc.created_at)}</span>
                      </p>
                      {inc.traceback && (
                        <button
                          type="button"
                          onClick={() => copyText(inc.traceback || '', 'Traza')}
                          className="inline-flex min-h-[28px] items-center gap-1 text-[11px] font-medium text-[var(--tg-accent)] hover:underline cursor-pointer"
                        >
                          <Copy className="h-3 w-3" />
                          <span>Copiar traza</span>
                        </button>
                      )}
                    </div>
                    {inc.traceback && (
                      <pre className="mt-2.5 max-h-44 overflow-auto rounded-xl border border-[var(--tg-border)] bg-[var(--tg-bg)]/60 p-3 font-mono text-[11px] text-[var(--tg-hint)] whitespace-pre-wrap break-words">
                        {inc.traceback}
                      </pre>
                    )}
                  </article>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* AUDITORÍA */}
      {subTab === 'audit' &&
        (loading && !audit ? (
          <LoadingRows count={4} />
        ) : !audit ? (
          <EmptyState
            icon={<ShieldCheck className="h-5 w-5" strokeWidth={1.75} />}
            title="Sin resultados de auditoría"
            description="No se recibieron comprobaciones."
          />
        ) : (
          <div className="space-y-3">
            <section className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4">
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-sm font-semibold text-[var(--tg-text)]">
                  Estado general: {audit.overall}
                </h3>
                <span className="text-xs text-[var(--tg-hint)] tabular-nums">{audit.duration_ms} ms</span>
              </div>
              {audit.summary && <p className="mt-1 text-xs text-[var(--tg-hint)]">{audit.summary}</p>}
              <div className="mt-3 grid grid-cols-3 divide-x divide-[var(--tg-border)] rounded-xl border border-[var(--tg-border)] bg-[var(--tg-bg)]/50 py-2.5 text-center text-xs tabular-nums">
                <div>
                  <p className="text-[11px] text-[var(--tg-hint)]">Correctos</p>
                  <p className="mt-0.5 font-semibold text-emerald-300">{auditCounts.ok}</p>
                </div>
                <div>
                  <p className="text-[11px] text-[var(--tg-hint)]">Avisos</p>
                  <p className="mt-0.5 font-semibold text-amber-300">{auditCounts.warn}</p>
                </div>
                <div>
                  <p className="text-[11px] text-[var(--tg-hint)]">Fallos</p>
                  <p className="mt-0.5 font-semibold text-rose-300">{auditCounts.fail}</p>
                </div>
              </div>
            </section>
            <div className="divide-y divide-[var(--tg-border)] overflow-hidden rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)]">
              {filteredAuditChecks.length === 0 ? (
                <p className="p-4 text-xs text-[var(--tg-hint)]">Ninguna comprobación coincide con el filtro.</p>
              ) : (
                filteredAuditChecks.map((chk) => {
                  const st = (chk.status || '').toLowerCase();
                  const isOk = st === 'ok' || st === 'pass';
                  const isWarn = st === 'warn' || st === 'warning';
                  const statusColor = isOk
                    ? 'text-emerald-300'
                    : isWarn
                    ? 'text-amber-300'
                    : 'text-rose-300';
                  return (
                    <div key={chk.name} className="p-4">
                      <div className="flex items-center justify-between gap-2">
                        <p className="text-sm font-medium text-[var(--tg-text)]">{chk.name}</p>
                        <span className={`inline-flex shrink-0 items-center gap-1 text-xs font-semibold ${statusColor}`}>
                          {isOk ? (
                            <CheckCircle2 className="h-3.5 w-3.5" />
                          ) : isWarn ? (
                            <AlertTriangle className="h-3.5 w-3.5" />
                          ) : (
                            <XCircle className="h-3.5 w-3.5" />
                          )}
                          <span className="capitalize">{chk.status}</span>
                        </span>
                      </div>
                      <p className="mt-1 text-xs text-[var(--tg-hint)] break-words tabular-nums">
                        {chk.detail}
                        {chk.duration_ms >= 0 ? ` · ${chk.duration_ms} ms` : ''}
                      </p>
                    </div>
                  );
                })
              )}
            </div>
          </div>
        ))}

      {/* AJUSTES (solo claves seguras autorizadas) */}
      {subTab === 'settings' &&
        (loading && !settings ? (
          <LoadingRows count={4} />
        ) : !settings ? (
          <EmptyState
            icon={<SlidersHorizontal className="h-5 w-5" strokeWidth={1.75} />}
            title="Sin ajustes disponibles"
            description="El servidor no devolvió configuración."
          />
        ) : (
          <div className="space-y-3">
            <section className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4">
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-sm font-semibold text-[var(--tg-text)]">Límites y protección</h3>
                <span className="text-xs text-[var(--tg-hint)] tabular-nums">
                  {settings.omitted_sensitive_count} claves sensibles ocultas
                </span>
              </div>
              <p className="mt-1 text-xs text-[var(--tg-hint)]">
                Las claves de tokens, sesiones, cookies, contraseñas y proxies están bloqueadas y nunca se exponen aquí.
              </p>
            </section>

            <div className="divide-y divide-[var(--tg-border)] overflow-hidden rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)]">
              {filteredSettingsEntries.map(([key, value]) => {
                const meta = editableMap.get(key);
                return (
                  <div key={key} className="flex items-center justify-between gap-3 px-4 py-3.5">
                    <div className="min-w-0">
                      {meta && (
                        <p className="text-xs font-medium text-[var(--tg-text)]">{meta.label}</p>
                      )}
                      <p className="font-mono text-[11px] text-[var(--tg-hint)] break-all">{key}</p>
                      <p className="mt-0.5 font-mono text-xs text-[var(--tg-text)] break-all">{value || '—'}</p>
                    </div>
                    {meta && (
                      <button
                        type="button"
                        onClick={() => {
                          setEditingSetting(meta);
                          setEditValue(value || '');
                        }}
                        aria-label={`Editar ${key}`}
                        className="flex min-h-[42px] min-w-[42px] shrink-0 items-center justify-center rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface-2)] text-[var(--tg-accent)] transition-colors hover:border-[var(--tg-accent)]/40 cursor-pointer"
                      >
                        <Pencil className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
        ))}

      {/* USUARIOS */}
      {subTab === 'users' && (
        <div className="space-y-3">
          <form
            onSubmit={handleAddUser}
            className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4 space-y-3"
          >
            <h3 className="text-xs font-semibold text-[var(--tg-hint)]">
              Autorizar nuevo usuario
            </h3>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <input
                type="number"
                inputMode="numeric"
                value={newUserId}
                onChange={(e) => setNewUserId(e.target.value)}
                placeholder="ID numérico de Telegram"
                className="h-10 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-bg)] px-3 text-xs text-[var(--tg-text)] placeholder:text-[var(--tg-hint)] focus:border-[var(--tg-accent)] focus:outline-none"
              />
              <input
                type="text"
                value={newUsername}
                onChange={(e) => setNewUsername(e.target.value)}
                placeholder="@usuario (opcional)"
                className="h-10 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-bg)] px-3 text-xs text-[var(--tg-text)] placeholder:text-[var(--tg-hint)] focus:border-[var(--tg-accent)] focus:outline-none"
              />
            </div>
            <button
              type="submit"
              disabled={!newUserId.trim() || busyKey === 'add_user'}
              className="inline-flex min-h-[42px] w-full items-center justify-center gap-2 rounded-xl bg-[var(--tg-accent)] px-4 text-xs font-semibold text-[var(--tg-accent-text)] disabled:opacity-45 cursor-pointer"
            >
              <UserPlus className="h-4 w-4" />
              <span>{busyKey === 'add_user' ? 'Autorizando...' : 'Autorizar usuario'}</span>
            </button>
          </form>

          {loading && !users ? (
            <LoadingRows count={4} />
          ) : filteredUsers.length === 0 ? (
            <EmptyState title="Sin usuarios para mostrar" description="No hay registros coincidentes." />
          ) : (
            <div className="divide-y divide-[var(--tg-border)] overflow-hidden rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)]">
              {filteredUsers.map((u) => (
                <div key={u.user_id} className="flex items-center justify-between gap-3 p-4">
                  <div className="min-w-0">
                    <p className="text-sm font-medium text-[var(--tg-text)] truncate">
                      {u.username ? `@${u.username}` : `Usuario ${u.user_id}`}
                    </p>
                    <p className="mt-0.5 text-xs text-[var(--tg-hint)] tabular-nums">
                      ID {u.user_id} · {u.is_owner ? 'Propietario' : 'Autorizado'} · Alta {formatDateTime(u.added_at)}
                    </p>
                  </div>
                  {!u.is_owner && (
                    <button
                      type="button"
                      disabled={busyKey !== null}
                      onClick={() =>
                        setConfirmState({
                          kind: 'remove_user',
                          userId: u.user_id,
                          label: u.username ? `@${u.username}` : `ID ${u.user_id}`,
                        })
                      }
                      aria-label={`Revocar ${u.user_id}`}
                      className="flex min-h-[38px] shrink-0 items-center gap-1.5 rounded-xl border border-rose-500/35 bg-rose-950/35 px-3 text-xs font-medium text-rose-200 disabled:opacity-45 cursor-pointer"
                    >
                      <UserMinus className="h-3.5 w-3.5" />
                      <span>Revocar</span>
                    </button>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* RESPALDOS */}
      {subTab === 'backups' && (
        <div className="space-y-3">
          <section className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4 space-y-3">
            <div>
              <h3 className="text-sm font-semibold text-[var(--tg-text)]">Copias de seguridad seguras</h3>
              <p className="mt-1 text-xs text-[var(--tg-hint)]">
                Genera un archivo JSON sin tokens, sesiones, cookies ni proxies en el directorio privado del bot. Nunca sobrescribe copias previas.
              </p>
            </div>
            <button
              type="button"
              disabled={busyKey !== null}
              onClick={() => setConfirmState({ kind: 'create_backup' })}
              className="inline-flex min-h-[44px] w-full items-center justify-center gap-2 rounded-xl bg-[var(--tg-accent)] px-4 text-xs font-semibold text-[var(--tg-accent-text)] disabled:opacity-45 cursor-pointer"
            >
              <HardDriveDownload className="h-4 w-4" />
              <span>Generar copia de seguridad</span>
            </button>
          </section>

          {loading && backups.length === 0 ? (
            <LoadingRows count={3} />
          ) : backups.length === 0 ? (
            <EmptyState title="Sin copias generadas" description="Aún no hay respaldos guardados en el servidor." />
          ) : (
            <div className="divide-y divide-[var(--tg-border)] overflow-hidden rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)]">
              {backups.map((b) => (
                <div key={b.name} className="flex items-center justify-between gap-3 p-4">
                  <div className="min-w-0">
                    <p className="truncate font-mono text-xs text-[var(--tg-text)]">{b.name}</p>
                    <p className="mt-0.5 text-xs text-[var(--tg-hint)] tabular-nums">
                      {formatBytes(b.size)} · {formatDateTime(b.created_at)}
                    </p>
                  </div>
                  <button
                    type="button"
                    disabled={busyKey === `dl:${b.name}`}
                    onClick={() => handleDownloadBackup(b)}
                    className="inline-flex min-h-[38px] shrink-0 items-center gap-1.5 rounded-xl bg-[var(--tg-surface-2)] px-3 text-xs font-medium text-[var(--tg-text)] disabled:opacity-45 cursor-pointer"
                  >
                    <Download className="h-3.5 w-3.5" />
                    <span>Descargar</span>
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* SISTEMA (actualización y reinicio) */}
      {subTab === 'system' && (() => {
        const st = systemStateLabel(systemStatus?.state);
        return (
        <div className="space-y-3">
          <section className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4 space-y-2">
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-sm font-semibold text-[var(--tg-text)]">Estado del sistema</h3>
              <span className={`text-xs font-semibold ${st.color}`}>
                {st.label}
              </span>
            </div>
            <p className="text-xs text-[var(--tg-hint)]">
              {systemStatus?.message || 'Sin operaciones del sistema en curso.'}
            </p>
            {systemStatus?.detail && (
              <pre className="rounded-xl bg-[var(--tg-bg)] p-2.5 font-mono text-[11px] text-[var(--tg-hint)] whitespace-pre-wrap break-words">
                {systemStatus.detail}
              </pre>
            )}
          </section>

          <section className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4 space-y-3">
            <div>
              <h3 className="text-sm font-semibold text-[var(--tg-text)]">Actualizar desde GitHub</h3>
              <p className="mt-1 text-xs text-[var(--tg-hint)]">
                Reutiliza git_updater.py y validación pre-reinicio. Protege .env, SQLite y sesiones.
              </p>
            </div>
            <input
              type="text"
              value={updateNote}
              onChange={(e) => setUpdateNote(e.target.value)}
              placeholder="Nota opcional para el canal de avisos"
              className="h-10 w-full rounded-xl border border-[var(--tg-border)] bg-[var(--tg-bg)] px-3 text-xs text-[var(--tg-text)] placeholder:text-[var(--tg-hint)] focus:border-[var(--tg-accent)] focus:outline-none"
            />
            <button
              type="button"
              disabled={busyKey !== null || systemBusy}
              onClick={() => setConfirmState({ kind: 'update_bot', note: updateNote.trim() })}
              className="inline-flex min-h-[44px] w-full items-center justify-center gap-2 rounded-xl bg-[var(--tg-accent)] px-4 text-xs font-semibold text-[var(--tg-accent-text)] disabled:opacity-45 cursor-pointer"
            >
              <RefreshCw className="h-4 w-4" />
              <span>{systemBusy ? 'Operación en curso...' : 'Buscar y aplicar actualización'}</span>
            </button>
          </section>

          <section className="rounded-2xl border border-rose-500/30 bg-[var(--tg-surface)] p-4 space-y-3">
            <div>
              <h3 className="text-sm font-semibold text-[var(--tg-text)]">Reiniciar bot</h3>
              <p className="mt-1 text-xs text-[var(--tg-hint)]">
                Guarda copia de seguridad y solicita reinicio limpio al supervisor. La conexión se interrumpirá unos segundos.
              </p>
            </div>
            <button
              type="button"
              disabled={busyKey !== null || systemBusy || systemStatus?.can_restart === false}
              onClick={() => setConfirmState({ kind: 'restart_bot' })}
              className="inline-flex min-h-[44px] w-full items-center justify-center gap-2 rounded-xl border border-rose-500/40 bg-rose-950/40 px-4 text-xs font-semibold text-rose-200 disabled:opacity-45 cursor-pointer"
            >
              <Power className="h-4 w-4" />
              <span>Reiniciar HydroCompress</span>
            </button>
          </section>
        </div>
        );
      })()}

      {/* Modal edición de ajuste */}
      {editingSetting && (
        <ModalSheet
          title={editingSetting.label}
          subtitle={
            editingSetting.min !== undefined || editingSetting.max !== undefined
              ? `${editingSetting.key} · Rango: ${editingSetting.min ?? '—'} a ${editingSetting.max ?? '—'}`
              : editingSetting.key
          }
          onClose={() => setEditingSetting(null)}
        >
          {editingSetting.type === 'select' && editingSetting.options ? (
            <select
              value={editValue}
              onChange={(e) => setEditValue(e.target.value)}
              className="h-11 w-full rounded-xl border border-[var(--tg-border)] bg-[var(--tg-bg)] px-3 text-sm text-[var(--tg-text)] focus:border-[var(--tg-accent)] focus:outline-none"
            >
              {editingSetting.options.map((opt) => (
                <option key={opt} value={opt}>
                  {opt}
                </option>
              ))}
            </select>
          ) : (
            <input
              type={editingSetting.type === 'text' ? 'text' : 'number'}
              value={editValue}
              min={editingSetting.min}
              max={editingSetting.max}
              step={editingSetting.type === 'float' ? 'any' : undefined}
              onChange={(e) => setEditValue(e.target.value)}
              className="h-11 w-full rounded-xl border border-[var(--tg-border)] bg-[var(--tg-bg)] px-3 text-sm text-[var(--tg-text)] focus:border-[var(--tg-accent)] focus:outline-none"
            />
          )}
          <div className="grid grid-cols-2 gap-2.5">
            <button
              type="button"
              onClick={() => setEditingSetting(null)}
              className="min-h-[44px] rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface-2)] text-xs font-semibold text-[var(--tg-text)] cursor-pointer"
            >
              Cancelar
            </button>
            <button
              type="button"
              onClick={() =>
                setConfirmState({
                  kind: 'save_setting',
                  key: editingSetting.key,
                  value: editValue,
                  label: editingSetting.label,
                })
              }
              className="min-h-[44px] rounded-xl bg-[var(--tg-accent)] text-xs font-semibold text-[var(--tg-accent-text)] cursor-pointer"
            >
              Continuar
            </button>
          </div>
        </ModalSheet>
      )}

      {/* Confirmación explícita */}
      {confirmState && (
        <ConfirmDialog
          title={
            confirmState.kind === 'save_setting'
              ? 'Guardar ajuste'
              : confirmState.kind === 'remove_user'
              ? 'Revocar autorización'
              : confirmState.kind === 'create_backup'
              ? 'Crear copia de seguridad'
              : confirmState.kind === 'update_bot'
              ? 'Actualizar HydroCompress'
              : 'Reiniciar HydroCompress'
          }
          description={
            confirmState.kind === 'save_setting'
              ? `¿Confirmas cambiar "${confirmState.key}" a "${confirmState.value}"?`
              : confirmState.kind === 'remove_user'
              ? `Se revocará el acceso al bot y a la Mini App para ${confirmState.label}.`
              : confirmState.kind === 'create_backup'
              ? 'Se generará un nuevo JSON sanitizado sin secretos ni sesiones.'
              : confirmState.kind === 'update_bot'
              ? 'Se descargarán cambios desde GitHub y se validará la sintaxis. Si hay cambios, el bot se reiniciará y la conexión se interrumpirá brevemente.'
              : 'El bot guardará la base de datos y se reiniciará ahora. La conexión puede interrumpirse durante unos segundos.'
          }
          confirmLabel={
            confirmState.kind === 'remove_user'
              ? 'Sí, revocar'
              : confirmState.kind === 'restart_bot'
              ? 'Sí, reiniciar'
              : 'Confirmar'
          }
          danger={confirmState.kind === 'remove_user' || confirmState.kind === 'restart_bot'}
          busy={busyKey !== null}
          onConfirm={executeConfirm}
          onCancel={() => setConfirmState(null)}
        />
      )}
    </div>
  );
}
