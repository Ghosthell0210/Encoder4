import { useEffect, useRef, useState } from 'react';
import { ApiError, miniAppApi } from './api';
import { getInitData } from './telegram';
import type { LiveConnectionState, OperationsResponse, OverviewResponse, SseSnapshotPayload } from './types';

interface UseLiveEventsOptions {
  enabled: boolean;
  pollingFallbackSec: number;
  onSnapshot: (snapshot: SseSnapshotPayload) => void;
  onAuthError: (err: ApiError) => void;
}

/**
 * Conecta a GET /webapp/api/events mediante fetch streaming (permite cabecera
 * X-Telegram-Init-Data sin exponerla en query string), reconecta con backoff y
 * cae suavemente a polling ligero. Se pausa automáticamente en segundo plano.
 */
export function useLiveEvents({
  enabled,
  pollingFallbackSec,
  onSnapshot,
  onAuthError,
}: UseLiveEventsOptions): LiveConnectionState {
  const [state, setState] = useState<LiveConnectionState>('connecting');
  const snapshotRef = useRef(onSnapshot);
  const authErrRef = useRef(onAuthError);
  snapshotRef.current = onSnapshot;
  authErrRef.current = onAuthError;

  useEffect(() => {
    if (!enabled) {
      setState('paused');
      return;
    }

    let disposed = false;
    let activeAbort: AbortController | null = null;
    let timerId: number | null = null;
    let failCount = 0;

    const clearTimer = () => {
      if (timerId !== null) {
        window.clearTimeout(timerId);
        timerId = null;
      }
    };

    const abortActive = () => {
      if (activeAbort) {
        activeAbort.abort();
        activeAbort = null;
      }
    };

    const pollOnce = async () => {
      if (disposed || document.hidden) return;
      const ctrl = new AbortController();
      activeAbort = ctrl;
      try {
        const [overview, operations]: [OverviewResponse, OperationsResponse] = await Promise.all([
          miniAppApi.getOverview(ctrl.signal),
          miniAppApi.getOperations(ctrl.signal),
        ]);
        if (!disposed) {
          snapshotRef.current({ overview, operations });
          setState('polling');
        }
      } catch (err) {
        if (disposed || (err instanceof DOMException && err.name === 'AbortError')) return;
        if (err instanceof ApiError && (err.isUnauthorized || err.isForbidden)) {
          authErrRef.current(err);
          disposed = true;
          return;
        }
        setState('reconnecting');
      } finally {
        if (activeAbort === ctrl) activeAbort = null;
      }
    };

    const scheduleFallbackPoll = () => {
      clearTimer();
      if (disposed || document.hidden) return;
      const ms = Math.max(2000, pollingFallbackSec * 1000);
      timerId = window.setTimeout(async () => {
        await pollOnce();
        if (!disposed && !document.hidden) {
          if (failCount >= 3) {
            scheduleFallbackPoll();
          } else {
            connectSse();
          }
        }
      }, ms);
    };

    const connectSse = async () => {
      clearTimer();
      abortActive();
      if (disposed) return;
      if (document.hidden) {
        setState('paused');
        return;
      }
      const initData = getInitData();
      if (!initData) {
        setState('error');
        return;
      }

      const ctrl = new AbortController();
      activeAbort = ctrl;
      setState((prev) => (prev === 'live' ? 'live' : failCount > 0 ? 'reconnecting' : 'connecting'));

      try {
        const res = await fetch('/webapp/api/events', {
          method: 'GET',
          headers: {
            Accept: 'text/event-stream',
            'X-Telegram-Init-Data': initData,
          },
          cache: 'no-store',
          signal: ctrl.signal,
        });

        if (res.status === 401 || res.status === 403) {
          let code = `http_${res.status}`;
          let msg = res.status === 401 ? 'Tu sesión de Telegram expiró.' : 'Acceso denegado.';
          try {
            const j = (await res.json()) as { error?: string; message?: string };
            if (j.error) code = j.error;
            if (j.message) msg = j.message;
          } catch {
            // Cuerpo no JSON.
          }
          authErrRef.current(new ApiError(res.status, code, msg));
          disposed = true;
          return;
        }

        if (res.status === 429 || !res.ok || !res.body) {
          failCount += 1;
          setState('polling');
          await pollOnce();
          scheduleFallbackPoll();
          return;
        }

        failCount = 0;
        setState('live');
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';

        while (!disposed && !document.hidden) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });

          let sepIdx = buffer.indexOf('\n\n');
          while (sepIdx !== -1) {
            const block = buffer.slice(0, sepIdx);
            buffer = buffer.slice(sepIdx + 2);
            let eventName = 'message';
            const dataLines: string[] = [];
            for (const rawLine of block.split(/\r?\n/)) {
              if (!rawLine || rawLine.startsWith(':')) continue;
              if (rawLine.startsWith('event:')) {
                eventName = rawLine.slice(6).trim();
              } else if (rawLine.startsWith('data:')) {
                dataLines.push(rawLine.slice(5).trim());
              }
            }
            if (eventName === 'snapshot' && dataLines.length > 0) {
              try {
                const payload = JSON.parse(dataLines.join('\n')) as SseSnapshotPayload;
                if (payload?.overview && payload?.operations) {
                  snapshotRef.current(payload);
                }
              } catch {
                // Ignora frame corrupto sin tirar la conexión.
              }
            }
            sepIdx = buffer.indexOf('\n\n');
          }
        }

        if (!disposed && !document.hidden) {
          failCount += 1;
          setState('reconnecting');
          const backoffMs = Math.min(15000, 1500 * Math.pow(2, failCount - 1));
          timerId = window.setTimeout(() => {
            if (!disposed && !document.hidden) connectSse();
          }, backoffMs);
        }
      } catch (err) {
        if (disposed || (err instanceof DOMException && err.name === 'AbortError')) return;
        failCount += 1;
        setState('polling');
        await pollOnce();
        scheduleFallbackPoll();
      } finally {
        if (activeAbort === ctrl) activeAbort = null;
      }
    };

    const handleVisibility = () => {
      if (document.hidden) {
        clearTimer();
        abortActive();
        setState('paused');
      } else if (!disposed) {
        failCount = 0;
        connectSse();
      }
    };

    document.addEventListener('visibilitychange', handleVisibility);
    connectSse();

    return () => {
      disposed = true;
      document.removeEventListener('visibilitychange', handleVisibility);
      clearTimer();
      abortActive();
    };
  }, [enabled, pollingFallbackSec]);

  return state;
}
