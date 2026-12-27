export interface Speaker {
  id: string;
  meeting_id: string;
  participant_id?: string | null;
  display_name: string;
  track_ids?: string[];
  is_bot?: number;
  source?: string | null;
}

export interface Job {
  id: string;
  meeting_id: string;
  stage: string;
  status: 'pending' | 'running' | 'done' | 'failed' | 'skipped' | string;
  attempts?: number;
  started_at?: string | null;
  ended_at?: string | null;
  error?: string | null;
  checkpoint?: Record<string, unknown>;
}

export interface ProviderInfo {
  provider: string | null;
  model: string | null;
  cloud: boolean;
}

export interface Meeting {
  id: string;
  meeting_code?: string | null;
  title?: string | null;
  created_at: string;
  joined_at?: string | null;
  ended_at?: string | null;
  duration_ms?: number | null;
  recording_path?: string | null;
  status: string;
  stage?: string | null;
  pipeline_version?: string | null;
  bot_state?: string | null;
  leave_reason?: string | null;
  agent_name?: string | null;
  source?: string | null;
  shared_by?: string | null;
  read_only?: boolean;
  imported_from?: string | null;
  error?: string | null;
  participants: Record<string, string>;
  counts: Record<string, number>;
  speakers?: Speaker[];
  jobs?: Job[];
  providers?: { vision: ProviderInfo | null; notes: ProviderInfo | null };
}

export interface Segment {
  id: string;
  meeting_id: string;
  speaker_id?: string | null;
  speaker_name?: string | null;
  track_id?: string | null;
  start_ms: number;
  end_ms: number;
  lang?: string | null;
  script?: string | null;
  text?: string | null;
  text_roman?: string | null;
  speaker_source?: string | null;
  sample_offset?: number | null;
  sample_count?: number | null;
}

export interface NoteSource {
  id: string;
  // 'chat' is a command a participant typed in the meeting chat (c_ ids).
  kind: 'segment' | 'frame' | 'chat' | string;
  sender?: string | null;
  command?: 'bookmark' | 'action' | 'screenshot' | string | null;
  speaker_name?: string | null;
  speaker_id?: string | null;
  start_ms?: number | null;
  end_ms?: number | null;
  meeting_ms?: number | null;
  lang?: string | null;
  text?: string | null;
  title?: string | null;
  ocr_text?: string | null;
  screen_type?: string | null;
  path?: string | null;
}

export interface NoteClaim {
  text: string;
  owner?: string | null;
  due?: string | null;
  citations: string[];
  sources?: NoteSource[];
  // Pinned from the meeting chat with "ollie action:", verbatim.
  pinned?: boolean;
  pinned_by?: string | null;
  chat_id?: string | null;
}

export interface Highlight {
  kind: 'bookmark' | 'screenshot' | string;
  text: string;
  sender?: string | null;
  meeting_ms: number;
  chat_id: string;
  frame_id?: string | null;
  citations: string[];
  sources?: NoteSource[];
}

export interface TopicClaim {
  title: string;
  start_ms: number;
  end_ms: number;
  summary?: string;
  citations: string[];
  sources?: NoteSource[];
}

export interface ScreenInsightGroup {
  frame_id: string;
  title?: string | null;
  insights: NoteClaim[];
}

export interface Notes {
  schema_version?: number;
  meeting_id?: string;
  model?: string;
  provider?: string;
  summary: NoteClaim[];
  decisions: NoteClaim[];
  action_items: NoteClaim[];
  topics: TopicClaim[];
  screen_insights: ScreenInsightGroup[];
  // Absent on notes published before chat commands.
  highlights?: Highlight[];
}

export interface NoteItem {
  id: string;
  meeting_id: string;
  note_version?: number;
  kind: 'summary' | 'decision' | 'action_item' | 'topic' | 'screen_insight' | 'highlight' | string;
  text: string;
  owner?: string | null;
  due?: string | null;
  citations: { ids?: string[]; sources?: NoteSource[] };
  status: 'pending' | 'confirmed' | 'dismissed' | 'edited' | string;
  sort?: number;
}

export interface Vision {
  frame_id: string;
  model?: string | null;
  title?: string | null;
  screen_type?: string | null;
  ocr_text?: string | null;
  description?: string | null;
  confidence?: number | null;
  latency_ms?: number | null;
  structured?: Record<string, unknown>;
}

export interface Frame {
  id: string;
  meeting_id: string;
  seq: number;
  path: string;
  timestamp_ms?: number | null;
  meeting_ms?: number | null;
  width?: number | null;
  height?: number | null;
  source?: string | null;
  score?: number | null;
  reasons: string[];
  image_url: string;
  vision?: Vision | null;
  cited_in_notes: { id: string; kind: string; text: string }[];
}

export interface SearchResult {
  segment_id: string;
  meeting_id: string;
  meeting_title?: string | null;
  speaker_name?: string | null;
  start_ms: number;
  end_ms: number;
  lang?: string | null;
  script?: string | null;
  text?: string | null;
  text_roman?: string | null;
  snippet: string;
  matched_in: 'text' | 'text_roman' | string;
}

export interface OllieStatus {
  bot: {
    running: boolean;
    state?: string | null;
    status?: string | null;
    leave_reason?: string | null;
    meeting_id?: string | null;
    meeting_code?: string | null;
    recording_path?: string | null;
  };
  active_meeting: Meeting | null;
  last_error: string | null;
}

export interface NotesResponse {
  meeting_id: string;
  notes: Notes | null;
  items: NoteItem[];
  providers: { vision: ProviderInfo | null; notes: ProviderInfo | null };
}

export interface TimelineInterval {
  start_ms: number;
  end_ms: number;
}

export interface TimelineSpeaker {
  id: string;
  name: string;
  is_bot?: boolean;
  intervals: TimelineInterval[];
}

export interface TimelineScreenshare {
  start_ms: number;
  end_ms: number;
  participant_id?: string | null;
  name?: string | null;
  stop_missing?: boolean;
}

export interface TimelineFrame {
  id: string;
  seq?: number | null;
  meeting_ms: number | null;
  title?: string | null;
  screen_type?: string | null;
  image_url: string;
}

export interface TimelineMarker {
  kind: 'decision' | 'action_item' | 'highlight' | string;
  note_id: string;
  text: string;
  owner?: string | null;
  due?: string | null;
  status?: string | null;
  at_ms: number;
}

export interface TimelineData {
  meeting_id: string;
  duration_ms: number;
  speakers: TimelineSpeaker[];
  screenshare: TimelineScreenshare[];
  has_screenshare: boolean;
  frames: TimelineFrame[];
  markers: TimelineMarker[];
  speech_ms: number;
  segment_count: number;
  frame_count: number;
}

export interface SetupCheck {
  id: string;
  label: string;
  status: 'ok' | 'warn' | 'fail';
  detail: string;
  fix?: string;
}

export interface SetupChecksResponse {
  checks: SetupCheck[];
  providers?: { vision: string; notes: string };
}

export type TabKey = 'notes' | 'transcript' | 'frames' | 'search';
export type ScriptMode = 'original' | 'roman' | 'both';
export type ViewMode = 'brief' | 'full' | 'split';
