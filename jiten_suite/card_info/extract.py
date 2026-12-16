"""Pure extraction of Jiten word IDs and Japanese word/reading text from Anki note fields."""

from __future__ import annotations

import re

from ..settings import NoteTypeMapping
from ..sync.furigana import furigana_to_reading, word_from_field

_JITEN_COMMENT_RE = re.compile(r"<!--\s*jiten:(\d+):(\d+)\s*-->", re.IGNORECASE)
_JAPANESE_CHAR_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fff]")
_KANA_ONLY_RE = re.compile(r"^[ぁ-ゟァ-ヿー]+$")
_FIELD_NORM_RE = re.compile(r"[\s_-]+")

# Dedicated word fields come before `expression` because Core 2k/6k and JLPT Tango
# store full example sentences in `Expression` and the target word in `Vocabulary-Kanji` / `Vocab`.
WORD_FIELD_CANDIDATES: tuple[str, ...] = (
    "word",
    "targetword",
    "vocabularykanji",
    "vocabkanji",
    "vocabulary",
    "vocab",
    "expression",
    "japanese",
    "kanji",
    "target",
    "term",
    "front",
)
_KANJI_ONLY_WORD_KEYS = frozenset({"vocabularykanji", "vocabkanji", "kanji"})
READING_FIELD_CANDIDATES: tuple[str, ...] = (
    "wordreading",
    "expressionreading",
    "vocabularykana",
    "vocabkana",
    "vocabularyfurigana",
    "vocabfurigana",
    "wordfurigana",
    "expressionfurigana",
    "kana",
    "reading",
    "furigana",
    "readingfurigana",
)
PITCH_READING_FIELD_CANDIDATES: tuple[str, ...] = (
    "pitchaccents",
    "pitchaccent",
    "ajtwordpitch",
    "pagraphs",
)
MAX_AUTO_WORD_LEN = 24


def _normalize_field_name(name: str) -> str:
    return _FIELD_NORM_RE.sub("", (name or "").strip().lower())


def extract_jiten_word_id(field_values: list[str]) -> tuple[int, int] | None:
    """Scans raw note field HTML for a ``<!-- jiten:wordId:readingIndex -->`` marker."""
    for raw in field_values:
        if not raw or "jiten:" not in raw.lower():
            continue
        match = _JITEN_COMMENT_RE.search(raw)
        if match:
            word_id = int(match.group(1))
            reading_index = int(match.group(2))
            if word_id > 0 and 0 <= reading_index <= 255:
                return word_id, reading_index
    return None


def has_japanese(text: str) -> bool:
    """Returns True if text contains at least one hiragana, katakana, or kanji character."""
    return bool(_JAPANESE_CHAR_RE.search(text or ""))


def extract_word_and_reading(
    field_names: list[str],
    field_values: list[str],
    *,
    mapping: NoteTypeMapping | None = None,
    require_japanese: bool = True,
) -> tuple[str, str, bool]:
    """Extracts cleaned ``(word, reading, parse_words)`` from a note's fields.

    Uses ``mapping`` for decks configured in Jiten Sync, or auto-detects common
    Japanese field names. Skips non-Japanese notes when ``require_japanese`` is True.
    """
    if not field_names or not field_values:
        return "", "", False

    if mapping is not None and mapping.word_field in field_names:
        w_idx = field_names.index(mapping.word_field)
        raw_word = field_values[w_idx] if w_idx < len(field_values) else ""
        word = word_from_field(raw_word)
        if not word or (require_japanese and not has_japanese(word)):
            return "", "", mapping.parse_words
        reading = ""
        if not mapping.parse_words and mapping.reading_field and mapping.reading_field in field_names:
            r_idx = field_names.index(mapping.reading_field)
            raw_reading = field_values[r_idx] if r_idx < len(field_values) else ""
            reading = furigana_to_reading(raw_reading)
        return word, reading, bool(mapping.parse_words)

    normalized: dict[str, int] = {}
    for idx, name in enumerate(field_names):
        key = _normalize_field_name(name)
        if key and key not in normalized:
            normalized[key] = idx
    w_key = ""
    w_idx = None
    for candidate in WORD_FIELD_CANDIDATES:
        if candidate in normalized:
            w_key = candidate
            w_idx = normalized[candidate]
            break
    if w_idx is None:
        w_idx = 0

    raw_word = field_values[w_idx] if w_idx < len(field_values) else ""
    word = word_from_field(raw_word)
    # Kana-only notes in Core 2k/6k and Genki/WaniKani often leave Vocabulary-Kanji / Kanji blank.
    if not word and w_key in _KANJI_ONLY_WORD_KEYS:
        for candidate in READING_FIELD_CANDIDATES:
            if candidate in normalized:
                r_idx = normalized[candidate]
                fallback_raw = field_values[r_idx] if r_idx < len(field_values) else ""
                fallback_word = word_from_field(fallback_raw)
                if fallback_word:
                    raw_word = fallback_raw
                    word = fallback_word
                    break
    if not word or (require_japanese and (len(word) > MAX_AUTO_WORD_LEN or not has_japanese(word))):
        return "", "", False

    reading = ""
    for candidate in READING_FIELD_CANDIDATES:
        if candidate in normalized:
            r_idx = normalized[candidate]
            raw_reading = field_values[r_idx] if r_idx < len(field_values) else ""
            reading = furigana_to_reading(raw_reading)
            if reading:
                break
    if not reading and ("[" in raw_word or "<rt" in raw_word.lower() or "(" in raw_word or "（" in raw_word):
        reading = furigana_to_reading(raw_word)
    if not reading:
        for candidate in PITCH_READING_FIELD_CANDIDATES:
            if candidate in normalized:
                p_idx = normalized[candidate]
                raw_pitch = field_values[p_idx] if p_idx < len(field_values) else ""
                candidate_reading = furigana_to_reading(raw_pitch)
                if candidate_reading and _KANA_ONLY_RE.match(candidate_reading):
                    reading = candidate_reading
                    break

    return word, reading, False
