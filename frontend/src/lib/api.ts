import type {
  Frame,
  Job,
  Meeting,
  NotesResponse,
  OllieStatus,
  SearchResult,
  Segment,
  SetupChecksResponse,
  TimelineData,
} from '../types';

export const API_BASE: string = import.meta.env.VITE_API_BASE || 'http://localhost:7461';

export class ApiError extends Error {
  code: string;
  constructor(code: string, message: string) {
    super(message);
    this.code = code;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  // Data layer only; empty and error states are rendered by the callers.
  // ui-craft-detect-ignore-next-line
  const response = await fetch(`${API_BASE}${path}`, {
    headers: init?.body ? { 'Content-Type': 'application/json' } : undefined,
    ...init,
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = payload?.error || {};
    throw new ApiError(
      error.code || `http_${response.status}`,
      error.message || `Request failed (${response.status})`,
    );
  }
  return payload as T;
}

export const api = {
  base: API_BASE,

  meetings(): Promise<{ meetings: Meeting[] }> {
    return request('/api/meetings');
  },

  meeting(id: string): Promise<Meeting> {
    return request(`/api/meetings/${encodeURIComponent(id)}`);
  },

  transcript(id: string, params: { q?: string; speaker?: string; script?: string } = {}) {
    const query = new URLSearchParams();
    if (params.q) query.set('q', params.q);
    if (params.speaker) query.set('speaker', params.speaker);
    if (params.script) query.set('script', params.script);
    query.set('limit', '500');
    return request<{ meeting_id: string; total: number; segments: Segment[] }>(
      `/api/meetings/${encodeURIComponent(id)}/transcript?${query.toString()}`,
    );
  },

  frames(id: string): Promise<{ meeting_id: string; frames: Frame[] }> {
    return request(`/api/meetings/${encodeURIComponent(id)}/frames`);
  },

  notes(id: string): Promise<NotesResponse> {
    return request(`/api/meetings/${encodeURIComponent(id)}/notes`);
  },

  timeline(id: string): Promise<TimelineData> {
    return request(`/api/meetings/${encodeURIComponent(id)}/timeline`);
  },

  jobs(id: string): Promise<{ meeting_id: string; jobs: Job[] }> {
    return request(`/api/meetings/${encodeURIComponent(id)}/jobs`);
  },

  search(q: string, meetingId?: string | null): Promise<{ query: string; results: SearchResult[] }> {
    const query = new URLSearchParams({ q });
    if (meetingId) query.set('meeting_id', meetingId);
    return request(`/api/search?${query.toString()}`);
  },

  settings(): Promise<{
    agent_name?: string;
    user_name?: string;
    storage_path?: string;
    onboarded?: number;
  } & Record<string, unknown>> {
    return request('/api/settings');
  },

  setupChecks(refresh = false): Promise<SetupChecksResponse> {
    return request(`/api/setup/checks${refresh ? '?refresh=true' : ''}`);
  },

  setupKeys(body: {
    minimax?: string;
    deepseek?: string;
    use_local?: boolean;
  }): Promise<{ ok: boolean; updated: string[] }> {
    return request('/api/setup/keys', {
      method: 'POST',
      body: JSON.stringify(body),
    });
  },

  setupTest(provider: 'minimax' | 'deepseek'): Promise<{
    provider: string;
    ok: boolean;
    error?: string;
    model?: string;
  }> {
    return request(`/api/setup/test/${provider}`, { method: 'POST' });
  },

  join(meetingUrl: string): Promise<{ meeting_id: string; status: string }> {
    return request('/api/ollie/join', {
      method: 'POST',
      body: JSON.stringify({ meeting_url: meetingUrl }),
    });
  },

  status(): Promise<OllieStatus> {
    return request('/api/ollie/status');
  },

  leave(id: string): Promise<{ meeting_id: string; status: string }> {
    return request(`/api/meetings/${encodeURIComponent(id)}/leave`, { method: 'POST' });
  },

  process(id: string, fromStage?: string): Promise<{ meeting_id: string; status: string; queued: boolean }> {
    return request(`/api/meetings/${encodeURIComponent(id)}/process`, {
      method: 'POST',
      body: JSON.stringify(fromStage ? { from_stage: fromStage } : {}),
    });
  },

  importRecording(recordingPath: string): Promise<Meeting> {
    return request('/api/meetings/import', {
      method: 'POST',
      body: JSON.stringify({ recording_path: recordingPath }),
    });
  },

  async exportMeeting(id: string, password: string): Promise<{ blob: Blob; filename: string }> {
    const response = await fetch(
      `${API_BASE}/api/meetings/${encodeURIComponent(id)}/export`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password }),
      },
    );
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new ApiError(
        payload?.error?.code || `http_${response.status}`,
        payload?.error?.message || `Export failed (${response.status})`,
      );
    }
    const disposition = response.headers.get('content-disposition') || '';
    const match = /filename\*?=(?:UTF-8''|")?([^";]+)/i.exec(disposition);
    const filename = match
      ? decodeURIComponent(match[1].replace(/"/g, '').trim())
      : 'meeting.mtg';
    return { blob: await response.blob(), filename };
  },

  async importMtg(
    file: File,
    password: string,
    replace = false,
  ): Promise<{ meeting_id: string; replaced: boolean; shared_by: string }> {
    const form = new FormData();
    form.append('file', file);
    form.append('password', password);
    form.append('replace', replace ? 'true' : 'false');
    const response = await fetch(`${API_BASE}/api/import/mtg`, {
      method: 'POST',
      body: form,
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new ApiError(
        payload?.error?.code || `http_${response.status}`,
        payload?.error?.message || `Import failed (${response.status})`,
      );
    }
    return payload;
  },

  updateSettings(fields: Record<string, unknown>): Promise<Record<string, unknown>> {
    return request('/api/settings', {
      method: 'POST',
      body: JSON.stringify(fields),
    });
  },

  updateNoteItem(itemId: string, status: string): Promise<{ id: string; status: string }> {
    return request(`/api/note-items/${encodeURIComponent(itemId)}`, {
      method: 'PATCH',
      body: JSON.stringify({ status }),
    });
  },

  audioUrl(meetingId: string, segmentId: string): string {
    return `${API_BASE}/api/meetings/${encodeURIComponent(meetingId)}/segments/${encodeURIComponent(segmentId)}/audio`;
  },

  frameImageUrl(frame: Frame): string {
    if (/^https?:\/\//.test(frame.image_url)) return frame.image_url;
    return `${API_BASE}${frame.image_url}`;
  },

  frameImageUrlById(meetingId: string, frameId: string): string {
    return `${API_BASE}/api/frames/${encodeURIComponent(frameId)}/image?meeting_id=${encodeURIComponent(meetingId)}`;
  },
};

export function formatTime(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || Number.isNaN(ms)) return '0:00';
  const total = Math.max(0, Math.floor(ms / 1000));
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return `${minutes}:${seconds.toString().padStart(2, '0')}`;
}

export function formatDuration(ms: number | null | undefined): string {
  if (!ms) return '';
  const minutes = Math.round(ms / 60000);
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  return `${hours}h ${minutes % 60}m`;
}

export function normalizeText(value: string): string {
  return value.replace(/\s+/g, ' ').trim().toLowerCase();
}
