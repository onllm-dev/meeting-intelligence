"""P8: hierarchical grounded notes with evidence ids.

The notes model receives only numbered evidence lines built from the stored
transcript and vision observations. It may cite only ids that appear in the
input; the merge pass may cite only ids that appear in the validated block
notes. Citation metadata is never taken from the model.

Notes are speech-first. A vision observation enters the evidence only when a
visual_deixis, content_reference or question_about_screen cue links that frame
to spoken segments. Slide-change-only frames and text that merely appeared in
the background of a screen share never reach the model.

Default provider is DeepSeek `deepseek-v4.1-flash` through the OpenCode Go
gateway, with MiniMax M3 as an allowed alternate and the local
`mlx-community/Qwen3.5-4B-4bit` model as the fallback. The block and merge
prompts, caps and schema are the ones scored in the 2026-10-30 benchmark.

Chat commands typed in the meeting (chat.py) enter the evidence as chat lines
(c_ ids). Bookmarks and screenshots become highlights and pinned actions are
added to the action items verbatim, deterministically after the model calls,
each citing its chat line and the transcript around it.

Outputs:
  processed/notes_raw/block_<n>.json   raw block call per block, for audit
  processed/notes_raw/merge.json       raw merge call, when there is a merge
  processed/notes.json                 the model's final notes, before P9
"""

from __future__ import annotations

import gc
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Protocol

from .. import config
from . import chat as chat_stage
from . import io, providers, stage

PROMPT_VERSION = config.NOTES_PROMPT_VERSION

SYS = """You write grounded meeting notes. You receive numbered evidence lines.
Speech is the primary source. Every claim must cite at least one spoken segment
id (s_...). A screen line may only support or clarify a spoken point made in a
nearby segment; it must never create a decision, action item, owner, due date
or topic on its own. Never write a note item that cites only a frame id.
Every claim you write must cite one or more evidence ids that appear in the
input, copied exactly (for example s_000012 or f_000003). Never invent an id,
a timestamp, a person, a number, or a date. If an owner or a due date is not
explicitly stated in the cited evidence, use null.

Language rules:
- Write all notes in natural English.
- Translate Hindi and Hinglish by meaning. Do not transliterate them.
- Write loanwords and names in their normal English spelling: फ्रांस is
  France, यूरोप is Europe, रिमोट is remote, एनवायरनमेंट is environment.
- Never quote or copy romanized Hindi or Hinglish, including text labelled as a
  pronunciation aid. Use it only to understand the audio, never as output.
- If the ASR text looks misheard, use the most plausible meaning from context
  and do not repeat garbled words.
- Keep names and technical terms exact.

Chat lines (c_...) are commands participants typed in the meeting chat: a
bookmark marks a moment they found important, an action is an action item
they pinned, a screenshot is a screen they asked to keep. Bookmarks,
screenshots and pinned actions are added to the notes separately, so never
repeat a pinned action as an action item. Use chat lines to judge what
mattered, and cite a chat id only next to the spoken segments it relates to.

Return only a JSON object. No markdown fence, no prose before or after."""

TRANSLATION_RULES = """Language rules: write every claim, title and summary in
natural English. Translate Hindi and Hinglish by meaning. Write loanwords and
names in their normal English spelling (फ्रांस is France, यूरोप is Europe,
रिमोट is remote, एनवायरनमेंट is environment). Never quote or copy romanized
Hindi or Hinglish, and never use the pronunciation aid as output. If ASR text
looks misheard, use the most plausible meaning from context and do not repeat
garbled words."""

# A frame is allowed in the notes input only when a spoken cue of one of these
# types selected it. slide_change and topic_shift alone are not a spoken
# reference to the screen.
SPEECH_CUE_TYPES = frozenset({
    "visual_deixis",
    "content_reference",
    "question_about_screen",
})

BLOCK_SCHEMA = """{
 "schema_version": 1,
 "meeting_id": "<given id>",
 "model": "<given model>",
 "summary": [{"text": "...", "citations": ["s_000001"]}],
 "decisions": [{"text": "...", "citations": ["s_000001"]}],
 "action_items": [{"text": "...", "owner": "Name or null", "due": "phrase or null", "citations": ["s_000001"]}],
 "topics": [{"title": "...", "start_ms": 0, "end_ms": 0, "summary": "...", "citations": ["s_000001"]}],
 "screen_insights": [{"frame_id": "f_000001", "title": "...", "insights": [{"text": "...", "citations": ["f_000001"]}]}]
}"""

SECTIONS = ("summary", "decisions", "action_items", "topics", "screen_insights")
CLAIM_SECTIONS = ("summary", "decisions", "action_items")


class NotesProvider(Protocol):
    provider: str
    model_id: str
    block_tokens: int
    merge_tokens: int

    def chat(self, messages: list[dict[str, Any]], max_tokens: int) -> dict[str, Any]: ...

    def close(self) -> None: ...


class CloudNotesProvider:
    """DeepSeek through OpenCode Go, or MiniMax M3, both plain HTTP."""

    def __init__(self, provider: str = "deepseek", model_id: str | None = None) -> None:
        self.provider = provider
        if provider == "minimax":
            self.model_id = model_id or config.NOTES_MINIMAX_MODEL
        else:
            self.model_id = model_id or config.NOTES_MODEL
        self.block_tokens = config.NOTES_CLOUD_BLOCK_TOKENS
        self.merge_tokens = config.NOTES_CLOUD_MERGE_TOKENS

    def chat(self, messages: list[dict[str, Any]], max_tokens: int) -> dict[str, Any]:
        if self.provider == "minimax":
            return providers.minimax_chat(self.model_id, messages, max_tokens)
        return providers.deepseek_chat(self.model_id, messages, max_tokens)

    def close(self) -> None:
        return None


class LocalNotesProvider:
    """Qwen3.5-4B through mlx-lm. Loaded once, released on close."""

    provider = "local"

    def __init__(self, model_id: str | None = None) -> None:
        self.model_id = model_id or config.NOTES_LOCAL_MODEL
        self.block_tokens = config.NOTES_LOCAL_BLOCK_TOKENS
        self.merge_tokens = config.NOTES_LOCAL_MERGE_TOKENS
        self.model = None
        self.tokenizer = None
        self._lm = None
        self._mx = None

    def load(self) -> None:
        if self.model is not None:
            return
        import mlx.core as mx
        from mlx_lm import load

        os.environ.setdefault("HF_HOME", str(config.HF_CACHE_DIR))
        self.model, self.tokenizer = load(self.model_id)
        self._mx = mx
        from mlx_lm import stream_generate
        from mlx_lm.sample_utils import make_sampler

        self._lm = (stream_generate, make_sampler)

    def chat(self, messages: list[dict[str, Any]], max_tokens: int) -> dict[str, Any]:
        self.load()
        stream_generate, make_sampler = self._lm
        try:
            prompt = self.tokenizer.apply_chat_template(
                messages, add_generation_prompt=True, tokenize=False,
                enable_thinking=False,
            )
        except Exception:
            try:
                prompt = self.tokenizer.apply_chat_template(
                    messages, add_generation_prompt=True, tokenize=False)
            except Exception:
                prompt = SYS + "\n\n" + str(messages[-1].get("content") or "")
        started = time.perf_counter()
        text = ""
        last = None
        try:
            for response in stream_generate(
                self.model, self.tokenizer, prompt, max_tokens=max_tokens,
                sampler=make_sampler(temp=0.0),
            ):
                text += response.text
                last = response
            error = None
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            if self._mx is not None:
                self._mx.clear_cache()
        return {
            "text": text,
            "seconds": round(time.perf_counter() - started, 3),
            "error": error,
            "finish_reason": None,
            "prompt_tokens": getattr(last, "prompt_tokens", None),
            "completion_tokens": getattr(last, "generation_tokens", None),
            "reasoning_tokens": None,
            "cached_tokens": None,
            "cost": 0.0,
        }

    def close(self) -> None:
        try:
            del self.model
            del self.tokenizer
            if self._lm is not None:
                del self._lm
            if self._mx is not None:
                self._mx.clear_cache()
        finally:
            self.model = None
            self.tokenizer = None
            self._lm = None
            self._mx = None
            gc.collect()


def require_credentials(name: str | None = None) -> None:
    """Fail early with a readable message when a cloud key is missing.

    The message names the variable, never a value. The local provider is a
    deliberate choice, not an automatic fallback.
    """
    name = (name or config.NOTES_PROVIDER or "deepseek").lower()
    if name == "deepseek" and not config.credential(config.DEEPSEEK_KEY_ENV):
        raise providers.ProviderUnavailable(
            "DeepSeek API key not set, add "
            f"{config.DEEPSEEK_KEY_ENV} to .env. Or set "
            "OLLIE_NOTES_PROVIDER=local for a private local run."
        )
    if name == "minimax" and not config.credential(config.MINIMAX_KEY_ENV):
        raise providers.ProviderUnavailable(
            "MiniMax API key not set, add "
            f"{config.MINIMAX_KEY_ENV} to .env. Or set "
            "OLLIE_NOTES_PROVIDER=local for a private local run."
        )


def build_provider(name: str | None = None) -> NotesProvider:
    name = (name or config.NOTES_PROVIDER or "deepseek").lower()
    if name in ("deepseek", "minimax"):
        require_credentials(name)
        return CloudNotesProvider(name)
    if name == "local":
        return LocalNotesProvider()
    raise ValueError(f"unknown notes provider: {name}")


def configured_model_id(name: str | None = None) -> str:
    name = (name or config.NOTES_PROVIDER or "deepseek").lower()
    if name == "deepseek":
        return f"deepseek:{config.NOTES_MODEL}"
    if name == "minimax":
        return f"minimax:{config.NOTES_MINIMAX_MODEL}"
    if name == "local":
        return f"local:{config.NOTES_LOCAL_MODEL}"
    raise ValueError(f"unknown notes provider: {name}")


# ------------------------------------------------------------------ evidence
def frame_speech_links(
    selected_frames: list[dict[str, Any]] | None,
    cues_rows: list[dict[str, Any]] | None = None,
    transcript_rows: list[dict[str, Any]] | None = None,
) -> dict[str, set[str]]:
    """Map each selected frame id to the segments that spoke about it.

    A link exists only for a cue whose type is in SPEECH_CUE_TYPES and that
    names one or more segments. Cue metadata is read from the selected frame
    record, which is a copy of `cues.jsonl`, with `cues.jsonl` itself as a
    fallback when only cue ids are stored.
    """
    cue_by_id = {
        str(row.get("cue_id")): row
        for row in (cues_rows or [])
        if row.get("cue_id")
    }
    links: dict[str, set[str]] = {}
    for frame in selected_frames or []:
        frame_id = str(frame.get("frame_id") or "")
        if not frame_id:
            continue
        segments: set[str] = set()
        for cue in frame.get("cues") or []:
            if cue.get("type") in SPEECH_CUE_TYPES:
                segments.update(str(value) for value in cue.get("segment_ids") or []
                                if value)
        for cue_id in frame.get("cue_ids") or []:
            cue = cue_by_id.get(str(cue_id))
            if cue and cue.get("type") in SPEECH_CUE_TYPES:
                segments.update(str(value) for value in cue.get("segment_ids") or []
                                if value)
        # Test and legacy records may only carry selection_reason plus the
        # flat segment_ids list.
        if not segments and any(reason in SPEECH_CUE_TYPES
                                for reason in frame.get("selection_reason") or []):
            segments.update(str(value) for value in frame.get("segment_ids") or []
                            if value)
        # A participant asked for this screen in the chat: the speech around
        # that moment is what it relates to.
        if frame.get("forced") and transcript_rows:
            segments.update(chat_stage.context_segments(
                transcript_rows, int(frame.get("meeting_ms") or 0)))
        links[frame_id] = segments
    return links


def build_evidence(
    meeting_id: str,
    transcript_rows: list[dict[str, Any]],
    roman_rows: list[dict[str, Any]],
    vision_rows: list[dict[str, Any]],
    selected_frames: list[dict[str, Any]] | None = None,
    cues_rows: list[dict[str, Any]] | None = None,
    chat_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    roman_by_id = {str(row.get("segment_id")): str(row.get("text_roman") or "")
                   for row in roman_rows}
    links = frame_speech_links(selected_frames, cues_rows, transcript_rows)
    lines: list[dict[str, Any]] = []
    for row in sorted(transcript_rows, key=lambda item: (int(item.get("start_ms") or 0),
                                                         str(item.get("segment_id")))):
        lines.append({
            "id": row.get("segment_id"),
            "kind": "seg",
            "start_ms": int(row.get("start_ms") or 0),
            "end_ms": int(row.get("end_ms") or 0),
            "speaker": row.get("speaker_name") or "Unknown",
            "lang": row.get("lang") or "unknown",
            "text": row.get("text") or "",
            "roman": roman_by_id.get(str(row.get("segment_id"))) or "",
        })
    for row in sorted(vision_rows, key=lambda item: (int(item.get("meeting_ms") or 0),
                                                     str(item.get("frame_id")))):
        if not (row.get("title") or row.get("ocr_text")):
            continue
        frame_id = str(row.get("frame_id") or "")
        spoken = sorted(links.get(frame_id) or set())
        # Speech-first: a frame with no spoken reference is not note evidence.
        if not spoken:
            continue
        lines.append({
            "id": row.get("frame_id"),
            "kind": "frame",
            "start_ms": int(row.get("meeting_ms") or 0),
            "title": row.get("title") or "",
            "ocr": row.get("ocr_text") or "",
            "screen_type": row.get("screen_type") or "slide",
            "spoken": spoken,
        })
    if not chat_rows:
        return lines
    # Chat lines sit in time order with the speech they belong to; frame
    # lines keep their place after the speech.
    chat_lines = [{
        "id": row["chat_id"],
        "kind": "chat",
        "start_ms": int(row.get("meeting_ms") or 0),
        "command": row.get("kind"),
        "sender": row.get("sender") or "Someone",
        "text": row.get("text") or "",
    } for row in chat_rows]
    speech = [line for line in lines if line["kind"] == "seg"]
    others = [line for line in lines if line["kind"] != "seg"]
    merged = sorted(speech + chat_lines,
                    key=lambda line: (line["start_ms"], line["kind"] != "seg"))
    return merged + others


def render_evidence(line: dict[str, Any]) -> str:
    if line["kind"] == "chat":
        text = "[%s] chat time=%.1fs from=%s command=%s" % (
            line["id"], line["start_ms"] / 1000, line["sender"], line["command"])
        if line.get("text"):
            text += "\ntext: " + line["text"]
        return text
    if line["kind"] == "seg":
        text = "[%s] speaker=%s time=%.1f-%.1fs lang=%s\ntext: %s" % (
            line["id"], line["speaker"], line["start_ms"] / 1000,
            line["end_ms"] / 1000, line["lang"], line["text"])
        if line.get("roman") and line["roman"] != line["text"]:
            # The romanized copy is comprehension-only. The original text, in
            # Devanagari when ASR returned it, is what the model should read.
            text += "\npronunciation aid (romanized, never quote): " + line["roman"]
        return text
    text = "[%s] time=%.1fs screen=%s title=%s spoken=%s" % (
        line["id"], line["start_ms"] / 1000, line["screen_type"], line["title"],
        ",".join(line.get("spoken") or []))
    if line.get("ocr"):
        text += "\nocr: " + line["ocr"]
    return text


# ------------------------------------------------------------------ romanized
# Post-check for quotes copied from the romanized transcript instead of
# translated into English. Tokens come from transcript_roman.jsonl for Hindi
# and mixed segments; plain English words are removed using the meeting's own
# English segments plus a small offline wordlist.
ROMAN_TOKEN_RE = re.compile(r"[a-z]+")
MIN_ROMAN_TOKEN_LEN = 3
MIN_ROMAN_TOKENS_PER_ITEM = 2
MIXED_LANGS = frozenset({"hi", "hi-en", "hinglish", "mixed"})

ENGLISH_COMMON = frozenset("""
a about after again all also am an and any are as at be because been before
being between both but by can could did do does doing done down during each
even every few for from further get gets got had has have having he her here
hers him his how i if in into is it its itself just know like made make many
may me might more most much must my myself no nor not now of off on once one
only or other our ours out over own really same say says see seen she should
so some such than that the their theirs them then there these they thing
things think this those through to too under up us very was way we well were
what when where which while who whom why will with would yes yet you your
yours yourself okay ok hello thanks thank please going want wants wanted
today tomorrow yesterday meeting test english hindi work remote environment
country countries job jobs role roles engineer manager software technical
program project solutions forward deployed career opportunities salary
expectations sector company target home department available availability
responsibilities responsibility
""".split())


def _tokens(text: Any) -> set[str]:
    return {
        token for token in ROMAN_TOKEN_RE.findall(str(text or "").lower())
        if len(token) >= MIN_ROMAN_TOKEN_LEN
    }


def _lang_by_segment(transcript_rows: list[dict[str, Any]]) -> dict[str, str]:
    return {
        str(row.get("segment_id")): str(row.get("lang") or "").strip().lower()
        for row in transcript_rows
    }


def _english_words(
    transcript_rows: list[dict[str, Any]], roman_rows: list[dict[str, Any]]
) -> set[str]:
    """Plain English words: a small offline list plus the meeting's English."""
    words = set(ENGLISH_COMMON)
    languages = _lang_by_segment(transcript_rows)
    for row in transcript_rows:
        if str(row.get("lang") or "").strip().lower() == "en":
            words |= _tokens(row.get("text"))
    for row in roman_rows:
        if languages.get(str(row.get("segment_id"))) == "en":
            words |= _tokens(row.get("text_roman"))
    return words


def romanized_token_pool(
    transcript_rows: list[dict[str, Any]], roman_rows: list[dict[str, Any]]
) -> set[str]:
    """Tokens likely to be romanized Hindi or Hinglish, never plain English."""
    languages = _lang_by_segment(transcript_rows)
    english = _english_words(transcript_rows, roman_rows)
    pool: set[str] = set()
    for row in roman_rows:
        language = languages.get(str(row.get("segment_id")))
        if language not in MIXED_LANGS:
            continue
        pool |= _tokens(row.get("text_roman")) - english
    return pool


def _note_text_fields(notes: dict[str, Any]) -> list[tuple[str, dict[str, Any], str]]:
    fields: list[tuple[str, dict[str, Any], str]] = []
    for section in CLAIM_SECTIONS:
        for item in notes.get(section) or []:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                fields.append((section, item, "text"))
    for topic in notes.get("topics") or []:
        if not isinstance(topic, dict):
            continue
        if isinstance(topic.get("title"), str):
            fields.append(("topics", topic, "title"))
        if isinstance(topic.get("summary"), str):
            fields.append(("topics", topic, "summary"))
    for group in notes.get("screen_insights") or []:
        if not isinstance(group, dict):
            continue
        for insight in group.get("insights") or []:
            if isinstance(insight, dict) and isinstance(insight.get("text"), str):
                fields.append(("screen_insights", insight, "text"))
    return fields


def _flagged_refs(
    notes: dict[str, Any], pool: set[str]
) -> list[tuple[str, dict[str, Any], str, list[str]]]:
    flagged: list[tuple[str, dict[str, Any], str, list[str]]] = []
    for section, item, field in _note_text_fields(notes):
        matched = sorted(_tokens(item.get(field)) & pool)
        if len(matched) >= MIN_ROMAN_TOKENS_PER_ITEM:
            flagged.append((section, item, field, matched))
    return flagged


def romanized_quote_flags(
    notes: dict[str, Any],
    transcript_rows: list[dict[str, Any]],
    roman_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Note items whose text still contains two or more romanized tokens."""
    pool = romanized_token_pool(transcript_rows, roman_rows)
    if not pool:
        return []
    return [
        {"section": section, "text": str(item.get(field) or ""),
         "tokens": tokens}
        for section, item, field, tokens in _flagged_refs(notes, pool)
    ]


REWRITE_SYS = """You rewrite meeting note items in natural English. Translate
Hindi and Hinglish by meaning. Write loanwords and names in their normal
English spelling (फ्रांस is France, यूरोप is Europe, रिमोट is remote,
एनवायरनमेंट is environment). Never quote or copy romanized Hindi or
Hinglish. If the text looks misheard, use the most plausible meaning from
context and do not repeat garbled words. Keep numbers, names and IDs exact.
Return only a JSON object, no markdown fence, no prose."""


def _rewrite_prompt(texts: list[str]) -> str:
    return """Rewrite each note item below in natural English. Keep the same
meaning, and keep any names, numbers and ids. Return JSON with exactly this
shape and the same number of entries, in the same order:
{"rewrites": ["rewritten item", "..."]}

Items:
%s""" % json.dumps(texts, ensure_ascii=False, indent=1)


def rewrite_romanized_items(
    provider: NotesProvider, notes: dict[str, Any],
    transcript_rows: list[dict[str, Any]], roman_rows: list[dict[str, Any]],
) -> tuple[int, dict[str, Any] | None, list[dict[str, Any]]]:
    """One rewrite pass for flagged items. Returns count, raw call, leftover.

    Exactly one provider call is made. If the answer is missing, malformed or
    the wrong length, nothing is changed; the caller records the leftovers and
    validation reports them as warnings on the published notes.
    """
    pool = romanized_token_pool(transcript_rows, roman_rows)
    flagged = _flagged_refs(notes, pool)
    if not flagged:
        return 0, None, []
    texts = [str(item.get(field) or "") for _section, item, field, _tokens in flagged]
    response = provider.chat(
        [{"role": "system", "content": REWRITE_SYS},
         {"role": "user", "content": _rewrite_prompt(texts)}],
        min(int(getattr(provider, "block_tokens", 2000) or 2000), 4000),
    )
    obj = parse_json_object(str(response.get("text") or ""))
    rewrites = obj.get("rewrites") if isinstance(obj, dict) else None
    raw = {"calls": [response], "error": None, "texts": texts}
    if (not isinstance(rewrites, list) or len(rewrites) != len(texts)
            or not all(isinstance(value, str) and value.strip() for value in rewrites)):
        raw["error"] = "rewrite response was not a list of the same length"
        return 0, raw, romanized_quote_flags(notes, transcript_rows, roman_rows)
    for (_section, item, field, _tokens), value in zip(flagged, rewrites):
        item[field] = value.strip()
    return len(flagged), raw, romanized_quote_flags(
        notes, transcript_rows, roman_rows)


def block_evidence(
    evidence: list[dict[str, Any]], max_chars: int | None = None
) -> list[list[dict[str, Any]]]:
    max_chars = max_chars or config.NOTES_BLOCK_CHARS
    blocks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0
    for line in evidence:
        length = len(render_evidence(line)) + 2
        if current and size + length > max_chars:
            blocks.append(current)
            current, size = [], 0
        current.append(line)
        size += length
    if current:
        blocks.append(current)
    return blocks


def block_prompt(meeting_id: str, model_name: str, lines: list[dict[str, Any]]) -> str:
    evidence = "\n\n".join(render_evidence(line) for line in lines)
    ids = ", ".join(str(line["id"]) for line in lines)
    return """meeting_id: %s
model: %s
Allowed evidence ids: %s

Evidence:
%s

Write block notes for this evidence. Return JSON with exactly this shape:
%s

Rules: cite only ids from the allowed list. Every summary, decision, action,
topic and screen insight needs at least one spoken segment citation (s_...).
Speech is primary; a frame line may only support or clarify the spoken point
in the segments named on that line. Never create a decision, action item,
owner, due date or topic from frame text alone. A screen insight must cite both
its frame and the segment that referenced the screen. Do not cite a frame in
any other section unless the claim also cites a linked segment. Use null for an
owner or due date that is not stated. Do not repeat the transcript; write short
claims. Only include a screen insight when a frame evidence line has visible
OCR text. Never write a screen insight for a frame with no OCR.
Hard limits: at most 5 summary claims, 5 decisions, 6 action items, 4 topics,
3 screen insights. Keep every claim under 20 words. Use at most 2 citations per
claim, the two most relevant. Every list item must be an object with the keys
shown above, never a bare string. Set start_ms and end_ms from the cited
segments, in milliseconds.

%s""" % (meeting_id, model_name, ids, evidence, BLOCK_SCHEMA, TRANSLATION_RULES)


def merge_prompt(meeting_id: str, model_name: str, block_notes: list[dict[str, Any]],
                 allowed_ids: list[str], timeline: str) -> str:
    payload = json.dumps(block_notes, ensure_ascii=False)
    return """meeting_id: %s
model: %s
Allowed ids: %s

Timeline of block notes:
%s

Block notes from one meeting, already validated:
%s

Merge these into one final set of notes. Return JSON with exactly the same
shape. Remove duplicates and keep only the strongest claims: at most 8 summary
claims, 8 decisions, 12 action items, 8 topics and 8 screen insights. Speech is
primary: every item must keep at least one segment citation, and a frame may
only stay as support for a spoken point. Drop any item that has only frame
citations. Keep every claim under 20 words and use at most 2 citations per
claim. Every list item must be an object with the keys shown in the block
schema, never a bare string. Use only citations that appear in the block notes.
Use null for an unsupported owner or due date. Do not copy the block JSON
verbatim.

%s""" % (
        meeting_id, model_name, ", ".join(allowed_ids), timeline, payload,
        TRANSLATION_RULES)


def parse_json_object(text: str) -> dict[str, Any] | None:
    body = (text or "").strip()
    body = re.sub(r"^```(?:json)?\s*", "", body)
    body = re.sub(r"\s*```$", "", body)
    start = body.find("{")
    if start < 0:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(body[start:])
    except (json.JSONDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def validate_schema(obj: Any) -> tuple[bool, str]:
    if not isinstance(obj, dict):
        return False, "not an object"
    for key in SECTIONS:
        if not isinstance(obj.get(key), list):
            return False, f"missing or bad {key}"
    for section in CLAIM_SECTIONS:
        for claim in obj[section]:
            if not isinstance(claim, dict) or not isinstance(claim.get("text"), str):
                return False, f"bad claim in {section}"
            if not isinstance(claim.get("citations"), list):
                return False, f"missing citations in {section}"
    for topic in obj["topics"]:
        if (not isinstance(topic, dict) or not isinstance(topic.get("title"), str)
                or not isinstance(topic.get("citations"), list)):
            return False, "bad topic"
    for group in obj["screen_insights"]:
        if not isinstance(group, dict) or not isinstance(group.get("insights"), list):
            return False, "bad screen insight"
        for insight in group["insights"]:
            if (not isinstance(insight, dict)
                    or not isinstance(insight.get("citations"), list)):
                return False, "bad screen insight claim"
    return True, "ok"


def _clean_citations(value: Any, allowed: set[str]) -> list[str]:
    if not isinstance(value, list):
        return []
    citations: list[str] = []
    for item in value:
        text = str(item).strip()
        if text in allowed and text not in citations:
            citations.append(text)
    return citations


def sanitize_notes(obj: dict[str, Any] | None, allowed: set[str]) -> dict[str, Any]:
    """Drop claims that cannot cite real evidence, before the merge or publish.

    This is a cheap pre-pass. The authoritative checks, including owner and
    date support, live in `validate.py`.
    """
    clean: dict[str, Any] = {key: [] for key in SECTIONS}
    if not isinstance(obj, dict):
        return clean
    for section in CLAIM_SECTIONS:
        for claim in obj.get(section) or []:
            if not isinstance(claim, dict):
                continue
            citations = _clean_citations(claim.get("citations"), allowed)
            text = str(claim.get("text") or "").strip()
            if not text or not citations:
                continue
            entry = {"text": text, "citations": citations}
            if section == "action_items":
                entry["owner"] = claim.get("owner")
                entry["due"] = claim.get("due")
            clean[section].append(entry)
    for topic in obj.get("topics") or []:
        if not isinstance(topic, dict):
            continue
        citations = _clean_citations(topic.get("citations"), allowed)
        if not citations:
            continue
        entry = {"title": str(topic.get("title") or "").strip(),
                 "start_ms": topic.get("start_ms"), "end_ms": topic.get("end_ms"),
                 "summary": topic.get("summary"), "citations": citations}
        clean["topics"].append(entry)
    for group in obj.get("screen_insights") or []:
        if not isinstance(group, dict):
            continue
        frame_id = str(group.get("frame_id") or "").strip()
        if frame_id not in allowed:
            continue
        insights = []
        for insight in group.get("insights") or []:
            if not isinstance(insight, dict):
                continue
            citations = _clean_citations(insight.get("citations"), allowed)
            text = str(insight.get("text") or "").strip()
            if text and citations:
                insights.append({"text": text, "citations": citations})
        if insights:
            clean["screen_insights"].append({
                "frame_id": frame_id,
                "title": group.get("title"),
                "insights": insights,
            })
    return clean


def _call_with_repairs(
    provider: NotesProvider, user: str, max_tokens: int
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str | None]:
    """One call, then at most one JSON retry and one schema repair."""
    calls: list[dict[str, Any]] = []
    response = provider.chat(
        [{"role": "system", "content": SYS}, {"role": "user", "content": user}],
        max_tokens,
    )
    calls.append(response)
    obj = parse_json_object(str(response.get("text") or ""))
    if obj is None:
        retry = provider.chat(
            [{"role": "system", "content": SYS},
             {"role": "user", "content": user + "\n\n" + _INVALID_JSON_TAIL}],
            max_tokens,
        )
        calls.append(retry)
        obj = parse_json_object(str(retry.get("text") or ""))
    if obj is not None and not validate_schema(obj)[0]:
        ok, error = validate_schema(obj)
        repair = provider.chat(
            [{"role": "system", "content": SYS},
             {"role": "user", "content": user + _SCHEMA_TAIL % error}],
            max_tokens,
        )
        calls.append(repair)
        candidate = parse_json_object(str(repair.get("text") or ""))
        if candidate is not None and validate_schema(candidate)[0]:
            obj = candidate
    if obj is None:
        return None, calls, "invalid JSON after retry"
    ok, error = validate_schema(obj)
    if not ok:
        return None, calls, f"schema: {error}"
    return obj, calls, None


_INVALID_JSON_TAIL = ("Your previous answer was not valid JSON. "
                      "Return the JSON object only, no fence, no prose.")
_SCHEMA_TAIL = ("\n\nYour previous JSON failed validation: %s. "
                "Return the corrected JSON object only.")


def _note_ids(note: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    for section in CLAIM_SECTIONS:
        for claim in note.get(section) or []:
            if isinstance(claim, dict):
                ids.update(str(value) for value in claim.get("citations") or [])
    for topic in note.get("topics") or []:
        if isinstance(topic, dict):
            ids.update(str(value) for value in topic.get("citations") or [])
    for group in note.get("screen_insights") or []:
        if not isinstance(group, dict):
            continue
        for insight in group.get("insights") or []:
            if isinstance(insight, dict):
                ids.update(str(value) for value in insight.get("citations") or [])
    return ids


def _timeline(blocks: list[list[dict[str, Any]]]) -> str:
    parts = []
    for index, lines in enumerate(blocks, start=1):
        start = min((line["start_ms"] for line in lines), default=0)
        end = max((line.get("end_ms") or line["start_ms"]) for line in lines)
        parts.append(f"block {index}: {start}-{end} ms, {len(lines)} evidence lines")
    return "\n".join(parts)


def add_chat_items(
    notes: dict[str, Any],
    chat_rows: list[dict[str, Any]],
    transcript_rows: list[dict[str, Any]],
    forced_by_command: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Add pinned actions and highlights from chat commands, verbatim.

    Pinned actions go first in action_items, credited to the sender and
    citing the chat line plus the transcript around it. A model action item
    that cites a pinned action's chat line is a restatement and is dropped.
    Bookmarks and screenshots become `highlights`; a screenshot also cites
    the frame it forced when that frame was selected.
    """
    forced_by_command = forced_by_command or {}
    pinned_ids = {row["chat_id"] for row in chat_rows if row["kind"] == "action"}
    model_actions = [
        item for item in notes.get("action_items") or []
        if not (pinned_ids & {str(value) for value in item.get("citations") or []})
    ]
    pinned: list[dict[str, Any]] = []
    highlights: list[dict[str, Any]] = []
    for row in chat_rows:
        context = chat_stage.context_segments(transcript_rows, row["meeting_ms"])
        if row["kind"] == "action":
            pinned.append({
                "text": row["text"],
                "owner": None,
                "due": None,
                "citations": [row["chat_id"], *context],
                "pinned": True,
                "pinned_by": row["sender"],
                "chat_id": row["chat_id"],
            })
            continue
        frame_id = forced_by_command.get(str(row.get("command_id") or ""))
        highlights.append({
            "kind": row["kind"],
            "text": row["text"],
            "sender": row["sender"],
            "meeting_ms": row["meeting_ms"],
            "chat_id": row["chat_id"],
            "frame_id": frame_id,
            "citations": [row["chat_id"], *([frame_id] if frame_id else []), *context],
        })
    return {**notes, "action_items": pinned + model_actions, "highlights": highlights}


def _write_raw(processed: Path, name: str, payload: dict[str, Any]) -> None:
    io.atomic_write_json(processed / "notes_raw" / name, payload)


def run_notes(
    recording_root: Path | str,
    meeting_id: str,
    provider: NotesProvider | None = None,
    *,
    block_chars: int | None = None,
    write: bool = True,
) -> dict[str, Any]:
    root = Path(recording_root)
    processed = config.processed_dir(root)
    transcript_path = processed / "transcript.jsonl"
    if not transcript_path.is_file():
        raise RuntimeError("transcript.jsonl is missing; run P2 first")
    transcript = io.read_jsonl(transcript_path)
    if not transcript:
        # P2 ran and found no speech. There is nothing to ground notes in, so
        # write an empty notes file and finish instead of failing the run.
        notes = {
            "schema_version": 1,
            "meeting_id": meeting_id,
            "model": "none",
            "provider": "none",
            "prompt_version": PROMPT_VERSION,
            **{key: [] for key in SECTIONS},
            "highlights": [],
        }
        result = {
            "blocks": 0, "merged": False, "claims": 0, "topics": 0,
            "screen_insights": 0, "highlights": 0, "pinned_actions": 0,
            "model_id": "none:none", "usage": {}, "errors": [],
            "romanized_items_rewritten": 0, "romanized_items_remaining": 0,
            "no_speech": True,
        }
        if write:
            io.atomic_write_json(processed / "notes.json", notes)
            stage.write_done(
                root, "p8",
                input_hashes={
                    name: io.sha256_file(processed / name)
                    for name in ("transcript.jsonl", "transcript_roman.jsonl",
                                 "vision.jsonl", "cues.jsonl", "events.normalized.jsonl")
                } | {"selected_frames.json": io.sha256_file(
                    processed / "selected_frames.json")},
                counts={"blocks": 0, "claims": 0, "topics": 0, "screen_insights": 0},
                model_id="none:none",
                timings={"elapsed_s": 0.0},
                errors=[],
                extra={"no_speech": True},
                config_values={
                    "provider": "none", "model": "none:none",
                    "prompt_version": PROMPT_VERSION,
                    "block_chars": block_chars or config.NOTES_BLOCK_CHARS,
                },
                outputs=["processed/notes.json"],
            )
        return result
    roman = io.read_jsonl(processed / "transcript_roman.jsonl")
    vision = io.read_jsonl(processed / "vision.jsonl")
    cues = io.read_jsonl(processed / "cues.jsonl")
    selected = io.read_json(processed / "selected_frames.json", default=None) or {}
    selected_frames = selected.get("frames") or []
    selected_ids = {frame.get("frame_id") for frame in selected_frames}
    vision = [row for row in vision if row.get("frame_id") in selected_ids]
    chat_rows = chat_stage.load_chat_rows(root)

    owns_provider = provider is None
    provider = provider or build_provider()
    evidence = build_evidence(
        meeting_id, transcript, roman, vision, selected_frames, cues, chat_rows)
    allowed = {str(line["id"]) for line in evidence if line.get("id")}
    blocks = block_evidence(evidence, block_chars)
    model_name = getattr(provider, "model_id", "unknown")

    usage: dict[str, Any] = {}
    raw_blocks: list[dict[str, Any]] = []
    block_notes: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        for index, lines in enumerate(blocks):
            user = block_prompt(meeting_id, model_name, lines)
            obj, calls, error = _call_with_repairs(
                provider, user, getattr(provider, "block_tokens", 2000))
            for call in calls:
                providers.add_usage(usage, call)
            raw = {
                "block": index,
                "calls": calls,
                "error": error,
                "notes": obj,
            }
            if write:
                _write_raw(processed, f"block_{index:03d}.json", raw)
            raw_blocks.append(raw)
            if obj is None:
                errors.append(f"block {index}: {error}")
                continue
            block_notes.append(sanitize_notes(obj, allowed))

        merge_raw: dict[str, Any] | None = None
        if len(block_notes) == 0:
            final = {key: [] for key in SECTIONS}
            errors.append("no usable block notes")
        elif len(block_notes) == 1:
            final = block_notes[0]
        else:
            # The merge may only cite ids that survived in the block notes.
            block_ids = set()
            for note in block_notes:
                block_ids |= _note_ids(note)
            user = merge_prompt(meeting_id, model_name, block_notes,
                                sorted(block_ids), _timeline(blocks))
            obj, calls, error = _call_with_repairs(
                provider, user, getattr(provider, "merge_tokens", 4500))
            for call in calls:
                providers.add_usage(usage, call)
            merge_raw = {"calls": calls, "error": error, "notes": obj}
            if write:
                _write_raw(processed, "merge.json", merge_raw)
            if obj is None:
                errors.append(f"merge: {error}")
                final = sanitize_notes(block_notes[0], allowed) if block_notes else {
                    key: [] for key in SECTIONS}
            else:
                final = sanitize_notes(obj, block_ids)

        # One translation repair pass for items that copied romanized Hindi.
        rewritten, rewrite_raw, leftover = rewrite_romanized_items(
            provider, final, transcript, roman)
        for call in (rewrite_raw or {}).get("calls") or []:
            providers.add_usage(usage, call)
        if write and rewrite_raw is not None:
            _write_raw(processed, "rewrite.json", rewrite_raw)
        # Chat commands last, so the translation pass never rewords them.
        final = add_chat_items(final, chat_rows, transcript,
                               chat_stage.forced_frames_by_command(selected_frames))
    finally:
        if owns_provider:
            provider.close()

    notes = {
        "schema_version": 1,
        "meeting_id": meeting_id,
        "model": getattr(provider, "model_id", "unknown"),
        "provider": getattr(provider, "provider", "unknown"),
        "prompt_version": PROMPT_VERSION,
        **{key: final.get(key, []) for key in SECTIONS},
        "highlights": final.get("highlights", []),
    }
    result = {
        "blocks": len(blocks),
        "merged": len(block_notes) > 1,
        "claims": sum(len(notes.get(key) or []) for key in CLAIM_SECTIONS),
        "topics": len(notes.get("topics") or []),
        "screen_insights": len(notes.get("screen_insights") or []),
        "highlights": len(notes.get("highlights") or []),
        "pinned_actions": sum(1 for item in notes.get("action_items") or []
                              if item.get("pinned")),
        "model_id": f"{getattr(provider, 'provider', 'unknown')}:"
                    f"{getattr(provider, 'model_id', 'unknown')}",
        "usage": usage,
        "errors": errors,
        "romanized_items_rewritten": rewritten,
        "romanized_items_remaining": len(leftover),
    }
    if write:
        io.atomic_write_json(processed / "notes.json", notes)
        stage_config = {
            "provider": getattr(provider, "provider", "unknown"),
            "model": result["model_id"],
            "prompt_version": PROMPT_VERSION,
            "block_chars": block_chars or config.NOTES_BLOCK_CHARS,
        }
        stage.write_done(
            root, "p8",
            input_hashes={
                name: io.sha256_file(processed / name)
                for name in ("transcript.jsonl", "transcript_roman.jsonl",
                             "vision.jsonl", "cues.jsonl", "events.normalized.jsonl")
            } | {"selected_frames.json": io.sha256_file(
                processed / "selected_frames.json")},
            counts={"blocks": len(blocks), "claims": result["claims"],
                    "topics": result["topics"],
                    "screen_insights": result["screen_insights"]},
            model_id=result["model_id"],
            timings={"elapsed_s": usage.get("seconds")},
            errors=errors,
            extra={"notes_provider": getattr(provider, "provider", None),
                   "notes_model_id": result["model_id"],
                   "prompt_version": PROMPT_VERSION,
                   "block_chars": block_chars or config.NOTES_BLOCK_CHARS,
                   "merged": result["merged"],
                   "romanized_items_rewritten": rewritten,
                   "romanized_items_remaining": len(leftover),
                   "usage": usage},
            config_values=stage_config,
            outputs=["processed/notes.json"],
        )
    if errors:
        raise RuntimeError("notes generation had errors: " + "; ".join(errors[:5]))
    return result


def _resolve_recording(arg: str) -> tuple[Path, str]:
    path = Path(arg)
    if path.is_dir():
        return path, path.name
    from .. import store

    meeting = store.get_meeting(arg)
    if not meeting or not meeting.get("recording_path"):
        raise SystemExit(f"no recording for meeting {arg}")
    return Path(meeting["recording_path"]), arg


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Write grounded notes (P8)")
    parser.add_argument("meeting", help="meeting id or recording directory")
    parser.add_argument("--no-write", action="store_true")
    args = parser.parse_args(argv)
    os.environ.setdefault("HF_HOME", str(config.HF_CACHE_DIR))
    os.environ.setdefault("TORCH_HOME", str(config.HF_CACHE_DIR / "torch"))
    root, meeting_id = _resolve_recording(args.meeting)
    result = run_notes(root, meeting_id, write=not args.no_write)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
