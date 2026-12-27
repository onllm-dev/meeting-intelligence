import { useEffect, useRef } from 'react';
import { FileImage, X } from 'lucide-react';
import { api, formatTime } from '../lib/api';
import { cn } from '../lib/utils';
import type { Frame } from '../types';

interface FrameLightboxProps {
  frame: Frame | null;
  onClose: () => void;
}

export function FrameLightbox({ frame, onClose }: FrameLightboxProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const closeRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (frame && !dialog.open) {
      dialog.showModal();
      closeRef.current?.focus();
    }
    if (!frame && dialog.open) dialog.close();
  }, [frame]);

  if (!frame) return null;

  return (
    <dialog
      ref={dialogRef}
      aria-label="Frame preview"
      data-testid="frame-lightbox"
      className={cn(
        'm-auto max-h-[92vh] w-full max-w-5xl bg-transparent p-0 backdrop:bg-black/80',
        'focus:outline-none focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-purple/60',
      )}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      onClick={(event) => {
        if (event.target === dialogRef.current) onClose();
      }}
    >
      <div className="relative overflow-hidden rounded-xl border border-white/10 bg-[#0a0a0f] shadow-2xl">
        <button
          ref={closeRef}
          type="button"
          onClick={onClose}
          data-testid="frame-close"
          aria-label="Close frame"
          className="absolute right-3 top-3 z-10 rounded-lg bg-black/60 p-1.5 text-gray-300 transition-colors hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-purple/60"
        >
          <X className="h-5 w-5" />
        </button>
        <img
          src={api.frameImageUrl(frame)}
          alt={frame.vision?.title || `Frame ${frame.id}`}
          className="max-h-[70vh] w-full object-contain"
        />
        <div className="max-h-[28vh] space-y-2 overflow-y-auto border-t border-white/10 p-4">
          <div className="flex flex-wrap items-center gap-3">
            <FileImage className="h-4 w-4 text-accent-cyan" />
            <h3 className="text-sm font-semibold text-white">
              {frame.vision?.title || `Frame ${frame.id}`}
            </h3>
            <span className="text-xs text-gray-500">{formatTime(frame.meeting_ms)}</span>
            {frame.vision?.screen_type && (
              <span className="rounded bg-white/5 px-1.5 py-0.5 text-[9px] uppercase tracking-wider text-gray-400">
                {frame.vision.screen_type}
              </span>
            )}
          </div>
          {frame.vision?.description && (
            <p className="text-xs leading-relaxed text-gray-300">{frame.vision.description}</p>
          )}
          {frame.vision?.ocr_text && (
            <pre className={cn(
              'max-h-32 overflow-y-auto whitespace-pre-wrap rounded-lg border border-white/5 bg-black/40 p-2',
              'font-sans text-[11px] leading-relaxed text-gray-400',
            )}>
              {frame.vision.ocr_text}
            </pre>
          )}
          <div className="flex flex-wrap gap-1.5">
            {frame.reasons.map((reason) => (
              <span key={reason} className="rounded-full bg-accent-purple/10 px-2 py-0.5 text-[10px] text-accent-purple">
                {reason.replaceAll('_', ' ')}
              </span>
            ))}
          </div>
        </div>
      </div>
    </dialog>
  );
}
