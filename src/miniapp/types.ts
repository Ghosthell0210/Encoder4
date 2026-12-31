export type WebAppRole = 'owner' | 'authorized' | 'denied';

export type MiniAppTab = 'panel' | 'operations' | 'files' | 'admin';

export type LiveConnectionState = 'connecting' | 'live' | 'polling' | 'reconnecting' | 'paused' | 'error';

export interface WebAppUser {
  user_id: number;
  username: string;
  first_name: string;
  last_name: string;
  language_code: string;
  is_premium: boolean;
  auth_date: number;
  role: WebAppRole;
  permissions: string[];
}

export interface MeResponse {
  status: string;
  user: WebAppUser;
  features: {
    read_only: boolean;
    sse_url: string;
    polling_fallback_sec: number;
  };
}

export interface OverviewResources {
  container_ram_bytes: number | null;
  container_ram_limit_bytes: number | null;
  container_ram_source: string;
  container_ram_limit_source: string;
  bot_ram_bytes: number | null;
  bot_ram_available: boolean;
  bot_disk_used_bytes: number | null;
  bot_disk_limit_bytes: number | null;
  bot_disk_limit_source: string;
  bot_disk_error: string | null;
  bot_disk_cached?: boolean;
  bot_disk_age_sec?: number;
  active_threads: number;
  cpu_pct?: number;
  host_cpu_pct?: number;
  host_ram_used_bytes?: number;
  host_ram_total_bytes?: number;
  host_disk_free_bytes?: number;
  host_disk_total_bytes?: number;
}

export interface OverviewResponse {
  status: string;
  server_time: number;
  uptime_sec: number;
  role: WebAppRole;
  queue: {
    active: number;
    pending: number;
    total_active: number;
    total_pending: number;
    concurrency: number;
    threads_per_job: number;
  };
  stats: {
    total_jobs: number;
    total_link_deliveries: number;
    total_input_bytes: number;
    total_output_bytes: number;
    total_saved_bytes: number;
  };
  workspace: {
    used_bytes: number;
    file_count: number;
  };
  polling_fallback_sec: number;
  resources?: OverviewResources | null;
  user_session?: string;
  direct_link?: Record<string, unknown>;
}

export interface OperationItem {
  job_id: string;
  filename: string;
  action_kind: string;
  status: 'active' | 'pending';
  stage: string;
  progress_pct: number | null;
  progress_note: string;
  expected_size: number;
  created_at: number;
  elapsed_sec: number;
  batch_id: string;
  is_mine: boolean;
  user_id?: number;
  user_label?: string;
  ffmpeg_pid?: number | null;
}

export interface OperationsResponse {
  status: string;
  server_time: number;
  concurrency: number;
  active: OperationItem[];
  pending: OperationItem[];
  counts: {
    active: number;
    pending: number;
  };
  polling_fallback_sec: number;
}

export interface HistoryItem {
  item_key: string;
  title: string;
  file_size: number;
  action_kind: string;
  category: string;
  dest_kind: string;
  source_site: string;
  source_url: string;
  delivery_url: string;
  created_at: number;
}

export interface HistoryResponse {
  status: string;
  limit: number;
  items: HistoryItem[];
}

export interface FsEntry {
  name: string;
  rel_path: string;
  is_dir: boolean;
  size: number;
  mtime: number;
  category: string;
  is_video: boolean;
  is_archive: boolean;
  is_pinned: boolean;
  expires_at: number;
}

export type FsFilter = 'all' | 'video' | 'archive' | 'dir' | 'pinned' | 'other';
export type FsSort = 'name' | 'size' | 'date';

export interface FsListResponse {
  status: string;
  current_path: string;
  parent_path: string;
  filter: string;
  sort: string;
  search_query: string;
  page: number;
  page_size: number;
  total_items: number;
  total_pages: number;
  usage: {
    used_bytes: number;
    file_count: number;
  };
  entries: FsEntry[];
}

export interface AdminLogsResponse {
  status: string;
  file: string;
  errors_only: boolean;
  lines_requested: number;
  content: string;
}

export interface AdminIncident {
  incident_id?: string;
  severity?: string;
  source?: string;
  module?: string;
  exception_type?: string;
  exit_code?: number | null;
  summary?: string;
  traceback?: string;
  sent_status?: string;
  repeat_count?: number;
  created_at?: number | string;
}

export interface AdminDiagnostic {
  diagnostic_id: string;
  incident_id: string;
  agent_name: string;
  severity: string;
  affected_module: string;
  summary: string;
  root_cause: string;
  recommended_fix: string;
  confidence: number;
  created_at: number;
}

export interface AdminIncidentsResponse {
  status: string;
  incidents: AdminIncident[];
  diagnostics: AdminDiagnostic[];
}

export interface AdminAuditCheck {
  name: string;
  status: string;
  detail: string;
  duration_ms: number;
}

export interface AdminAuditResponse {
  status: string;
  overall: string;
  summary: string;
  duration_ms: number;
  checks: AdminAuditCheck[];
  doctor?: Record<string, unknown>;
  antiflood?: Record<string, unknown>;
  cached_ttl_sec: number;
}

export interface AdminSettingsResponse {
  status: string;
  settings: Record<string, string>;
  omitted_sensitive_count: number;
  runtime: {
    max_cpu_threads: number;
    max_ram_gb: number;
    max_disk_gb: number;
    max_concurrent_jobs: number;
    max_user_concurrent_jobs: number;
    large_file_uploader: string;
    default_access_mode: string;
    webapp_enabled: boolean;
    webapp_url: string;
    webapp_initdata_max_age: number;
  };
}

export interface AdminUserItem {
  user_id: number;
  username: string;
  added_by: number;
  added_at: number;
  send_as_document: boolean;
  auto_mode: boolean;
  watermark_pos: string;
  has_custom_thumb: boolean;
  has_output_channel: boolean;
  has_default_options: boolean;
  is_owner: boolean;
}

export interface AdminUsersResponse {
  status: string;
  total: number;
  users: AdminUserItem[];
}

export interface SseSnapshotPayload {
  overview: OverviewResponse;
  operations: OperationsResponse;
}

export interface TelegramThemeParams {
  bg_color?: string;
  secondary_bg_color?: string;
  section_bg_color?: string;
  text_color?: string;
  hint_color?: string;
  link_color?: string;
  button_color?: string;
  button_text_color?: string;
  subtitle_text_color?: string;
  section_separator_color?: string;
  destructive_text_color?: string;
}

export interface TelegramWebApp {
  initData: string;
  initDataUnsafe?: {
    user?: {
      id?: number;
      first_name?: string;
      username?: string;
    };
  };
  colorScheme?: 'light' | 'dark';
  themeParams?: TelegramThemeParams;
  viewportHeight?: number;
  viewportStableHeight?: number;
  platform?: string;
  version?: string;
  ready: () => void;
  expand: () => void;
  close: () => void;
  setHeaderColor?: (color: string) => void;
  setBackgroundColor?: (color: string) => void;
  onEvent?: (eventType: string, callback: () => void) => void;
  offEvent?: (eventType: string, callback: () => void) => void;
  BackButton?: {
    isVisible: boolean;
    show: () => void;
    hide: () => void;
    onClick: (cb: () => void) => void;
    offClick: (cb: () => void) => void;
  };
  HapticFeedback?: {
    impactOccurred: (style: 'light' | 'medium' | 'heavy' | 'rigid' | 'soft') => void;
    notificationOccurred: (type: 'error' | 'success' | 'warning') => void;
    selectionChanged: () => void;
  };
}

declare global {
  interface Window {
    Telegram?: {
      WebApp?: TelegramWebApp;
    };
  }
}

export interface DirectLinkItem {
  token: string;
  rel_path: string;
  name: string;
  expires_at: number;
  pinned: boolean;
  owner_id: number;
  stream_url: string;
  download_url: string;
}

export interface MediaInfoResponse {
  status: string;
  rel_path: string;
  filename: string;
  file_size: number;
  duration_sec: number;
  format_name: string;
  bitrate_kbps: number;
  video_count: number;
  audio_count: number;
  subtitle_count: number;
  report: string;
  full_txt: string;
}

export interface MediaTaskItem {
  task_id: string;
  kind: string;
  source_path: string;
  output_path: string;
  artifact_url: string;
  status: 'queued' | 'running' | 'cancelling' | 'cancelled' | 'completed' | 'failed';
  message: string;
  created_at: number;
  finished_at: number;
  is_mine: boolean;
}

export interface EditableSettingMeta {
  key: string;
  label: string;
  type: 'select' | 'int' | 'float' | 'text';
  options?: string[];
  min?: number;
  max?: number;
}

export interface BackupItem {
  name: string;
  size: number;
  created_at: number;
  download_url: string;
}

export interface BackupCreateResponse {
  status: string;
  name: string;
  size: number;
  download_url: string;
  summary: {
    settings_count: number;
    omitted_sensitive_keys_count: number;
    users_count: number;
    watched_channels_count: number;
  };
}

export interface SystemStatusResponse {
  status: string;
  active_operation: string | null;
  can_restart: boolean;
  state: 'idle' | 'updating' | 'validating' | 'restarting' | 'up_to_date' | 'updated_no_restart' | 'error';
  message: string;
  changed: boolean;
  updated_at: number;
  detail: string;
}
