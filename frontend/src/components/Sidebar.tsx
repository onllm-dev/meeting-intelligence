import { AlertCircle, Loader2, RefreshCw, Settings, Trash2 } from 'lucide-react';
import { cn } from '../lib/utils';
import { describeStatus } from '../lib/status';
import type { Meeting } from '../types';

interface SidebarProps {
  meetings: Meeting[];
  selectedId: string | null;
  onSelect: (id: string) => void;
  onRefresh: () => void;
  onOpenSettings: () => void;
  onDelete?: (id: string) => void;
  isLoading: boolean;
  listError?: string | null;
}

const DOT: Record<string, string> = {
  green: 'bg-green-400 shadow-[0_0_6px_rgba(52,211,153,0.5)]',
  cyan: 'bg-accent-cyan',
  purple: 'bg-accent-purple',
  amber: 'bg-amber-400',
  red: 'bg-red-400',
  gray: 'bg-gray-500',
};

export function Sidebar({
  meetings, selectedId, onSelect, onRefresh, onOpenSettings, onDelete, isLoading, listError,
}: SidebarProps) {
  return (
    <aside className="flex h-screen w-[248px] shrink-0 flex-col border-r border-white/[0.055] bg-[#0c0c12]">
      <div className="flex items-center gap-2.5 border-b border-white/[0.055] px-4 pb-3.5 pt-4">
        <img
          src="/favicon.svg"
          alt=""
          width={30}
          height={30}
          className="h-[30px] w-[30px] shrink-0 rounded-[7px] shadow-[0_0_18px_rgba(176,97,255,0.42)]"
        />
        <div>
          <h1 className="text-[15px] font-semibold leading-none tracking-wide text-white">Meeting Intelligence</h1>
          <p className="mt-1 text-[8.5px] uppercase tracking-[0.18em] text-gray-600">
            Local meeting notes
          </p>
        </div>
      </div>

      <div className="flex-1 overflow-y-auto px-2.5 py-3">
        <div className="mb-2 flex items-center justify-between px-1.5">
          <div className="text-[9px] font-semibold uppercase tracking-[0.14em] text-gray-500">
            Meetings
          </div>
          <button
            type="button"
            onClick={onRefresh}
            data-testid="sidebar-refresh"
            className="flex items-center gap-1 rounded px-1 text-[9px] font-medium text-accent-cyan transition-colors hover:text-accent-cyan/80 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
          >
            <RefreshCw className={cn('h-3 w-3', isLoading && 'animate-spin')} aria-hidden="true" />
            Refresh
          </button>
        </div>

        {listError && (
          <div className="mb-2 flex items-center gap-1 px-1.5 text-[11px] text-red-400">
            <AlertCircle className="h-3.5 w-3.5" /> {listError}
          </div>
        )}

        <ul className="space-y-0.5">
          {meetings.map((meeting) => {
            const status = describeStatus(meeting);
            const selected = selectedId === meeting.id;
            return (
              <li key={meeting.id}>
                <div
                  data-shared={meeting.read_only ? 'true' : 'false'}
                  className={cn(
                    'group relative flex items-start rounded-lg border transition-colors',
                    selected
                      ? 'border-accent-purple/25 bg-accent-purple/[0.10] shadow-[0_0_14px_rgba(176,97,255,0.07)]'
                      : 'border-transparent hover:bg-white/[0.035]',
                  )}
                >
                  <button
                    type="button"
                    onClick={() => onSelect(meeting.id)}
                    data-testid="meeting-list-item"
                    aria-current={selected ? 'true' : undefined}
                    className="flex min-w-0 flex-1 items-start gap-2 rounded-lg px-2.5 py-2 text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60"
                  >
                    {status.pulse ? (
                      <Loader2 className="mt-1 h-3.5 w-3.5 shrink-0 animate-spin text-accent-cyan" aria-hidden="true" />
                    ) : (
                      <span className={cn('mt-1.5 h-[5px] w-[5px] shrink-0 rounded-full', DOT[status.tone])} />
                    )}
                    <span className="min-w-0 flex-1 pr-5">
                      <span className={cn(
                        'block truncate text-[11.5px] font-medium',
                        selected ? 'text-white' : 'text-gray-300',
                      )}>
                        {meeting.meeting_code || meeting.title || 'Meeting'}
                      </span>
                      <span className="mt-0.5 block truncate text-[8.5px] text-gray-500">
                        {status.label}
                        <span className="mx-1 text-gray-700">/</span>
                        {new Date(meeting.created_at).toLocaleDateString(undefined, {
                          month: 'short', day: 'numeric',
                        })}
                        {meeting.counts?.segments ? (
                          <>
                            <span className="mx-1 text-gray-700">/</span>
                            {meeting.counts.segments} lines
                          </>
                        ) : null}
                      </span>
                      {meeting.read_only && (
                        <span
                          data-testid="sidebar-shared-badge"
                          className="mt-0.5 block truncate text-[8.5px] text-accent-cyan/80"
                        >
                          Shared by {meeting.shared_by || 'someone'}
                        </span>
                      )}
                    </span>
                  </button>
                  {onDelete && (
                    <button
                      type="button"
                      aria-label={`Delete ${meeting.meeting_code || meeting.title || 'meeting'}`}
                      onClick={() => onDelete(meeting.id)}
                      className="absolute right-1.5 top-1/2 flex -translate-y-1/2 items-center justify-center rounded p-1.5 text-gray-500 opacity-0 transition-opacity hover:bg-red-500/20 hover:text-red-400 focus-visible:opacity-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-red-400/60 group-hover:opacity-100"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>
              </li>
            );
          })}
          {meetings.length === 0 && !isLoading && (
            <li className="rounded-lg border border-dashed border-white/10 px-2 py-4 text-center text-[11px] text-gray-500">
              No meetings yet.
              <br />
              Paste a Meet link to begin.
            </li>
          )}
        </ul>
      </div>

      <div className="border-t border-white/[0.055] p-2.5">
        <button
          type="button"
          onClick={onOpenSettings}
          data-testid="open-settings"
          className="flex w-full items-center gap-2 rounded-[7px] px-2 py-1.5 text-[11px] text-gray-400 transition-colors hover:bg-white/[0.045] hover:text-gray-200 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
        >
          <Settings className="h-4 w-4" aria-hidden="true" />
          Settings
        </button>
        <p className="px-2 pt-1.5 text-[8px] leading-relaxed text-gray-600">
          Recordings stay on this machine. Notes and vision use cloud models.
        </p>
      </div>
    </aside>
  );
}
