import type { TelegramWebApp } from './types';

export function getTelegramWebApp(): TelegramWebApp | null {
  if (typeof window === 'undefined') return null;
  return window.Telegram?.WebApp ?? null;
}

export function getInitData(): string {
  const tg = getTelegramWebApp();
  return (tg?.initData ?? '').trim();
}

export function isRunningInsideTelegram(): boolean {
  return getInitData().length > 0;
}

export function applyTelegramTheme(tg: TelegramWebApp | null): void {
  if (typeof document === 'undefined') return;
  const root = document.documentElement;
  const p = tg?.themeParams;
  const isLight = tg?.colorScheme === 'light';

  // Mantiene estética oscura elegante por defecto; respeta themeParams cuando Telegram los envía.
  const bg = p?.bg_color || (isLight ? '#f4f6fa' : '#070b14');
  const surface = p?.secondary_bg_color || p?.section_bg_color || (isLight ? '#ffffff' : '#0e1525');
  const surface2 = p?.section_bg_color || (isLight ? '#eaeef5' : '#151f34');
  const surface3 = isLight ? '#dfe6f0' : '#1c2942';
  const text = p?.text_color || (isLight ? '#0f172a' : '#f1f5f9');
  const hint = p?.hint_color || p?.subtitle_text_color || (isLight ? '#5b667a' : '#94a3b8');
  const accent = p?.button_color || p?.link_color || '#38bdf8';
  const accentText = p?.button_text_color || '#062030';
  const border = p?.section_separator_color || (isLight ? 'rgba(15,23,42,0.1)' : 'rgba(148,163,184,0.14)');
  const borderStrong = isLight ? 'rgba(15,23,42,0.18)' : 'rgba(148,163,184,0.24)';
  const danger = p?.destructive_text_color || '#fb7185';

  root.style.setProperty('--tg-bg', bg);
  root.style.setProperty('--tg-surface', surface);
  root.style.setProperty('--tg-surface-2', surface2);
  root.style.setProperty('--tg-surface-3', surface3);
  root.style.setProperty('--tg-text', text);
  root.style.setProperty('--tg-hint', hint);
  root.style.setProperty('--tg-accent', accent);
  root.style.setProperty('--tg-accent-text', accentText);
  root.style.setProperty('--tg-border', border);
  root.style.setProperty('--tg-border-strong', borderStrong);
  root.style.setProperty('--tg-danger', danger);
  root.classList.toggle('dark', !isLight);
  root.style.colorScheme = isLight ? 'light' : 'dark';
  if (document.body) {
    document.body.style.backgroundColor = bg;
    document.body.style.color = text;
  }

  if (tg?.viewportStableHeight && tg.viewportStableHeight > 0) {
    root.style.setProperty('--tg-vp-height', `${Math.round(tg.viewportStableHeight)}px`);
  } else if (tg?.viewportHeight && tg.viewportHeight > 0) {
    root.style.setProperty('--tg-vp-height', `${Math.round(tg.viewportHeight)}px`);
  }

  try {
    tg?.setHeaderColor?.(bg);
    tg?.setBackgroundColor?.(bg);
  } catch {
    // Versiones antiguas de clientes Telegram ignoran estos colores sin afectar la app.
  }
}

export function initTelegramApp(): () => void {
  const tg = getTelegramWebApp();
  applyTelegramTheme(tg);
  if (!tg) return () => {};

  try {
    tg.ready();
    tg.expand();
  } catch {
    // Fallback seguro en entornos parciales de WebView.
  }

  const handleUpdate = () => applyTelegramTheme(tg);
  try {
    tg.onEvent?.('themeChanged', handleUpdate);
    tg.onEvent?.('viewportChanged', handleUpdate);
  } catch {
    // Sin soporte de eventos en WebView antiguo.
  }

  return () => {
    try {
      tg.offEvent?.('themeChanged', handleUpdate);
      tg.offEvent?.('viewportChanged', handleUpdate);
    } catch {
      // Limpieza segura.
    }
  };
}

export function hapticSelect(): void {
  try {
    getTelegramWebApp()?.HapticFeedback?.selectionChanged();
  } catch {
    // Háptica opcional.
  }
}

export function hapticImpact(style: 'light' | 'medium' = 'light'): void {
  try {
    getTelegramWebApp()?.HapticFeedback?.impactOccurred(style);
  } catch {
    // Háptica opcional.
  }
}

export function bindBackButton(visible: boolean, onBack: () => void): () => void {
  const btn = getTelegramWebApp()?.BackButton;
  if (!btn) return () => {};
  try {
    if (visible) {
      btn.onClick(onBack);
      btn.show();
    } else {
      btn.hide();
    }
  } catch {
    // BackButton opcional en clientes antiguos.
  }
  return () => {
    try {
      btn.offClick(onBack);
      if (visible) {
        btn.hide();
      }
    } catch {
      // Limpieza segura.
    }
  };
}
