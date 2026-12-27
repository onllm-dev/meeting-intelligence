import { useMemo } from 'react';
import { Activity, ChevronDown, Pause } from 'lucide-react';
import { api, formatTime } from '../lib/api';
import { cn } from '../lib/utils';
import type { TimelineData, TimelineMarker } from '../types';

interface TimelineProps {
  meetingId: string;
  data: TimelineData | null;
  loading: boolean;
  error: string | null;
  expanded: boolean;
  onToggle: () => void;
  playheadMs: number | null;
  playing: boolean;
  selectedRange: { start: number; end: number } | null;
  onSeek: (ms: number) => void;
  onStop: () => void;
  onFocusNote: (noteId: string) => void;
  onFocusFrame: (frameId: string) => void;
}

function percent(value: number, duration: number): number {
  if (duration <= 0) return 0;
  return Math.max(0, Math.min(100, (value / duration) * 100));
}

function tickStep(duration: number): number {
  if (duration <= 120_000) return 15_000;
  if (duration <= 300_000) return 30_000;
  if (duration <= 600_000) return 60_000;
  return 120_000;
}

const MARKER_LABEL: Record<string, { name: string; letter: string; top: number }> = {
  decision: { name: 'Decision', letter: 'D', top: 1 },
  action_item: { name: 'Action', letter: 'A', top: 16 },
  highlight: { name: 'Chat highlight', letter: 'B', top: 8 },
};

function markerLabel(kind: string) {
  return MARKER_LABEL[kind] || MARKER_LABEL.action_item;
}

function markerTone(kind: string, focus = false): string {
  if (kind === 'decision') {
    return focus
      ? 'border-accent-purple/40 bg-accent-purple/20 text-[#d9b8ff] focus-visible:ring-accent-purple/70'
      : 'bg-accent-purple/20 text-[#d9b8ff]';
  }
  if (kind === 'highlight') {
    return focus
      ? 'border-pink-300/40 bg-pink-400/15 text-pink-200 focus-visible:ring-pink-300/60'
      : 'bg-pink-400/15 text-pink-200';
  }
  return focus
    ? 'border-amber-400/35 bg-amber-400/15 text-amber-300 focus-visible:ring-amber-400/60'
    : 'bg-amber-400/15 text-amber-300';
}

function MarkerChip({ marker }: { marker: TimelineMarker }) {
  return (
    <span
      className={cn(
        'rounded px-1 text-[6.4px] font-bold leading-[10px]',
        markerTone(marker.kind),
      )}
    >
      {marker.text.length > 34 ? `${marker.text.slice(0, 34)}...` : marker.text}
    </span>
  );
}

export function Timeline({
  meetingId, data, loading, error, expanded, onToggle,
  playheadMs, playing, selectedRange, onSeek, onStop, onFocusNote, onFocusFrame,
}: TimelineProps) {
  const duration = Math.max(data?.duration_ms || 0, 1);
  const markerGroups = useMemo(() => {
    const groups = new Map<string, { key: string; kind: string; at_ms: number; markers: TimelineMarker[] }>();
    for (const marker of data?.markers || []) {
      const key = `${marker.kind}-${marker.at_ms}`;
      const group = groups.get(key);
      if (group) group.markers.push(marker);
      else groups.set(key, { key, kind: marker.kind, at_ms: marker.at_ms, markers: [marker] });
    }
    return Array.from(groups.values());
  }, [data?.markers]);

  const ticks = useMemo(() => {
    const step = tickStep(duration);
    const rows = [];
    for (let time = 0; time < duration; time += step) rows.push(time);
    rows.push(duration);
    return rows;
  }, [duration]);

  const hasData = Boolean(data && data.duration_ms > 0);

  const seekLabel = (event: React.MouseEvent<HTMLButtonElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.width <= 0) return;
    const ratio = (event.clientX - rect.left) / rect.width;
    onSeek(Math.round(Math.max(0, Math.min(1, ratio)) * duration));
  };

  return (
    <section
      className="mb-2.5 overflow-hidden rounded-xl border border-white/[0.08] bg-gradient-to-b from-white/[0.036] to-white/[0.017] shadow-[0_10px_30px_rgba(0,0,0,0.18)]"
      data-testid="timeline-strip"
      data-expanded={expanded ? 'true' : 'false'}
      aria-label="Meeting timeline"
    >
      <div className="flex flex-wrap items-center gap-2 px-3 py-1.5">
        <button
          type="button"
          onClick={onToggle}
          data-testid="timeline-toggle"
          aria-expanded={expanded}
          aria-controls="timeline-body"
          className="flex min-w-0 flex-1 items-center gap-2 rounded text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60"
        >
          <Activity className="h-3.5 w-3.5 shrink-0 text-accent-cyan" aria-hidden="true" />
          <span className="shrink-0 text-[9.5px] font-semibold tracking-[0.11em] text-gray-300">
            Timeline
          </span>
          <span className="shrink-0 rounded-full border border-white/[0.055] bg-white/[0.04] px-1.5 py-0.5 text-[8.5px] tabular-nums text-gray-400">
            {hasData ? `${formatTime(0)} - ${formatTime(data?.duration_ms)}` : loading ? 'Loading' : 'Pending'}
          </span>

          {hasData && (
            <span className="relative ml-1 hidden h-1.5 min-w-[80px] flex-1 overflow-hidden rounded-full bg-white/[0.04] md:block">
              {(data?.speakers || []).flatMap((speaker) => speaker.intervals).map((interval, index) => (
                <span
                  key={`mini-${index}-${interval.start_ms}`}
                  className="absolute top-0 h-full rounded-full bg-gradient-to-r from-accent-cyan/65 to-accent-cyan/25"
                  style={{
                    left: `${percent(interval.start_ms, duration)}%`,
                    width: `${Math.max(0.4, percent(interval.end_ms - interval.start_ms, duration))}%`,
                  }}
                />
              ))}
            </span>
          )}

          <span className="ml-auto hidden shrink-0 text-[8px] text-gray-500 lg:inline">
            {hasData
              ? `${data?.speakers.length || 0} speakers / ${data?.screenshare.length || 0} shares / ${data?.frame_count || 0} frames / ${data?.markers.length || 0} markers`
              : 'Timeline appears once processing finishes'}
          </span>
          <ChevronDown
            className={cn('h-3.5 w-3.5 shrink-0 text-gray-500 transition-transform', expanded && 'rotate-180')}
            aria-hidden="true"
          />
        </button>

        {expanded && playing && (
          <button
            type="button"
            onClick={onStop}
            data-testid="timeline-stop"
            className="flex items-center gap-1 rounded-md border border-white/10 bg-white/[0.04] px-2 py-1 text-[9px] text-gray-300 transition-colors hover:bg-white/[0.08] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
          >
            <Pause className="h-3 w-3" />
            Stop
          </button>
        )}
      </div>

      {expanded && (
        <div id="timeline-body" data-testid="timeline-expanded" className="border-t border-white/[0.045] px-2 pb-1.5 pt-1">
          {loading && (
            <div className="h-24 animate-pulse rounded-lg bg-white/[0.03]" data-testid="timeline-loading" />
          )}
          {!loading && error && (
            <p className="px-2 py-3 text-[11px] text-red-400">{error}</p>
          )}
          {!loading && !error && !hasData && (
            <p className="px-2 py-3 text-[11px] text-gray-500" data-testid="timeline-empty">
              No timeline data yet. Speech lanes, screenshare spans and frame markers appear after processing.
            </p>
          )}

          {!loading && !error && hasData && (
            <>
              <div className="mb-1 flex flex-wrap items-center gap-3 px-2 text-[7.5px] text-gray-500">
                <span className="inline-flex items-center gap-1">
                  <i className="inline-block h-1.5 w-2.5 rounded-sm bg-gradient-to-r from-accent-cyan/70 to-accent-cyan/30" />
                  Speech
                </span>
                <span className="inline-flex items-center gap-1">
                  <i className="inline-block h-2 w-2.5 rounded-sm border border-accent-purple/25 bg-gradient-to-r from-accent-purple/30 to-accent-cyan/15" />
                  Screenshare
                </span>
                <span className="inline-flex items-center gap-1">
                  <i className="inline-block h-1.5 w-1.5 rounded-sm bg-accent-cyan" />
                  Frame
                </span>
                <span className="inline-flex items-center gap-1">
                  <i className="inline-block h-1.5 w-1.5 rotate-45 rounded-[1px] bg-accent-purple" />
                  Decision
                </span>
                <span className="inline-flex items-center gap-1">
                  <i className="inline-block h-1.5 w-1.5 rounded-full bg-amber-400" />
                  Action
                </span>
                <span className="ml-auto text-gray-600">
                  Click a point to play from there. Click a marker or frame to focus its notes.
                </span>
              </div>

              <div className="relative">
                <div className="absolute bottom-0 left-16 right-2 top-0 z-20 pointer-events-none">
                  {selectedRange && selectedRange.end > selectedRange.start && (
                    <div
                      className="absolute inset-y-0 border-x border-accent-purple/55 bg-accent-purple/[0.085]"
                      style={{
                        left: `${percent(selectedRange.start, duration)}%`,
                        width: `${Math.max(0.4, percent(selectedRange.end - selectedRange.start, duration))}%`,
                      }}
                    />
                  )}
                  {playheadMs !== null && (
                    <div
                      className="absolute inset-y-0 w-px bg-accent-cyan/70"
                      style={{ left: `${percent(playheadMs, duration)}%` }}
                      data-testid="timeline-playhead"
                    >
                      <span className="absolute left-1 top-0 whitespace-nowrap rounded-sm bg-black/75 px-1 text-[6.5px] leading-3 text-accent-cyan">
                        {formatTime(playheadMs)}
                      </span>
                    </div>
                  )}
                </div>

                <div className="flex items-center">
                  <span className="w-16 shrink-0 pl-2 text-[7px] font-medium uppercase tracking-[0.09em] text-gray-500">
                    Time
                  </span>
                  <button
                    type="button"
                    onClick={seekLabel}
                    aria-label="Play from a point on the timeline"
                    className="relative h-5 flex-1 rounded-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
                  >
                    {ticks.map((tick) => (
                      <span
                        key={`tick-${tick}`}
                        className="absolute top-0 h-full w-px bg-white/[0.045]"
                        style={{ left: `${percent(tick, duration)}%` }}
                        aria-hidden="true"
                      >
                        <span className="absolute left-1 top-0 whitespace-nowrap text-[6.2px] tabular-nums text-gray-600">
                          {formatTime(tick)}
                        </span>
                      </span>
                    ))}
                  </button>
                </div>

                {(data?.speakers || []).map((speaker) => (
                  <div key={speaker.id} className="flex items-center" data-testid="timeline-lane">
                    <span
                      className="w-16 shrink-0 truncate pl-2 pr-1 text-[7px] text-gray-400"
                      title={speaker.name}
                    >
                      {speaker.name}
                    </span>
                    <button
                      type="button"
                      onClick={seekLabel}
                      aria-label={`Play from a point in ${speaker.name}'s speech`}
                      className="relative h-5 flex-1 border-l border-white/[0.04] rounded-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
                    >
                      {speaker.intervals.map((interval, index) => (
                        <span
                          key={`${speaker.id}-${index}`}
                          className="absolute top-[6px] h-[7px] min-w-[2px] rounded-sm bg-gradient-to-r from-accent-cyan/65 to-accent-cyan/30"
                          style={{
                            left: `${percent(interval.start_ms, duration)}%`,
                            width: `${Math.max(0.3, percent(interval.end_ms - interval.start_ms, duration))}%`,
                          }}
                        />
                      ))}
                    </button>
                  </div>
                ))}

                <div className="flex items-center">
                  <span className="w-16 shrink-0 pl-2 pr-1 text-[7px] text-gray-400">Screenshare</span>
                  <button
                    type="button"
                    onClick={seekLabel}
                    aria-label="Play from a point in the screenshare"
                    className="relative h-5 flex-1 border-l border-white/[0.04] rounded-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
                  >
                    {(data?.screenshare || []).map((interval, index) => (
                      <span
                        key={`share-${index}`}
                        className="absolute top-[3px] h-[13px] min-w-[2px] overflow-hidden whitespace-nowrap rounded-[3px] border border-accent-purple/20 bg-gradient-to-r from-accent-purple/[0.22] to-accent-cyan/[0.13] px-1 text-[6.5px] leading-3 text-[#b7a6d8]"
                        style={{
                          left: `${percent(interval.start_ms, duration)}%`,
                          width: `${Math.max(0.4, percent(interval.end_ms - interval.start_ms, duration))}%`,
                        }}
                      >
                        Screenshare {formatTime(interval.start_ms)} - {formatTime(interval.end_ms)}
                      </span>
                    ))}
                  </button>
                </div>

                <div className="flex items-start">
                  <span className="w-16 shrink-0 pl-2 pr-1 pt-1 text-[7px] text-gray-400">Frames</span>
                  <div className="relative h-11 flex-1 border-l border-white/[0.04]" data-testid="timeline-frames">
                    {(data?.frames || []).map((frame, index) => (
                      frame.meeting_ms === null ? null : (
                        <button
                          key={frame.id}
                          type="button"
                          onClick={() => onFocusFrame(frame.id)}
                          data-testid="timeline-frame"
                          data-frame-id={frame.id}
                          title={`${frame.title || 'Frame'} at ${formatTime(frame.meeting_ms)}`}
                          aria-label={`Focus notes for ${frame.title || 'frame'} at ${formatTime(frame.meeting_ms)}`}
                          className="absolute z-10 h-[19px] w-[34px] -translate-x-1/2 overflow-hidden rounded-[3px] border border-white/[0.17] bg-[#101018] transition-transform hover:z-20 hover:scale-110 hover:border-accent-cyan/80 focus-visible:z-20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/70"
                          style={{
                            left: `${percent(frame.meeting_ms, duration)}%`,
                            top: index % 2 === 0 ? 2 : 22,
                          }}
                        >
                          <img
                            src={api.frameImageUrlById(meetingId, frame.id)}
                            alt=""
                            className="h-full w-full object-cover"
                            loading="lazy"
                          />
                        </button>
                      )
                    ))}
                  </div>
                </div>

                <div className="flex items-start">
                  <span className="w-16 shrink-0 pl-2 pr-1 pt-1 text-[7px] text-gray-400">Markers</span>
                  <div className="relative h-9 flex-1 border-l border-white/[0.04]" data-testid="timeline-markers">
                    {markerGroups.map((group) => (
                      <button
                        key={group.key}
                        type="button"
                        onClick={() => onFocusNote(group.markers[0].note_id)}
                        data-testid="timeline-marker"
                        data-kind={group.kind}
                        title={group.markers.map((marker) => `${markerLabel(marker.kind).name}: ${marker.text}`).join('\n')}
                        aria-label={`Focus ${group.markers.length} ${markerLabel(group.kind).name.toLowerCase()} note${group.markers.length === 1 ? '' : 's'}`}
                        className={cn(
                          'absolute -translate-x-1/2 whitespace-nowrap rounded-[3px] border px-1 text-[6.4px] font-bold leading-[11px] focus-visible:outline-none focus-visible:ring-2',
                          markerTone(group.kind, true),
                        )}
                        style={{
                          left: `${percent(group.at_ms, duration)}%`,
                          top: markerLabel(group.kind).top,
                        }}
                      >
                        {markerLabel(group.kind).letter}{group.markers.length}
                      </button>
                    ))}
                  </div>
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-2 px-2 pt-0.5 text-[7.5px] text-gray-600">
                <span>{data?.frame_count} selected frames from {data?.screenshare.length ? 'the shared screen' : 'spoken cues'}</span>
                <span className="text-gray-700">/</span>
                <span>{data?.segment_count} transcript lines</span>
                <span className="ml-auto flex items-center gap-1">
                  {markerGroups.slice(0, 4).map((group) => (
                    <MarkerChip key={`legend-${group.key}`} marker={group.markers[0]} />
                  ))}
                </span>
              </div>
            </>
          )}
        </div>
      )}
    </section>
  );
}
