import { FileImage, Quote } from 'lucide-react';
import { api, formatTime } from '../lib/api';
import type { Frame, NoteSource } from '../types';

interface FramesPaneProps {
  frames: Frame[];
  loading: boolean;
  error: string | null;
  onOpenFrame: (frameId: string | null) => void;
  onOpenSource: (source: NoteSource) => void;
}

function visionTitle(frame: Frame): string {
  return frame.vision?.title || `Frame ${frame.id}`;
}

export function FramesPane({
  frames, loading, error, onOpenFrame, onOpenSource,
}: FramesPaneProps) {
  if (loading) {
    return (
      <div className="glass-panel grid grid-cols-2 gap-4 p-5 md:grid-cols-3" data-testid="frames-loading">
        {[1, 2, 3, 4].map((index) => (
          <div key={index} className="aspect-video animate-pulse rounded-xl bg-white/5" />
        ))}
      </div>
    );
  }
  if (error) {
    return (
      <div className="glass-panel p-5 text-sm text-red-400" data-testid="frames-error">{error}</div>
    );
  }
  if (frames.length === 0) {
    return (
      <div className="glass-panel p-8 text-center text-sm text-gray-500" data-testid="frames-empty">
        No frames were selected. Frames come from the shared screen when a cue or slide change points at it.
      </div>
    );
  }

  return (
    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-3" data-testid="frames-pane">
      {frames.map((frame) => (
        <div
          key={frame.id}
          data-testid="frame-card"
          data-frame-id={frame.id}
          className="glass-panel overflow-hidden"
        >
          <button
            type="button"
            onClick={() => onOpenFrame(frame.id)}
            aria-label={`Open ${visionTitle(frame)}`}
            className="block w-full focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-purple/50"
          >
            <img
              src={api.frameImageUrl(frame)}
              alt={visionTitle(frame)}
              className="aspect-video w-full object-cover"
              loading="lazy"
            />
          </button>
          <div className="space-y-2 p-3">
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs font-semibold text-white">{visionTitle(frame)}</span>
              <span className="text-[10px] uppercase tracking-wider text-gray-500">
                {formatTime(frame.meeting_ms)}
              </span>
            </div>
            {frame.vision?.description && (
              <p className="line-clamp-2 text-xs leading-relaxed text-gray-400">
                {frame.vision.description}
              </p>
            )}
            <div className="flex flex-wrap gap-1">
              {frame.reasons.map((reason) => (
                <span
                  key={reason}
                  className="rounded-full border border-white/10 bg-white/5 px-2 py-0.5 text-[9px] uppercase tracking-wider text-gray-400"
                >
                  {reason.replaceAll('_', ' ')}
                </span>
              ))}
            </div>
            {frame.cited_in_notes.length > 0 && (
              <div className="flex flex-wrap items-center gap-1.5 border-t border-white/5 pt-2">
                <Quote className="h-3 w-3 text-accent-purple" />
                {frame.cited_in_notes.map((note) => (
                  <button
                    key={note.id}
                    type="button"
                    onClick={() => onOpenSource({ id: note.id, kind: 'note', text: note.text })}
                    className="max-w-full truncate text-[10px] text-accent-purple/80 hover:text-accent-purple focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60"
                    title={note.text}
                  >
                    {note.text.slice(0, 48)}
                  </button>
                ))}
              </div>
            )}
            <button
              type="button"
              onClick={() => onOpenFrame(frame.id)}
              className="flex items-center gap-1 text-[10px] text-gray-500 transition-colors hover:text-accent-cyan focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
            >
              <FileImage className="h-3 w-3" />
              Open frame
            </button>
          </div>
        </div>
      ))}
    </div>
  );
}
