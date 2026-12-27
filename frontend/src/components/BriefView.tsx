import { useState } from 'react';
import {
  Bookmark, Camera, CheckCircle2, ChevronDown, Clock, FileImage, Images, ListChecks, Sparkles,
} from 'lucide-react';
import { api, formatTime } from '../lib/api';
import {
  buildSourceLookup, fallbackSource, highlightLabel, highlightText, itemFor,
} from '../lib/notes';
import { cn } from '../lib/utils';
import { CitationMarker } from './CitationMarker';
import type { Frame, NoteClaim, NoteItem, NoteSource, Notes } from '../types';

interface BriefViewProps {
  meetingId: string;
  notes: Notes | null;
  items: NoteItem[];
  frames: Frame[];
  segmentCount: number;
  agentName: string;
  loading: boolean;
  error: string | null;
  notesModel: string | null;
  visionModel: string | null;
  pipelineVersion: string | null;
  generatedAt: string | null;
  onCite: (source: NoteSource) => void;
  onStatus: (itemId: string, status: 'confirmed' | 'dismissed' | 'pending') => void;
  onOpenFrames: () => void;
  readOnly?: boolean;
}

function claimMarkers(
  claim: NoteClaim,
  meetingId: string,
  lookup: Map<string, NoteSource>,
  onCite: (source: NoteSource) => void,
) {
  return (claim.citations || []).map((id, index) => (
    <CitationMarker
      key={`${id}-${index}`}
      source={lookup.get(id) || fallbackSource(id)}
      index={index + 1}
      meetingId={meetingId}
      onOpen={onCite}
    />
  ));
}

function PanelHead({ icon: Icon, title, count, tone = 'purple' }: {
  icon: typeof ListChecks;
  title: string;
  count: number;
  tone?: 'purple' | 'cyan' | 'amber' | 'pink';
}) {
  const color = tone === 'cyan' ? 'text-accent-cyan'
    : tone === 'amber' ? 'text-amber-400'
      : tone === 'pink' ? 'text-pink-300' : 'text-accent-purple';
  return (
    <div className="flex items-center gap-1.5 px-3 pb-1.5 pt-2.5">
      <Icon className={cn('h-3.5 w-3.5', color)} aria-hidden="true" />
      <h3 className="text-[9.5px] font-semibold tracking-[0.11em] text-gray-300">
        {title}
      </h3>
      <span className="ml-auto rounded-full bg-white/5 px-1.5 py-0.5 text-[8.5px] text-gray-400">
        {count}
      </span>
    </div>
  );
}

function ShowAll({ open, total, label, onToggle }: {
  open: boolean;
  total: number;
  label: string;
  onToggle: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-expanded={open}
      className="flex w-full items-center gap-1 border-t border-white/[0.045] px-3 py-1.5 text-[9px] text-accent-purple/80 transition-colors hover:bg-accent-purple/[0.04] hover:text-accent-purple focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
    >
      <ChevronDown className={cn('h-3 w-3 transition-transform', open && 'rotate-180')} />
      {open ? 'Show less' : `${label} ${total}`}
    </button>
  );
}

export function BriefView({
  meetingId, notes, items, frames, segmentCount, agentName, loading, error,
  notesModel, visionModel, pipelineVersion, generatedAt,
  onCite, onStatus, onOpenFrames, readOnly = false,
}: BriefViewProps) {
  const [showAllSummary, setShowAllSummary] = useState(false);
  const [showAllDecisions, setShowAllDecisions] = useState(false);
  const [showAllActions, setShowAllActions] = useState(false);
  const [showAllTopics, setShowAllTopics] = useState(false);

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

  const lookup = buildSourceLookup(notes, items);
  const summary = notes.summary || [];
  const decisions = notes.decisions || [];
  const actions = notes.action_items || [];
  const topics = notes.topics || [];
  const highlights = notes.highlights || [];
  const summaryLimit = 5;
  const decisionsLimit = 5;
  const actionsLimit = 6;
  const topicsLimit = 5;

  return (
    <div className="space-y-2.5" data-testid="notes-pane">
      <div data-testid="brief-view" className="space-y-2.5">
        <section
          className="grid gap-4 rounded-xl border border-white/[0.08] bg-gradient-to-b from-white/[0.036] to-white/[0.017] p-3.5 shadow-[0_10px_30px_rgba(0,0,0,0.18)] lg:grid-cols-[minmax(0,1fr)_268px]"
          data-testid="notes-summary"
        >
          <div className="min-w-0">
            <div className="mb-2 flex items-center gap-1.5 text-[8.5px] font-semibold uppercase tracking-[0.15em] text-gray-400">
              <Sparkles className="h-3 w-3 text-accent-purple" aria-hidden="true" />
              Meeting brief
            </div>
            <ul className="space-y-1.5">
              {(showAllSummary ? summary : summary.slice(0, summaryLimit)).map((claim, index) => (
                <li key={`summary-${index}`} className="relative pl-3 text-[12px] leading-relaxed text-gray-200">
                  <span className="absolute left-0 top-[7px] h-1 w-1 rounded-full bg-gradient-to-br from-accent-purple to-accent-cyan" />
                  {claim.text}
                  {claimMarkers(claim, meetingId, lookup, onCite)}
                </li>
              ))}
              {summary.length === 0 && (
                <li className="text-sm italic text-gray-500">No summary claims were published.</li>
              )}
            </ul>
            {summary.length > summaryLimit && (
              <button
                type="button"
                onClick={() => setShowAllSummary((open) => !open)}
                className="mt-2 text-[9px] text-accent-purple/80 hover:text-accent-purple focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
              >
                {showAllSummary ? 'Show top 5' : `Show all ${summary.length} summary lines`}
              </button>
            )}
          </div>
          <div className="grid grid-cols-2 content-center gap-1.5 lg:border-l lg:border-white/[0.06] lg:pl-4">
            {[
              { value: decisions.length, label: 'Decisions' },
              { value: actions.length, label: 'Action items' },
              { value: topics.length, label: 'Topics' },
              { value: frames.length, label: 'Key screens' },
            ].map((stat) => (
              <div
                key={stat.label}
                className="rounded-lg border border-white/[0.045] bg-white/[0.022] px-2.5 py-1.5"
              >
                <b className="block text-[18px] font-semibold leading-tight tracking-tight text-white tabular-nums">
                  {stat.value}
                </b>
                <span className="mt-0.5 block text-[8px] uppercase tracking-[0.1em] text-gray-500">
                  {stat.label}
                </span>
              </div>
            ))}
          </div>
        </section>

        {highlights.length > 0 && (
          <section
            className="overflow-hidden rounded-xl border border-pink-300/[0.14] bg-gradient-to-b from-pink-400/[0.05] to-white/[0.017] shadow-[0_10px_30px_rgba(0,0,0,0.18)]"
            data-testid="notes-highlights"
          >
            <PanelHead icon={Bookmark} title="Highlights from chat" count={highlights.length} tone="pink" />
            <ul className="px-3 pb-2">
              {highlights.map((highlight, index) => {
                const chatSource = lookup.get(highlight.chat_id) || fallbackSource(highlight.chat_id);
                const Icon = highlight.kind === 'screenshot' ? Camera : Bookmark;
                return (
                  <li
                    key={`highlight-${highlight.chat_id || index}`}
                    data-testid="highlight-row"
                    data-kind={highlight.kind}
                    className="flex items-start gap-2 border-t border-white/[0.042] py-1.5 first:border-t-0"
                  >
                    <button
                      type="button"
                      onClick={() => onCite(chatSource)}
                      aria-label={`Open ${highlightLabel(highlight).toLowerCase()} at ${formatTime(highlight.meeting_ms)}`}
                      className="flex shrink-0 items-center gap-1 rounded-md border border-pink-300/20 bg-pink-400/[0.08] px-1.5 py-0.5 text-[9px] tabular-nums text-pink-100 transition-colors hover:bg-pink-400/[0.16] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-pink-300/60"
                    >
                      <Icon className="h-3 w-3" aria-hidden="true" />
                      {formatTime(highlight.meeting_ms)}
                    </button>
                    <span className="min-w-0 flex-1 text-[10.8px] leading-snug text-gray-200">
                      <span className="mr-1 text-[7.5px] font-bold uppercase tracking-[0.09em] text-pink-200/90">
                        {highlightLabel(highlight)}
                      </span>
                      {highlightText(highlight)}
                      {highlight.sender && (
                        <span className="ml-1 text-[8.5px] text-gray-500">by {highlight.sender}</span>
                      )}
                      {claimMarkers(highlight, meetingId, lookup, onCite)}
                    </span>
                    {highlight.frame_id && (
                      <button
                        type="button"
                        onClick={() => onCite(lookup.get(highlight.frame_id!) || fallbackSource(highlight.frame_id!))}
                        aria-label={`Open the screenshot at ${formatTime(highlight.meeting_ms)}`}
                        className="h-9 w-16 shrink-0 overflow-hidden rounded border border-white/10 bg-[#0d0d13] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/60"
                      >
                        <img
                          src={api.frameImageUrlById(meetingId, highlight.frame_id)}
                          alt=""
                          className="h-full w-full object-cover"
                          loading="lazy"
                        />
                      </button>
                    )}
                  </li>
                );
              })}
            </ul>
          </section>
        )}

        <div className="grid gap-2.5 lg:grid-cols-[330px_minmax(0,1fr)] xl:grid-cols-[348px_minmax(0,1fr)_298px]">
          <section
            className="flex flex-col overflow-hidden rounded-xl border border-white/[0.08] bg-gradient-to-b from-white/[0.036] to-white/[0.017] shadow-[0_10px_30px_rgba(0,0,0,0.18)]"
            data-testid="notes-decisions"
          >
            <PanelHead icon={ListChecks} title="Decisions" count={decisions.length} tone="cyan" />
            <div className="flex flex-1 flex-col px-3 pb-0.5">
              {(showAllDecisions ? decisions : decisions.slice(0, decisionsLimit)).map((claim, index) => {
                const item = itemFor(items, 'decision', claim.text);
                return (
                  <div
                    key={`decision-${index}`}
                    className={cn(
                      'flex gap-2 border-t border-white/[0.042] py-1.5 text-[10.8px] leading-snug text-gray-200 first:border-t-0',
                      item?.status === 'dismissed' && 'opacity-45',
                    )}
                  >
                    <span className="w-3.5 shrink-0 pt-0.5 text-[8px] tabular-nums text-gray-600">
                      {(index + 1).toString().padStart(2, '0')}
                    </span>
                    <span className="min-w-0">
                      {claim.text}
                      {claimMarkers(claim, meetingId, lookup, onCite)}
                    </span>
                  </div>
                );
              })}
              {decisions.length === 0 && (
                <p className="py-3 text-xs italic text-gray-500">No decisions were published.</p>
              )}
            </div>
            {decisions.length > decisionsLimit && (
              <ShowAll
                open={showAllDecisions}
                total={decisions.length}
                label="Show all"
                onToggle={() => setShowAllDecisions((open) => !open)}
              />
            )}
          </section>

          <section
            className="overflow-hidden rounded-xl border border-white/[0.08] bg-gradient-to-b from-white/[0.036] to-white/[0.017] shadow-[0_10px_30px_rgba(0,0,0,0.18)]"
            data-testid="notes-actions"
          >
            <PanelHead icon={CheckCircle2} title="Action items" count={actions.length} tone="amber" />
            <div className="overflow-x-auto">
            <table className="w-full table-fixed border-collapse text-[10.3px]">
              <thead>
                <tr>
                  <th className="sticky top-0 w-[22px] border-b border-white/[0.055] bg-[#101017] pb-1.5 pl-3 text-left" aria-label="Done" />
                  <th className="sticky top-0 border-b border-white/[0.055] bg-[#101017] px-1 pb-1.5 text-left text-[7.5px] font-semibold uppercase tracking-[0.1em] text-gray-500">
                    Action
                  </th>
                  <th className="sticky top-0 w-[98px] border-b border-white/[0.055] bg-[#101017] px-1 pb-1.5 text-left text-[7.5px] font-semibold uppercase tracking-[0.1em] text-gray-500">
                    Owner and due
                  </th>
                  <th className="sticky top-0 w-[46px] border-b border-white/[0.055] bg-[#101017] pb-1.5 pr-3 text-right text-[7.5px] font-semibold uppercase tracking-[0.1em] text-gray-500">
                    Src
                  </th>
                </tr>
              </thead>
              <tbody>
                {(showAllActions ? actions : actions.slice(0, actionsLimit)).map((claim, index) => {
                  const item = itemFor(items, 'action_item', claim.text);
                  const checked = item?.status === 'confirmed';
                  const owner = claim.owner || item?.owner;
                  const due = claim.due || item?.due;
                  return (
                    <tr
                      key={`action-${index}`}
                      data-testid="action-row"
                      data-status={item?.status || 'pending'}
                      className={cn('align-top', item?.status === 'dismissed' && 'opacity-45')}
                    >
                      <td className="border-b border-white/[0.038] py-1.5 pl-3">
                        <button
                          type="button"
                          role="checkbox"
                          aria-checked={checked}
                          aria-label={checked ? `Mark done: ${claim.text}` : `Mark not done: ${claim.text}`}
                          data-testid="action-checkbox"
                          disabled={!item || readOnly}
                          title={readOnly ? 'Shared meetings are read-only' : undefined}
                          onClick={() => {
                            if (!item || readOnly) return;
                            onStatus(item.id, checked ? 'pending' : 'confirmed');
                          }}
                          className={cn(
                            'grid h-[13px] w-[13px] place-items-center rounded-[3.5px] border transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-purple/60',
                            checked
                              ? 'border-green-400/50 bg-green-400/15'
                              : 'border-white/20 bg-black/20 hover:border-white/40',
                          )}
                        >
                          <CheckCircle2 className={cn('h-2.5 w-2.5 text-green-300', !checked && 'opacity-0')} />
                        </button>
                      </td>
                      <td className={cn(
                        'border-b border-white/[0.038] px-1 py-1.5 leading-snug text-gray-200',
                        checked && 'text-gray-500 line-through decoration-white/25',
                      )}>
                        {claim.text}
                        {claim.pinned && (
                          <span
                            className="mt-0.5 block text-[8px] text-pink-200/80 no-underline"
                            data-testid="pinned-badge"
                          >
                            Pinned in chat{claim.pinned_by ? ` by ${claim.pinned_by}` : ''}
                          </span>
                        )}
                      </td>
                      <td className="border-b border-white/[0.038] px-1 py-1.5">
                        {owner ? (
                          <span className="flex items-center gap-1 text-[8.4px] text-gray-400">
                            <span className="grid h-3 w-3 place-items-center rounded-full bg-white/5 text-[6.5px]">
                              {owner.trim().charAt(0).toUpperCase()}
                            </span>
                            {owner}
                          </span>
                        ) : (
                          <span className="text-[8.4px] text-gray-500">Unassigned</span>
                        )}
                        <span className={cn(
                          'mt-0.5 block text-[8px]',
                          due ? 'text-amber-300/90' : 'text-gray-600',
                        )}>
                          {due || 'No date'}
                        </span>
                      </td>
                      <td className="border-b border-white/[0.038] py-1.5 pr-3 text-right">
                        {claimMarkers(claim, meetingId, lookup, onCite)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            </div>
            {actions.length === 0 && (
              <p className="px-3 py-3 text-xs italic text-gray-500">No action items were published.</p>
            )}
            {actions.length > actionsLimit && (
              <ShowAll
                open={showAllActions}
                total={actions.length}
                label="Show all"
                onToggle={() => setShowAllActions((open) => !open)}
              />
            )}
          </section>

          <section
            className="overflow-hidden rounded-xl border border-white/[0.08] bg-gradient-to-b from-white/[0.036] to-white/[0.017] shadow-[0_10px_30px_rgba(0,0,0,0.18)] lg:col-span-2 xl:col-span-1"
            data-testid="notes-topics"
          >
            <PanelHead icon={Clock} title="Topics" count={topics.length} tone="purple" />
            <div className="space-y-1 px-2.5 pb-2.5">
              {(showAllTopics ? topics : topics.slice(0, topicsLimit)).map((topic, index) => {
                const source = (topic.citations || [])
                  .map((id) => lookup.get(id))
                  .find((value): value is NoteSource => Boolean(value));
                return (
                  <button
                    key={`topic-${index}`}
                    type="button"
                    data-testid="topic-chip"
                    disabled={!source}
                    onClick={() => source && onCite(source)}
                    title={[topic.summary, source ? `Jump to ${formatTime(sourceTime(source))}` : null]
                      .filter(Boolean).join(' / ')}
                    className="flex h-6 w-full items-center gap-1.5 rounded-full border border-white/[0.075] bg-white/[0.033] px-2 text-left text-[9.2px] text-gray-300 transition-colors hover:border-accent-purple/25 hover:bg-accent-purple/[0.08] hover:text-white focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60 disabled:cursor-default disabled:hover:border-white/[0.075] disabled:hover:bg-white/[0.033] disabled:hover:text-gray-300"
                  >
                    <span className="h-1 w-1 shrink-0 rounded-full bg-accent-cyan shadow-[0_0_6px_rgba(59,212,255,0.55)]" />
                    <span className="min-w-0 flex-1 truncate">{topic.title || `Topic ${index + 1}`}</span>
                    <span className="shrink-0 text-[7.5px] tabular-nums text-gray-500">
                      {formatTime(topic.start_ms)}
                    </span>
                  </button>
                );
              })}
              {topics.length === 0 && (
                <p className="px-1 py-2 text-xs italic text-gray-500">No topics were published.</p>
              )}
            </div>
            {topics.length > topicsLimit && (
              <ShowAll
                open={showAllTopics}
                total={topics.length}
                label="Show all"
                onToggle={() => setShowAllTopics((open) => !open)}
              />
            )}
          </section>
        </div>

        <section
          className="overflow-hidden rounded-xl border border-white/[0.08] bg-gradient-to-b from-white/[0.036] to-white/[0.017] shadow-[0_10px_30px_rgba(0,0,0,0.18)]"
          data-testid="brief-screens"
        >
          <div className="flex flex-wrap items-center gap-1.5 px-3 pb-2 pt-2.5">
            <Images className="h-3.5 w-3.5 text-accent-cyan" aria-hidden="true" />
            <h3 className="text-[10px] font-medium text-gray-300">
              Key screens
            </h3>
            <span className="rounded-full bg-white/5 px-1.5 py-0.5 text-[8.5px] text-gray-400">
              {frames.length}
            </span>
            <span className="hidden text-[8.5px] text-gray-500 sm:inline">
              {frames.length} selected moments from the shared screen
            </span>
            <button
              type="button"
              onClick={onOpenFrames}
              className="ml-auto flex items-center gap-1 text-[8.5px] text-accent-purple/80 transition-colors hover:text-accent-purple focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
            >
              <FileImage className="h-3 w-3" aria-hidden="true" />
              All {frames.length} frames
            </button>
          </div>
          {frames.length > 0 ? (
            <div className="grid grid-cols-3 gap-2 px-3 pb-3 sm:grid-cols-5">
              {frames.slice(0, 5).map((frame) => (
                <button
                  key={frame.id}
                  type="button"
                  data-testid="key-screen"
                  onClick={() => onCite({
                    id: frame.id,
                    kind: 'frame',
                    meeting_ms: frame.meeting_ms,
                    title: frame.vision?.title,
                    path: frame.path,
                  })}
                  aria-label={`Open ${frame.vision?.title || 'frame'} in split view`}
                  className="group relative aspect-video overflow-hidden rounded-md border border-white/[0.08] bg-[#0d0d13] text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/60"
                >
                  <img
                    src={api.frameImageUrl(frame)}
                    alt={frame.vision?.title || `Frame ${frame.id}`}
                    className="h-full w-full object-cover saturate-[0.9] transition-transform duration-300 group-hover:scale-105"
                    loading="lazy"
                  />
                  <span className="absolute right-1 top-1 rounded-sm bg-black/70 px-1 text-[7px] leading-3 text-gray-100">
                    {formatTime(frame.meeting_ms)}
                  </span>
                  <span className="absolute inset-x-0 bottom-0 truncate bg-gradient-to-t from-black/85 to-transparent px-1.5 pb-1 pt-4 text-[7.5px] text-white">
                    {frame.vision?.title || `Frame ${frame.seq}`}
                  </span>
                </button>
              ))}
            </div>
          ) : (
            <p className="px-3 pb-3 text-xs italic text-gray-500">
              No frames were selected. Frames come from the shared screen when a spoken cue points at it.
            </p>
          )}
        </section>

        <div className="flex flex-wrap items-center gap-1.5 px-0.5 text-[8px] text-gray-600">
          <span>Notes by {notesModel || 'local'}</span>
          <span className="text-gray-700">/</span>
          <span>Vision by {visionModel || 'local'}</span>
          <span className="text-gray-700">/</span>
          <span>Pipeline {pipelineVersion || 'unknown'}</span>
          <span className="text-gray-700">/</span>
          <span>{items.length} published notes from {segmentCount} transcript lines and {frames.length} frames</span>
          {generatedAt && (
            <span className="ml-auto text-gray-600">Generated {generatedAt}</span>
          )}
        </div>
      </div>
    </div>
  );
}

function sourceTime(source: NoteSource): number {
  const value = source.kind === 'frame' || source.kind === 'chat'
    ? source.meeting_ms ?? source.start_ms
    : source.start_ms;
  return typeof value === 'number' ? value : 0;
}
