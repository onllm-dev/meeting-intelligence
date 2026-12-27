import { Cloud, Loader2, RefreshCw, Share2, ShieldCheck, Trash2, Users } from 'lucide-react';
import { cn } from '../lib/utils';
import { describeStatus } from '../lib/status';
import { StatusBadge } from './StatusBadge';
import type { Meeting } from '../types';

interface MeetingHeaderProps {
  meeting: Meeting;
  segmentCount: number;
  noteCount: number;
  durationMs: number | null;
  reprocessing: boolean;
  onReprocess: () => void;
  onDelete: () => void;
  onShare: () => void;
}

function formatDateTime(value: string | null | undefined): string {
  if (!value) return 'Unknown date';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return 'Unknown date';
  return date.toLocaleString(undefined, {
    day: '2-digit', month: 'short', year: 'numeric',
    hour: '2-digit', minute: '2-digit',
  });
}

function formatClock(ms: number | null): string {
  if (!ms || ms <= 0) return '0m 00s';
  const total = Math.round(ms / 1000);
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return `${minutes}m ${seconds.toString().padStart(2, '0')}s`;
}

export function MeetingHeader({
  meeting, segmentCount, noteCount, durationMs,
  reprocessing, onReprocess, onDelete, onShare,
}: MeetingHeaderProps) {
  const status = describeStatus(meeting);
  const readOnly = Boolean(meeting.read_only);
  const participants = Object.values(meeting.participants || {}).filter(Boolean);
  const visionCloud = Boolean(meeting.providers?.vision?.cloud);
  const notesCloud = Boolean(meeting.providers?.notes?.cloud);
  const cloud = visionCloud || notesCloud;
  const providerText = [
    meeting.providers?.vision?.model ? `vision ${meeting.providers.vision.model}` : null,
    meeting.providers?.notes?.model ? `notes ${meeting.providers.notes.model}` : null,
  ].filter(Boolean).join(', ');
  const lines = segmentCount || meeting.counts?.segments || 0;
  const canReprocess = Boolean(meeting.recording_path) && !readOnly
    && !['joining', 'recording', 'queued', 'processing'].includes(meeting.status);
  const canShare = !readOnly && Boolean(meeting.recording_path) && meeting.status === 'ready';

  return (
    <header
      className="mb-2.5 flex flex-wrap items-center gap-2 border-b border-white/[0.045] pb-2.5"
      data-testid="meeting-header"
    >
      <h2 className="truncate text-base font-semibold tracking-tight text-white">
        {meeting.title || meeting.meeting_code || 'Meeting'}
      </h2>
      <StatusBadge
        label={status.label}
        tone={status.tone}
        pulse={status.pulse}
        testId="meeting-status"
      />

      <span className="flex items-center gap-1.5 text-[9.5px] text-gray-500">
        <span>{formatDateTime(meeting.joined_at || meeting.created_at)}</span>
        <span className="text-gray-700">/</span>
        <span>{formatClock(durationMs || meeting.duration_ms || null)}</span>
        <span className="text-gray-700">/</span>
        <span>{lines} lines</span>
      </span>

      {participants.length > 0 && (
        <span className="flex items-center gap-1.5">
          <span className="flex" aria-hidden="true">
            {participants.slice(0, 4).map((name, index) => (
              <span
                key={`${name}-${index}`}
                className={cn(
                  'grid h-[17px] w-[17px] place-items-center rounded-full border-[1.5px] border-[#0a0a0f] text-[7.5px] font-bold',
                  index % 2 === 0
                    ? 'bg-accent-cyan/15 text-accent-cyan'
                    : 'bg-accent-purple/20 text-[#d3b0ff]',
                  index > 0 && '-ml-1',
                )}
                title={name}
              >
                {name.trim().charAt(0).toUpperCase()}
              </span>
            ))}
          </span>
          <span className="max-w-[160px] truncate text-[9.5px] text-gray-500">
            {participants.slice(0, 4).join(', ')}
          </span>
        </span>
      )}

      <div className="ml-auto flex flex-wrap items-center gap-2">
        <span
          data-testid="provider-indicator"
          title={providerText || 'No model has run yet'}
          className={cn(
            'inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[9px] font-semibold',
            cloud
              ? 'border-amber-500/20 bg-amber-500/[0.06] text-amber-400'
              : 'border-green-500/20 bg-green-500/[0.06] text-green-400',
          )}
        >
          {cloud ? <Cloud className="h-3 w-3" /> : <ShieldCheck className="h-3 w-3" />}
          {cloud ? 'Cloud vision and notes' : 'Local only'}
        </span>
        {readOnly && meeting.shared_by && (
          <span
            data-testid="shared-badge"
            className="inline-flex items-center gap-1 rounded-full border border-accent-cyan/25 bg-accent-cyan/[0.07] px-2 py-0.5 text-[9px] font-semibold text-accent-cyan"
          >
            <Users className="h-3 w-3" aria-hidden="true" />
            Shared by {meeting.shared_by}
          </span>
        )}
        <span className="text-[9.5px] text-gray-500">{noteCount} notes</span>
        {!readOnly && (
          <button
            type="button"
            onClick={onShare}
            disabled={!canShare}
            title={canShare ? 'Export as .mtg file' : 'Process this meeting before sharing'}
            aria-label="Share meeting as an encrypted .mtg file"
            data-testid="share-button"
            className="flex h-7 items-center gap-1.5 rounded-md border border-white/10 bg-white/[0.04] px-2 text-[10px] text-gray-300 transition-colors hover:bg-white/[0.085] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60 disabled:cursor-not-allowed disabled:opacity-40"
          >
            <Share2 className="h-3.5 w-3.5" aria-hidden="true" />
            Share
          </button>
        )}
        {!readOnly && (
          <button
            type="button"
            onClick={onReprocess}
            disabled={reprocessing || !canReprocess}
            aria-label="Reprocess recording"
            data-testid="reprocess-button"
            className="flex h-7 w-7 items-center justify-center rounded-md text-gray-500 transition-colors hover:bg-white/[0.06] hover:text-gray-200 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60 disabled:opacity-30"
          >
            {reprocessing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
          </button>
        )}
        <button
          type="button"
          onClick={onDelete}
          aria-label="Delete meeting"
          data-testid="delete-button"
          className="flex h-7 w-7 items-center justify-center rounded-md text-gray-500 transition-colors hover:bg-red-500/15 hover:text-red-400 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-red-400/60"
        >
          <Trash2 className="h-3.5 w-3.5" />
        </button>
      </div>
    </header>
  );
}
