import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle, CalendarDays, FolderGit2, Video,
} from 'lucide-react';
import { api, formatDuration } from './lib/api';
import { segmentNear } from './lib/notes';
import { describeStatus, failureDetail, groupMeetingsByDate, isBusy } from './lib/status';
import { cn } from './lib/utils';
import { BriefView } from './components/BriefView';
import { ConfirmModal } from './components/ConfirmModal';
import { FrameLightbox } from './components/FrameLightbox';
import { FramesPane } from './components/FramesPane';
import { JoinBox } from './components/JoinBox';
import { MeetingHeader } from './components/MeetingHeader';
import { NotesGroups } from './components/NotesGroups';
import { OnboardingWizard } from './components/OnboardingWizard';
import { PipelineProgress } from './components/PipelineProgress';
import { SearchPane } from './components/SearchPane';
import { SettingsModal } from './components/SettingsModal';
import { ShareModal } from './components/ShareModal';
import { Sidebar } from './components/Sidebar';
import { StatusBadge } from './components/StatusBadge';
import { Timeline } from './components/Timeline';
import { TranscriptPane } from './components/TranscriptPane';
import type {
  Frame,
  Meeting,
  NoteItem,
  NoteSource,
  Notes,
  OllieStatus,
  ScriptMode,
  SearchResult,
  Segment,
  TabKey,
  TimelineData,
  ViewMode,
} from './types';

const TABS: { key: TabKey; label: string }[] = [
  { key: 'notes', label: 'Notes' },
  { key: 'transcript', label: 'Transcript' },
  { key: 'frames', label: 'Frames' },
  { key: 'search', label: 'Search' },
];

const TIMELINE_STORAGE_KEY = 'ollie.timeline.expanded';

function message(error: unknown, fallback: string): string {
  if (error instanceof Error) return error.message;
  return fallback;
}

function readParam(name: string): string | null {
  return new URLSearchParams(window.location.search).get(name);
}

function initialTab(): TabKey {
  const value = readParam('tab');
  if (value === 'transcript' || value === 'frames' || value === 'search') return value;
  return 'notes';
}

function initialView(): ViewMode {
  const value = readParam('view');
  if (value === 'split' || value === 'full') return value;
  return 'brief';
}

function initialTimelineExpanded(): boolean {
  try {
    return window.localStorage.getItem(TIMELINE_STORAGE_KEY) === 'true';
  } catch {
    return false;
  }
}

function formatGenerated(value: string | null | undefined): string | null {
  if (!value) return null;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return null;
  return date.toLocaleString(undefined, {
    day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit',
  });
}

export default function App() {
  const [meetings, setMeetings] = useState<Meeting[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(() => readParam('meeting'));
  const [detail, setDetail] = useState<Meeting | null>(null);
  const [status, setStatus] = useState<OllieStatus | null>(null);
  const [tab, setTab] = useState<TabKey>(initialTab);
  const [view, setView] = useState<ViewMode>(initialView);
  const [cite, setCite] = useState<string | null>(() => readParam('cite'));
  const [focusedNoteId, setFocusedNoteId] = useState<string | null>(() => readParam('note'));

  const [segments, setSegments] = useState<Segment[]>([]);
  const [frames, setFrames] = useState<Frame[]>([]);
  const [notes, setNotes] = useState<Notes | null>(null);
  const [noteItems, setNoteItems] = useState<NoteItem[]>([]);
  const [scriptMode, setScriptMode] = useState<ScriptMode>('both');
  const [timeline, setTimeline] = useState<TimelineData | null>(null);
  const [timelineExpanded, setTimelineExpanded] = useState<boolean>(initialTimelineExpanded);

  const [loadingList, setLoadingList] = useState(false);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [loadingTranscript, setLoadingTranscript] = useState(false);
  const [loadingFrames, setLoadingFrames] = useState(false);
  const [loadingNotes, setLoadingNotes] = useState(false);
  const [loadingTimeline, setLoadingTimeline] = useState(false);
  const [listError, setListError] = useState<string | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [transcriptError, setTranscriptError] = useState<string | null>(null);
  const [framesError, setFramesError] = useState<string | null>(null);
  const [notesError, setNotesError] = useState<string | null>(null);
  const [timelineError, setTimelineError] = useState<string | null>(null);

  const [joining, setJoining] = useState(false);
  const [joinError, setJoinError] = useState<string | null>(null);
  const [leaving, setLeaving] = useState(false);
  const [importing, setImporting] = useState(false);
  const [importError, setImportError] = useState<string | null>(null);
  const [importNotice, setImportNotice] = useState<string | null>(null);
  const [reprocessing, setReprocessing] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  const [highlightId, setHighlightId] = useState<string | null>(null);
  const [openFrameId, setOpenFrameId] = useState<string | null>(null);
  const [playingId, setPlayingId] = useState<string | null>(null);
  const [timelineMs, setTimelineMs] = useState<number | null>(null);
  const [timelinePlaying, setTimelinePlaying] = useState(false);
  const [pendingJump, setPendingJump] = useState<{ meetingId: string; segmentId: string } | null>(null);
  const [searchQuery, setSearchQuery] = useState('');
  const [searchScope, setSearchScope] = useState<'meeting' | 'all'>('meeting');
  const [searchResults, setSearchResults] = useState<SearchResult[]>([]);
  const [searchLoading, setSearchLoading] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [hasSearched, setHasSearched] = useState(false);

  const [settingsOpen, setSettingsOpen] = useState(false);
  const [shareOpen, setShareOpen] = useState(false);
  const [onboardingOpen, setOnboardingOpen] = useState(false);
  const [settingsLoaded, setSettingsLoaded] = useState(false);
  const [onboarded, setOnboarded] = useState(0);
  const [agentName, setAgentName] = useState('Notetaker');
  const [userName, setUserName] = useState('');
  const [deleteId, setDeleteId] = useState<string | null>(null);

  const audioRef = useRef<HTMLAudioElement | null>(null);
  const timelineAudioRef = useRef<HTMLAudioElement | null>(null);

  const loadMeetings = useCallback(async () => {
    setLoadingList(true);
    setListError(null);
    try {
      const data = await api.meetings();
      setMeetings(data.meetings || []);
    } catch (error) {
      setListError(message(error, 'Failed to load meetings'));
    } finally {
      setLoadingList(false);
    }
  }, []);

  const loadStatus = useCallback(async () => {
    try {
      setStatus(await api.status());
    } catch {
      // The bot status is optional; the meeting list still renders.
    }
  }, []);

  const loadSettings = useCallback(async () => {
    try {
      const settings = await api.settings();
      if (typeof settings.agent_name === 'string' && settings.agent_name.trim()) {
        setAgentName(settings.agent_name.trim());
      }
      if (typeof settings.user_name === 'string') {
        setUserName(settings.user_name.trim());
      }
      setOnboarded(Number(settings.onboarded) === 1 ? 1 : 0);
    } catch {
      // Keep the default label; settings are cosmetic for the rest of the UI.
      // The wizard still shows because first-run cannot be confirmed.
      setOnboarded(0);
    } finally {
      setSettingsLoaded(true);
    }
  }, []);

  const loadSelected = useCallback(async (id: string, options?: { silent?: boolean }) => {
    const silent = options?.silent === true;
    if (!silent) {
      setLoadingDetail(true);
      setLoadingTranscript(true);
      setLoadingFrames(true);
      setLoadingNotes(true);
      setLoadingTimeline(true);
      setDetailError(null);
      setTranscriptError(null);
      setFramesError(null);
      setNotesError(null);
      setTimelineError(null);
    }
    const [meetingResult, transcriptResult, framesResult, notesResult, timelineResult] = await Promise.allSettled([
      api.meeting(id),
      api.transcript(id),
      api.frames(id),
      api.notes(id),
      api.timeline(id),
    ]);
    if (meetingResult.status === 'fulfilled') setDetail(meetingResult.value);
    else setDetailError(message(meetingResult.reason, 'Failed to load meeting'));
    if (transcriptResult.status === 'fulfilled') setSegments(transcriptResult.value.segments || []);
    else {
      setSegments([]);
      setTranscriptError(message(transcriptResult.reason, 'Failed to load transcript'));
    }
    if (framesResult.status === 'fulfilled') setFrames(framesResult.value.frames || []);
    else {
      setFrames([]);
      setFramesError(message(framesResult.reason, 'Failed to load frames'));
    }
    if (notesResult.status === 'fulfilled') {
      setNotes(notesResult.value.notes);
      setNoteItems(notesResult.value.items || []);
    } else {
      setNotes(null);
      setNoteItems([]);
      setNotesError(message(notesResult.reason, 'Failed to load notes'));
    }
    if (timelineResult.status === 'fulfilled') setTimeline(timelineResult.value);
    else {
      setTimeline(null);
      setTimelineError(message(timelineResult.reason, 'Failed to load the timeline'));
    }
    if (!silent) {
      setLoadingDetail(false);
      setLoadingTranscript(false);
      setLoadingFrames(false);
      setLoadingNotes(false);
      setLoadingTimeline(false);
    }
  }, []);

  useEffect(() => {
    void loadMeetings();
    void loadStatus();
    void loadSettings();
  }, [loadMeetings, loadStatus, loadSettings]);

  useEffect(() => {
    if (!selectedId) {
      setDetail(null);
      setSegments([]);
      setFrames([]);
      setNotes(null);
      setNoteItems([]);
      setTimeline(null);
      return;
    }
    void loadSelected(selectedId);
  }, [selectedId, loadSelected]);

  useEffect(() => {
    const params = new URLSearchParams();
    if (selectedId) params.set('meeting', selectedId);
    if (tab !== 'notes') params.set('tab', tab);
    if (view !== 'brief') params.set('view', view);
    if (cite) params.set('cite', cite);
    if (focusedNoteId) params.set('note', focusedNoteId);
    const query = params.toString();
    window.history.replaceState(null, '', `${window.location.pathname}${query ? `?${query}` : ''}`);
  }, [selectedId, tab, view, cite, focusedNoteId]);

  useEffect(() => {
    try {
      window.localStorage.setItem(TIMELINE_STORAGE_KEY, String(timelineExpanded));
    } catch {
      // Storage may be unavailable in private contexts; the default still works.
    }
  }, [timelineExpanded]);

  const busy = useMemo(
    () => meetings.some((meeting) => isBusy(meeting)) || Boolean(status?.bot.running),
    [meetings, status],
  );

  useEffect(() => {
    if (!busy) return;
    const timer = window.setInterval(() => {
      void loadMeetings();
      void loadStatus();
      if (selectedId) void loadSelected(selectedId, { silent: true });
    }, 3000);
    return () => window.clearInterval(timer);
  }, [busy, selectedId, loadMeetings, loadStatus, loadSelected]);

  useEffect(() => () => {
    audioRef.current?.pause();
    timelineAudioRef.current?.pause();
  }, []);

  useEffect(() => {
    audioRef.current?.pause();
    audioRef.current = null;
    timelineAudioRef.current?.pause();
    timelineAudioRef.current = null;
    setPlayingId(null);
    setTimelinePlaying(false);
    setTimelineMs(null);
  }, [selectedId]);

  useEffect(() => {
    if (!pendingJump || pendingJump.meetingId !== selectedId) return;
    if (loadingTranscript) return;
    if (!segments.some((segment) => segment.id === pendingJump.segmentId)) return;
    setTab('transcript');
    setView('brief');
    setCite(null);
    setHighlightId(pendingJump.segmentId);
    setPendingJump(null);
  }, [pendingJump, selectedId, loadingTranscript, segments]);

  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(null), 4000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  function stopTimelineAudio() {
    timelineAudioRef.current?.pause();
    timelineAudioRef.current = null;
    setTimelinePlaying(false);
  }

  function selectMeeting(id: string) {
    if (id === selectedId) return;
    stopTimelineAudio();
    setSelectedId(id);
    setTab('notes');
    setView('brief');
    setCite(null);
    setFocusedNoteId(null);
    setHighlightId(null);
    setOpenFrameId(null);
    setTimelineMs(null);
    setSearchResults([]);
    setHasSearched(false);
    setSearchError(null);
  }

  async function handleJoin(url: string) {
    setJoining(true);
    setJoinError(null);
    try {
      const result = await api.join(url);
      await Promise.all([loadMeetings(), loadStatus()]);
      selectMeeting(result.meeting_id);
    } catch (error) {
      setJoinError(message(error, `Could not ask ${agentName} to join`));
    } finally {
      setJoining(false);
    }
  }

  async function handleLeave() {
    const meeting = status?.active_meeting || detail;
    if (!meeting) return;
    setLeaving(true);
    try {
      await api.leave(meeting.id);
      await Promise.all([loadMeetings(), loadStatus()]);
      if (selectedId === meeting.id) await loadSelected(meeting.id);
      setNotice(`${agentName} is leaving. Processing starts after the recording is discovered.`);
    } catch (error) {
      setNotice(message(error, `Could not ask ${agentName} to leave`));
    } finally {
      setLeaving(false);
    }
  }

  async function handleImport(path: string) {
    setImporting(true);
    setImportError(null);
    setImportNotice(null);
    try {
      const meeting = await api.importRecording(path);
      await loadMeetings();
      selectMeeting(meeting.id);
      setImportNotice(`Imported ${meeting.meeting_code || meeting.title || 'recording'}`);
    } catch (error) {
      setImportError(message(error, 'Could not import this recording'));
    } finally {
      setImporting(false);
    }
  }

  async function handleImportMtg(file: File, password: string, replace: boolean) {
    setImporting(true);
    setImportError(null);
    setImportNotice(null);
    try {
      const result = await api.importMtg(file, password, replace);
      await loadMeetings();
      selectMeeting(result.meeting_id);
      setImportNotice(
        `Imported a meeting shared by ${result.shared_by}. It is read-only.`,
      );
    } catch (error) {
      setImportError(message(error, 'Could not import this .mtg file'));
    } finally {
      setImporting(false);
    }
  }

  async function reprocess() {
    if (!selectedId) return;
    setReprocessing(true);
    try {
      await api.process(selectedId);
      await loadSelected(selectedId);
      await loadMeetings();
      setNotice('Reprocessing queued.');
    } catch (error) {
      setNotice(message(error, 'Could not start processing'));
    } finally {
      setReprocessing(false);
    }
  }

  async function setNoteStatus(itemId: string, next: 'confirmed' | 'dismissed' | 'pending') {
    try {
      const updated = await api.updateNoteItem(itemId, next);
      setNoteItems((items) => items.map((item) => (
        item.id === itemId ? { ...item, status: updated.status } : item
      )));
    } catch (error) {
      setNotice(message(error, 'Could not update the note item'));
    }
  }

  function openSource(source: NoteSource) {
    if (source.kind === 'note') {
      setTab('notes');
      setView('full');
      setCite(null);
      setFocusedNoteId(null);
      return;
    }
    setTab('notes');
    setView('split');
    // A chat line has no row of its own in the transcript: open the speech
    // at that moment instead.
    if (source.kind === 'chat') {
      const time = source.meeting_ms ?? source.start_ms;
      const segment = typeof time === 'number' ? segmentNear(segments, time) : null;
      setCite(segment ? segment.id : source.id);
    } else {
      setCite(source.id);
    }
    setFocusedNoteId(null);
  }

  function focusFrame(frameId: string) {
    setTab('notes');
    setView('split');
    setCite(frameId);
    setFocusedNoteId(null);
  }

  function focusNote(noteId: string) {
    const item = noteItems.find((value) => value.id === noteId);
    const source = item?.citations?.sources?.[0];
    const citationId = source?.id || item?.citations?.ids?.[0];
    setTab('notes');
    setView('split');
    setFocusedNoteId(noteId);
    if (citationId) setCite(citationId);
  }

  function backToBrief() {
    setView('brief');
    setCite(null);
    setFocusedNoteId(null);
  }

  function setNotesView(next: 'brief' | 'full') {
    setView(next);
    setCite(null);
    setFocusedNoteId(null);
    setTab('notes');
  }

  function openSearchResult(result: SearchResult) {
    if (result.meeting_id !== selectedId) {
      setPendingJump({ meetingId: result.meeting_id, segmentId: result.segment_id });
      selectMeeting(result.meeting_id);
      return;
    }
    setTab('transcript');
    setView('brief');
    setCite(null);
    setHighlightId(result.segment_id);
  }

  async function runSearch() {
    const query = searchQuery.trim();
    if (!query) return;
    setSearchLoading(true);
    setSearchError(null);
    setHasSearched(true);
    try {
      const scopeId = searchScope === 'meeting' ? selectedId : null;
      const data = await api.search(query, scopeId);
      setSearchResults(data.results || []);
    } catch (error) {
      setSearchError(message(error, 'Search failed'));
      setSearchResults([]);
    } finally {
      setSearchLoading(false);
    }
  }

  function playSegment(segment: Segment) {
    if (!selectedId) return;
    stopTimelineAudio();
    setTimelineMs(null);
    if (playingId === segment.id) {
      audioRef.current?.pause();
      audioRef.current = null;
      setPlayingId(null);
      return;
    }
    audioRef.current?.pause();
    const audio = new Audio(api.audioUrl(selectedId, segment.id));
    audioRef.current = audio;
    setPlayingId(segment.id);
    audio.onended = () => setPlayingId((current) => (current === segment.id ? null : current));
    audio.onerror = () => {
      setPlayingId(null);
      setNotice('Audio is unavailable for this line.');
    };
    audio.play().catch(() => {
      setPlayingId(null);
      setNotice('The browser blocked audio playback. Click the line again.');
    });
  }

  function startTimelineSegment(index: number, offsetMs: number) {
    const segment = segments[index];
    if (!segment || !selectedId) {
      timelineAudioRef.current = null;
      setTimelinePlaying(false);
      return;
    }
    timelineAudioRef.current?.pause();
    const audio = new Audio(api.audioUrl(selectedId, segment.id));
    timelineAudioRef.current = audio;
    const startMs = Math.max(segment.start_ms, Math.min(offsetMs, segment.end_ms));
    setTimelineMs(startMs);
    setTimelinePlaying(true);
    audio.onloadedmetadata = () => {
      try {
        audio.currentTime = Math.max(0, (startMs - segment.start_ms) / 1000);
      } catch {
        // Some browsers refuse seeks before data is ready; play from the start.
      }
      audio.play().catch(() => {
        setTimelinePlaying(false);
        setNotice('The browser blocked audio playback. Click the timeline again.');
      });
    };
    audio.ontimeupdate = () => {
      setTimelineMs(segment.start_ms + audio.currentTime * 1000);
    };
    audio.onended = () => {
      startTimelineSegment(index + 1, segments[index + 1]?.start_ms ?? 0);
    };
    audio.onerror = () => {
      timelineAudioRef.current = null;
      setTimelinePlaying(false);
      setNotice('Audio is unavailable for this part of the timeline.');
    };
  }

  function seekTimeline(ms: number) {
    if (segments.length === 0) return;
    audioRef.current?.pause();
    audioRef.current = null;
    setPlayingId(null);
    let index = segments.findIndex((segment) => ms < segment.end_ms);
    if (index < 0) index = segments.length - 1;
    startTimelineSegment(index, ms);
  }

  async function deleteMeeting() {
    if (!deleteId) return;
    const id = deleteId;
    setDeleteId(null);
    try {
      await fetch(`${api.base}/api/meetings/${id}`, { method: 'DELETE' }).then(async (response) => {
        if (!response.ok) {
          const payload = await response.json().catch(() => ({}));
          throw new Error(payload?.error?.message || `Delete failed (${response.status})`);
        }
      });
      if (selectedId === id) {
        setSelectedId(null);
        setView('brief');
        setCite(null);
        setFocusedNoteId(null);
      }
      await loadMeetings();
    } catch (error) {
      setNotice(message(error, 'Failed to delete the meeting'));
    }
  }

  const failure = failureDetail(detail);
  const readOnly = Boolean(detail?.read_only);
  // A recording keeps the name it joined with; the setting only labels new work.
  const recordingAgentName = (detail?.agent_name || '').trim() || agentName;
  const grouped = groupMeetingsByDate(meetings);
  const showPipeline = Boolean(detail && (
    ['queued', 'processing'].includes(detail.status)
    || detail.jobs?.some((job) => job.status === 'running' || job.status === 'failed')
  ));

  const tabCount: Record<TabKey, number | null> = {
    notes: noteItems.length || null,
    transcript: segments.length || null,
    frames: frames.length || null,
    search: searchResults.length || null,
  };

  const openFrame = frames.find((frame) => frame.id === openFrameId) || null;
  const splitHighlight = cite ? [cite] : [];
  const pageHighlight = highlightId ? [highlightId] : [];
  const selectedRange = useMemo(() => {
    if (!cite) return null;
    const frame = frames.find((value) => value.id === cite);
    if (frame && frame.meeting_ms !== null && frame.meeting_ms !== undefined) {
      return { start: Math.max(0, frame.meeting_ms - 2500), end: frame.meeting_ms + 2500 };
    }
    const segment = segments.find((value) => value.id === cite);
    if (segment) return { start: segment.start_ms, end: segment.end_ms };
    return null;
  }, [cite, frames, segments]);

  const lastSegmentEnd = segments.reduce((end, segment) => Math.max(end, segment.end_ms), 0);
  const headerDuration = detail?.duration_ms || timeline?.duration_ms || lastSegmentEnd || null;
  const notesModel = detail?.providers?.notes?.model || null;
  const visionModel = detail?.providers?.vision?.model || null;

  return (
    <div className="flex h-screen overflow-hidden bg-background font-sans text-gray-200">
      <Sidebar
        meetings={meetings}
        selectedId={selectedId}
        onSelect={selectMeeting}
        onRefresh={() => { void loadMeetings(); void loadStatus(); }}
        onOpenSettings={() => setSettingsOpen(true)}
        onDelete={(id) => setDeleteId(id)}
        isLoading={loadingList}
        listError={listError}
      />

      <main className="h-screen flex-1 overflow-y-auto px-4 py-3.5 lg:px-5">
        <div className="mx-auto max-w-[1500px]">
          <JoinBox
            activeMeeting={status?.active_meeting || null}
            agentName={agentName}
            joining={joining}
            joinError={joinError || status?.last_error || null}
            onJoin={handleJoin}
            leaving={leaving}
            onLeave={handleLeave}
            importing={importing}
            importError={importError}
            importNotice={importNotice}
            onImport={handleImport}
            onImportMtg={handleImportMtg}
          />

          {notice && (
            <div className="mb-2.5 flex items-center gap-2 rounded-lg border border-amber-500/20 bg-amber-500/5 px-3 py-1.5 text-[11px] text-amber-300" data-testid="notice">
              <AlertCircle className="h-3.5 w-3.5" />
              {notice}
            </div>
          )}

          {!selectedId ? (
            <section data-testid="meeting-list">
              {meetings.length === 0 && !loadingList ? (
                <div className="flex h-64 flex-col items-center justify-center gap-3 rounded-xl border border-dashed border-white/10 text-gray-500">
                  <FolderGit2 className="h-8 w-8 text-gray-600" />
                  <p className="text-sm">No meetings yet. Paste a Meet link above to ask {agentName} to join.</p>
                </div>
              ) : (
                <div className="space-y-6">
                  {grouped.map((group) => (
                    <div key={group.label}>
                      <h2 className="mb-2 flex items-center gap-2 text-xs font-semibold tracking-widest text-gray-500">
                        <CalendarDays className="h-3.5 w-3.5" />
                        {group.label}
                      </h2>
                      <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
                        {group.meetings.map((meeting) => {
                          const meetingStatus = describeStatus(meeting);
                          return (
                            <button
                              key={meeting.id}
                              type="button"
                              onClick={() => selectMeeting(meeting.id)}
                              data-testid="meeting-card"
                              data-meeting-id={meeting.id}
                              data-shared={meeting.read_only ? 'true' : 'false'}
                              className="glass-panel group p-4 text-left transition-colors hover:border-accent-purple/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-purple/50"
                            >
                              <div className="flex items-start justify-between gap-2">
                                <div className="flex items-center gap-2">
                                  <Video className="h-4 w-4 text-accent-cyan" />
                                  <span className="text-sm font-semibold text-white">
                                    {meeting.title || meeting.meeting_code || 'Meeting'}
                                  </span>
                                </div>
                                <StatusBadge label={meetingStatus.label} tone={meetingStatus.tone} pulse={meetingStatus.pulse} />
                              </div>
                              <p className="mt-2 text-[11px] uppercase tracking-widest text-gray-500">
                                {meeting.meeting_code || 'recording'}
                                {formatDuration(meeting.duration_ms) && ` - ${formatDuration(meeting.duration_ms)}`}
                              </p>
                              <div className="mt-3 flex flex-wrap gap-3 text-[11px] text-gray-400">
                                <span>{meeting.counts?.segments || 0} lines</span>
                                <span>{meeting.counts?.frames || 0} frames</span>
                                <span>{Object.keys(meeting.participants || {}).length} participants</span>
                              </div>
                            </button>
                          );
                        })}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </section>
          ) : (
            <section data-testid="meeting-detail">
              {detailError && (
                <div className="mb-2.5 rounded-lg border border-red-500/20 bg-red-500/5 px-3 py-2 text-sm text-red-400">
                  {detailError}
                </div>
              )}

              {detail ? (
                <MeetingHeader
                  meeting={detail}
                  segmentCount={segments.length}
                  noteCount={noteItems.length}
                  durationMs={headerDuration}
                  reprocessing={reprocessing}
                  onReprocess={() => { void reprocess(); }}
                  onDelete={() => setDeleteId(detail.id)}
                  onShare={() => setShareOpen(true)}
                />
              ) : (
                <div className="mb-2.5 h-12 animate-pulse rounded-lg bg-white/[0.03]" data-testid="meeting-header" />
              )}

              {failure && (
                <div className="mb-2.5 flex flex-wrap items-center gap-3 rounded-lg border border-red-500/20 bg-red-500/5 px-3 py-2 text-xs text-red-400" data-testid="meeting-error">
                  <span>{failure}</span>
                  {detail?.status === 'failed' && detail.recording_path && !readOnly && (
                    <button
                      type="button"
                      onClick={() => { void reprocess(); }}
                      disabled={reprocessing}
                      data-testid="process-recording"
                      className="rounded-md border border-red-500/30 bg-red-500/10 px-2.5 py-1 text-[11px] font-semibold text-red-200 transition-colors hover:bg-red-500/20 disabled:opacity-50"
                    >
                      {reprocessing ? 'Processing...' : 'Process'}
                    </button>
                  )}
                </div>
              )}
              {detail?.status === 'recorded' && !readOnly && (
                <div
                  className="mb-2.5 flex flex-wrap items-center gap-3 rounded-lg border border-amber-500/20 bg-amber-500/5 px-3 py-2 text-xs text-amber-300"
                  data-testid="recorded-banner"
                >
                  <span>
                    {detail.error
                      || 'Recording found. Processing starts automatically after a normal leave, or use Process.'}
                  </span>
                  <button
                    type="button"
                    onClick={() => { void reprocess(); }}
                    disabled={reprocessing}
                    data-testid="process-recording"
                    className="rounded-md border border-amber-500/30 bg-amber-500/10 px-2.5 py-1 text-[11px] font-semibold text-amber-200 transition-colors hover:bg-amber-500/20 disabled:opacity-50"
                  >
                    {reprocessing ? 'Processing...' : 'Process'}
                  </button>
                </div>
              )}
              {detail?.status === 'needs_review' && detail.error && (
                <div className="mb-2.5 rounded-lg border border-amber-500/20 bg-amber-500/5 px-3 py-2 text-xs text-amber-300">
                  {detail.error}
                </div>
              )}

              {detail && showPipeline && (
                <div className="mb-2.5">
                  <PipelineProgress jobs={detail.jobs || []} status={detail.status} stage={detail.stage} error={detail.error} />
                </div>
              )}

              <Timeline
                meetingId={selectedId}
                data={timeline}
                loading={loadingTimeline}
                error={timelineError}
                expanded={timelineExpanded}
                onToggle={() => setTimelineExpanded((open) => !open)}
                playheadMs={timelineMs}
                playing={timelinePlaying}
                selectedRange={selectedRange}
                onSeek={seekTimeline}
                onStop={stopTimelineAudio}
                onFocusNote={focusNote}
                onFocusFrame={focusFrame}
              />

              <div className="mb-2.5 flex flex-wrap items-center gap-1 rounded-lg border border-white/[0.06] bg-black/30 p-1" data-testid="tabs">
                {TABS.map((item) => (
                  <button
                    key={item.key}
                    type="button"
                    onClick={() => setTab(item.key)}
                    data-testid={`tab-${item.key}`}
                    className={cn(
                      'flex items-center gap-1.5 whitespace-nowrap rounded-md px-3 py-1.5 text-[11px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60',
                      tab === item.key
                        ? 'bg-accent-purple/15 text-white'
                        : 'text-gray-400 hover:bg-white/5 hover:text-white',
                    )}
                  >
                    {item.label}
                    {tabCount[item.key] !== null && (
                      <span className="rounded-full bg-white/5 px-1.5 py-0.5 text-[9px] text-gray-400">
                        {tabCount[item.key]}
                      </span>
                    )}
                  </button>
                ))}

                <div className="ml-auto flex items-center gap-2 pr-1">
                  {view === 'split' && tab === 'notes' ? (
                    <>
                      <span className="inline-flex items-center gap-1 rounded-full border border-accent-purple/20 bg-accent-purple/[0.07] px-2 py-0.5 text-[8.5px] text-[#a99bc5]">
                        Split view
                      </span>
                      <button
                        type="button"
                        onClick={backToBrief}
                        data-testid="back-to-brief"
                        className="rounded-md border border-white/[0.08] bg-white/[0.035] px-2 py-1 text-[9px] text-gray-300 transition-colors hover:bg-white/[0.07] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60"
                      >
                        Back to Brief
                      </button>
                    </>
                  ) : (
                    <>
                      <span className="hidden text-[8.5px] uppercase tracking-[0.1em] text-gray-500 sm:inline">
                        View
                      </span>
                      <div className="flex overflow-hidden rounded-md border border-white/[0.07]">
                        <button
                          type="button"
                          onClick={() => setNotesView('brief')}
                          data-testid="view-brief"
                          className={cn(
                            'px-2 py-1 text-[9.5px] transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60',
                            view === 'brief' ? 'bg-white/[0.075] text-white' : 'text-gray-400 hover:text-white',
                          )}
                        >
                          Brief
                        </button>
                        <button
                          type="button"
                          onClick={() => setNotesView('full')}
                          data-testid="view-full"
                          className={cn(
                            'px-2 py-1 text-[9.5px] transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60',
                            view === 'full' ? 'bg-white/[0.075] text-white' : 'text-gray-400 hover:text-white',
                          )}
                        >
                          Full
                        </button>
                      </div>
                    </>
                  )}
                </div>
              </div>

              {loadingDetail && !detail ? (
                <div className="glass-panel h-64 animate-pulse" />
              ) : (
                <>
                  {tab === 'notes' && selectedId && view === 'brief' && (
                    <BriefView
                      meetingId={selectedId}
                      notes={notes}
                      items={noteItems}
                      frames={frames}
                      segmentCount={segments.length}
                      agentName={recordingAgentName}
                      loading={loadingNotes}
                      error={notesError}
                      notesModel={notesModel}
                      visionModel={visionModel}
                      pipelineVersion={detail?.pipeline_version || null}
                      generatedAt={formatGenerated(detail?.ended_at || detail?.created_at)}
                      onCite={openSource}
                      onStatus={(itemId, next) => { void setNoteStatus(itemId, next); }}
                      onOpenFrames={() => setTab('frames')}
                      readOnly={readOnly}
                    />
                  )}

                  {tab === 'notes' && selectedId && view === 'full' && (
                    <NotesGroups
                      meetingId={selectedId}
                      notes={notes}
                      items={noteItems}
                      frames={frames}
                      agentName={recordingAgentName}
                      loading={loadingNotes}
                      error={notesError}
                      mode="full"
                      activeCite={cite}
                      focusedNoteId={focusedNoteId}
                      onCite={openSource}
                      onStatus={(itemId, next) => { void setNoteStatus(itemId, next); }}
                      onOpenFrame={setOpenFrameId}
                      readOnly={readOnly}
                    />
                  )}

                  {tab === 'notes' && selectedId && view === 'split' && (
                    <div
                      className="grid h-[calc(100vh-230px)] min-h-[540px] grid-cols-1 gap-2.5 lg:grid-cols-2"
                      data-testid="split-view"
                    >
                      <div className="min-h-0">
                        <NotesGroups
                          meetingId={selectedId}
                          notes={notes}
                          items={noteItems}
                          frames={frames}
                          agentName={recordingAgentName}
                          loading={loadingNotes}
                          error={notesError}
                          mode="split"
                          activeCite={cite}
                          focusedNoteId={focusedNoteId}
                          onCite={openSource}
                          onStatus={(itemId, next) => { void setNoteStatus(itemId, next); }}
                          onOpenFrame={setOpenFrameId}
                          readOnly={readOnly}
                        />
                      </div>
                      <div className="min-h-0" data-testid="split-transcript">
                        <TranscriptPane
                          segments={segments}
                          speakers={detail?.speakers || []}
                          frames={frames}
                          loading={loadingTranscript}
                          error={transcriptError}
                          scriptMode={scriptMode}
                          onScriptMode={setScriptMode}
                          playingId={playingId}
                          highlightIds={splitHighlight}
                          onPlay={playSegment}
                          onOpenFrame={setOpenFrameId}
                          variant="split"
                        />
                      </div>
                    </div>
                  )}

                  {tab === 'transcript' && selectedId && (
                    <TranscriptPane
                      segments={segments}
                      speakers={detail?.speakers || []}
                      frames={frames}
                      loading={loadingTranscript}
                      error={transcriptError}
                      scriptMode={scriptMode}
                      onScriptMode={setScriptMode}
                      playingId={playingId}
                      highlightIds={pageHighlight}
                      onPlay={playSegment}
                      onOpenFrame={setOpenFrameId}
                    />
                  )}

                  {tab === 'frames' && selectedId && (
                    <FramesPane
                      frames={frames}
                      loading={loadingFrames}
                      error={framesError}
                      onOpenFrame={setOpenFrameId}
                      onOpenSource={openSource}
                    />
                  )}

                  {tab === 'search' && (
                    <SearchPane
                      query={searchQuery}
                      onQuery={setSearchQuery}
                      scope={searchScope}
                      onScope={setSearchScope}
                      results={searchResults}
                      loading={searchLoading}
                      error={searchError}
                      hasSearched={hasSearched}
                      onSubmit={() => { void runSearch(); }}
                      onOpen={openSearchResult}
                    />
                  )}
                </>
              )}
            </section>
          )}
        </div>
      </main>

      <FrameLightbox frame={openFrame} onClose={() => setOpenFrameId(null)} />

      <ShareModal
        isOpen={shareOpen}
        meeting={detail}
        defaultName={userName}
        onClose={() => setShareOpen(false)}
        onShared={(name) => setUserName(name)}
      />

      <SettingsModal
        isOpen={settingsOpen}
        onClose={() => setSettingsOpen(false)}
        apiBase={api.base}
        onRunSetup={() => {
          setSettingsOpen(false);
          setOnboardingOpen(true);
        }}
        onSaved={(settings) => {
          if (settings.agent_name?.trim()) setAgentName(settings.agent_name.trim());
          if (typeof settings.user_name === 'string') setUserName(settings.user_name.trim());
        }}
      />

      <OnboardingWizard
        isOpen={onboardingOpen || (settingsLoaded && onboarded === 0)}
        firstRun={onboarded === 0}
        onClose={() => setOnboardingOpen(false)}
        onFinished={(settings) => {
          if (settings.agent_name?.trim()) setAgentName(settings.agent_name.trim());
          if (typeof settings.user_name === 'string') setUserName(settings.user_name.trim());
          setOnboarded(1);
          setOnboardingOpen(false);
        }}
      />

      <ConfirmModal
        isOpen={deleteId !== null}
        title="Delete Meeting"
        message="Delete this meeting and its published notes from the app. The raw recording on disk is kept."
        onConfirm={() => { void deleteMeeting(); }}
        onCancel={() => setDeleteId(null)}
      />
    </div>
  );
}
