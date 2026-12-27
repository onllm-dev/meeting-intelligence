import { useEffect, useMemo, useRef, useState } from 'react';
import { CheckCircle2, ChevronRight, ListTree } from 'lucide-react';
import { formatTime } from '../lib/api';
import {
  buildSourceLookup, buildTopicGroups, fallbackSource, highlightLabel,
} from '../lib/notes';
import { cn } from '../lib/utils';
import { CitationMarker } from './CitationMarker';
import type { Frame, NoteItem, NoteSource, Notes } from '../types';

interface NotesGroupsProps {
  meetingId: string;
  notes: Notes | null;
  items: NoteItem[];
  frames: Frame[];
  agentName: string;
  loading: boolean;
  error: string | null;
  mode: 'full' | 'split';
  activeCite: string | null;
  focusedNoteId: string | null;
  onCite: (source: NoteSource) => void;
  onStatus: (itemId: string, status: 'confirmed' | 'dismissed' | 'pending') => void;
  onOpenFrame: (frameId: string) => void;
  readOnly?: boolean;
}

const KIND_LABEL: Record<string, string> = {
  summary: 'Summary',
  decision: 'Decision',
  action_item: 'Action',
  screen_insight: 'Screen',
  highlight: 'Bookmark',
};

const KIND_STYLE: Record<string, string> = {
  summary: 'bg-[#8b73ff]/10 text-[#c1b0ff]',
  decision: 'bg-accent-cyan/10 text-accent-cyan',
  action_item: 'bg-amber-400/10 text-amber-300',
  screen_insight: 'bg-green-400/10 text-green-300',
  highlight: 'bg-pink-400/10 text-pink-200',
};

export function NotesGroups({
  meetingId, notes, items, frames, agentName, loading, error, mode,
  activeCite, focusedNoteId, onCite, onStatus, onOpenFrame, readOnly = false,
}: NotesGroupsProps) {
  const lookup = useMemo(() => buildSourceLookup(notes, items), [notes, items]);
  const groups = useMemo(() => buildTopicGroups(notes, items, lookup), [notes, items, lookup]);
  const [closed, setClosed] = useState<Set<string>>(new Set());
  const scrollRef = useRef<HTMLDivElement | null>(null);

  const activeGroupKey = useMemo(() => {
    for (const group of groups) {
      for (const entry of group.entries) {
        if (focusedNoteId && entry.item?.id === focusedNoteId) return group.key;
        if (activeCite && entry.citations.includes(activeCite)) return group.key;
      }
    }
    return null;
  }, [groups, activeCite, focusedNoteId]);

  useEffect(() => {
    if (!activeGroupKey) return;
    setClosed((current) => {
      if (!current.has(activeGroupKey)) return current;
      const next = new Set(current);
      next.delete(activeGroupKey);
      return next;
    });
    const timer = window.setTimeout(() => {
      const row = scrollRef.current?.querySelector('[data-note-active="true"]') as HTMLElement | null;
      row?.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }, 80);
    return () => window.clearTimeout(timer);
  }, [activeGroupKey, activeCite, focusedNoteId]);

  if (loading) {
    return <div className="glass-panel h-64 animate-pulse p-5" data-testid="notes-loading" />;
  }
  if (error) {
    return (
      <div className="glass-panel p-5 text-sm text-red-400" data-testid="notes-error">{error}</div>
    );
  }
  if (!notes) {
    return (
      <div className="glass-panel p-8 text-center text-sm text-gray-500" data-testid="notes-empty">
        Notes are not published yet. Processing runs after {agentName} leaves the call.
      </div>
    );
  }

  const toggleGroup = (key: string) => {
    setClosed((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };
  const anyOpen = groups.some((group) => !closed.has(group.key));
  const toggleAll = () => {
    setClosed(anyOpen ? new Set(groups.map((group) => group.key)) : new Set());
  };

  return (
    <div
      className={cn(
        'flex min-h-0 flex-col',
        mode === 'split'
          ? 'h-full overflow-hidden rounded-xl border border-white/[0.08] bg-gradient-to-b from-white/[0.036] to-white/[0.017]'
          : 'glass-panel overflow-hidden',
      )}
      data-testid={mode === 'split' ? 'split-notes' : 'full-notes'}
    >
      <div className="flex flex-none items-center gap-2 border-b border-white/[0.06] px-3 py-2.5">
        <div className="min-w-0">
          <h2 className="flex items-center gap-1.5 text-[12px] font-semibold text-white">
            <ListTree className="h-3.5 w-3.5 text-accent-purple" aria-hidden="true" />
            {mode === 'split' ? 'Notes' : 'Full notes'}
          </h2>
          <p className="mt-0.5 truncate text-[8.5px] text-gray-500">
            {mode === 'split'
              ? 'Grouped by topic. Pick a note to sync the transcript.'
              : 'Every published note, grouped by topic.'}
          </p>
        </div>
        <span className="ml-auto shrink-0 rounded-full bg-white/5 px-2 py-0.5 text-[8.5px] text-gray-400">
          {items.length} notes / {groups.length} topics
        </span>
        <button
          type="button"
          onClick={toggleAll}
          data-testid="notes-collapse-all"
          className="shrink-0 rounded-md border border-white/[0.08] bg-white/[0.035] px-2 py-1 text-[8.5px] text-gray-400 transition-colors hover:bg-white/[0.07] hover:text-gray-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60"
        >
          {anyOpen ? 'Collapse all' : 'Expand all'}
        </button>
      </div>

      <div
        ref={scrollRef}
        className={cn('min-h-0 flex-1 overflow-y-auto p-2', mode === 'split' && 'max-h-full')}
      >
        {groups.map((group) => {
          const open = !closed.has(group.key);
          return (
            <article
              key={group.key}
              className={cn(
                'mb-1.5 overflow-hidden rounded-lg border bg-white/[0.014]',
                open ? 'border-accent-purple/20 bg-accent-purple/[0.018]' : 'border-white/[0.06]',
              )}
              data-testid="topic-group"
            >
              <div className="flex items-start gap-2 px-2 pt-2">
                <button
                  type="button"
                  onClick={() => toggleGroup(group.key)}
                  aria-expanded={open}
                  className="flex min-w-0 flex-1 items-start gap-2 rounded text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60"
                >
                  <ChevronRight
                    className={cn(
                      'mt-0.5 h-3 w-3 shrink-0 text-gray-500 transition-transform',
                      open && 'rotate-90 text-accent-purple',
                    )}
                    aria-hidden="true"
                  />
                  <span className="min-w-0 flex-1">
                    <span className="flex items-center gap-2">
                      <span className="min-w-0 flex-1 text-[10.8px] font-semibold leading-snug text-gray-100">
                        {group.title}
                      </span>
                      <span className="shrink-0 text-[7.5px] tabular-nums text-gray-600">
                        {formatTime(group.start_ms)}
                        {group.end_ms > group.start_ms ? ` - ${formatTime(group.end_ms)}` : ''}
                      </span>
                    </span>
                    {group.summary && (
                      <span className="mt-0.5 block text-[8.8px] leading-snug text-gray-500">
                        {group.summary}
                      </span>
                    )}
                  </span>
                </button>
                <span className="mt-0.5 shrink-0 rounded-full bg-white/5 px-1.5 py-0.5 text-[8px] tabular-nums text-gray-400">
                  {group.entries.length}
                </span>
              </div>

              {group.citations.length > 0 && (
                <div className="mt-1 flex flex-wrap gap-0.5 px-2 pl-7">
                  {group.citations.map((id, index) => {
                    const source = lookup.get(id) || fallbackSource(id);
                    return (
                      <CitationMarker
                        key={`${group.key}-${id}-${index}`}
                        source={source}
                        index={index + 1}
                        meetingId={meetingId}
                        onOpen={onCite}
                      />
                    );
                  })}
                </div>
              )}

              {open && (
                <div className="border-t border-white/[0.04] px-2 pb-1.5 pl-6 pt-0.5">
                  {group.entries.map((entry) => {
                    const isActive = (focusedNoteId && entry.item?.id === focusedNoteId)
                      || Boolean(activeCite && entry.citations.includes(activeCite));
                    const isFrameEntry = (entry.kind === 'screen_insight'
                      || entry.kind === 'highlight')
                      && entry.citations.some((id) => id.startsWith('f_'));
                    const pinnedBy = entry.claim?.pinned ? entry.claim.pinned_by : null;
                    const checked = entry.item?.status === 'confirmed';
                    const source = entry.citations
                      .map((id) => lookup.get(id))
                      .find((value): value is NoteSource => Boolean(value));
                    const focus = () => {
                      if (source) onCite(source);
                    };
                    return (
                      <div
                        key={entry.key}
                        data-testid="note-row"
                        data-note-id={entry.item?.id || entry.key}
                        data-note-active={isActive ? 'true' : 'false'}
                        className={cn(
                          'mt-1 rounded-md border px-2 py-1.5 transition-colors',
                          isActive
                            ? 'border-accent-purple/35 bg-accent-purple/[0.11] shadow-[0_0_14px_rgba(176,97,255,0.08)]'
                            : 'border-transparent bg-black/[0.11] hover:bg-white/[0.035]',
                          entry.item?.status === 'dismissed' && 'opacity-45',
                        )}
                      >
                        <div className="flex items-center gap-1.5">
                          <span className={cn(
                            'rounded px-1 py-0.5 text-[6.8px] font-bold uppercase tracking-[0.09em]',
                            KIND_STYLE[entry.kind],
                          )}>
                            {entry.highlight ? highlightLabel(entry.highlight) : KIND_LABEL[entry.kind]}
                          </span>
                          {entry.claim?.pinned && (
                            <span
                              className="rounded bg-pink-400/10 px-1 py-0.5 text-[6.8px] font-semibold text-pink-200"
                              data-testid="pinned-badge"
                            >
                              Pinned in chat
                            </span>
                          )}
                          {entry.highlight && (
                            <span className="text-[7.5px] tabular-nums text-gray-500">
                              {formatTime(entry.highlight.meeting_ms)}
                              {entry.highlight.sender ? ` by ${entry.highlight.sender}` : ''}
                            </span>
                          )}
                          {entry.kind === 'action_item' && entry.item && !readOnly && (
                            <button
                              type="button"
                              role="checkbox"
                              aria-checked={checked}
                              aria-label={checked ? `Mark done: ${entry.text}` : `Mark not done: ${entry.text}`}
                              data-testid="group-action-checkbox"
                              onClick={() => onStatus(entry.item!.id, checked ? 'pending' : 'confirmed')}
                              className={cn(
                                'grid h-3 w-3 place-items-center rounded-[3px] border transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-purple/60',
                                checked
                                  ? 'border-green-400/50 bg-green-400/15'
                                  : 'border-white/20 bg-black/20 hover:border-white/40',
                              )}
                            >
                              <CheckCircle2 className={cn('h-2 w-2 text-green-300', !checked && 'opacity-0')} />
                            </button>
                          )}
                          {isFrameEntry && (
                            <span className="text-[7px] text-accent-cyan">screen</span>
                          )}
                        </div>
                        <div className="mt-0.5 flex flex-wrap items-baseline gap-x-1 gap-y-0.5">
                          <button
                            type="button"
                            onClick={focus}
                            disabled={!source}
                            className={cn(
                              'text-left text-[10.4px] leading-snug text-gray-200 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60',
                              checked && 'text-gray-500 line-through decoration-white/25',
                              !source && 'cursor-default',
                            )}
                          >
                            {entry.text}
                          </button>
                          <span className="inline-flex flex-wrap gap-0.5">
                            {entry.citations.map((id, index) => (
                              <CitationMarker
                                key={`${entry.key}-${id}-${index}`}
                                source={lookup.get(id) || fallbackSource(id)}
                                index={index + 1}
                                meetingId={meetingId}
                                onOpen={onCite}
                              />
                            ))}
                          </span>
                        </div>
                        {(entry.owner || entry.due || isFrameEntry || pinnedBy) && (
                          <div className="mt-1 flex flex-wrap items-center gap-2 text-[7.8px] text-gray-500">
                            {pinnedBy && <span className="text-pink-200/80">Pinned by {pinnedBy}</span>}
                            {entry.kind === 'action_item' && (
                              <>
                                <span>{entry.owner || 'Unassigned'}</span>
                                <span className={entry.due ? 'text-amber-300/80' : 'text-gray-600'}>
                                  {entry.due || 'No date'}
                                </span>
                              </>
                            )}
                            {isFrameEntry && (
                              <button
                                type="button"
                                onClick={() => {
                                  const frame = frames.find((value) => entry.citations.includes(value.id));
                                  if (frame) onOpenFrame(frame.id);
                                }}
                                className="text-accent-cyan/80 hover:text-accent-cyan focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
                              >
                                Open frame
                              </button>
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })}
                  {group.entries.length === 0 && (
                    <p className="py-2 text-[9px] italic text-gray-500">No notes were attached to this topic.</p>
                  )}
                </div>
              )}
            </article>
          );
        })}
        {groups.length === 0 && (
          <p className="py-6 text-center text-sm text-gray-500" data-testid="notes-empty">
            No notes were published for this meeting.
          </p>
        )}
      </div>
    </div>
  );
}
