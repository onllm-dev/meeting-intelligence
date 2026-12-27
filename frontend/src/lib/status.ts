import type { Meeting } from '../types';

export type Tone = 'green' | 'cyan' | 'purple' | 'amber' | 'red' | 'gray';

export interface StatusDescription {
  label: string;
  tone: Tone;
  pulse: boolean;
}

const STAGE_LABELS: Record<string, string> = {
  p0: 'Preparing',
  p1: 'Segmenting speakers',
  p2: 'Transcribing',
  p3: 'Transliterating',
  p4: 'Aligning',
  p5: 'Finding cues',
  p6: 'Selecting frames',
  p7: 'Reading slides',
  p8: 'Writing notes',
  p9: 'Validating citations',
  publish: 'Publishing',
};

const BOT_LABELS: Record<string, string> = {
  starting: 'Starting',
  launching_browser: 'Starting',
  warming_profile: 'Starting',
  prejoin_loading: 'Joining',
  joining: 'Joining',
  admitted: 'Admitted',
  waiting_room: 'Waiting to be admitted',
  lobby: 'Waiting to be admitted',
  in_call: 'Recording',
  recording: 'Recording',
  joined: 'Recording',
  joined_call: 'Recording',
};

// Terminal bot outcomes. Each one gets a label and a sentence the meeting
// view renders verbatim, so a failed join never looks like a live call.
const BOT_FAILURES: Record<string, { label: string; reason: string }> = {
  blocked_by_google_guest_check: {
    label: 'Blocked by Google',
    reason: 'Google blocked the guest join. Ask the host to admit the bot or retry later.',
  },
  denied: {
    label: 'Join denied',
    reason: 'Someone in the call denied the bot. Ask the host to admit it and try again.',
  },
  lobby_timeout: {
    label: 'Lobby timed out',
    reason: 'The bot waited too long in the lobby and stopped. Ask the host to admit it sooner.',
  },
  meeting_not_started: {
    label: 'Meeting not started',
    reason: 'The meeting was not running. Ask the host to start it, then retry.',
  },
  crashed: {
    label: 'Bot crashed',
    reason: 'The bot crashed during the call. A partial recording may still be processable.',
  },
  unexpected_ui: {
    label: 'Meet UI changed',
    reason: 'The Meet page did not look the way the bot expected, so it stopped.',
  },
  bot_process_died: {
    label: 'Bot stopped',
    reason: 'The bot process stopped without writing a final state.',
  },
  no_recording: {
    label: 'No recording',
    reason: 'The bot left before a recording was found.',
  },
};

function failureKey(meeting: Meeting): string | null {
  const state = meeting.bot_state || '';
  if (BOT_FAILURES[state]) return state;
  const error = meeting.error || '';
  const found = Object.keys(BOT_FAILURES).find((key) => error === key || error.includes(key));
  return found || null;
}

export function stageLabel(stage: string | null | undefined): string {
  if (!stage) return 'Working';
  return STAGE_LABELS[stage] || stage;
}

export function describeStatus(meeting: Meeting | null | undefined): StatusDescription {
  if (!meeting) return { label: 'No meeting', tone: 'gray', pulse: false };
  const state = meeting.bot_state || '';
  switch (meeting.status) {
    case 'joining':
      return {
        label: BOT_LABELS[state] || 'Joining',
        tone: 'cyan',
        pulse: true,
      };
    case 'recording':
      return { label: 'Recording', tone: 'red', pulse: true };
    case 'recorded': {
      const partial = (meeting.error || '').startsWith('Partial recording')
        || state === 'bot_process_died';
      return {
        label: partial ? 'Partial recording' : 'Left',
        tone: 'amber',
        pulse: false,
      };
    }
    case 'queued':
      return { label: 'Queued', tone: 'purple', pulse: false };
    case 'processing':
      return {
        label: `Processing: ${stageLabel(meeting.stage)}`,
        tone: 'purple',
        pulse: true,
      };
    case 'ready':
      return { label: 'Ready', tone: 'green', pulse: false };
    case 'needs_review':
      return { label: 'Needs review', tone: 'amber', pulse: false };
    case 'failed': {
      const key = failureKey(meeting);
      return {
        label: key ? BOT_FAILURES[key].label : 'Failed',
        tone: 'red',
        pulse: false,
      };
    }
    case 'cancelled':
      return { label: 'Cancelled', tone: 'gray', pulse: false };
    default:
      return { label: meeting.status || 'Unknown', tone: 'gray', pulse: false };
  }
}

export function isBusy(meeting: Meeting | null | undefined): boolean {
  if (!meeting) return false;
  return ['joining', 'recording', 'queued', 'processing'].includes(meeting.status);
}

export function failureDetail(meeting: Meeting | null | undefined): string | null {
  if (!meeting || meeting.status !== 'failed') return null;
  const key = failureKey(meeting);
  if (key) return BOT_FAILURES[key].reason;
  if (meeting.error) return meeting.error;
  return 'The join failed before a call was recorded.';
}

export function groupMeetingsByDate(meetings: Meeting[]): { label: string; meetings: Meeting[] }[] {
  const groups = new Map<string, Meeting[]>();
  for (const meeting of meetings) {
    const date = new Date(meeting.created_at);
    const key = Number.isNaN(date.getTime())
      ? 'Unknown date'
      : date.toLocaleDateString(undefined, { year: 'numeric', month: 'long', day: 'numeric' });
    const bucket = groups.get(key) || [];
    bucket.push(meeting);
    groups.set(key, bucket);
  }
  return Array.from(groups, ([label, items]) => ({ label, meetings: items }));
}

export function noteStatusKey(kind: string, text: string): string {
  return `${kind}|${text.replace(/\s+/g, ' ').trim().toLowerCase()}`;
}
