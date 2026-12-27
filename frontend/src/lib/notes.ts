import { noteStatusKey } from './status';
import type {
  Highlight, NoteClaim, NoteItem, NoteSource, Notes, Segment, TopicClaim,
} from '../types';

export interface NoteEntry {
  key: string;
  kind: 'summary' | 'decision' | 'action_item' | 'screen_insight' | 'highlight';
  text: string;
  owner?: string | null;
  due?: string | null;
  citations: string[];
  claim?: NoteClaim;
  highlight?: Highlight;
  item?: NoteItem;
}

export interface TopicGroup {
  key: string;
  title: string;
  start_ms: number;
  end_ms: number;
  summary?: string;
  citations: string[];
  entries: NoteEntry[];
}

export function fallbackSource(id: string): NoteSource {
  if (id.startsWith('c_')) return { id, kind: 'chat' };
  return { id, kind: id.startsWith('f_') ? 'frame' : 'segment' };
}

export function highlightLabel(highlight: Highlight): string {
  return highlight.kind === 'screenshot' ? 'Screenshot' : 'Bookmark';
}

export function highlightText(highlight: Highlight): string {
  if (highlight.text?.trim()) return highlight.text.trim();
  return highlight.kind === 'screenshot' ? 'Screen captured' : 'Marked this moment';
}

// The note item text the backend stores for a highlight (store.py).
export function highlightItemText(highlight: Highlight): string {
  const seconds = Math.max(0, Math.floor((highlight.meeting_ms || 0) / 1000));
  const stamp = `${String(Math.floor(seconds / 60)).padStart(2, '0')}:${String(seconds % 60).padStart(2, '0')}`;
  const base = `${highlightLabel(highlight)} at ${stamp}`;
  return highlight.text?.trim() ? `${base}: ${highlight.text.trim()}` : base;
}

// The transcript line a chat moment points at: the one under it, else the
// last one before it, else the first one after it.
export function segmentNear(segments: Segment[], time: number): Segment | null {
  let before: Segment | null = null;
  let after: Segment | null = null;
  for (const segment of segments) {
    if (segment.start_ms <= time && time <= segment.end_ms) return segment;
    if (segment.end_ms < time && (!before || segment.end_ms > before.end_ms)) before = segment;
    if (segment.start_ms > time && (!after || segment.start_ms < after.start_ms)) after = segment;
  }
  return before || after;
}

export function buildSourceLookup(
  notes: Notes | null,
  items: NoteItem[],
): Map<string, NoteSource> {
  const lookup = new Map<string, NoteSource>();
  if (!notes) return lookup;
  for (const item of items) {
    for (const source of item.citations?.sources || []) lookup.set(source.id, source);
  }
  for (const claim of [
    ...(notes.summary || []),
    ...(notes.decisions || []),
    ...(notes.action_items || []),
    ...(notes.topics || []),
    ...(notes.screen_insights || []).flatMap((group) => group.insights || []),
    ...(notes.highlights || []),
  ]) {
    for (const source of claim.sources || []) lookup.set(source.id, source);
  }
  return lookup;
}

export function sourceTime(source: NoteSource): number | null {
  const value = source.kind === 'frame' || source.kind === 'chat'
    ? source.meeting_ms ?? source.start_ms
    : source.start_ms;
  return typeof value === 'number' ? value : null;
}

export function firstSourceTime(
  citations: string[],
  lookup: Map<string, NoteSource>,
): number | null {
  const times = citations
    .map((id) => lookup.get(id))
    .map((source) => (source ? sourceTime(source) : null))
    .filter((time): time is number => time !== null);
  return times.length > 0 ? Math.min(...times) : null;
}

export function itemFor(
  items: NoteItem[],
  kind: string,
  text: string,
): NoteItem | undefined {
  const key = noteStatusKey(kind, text);
  return items.find((item) => noteStatusKey(item.kind, item.text) === key);
}

function topicKey(topic: TopicClaim, index: number): string {
  return `topic-${index}-${topic.title || topic.start_ms}`;
}

function nearestTopic(
  time: number | null,
  topics: TopicClaim[],
): number | null {
  if (topics.length === 0) return null;
  if (time === null) return 0;
  const containing = topics.findIndex(
    (topic) => time >= (topic.start_ms || 0) && time <= (topic.end_ms || topic.start_ms || 0),
  );
  if (containing >= 0) return containing;
  let chosen = 0;
  for (let index = 0; index < topics.length; index += 1) {
    if ((topics[index].start_ms || 0) <= time) chosen = index;
  }
  return chosen;
}

export function buildTopicGroups(
  notes: Notes | null,
  items: NoteItem[],
  lookup: Map<string, NoteSource>,
): TopicGroup[] {
  if (!notes) return [];
  const topics = notes.topics || [];
  const groups: TopicGroup[] = topics.map((topic, index) => ({
    key: topicKey(topic, index),
    title: topic.title || `Topic ${index + 1}`,
    start_ms: topic.start_ms || 0,
    end_ms: topic.end_ms || topic.start_ms || 0,
    summary: topic.summary,
    citations: topic.citations || [],
    entries: [],
  }));

  const ensureGroup = (time: number | null): TopicGroup => {
    const index = nearestTopic(time, topics);
    if (index !== null && groups[index]) return groups[index];
    let fallback = groups.find((group) => group.key === 'all-notes');
    if (!fallback) {
      fallback = {
        key: 'all-notes',
        title: 'All notes',
        start_ms: 0,
        end_ms: 0,
        citations: [],
        entries: [],
      };
      groups.push(fallback);
    }
    return fallback;
  };

  const addEntry = (entry: NoteEntry) => {
    const time = firstSourceTime(entry.citations, lookup);
    ensureGroup(time).entries.push(entry);
  };

  (notes.summary || []).forEach((claim, index) => {
    addEntry({
      key: `summary-${index}`,
      kind: 'summary',
      text: claim.text,
      owner: claim.owner,
      due: claim.due,
      citations: claim.citations || [],
      claim,
      item: itemFor(items, 'summary', claim.text),
    });
  });
  (notes.decisions || []).forEach((claim, index) => {
    addEntry({
      key: `decision-${index}`,
      kind: 'decision',
      text: claim.text,
      owner: claim.owner,
      due: claim.due,
      citations: claim.citations || [],
      claim,
      item: itemFor(items, 'decision', claim.text),
    });
  });
  (notes.action_items || []).forEach((claim, index) => {
    addEntry({
      key: `action-${index}`,
      kind: 'action_item',
      text: claim.text,
      owner: claim.owner,
      due: claim.due,
      citations: claim.citations || [],
      claim,
      item: itemFor(items, 'action_item', claim.text),
    });
  });
  (notes.screen_insights || []).forEach((group) => {
    (group.insights || []).forEach((claim, index) => {
      addEntry({
        key: `screen-${group.frame_id}-${index}`,
        kind: 'screen_insight',
        text: claim.text,
        citations: claim.citations || [],
        claim,
        item: itemFor(items, 'screen_insight', claim.text),
      });
    });
  });

  (notes.highlights || []).forEach((highlight, index) => {
    ensureGroup(highlight.meeting_ms).entries.push({
      key: `highlight-${highlight.chat_id || index}`,
      kind: 'highlight',
      text: highlightText(highlight),
      citations: highlight.citations || [],
      highlight,
      item: itemFor(items, 'highlight', highlightItemText(highlight)),
    });
  });

  for (const group of groups) {
    group.entries.sort((a, b) => {
      const left = a.highlight?.meeting_ms ?? firstSourceTime(a.citations, lookup) ?? group.start_ms;
      const right = b.highlight?.meeting_ms ?? firstSourceTime(b.citations, lookup) ?? group.start_ms;
      return left - right;
    });
  }
  return groups.filter((group) => group.entries.length > 0 || group.summary || group.citations.length > 0);
}
