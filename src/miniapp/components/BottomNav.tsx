import { Activity, FolderOpen, LayoutGrid, Shield } from 'lucide-react';
import { hapticSelect } from '../telegram';
import type { MiniAppTab } from '../types';

interface BottomNavProps {
  activeTab: MiniAppTab;
  isOwner: boolean;
  activeOpsCount: number;
  onSelect: (tab: MiniAppTab) => void;
}

export function BottomNav({ activeTab, isOwner, activeOpsCount, onSelect }: BottomNavProps) {
  const items: Array<{ id: MiniAppTab; label: string; icon: typeof LayoutGrid }> = [
    { id: 'panel', label: 'Panel', icon: LayoutGrid },
    { id: 'operations', label: 'Operaciones', icon: Activity },
    { id: 'files', label: 'Archivos', icon: FolderOpen },
    ...(isOwner ? [{ id: 'admin' as const, label: 'Admin', icon: Shield }] : []),
  ];

  return (
    <nav
      aria-label="Secciones principales"
      className="fixed bottom-0 left-0 right-0 z-40 border-t border-[var(--tg-border)] bg-[var(--tg-surface)]/92 backdrop-blur-xl pb-[env(safe-area-inset-bottom)]"
    >
      <div
        className={`mx-auto grid max-w-6xl items-center h-[62px] ${
          isOwner ? 'grid-cols-4' : 'grid-cols-3'
        }`}
      >
        {items.map((item) => {
          const active = activeTab === item.id;
          const Icon = item.icon;
          return (
            <button
              key={item.id}
              type="button"
              onClick={() => {
                if (activeTab !== item.id) {
                  hapticSelect();
                  onSelect(item.id);
                }
              }}
              aria-current={active ? 'page' : undefined}
              className={`relative flex h-full min-h-[48px] flex-col items-center justify-center gap-1 px-1 transition-colors cursor-pointer ${
                active ? 'text-[var(--tg-accent)]' : 'text-[var(--tg-hint)] hover:text-[var(--tg-text)]'
              }`}
            >
              <span
                aria-hidden="true"
                className={`absolute top-0 h-[2px] w-10 rounded-b-full transition-opacity ${
                  active ? 'bg-[var(--tg-accent)] opacity-100' : 'opacity-0'
                }`}
              />
              <div className="relative flex items-center justify-center">
                <Icon className="h-[20px] w-[20px]" strokeWidth={active ? 2.25 : 1.75} />
                {item.id === 'operations' && activeOpsCount > 0 && (
                  <span
                    aria-label={`${activeOpsCount} activas`}
                    className="absolute -right-4 -top-1.5 flex h-4 min-w-[16px] items-center justify-center rounded-full bg-[var(--tg-accent)] px-1 text-[10px] font-bold leading-none tabular-nums text-[var(--tg-accent-text)]"
                  >
                    {activeOpsCount > 99 ? '99+' : activeOpsCount}
                  </span>
                )}
              </div>
              <span className="text-[11px] font-medium leading-none tracking-tight whitespace-nowrap shrink-0">
                {item.label}
              </span>
            </button>
          );
        })}
      </div>
    </nav>
  );
}
