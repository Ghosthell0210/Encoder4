export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes) || bytes < 0) {
    return 'No disponible';
  }
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const units = ['KB', 'MB', 'GB', 'TB'];
  let val = bytes / 1024;
  let idx = 0;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val.toFixed(val >= 100 ? 0 : val >= 10 ? 1 : 2)} ${units[idx]}`;
}

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) {
    return 'No disponible';
  }
  const s = Math.floor(seconds);
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${sec}s`;
  return `${sec}s`;
}

export function formatDateTime(tsSec: number | string | null | undefined): string {
  if (tsSec === null || tsSec === undefined || tsSec === '') return 'Sin fecha';
  const num = typeof tsSec === 'number' ? tsSec : Number(tsSec);
  const date = Number.isFinite(num) && num > 0 ? new Date(num > 1e12 ? num : num * 1000) : new Date(String(tsSec));
  if (Number.isNaN(date.getTime())) return 'Sin fecha';
  return date.toLocaleString('es-ES', {
    day: '2-digit',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function fileExtension(name: string): string {
  const idx = name.lastIndexOf('.');
  if (idx <= 0 || idx === name.length - 1) return '';
  return name.slice(idx + 1).toLowerCase();
}

export function actionKindLabel(kind: string): string {
  const k = (kind || '').toLowerCase();
  if (k === 'compress') return 'Compresión';
  if (k === 'leech') return 'Descarga directa';
  if (k === 'remux') return 'Remux';
  if (k === 'extract') return 'Extracción';
  if (k === 'pack') return 'Empaquetado';
  if (k === 'audio') return 'Audio';
  return kind || 'Tarea';
}
