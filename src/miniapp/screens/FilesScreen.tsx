import { useCallback, useEffect, useState } from 'react';
import {
  Archive,
  ArrowLeft,
  Camera,
  ChevronLeft,
  ChevronRight,
  Copy,
  File,
  Film,
  Folder,
  FolderInput,
  FolderPlus,
  Info,
  Link2,
  MoreVertical,
  Music,
  Pencil,
  Pin,
  PinOff,
  RefreshCw,
  Search,
  Trash2,
  X,
} from 'lucide-react';
import { ApiError, miniAppApi } from '../api';
import { fileExtension, formatBytes, formatDateTime } from '../format';
import { hapticImpact, hapticSelect } from '../telegram';
import type {
  DirectLinkItem,
  FsEntry,
  FsFilter,
  FsListResponse,
  FsSort,
  MediaInfoResponse,
} from '../types';
import { ActionNotice, ConfirmDialog } from '../components/ConfirmDialog';
import { EmptyState, ErrorBanner, LoadingRows } from '../components/StateViews';

interface FilesScreenProps {
  currentPath: string;
  onNavigatePath: (path: string, parentPath?: string) => void;
  onAuthError: (err: ApiError) => void;
}

const FILTER_OPTIONS: Array<{ id: FsFilter; label: string }> = [
  { id: 'all', label: 'Todo' },
  { id: 'video', label: 'Video' },
  { id: 'archive', label: 'Comprimidos' },
  { id: 'dir', label: 'Carpetas' },
  { id: 'pinned', label: 'Fijados' },
  { id: 'other', label: 'Otros' },
];

const SORT_OPTIONS: Array<{ id: FsSort; label: string }> = [
  { id: 'date', label: 'Fecha' },
  { id: 'name', label: 'Nombre' },
  { id: 'size', label: 'Tamaño' },
];

function EntryIcon({ entry }: { entry: FsEntry }) {
  if (entry.is_dir) {
    return (
      <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-[var(--tg-surface-2)] text-[var(--tg-accent)]">
        <Folder className="h-5 w-5" />
      </div>
    );
  }
  if (entry.is_video) {
    return (
      <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-[var(--tg-surface-2)] text-sky-300">
        <Film className="h-5 w-5" />
      </div>
    );
  }
  if (entry.is_archive) {
    return (
      <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-[var(--tg-surface-2)] text-amber-300">
        <Archive className="h-5 w-5" />
      </div>
    );
  }
  return (
    <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-[var(--tg-surface-2)] text-[var(--tg-hint)]">
      <File className="h-5 w-5" />
    </div>
  );
}

export function FilesScreen({ currentPath, onNavigatePath, onAuthError }: FilesScreenProps) {
  const [filter, setFilter] = useState<FsFilter>('all');
  const [sort, setSort] = useState<FsSort>('date');
  const [searchInput, setSearchInput] = useState('');
  const [query, setQuery] = useState('');
  const [page, setPage] = useState(1);
  const [data, setData] = useState<FsListResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refreshTick, setRefreshTick] = useState(0);

  // Fase 4: estado de acciones, modales y herramientas multimedia
  const [notice, setNotice] = useState<{ kind: 'ok' | 'error'; message: string } | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [expandedRel, setExpandedRel] = useState<string | null>(null);

  const [showMkdir, setShowMkdir] = useState(false);
  const [mkdirName, setMkdirName] = useState('');

  const [renameTarget, setRenameTarget] = useState<FsEntry | null>(null);
  const [renameValue, setRenameValue] = useState('');

  const [moveTarget, setMoveTarget] = useState<FsEntry | null>(null);
  const [moveDirs, setMoveDirs] = useState<string[]>([]);
  const [moveDest, setMoveDest] = useState('');

  const [deleteTarget, setDeleteTarget] = useState<FsEntry | null>(null);

  const [linksOpen, setLinksOpen] = useState(false);
  const [links, setLinks] = useState<DirectLinkItem[]>([]);
  const [createdLink, setCreatedLink] = useState<{
    name: string;
    token: string;
    stream_url: string;
    download_url: string;
  } | null>(null);

  const [mediaInfoModal, setMediaInfoModal] = useState<MediaInfoResponse | null>(null);
  const [screenshotModal, setScreenshotModal] = useState<{ name: string; blobUrl: string } | null>(null);

  // Liberar object URL al cerrar/desmontar capturas
  useEffect(() => {
    return () => {
      if (screenshotModal?.blobUrl) {
        URL.revokeObjectURL(screenshotModal.blobUrl);
      }
    };
  }, [screenshotModal]);

  useEffect(() => {
    const t = window.setTimeout(() => {
      const next = searchInput.trim();
      setQuery((prev) => {
        if (prev !== next) setPage(1);
        return next;
      });
    }, 280);
    return () => window.clearTimeout(t);
  }, [searchInput]);

  useEffect(() => {
    setPage(1);
    setExpandedRel(null);
  }, [currentPath]);

  const loadFiles = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      setError(null);
      try {
        const res = await miniAppApi.getFsList(
          {
            path: currentPath,
            filter,
            sort,
            q: query,
            page,
            page_size: 25,
          },
          signal
        );
        if (signal?.aborted) return;
        setData(res);
        onNavigatePath(res.current_path, res.parent_path);
      } catch (err) {
        if (signal?.aborted || (err instanceof DOMException && err.name === 'AbortError')) return;
        if (err instanceof ApiError && (err.isUnauthorized || err.isForbidden)) {
          onAuthError(err);
          return;
        }
        setError(err instanceof Error ? err.message : 'No se pudo cargar el explorador de archivos.');
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [currentPath, filter, sort, query, page, onAuthError, onNavigatePath]
  );

  useEffect(() => {
    const ctrl = new AbortController();
    loadFiles(ctrl.signal);
    return () => ctrl.abort();
  }, [loadFiles, refreshTick]);

  const loadLinks = useCallback(async () => {
    try {
      const res = await miniAppApi.getLinks();
      setLinks(res.links);
    } catch (err) {
      if (err instanceof ApiError && (err.isUnauthorized || err.isForbidden)) {
        onAuthError(err);
      }
    }
  }, [onAuthError]);

  useEffect(() => {
    if (linksOpen) loadLinks();
  }, [linksOpen, loadLinks]);

  const reportError = (err: unknown, fallback: string) => {
    if (err instanceof ApiError && (err.isUnauthorized || err.isForbidden)) {
      if (err.code === 'path_traversal' || err.code === 'forbidden') {
        setNotice({ kind: 'error', message: err.message });
        return;
      }
      onAuthError(err);
      return;
    }
    setNotice({ kind: 'error', message: err instanceof Error ? err.message : fallback });
  };

  const copyText = async (text: string, label: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setNotice({ kind: 'ok', message: `${label} copiado al portapapeles.` });
    } catch {
      setNotice({ kind: 'error', message: 'No se pudo copiar automáticamente. Cópialo manualmente.' });
    }
  };

  const handleMkdirSubmit = async () => {
    const clean = mkdirName.trim();
    if (!clean) return;
    setBusyKey('mkdir');
    setNotice(null);
    try {
      await miniAppApi.mkdir(currentPath, clean);
      setMkdirName('');
      setShowMkdir(false);
      hapticImpact('light');
      setNotice({ kind: 'ok', message: `Carpeta "${clean}" creada.` });
      setRefreshTick((t) => t + 1);
    } catch (err) {
      reportError(err, 'No se pudo crear la carpeta.');
    } finally {
      setBusyKey(null);
    }
  };

  const handleRenameSubmit = async () => {
    if (!renameTarget || !renameValue.trim()) return;
    setBusyKey('rename');
    setNotice(null);
    try {
      const res = await miniAppApi.renameEntry(renameTarget.rel_path, renameValue.trim());
      setRenameTarget(null);
      setExpandedRel(null);
      hapticImpact('light');
      setNotice({ kind: 'ok', message: `Renombrado a "${res.new_path.split('/').pop()}".` });
      setRefreshTick((t) => t + 1);
    } catch (err) {
      reportError(err, 'No se pudo renombrar el elemento.');
    } finally {
      setBusyKey(null);
    }
  };

  const openMoveDialog = async (entry: FsEntry) => {
    setMoveTarget(entry);
    setMoveDest('');
    setBusyKey('dirs');
    try {
      const res = await miniAppApi.getFsDirs(entry.is_dir ? entry.rel_path : undefined);
      setMoveDirs(res.dirs);
    } catch (err) {
      reportError(err, 'No se pudieron listar las carpetas destino.');
      setMoveTarget(null);
    } finally {
      setBusyKey(null);
    }
  };

  const handleMoveSubmit = async () => {
    if (!moveTarget) return;
    setBusyKey('move');
    setNotice(null);
    try {
      const res = await miniAppApi.moveEntry(moveTarget.rel_path, moveDest);
      setMoveTarget(null);
      setExpandedRel(null);
      hapticImpact('light');
      setNotice({ kind: 'ok', message: `Movido a "${res.new_path}".` });
      setRefreshTick((t) => t + 1);
    } catch (err) {
      reportError(err, 'No se pudo mover el elemento.');
    } finally {
      setBusyKey(null);
    }
  };

  const handleTogglePin = async (entry: FsEntry) => {
    const nextPinned = !entry.is_pinned;
    setBusyKey(`pin:${entry.rel_path}`);
    setNotice(null);
    try {
      await miniAppApi.pinEntry(entry.rel_path, nextPinned);
      hapticSelect();
      setNotice({ kind: 'ok', message: nextPinned ? 'Elemento fijado.' : 'Elemento desfijado.' });
      setRefreshTick((t) => t + 1);
    } catch (err) {
      reportError(err, 'No se pudo actualizar el estado fijado.');
    } finally {
      setBusyKey(null);
    }
  };

  const handleDeleteConfirm = async () => {
    if (!deleteTarget) return;
    setBusyKey('delete');
    setNotice(null);
    try {
      const res = await miniAppApi.deleteEntries([deleteTarget.rel_path]);
      setDeleteTarget(null);
      setExpandedRel(null);
      hapticImpact('medium');
      if (res.failed.length > 0) {
        setNotice({ kind: 'error', message: `No se pudo eliminar: ${res.failed.join(', ')}` });
      } else {
        setNotice({
          kind: 'ok',
          message: `Eliminado (${formatBytes(res.freed_bytes)} liberados).`,
        });
      }
      setRefreshTick((t) => t + 1);
    } catch (err) {
      reportError(err, 'No se pudo eliminar el elemento.');
    } finally {
      setBusyKey(null);
    }
  };

  const handleCreateLink = async (entry: FsEntry) => {
    setBusyKey(`link:${entry.rel_path}`);
    setNotice(null);
    try {
      const res = await miniAppApi.createLink(entry.rel_path);
      setCreatedLink({
        name: entry.name,
        token: res.token,
        stream_url: res.stream_url,
        download_url: res.download_url,
      });
      if (linksOpen) loadLinks();
      hapticImpact('light');
    } catch (err) {
      reportError(err, 'No se pudo generar el enlace temporal.');
    } finally {
      setBusyKey(null);
    }
  };

  const handleRevokeLink = async (token: string) => {
    setBusyKey(`rev:${token}`);
    try {
      await miniAppApi.revokeLink({ token });
      setNotice({ kind: 'ok', message: 'Enlace revocado.' });
      if (createdLink?.token === token) setCreatedLink(null);
      loadLinks();
    } catch (err) {
      reportError(err, 'No se pudo revocar el enlace.');
    } finally {
      setBusyKey(null);
    }
  };

  const handleMediaInfo = async (entry: FsEntry) => {
    setBusyKey(`mi:${entry.rel_path}`);
    setNotice(null);
    try {
      const res = await miniAppApi.runMediaInfo(entry.rel_path);
      setMediaInfoModal(res);
    } catch (err) {
      reportError(err, 'No se pudo obtener MediaInfo.');
    } finally {
      setBusyKey(null);
    }
  };

  const handleScreenshots = async (entry: FsEntry) => {
    setBusyKey(`ss:${entry.rel_path}`);
    setNotice(null);
    try {
      const res = await miniAppApi.runScreenshots(entry.rel_path);
      const blob = await miniAppApi.fetchBlob(res.artifact_url);
      const blobUrl = URL.createObjectURL(blob);
      setScreenshotModal((prev) => {
        if (prev?.blobUrl) URL.revokeObjectURL(prev.blobUrl);
        return { name: entry.name, blobUrl };
      });
    } catch (err) {
      reportError(err, 'No se pudieron generar las capturas.');
    } finally {
      setBusyKey(null);
    }
  };

  const handleRemux = async (entry: FsEntry, container: 'mp4' | 'mkv') => {
    setBusyKey(`rmx:${entry.rel_path}:${container}`);
    setNotice(null);
    try {
      const res = await miniAppApi.startRemux(entry.rel_path, container);
      setNotice({
        kind: 'ok',
        message: `Remux ${container.toUpperCase()} iniciado (${res.task_id}). Consulta el estado en Operaciones.`,
      });
      hapticImpact('light');
    } catch (err) {
      reportError(err, 'No se pudo iniciar el remux.');
    } finally {
      setBusyKey(null);
    }
  };

  const handleAudio = async (entry: FsEntry, codec: 'opus' | 'mp3') => {
    setBusyKey(`aud:${entry.rel_path}:${codec}`);
    setNotice(null);
    try {
      const res = await miniAppApi.startExtractAudio(entry.rel_path, codec);
      setNotice({
        kind: 'ok',
        message: `Extracción de audio ${codec.toUpperCase()} iniciada (${res.task_id}).`,
      });
      hapticImpact('light');
    } catch (err) {
      reportError(err, 'No se pudo extraer el audio.');
    } finally {
      setBusyKey(null);
    }
  };

  const pathSegments = currentPath ? currentPath.split('/').filter(Boolean) : [];
  const entries = data?.entries ?? [];
  const totalPages = data?.total_pages ?? 1;

  const handleBreadcrumbClick = (index: number) => {
    hapticSelect();
    if (index < 0) onNavigatePath('');
    else onNavigatePath(pathSegments.slice(0, index + 1).join('/'));
  };

  return (
    <div className="space-y-3.5">
      {notice && <ActionNotice kind={notice.kind} message={notice.message} onDismiss={() => setNotice(null)} />}

      {/* Cabecera de espacio, acciones rápidas y ruta */}
      <section className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <p className="text-xs text-[var(--tg-hint)]">Explorador de archivos (/ls)</p>
            <div className="mt-1 flex flex-wrap items-baseline gap-x-2 gap-y-0.5 text-sm font-semibold text-[var(--tg-text)] tabular-nums">
              <span>{data ? formatBytes(data.usage.used_bytes) : 'No disponible'}</span>
              <span aria-hidden="true" className="text-[var(--tg-hint)]">
                ·
              </span>
              <span className="text-xs font-normal text-[var(--tg-hint)]">
                {data ? `${data.usage.file_count} archivos` : 'Sin lectura'}
              </span>
            </div>
          </div>
          <div className="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              onClick={() => setLinksOpen((v) => !v)}
              aria-label="Enlaces activos"
              className={`flex min-h-[42px] min-w-[42px] items-center justify-center rounded-xl transition-colors cursor-pointer ${
                linksOpen
                  ? 'bg-[var(--tg-accent)] text-[var(--tg-accent-text)]'
                  : 'bg-[var(--tg-surface-2)] text-[var(--tg-text)]'
              }`}
            >
              <Link2 className="h-4 w-4" />
            </button>
            <button
              type="button"
              onClick={() => setShowMkdir((v) => !v)}
              aria-label="Nueva carpeta"
              className={`flex min-h-[42px] min-w-[42px] items-center justify-center rounded-xl transition-colors cursor-pointer ${
                showMkdir
                  ? 'bg-[var(--tg-accent)] text-[var(--tg-accent-text)]'
                  : 'bg-[var(--tg-surface-2)] text-[var(--tg-text)]'
              }`}
            >
              <FolderPlus className="h-4 w-4" />
            </button>
            <button
              type="button"
              onClick={() => setRefreshTick((t) => t + 1)}
              aria-label="Actualizar archivos"
              className="flex min-h-[42px] min-w-[42px] items-center justify-center rounded-xl bg-[var(--tg-surface-2)] text-[var(--tg-text)] active:opacity-75 cursor-pointer"
            >
              <RefreshCw className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* Crear carpeta */}
        {showMkdir && (
          <div className="mt-3 flex gap-2 border-t border-[var(--tg-border)] pt-3">
            <input
              type="text"
              value={mkdirName}
              onChange={(e) => setMkdirName(e.target.value)}
              placeholder="Nombre de la nueva carpeta"
              className="h-10 flex-1 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-bg)] px-3 text-xs text-[var(--tg-text)] placeholder:text-[var(--tg-hint)] focus:border-[var(--tg-accent)] focus:outline-none"
            />
            <button
              type="button"
              disabled={!mkdirName.trim() || busyKey === 'mkdir'}
              onClick={handleMkdirSubmit}
              className="min-h-[40px] shrink-0 rounded-xl bg-[var(--tg-accent)] px-3.5 text-xs font-semibold text-[var(--tg-accent-text)] disabled:opacity-45 cursor-pointer"
            >
              {busyKey === 'mkdir' ? 'Creando...' : 'Crear'}
            </button>
          </div>
        )}

        {/* Breadcrumb */}
        <div className="mt-3 flex items-center gap-2 border-t border-[var(--tg-border)] pt-3 overflow-x-auto">
          {currentPath && (
            <button
              type="button"
              onClick={() => onNavigatePath(data?.parent_path ?? '')}
              aria-label="Volver a la carpeta anterior"
              className="flex min-h-[36px] min-w-[36px] shrink-0 items-center justify-center rounded-lg bg-[var(--tg-surface-2)] text-[var(--tg-text)] active:opacity-75 cursor-pointer"
            >
              <ArrowLeft className="h-4 w-4" />
            </button>
          )}
          <nav aria-label="Ruta actual" className="flex items-center gap-1 text-xs whitespace-nowrap">
            <button
              type="button"
              onClick={() => handleBreadcrumbClick(-1)}
              className={`min-h-[36px] rounded-lg px-2 font-medium cursor-pointer ${
                pathSegments.length === 0 ? 'text-[var(--tg-accent)]' : 'text-[var(--tg-hint)]'
              }`}
            >
              Raíz
            </button>
            {pathSegments.map((seg, idx) => (
              <div key={`${seg}-${idx}`} className="flex items-center gap-1">
                <span aria-hidden="true" className="text-[var(--tg-hint)]">
                  /
                </span>
                <button
                  type="button"
                  onClick={() => handleBreadcrumbClick(idx)}
                  className={`min-h-[36px] max-w-[160px] truncate rounded-lg px-2 font-medium cursor-pointer ${
                    idx === pathSegments.length - 1 ? 'text-[var(--tg-text)]' : 'text-[var(--tg-hint)]'
                  }`}
                >
                  {seg}
                </button>
              </div>
            ))}
          </nav>
        </div>
      </section>

      {/* Enlaces temporales activos */}
      {linksOpen && (
        <section className="rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4 space-y-2.5">
          <div className="flex items-center justify-between">
            <h3 className="text-xs font-semibold uppercase tracking-wide text-[var(--tg-hint)]">
              Enlaces /dl/ activos ({links.length})
            </h3>
            <button
              type="button"
              onClick={loadLinks}
              className="text-xs text-[var(--tg-accent)] cursor-pointer"
            >
              Recargar
            </button>
          </div>
          {links.length === 0 ? (
            <p className="text-xs text-[var(--tg-hint)]">No hay enlaces temporales activos.</p>
          ) : (
            <div className="divide-y divide-[var(--tg-border)]">
              {links.map((lk) => (
                <div key={lk.token} className="flex items-center justify-between gap-2 py-2.5 text-xs">
                  <div className="min-w-0">
                    <p className="truncate font-medium text-[var(--tg-text)]">{lk.name}</p>
                    <p className="text-[11px] text-[var(--tg-hint)] tabular-nums">
                      {lk.pinned ? 'Fijado' : `Expira ${formatDateTime(lk.expires_at)}`}
                    </p>
                  </div>
                  <div className="flex shrink-0 gap-1.5">
                    <button
                      type="button"
                      onClick={() => copyText(lk.download_url || lk.stream_url, 'Enlace')}
                      aria-label="Copiar enlace"
                      className="flex min-h-[34px] min-w-[34px] items-center justify-center rounded-lg bg-[var(--tg-surface-2)] text-[var(--tg-text)] cursor-pointer"
                    >
                      <Copy className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      disabled={busyKey === `rev:${lk.token}`}
                      onClick={() => handleRevokeLink(lk.token)}
                      className="min-h-[34px] rounded-lg border border-rose-500/35 px-2.5 text-rose-200 disabled:opacity-45 cursor-pointer"
                    >
                      Revocar
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {/* Búsqueda */}
      <div className="relative">
        <Search className="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-[var(--tg-hint)]" />
        <input
          type="search"
          value={searchInput}
          onChange={(e) => setSearchInput(e.target.value)}
          placeholder="Buscar por nombre..."
          aria-label="Buscar archivos"
          className="h-11 w-full rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] pl-10 pr-11 text-sm text-[var(--tg-text)] placeholder:text-[var(--tg-hint)] focus:border-[var(--tg-accent)] focus:outline-none"
        />
        {searchInput && (
          <button
            type="button"
            onClick={() => {
              setSearchInput('');
              setQuery('');
              setPage(1);
            }}
            aria-label="Limpiar búsqueda"
            className="absolute right-1.5 top-1/2 flex h-9 w-9 -translate-y-1/2 items-center justify-center rounded-lg text-[var(--tg-hint)] cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        )}
      </div>

      {/* Filtros y orden */}
      <div className="space-y-2.5">
        <div className="flex gap-1.5 overflow-x-auto pb-1">
          {FILTER_OPTIONS.map((opt) => {
            const active = filter === opt.id;
            return (
              <button
                key={opt.id}
                type="button"
                onClick={() => {
                  if (filter !== opt.id) {
                    hapticSelect();
                    setFilter(opt.id);
                    setPage(1);
                  }
                }}
                className={`min-h-[38px] shrink-0 rounded-xl border px-3 text-xs font-medium whitespace-nowrap transition-colors cursor-pointer ${
                  active
                    ? 'border-[var(--tg-accent)] bg-[var(--tg-surface-2)] text-[var(--tg-accent)]'
                    : 'border-[var(--tg-border)] bg-[var(--tg-surface)] text-[var(--tg-hint)]'
                }`}
              >
                {opt.label}
              </button>
            );
          })}
        </div>

        <div className="flex items-center justify-between gap-2 text-xs">
          <span className="text-[var(--tg-hint)] tabular-nums">
            {data ? `${data.total_items} elemento${data.total_items === 1 ? '' : 's'}` : ''}
          </span>
          <div className="flex items-center gap-1 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-0.5">
            {SORT_OPTIONS.map((opt) => (
              <button
                key={opt.id}
                type="button"
                onClick={() => {
                  if (sort !== opt.id) {
                    hapticSelect();
                    setSort(opt.id);
                    setPage(1);
                  }
                }}
                className={`min-h-[34px] rounded-lg px-2.5 font-medium whitespace-nowrap cursor-pointer ${
                  sort === opt.id ? 'bg-[var(--tg-surface-2)] text-[var(--tg-text)]' : 'text-[var(--tg-hint)]'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>
      </div>

      {error && <ErrorBanner message={error} onRetry={() => setRefreshTick((t) => t + 1)} />}

      {/* Listado con acciones expandibles */}
      {loading && !data ? (
        <LoadingRows count={5} />
      ) : entries.length === 0 ? (
        <EmptyState
          title="Sin archivos para mostrar"
          description={
            query || filter !== 'all'
              ? 'No hay coincidencias con el filtro o búsqueda actual.'
              : 'Esta carpeta está vacía.'
          }
          actionLabel={query || filter !== 'all' ? 'Limpiar filtros' : undefined}
          onAction={
            query || filter !== 'all'
              ? () => {
                  setSearchInput('');
                  setQuery('');
                  setFilter('all');
                  setPage(1);
                }
              : undefined
          }
        />
      ) : (
        <div className="divide-y divide-[var(--tg-border)] overflow-hidden rounded-2xl border border-[var(--tg-border)] bg-[var(--tg-surface)]">
          {entries.map((entry) => {
            const ext = entry.is_dir ? '' : fileExtension(entry.name);
            const isExpanded = expandedRel === entry.rel_path;
            return (
              <div key={entry.rel_path}>
                <div className="flex min-h-[60px] items-center gap-2.5 px-4 py-3">
                  <button
                    type="button"
                    onClick={() => {
                      if (entry.is_dir) {
                        hapticSelect();
                        onNavigatePath(entry.rel_path, currentPath);
                      } else {
                        setExpandedRel(isExpanded ? null : entry.rel_path);
                      }
                    }}
                    className="flex min-w-0 flex-1 items-center gap-3 text-left cursor-pointer"
                  >
                    <EntryIcon entry={entry} />
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5">
                        <p className="truncate text-sm font-medium text-[var(--tg-text)]">{entry.name}</p>
                        {entry.is_pinned && (
                          <Pin className="h-3.5 w-3.5 shrink-0 text-[var(--tg-accent)]" aria-label="Fijado" />
                        )}
                      </div>
                      <p className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-[var(--tg-hint)] tabular-nums">
                        <span>{entry.is_dir ? 'Carpeta' : ext ? ext.toUpperCase() : 'Archivo'}</span>
                        <span aria-hidden="true">·</span>
                        <span>{entry.is_dir ? 'Abrir' : formatBytes(entry.size)}</span>
                        <span aria-hidden="true">·</span>
                        <span>{formatDateTime(entry.mtime)}</span>
                      </p>
                    </div>
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      hapticSelect();
                      setExpandedRel(isExpanded ? null : entry.rel_path);
                    }}
                    aria-label={`Acciones de ${entry.name}`}
                    className={`flex min-h-[40px] min-w-[40px] shrink-0 items-center justify-center rounded-xl transition-colors cursor-pointer ${
                      isExpanded ? 'bg-[var(--tg-surface-2)] text-[var(--tg-accent)]' : 'text-[var(--tg-hint)]'
                    }`}
                  >
                    <MoreVertical className="h-4 w-4" />
                  </button>
                </div>

                {isExpanded && (
                  <div className="border-t border-[var(--tg-border)] bg-[var(--tg-surface-2)]/55 px-4 py-3 space-y-2.5">
                    <div className="flex flex-wrap gap-2">
                      <button
                        type="button"
                        onClick={() => {
                          setRenameTarget(entry);
                          setRenameValue(entry.name);
                        }}
                        className="inline-flex min-h-[36px] items-center gap-1.5 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] px-3 text-xs font-medium text-[var(--tg-text)] cursor-pointer"
                      >
                        <Pencil className="h-3.5 w-3.5" />
                        <span>Renombrar</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => openMoveDialog(entry)}
                        className="inline-flex min-h-[36px] items-center gap-1.5 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] px-3 text-xs font-medium text-[var(--tg-text)] cursor-pointer"
                      >
                        <FolderInput className="h-3.5 w-3.5" />
                        <span>Mover</span>
                      </button>
                      <button
                        type="button"
                        disabled={busyKey === `pin:${entry.rel_path}`}
                        onClick={() => handleTogglePin(entry)}
                        className="inline-flex min-h-[36px] items-center gap-1.5 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] px-3 text-xs font-medium text-[var(--tg-text)] disabled:opacity-45 cursor-pointer"
                      >
                        {entry.is_pinned ? <PinOff className="h-3.5 w-3.5" /> : <Pin className="h-3.5 w-3.5" />}
                        <span>{entry.is_pinned ? 'Desfijar' : 'Fijar'}</span>
                      </button>
                      {!entry.is_dir && (
                        <button
                          type="button"
                          disabled={busyKey === `link:${entry.rel_path}`}
                          onClick={() => handleCreateLink(entry)}
                          className="inline-flex min-h-[36px] items-center gap-1.5 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] px-3 text-xs font-medium text-[var(--tg-accent)] disabled:opacity-45 cursor-pointer"
                        >
                          <Link2 className="h-3.5 w-3.5" />
                          <span>Enlace /dl/</span>
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => setDeleteTarget(entry)}
                        className="inline-flex min-h-[36px] items-center gap-1.5 rounded-xl border border-rose-500/35 bg-rose-950/35 px-3 text-xs font-medium text-rose-200 cursor-pointer"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                        <span>Eliminar</span>
                      </button>
                    </div>

                    {!entry.is_dir && (
                      <div className="flex flex-wrap gap-2 border-t border-[var(--tg-border)] pt-2.5">
                        <button
                          type="button"
                          disabled={busyKey === `mi:${entry.rel_path}`}
                          onClick={() => handleMediaInfo(entry)}
                          className="inline-flex min-h-[36px] items-center gap-1.5 rounded-xl bg-[var(--tg-surface)] border border-[var(--tg-border)] px-3 text-xs text-[var(--tg-text)] disabled:opacity-45 cursor-pointer"
                        >
                          <Info className="h-3.5 w-3.5 text-sky-300" />
                          <span>{busyKey === `mi:${entry.rel_path}` ? 'Analizando...' : 'MediaInfo'}</span>
                        </button>
                        {entry.is_video && (
                          <>
                            <button
                              type="button"
                              disabled={busyKey === `ss:${entry.rel_path}`}
                              onClick={() => handleScreenshots(entry)}
                              className="inline-flex min-h-[36px] items-center gap-1.5 rounded-xl bg-[var(--tg-surface)] border border-[var(--tg-border)] px-3 text-xs text-[var(--tg-text)] disabled:opacity-45 cursor-pointer"
                            >
                              <Camera className="h-3.5 w-3.5 text-sky-300" />
                              <span>{busyKey === `ss:${entry.rel_path}` ? 'Generando...' : 'Capturas 3×3'}</span>
                            </button>
                            <button
                              type="button"
                              disabled={busyKey !== null}
                              onClick={() => handleRemux(entry, 'mp4')}
                              className="inline-flex min-h-[36px] items-center gap-1.5 rounded-xl bg-[var(--tg-surface)] border border-[var(--tg-border)] px-3 text-xs text-[var(--tg-text)] disabled:opacity-45 cursor-pointer"
                            >
                              <Film className="h-3.5 w-3.5 text-emerald-300" />
                              <span>Remux MP4</span>
                            </button>
                            <button
                              type="button"
                              disabled={busyKey !== null}
                              onClick={() => handleRemux(entry, 'mkv')}
                              className="inline-flex min-h-[36px] items-center gap-1.5 rounded-xl bg-[var(--tg-surface)] border border-[var(--tg-border)] px-3 text-xs text-[var(--tg-text)] disabled:opacity-45 cursor-pointer"
                            >
                              <Film className="h-3.5 w-3.5 text-emerald-300" />
                              <span>Remux MKV</span>
                            </button>
                            <button
                              type="button"
                              disabled={busyKey !== null}
                              onClick={() => handleAudio(entry, 'opus')}
                              className="inline-flex min-h-[36px] items-center gap-1.5 rounded-xl bg-[var(--tg-surface)] border border-[var(--tg-border)] px-3 text-xs text-[var(--tg-text)] disabled:opacity-45 cursor-pointer"
                            >
                              <Music className="h-3.5 w-3.5 text-amber-300" />
                              <span>Audio OPUS</span>
                            </button>
                            <button
                              type="button"
                              disabled={busyKey !== null}
                              onClick={() => handleAudio(entry, 'mp3')}
                              className="inline-flex min-h-[36px] items-center gap-1.5 rounded-xl bg-[var(--tg-surface)] border border-[var(--tg-border)] px-3 text-xs text-[var(--tg-text)] disabled:opacity-45 cursor-pointer"
                            >
                              <Music className="h-3.5 w-3.5 text-amber-300" />
                              <span>Audio MP3</span>
                            </button>
                          </>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* Paginación */}
      {totalPages > 1 && (
        <div className="flex items-center justify-between gap-2 pt-1">
          <button
            type="button"
            disabled={page <= 1 || loading}
            onClick={() => {
              hapticSelect();
              setPage((p) => Math.max(1, p - 1));
            }}
            className="inline-flex min-h-[44px] items-center gap-1 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] px-3.5 text-xs font-medium text-[var(--tg-text)] disabled:opacity-40 cursor-pointer"
          >
            <ChevronLeft className="h-4 w-4" />
            <span>Anterior</span>
          </button>
          <span className="text-xs text-[var(--tg-hint)] tabular-nums">
            Página {page} de {totalPages}
          </span>
          <button
            type="button"
            disabled={page >= totalPages || loading}
            onClick={() => {
              hapticSelect();
              setPage((p) => Math.min(totalPages, p + 1));
            }}
            className="inline-flex min-h-[44px] items-center gap-1 rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface)] px-3.5 text-xs font-medium text-[var(--tg-text)] disabled:opacity-40 cursor-pointer"
          >
            <span>Siguiente</span>
            <ChevronRight className="h-4 w-4" />
          </button>
        </div>
      )}

      {/* Modal: Renombrar */}
      {renameTarget && (
        <div role="dialog" aria-modal="true" className="fixed inset-0 z-50 flex items-end justify-center bg-slate-950/75 p-4 backdrop-blur-sm sm:items-center">
          <div className="w-full max-w-sm rounded-3xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-5 space-y-4">
            <h2 className="text-sm font-semibold text-[var(--tg-text)]">Renombrar elemento</h2>
            <input
              type="text"
              value={renameValue}
              onChange={(e) => setRenameValue(e.target.value)}
              className="h-11 w-full rounded-xl border border-[var(--tg-border)] bg-[var(--tg-bg)] px-3 text-sm text-[var(--tg-text)] focus:border-[var(--tg-accent)] focus:outline-none"
            />
            <div className="grid grid-cols-2 gap-2.5">
              <button
                type="button"
                onClick={() => setRenameTarget(null)}
                className="min-h-[44px] rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface-2)] text-xs font-semibold text-[var(--tg-text)] cursor-pointer"
              >
                Cancelar
              </button>
              <button
                type="button"
                disabled={!renameValue.trim() || busyKey === 'rename'}
                onClick={handleRenameSubmit}
                className="min-h-[44px] rounded-xl bg-[var(--tg-accent)] text-xs font-semibold text-[var(--tg-accent-text)] disabled:opacity-45 cursor-pointer"
              >
                {busyKey === 'rename' ? 'Guardando...' : 'Renombrar'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Modal: Mover */}
      {moveTarget && (
        <div role="dialog" aria-modal="true" className="fixed inset-0 z-50 flex items-end justify-center bg-slate-950/75 p-4 backdrop-blur-sm sm:items-center">
          <div className="w-full max-w-sm rounded-3xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-5 space-y-4">
            <div>
              <h2 className="text-sm font-semibold text-[var(--tg-text)]">Mover "{moveTarget.name}"</h2>
              <p className="mt-1 text-xs text-[var(--tg-hint)]">Selecciona la carpeta destino:</p>
            </div>
            <select
              value={moveDest}
              onChange={(e) => setMoveDest(e.target.value)}
              className="h-11 w-full rounded-xl border border-[var(--tg-border)] bg-[var(--tg-bg)] px-3 text-sm text-[var(--tg-text)] focus:border-[var(--tg-accent)] focus:outline-none"
            >
              {moveDirs.map((d) => (
                <option key={d || '__root__'} value={d}>
                  {d ? `/${d}` : '/ (Raíz)'}
                </option>
              ))}
            </select>
            <div className="grid grid-cols-2 gap-2.5">
              <button
                type="button"
                onClick={() => setMoveTarget(null)}
                className="min-h-[44px] rounded-xl border border-[var(--tg-border)] bg-[var(--tg-surface-2)] text-xs font-semibold text-[var(--tg-text)] cursor-pointer"
              >
                Cancelar
              </button>
              <button
                type="button"
                disabled={busyKey === 'move'}
                onClick={handleMoveSubmit}
                className="min-h-[44px] rounded-xl bg-[var(--tg-accent)] text-xs font-semibold text-[var(--tg-accent-text)] disabled:opacity-45 cursor-pointer"
              >
                {busyKey === 'move' ? 'Moviendo...' : 'Mover aquí'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Modal: Enlace creado */}
      {createdLink && (
        <div role="dialog" aria-modal="true" className="fixed inset-0 z-50 flex items-end justify-center bg-slate-950/75 p-4 backdrop-blur-sm sm:items-center">
          <div className="w-full max-w-sm rounded-3xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-5 space-y-3.5">
            <h2 className="text-sm font-semibold text-[var(--tg-text)] truncate">Enlace generado: {createdLink.name}</h2>
            <p className="rounded-xl bg-[var(--tg-bg)] p-3 font-mono text-[11px] text-[var(--tg-text)] break-all">
              {createdLink.download_url || createdLink.stream_url || 'URL pública no configurada en el servidor.'}
            </p>
            <div className="grid grid-cols-2 gap-2">
              <button
                type="button"
                disabled={!createdLink.download_url && !createdLink.stream_url}
                onClick={() => copyText(createdLink.download_url || createdLink.stream_url, 'Enlace')}
                className="min-h-[42px] rounded-xl bg-[var(--tg-accent)] text-xs font-semibold text-[var(--tg-accent-text)] disabled:opacity-45 cursor-pointer"
              >
                Copiar enlace
              </button>
              <button
                type="button"
                onClick={() => handleRevokeLink(createdLink.token)}
                className="min-h-[42px] rounded-xl border border-rose-500/35 bg-rose-950/35 text-xs font-semibold text-rose-200 cursor-pointer"
              >
                Revocar
              </button>
            </div>
            <button
              type="button"
              onClick={() => setCreatedLink(null)}
              className="min-h-[40px] w-full rounded-xl border border-[var(--tg-border)] text-xs text-[var(--tg-hint)] cursor-pointer"
            >
              Cerrar
            </button>
          </div>
        </div>
      )}

      {/* Modal: MediaInfo */}
      {mediaInfoModal && (
        <div role="dialog" aria-modal="true" className="fixed inset-0 z-50 flex items-end justify-center bg-slate-950/75 p-4 backdrop-blur-sm sm:items-center">
          <div className="w-full max-w-lg rounded-3xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-5 space-y-3">
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0">
                <h2 className="text-sm font-semibold text-[var(--tg-text)] truncate">{mediaInfoModal.filename}</h2>
                <p className="text-xs text-[var(--tg-hint)] tabular-nums">
                  {formatBytes(mediaInfoModal.file_size)} · {mediaInfoModal.video_count}V / {mediaInfoModal.audio_count}A / {mediaInfoModal.subtitle_count}S
                </p>
              </div>
              <button
                type="button"
                onClick={() => setMediaInfoModal(null)}
                aria-label="Cerrar MediaInfo"
                className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[var(--tg-surface-2)] text-[var(--tg-text)] cursor-pointer"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <pre className="max-h-[55vh] overflow-auto rounded-2xl bg-[var(--tg-bg)] p-3.5 font-mono text-[11px] leading-relaxed text-[var(--tg-text)] whitespace-pre-wrap break-words">
              {mediaInfoModal.full_txt || mediaInfoModal.report}
            </pre>
            <button
              type="button"
              onClick={() => copyText(mediaInfoModal.full_txt || mediaInfoModal.report, 'Informe MediaInfo')}
              className="min-h-[42px] w-full rounded-xl bg-[var(--tg-surface-2)] text-xs font-semibold text-[var(--tg-text)] cursor-pointer"
            >
              Copiar informe
            </button>
          </div>
        </div>
      )}

      {/* Modal: Capturas 3x3 */}
      {screenshotModal && (
        <div role="dialog" aria-modal="true" className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/85 p-4 backdrop-blur-sm">
          <div className="w-full max-w-lg rounded-3xl border border-[var(--tg-border)] bg-[var(--tg-surface)] p-4 space-y-3">
            <div className="flex items-center justify-between gap-2">
              <h2 className="text-sm font-semibold text-[var(--tg-text)] truncate">Capturas 3×3: {screenshotModal.name}</h2>
              <button
                type="button"
                onClick={() => setScreenshotModal(null)}
                className="flex h-9 w-9 items-center justify-center rounded-xl bg-[var(--tg-surface-2)] text-[var(--tg-text)] cursor-pointer"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <img
              src={screenshotModal.blobUrl}
              alt={`Mosaico de capturas de ${screenshotModal.name}`}
              className="w-full rounded-2xl border border-[var(--tg-border)]"
            />
          </div>
        </div>
      )}

      {/* Confirmación de borrado */}
      {deleteTarget && (
        <ConfirmDialog
          title={deleteTarget.is_dir ? 'Eliminar carpeta' : 'Eliminar archivo'}
          description={`¿Seguro que deseas eliminar "${deleteTarget.name}"? Esta acción no se puede deshacer y revocará sus enlaces temporales /dl/.`}
          confirmLabel="Sí, eliminar"
          danger
          busy={busyKey === 'delete'}
          onConfirm={handleDeleteConfirm}
          onCancel={() => setDeleteTarget(null)}
        />
      )}
    </div>
  );
}
