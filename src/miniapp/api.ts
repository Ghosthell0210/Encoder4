import { getInitData } from './telegram';
import type {
  AdminAuditResponse,
  AdminIncidentsResponse,
  AdminLogsResponse,
  AdminSettingsResponse,
  AdminUsersResponse,
  BackupCreateResponse,
  BackupItem,
  DirectLinkItem,
  EditableSettingMeta,
  FsFilter,
  FsListResponse,
  FsSort,
  HistoryResponse,
  MeResponse,
  MediaInfoResponse,
  MediaTaskItem,
  OperationsResponse,
  OverviewResponse,
  SystemStatusResponse,
} from './types';

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
  }

  get isExpired(): boolean {
    return this.status === 401 && (this.code === 'init_data_expired' || this.code === 'auth_date_in_future');
  }

  get isUnauthorized(): boolean {
    return this.status === 401;
  }

  get isForbidden(): boolean {
    return this.status === 403;
  }
}

const API_BASE = '/webapp/api';

function buildQuery(params: Record<string, string | number | boolean | undefined>): string {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === '') continue;
    sp.set(k, String(v));
  }
  const qs = sp.toString();
  return qs ? `?${qs}` : '';
}

async function apiRequest<T>(
  method: 'GET' | 'POST',
  path: string,
  options?: { body?: Record<string, unknown>; signal?: AbortSignal }
): Promise<T> {
  const initData = getInitData();
  if (!initData) {
    throw new ApiError(401, 'missing_init_data', 'Abre HydroCompress desde el chat del bot en Telegram.');
  }

  const headers: Record<string, string> = {
    Accept: 'application/json',
    'X-Telegram-Init-Data': initData,
  };
  let bodyStr: string | undefined;
  if (method === 'POST') {
    headers['Content-Type'] = 'application/json';
    bodyStr = JSON.stringify(options?.body ?? {});
  }

  let res: Response;
  try {
    res = await fetch(`${API_BASE}${path}`, {
      method,
      headers,
      body: bodyStr,
      cache: 'no-store',
      signal: options?.signal,
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') {
      throw err;
    }
    throw new ApiError(0, 'network_error', 'No se pudo conectar con el servidor de HydroCompress.');
  }

  const rawText = await res.text();
  let parsed: Record<string, unknown> | null = null;
  if (rawText) {
    try {
      parsed = JSON.parse(rawText) as Record<string, unknown>;
    } catch {
      parsed = null;
    }
  }

  if (!res.ok) {
    const code = typeof parsed?.error === 'string' ? parsed.error : `http_${res.status}`;
    const msg =
      typeof parsed?.message === 'string'
        ? parsed.message
        : res.status === 401
        ? 'Tu sesión de Telegram no es válida o ha caducado.'
        : res.status === 403
        ? 'No tienes permiso para acceder a este recurso.'
        : `Error del servidor (HTTP ${res.status}).`;
    throw new ApiError(res.status, code, msg);
  }

  if (parsed === null) {
    throw new ApiError(res.status, 'invalid_json', 'Respuesta inválida del servidor.');
  }
  return parsed as unknown as T;
}

const apiGet = <T>(path: string, signal?: AbortSignal) => apiRequest<T>('GET', path, { signal });
const apiPost = <T>(path: string, body: Record<string, unknown>, signal?: AbortSignal) =>
  apiRequest<T>('POST', path, { body, signal });

async function apiFetchBlob(fullApiPath: string, signal?: AbortSignal): Promise<Blob> {
  const initData = getInitData();
  if (!initData) {
    throw new ApiError(401, 'missing_init_data', 'Abre HydroCompress desde el chat del bot en Telegram.');
  }
  const url = fullApiPath.startsWith('/webapp/api') ? fullApiPath : `${API_BASE}${fullApiPath}`;
  let res: Response;
  try {
    res = await fetch(url, {
      method: 'GET',
      headers: {
        'X-Telegram-Init-Data': initData,
      },
      cache: 'no-store',
      signal,
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') throw err;
    throw new ApiError(0, 'network_error', 'No se pudo descargar el recurso.');
  }
  if (!res.ok) {
    throw new ApiError(res.status, `http_${res.status}`, `No se pudo obtener el archivo (HTTP ${res.status}).`);
  }
  return res.blob();
}

export const miniAppApi = {
  // Lectura (Fase 2)
  getMe: (signal?: AbortSignal) => apiGet<MeResponse>('/me', signal),
  getOverview: (signal?: AbortSignal) => apiGet<OverviewResponse>('/overview', signal),
  getOperations: (signal?: AbortSignal) => apiGet<OperationsResponse>('/operations', signal),
  getHistory: (limit = 30, signal?: AbortSignal) =>
    apiGet<HistoryResponse>(`/history${buildQuery({ limit })}`, signal),
  getFsList: (
    params: { path?: string; filter?: FsFilter; sort?: FsSort; q?: string; page?: number; page_size?: number },
    signal?: AbortSignal
  ) => apiGet<FsListResponse>(`/fs/list${buildQuery(params)}`, signal),
  getAdminLogs: (
    params: { file?: 'bot' | 'incidents'; lines?: number; errors_only?: boolean },
    signal?: AbortSignal
  ) => apiGet<AdminLogsResponse>(`/admin/logs${buildQuery(params)}`, signal),
  getAdminIncidents: (limit = 25, signal?: AbortSignal) =>
    apiGet<AdminIncidentsResponse>(`/admin/incidents${buildQuery({ limit })}`, signal),
  getAdminAudit: (signal?: AbortSignal) => apiGet<AdminAuditResponse>('/admin/audit', signal),
  getAdminSettings: (signal?: AbortSignal) => apiGet<AdminSettingsResponse>('/admin/settings', signal),
  getAdminUsers: (signal?: AbortSignal) => apiGet<AdminUsersResponse>('/admin/users', signal),

  // Operaciones (Fase 4)
  cancelJob: (jobId: string) =>
    apiPost<{ status: string; cancelled: boolean; job_id: string }>('/operations/cancel', { job_id: jobId }),
  cancelMyJobs: () =>
    apiPost<{ status: string; cancelled_count: number }>('/operations/cancel-mine', { confirm: true }),
  cancelAllJobs: () =>
    apiPost<{ status: string; cancelled_count: number }>('/operations/cancel-all', { confirm: true }),

  // Archivos (/ls) (Fase 4)
  getFsDirs: (exclude?: string) =>
    apiGet<{ status: string; dirs: string[] }>(`/fs/dirs${buildQuery({ exclude })}`),
  mkdir: (parentPath: string, name: string) =>
    apiPost<{ status: string; rel_path: string }>('/fs/mkdir', { parent_path: parentPath, name }),
  renameEntry: (path: string, newName: string) =>
    apiPost<{ status: string; old_path: string; new_path: string }>('/fs/rename', { path, new_name: newName }),
  moveEntry: (path: string, destDir: string) =>
    apiPost<{ status: string; old_path: string; new_path: string }>('/fs/move', { path, dest_dir: destDir }),
  pinEntry: (path: string, pinned: boolean) =>
    apiPost<{ status: string; path: string; pinned: boolean }>('/fs/pin', { path, pinned }),
  deleteEntries: (paths: string[]) =>
    apiPost<{ status: string; deleted: number; freed_bytes: number; failed: string[] }>('/fs/delete', {
      paths,
      confirm: true,
    }),

  // Enlaces temporales (/dl/) (Fase 4)
  getLinks: () => apiGet<{ status: string; links: DirectLinkItem[] }>('/links'),
  createLink: (path: string) =>
    apiPost<{ status: string; token: string; rel_path: string; stream_url: string; download_url: string; expires_at: number }>(
      '/links/create',
      { path }
    ),
  revokeLink: (target: { token?: string; path?: string }) =>
    apiPost<{ status: string; revoked: number }>('/links/revoke', { ...target }),

  // Herramientas multimedia (Fase 4)
  getMediaTasks: () => apiGet<{ status: string; tasks: MediaTaskItem[] }>('/media/tasks'),
  cancelMediaTask: (taskId: string) =>
    apiPost<{ status: string; task_id: string }>('/media/tasks/cancel', { task_id: taskId }),
  runMediaInfo: (path: string) => apiPost<MediaInfoResponse>('/media/mediainfo', { path }),
  runScreenshots: (path: string) =>
    apiPost<{ status: string; rel_path: string; artifact_name: string; artifact_url: string }>(
      '/media/screenshots',
      { path }
    ),
  startRemux: (path: string, container: 'mp4' | 'mkv') =>
    apiPost<{ status: string; task_id: string; kind: string }>('/media/remux', { path, container }),
  startExtractAudio: (path: string, codec: 'opus' | 'mp3') =>
    apiPost<{ status: string; task_id: string; kind: string }>('/media/audio', { path, codec }),
  fetchBlob: apiFetchBlob,

  // Administración (Fase 4, solo owner)
  getAdminSettingsSchema: () =>
    apiGet<{ status: string; editable: EditableSettingMeta[] }>('/admin/settings/schema'),
  updateAdminSetting: (key: string, value: string) =>
    apiPost<{ status: string; key: string; value: string }>('/admin/settings', { key, value, confirm: true }),
  addAdminUser: (userId: number, username: string) =>
    apiPost<{ status: string; user_id: number; username: string }>('/admin/users/add', { user_id: userId, username }),
  removeAdminUser: (userId: number) =>
    apiPost<{ status: string; user_id: number; removed: boolean }>('/admin/users/remove', {
      user_id: userId,
      confirm: true,
    }),
  getAdminBackups: () => apiGet<{ status: string; backups: BackupItem[] }>('/admin/backups'),
  createAdminBackup: () => apiPost<BackupCreateResponse>('/admin/backups/create', { confirm: true }),
  getSystemStatus: () => apiGet<SystemStatusResponse>('/admin/system/status'),
  triggerSystemUpdate: (customNote = '') =>
    apiPost<SystemStatusResponse>('/admin/system/update', { confirm: true, custom_note: customNote }),
  triggerSystemRestart: () =>
    apiPost<SystemStatusResponse>('/admin/system/restart', { confirm: true }),
};
