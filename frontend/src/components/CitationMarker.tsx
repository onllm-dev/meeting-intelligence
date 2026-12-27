import { useEffect, useId, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { FileImage, MessageSquare, MessagesSquare } from 'lucide-react';
import { api, formatTime } from '../lib/api';
import { cn } from '../lib/utils';
import type { NoteSource } from '../types';

interface CitationMarkerProps {
  source: NoteSource;
  index: number;
  meetingId: string;
  onOpen: (source: NoteSource) => void;
  className?: string;
}

export function CitationMarker({
  source, index, meetingId, onOpen, className,
}: CitationMarkerProps) {
  const isFrame = source.kind === 'frame';
  const isChat = source.kind === 'chat';
  const time = isFrame || isChat ? source.meeting_ms ?? source.start_ms : source.start_ms;
  const label = isFrame
    ? `Frame at ${formatTime(time)}`
    : isChat
      ? `Chat from ${source.sender || 'a participant'} at ${formatTime(time)}`
      : `${source.speaker_name || 'Speaker'} at ${formatTime(time)}`;
  const [open, setOpen] = useState(false);
  const [position, setPosition] = useState<{ left: number; top: number } | null>(null);
  const anchorRef = useRef<HTMLButtonElement | null>(null);
  const tipRef = useRef<HTMLDivElement | null>(null);
  const tipId = useId();

  useEffect(() => {
    if (!open) {
      setPosition(null);
      return;
    }
    const place = () => {
      const anchor = anchorRef.current;
      const tip = tipRef.current;
      if (!anchor || !tip) return;
      const rect = anchor.getBoundingClientRect();
      const tipRect = tip.getBoundingClientRect();
      let left = rect.left + rect.width / 2 - tipRect.width / 2;
      left = Math.max(8, Math.min(window.innerWidth - tipRect.width - 8, left));
      let top = rect.top - tipRect.height - 8;
      if (top < 8) top = rect.bottom + 8;
      setPosition({ left, top });
    };
    place();
    window.addEventListener('scroll', place, true);
    window.addEventListener('resize', place);
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false);
    };
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('scroll', place, true);
      window.removeEventListener('resize', place);
      window.removeEventListener('keydown', onKey);
    };
  }, [open]);

  const popover = open ? createPortal(
    <div
      ref={tipRef}
      id={tipId}
      role="tooltip"
      data-testid="citation-preview"
      className="pointer-events-none fixed z-[120] w-64 rounded-lg border border-white/15 bg-[#15151e] p-2 shadow-[0_16px_44px_rgba(0,0,0,0.62)]"
      style={position
        ? { left: position.left, top: position.top }
        : { left: 0, top: 0, visibility: 'hidden' }}
    >
      <div className="mb-1.5 flex items-center gap-1.5 text-[9px] font-semibold uppercase tracking-widest text-accent-cyan">
        {isFrame ? <FileImage className="h-3 w-3" />
          : isChat ? <MessagesSquare className="h-3 w-3" />
            : <MessageSquare className="h-3 w-3" />}
        {isFrame ? 'Frame' : isChat ? 'Chat' : 'Transcript'} @ {formatTime(time)}
      </div>
      {isChat ? (
        <p className="text-[11px] leading-relaxed text-gray-200">
          <span className="font-semibold text-pink-200">{source.sender || 'A participant'}</span>
          {' '}
          {chatCommandText(source)}
        </p>
      ) : isFrame ? (
        <>
          <img
            src={api.frameImageUrlById(meetingId, source.id)}
            alt=""
            className="aspect-video w-full rounded border border-white/10 object-cover"
          />
          <p className="mt-1.5 text-[10px] leading-snug text-gray-200">
            {source.title || 'Shared screen'}
          </p>
        </>
      ) : (
        <p className="text-[11px] leading-relaxed text-gray-200">
          {source.text || 'Transcript text is unavailable for this line.'}
        </p>
      )}
      <p className="mt-1.5 text-[9px] text-gray-500">
        {sourceLabel(source)} - click to open split view
      </p>
    </div>,
    document.body,
  ) : null;

  return (
    <>
      <button
        ref={anchorRef}
        type="button"
        onClick={() => {
          setOpen(false);
          onOpen(source);
        }}
        onMouseEnter={() => setOpen(true)}
        onMouseLeave={() => setOpen(false)}
        onFocus={() => setOpen(true)}
        onBlur={() => setOpen(false)}
        aria-label={`Open ${label}`}
        aria-describedby={open ? tipId : undefined}
        data-testid="citation-marker"
        data-kind={source.kind}
        data-id={source.id}
        className={cn(
          'relative -top-1 inline-grid h-[14px] min-w-[14px] place-items-center rounded-[3px] border px-[3px] text-[8px] font-bold leading-none transition-colors',
          'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-purple/70',
          isFrame
            ? 'border-accent-cyan/25 bg-accent-cyan/10 text-accent-cyan hover:bg-accent-cyan/20'
            : isChat
              ? 'border-pink-300/30 bg-pink-400/10 text-pink-200 hover:bg-pink-400/20'
              : 'border-accent-purple/25 bg-accent-purple/15 text-[#d4b0ff] hover:bg-accent-purple/25',
          className,
        )}
      >
        {index}
      </button>
      {popover}
    </>
  );
}

function chatCommandText(source: NoteSource): string {
  const text = source.text?.trim();
  if (source.command === 'action') return `pinned an action: ${text || ''}`;
  if (source.command === 'screenshot') return 'asked to keep the shared screen';
  return text ? `bookmarked this moment: ${text}` : 'bookmarked this moment';
}

function sourceLabel(source: NoteSource): string {
  if (source.kind === 'chat') {
    return `Chat from ${source.sender || 'a participant'} at ${formatTime(source.meeting_ms ?? source.start_ms)}`;
  }
  if (source.kind === 'frame') {
    return `${source.title || 'Frame'} at ${formatTime(source.meeting_ms)}`;
  }
  return `${source.speaker_name || 'Speaker'} at ${formatTime(source.start_ms)}`;
}
