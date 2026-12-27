"""P3: per-token Devanagari to Latin transliteration for search.

The `akf` candidate from the ASR benchmark's transliteration trial is the
fixed choice (version 3): Aksharamukha RomanColloquial plus final schwa
deletion, English loanword restoration and small Hinglish normalizations. The
Devanagari danda and double danda become a period in the Roman copy, with no
space before it.

The benchmark found two defects in the original candidate and both are fixed
here:

  - The loanword lookup runs on the Devanagari source before transliteration,
    so `मीटिंग` becomes `meeting` instead of `miting`.
  - The literal Devanagari key is tried before the anusvara-folded key, so a
    dictionary entry that contains anusvara can still match.

The loanword table is extended with common meeting vocabulary (dashboard,
migration, report, ticket, client, plan, and so on).

Rules:
  - Every whitespace token is transliterated independently, so token counts are
    identical and every search hit maps back to the exact segment.
  - Latin tokens pass through unchanged.
  - `text_roman` is for search only. It is never a canonical quote or citation.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Any, Protocol

from .. import config
from . import io

DEV_RE = re.compile(r"[\u0900-\u097F]")
RUN_RE = re.compile(r"[\u0900-\u0963\u0966-\u096F\u0971-\u097F]+")
NUKTA = "\u093C"
VIRAMA = "\u094D"
DANDA = "\u0964\u0965"

VOWELS = {
    "अ": "a", "आ": "a", "इ": "i", "ई": "i", "उ": "u", "ऊ": "u", "ऋ": "ri",
    "ए": "e", "ऐ": "ai", "ओ": "o", "औ": "au", "ऑ": "o", "ऍ": "e", "ॲ": "a",
}
MATRAS = {
    "ा": "a", "ि": "i", "ी": "i", "ु": "u", "ू": "u", "ृ": "ri", "े": "e",
    "ै": "ai", "ो": "o", "ौ": "au", "ॉ": "o", "ॅ": "e",
}
CONSONANTS = {
    "क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "ng",
    "च": "ch", "छ": "chh", "ज": "j", "झ": "jh", "ञ": "ny",
    "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n",
    "त": "t", "थ": "th", "द": "d", "ध": "dh", "न": "n",
    "प": "p", "फ": "ph", "ब": "b", "भ": "bh", "म": "m",
    "य": "y", "र": "r", "ल": "l", "व": "v", "श": "sh", "ष": "sh", "स": "s",
    "ह": "h", "ळ": "l",
    "क़": "q", "ख़": "kh", "ग़": "gh", "ज़": "z", "ड़": "r", "ढ़": "rh",
    "फ़": "f", "य़": "y",
}
DIGITS = {chr(0x0966 + index): str(index) for index in range(10)}

# English loanwords Qwen commonly writes in Devanagari.
LOANWORDS = {
    "मीटिंग": "meeting", "मीटिंग्स": "meetings", "प्रेजेंटेशन": "presentation",
    "प्रेसेंटेशन": "presentation", "कॉल": "call", "कॉल्स": "calls",
    "व्हाट्सएप": "whatsapp", "व्हाट्सएप्प": "whatsapp", "टेस्ट": "test",
    "कनेक्ट": "connect", "लाइक": "like", "परसेंट": "percent",
    "स्क्रीन": "screen", "ट्रांसक्राइट": "transcribe", "क्लाइंट्स": "clients",
    "प्रोजेक्ट": "project", "अपडेट": "update", "डिस्कस": "discuss",
    "डिसीजन": "decision", "स्टार्ट": "start", "एक्सिट": "exit",
    "सिस्टम": "system", "रिज्यूमे": "resume", "रोल": "role", "हायर": "hire",
    "मैनेजर": "manager", "स्कोर": "score", "वीडियो": "video", "ऑडियो": "audio",
    "स्लाइड": "slide", "कैमरा": "camera", "इंग्लिश": "english",
    "ऑप्शन": "option", "ऑप्शंस": "options", "अल्गोरिदम": "algorithm",
    "एक्सन": "action", "क्रिएटर": "creator", "स्टफ": "stuff",
    # Meeting vocabulary the benchmark found missing. Suffixed forms are also
    # listed when the suffix stripper cannot recover the base word.
    "डैशबोर्ड": "dashboard", "डॅशबोर्ड": "dashboard", "डैशबोर्ड्स": "dashboards",
    "माइग्रेशन": "migration", "माइग्रेशन्स": "migrations",
    "वेबहुक": "webhook", "वेबहुक्स": "webhooks", "रिट्राई": "retry",
    "रिटेंशन": "retention", "प्राइवेसी": "privacy", "इंजीनियर": "engineer",
    "इंजीनियर्स": "engineers", "नवंबर": "november", "नवम्बर": "november",
    "ट्रांसक्रिप्ट": "transcript", "ट्रांसक्रिप्ट्स": "transcripts",
    "सर्च": "search", "प्राइसिंग": "pricing", "बिलिंग": "billing",
    "रोडमैप": "roadmap", "लॉन्च": "launch", "फ्रीज": "freeze",
    "लिमिट": "limit", "लिमिट्स": "limits", "ट्रैफिक": "traffic",
    "कैश": "cache", "इनवॉइस": "invoice", "इनवॉइसेज": "invoices",
    "सपोर्ट": "support", "रिपोर्ट": "report", "रिपोर्ट्स": "reports",
    "टिकट": "ticket", "टिकट्स": "tickets", "क्लाइंट": "client",
    "क्लाइंट्स": "clients", "प्लान": "plan", "प्लान्स": "plans",
    "डेटा": "data", "बजट": "budget", "डेडलाइन": "deadline",
    "टाइमलाइन": "timeline", "फीडबैक": "feedback", "रिव्यू": "review",
    "लॉन्चिंग": "launching", "डिप्लॉय": "deploy", "डिप्लॉयमेंट": "deployment",
    "बग": "bug", "बग्स": "bugs", "फीचर": "feature", "फीचर्स": "features",
    "रिलीज": "release", "वर्जन": "version", "यूजर": "user", "यूजर्स": "users",
    # English function words in Qwen's forced-Hindi mode.
    "आई": "i", "एम": "am", "यू": "you", "टू": "to", "ऑन": "on", "एंड": "and",
    "द": "the", "दी": "the", "डी": "the", "इस": "is", "ओके": "okay",
    "ऑल": "all", "फ्रॉम": "from", "नाउ": "now", "ज्वाइन": "join",
    "दैट": "that", "डू": "do", "विद": "with", "विथ": "with", "केस": "case",
    "इज़": "is", "डूइंग": "doing", "ऑफ": "of", "जस्ट": "just", "बट": "but",
    "इन": "in", "एट": "at", "सो": "so", "अ": "a", "नॉट": "not",
}

NORMALIZE = {
    "nahim": "nahin", "haim": "hain", "maim": "main", "mem": "mein",
    "kuchha": "kuch", "kuchh": "kuch", "achchha": "accha", "achha": "accha",
    "usake": "uske", "apana": "apna", "lie": "liye", "vo": "wo", "vah": "wo",
    "karate": "karte", "karana": "karna", "karane": "karne", "karata": "karta",
    "karati": "karti", "matalaba": "matlab", "matalab": "matlab",
    "men": "mein", "ham": "hum", "tum": "tum", "dekha": "dekha",
}

# Deliberately excludes words that are also ordinary English ("to", "the",
# "in", "main", "do", "se", ...) so an English sentence does not trigger a
# forced-Hindi re-decode.
HINDI_FUNCTION_WORDS = {
    "hai", "hain", "nahi", "nahin", "kya", "kyun", "kyu", "toh", "yeh", "wo",
    "voh", "aur", "lekin", "matlab", "abhi", "bhi", "hum", "aap", "tum",
    "mein", "karna", "karte", "karta", "hoga", "hogi", "thi", "kuch", "sab",
    "bahut", "accha", "theek", "dekho", "dekhiye", "raha", "rahi", "gaya",
    "gayi", "liye", "wala", "wali",
}


def has_devanagari(text: str) -> bool:
    return bool(DEV_RE.search(text or ""))


def script_of(text: str) -> str:
    dev = sum(1 for char in text if "\u0900" <= char <= "\u097F")
    lat = sum(1 for char in text if char.isascii() and char.isalpha())
    total = dev + lat
    if total == 0:
        return "empty"
    if dev / total > 0.9:
        return "devanagari"
    if lat / total > 0.9:
        return "latin"
    return "devanagari-latin-mixed"


def _rule_run(run: str) -> str:
    """Deterministic Devanagari run to Latin, with final schwa deletion."""
    run = unicodedata.normalize("NFC", run)
    out: list[str] = []
    chars = list(run)
    index = 0
    while index < len(chars):
        char = chars[index]
        if char in CONSONANTS:
            out.append(CONSONANTS[char])
            index += 1
            if index < len(chars) and chars[index] == NUKTA:
                index += 1
            following = chars[index] if index < len(chars) else ""
            if following in MATRAS:
                out.append(MATRAS[following])
                index += 1
            elif following == VIRAMA:
                index += 1
            elif index < len(chars):
                out.append("a")
            # A bare consonant at the end drops the inherent schwa.
        elif char in VOWELS:
            out.append(VOWELS[char])
            index += 1
        elif char in MATRAS:
            out.append(MATRAS[char])
            index += 1
        elif char == VIRAMA:
            index += 1
        elif char in ("ं", "ँ"):
            out.append("n")
            index += 1
        elif char == "ः":
            out.append("h")
            index += 1
        elif char in DIGITS:
            out.append(DIGITS[char])
            index += 1
        elif char in DANDA:
            out.append(".")
            index += 1
        else:
            out.append(char)
            index += 1
    return "".join(out)


def _aksharamukha_run(run: str) -> str:
    try:
        from aksharamukha import transliterate as aksharamukha

        return aksharamukha.process("Devanagari", "RomanColloquial", run).lower()
    except Exception:
        return _rule_run(run)


def _drop_final_schwa(word: str) -> str:
    if word.endswith("a") and len(word) > 1:
        return word[:-1]
    return word


def _is_bare_consonant_final(run: str) -> bool:
    """True when a Devanagari run ends in a consonant with no matra or virama."""
    if not run:
        return False
    index = len(run) - 1
    while index >= 0 and run[index] == NUKTA:
        index -= 1
    if index < 0:
        return False
    return run[index] in CONSONANTS


def _render_run(run: str) -> str:
    rendered = _aksharamukha_run(run).lower()
    if _is_bare_consonant_final(run):
        rendered = _drop_final_schwa(rendered)
    return rendered


def _rewrite_runs(token: str, run_fn) -> str:
    out: list[str] = []
    position = 0
    for match in RUN_RE.finditer(token):
        out.append(token[position:match.start()])
        run = match.group(0)
        try:
            rendered = run_fn(run)
        except Exception:
            rendered = run
        out.append(rendered)
        position = match.end()
    out.append(token[position:])
    return "".join(out)


def _loanword_key(run: str) -> str:
    return run.replace("\u0901", "").replace("\u0902", "n").replace("\u0903", "")


def loanword_for(run: str) -> str | None:
    # Try the literal run first, then the anusvara-folded spelling. Qwen writes
    # both "मीटिंग" and "मीटिnग"-style forms depending on the decode route.
    for key in (run, _loanword_key(run)):
        if key in LOANWORDS:
            return LOANWORDS[key]
        for suffix in ("ों", "ें", "े", "ी", "ा", "ं"):
            if key.endswith(suffix) and key[:-len(suffix)] in LOANWORDS:
                return LOANWORDS[key[:-len(suffix)]]
    return None


def _normalize_word(word: str) -> str:
    return NORMALIZE.get(word, word)


def _normalize_token(token: str) -> str:
    match = re.match(r"^(\W*)(.*?)(\W*)$", token, re.S)
    if not match:
        return token
    lead, core, trail = match.groups()
    return f"{lead}{_normalize_word(core)}{trail}"


def phon_key(word: str) -> str:
    """Lossy pronunciation key: folds aspiration and vowel length."""
    word = word.lower()
    for source, target in (
        ("chh", "c"), ("ch", "c"), ("sh", "s"), ("kh", "k"), ("gh", "g"),
        ("th", "t"), ("dh", "d"), ("bh", "b"), ("ph", "f"), ("jh", "j"),
        ("zh", "j"), ("wh", "v"),
    ):
        word = word.replace(source, target)
    word = re.sub(r"c(?=[ei])", "s", word)
    word = word.replace("c", "k").replace("x", "ks").replace("q", "k")
    word = word.replace("z", "j").replace("w", "v").replace("f", "p")
    out: list[str] = []
    for char in word:
        if char in "aeiou":
            if not out or out[-1] != "a":
                out.append("a")
        elif char.isalnum():
            out.append(char)
    return re.sub(r"(.)\1+", r"\1", "".join(out))


def skel_key(word: str) -> str:
    """Consonant skeleton used for fuzzy cross-script matching."""
    return re.sub(r"a", "", phon_key(word))


def _apply_loanword(token: str) -> str:
    if not has_devanagari(token):
        return token
    runs = RUN_RE.findall(token)
    if len(runs) != 1:
        return token
    english = loanword_for(runs[0])
    if not english:
        return token
    match = RUN_RE.search(token)
    if not match:
        return token
    return token[: match.start()] + english + token[match.end():]


def _render_or_loan(run: str) -> str:
    """Loanword lookup on the Devanagari source, then transliteration.

    This order is the fix for the benchmark defect: looking up English
    loanwords after transliteration can never match a Devanagari key.
    """
    english = loanword_for(run)
    if english:
        return english
    return _render_run(run)


def roman_punctuation(text: str) -> str:
    """Map Devanagari sentence marks to periods and tighten the spacing."""
    text = (text or "").replace("॥", ".").replace("।", ".")
    # A danda written as its own token must attach to the previous word.
    return re.sub(r"\s+\.", ".", text)


def akf_token(token: str) -> str:
    """One whitespace token through the fixed `akf` candidate (version 3)."""
    if not token or not has_devanagari(token):
        return token
    normalized = unicodedata.normalize("NFC", token)
    rendered = _rewrite_runs(normalized, _render_or_loan)
    return _normalize_token(roman_punctuation(rendered))


class Transliterator(Protocol):
    method: str
    version: str

    def token(self, token: str) -> str: ...

    def romanize(self, text: str) -> str: ...

    def skeleton(self, text: str) -> str: ...


class AkfTransliterator:
    """Fixed default: `akf` with the loanword lookup order corrected."""

    method = config.TRANSLIT_METHOD
    version = config.TRANSLIT_VERSION

    def token(self, token: str) -> str:
        return akf_token(token)

    def romanize(self, text: str) -> str:
        tokens = re.findall(r"\S+", text or "")
        return roman_punctuation(" ".join(self.token(token) for token in tokens))

    def skeleton(self, text: str) -> str:
        keys: list[str] = []
        for token in re.findall(r"\S+", text or ""):
            core = re.sub(r"[^\w\u0900-\u097F]", "", self.token(token)).lower()
            if not core:
                continue
            key = skel_key(core)
            if key:
                keys.append(key)
        return " ".join(keys)


DEFAULT_TRANSLITERATOR: Transliterator = AkfTransliterator()


def transliterate_records(
    transcript_rows: list[dict[str, Any]],
    transliterator: Transliterator | None = None,
) -> list[dict[str, Any]]:
    transliterator = transliterator or DEFAULT_TRANSLITERATOR
    out: list[dict[str, Any]] = []
    for row in transcript_rows:
        text = str(row.get("text") or "")
        text_roman = transliterator.romanize(text)
        out.append(
            {
                "segment_id": row.get("segment_id"),
                "text_roman": text_roman,
                "skeleton": transliterator.skeleton(text),
                "translit_method": transliterator.method,
                "translit_version": transliterator.version,
            }
        )
    return out


def search_text(text: str, text_roman: str) -> str:
    return f"{text or ''} \n {text_roman or ''}"


def looks_hinglish(text: str) -> bool:
    """True when a supposedly English output carries Hindi words or script."""
    if has_devanagari(text):
        return True
    words = re.findall(r"[a-zA-Z]+", (text or "").lower())
    return sum(1 for word in words if word in HINDI_FUNCTION_WORDS) >= 2


def run_transliteration(recording_root: Path | str) -> dict[str, Any]:
    """P3: read transcript.jsonl and write transcript_roman.jsonl.

    A transcript that exists but is empty means P2 ran and found no speech in
    the recording. That is a valid outcome, not a missing stage, so an empty
    roman file is written and the pipeline continues. Only a missing file
    means P2 never ran.
    """
    from .recording import RecordingError

    recording_root = Path(recording_root)
    processed = config.processed_dir(recording_root)
    transcript_path = processed / "transcript.jsonl"
    if not transcript_path.is_file():
        raise RecordingError("transcript.jsonl is missing; run P2 first")
    transcript = io.read_jsonl(transcript_path)
    rows = transliterate_records(transcript) if transcript else []
    io.atomic_write_jsonl(processed / "transcript_roman.jsonl", rows)
    return {
        "segments": len(rows),
        "translit_method": DEFAULT_TRANSLITERATOR.method,
        "translit_version": DEFAULT_TRANSLITERATOR.version,
    }
