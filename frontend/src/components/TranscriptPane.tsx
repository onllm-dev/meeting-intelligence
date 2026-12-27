import { useEffect, useMemo, useRef, useState } from 'react';
import { Languages, Mic, Play, Search } from 'lucide-react';
import { api, formatTime } from '../lib/api';
import { cn } from '../lib/utils';
import type { Frame, ScriptMode, Segment, Speaker } from '../types';

interface TranscriptPaneProps {
  segments: Segment[];
  speakers: Speaker[];
  frames?: Frame[];
  loading: boolean;
  error: string | null;
  scriptMode: ScriptMode;
  onScriptMode: (mode: ScriptMode) => void;
  playingId: string | null;
  highlightIds: string[];
  onPlay: (segment: Segment) => void;
  onOpenFrame?: (frameId: string) => void;
  variant?: 'page' | 'split';
}

const SCRIPT_MODES: { key: ScriptMode; label: string }[] = [
  { key: 'original', label: 'Original' },
  { key: 'roman', label: 'Roman' },
  { key: 'both', label: 'Both' },
];

type Row = { type: 'segment'; segment: Segment } | { type: 'frame'; frame: Frame };

export function TranscriptPane({
  segments, speakers, frames = [], loading, error,
  scriptMode, onScriptMode, playingId, highlightIds, onPlay, onOpenFrame,
  variant = 'page',
}: TranscriptPaneProps) {
  const [query, setQuery] = useState('');
  const [speaker, setSpeaker] = useState('');
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const highlightKey = highlightIds.join('|');

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return segments.filter((segment) => {
      if (speaker && (segment.speaker_name || '') !== speaker) return false;
      if (!needle) return true;
      return `${segment.text || ''} ${segment.text_roman || ''}`.toLowerCase().includes(needle);
    });
  }, [segments, query, speaker]);

  const rows = useMemo<Row[]>(() => {
    const orderedFrames = [...frames]
      .filter((frame) => frame.meeting_ms !== null && frame.meeting_ms !== undefined)
      .sort((a, b) => (a.meeting_ms || 0) - (b.meeting_ms || 0));
    const result: Row[] = [];
    let frameIndex = 0;
    for (const segment of filtered) {
      while (frameIndex < orderedFrames.length
        && (orderedFrames[frameIndex].meeting_ms || 0) <= segment.start_ms) {
        result.push({ type: 'frame', frame: orderedFrames[frameIndex] });
        frameIndex += 1;
      }
      result.push({ type: 'segment', segment });
    }
    while (frameIndex < orderedFrames.length) {
      result.push({ type: 'frame', frame: orderedFrames[frameIndex] });
      frameIndex += 1;
    }
    return result;
  }, [filtered, frames]);

  useEffect(() => {
    if (!highlightKey) return;
    const timer = window.setTimeout(() => {
      const node = scrollRef.current?.querySelector('[data-highlight="true"]') as HTMLElement | null;
      node?.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }, 90);
    return () => window.clearTimeout(timer);
  }, [highlightKey]);

  if (loading) {
    return (
      <div className="glass-panel flex-1 animate-pulse p-5" data-testid="transcript-loading">
        <div className="mb-6 h-4 w-24 rounded bg-white/10" />
        <div className="space-y-4">
          {[1, 2, 3].map((index) => (
            <div key={index}>
              <div className="mb-2 h-3 w-32 rounded bg-white/10" />
              <div className="h-3 w-full rounded bg-white/5" />
            </div>
          ))}
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="glass-panel p-5 text-sm text-red-400" data-testid="transcript-error">{error}</div>
    );
  }

  const speakerNames = Array.from(new Set(
    segments.map((segment) => segment.speaker_name).filter((name): name is string => Boolean(name)),
  ));

  return (
    <div
      className={cn(
        'flex min-h-0 flex-col',
        variant === 'split'
          ? 'h-full overflow-hidden rounded-xl border border-white/[0.08] bg-gradient-to-b from-white/[0.036] to-white/[0.017] shadow-[0_10px_30px_rgba(0,0,0,0.18)]'
          : 'glass-panel flex-1',
      )}
      data-testid="transcript-pane"
      data-variant={variant}
    >
      <div className="flex flex-none flex-wrap items-center gap-2 border-b border-white/[0.06] px-3 py-2.5">
        <div className="min-w-0">
          <h2 className="text-[12px] font-semibold text-white">Transcript</h2>
          <p className="mt-0.5 text-[8.5px] text-gray-500">
            {segments.length} lines / {speakerNames.length} speaker{speakerNames.length === 1 ? '' : 's'}
            {segments.length > 0
              ? ` / ${formatTime(Math.max(...segments.map((segment) => segment.end_ms)))}`
              : ''}
          </p>
        </div>
        <div className="ml-auto flex items-center gap-1 rounded-md border border-white/[0.07] bg-black/40 p-0.5">
          <Languages className="ml-1 hidden h-3 w-3 text-gray-500 sm:block" aria-hidden="true" />
          {SCRIPT_MODES.map((mode) => (
            <button
              key={mode.key}
              type="button"
              onClick={() => onScriptMode(mode.key)}
              data-testid={`script-${mode.key}`}
              className={cn(
                'rounded px-1.5 py-1 text-[9px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60',
                scriptMode === mode.key
                  ? 'bg-accent-purple/20 text-white'
                  : 'text-gray-400 hover:text-white',
              )}
            >
              {mode.label}
            </button>
          ))}
        </div>
      </div>

      <div className="flex flex-none flex-col gap-1.5 border-b border-white/[0.055] px-2.5 py-1.5 sm:flex-row">
        <div className="relative flex-1">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3 w-3 -translate-y-1/2 text-gray-500" />
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Find in transcript"
            data-testid="transcript-search"
            aria-label="Find in transcript"
            className="h-7 w-full rounded-md border border-white/[0.08] bg-black/35 pl-7 pr-2 text-[10px] text-white placeholder-gray-500 transition-colors focus:border-accent-cyan/45 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/40"
          />
        </div>
        <select
          value={speaker}
          onChange={(event) => setSpeaker(event.target.value)}
          data-testid="transcript-speaker"
          aria-label="Filter by speaker"
          className="h-7 rounded-md border border-white/[0.08] bg-black/35 px-2 text-[10px] text-gray-300 focus:border-accent-cyan/45 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/40"
        >
          <option value="">All speakers</option>
          {speakers.filter((item) => !item.is_bot).map((item) => (
            <option key={item.id} value={item.display_name}>{item.display_name}</option>
          ))}
          {speakers.length === 0 && speakerNames.map((name) => (
            <option key={name} value={name}>{name}</option>
          ))}
        </select>
      </div>

      {segments.length === 0 ? (
        <div className="p-4 text-sm italic text-gray-500" data-testid="transcript-empty">
          No transcript yet. It appears after processing finishes.
        </div>
      ) : (
        <div
          ref={scrollRef}
          className={cn(
            'min-h-0 flex-1 overflow-y-auto px-2 py-1',
            variant === 'page' && 'max-h-[560px]',
          )}
        >
          {rows.map((row) => {
            if (row.type === 'frame') {
              const frame = row.frame;
              const highlighted = highlightIds.includes(frame.id);
              return (
                <div
                  key={`frame-${frame.id}`}
                  data-testid="inline-frame"
                  data-frame-id={frame.id}
                  data-highlight={highlighted ? 'true' : 'false'}
                  className={cn(
                    'mx-1 my-1.5 flex items-center gap-2 rounded-lg border p-1.5 transition-colors',
                    highlighted
                      ? 'border-accent-cyan/55 bg-accent-cyan/[0.085] shadow-[0_0_18px_rgba(59,212,255,0.11)]'
                      : 'border-accent-cyan/15 bg-accent-cyan/[0.028]',
                  )}
                >
                  <button
                    type="button"
                    onClick={() => onOpenFrame?.(frame.id)}
                    aria-label={`Open ${frame.vision?.title || 'frame'} at ${formatTime(frame.meeting_ms)}`}
                    className="relative w-[98px] shrink-0 overflow-hidden rounded-[5px] border-0 bg-[#0d0d14] p-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/70"
                  >
                    <img
                      src={api.frameImageUrl(frame)}
                      alt={frame.vision?.title || `Frame ${frame.id}`}
                      className="aspect-video w-full object-cover"
                      loading="lazy"
                    />
                    <span className="absolute bottom-0.5 right-0.5 rounded-sm bg-black/70 px-1 text-[6.8px] leading-3 text-white">
                      {formatTime(frame.meeting_ms)}
                    </span>
                  </button>
                  <div className="min-w-0 flex-1">
                    <h3 className="flex items-center gap-1.5 truncate text-[9.3px] font-semibold text-gray-100">
                      {frame.vision?.title || `Frame ${frame.seq}`}
                      <span className="shrink-0 text-[7px] font-medium text-accent-cyan">
                        Frame at {formatTime(frame.meeting_ms)}
                      </span>
                    </h3>
                    <p className="mt-0.5 line-clamp-2 text-[8.2px] leading-snug text-gray-500">
                      {frame.vision?.description
                        || frame.vision?.ocr_text?.replace(/\s+/g, ' ').slice(0, 160)
                        || 'Selected from the shared screen.'}
                    </p>
                  </div>
                </div>
              );
            }

            const segment = row.segment;
            const isPlaying = playingId === segment.id;
            const highlighted = highlightIds.includes(segment.id);
            return (
              <div
                key={segment.id}
                data-testid="segment-row"
                data-segment-id={segment.id}
                data-highlight={highlighted ? 'true' : 'false'}
                className={cn(
                  'grid grid-cols-[34px_minmax(0,1fr)] gap-1.5 rounded-md border border-transparent px-1 py-1 transition-colors',
                  highlighted
                    ? 'border-accent-purple/40 bg-accent-purple/[0.13] shadow-[0_0_18px_rgba(176,97,255,0.1)]'
                    : 'hover:bg-white/[0.028]',
                  isPlaying && 'border-accent-cyan/35 bg-accent-cyan/[0.08]',
                )}
              >
                <span className="pt-0.5 text-right text-[8px] tabular-nums text-gray-600">
                  {formatTime(segment.start_ms)}
                </span>
                <div className="min-w-0">
                  <div className="flex items-center gap-1.5">
                    <button
                      type="button"
                      onClick={() => onPlay(segment)}
                      aria-label={`${isPlaying ? 'Pause' : 'Play'} ${segment.speaker_name || 'speaker'} at ${formatTime(segment.start_ms)}`}
                      className="flex min-w-0 items-center gap-1.5 rounded text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
                    >
                      <span className="text-[9px] font-semibold text-accent-cyan">
                        {segment.speaker_name || 'Unknown'}
                      </span>
                      {segment.lang && (
                        <span className="rounded bg-white/5 px-1 text-[6.6px] uppercase tracking-[0.06em] leading-3 text-gray-500">
                          {segment.lang}
                        </span>
                      )}
                      {isPlaying
                        ? <Mic className="h-2.5 w-2.5 animate-pulse text-accent-cyan" />
                        : <Play className="h-2.5 w-2.5 text-accent-cyan/70 opacity-0 transition-opacity group-hover:opacity-100" />}
                    </button>
                    <span className={cn(
                      'ml-auto text-[7.5px] text-gray-600',
                      isPlaying && 'text-accent-cyan',
                    )}>
                      {isPlaying ? 'Playing' : ''}
                    </span>
                  </div>
                  <div className="space-y-0.5">
                    {scriptMode !== 'roman' && (
                      <p className="whitespace-pre-wrap text-[10.4px] leading-relaxed text-gray-200">
                        {segment.text || segment.text_roman}
                      </p>
                    )}
                    {scriptMode !== 'original' && segment.text_roman
                      && (scriptMode !== 'both' || segment.text_roman !== segment.text) && (
                      <p className={cn(
                        'whitespace-pre-wrap leading-relaxed',
                        scriptMode === 'both' ? 'text-[9px] text-gray-500' : 'text-[10.4px] text-gray-200',
                      )}>
                        {segment.text_roman}
                      </p>
                    )}
                  </div>
                </div>
              </div>
            );
          })}
          {rows.length === 0 && (
            <p className="py-6 text-center text-sm text-gray-500">No lines match this filter.</p>
          )}
        </div>
      )}
    </div>
  );
}
