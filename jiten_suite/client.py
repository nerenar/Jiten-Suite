"""Unified Jiten API client using only the Python standard library.

The API key only travels over HTTPS (plain HTTP is allowed only for localhost), and redirects
are never followed so it cannot be forwarded elsewhere.
"""

from __future__ import annotations

import gzip
import http.client
import json
import math
import random
import re
import ssl
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from . import __version__
from .settings import (
    DEFAULT_OCCURRENCE_OP,
    DEFAULT_OCCURRENCE_THRESHOLD,
    DEFAULT_ORDER,
    DEFAULT_TARGET_PERCENTAGE,
    MAX_GLOBAL_FREQ,
    DownloadPreferences,
    web_base_from_api,
)

ME_PATH = "/api/auth/me"
PLUS_STATUS_PATH = "/api/jiten-plus/status"
IMPORT_PATH = "/api/user/vocabulary/import-from-anki"
RESOLVE_PATH = "/api/user/vocabulary/resolve-words"
CARDS_PATH = "/api/user/vocabulary/cards"
EXPORT_PATH = "/api/user/vocabulary/export?includeWordText=true"
KNOWN_AMOUNT_PATH = "/api/user/vocabulary/known-ids/amount"
MEDIA_DECKS_PATH = "/api/media-deck/get-media-decks"
MAX_DECK_IDS_BATCH = 50
MEDIA_DECK_PREFIX = "/api/media-deck"
VOCAB_PREFIX = "/api/vocabulary"
READER_LOOKUP_PATH = "/api/reader/lookup-vocabulary"
LOOKUP_CHUNK = 1000
TTS_PREFIX = "/api/tts"
USER_AUDIO_SETTINGS_PATH = "/api/user/settings/audio"
USER_EXAMPLE_SENTENCES_PREFIX = "/api/user/example-sentences"
FREQUENCY_LISTS_PATH = "/api/frequency-lists"
FREQUENCY_LIST_DOWNLOAD_PATH = "/api/frequency-list/download"
STUDY_DECKS_PREFIX = "/api/srs/study-decks"
USER_PROFILE_PREFIX = "/api/user/profile"

MEDIA_LIST_STATUS_IDS: dict[str, int] = {
    "planning": 1,
    "ongoing": 2,
    "completed": 3,
    "paused": 5,
}

STUDY_DECK_TYPE_MEDIA = 0
STUDY_DECK_TYPE_GLOBAL_DYNAMIC = 1
STUDY_DECK_TYPE_STATIC_LIST = 2
STUDY_DECK_TYPE_SMART = 3
STUDY_DECK_TYPE_MEDIA_GROUP = 4
STUDY_DECK_TYPE_KANJI_DYNAMIC = 5

STUDY_DECK_TYPE_LABELS: dict[int, str] = {
    STUDY_DECK_TYPE_MEDIA: "Media deck",
    STUDY_DECK_TYPE_GLOBAL_DYNAMIC: "Global frequency",
    STUDY_DECK_TYPE_STATIC_LIST: "Word list",
    STUDY_DECK_TYPE_SMART: "Smart deck",
    STUDY_DECK_TYPE_MEDIA_GROUP: "Media group",
}

# Jiten calls a line within a franchise a series too.
MEDIA_GROUP_KIND_LABELS: dict[int, str] = {1: "Franchise", 2: "Series", 3: "Series"}

KNOWN_STATE_LABELS: dict[int, str] = {
    0: "New",
    1: "Young",
    2: "Mature",
    3: "Blacklisted",
    4: "Due",
    5: "Mastered",
    6: "Redundant",
    7: "Suspended",
}

# DeckStatus values accepted by POST /api/vocabulary/{wordId}/{readingIndex}/readable-sentences.
READABLE_STATUS_LABELS: dict[int, str] = {
    2: "Ongoing",
    1: "Planning",
    5: "Paused",
    3: "Completed",
}

RESOLVE_BATCH = 2000  # server maximum per request
RESOLVE_BATCH_PARSED = 500  # server maximum when parsing words
GZIP_MIN_BYTES = 1024  # only compress import bodies large enough to benefit from gzip

COVER_CDN_HOST = "cdn.jiten.moe"
COVER_WIDTH = 160
MAX_COVER_BYTES = 512 * 1024
MAX_TTS_BYTES = 5 * 1024 * 1024
MAX_FREQ_CSV_BYTES = 25 * 1024 * 1024
MAX_APKG_BYTES = 100 * 1024 * 1024
ALLOWED_IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/avif", "image/gif")

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

DECK_FORMAT_ANKI = 1

DOWNLOAD_TYPE_FULL = 1
DOWNLOAD_TYPE_TOP_GLOBAL_FREQ = 2
DOWNLOAD_TYPE_TOP_DECK_FREQ = 3
DOWNLOAD_TYPE_TOP_CHRONOLOGICAL = 4
DOWNLOAD_TYPE_TARGET_COVERAGE = 5
DOWNLOAD_TYPE_OCCURRENCE_COUNT = 6

ORDER_CHRONOLOGICAL = 1
ORDER_GLOBAL_FREQ = 2
ORDER_DECK_FREQ = 3
ORDER_IMPORT_ORDER = 4
ORDER_RANDOM = 5
ORDER_SENTENCE_UNLOCK = 6

MEDIA_TYPE_LABELS: dict[int, str] = {
    1: "Anime",
    2: "Drama",
    3: "Movie",
    4: "Novel",
    5: "Non-Fiction",
    6: "Video Game",
    7: "Visual Novel",
    8: "Web Novel",
    9: "Manga",
    10: "Audio",
    11: "YouTube",
}

MEDIA_TYPE_SHORT_LABELS: dict[int, str] = {
    1: "Anime",
    2: "Drama",
    3: "Movie",
    4: "Novel",
    5: "Non-Fiction",
    6: "Game",
    7: "VN",
    8: "Web Novel",
    9: "Manga",
    10: "Audio",
    11: "YouTube",
}

# Media types that include example sentences in generated Anki decks (Manga and Audio do not).
EXAMPLE_SENTENCE_MEDIA_TYPES = frozenset({1, 2, 3, 4, 5, 6, 7, 8, 11})

MANUAL_DOWNLOAD_TYPE_LABELS: tuple[tuple[int, str], ...] = (
    (DOWNLOAD_TYPE_FULL, "Full deck"),
    (DOWNLOAD_TYPE_TOP_DECK_FREQ, "Top deck frequency"),
    (DOWNLOAD_TYPE_TOP_GLOBAL_FREQ, "Top global frequency"),
    (DOWNLOAD_TYPE_TOP_CHRONOLOGICAL, "Top chronological"),
)

DECK_ORDER_LABELS: tuple[tuple[int, str], ...] = (
    (ORDER_DECK_FREQ, "Deck frequency"),
    (ORDER_CHRONOLOGICAL, "Chronological"),
    (ORDER_GLOBAL_FREQ, "Global frequency"),
    (ORDER_SENTENCE_UNLOCK, "Sentence unlock (Jiten+)"),
    (ORDER_RANDOM, "Random"),
)

VALID_SOURCES = ("catalog", "ongoing", "planning", "paused", "completed", "favourites", "study_decks")
AUTH_ONLY_SOURCES = frozenset({"ongoing", "planning", "paused", "completed", "favourites", "study_decks"})


class JitenError(Exception):
    """A failed API call. kind is one of: auth, rate_limited, bad_request, server, network, config."""

    def __init__(
        self,
        kind: str,
        message: str,
        status: int | None = None,
        retry_after: int | None = None,
    ):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retry_after = retry_after


def address_problem(base_url: str) -> str | None:
    """Returns why the server URL cannot be used, or None if valid."""
    if any(ord(ch) <= 32 or ord(ch) > 126 for ch in base_url):
        return "Enter a valid server URL."
    try:
        parts = urlsplit(base_url)
        host = (parts.hostname or "").lower()
        _ = parts.port
    except ValueError:
        return "Enter a valid server URL."
    if not host or parts.query or parts.fragment or parts.username or parts.password:
        return "Enter a valid server URL."
    if parts.scheme == "https" or (parts.scheme == "http" and host in LOCAL_HOSTS):
        return None
    return "The server URL must start with https:// (plain http is only allowed for localhost)."


def _key_problem(api_key: str) -> str | None:
    if any(ord(ch) <= 32 or ord(ch) > 126 for ch in api_key):
        return "The API key contains invalid characters. Copy it again from jiten.moe → Settings."
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401, N802
        return None  # urllib then raises the 3xx as an HTTPError


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    # Bundled Pythons on Windows/macOS can have an empty OpenSSL CA store, so add certifi when present.
    try:
        import certifi

        ctx.load_verify_locations(cafile=certifi.where())
    except Exception:
        pass
    return ctx


_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=_ssl_context()))


def resolve_cover_url(cover_name: str, api_base: str) -> str | None:
    """Builds a safe thumbnail URL for a deck cover, or None if missing or disallowed."""
    raw = (cover_name or "").strip()
    if not raw or raw == "nocover.jpg":
        return None
    if any(ord(ch) <= 32 or ord(ch) > 126 for ch in raw):
        return None
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
        _ = parts.port
    except ValueError:
        return None
    if not host or parts.username or parts.password or parts.fragment:
        return None

    allowed_hosts = {COVER_CDN_HOST}
    for url in (api_base, web_base_from_api(api_base)):
        try:
            extra_host = (urlsplit(url).hostname or "").lower()
            if extra_host:
                allowed_hosts.add(extra_host)
        except ValueError:
            pass

    if host not in allowed_hosts:
        return None
    if parts.scheme != "https" and not (parts.scheme == "http" and host in LOCAL_HOSTS):
        return None

    if host == COVER_CDN_HOST and "width=" not in parts.query:
        sep = "&" if parts.query else "?"
        return f"{raw}{sep}width={COVER_WIDTH}"
    return raw


def media_has_example_sentences(media_type: int) -> bool:
    return media_type in EXAMPLE_SENTENCE_MEDIA_TYPES


def min_target_coverage_for(deck: "MediaDeck", start_from_known: bool) -> float:
    if not start_from_known or deck.media_list_status is not None or deck.study_deck_id is not None:
        return 1.0
    return max(1.0, min(100.0, math.ceil(max(0.0, deck.coverage) * 10.0) / 10.0))


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num != num or num in (float("inf"), float("-inf")):
        return default
    return num


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass
class JitenUser:
    id: str
    username: str
    display_name: str = ""


@dataclass
class KnownWordAmounts:
    young: int = 0
    mature: int = 0
    mastered: int = 0
    blacklisted: int = 0
    word_set_mastered: int = 0
    derivation_covered: int = 0
    young_form: int = 0
    mature_form: int = 0
    mastered_form: int = 0

    @property
    def total_known(self) -> int:
        return self.young + self.mature + self.mastered + self.word_set_mastered

    def to_dict(self) -> dict[str, int]:
        return {
            "young": self.young,
            "mature": self.mature,
            "mastered": self.mastered,
            "blacklisted": self.blacklisted,
            "word_set_mastered": self.word_set_mastered,
            "derivation_covered": self.derivation_covered,
            "young_form": self.young_form,
            "mature_form": self.mature_form,
            "mastered_form": self.mastered_form,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "KnownWordAmounts":
        data = data or {}
        return cls(
            young=_safe_int(data.get("young")),
            mature=_safe_int(data.get("mature")),
            mastered=_safe_int(data.get("mastered")),
            blacklisted=_safe_int(data.get("blacklisted")),
            word_set_mastered=_safe_int(data.get("word_set_mastered")),
            derivation_covered=_safe_int(data.get("derivation_covered")),
            young_form=_safe_int(data.get("young_form")),
            mature_form=_safe_int(data.get("mature_form")),
            mastered_form=_safe_int(data.get("mastered_form")),
        )


def _pick_title(language: str, original: str, romaji: str, english: str) -> str:
    if language == "english":
        return english or romaji or original
    if language == "romaji":
        return romaji or original or english
    return original or romaji or english


def join_titles(parent_title: str, sub_title: str) -> str:
    """'Parent - Episode 1', unless the title already starts with the parent's."""
    p = (parent_title or "").strip()
    s = (sub_title or "").strip()
    if not p or not s or s.lower().startswith(p.lower()):
        return s or p
    return f"{p} - {s}"


@dataclass
class MediaDeck:
    deck_id: int
    media_type: int
    original_title: str
    romaji_title: str = ""
    english_title: str = ""
    cover_name: str = ""
    coverage: float = 0.0
    young_coverage: float = 0.0
    unique_coverage: float = 0.0
    young_unique_coverage: float = 0.0
    readable_sentences: float | None = None
    i_plus_one_sentences: float | None = None
    word_count: int = 0
    unique_word_count: int = 0
    character_count: int = 0
    difficulty: float = 0.0
    children_deck_count: int = 0
    parent_deck_id: int | None = None
    study_deck_id: int | None = None
    study_deck_type: int | None = None
    study_deck_type_label: str = ""
    media_list_status: int | None = None
    building: bool = False
    # Only filled in for Study Decks of an episode or volume.
    parent_original_title: str = ""
    parent_romaji_title: str = ""
    parent_english_title: str = ""

    @property
    def total_coverage(self) -> float:
        return min(max(self.coverage, 0.0) + max(self.young_coverage, 0.0), 100.0)

    @property
    def total_unique_coverage(self) -> float:
        return min(max(self.unique_coverage, 0.0) + max(self.young_unique_coverage, 0.0), 100.0)

    @property
    def media_label(self) -> str:
        if self.media_list_status is not None:
            return self.study_deck_type_label or "Combined list"
        if self.study_deck_id is not None:
            if self.study_deck_type == STUDY_DECK_TYPE_MEDIA and self.media_type in MEDIA_TYPE_LABELS:
                return MEDIA_TYPE_LABELS[self.media_type]
            return self.study_deck_type_label or STUDY_DECK_TYPE_LABELS.get(self.study_deck_type or -1, "Study deck")
        return MEDIA_TYPE_LABELS.get(self.media_type, "Media")

    @property
    def media_short_label(self) -> str:
        if self.media_list_status is not None:
            return "List"
        if self.study_deck_id is not None:
            if self.study_deck_type == STUDY_DECK_TYPE_MEDIA and self.media_type in MEDIA_TYPE_SHORT_LABELS:
                return MEDIA_TYPE_SHORT_LABELS[self.media_type]
            return self.study_deck_type_label or "Study"
        return MEDIA_TYPE_SHORT_LABELS.get(self.media_type, "Media")

    @property
    def has_example_sentences(self) -> bool:
        if self.media_list_status is not None:
            return True
        if self.study_deck_id is not None:
            if self.study_deck_type == STUDY_DECK_TYPE_MEDIA:
                return media_has_example_sentences(self.media_type)
            return self.study_deck_type == STUDY_DECK_TYPE_MEDIA_GROUP
        return media_has_example_sentences(self.media_type)

    def title_for(self, language: str) -> str:
        return _pick_title(language, self.original_title, self.romaji_title, self.english_title)

    def parent_title_for(self, language: str) -> str:
        return _pick_title(language, self.parent_original_title, self.parent_romaji_title, self.parent_english_title)

    def full_title_for(self, language: str) -> str:
        return join_titles(self.parent_title_for(language), self.title_for(language))

    def secondary_title_for(self, language: str) -> str:
        """The title in another language. Episodes give their show's, since "Episode 1" says nothing."""
        if self.parent_title_for(language):
            primary = self.parent_title_for(language)
            others = (self.parent_romaji_title, self.parent_english_title, self.parent_original_title)
        else:
            primary = self.title_for(language)
            others = (self.romaji_title, self.english_title, self.original_title)
        return next((title for title in others if title and title != primary), "")

    def to_dict(self) -> dict[str, Any]:
        return {
            "deck_id": self.deck_id,
            "media_type": self.media_type,
            "original_title": self.original_title,
            "romaji_title": self.romaji_title,
            "english_title": self.english_title,
            "cover_name": self.cover_name,
            "coverage": self.coverage,
            "young_coverage": self.young_coverage,
            "unique_coverage": self.unique_coverage,
            "young_unique_coverage": self.young_unique_coverage,
            "readable_sentences": self.readable_sentences,
            "i_plus_one_sentences": self.i_plus_one_sentences,
            "word_count": self.word_count,
            "unique_word_count": self.unique_word_count,
            "character_count": self.character_count,
            "difficulty": self.difficulty,
            "children_deck_count": self.children_deck_count,
            "parent_deck_id": self.parent_deck_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MediaDeck":
        parent_raw = data.get("parent_deck_id")
        parent_id = _safe_int(parent_raw) if parent_raw is not None else None
        if parent_id == 0:
            parent_id = None
        return cls(
            deck_id=_safe_int(data.get("deck_id")),
            media_type=_safe_int(data.get("media_type")),
            original_title=str(data.get("original_title") or ""),
            romaji_title=str(data.get("romaji_title") or ""),
            english_title=str(data.get("english_title") or ""),
            cover_name=str(data.get("cover_name") or ""),
            coverage=_safe_float(data.get("coverage")),
            young_coverage=_safe_float(data.get("young_coverage")),
            unique_coverage=_safe_float(data.get("unique_coverage")),
            young_unique_coverage=_safe_float(data.get("young_unique_coverage")),
            readable_sentences=_optional_float(data.get("readable_sentences")),
            i_plus_one_sentences=_optional_float(data.get("i_plus_one_sentences")),
            word_count=_safe_int(data.get("word_count")),
            unique_word_count=_safe_int(data.get("unique_word_count")),
            character_count=_safe_int(data.get("character_count")),
            difficulty=_safe_float(data.get("difficulty")),
            children_deck_count=_safe_int(data.get("children_deck_count")),
            parent_deck_id=parent_id,
        )

    @classmethod
    def from_api(cls, item: dict[str, Any]) -> "MediaDeck":
        difficulty = item.get("difficultyRaw")
        if difficulty is None:
            difficulty = item.get("difficulty")
        parent_raw = item.get("parentDeckId")
        parent_id = _safe_int(parent_raw) if parent_raw is not None else None
        if parent_id == 0:
            parent_id = None
        return cls(
            deck_id=_safe_int(item.get("deckId")),
            media_type=_safe_int(item.get("mediaType")),
            original_title=str(item.get("originalTitle") or ""),
            romaji_title=str(item.get("romajiTitle") or ""),
            english_title=str(item.get("englishTitle") or ""),
            cover_name=str(item.get("coverName") or ""),
            coverage=max(0.0, min(100.0, _safe_float(item.get("coverage")))),
            young_coverage=max(0.0, min(100.0, _safe_float(item.get("youngCoverage")))),
            unique_coverage=max(0.0, min(100.0, _safe_float(item.get("uniqueCoverage")))),
            young_unique_coverage=max(0.0, min(100.0, _safe_float(item.get("youngUniqueCoverage")))),
            readable_sentences=_optional_float(item.get("readableSentences")),
            i_plus_one_sentences=_optional_float(item.get("iPlusOneSentences")),
            word_count=max(0, _safe_int(item.get("wordCount"))),
            unique_word_count=max(0, _safe_int(item.get("uniqueWordCount"))),
            character_count=max(0, _safe_int(item.get("characterCount"))),
            difficulty=_safe_float(difficulty),
            children_deck_count=max(0, _safe_int(item.get("childrenDeckCount"))),
            parent_deck_id=parent_id,
        )


    @classmethod
    def from_study_deck_api(cls, item: dict[str, Any]) -> "MediaDeck":
        study_id = max(0, _safe_int(item.get("userStudyDeckId")))
        deck_type = _safe_int(item.get("deckType"), -1)
        linked_deck_id = max(0, _safe_int(item.get("deckId")))
        name = str(item.get("name") or "").strip()
        orig = str(item.get("title") or "").strip() or name
        romaji = str(item.get("romajiTitle") or "").strip() or name
        english = str(item.get("englishTitle") or "").strip() or name
        cover = str(item.get("coverName") or "").strip()
        if not cover or cover == "nocover.jpg":
            cover = str(item.get("parentCoverName") or "").strip() or cover
        if not cover:
            group_covers = item.get("groupCoverNames")
            if isinstance(group_covers, list):
                for c in group_covers:
                    if isinstance(c, str) and c.strip():
                        cover = c.strip()
                        break
        type_label = STUDY_DECK_TYPE_LABELS.get(deck_type, "Study deck")
        if deck_type == STUDY_DECK_TYPE_MEDIA_GROUP:
            type_label = MEDIA_GROUP_KIND_LABELS.get(_safe_int(item.get("groupKind")), type_label)
        total_words = max(0, _safe_int(item.get("totalWords")))
        mature_plus = max(0, _safe_int(item.get("matureCount"))) + max(0, _safe_int(item.get("masteredCount")))
        young = max(0, _safe_int(item.get("youngCount")))
        cov = min(100.0, (mature_plus / total_words) * 100.0) if total_words > 0 else 0.0
        ycov = min(100.0 - cov, (young / total_words) * 100.0) if total_words > 0 else 0.0
        return cls(
            deck_id=linked_deck_id if (deck_type == STUDY_DECK_TYPE_MEDIA and linked_deck_id > 0) else study_id,
            media_type=max(0, _safe_int(item.get("mediaType"))),
            original_title=orig,
            romaji_title=romaji,
            english_title=english,
            cover_name=cover,
            coverage=cov,
            young_coverage=ycov,
            word_count=total_words,
            unique_word_count=total_words,
            difficulty=-1.0,
            children_deck_count=0,
            study_deck_id=study_id,
            study_deck_type=deck_type,
            study_deck_type_label=type_label,
            building=bool(item.get("building", False)),
            parent_deck_id=_safe_int(item.get("parentDeckId")) or None,
            parent_original_title=str(item.get("parentTitle") or "").strip(),
            parent_romaji_title=str(item.get("parentRomajiTitle") or "").strip(),
            parent_english_title=str(item.get("parentEnglishTitle") or "").strip(),
        )


@dataclass
class FrequencyRankEntry:
    rank: int = 0
    percentage: float = 0.0
    amount: int = 0

    @classmethod
    def from_api(cls, data: dict[str, Any] | None) -> "FrequencyRankEntry":
        data = data if isinstance(data, dict) else {}
        return cls(
            rank=max(0, _safe_int(data.get("rank"))),
            percentage=_safe_float(data.get("percentage")),
            amount=max(0, _safe_int(data.get("amount"))),
        )


@dataclass
class FrequencyListRank:
    list_id: int = 0
    name: str = ""
    rank: int = 0

    @classmethod
    def from_api(cls, data: dict[str, Any] | None) -> "FrequencyListRank":
        data = data if isinstance(data, dict) else {}
        return cls(
            list_id=max(0, _safe_int(data.get("id"))),
            name=str(data.get("name") or "").strip(),
            rank=max(0, _safe_int(data.get("rank"))),
        )


@dataclass
class CustomFrequencyList:
    list_id: int = 0
    name: str = ""
    is_saved: bool = True
    status: str = ""

    @classmethod
    def from_api(cls, data: dict[str, Any] | None) -> "CustomFrequencyList":
        data = data if isinstance(data, dict) else {}
        return cls(
            list_id=max(0, _safe_int(data.get("id"))),
            name=str(data.get("name") or "").strip(),
            is_saved=bool(data.get("isSaved", True)),
            status=str(data.get("status") or "").strip().lower(),
        )


@dataclass
class WordFrequencyRanks:
    global_rank: FrequencyRankEntry = field(default_factory=FrequencyRankEntry)
    by_type: dict[int, FrequencyRankEntry] = field(default_factory=dict)
    lists: list[FrequencyListRank] = field(default_factory=list)
    resolved_list_id: int = 0
    resolved_list_name: str = ""
    resolved_rank: int = 0

    @classmethod
    def from_api(cls, data: dict[str, Any] | None) -> "WordFrequencyRanks":
        data = data if isinstance(data, dict) else {}
        raw_by_type = data.get("byType")
        by_type: dict[int, FrequencyRankEntry] = {}
        if isinstance(raw_by_type, dict):
            for k, v in raw_by_type.items():
                mt = _safe_int(k)
                if mt > 0 and isinstance(v, dict):
                    entry = FrequencyRankEntry.from_api(v)
                    if entry.rank > 0:
                        by_type[mt] = entry
        lists: list[FrequencyListRank] = []
        raw_lists = data.get("lists")
        if isinstance(raw_lists, list):
            for item in raw_lists:
                if isinstance(item, dict):
                    lr = FrequencyListRank.from_api(item)
                    if lr.name and lr.rank > 0:
                        lists.append(lr)
        resolved = data.get("resolved") if isinstance(data.get("resolved"), dict) else {}
        resolved_list_id = max(0, _safe_int(resolved.get("listId")))
        resolved_list_name = str(resolved.get("listName") or "").strip()
        resolved_rank = max(0, _safe_int(resolved.get("rank")))
        return cls(
            global_rank=FrequencyRankEntry.from_api(data.get("global")),
            by_type=by_type,
            lists=lists,
            resolved_list_id=resolved_list_id,
            resolved_list_name=resolved_list_name,
            resolved_rank=resolved_rank,
        )


@dataclass
class CustomExampleSentence:
    sentence_id: int = 0
    text: str = ""
    source: str = ""
    sort_order: int = 0

    @classmethod
    def from_api(cls, data: dict[str, Any] | None) -> "CustomExampleSentence":
        data = data if isinstance(data, dict) else {}
        return cls(
            sentence_id=max(0, _safe_int(data.get("userExampleSentenceId"))),
            text=str(data.get("text") or ""),
            source=str(data.get("source") or ""),
            sort_order=max(0, _safe_int(data.get("sortOrder"))),
        )


@dataclass
class DifficultySentencesPage:
    sentences: list["ExampleSentence"] = field(default_factory=list)
    min_difficulty: float = 0.0
    max_difficulty: float = 0.0
    searched_band_min: float = 0.0
    searched_band_max: float = 0.0


@dataclass
class SentenceFurigana:
    position: int
    length: int
    reading: str


@dataclass
class AudioSettings:
    tts_voice: str = ""
    tts_word_voices: list[str] = field(default_factory=list)
    tts_sentence_voices: list[str] = field(default_factory=list)

    @classmethod
    def from_api(cls, data: dict[str, Any] | None) -> "AudioSettings":
        data = data if isinstance(data, dict) else {}

        def _clean_list(raw: object) -> list[str]:
            if not isinstance(raw, list):
                return []
            return [str(v).strip() for v in raw if isinstance(v, str) and v.strip()]

        return cls(
            tts_voice=str(data.get("ttsVoice") or "").strip(),
            tts_word_voices=_clean_list(data.get("ttsWordVoices")),
            tts_sentence_voices=_clean_list(data.get("ttsSentenceVoices")),
        )

    def pick_voice(self, kind: str) -> str:
        """Picks a server voice ID for 'word' or 'sentence', skipping browser-only 'system'."""
        raw_list = self.tts_word_voices if kind == "word" else self.tts_sentence_voices
        server_voices = [v for v in raw_list if v.lower() != "system"]
        if server_voices:
            return random.choice(server_voices)
        if self.tts_voice and self.tts_voice.lower() != "system":
            return self.tts_voice
        return ""


@dataclass
class TtsAudio:
    data: bytes
    is_fallback: bool = False
    content_type: str = "audio/ogg"


@dataclass
class ExampleSentence:
    sentence_id: int = 0
    text: str = ""
    word_position: int = 0
    word_length: int = 0
    source_deck_id: int | None = None
    source_parent_deck_id: int | None = None
    source_original_title: str = ""
    source_romaji_title: str = ""
    source_english_title: str = ""
    source_parent_original_title: str = ""
    source_parent_romaji_title: str = ""
    source_parent_english_title: str = ""
    source_media_type: int = 0
    furigana: list[SentenceFurigana] = field(default_factory=list)

    def source_parts_for(self, language: str) -> tuple[str, str]:
        parent = _pick_title(
            language,
            self.source_parent_original_title,
            self.source_parent_romaji_title,
            self.source_parent_english_title,
        )
        child = _pick_title(
            language,
            self.source_original_title,
            self.source_romaji_title,
            self.source_english_title,
        )
        return parent, child

    def source_title_for(self, language: str) -> str:
        parent, child = self.source_parts_for(language)
        if parent and child and not child.lower().startswith(parent.lower()):
            return f"{parent} - {child}"
        return child or parent

    @property
    def media_label(self) -> str:
        return MEDIA_TYPE_SHORT_LABELS.get(self.source_media_type, "")

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> "ExampleSentence":
        src = data.get("sourceDeck") if isinstance(data.get("sourceDeck"), dict) else {}
        parent = data.get("sourceDeckParent") if isinstance(data.get("sourceDeckParent"), dict) else {}
        src_id = _safe_int(src.get("deckId")) or None
        parent_id = _safe_int(parent.get("deckId")) or None
        text = str(data.get("text") or "")
        # Jiten counts emoji and rare kanji such as 𠮟 as two characters. Python counts one.
        offsets = [i for i, char in enumerate(text) for _ in range(2 if ord(char) > 0xFFFF else 1)] + [len(text)]

        def span(pos: int, length: int) -> tuple[int, int]:
            if pos + length >= len(offsets):
                return pos, length  # Past the end. Rendering handles it.
            return offsets[pos], offsets[pos + length] - offsets[pos]

        word_position, word_length = span(
            max(0, _safe_int(data.get("wordPosition"))), max(0, _safe_int(data.get("wordLength")))
        )
        raw_furi = data.get("furigana")
        furigana: list[SentenceFurigana] = []
        if isinstance(raw_furi, list):
            for item in raw_furi:
                if not isinstance(item, dict):
                    continue
                pos = _safe_int(item.get("position"), -1)
                length = _safe_int(item.get("length"), 0)
                reading = str(item.get("reading") or "")
                if pos >= 0 and length > 0 and reading:
                    pos, length = span(pos, length)
                    furigana.append(SentenceFurigana(position=pos, length=length, reading=reading))
        return cls(
            sentence_id=_safe_int(data.get("sentenceId")),
            text=text,
            word_position=word_position,
            word_length=word_length,
            source_deck_id=src_id,
            source_parent_deck_id=parent_id,
            source_original_title=str(src.get("originalTitle") or ""),
            source_romaji_title=str(src.get("romajiTitle") or ""),
            source_english_title=str(src.get("englishTitle") or ""),
            source_parent_original_title=str(parent.get("originalTitle") or ""),
            source_parent_romaji_title=str(parent.get("romajiTitle") or ""),
            source_parent_english_title=str(parent.get("englishTitle") or ""),
            source_media_type=_safe_int(src.get("mediaType") or parent.get("mediaType")),
            furigana=furigana,
        )


@dataclass
class DeckPage:
    decks: list[MediaDeck]
    total_items: int
    page_size: int = 50
    offset: int = 0


@dataclass
class DeckDetailPage:
    main_deck: MediaDeck
    subdecks: list[MediaDeck]
    total_items: int
    page_size: int
    offset: int
    parent_deck: MediaDeck | None = None

    @property
    def has_more(self) -> bool:
        return self.offset + len(self.subdecks) < self.total_items


@dataclass
class DownloadOptions:
    mode: str = "manual"
    manual_type: int = DOWNLOAD_TYPE_TOP_DECK_FREQ
    order: int = DEFAULT_ORDER
    min_frequency: int = 0
    max_frequency: int = 5000
    frequency_source: int | None = None
    occurrence_op: str = DEFAULT_OCCURRENCE_OP
    occurrence_threshold: int = DEFAULT_OCCURRENCE_THRESHOLD
    target_percentage: float = DEFAULT_TARGET_PERCENTAGE
    start_from_known: bool = True
    exclude_kana: bool = False
    exclude_example_sentences: bool = False
    exclude_mature_mastered_blacklisted: bool = False
    exclude_all_tracked_words: bool = False

    @classmethod
    def from_preferences(cls, prefs: DownloadPreferences) -> "DownloadOptions":
        return cls(
            mode=prefs.mode,
            manual_type=prefs.manual_type,
            order=prefs.order,
            min_frequency=prefs.min_frequency,
            max_frequency=prefs.max_frequency,
            frequency_source=prefs.frequency_source,
            occurrence_op=prefs.occurrence_op,
            occurrence_threshold=prefs.occurrence_threshold,
            target_percentage=prefs.target_percentage,
            start_from_known=prefs.start_from_known,
            exclude_kana=prefs.exclude_kana,
            exclude_example_sentences=prefs.exclude_example_sentences,
            exclude_mature_mastered_blacklisted=prefs.exclude_mature_mastered_blacklisted,
            exclude_all_tracked_words=prefs.exclude_all_tracked_words,
        )

    def to_preferences(self) -> DownloadPreferences:
        return DownloadPreferences(
            mode=self.mode,
            manual_type=self.manual_type,
            order=self.order,
            min_frequency=self.min_frequency,
            max_frequency=self.max_frequency,
            frequency_source=self.frequency_source,
            occurrence_op=self.occurrence_op,
            occurrence_threshold=self.occurrence_threshold,
            target_percentage=self.target_percentage,
            start_from_known=self.start_from_known,
            exclude_kana=self.exclude_kana,
            exclude_example_sentences=self.exclude_example_sentences,
            exclude_mature_mastered_blacklisted=self.exclude_mature_mastered_blacklisted,
            exclude_all_tracked_words=self.exclude_all_tracked_words,
        )


def exclusions_apply(options: DownloadOptions) -> bool:
    """In coverage-from-known mode Jiten handles known words itself, so exclusion flags stay off."""
    return options.mode != "target" or not options.start_from_known


def local_word_count(deck: MediaDeck, options: DownloadOptions, *, authenticated: bool) -> int | None:
    """Computes the preview word count locally when no server-only filter is active."""
    if options.mode != "manual":
        return None
    if options.manual_type not in (DOWNLOAD_TYPE_FULL, DOWNLOAD_TYPE_TOP_DECK_FREQ, DOWNLOAD_TYPE_TOP_CHRONOLOGICAL):
        return None
    if options.exclude_kana:
        return None
    if authenticated and (options.exclude_mature_mastered_blacklisted or options.exclude_all_tracked_words):
        return None

    total = max(0, deck.unique_word_count)
    if options.manual_type == DOWNLOAD_TYPE_FULL:
        return total

    low = max(0, min(total, int(options.min_frequency)))
    high = max(0, min(total, int(options.max_frequency)))
    return max(0, high - low)


def build_download_payload(
    options: DownloadOptions,
    *,
    authenticated: bool,
    has_example_sentences: bool = True,
    is_global_dynamic: bool = False,
) -> dict[str, Any]:
    """Builds a DeckDownloadRequest JSON body matching Jiten's API contract."""
    apply_exclusions = True if is_global_dynamic else exclusions_apply(options)
    exclude_kana = bool(apply_exclusions and options.exclude_kana)
    exclude_mature = bool(apply_exclusions and authenticated and options.exclude_mature_mastered_blacklisted)
    exclude_tracked = bool(apply_exclusions and authenticated and options.exclude_all_tracked_words)
    exclude_sentences = bool(has_example_sentences and options.exclude_example_sentences)

    payload: dict[str, Any] = {
        "format": DECK_FORMAT_ANKI,
        "downloadType": DOWNLOAD_TYPE_FULL,
        "order": ORDER_GLOBAL_FREQ if is_global_dynamic else int(options.order),
        "minFrequency": 0,
        "maxFrequency": 0,
        "excludeKana": exclude_kana,
        "excludeMatureMasteredBlacklisted": exclude_mature,
        "excludeAllTrackedWords": exclude_tracked,
        "excludeExampleSentences": exclude_sentences,
        "targetPercentage": None,
        "startFromKnown": False,
        "minOccurrences": None,
        "maxOccurrences": None,
        "frequencySource": None,
    }

    if is_global_dynamic:
        return payload

    if options.mode == "target":
        if not authenticated:
            raise JitenError("auth", "Target coverage mode requires a Jiten API key.")
        payload["downloadType"] = DOWNLOAD_TYPE_TARGET_COVERAGE
        payload["targetPercentage"] = round(max(1.0, min(100.0, float(options.target_percentage))), 1)
        payload["startFromKnown"] = bool(options.start_from_known)
    elif options.mode == "occurrence":
        threshold = max(1, int(options.occurrence_threshold))
        payload["downloadType"] = DOWNLOAD_TYPE_OCCURRENCE_COUNT
        if options.occurrence_op == "lte":
            payload["maxOccurrences"] = threshold
        else:
            payload["minOccurrences"] = threshold
    else:
        dtype = int(options.manual_type)
        payload["downloadType"] = dtype
        if dtype != DOWNLOAD_TYPE_FULL:
            low = max(0, min(MAX_GLOBAL_FREQ, int(options.min_frequency)))
            high = max(low, min(MAX_GLOBAL_FREQ, int(options.max_frequency)))
            payload["minFrequency"] = low
            payload["maxFrequency"] = high

    uses_global_freq = (
        (options.mode == "manual" and int(options.manual_type) == DOWNLOAD_TYPE_TOP_GLOBAL_FREQ)
        or int(options.order) == ORDER_GLOBAL_FREQ
    )
    if uses_global_freq and options.frequency_source:
        payload["frequencySource"] = int(options.frequency_source)

    return payload


def count_cache_key(deck_id: int, payload: dict[str, Any], account_key_id: str) -> str:
    """Stable cache key for a vocabulary-count request."""
    relevant = dict(payload)
    # Order and example sentences do not affect the vocabulary count.
    relevant.pop("order", None)
    relevant.pop("excludeExampleSentences", None)
    if relevant.get("downloadType") != DOWNLOAD_TYPE_TOP_GLOBAL_FREQ:
        relevant.pop("frequencySource", None)
    return f"{account_key_id}:{deck_id}:{json.dumps(relevant, sort_keys=True, separators=(',', ':'))}"


class JitenClient:
    def __init__(self, base_url: str, api_key: str = "", timeout: float = 120.0, min_interval: float = 0.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self.timeout = timeout
        # Spread out back-to-back requests (e.g. large first syncs).
        self.min_interval = min_interval
        self._last_request: float | None = None

    def me(self) -> JitenUser:
        if not self.api_key:
            raise JitenError("auth", "No Jiten API key set.")
        data = self._request("GET", ME_PATH, timeout=15.0, require_auth=True)
        if not isinstance(data, dict):
            raise JitenError("server", "Jiten sent an unexpected response.")
        return JitenUser(
            id=str(data.get("id") or ""),
            username=str(data.get("userName") or ""),
            display_name=str(data.get("displayName") or ""),
        )

    def has_jiten_plus(self) -> bool:
        data = self._request("GET", PLUS_STATUS_PATH, timeout=15.0, require_auth=True)
        tier = data.get("tier") if isinstance(data, dict) else None
        if not isinstance(tier, str) or not tier:
            raise JitenError("server", "Jiten sent an unexpected response.")
        return tier.lower() != "none"  # "trial" or "full"

    def import_cards(
        self,
        entries: list[dict],
        parse_words: bool,
        *,
        batch_id: str | None = None,
        deck_name: str | None = None,
    ) -> dict:
        body: dict[str, Any] = {"cards": entries, "overwrite": True, "parseWords": parse_words}
        if batch_id:
            body["batchId"] = batch_id
        if deck_name:
            body["deckName"] = deck_name
        data = self._request("POST", IMPORT_PATH, body=body, compress=True, require_auth=True)
        if not isinstance(data, dict):
            raise JitenError("server", "Jiten sent an unexpected response.")
        return data

    def cards(self) -> list[dict]:
        """Every card on the account, as the site's vocabulary page lists them."""
        data = self._request("GET", CARDS_PATH, timeout=300.0, require_auth=True)
        if not isinstance(data, list):
            raise JitenError("server", "Jiten sent an unexpected cards response.")
        return data

    def export(self) -> bytes:
        """Full backup of the account's cards and review history."""
        if not self.api_key:
            raise JitenError("auth", "No Jiten API key set.")
        raw = self._request("GET", EXPORT_PATH, timeout=600.0, as_bytes=True, require_auth=True)
        if not raw:
            raise JitenError("server", "Jiten returned an empty backup file.")
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise JitenError("server", "Jiten returned an invalid backup file.") from None
        if not isinstance(parsed, (dict, list)):
            raise JitenError("server", "Jiten returned an invalid backup file.")
        return raw

    def resolve_words(
        self,
        pairs: list[tuple[str, str]],
        parse_words: bool,
    ) -> dict[tuple[str, str], tuple[int, int] | None]:
        """Which Jiten word each (word, reading) lands on, using the same matching as the import."""
        batch = RESOLVE_BATCH_PARSED if parse_words else RESOLVE_BATCH
        result: dict[tuple[str, str], tuple[int, int] | None] = {pair: None for pair in pairs}
        for i in range(0, len(pairs), batch):
            body = {"pairs": [{"word": w, "reading": r} for w, r in pairs[i : i + batch]], "parseWords": parse_words}
            data = self._request("POST", RESOLVE_PATH, body=body, require_auth=True)
            if not isinstance(data, dict):
                raise JitenError("server", "Jiten sent an unexpected response.")
            for hit in data.get("resolved") or []:
                if not isinstance(hit, dict):
                    continue
                pair = (str(hit.get("word") or ""), str(hit.get("reading") or ""))
                if pair not in result:
                    continue
                wid = hit.get("wordId")
                ridx = hit.get("readingIndex")
                if wid is None or ridx is None:
                    continue
                try:
                    result[pair] = (int(wid), int(ridx))
                except (TypeError, ValueError):
                    continue
        return result

    def known_word_amounts(self) -> KnownWordAmounts:
        if not self.api_key:
            raise JitenError("auth", "No Jiten API key set.")
        data = self._request("GET", KNOWN_AMOUNT_PATH, timeout=20.0, require_auth=True)
        if not isinstance(data, dict):
            raise JitenError("server", "Jiten sent an unexpected response.")
        return KnownWordAmounts(
            young=max(0, _safe_int(data.get("young"))),
            mature=max(0, _safe_int(data.get("mature"))),
            mastered=max(0, _safe_int(data.get("mastered"))),
            blacklisted=max(0, _safe_int(data.get("blacklisted"))),
            word_set_mastered=max(0, _safe_int(data.get("wordSetMastered"))),
            derivation_covered=max(0, _safe_int(data.get("derivationCovered"))),
            young_form=max(0, _safe_int(data.get("youngForm"))),
            mature_form=max(0, _safe_int(data.get("matureForm"))),
            mastered_form=max(0, _safe_int(data.get("masteredForm"))),
        )

    def media_decks(
        self,
        source: str = "catalog",
        *,
        title_filter: str = "",
        media_type: int | None = None,
        sort_by: str = "popularity",
        sort_order: int | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> DeckPage:
        src = source if source in VALID_SOURCES else "catalog"
        if src in AUTH_ONLY_SOURCES and not self.api_key:
            raise JitenError("auth", "Add a Jiten API key in Settings to browse your personal lists.")

        if sort_order is None:
            resolved_order = 0 if sort_by in ("title", "difficulty") else 1
        else:
            resolved_order = 0 if int(sort_order) == 0 else 1

        params: dict[str, Any] = {
            "limit": max(1, min(50, int(limit))),
            "offset": max(0, int(offset)),
            "sortBy": sort_by,
            "sortOrder": resolved_order,
        }
        cleaned_title = (title_filter or "").strip()
        if cleaned_title:
            params["titleFilter"] = cleaned_title
        if media_type is not None and 1 <= int(media_type) <= 11:
            params["mediaType"] = int(media_type)
        if src == "favourites":
            params["favourite"] = "true"
        elif src in ("ongoing", "planning", "paused", "completed"):
            params["status"] = src

        path = f"{MEDIA_DECKS_PATH}?{urlencode(params)}"
        data = self._request("GET", path, timeout=25.0, require_auth=src in AUTH_ONLY_SOURCES)
        if not isinstance(data, dict):
            raise JitenError("server", "Jiten sent an unexpected response.")
        raw_items = data.get("data")
        if not isinstance(raw_items, list):
            raise JitenError("server", "Jiten sent an unexpected deck list.")
        decks = [MediaDeck.from_api(item) for item in raw_items if isinstance(item, dict) and item.get("deckId")]
        total = max(len(decks), _safe_int(data.get("totalItems"), len(decks)))
        page_size = max(1, _safe_int(data.get("pageSize"), int(limit)))
        current_offset = max(0, _safe_int(data.get("currentOffset"), int(offset)))
        return DeckPage(decks=decks, total_items=total, page_size=page_size, offset=current_offset)

    def media_decks_by_ids(self, deck_ids: list[int]) -> dict[int, MediaDeck]:
        """Fetches top-level media decks in batches via GET /api/media-deck/get-media-decks?deckIds=...

        Returns {deck_id: MediaDeck} for matched top-level decks. If a server appears to ignore
        deckIds (returns unrequested IDs), stops batching and returns {} so callers fall back
        to per-deck deck_detail() requests cleanly.
        """
        unique_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in deck_ids:
            did = int(raw_id or 0)
            if did > 0 and did not in seen:
                seen.add(did)
                unique_ids.append(did)
        if not unique_ids:
            return {}

        found: dict[int, MediaDeck] = {}
        for start in range(0, len(unique_ids), MAX_DECK_IDS_BATCH):
            chunk = unique_ids[start : start + MAX_DECK_IDS_BATCH]
            chunk_set = set(chunk)
            params: dict[str, Any] = {
                "deckIds": ",".join(str(d) for d in chunk),
                "limit": len(chunk),
                "offset": 0,
            }
            path = f"{MEDIA_DECKS_PATH}?{urlencode(params)}"
            data = self._request("GET", path, timeout=25.0, require_auth=False)
            if not isinstance(data, dict):
                raise JitenError("server", "Jiten sent an unexpected response.")
            raw_items = data.get("data")
            if not isinstance(raw_items, list):
                raise JitenError("server", "Jiten sent an unexpected deck list.")
            parsed = [
                MediaDeck.from_api(item)
                for item in raw_items
                if isinstance(item, dict) and item.get("deckId")
            ]
            # Older servers that ignore unknown query params return unrelated catalog rows.
            if any(d.deck_id not in chunk_set for d in parsed):
                return {}
            for deck in parsed:
                if deck.original_title or deck.english_title or deck.romaji_title:
                    found[deck.deck_id] = deck
        return found

    def deck_detail(self, deck_id: int, *, offset: int = 0) -> DeckDetailPage:
        params: dict[str, Any] = {}
        if offset > 0:
            params["offset"] = int(offset)
        query = f"?{urlencode(params)}" if params else ""
        path = f"{MEDIA_DECK_PREFIX}/{int(deck_id)}/detail{query}"
        data = self._request("GET", path, timeout=25.0, require_auth=False)
        if not isinstance(data, dict):
            raise JitenError("server", "Jiten sent an unexpected deck detail response.")
        inner = data.get("data")
        if inner is None and "data" in data:
            raise JitenError("bad_request", "This deck was not found on Jiten.", status=404)
        if not isinstance(inner, dict):
            raise JitenError("server", "Jiten sent an unexpected deck detail payload.")
        raw_main = inner.get("mainDeck")
        if not isinstance(raw_main, dict):
            raise JitenError("server", "Jiten did not return deck details.")
        main_deck = MediaDeck.from_api(raw_main)
        raw_parent = inner.get("parentDeck")
        parent_deck = MediaDeck.from_api(raw_parent) if isinstance(raw_parent, dict) and raw_parent.get("deckId") else None
        raw_subs = inner.get("subDecks") or []
        subdecks = [MediaDeck.from_api(item) for item in raw_subs if isinstance(item, dict) and item.get("deckId")]
        total = max(len(subdecks), _safe_int(data.get("totalItems"), len(subdecks)))
        page_size = max(1, _safe_int(data.get("pageSize"), max(len(subdecks), 1)))
        current_offset = max(0, _safe_int(data.get("currentOffset"), int(offset)))
        return DeckDetailPage(
            main_deck=main_deck,
            subdecks=subdecks,
            total_items=total,
            page_size=page_size,
            offset=current_offset,
            parent_deck=parent_deck,
        )

    def deck_sentence_summary(self, deck_id: int) -> tuple[float, float] | None:
        """Returns (readable_pct, i_plus_one_pct) for a deck (Jiten+), or None if unavailable."""
        path = f"{MEDIA_DECK_PREFIX}/{int(deck_id)}/sentence-summary"
        try:
            data = self._request("GET", path, timeout=15.0, require_auth=True)
        except JitenError as err:
            if err.status == 404:
                return None
            raise
        if not isinstance(data, dict) or not data.get("hasData"):
            return None
        total = _safe_int(data.get("total"))
        if total <= 0:
            return None
        readable = max(0, _safe_int(data.get("readable")))
        one_unknown = max(0, _safe_int(data.get("oneUnknown")))
        readable_pct = max(0.0, min(100.0, (readable / total) * 100.0))
        i_plus_one_pct = max(0.0, min(100.0 - readable_pct, (one_unknown / total) * 100.0))
        return round(readable_pct, 2), round(i_plus_one_pct, 2)

    def _post_vocabulary_count(self, path: str, payload: dict[str, Any], *, require_auth: bool) -> int:
        data = self._request("POST", path, body=payload, timeout=30.0, require_auth=require_auth)
        if isinstance(data, bool) or not isinstance(data, int):
            raise JitenError("server", "Jiten sent an unexpected word count response.")
        return max(0, data)

    def _post_download_apkg(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        require_auth: bool,
        timeout: float = 120.0,
    ) -> bytes:
        raw = self._request(
            "POST",
            path,
            body=payload,
            timeout=timeout,
            as_bytes=True,
            require_auth=require_auth,
            accept="application/x-binary, application/octet-stream, */*;q=0.1",
            max_bytes=MAX_APKG_BYTES,
        )
        if not raw:
            raise JitenError("server", "Jiten returned an empty deck file.")
        return raw

    def _get_csv(self, path: str, *, require_auth: bool, empty_message: str) -> bytes:
        raw = self._request(
            "GET",
            path,
            timeout=45.0,
            as_bytes=True,
            require_auth=require_auth,
            accept="text/csv, text/plain, */*;q=0.1",
            max_bytes=MAX_FREQ_CSV_BYTES,
        )
        if not raw:
            raise JitenError("server", empty_message)
        return raw

    def vocabulary_count(self, deck_id: int, payload: dict[str, Any]) -> int:
        return self._post_vocabulary_count(f"{MEDIA_DECK_PREFIX}/{int(deck_id)}/vocabulary-count", payload, require_auth=False)

    def download_deck(self, deck_id: int, payload: dict[str, Any], *, timeout: float = 120.0) -> bytes:
        return self._post_download_apkg(
            f"{MEDIA_DECK_PREFIX}/{int(deck_id)}/download",
            payload,
            require_auth=False,
            timeout=timeout,
        )

    def study_decks(self, *, title_filter: str = "") -> DeckPage:
        if not self.api_key:
            raise JitenError("auth", "Add a Jiten API key in Settings to browse your Study Decks.")
        data = self._request("GET", STUDY_DECKS_PREFIX, timeout=25.0, require_auth=True)
        if not isinstance(data, list):
            raise JitenError("server", "Jiten sent an unexpected study decks response.")
        decks: list[MediaDeck] = []
        wanted = (title_filter or "").lower().split()
        for item in data:
            if not isinstance(item, dict) or not item.get("userStudyDeckId"):
                continue
            # KanjiDynamic study decks cannot be downloaded as vocabulary .apkg files.
            if _safe_int(item.get("deckType"), -1) == STUDY_DECK_TYPE_KANJI_DYNAMIC:
                continue
            deck = MediaDeck.from_study_deck_api(item)
            if wanted:
                titles = [deck.full_title_for(language) for language in ("original", "romaji", "english")]
                haystack = " ".join([*titles, str(item.get("name") or "")]).lower()
                if not all(word in haystack for word in wanted):
                    continue
            decks.append(deck)
        return DeckPage(decks=decks, total_items=len(decks), page_size=max(1, len(decks)), offset=0)

    def study_deck_vocabulary_count(self, study_deck_id: int, payload: dict[str, Any]) -> int:
        return self._post_vocabulary_count(
            f"{STUDY_DECKS_PREFIX}/{int(study_deck_id)}/vocabulary-count",
            payload,
            require_auth=True,
        )

    def download_study_deck(self, study_deck_id: int, payload: dict[str, Any], *, timeout: float = 120.0) -> bytes:
        return self._post_download_apkg(
            f"{STUDY_DECKS_PREFIX}/{int(study_deck_id)}/download",
            payload,
            require_auth=True,
            timeout=timeout,
        )

    def media_list_vocabulary_count(self, username: str, status: int, payload: dict[str, Any]) -> int:
        safe_user = quote(str(username).strip(), safe="")
        return self._post_vocabulary_count(
            f"{USER_PROFILE_PREFIX}/{safe_user}/media-list/{int(status)}/vocabulary-count",
            payload,
            require_auth=True,
        )

    def download_media_list(
        self,
        username: str,
        status: int,
        payload: dict[str, Any],
        *,
        timeout: float = 120.0,
    ) -> bytes:
        safe_user = quote(str(username).strip(), safe="")
        return self._post_download_apkg(
            f"{USER_PROFILE_PREFIX}/{safe_user}/media-list/{int(status)}/download",
            payload,
            require_auth=True,
            timeout=timeout,
        )

    def frequency_list_csv(self, media_type: int | None = None) -> bytes:
        params: dict[str, str] = {"downloadType": "csv"}
        if media_type is not None and int(media_type) in MEDIA_TYPE_LABELS:
            params["mediaType"] = str(int(media_type))
        return self._get_csv(
            f"{FREQUENCY_LIST_DOWNLOAD_PATH}?{urlencode(params)}",
            require_auth=False,
            empty_message="Jiten returned an empty frequency list.",
        )

    def custom_frequency_list_csv(self, list_id: int) -> bytes:
        return self._get_csv(
            f"{FREQUENCY_LISTS_PATH}/{int(list_id)}/download?format=csv",
            require_auth=True,
            empty_message="Jiten returned an empty custom frequency list.",
        )

    def frequency_ranks(self, word_id: int, reading_index: int, *, include_lists: bool = False) -> WordFrequencyRanks:
        path = f"{VOCAB_PREFIX}/{int(word_id)}/{int(reading_index)}/frequency-ranks"
        if include_lists and self.api_key:
            path += "?includeLists=true"
        data = self._request("GET", path, timeout=15.0, require_auth=False)
        if not isinstance(data, dict):
            raise JitenError("server", "Jiten sent an unexpected frequency response.")
        return WordFrequencyRanks.from_api(data)

    def custom_frequency_lists(self) -> list[CustomFrequencyList]:
        data = self._request("GET", FREQUENCY_LISTS_PATH, timeout=15.0, require_auth=True)
        if not isinstance(data, list):
            raise JitenError("server", "Jiten sent an unexpected frequency lists response.")
        result: list[CustomFrequencyList] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            entry = CustomFrequencyList.from_api(item)
            if entry.list_id > 0 and entry.name and entry.is_saved:
                result.append(entry)
        result.sort(key=lambda item: item.name.lower())
        return result

    def word_known_state(self, word_id: int, reading_index: int) -> list[int]:
        path = f"{VOCAB_PREFIX}/{int(word_id)}/{int(reading_index)}/known-state"
        data = self._request("GET", path, timeout=12.0, require_auth=True)
        if not isinstance(data, list):
            return []
        states: list[int] = []
        for item in data:
            val = _safe_int(item, -1)
            if val in KNOWN_STATE_LABELS and val not in states:
                states.append(val)
        return states

    def parse_sentences(self, sentences: list[str]) -> dict[str, Any]:
        """Splits each sentence into Jiten words, with the account's known states and frequency ranks."""
        data = self._request("POST", "/api/reader/parse", body={"text": sentences}, timeout=90.0, require_auth=True)
        tokens = data.get("tokens") if isinstance(data, dict) else None
        if not isinstance(tokens, list) or len(tokens) != len(sentences) or not isinstance(data.get("vocabulary"), list):
            raise JitenError("server", "Jiten sent an unexpected parser response.")
        return data

    def lookup_known_states(self, pairs: list[tuple[int, int]]) -> dict[tuple[int, int], list[int]]:
        """Batch-fetches Jiten KnownState lists via POST /api/reader/lookup-vocabulary.

        Matches word_known_state (including Word Sets, kana siblings, derivations, and interval maturity).
        """
        unique: list[tuple[int, int]] = []
        seen: set[tuple[int, int]] = set()
        for wid_raw, ridx_raw in pairs:
            wid = _safe_int(wid_raw, 0)
            ridx = _safe_int(ridx_raw, -1)
            if wid <= 0 or ridx < 0 or ridx > 255:
                continue
            key = (wid, ridx)
            if key not in seen:
                seen.add(key)
                unique.append(key)

        out: dict[tuple[int, int], list[int]] = {}
        for i in range(0, len(unique), LOOKUP_CHUNK):
            batch = unique[i : i + LOOKUP_CHUNK]
            body = {"words": [[wid, ridx] for wid, ridx in batch]}
            data = self._request("POST", READER_LOOKUP_PATH, body=body, timeout=60.0, require_auth=True)
            rows = data.get("result") if isinstance(data, dict) else None
            if not isinstance(rows, list) or len(rows) != len(batch):
                raise JitenError("server", "Jiten sent an unexpected vocabulary lookup response.")
            for key, raw_states in zip(batch, rows):
                states: list[int] = []
                if isinstance(raw_states, list):
                    for item in raw_states:
                        val = _safe_int(item, -1)
                        if val in KNOWN_STATE_LABELS and val not in states:
                            states.append(val)
                out[key] = states
        return out

    def random_example_sentences(
        self,
        word_id: int,
        reading_index: int,
        *,
        already_loaded: list[int] | None = None,
        take: int = 3,
        media_types: list[int] | None = None,
    ) -> list[ExampleSentence]:
        params: list[tuple[str, str]] = [("take", str(max(1, min(10, int(take)))))]
        for mt in (media_types or []):
            if int(mt) in MEDIA_TYPE_LABELS:
                params.append(("mediaTypes", str(int(mt))))
        qs = urlencode(params)
        path = f"{VOCAB_PREFIX}/{int(word_id)}/{int(reading_index)}/random-example-sentences?{qs}"
        payload = [int(d) for d in (already_loaded or []) if int(d) > 0][:50]
        data = self._request("POST", path, body=payload, timeout=20.0, require_auth=False)
        if not isinstance(data, list):
            raise JitenError("server", "Jiten sent an unexpected sentences response.")
        return [ExampleSentence.from_api(item) for item in data if isinstance(item, dict) and item.get("text")]

    def example_sentences_by_difficulty(
        self,
        word_id: int,
        reading_index: int,
        *,
        already_loaded: list[int] | None = None,
        min_difficulty: float = 0.0,
        max_difficulty: float = 0.5,
        descending: bool = False,
        take: int = 3,
        media_types: list[int] | None = None,
    ) -> DifficultySentencesPage:
        params: list[tuple[str, str]] = [
            ("minDifficulty", f"{float(min_difficulty):.2f}"),
            ("maxDifficulty", f"{float(max_difficulty):.2f}"),
            ("descending", "true" if descending else "false"),
            ("take", str(max(1, min(10, int(take))))),
        ]
        for mt in (media_types or []):
            if int(mt) in MEDIA_TYPE_LABELS:
                params.append(("mediaTypes", str(int(mt))))
        qs = urlencode(params)
        path = f"{VOCAB_PREFIX}/{int(word_id)}/{int(reading_index)}/example-sentences-by-difficulty?{qs}"
        payload = [int(d) for d in (already_loaded or []) if int(d) > 0][:50]
        data = self._request("POST", path, body=payload, timeout=20.0, require_auth=False)
        if not isinstance(data, dict):
            raise JitenError("server", "Jiten sent an unexpected sentences response.")
        raw_sents = data.get("sentences")
        sents = (
            [ExampleSentence.from_api(item) for item in raw_sents if isinstance(item, dict) and item.get("text")]
            if isinstance(raw_sents, list)
            else []
        )
        return DifficultySentencesPage(
            sentences=sents,
            min_difficulty=_safe_float(data.get("minDifficulty"), 0.0),
            max_difficulty=_safe_float(data.get("maxDifficulty"), 0.0),
            searched_band_min=_safe_float(data.get("searchedBandMin"), min_difficulty),
            searched_band_max=_safe_float(data.get("searchedBandMax"), max_difficulty),
        )

    def readable_example_sentences(
        self,
        word_id: int,
        reading_index: int,
        *,
        unknown: int = 0,
        media_types: list[int] | None = None,
        statuses: list[int] | None = None,
        sort: str = "Random",
        seed: int = 0,
        cursor: dict[str, int] | None = None,
    ) -> tuple[list[ExampleSentence], dict[str, int] | None]:
        path = f"{VOCAB_PREFIX}/{int(word_id)}/{int(reading_index)}/readable-sentences"
        body: dict[str, Any] = {
            "unknown": max(0, min(2, int(unknown))),
            "mediaTypes": [int(mt) for mt in (media_types or []) if int(mt) in MEDIA_TYPE_LABELS],
            "statuses": [int(st) for st in (statuses or []) if int(st) in READABLE_STATUS_LABELS],
            "sort": sort,
            "seed": int(seed),
            "cursor": cursor,
        }
        data = self._request("POST", path, body=body, timeout=25.0, require_auth=True)
        if not isinstance(data, dict):
            raise JitenError("server", "Jiten sent an unexpected readable sentences response.")
        raw_sents = data.get("sentences")
        sents = (
            [ExampleSentence.from_api(item) for item in raw_sents if isinstance(item, dict) and item.get("text")]
            if isinstance(raw_sents, list)
            else []
        )
        raw_next = data.get("next")
        next_cursor: dict[str, int] | None = None
        if isinstance(raw_next, dict) and "bucket" in raw_next and "skip" in raw_next:
            next_cursor = {"bucket": _safe_int(raw_next.get("bucket")), "skip": _safe_int(raw_next.get("skip"))}
        return sents, next_cursor

    def custom_example_sentences(self, word_id: int, reading_index: int) -> list[CustomExampleSentence]:
        path = f"{USER_EXAMPLE_SENTENCES_PREFIX}/{int(word_id)}/{int(reading_index)}"
        data = self._request("GET", path, timeout=12.0, require_auth=True)
        if not isinstance(data, list):
            return []
        return [CustomExampleSentence.from_api(item) for item in data if isinstance(item, dict) and item.get("text")]

    def favourite_example_sentence(
        self,
        word_id: int,
        reading_index: int,
        *,
        text: str,
        source: str = "",
    ) -> CustomExampleSentence:
        path = f"{USER_EXAMPLE_SENTENCES_PREFIX}/{int(word_id)}/{int(reading_index)}/favourite"
        body: dict[str, Any] = {"text": text.strip()[:150]}
        cleaned_source = source.strip()[:150]
        if cleaned_source:
            body["source"] = cleaned_source
        data = self._request("POST", path, body=body, timeout=15.0, require_auth=True)
        if not isinstance(data, dict):
            raise JitenError("server", "Jiten sent an unexpected favourite response.")
        return CustomExampleSentence.from_api(data)

    def delete_custom_example_sentence(self, custom_sentence_id: int) -> None:
        path = f"{USER_EXAMPLE_SENTENCES_PREFIX}/{int(custom_sentence_id)}"
        self._request("DELETE", path, timeout=15.0, require_auth=True)

    def audio_settings(self) -> AudioSettings:
        data = self._request("GET", USER_AUDIO_SETTINGS_PATH, timeout=10.0, require_auth=True)
        if not isinstance(data, dict):
            return AudioSettings()
        return AudioSettings.from_api(data)

    @staticmethod
    def _is_tts_fallback(headers: dict[str, str]) -> bool:
        lowered = {k.lower(): v for k, v in headers.items()}
        if lowered.get("x-tts-fallback", "").strip() == "1":
            return True
        return "no-store" in lowered.get("cache-control", "").lower()

    @staticmethod
    def _tts_content_type(headers: dict[str, str]) -> str:
        lowered = {k.lower(): v for k, v in headers.items()}
        ctype = (lowered.get("content-type") or "").split(";", 1)[0].strip().lower()
        return ctype if ctype.startswith("audio/") else "audio/ogg"

    def _get_tts_audio(self, path: str, *, voice: str = "", require_auth: bool = False) -> TtsAudio:
        if voice:
            path += f"?{urlencode({'voice': voice})}"
        raw, headers = self._request(
            "GET",
            path,
            timeout=25.0,
            as_bytes=True,
            return_headers=True,
            require_auth=require_auth,
            accept="audio/ogg, audio/*;q=0.9, */*;q=0.1",
            max_bytes=MAX_TTS_BYTES,
        )
        if not raw:
            raise JitenError("server", "Jiten returned empty audio.")
        return TtsAudio(
            data=raw,
            is_fallback=self._is_tts_fallback(headers),
            content_type=self._tts_content_type(headers),
        )

    def custom_sentence_tts_audio(self, custom_sentence_id: int, voice: str = "") -> TtsAudio:
        return self._get_tts_audio(f"{TTS_PREFIX}/custom-sentence/{int(custom_sentence_id)}", voice=voice, require_auth=True)

    def word_tts_audio(self, word_id: int, reading_index: int, voice: str = "") -> TtsAudio:
        return self._get_tts_audio(f"{TTS_PREFIX}/word/{int(word_id)}/{int(reading_index)}", voice=voice, require_auth=False)

    def sentence_tts_audio(self, sentence_id: int, voice: str = "") -> TtsAudio:
        return self._get_tts_audio(f"{TTS_PREFIX}/sentence/{int(sentence_id)}", voice=voice, require_auth=False)

    def fetch_cover(self, cover_name: str, timeout: float = 10.0) -> tuple[bytes, str] | None:
        """Downloads a cover thumbnail without sending any credentials. Returns (bytes, mime) or None."""
        url = resolve_cover_url(cover_name, self.base_url)
        if not url:
            return None
        headers = {
            "Accept": "image/webp,image/jpeg,image/png,*/*;q=0.5",
            "User-Agent": f"JitenSuite/{__version__}",
        }
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                content_type = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if content_type not in ALLOWED_IMAGE_TYPES:
                    return None
                raw = resp.read(MAX_COVER_BYTES + 1)
                if not raw or len(raw) > MAX_COVER_BYTES:
                    return None
                return raw, content_type
        except Exception:
            return None

    def _request(
        self,
        method: str,
        path: str,
        body: Any = None,
        timeout: float | None = None,
        as_bytes: bool = False,
        return_headers: bool = False,
        compress: bool = False,
        require_auth: bool = False,
        accept: str = "application/json",
        max_bytes: int | None = None,
    ) -> Any:
        problem = address_problem(self.base_url)
        if problem:
            raise JitenError("config", problem)
        if require_auth and not self.api_key:
            raise JitenError("auth", "No Jiten API key set.")
        if self.api_key:
            key_err = _key_problem(self.api_key)
            if key_err:
                raise JitenError("auth", key_err)
        if self.min_interval:
            if self._last_request is not None:
                wait = self._last_request + self.min_interval - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
            self._last_request = time.monotonic()

        data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8") if body is not None else None
        headers: dict[str, str] = {
            "Accept": accept,
            "Accept-Encoding": "gzip",
            "User-Agent": f"JitenSuite/{__version__}",
        }
        if self.api_key:
            headers["Authorization"] = f"ApiKey {self.api_key}"
        if data is not None:
            headers["Content-Type"] = "application/json"
            if compress and len(data) >= GZIP_MIN_BYTES:
                data = gzip.compress(data)
                headers["Content-Encoding"] = "gzip"

        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        resp_headers: dict[str, str] = {}
        try:
            with _OPENER.open(req, timeout=timeout or self.timeout) as resp:
                raw = _read_body(resp, max_bytes=max_bytes)
                if return_headers and getattr(resp, "headers", None):
                    resp_headers = dict(resp.headers.items())
        except urllib.error.HTTPError as e:
            raise _http_error(e, has_key=bool(self.api_key)) from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, EOFError, zlib.error) as e:
            reason = getattr(e, "reason", None) or str(e) or type(e).__name__
            raise JitenError("network", f"Couldn't reach Jiten: {reason}") from None

        if as_bytes:
            return (raw, resp_headers) if return_headers else raw
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise JitenError("server", "Jiten sent an unexpected non-JSON response.") from None


def _read_body(resp: Any, *, max_bytes: int | None = None) -> bytes:
    if max_bytes is not None:
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise JitenError("server", "Jiten returned a file that exceeded the size limit.")
    else:
        raw = resp.read()
    encoding = (resp.headers.get("Content-Encoding") or "").strip().lower() if resp.headers else ""
    if encoding == "gzip" and raw:
        if max_bytes is not None:
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            decompressed = decomp.decompress(raw, max_bytes + 1)
            if len(decompressed) > max_bytes or decomp.unconsumed_tail:
                raise JitenError("server", "Jiten returned a file that exceeded the size limit.")
            tail = decomp.flush(max_bytes + 1 - len(decompressed))
            if len(decompressed) + len(tail) > max_bytes:
                raise JitenError("server", "Jiten returned a file that exceeded the size limit.")
            if not decomp.eof:
                raise zlib.error("Truncated gzip stream")
            return decompressed + tail
        return gzip.decompress(raw)
    return raw


def _http_error(e: urllib.error.HTTPError, *, has_key: bool = True) -> JitenError:
    try:
        detail = _read_body(e, max_bytes=64 * 1024).decode("utf-8", "replace").strip()
    except Exception:
        detail = ""
    finally:
        e.close()
    detail = _short(detail)
    status = e.code
    if 300 <= status < 400:
        return JitenError(
            "config",
            f"Jiten redirected the request ({status}). Check the Custom server URL in "
            "Settings. Your API key isn't sent to redirect targets.",
            status,
        )
    if status == 401:
        msg = (
            "Jiten rejected the API key. Check it in Settings."
            if has_key
            else "This option requires a Jiten API key. Add one in Settings."
        )
        return JitenError("auth", msg, status)
    if status == 403:
        if detail:
            return JitenError("auth", detail, status)
        return JitenError("auth", "Jiten rejected the API key. Check it in Settings.", status)
    if status == 429:
        retry_after = None
        header = e.headers.get("Retry-After") if e.headers else None
        if header and header.strip().isdigit():
            retry_after = min(int(header.strip()), 24 * 3600)
        if detail:
            msg = detail
        elif retry_after:
            msg = f"Jiten is rate-limiting requests. Try again in {retry_after}s."
        else:
            msg = "Jiten is rate-limiting requests. Will try again later."
        return JitenError("rate_limited", msg, status, retry_after)
    if 400 <= status < 500:
        return JitenError("bad_request", f"Jiten refused the request ({status}): {detail or e.reason}", status)
    return JitenError("server", f"Jiten had a server error ({status}). Try again later.", status)


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _short(text: str, limit: int = 300) -> str:
    # ASP.NET problem responses are JSON, so extract the human-readable message when present.
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            text = str(parsed.get("detail") or parsed.get("message") or parsed.get("title") or text)
        elif isinstance(parsed, str):
            text = parsed
    except ValueError:
        if "<" in text and ">" in text:
            text = _WS_RE.sub(" ", _HTML_TAG_RE.sub(" ", text)).strip()
    return text if len(text) <= limit else text[:limit] + "…"


def fetch_media_decks_batch(
    client: Any,
    deck_ids: list[int],
    *,
    known_subdeck_ids: set[int] | None = None,
) -> dict[int, MediaDeck]:
    """Fetches top-level media decks via client.media_decks_by_ids() with safe fallback error handling.

    Re-raises auth, rate-limit, config, network, and transient overload errors (502/503/504)
    so callers do not hammer per-deck fallbacks when Jiten is unavailable.
    """
    subdeck_set = set(known_subdeck_ids or ())
    batch_ids = [int(did) for did in deck_ids if int(did or 0) > 0 and int(did) not in subdeck_set]
    if not batch_ids or not hasattr(client, "media_decks_by_ids"):
        return {}
    batch_set = set(batch_ids)
    try:
        batch_result = client.media_decks_by_ids(batch_ids)
    except JitenError as err:
        if err.kind in ("auth", "rate_limited", "config", "network") or err.status in (502, 503, 504):
            raise
        return {}
    return {did: deck for did, deck in batch_result.items() if did in batch_set}
