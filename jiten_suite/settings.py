"""Per-profile configuration for Jiten Suite (backward-compatible with Jiten Sync v1)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

DEFAULT_API_BASE = "https://api.jiten.moe"
DEFAULT_WEB_BASE = "https://jiten.moe"

BACKUP_DAYS = {"off": 0, "daily": 1, "3days": 3, "weekly": 7}
DEFAULT_AUTO_BACKUP = "daily"
DEFAULT_BACKUP_KEEP = 3
MIN_BACKUP_KEEP = 1
MAX_BACKUP_KEEP = 20

VALID_TITLE_LANGUAGES = ("original", "romaji", "english")
DEFAULT_TITLE_LANGUAGE = "romaji"

VALID_TABS = ("in_anki", "ongoing", "planning", "paused", "completed", "favourites")
DEFAULT_ENABLED_TABS = ("in_anki", "ongoing", "planning", "favourites")
VALID_SORT_BY = ("totalCoverage", "coverage", "uTotalCoverage", "title", "difficulty")
VALID_POSITIONS = ("below", "above")
VALID_WIDTHS = ("narrow", "medium")

DEFAULT_TAB = "in_anki"
DEFAULT_SORT_BY = "totalCoverage"
DEFAULT_POSITION = "above"
DEFAULT_WIDTH = "narrow"
DEFAULT_MAX_DECKS = 5
MIN_MAX_DECKS = 1
MAX_MAX_DECKS = 50

DEFAULT_AUTO_REFRESH_MINUTES = 15
MIN_AUTO_REFRESH_MINUTES = 5
MAX_AUTO_REFRESH_MINUTES = 1440

VALID_DOWNLOAD_MODES = ("manual", "occurrence", "target")
DEFAULT_DOWNLOAD_MODE = "manual"

VALID_MANUAL_TYPES = (1, 2, 3, 4)
DEFAULT_MANUAL_TYPE = 3

VALID_ORDERS = (1, 2, 3, 4, 5, 6)
DEFAULT_ORDER = 3

VALID_OCCURRENCE_OPS = ("gte", "lte")
DEFAULT_OCCURRENCE_OP = "gte"

DEFAULT_PAGE_SIZE = 20
DEFAULT_TARGET_PERCENTAGE = 80.0
DEFAULT_OCCURRENCE_THRESHOLD = 10
DEFAULT_MAX_DECK_RANGE = 5000
DEFAULT_GLOBAL_MIN_FREQ = 1
DEFAULT_GLOBAL_MAX_FREQ = 30000
MAX_GLOBAL_FREQ = 200000


def key_fingerprint(value: str) -> str:
    return hashlib.sha1(value.strip().encode("utf-8")).hexdigest()[:12]


def web_base_from_api(api_base: str) -> str:
    base = (api_base or DEFAULT_API_BASE).strip().rstrip("/")
    try:
        parts = urlsplit(base)
    except ValueError:
        return DEFAULT_WEB_BASE
    host = (parts.hostname or "").lower()
    if not host or host == "api.jiten.moe":
        return DEFAULT_WEB_BASE
    if host.startswith("api.") and len(host) > 4:
        host = host[4:]
    host_out = f"[{host}]" if ":" in host else host
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host_out}{port}"


def normalize_auto_backup(value: object) -> str:
    text = str(value or "off").strip().lower()
    return text if text in BACKUP_DAYS else "off"


def clamp_backup_keep(count: int) -> int:
    return max(MIN_BACKUP_KEEP, min(MAX_BACKUP_KEEP, int(count)))


def normalize_title_language(value: object) -> str:
    text = str(value or DEFAULT_TITLE_LANGUAGE).strip().lower()
    return text if text in VALID_TITLE_LANGUAGES else DEFAULT_TITLE_LANGUAGE


def normalize_tab(value: object) -> str:
    text = str(value or DEFAULT_TAB).strip().lower()
    return text if text in VALID_TABS else DEFAULT_TAB


def normalize_enabled_tabs(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return list(DEFAULT_ENABLED_TABS)
    chosen = {str(item).strip().lower() for item in value if str(item).strip().lower() in VALID_TABS}
    ordered = [tab for tab in VALID_TABS if tab in chosen]
    return ordered if ordered else ["ongoing"]


def normalize_sort_by(value: object) -> str:
    text = str(value or DEFAULT_SORT_BY).strip()
    return text if text in VALID_SORT_BY else DEFAULT_SORT_BY


VALID_SORT_ORDERS = ("asc", "desc")


def default_sort_order(sort_by: str) -> str:
    return "asc" if sort_by in ("title", "difficulty") else "desc"


def normalize_sort_order(value: object, sort_by: str = DEFAULT_SORT_BY) -> str:
    text = str(value or "").strip().lower()
    if text in VALID_SORT_ORDERS:
        return text
    return default_sort_order(normalize_sort_by(sort_by))


def normalize_position(value: object) -> str:
    text = str(value or DEFAULT_POSITION).strip().lower()
    return text if text in VALID_POSITIONS else DEFAULT_POSITION


def normalize_width(value: object) -> str:
    text = str(value or DEFAULT_WIDTH).strip().lower()
    return text if text in VALID_WIDTHS else DEFAULT_WIDTH


def clamp_max_decks(value: object) -> int:
    try:
        num = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_MAX_DECKS
    return max(MIN_MAX_DECKS, min(MAX_MAX_DECKS, num))


def clamp_auto_refresh_minutes(value: object) -> int:
    try:
        num = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_AUTO_REFRESH_MINUTES
    if num <= 0:
        return 0
    return max(MIN_AUTO_REFRESH_MINUTES, min(MAX_AUTO_REFRESH_MINUTES, num))


def normalize_pinned_ids(value: object) -> list[int]:
    if not isinstance(value, (list, tuple)):
        return []
    seen: set[int] = set()
    result: list[int] = []
    for item in value:
        try:
            deck_id = int(item)
        except (TypeError, ValueError):
            continue
        if deck_id > 0 and deck_id not in seen:
            seen.add(deck_id)
            result.append(deck_id)
    return result


def open_ended_max(deck_size: int) -> int:
    """The limit to save for a range that reaches the end of a deck, leaving room for words added later."""
    return DEFAULT_MAX_DECK_RANGE if deck_size <= DEFAULT_MAX_DECK_RANGE else MAX_GLOBAL_FREQ


def normalize_parent_deck(value: object) -> str:
    """Normalizes an optional Anki parent deck path (strips outer colons and whitespace)."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    parts = [part.strip().strip(":") for part in raw.split("::")]
    parts = [part.strip() for part in parts if part.strip()]
    return "::".join(parts)


def normalize_download_mode(value: object) -> str:
    text = str(value or DEFAULT_DOWNLOAD_MODE).strip().lower()
    return text if text in VALID_DOWNLOAD_MODES else DEFAULT_DOWNLOAD_MODE


def normalize_manual_type(value: object) -> int:
    try:
        num = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_MANUAL_TYPE
    return num if num in VALID_MANUAL_TYPES else DEFAULT_MANUAL_TYPE


def normalize_order(value: object) -> int:
    try:
        num = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_ORDER
    return num if num in VALID_ORDERS else DEFAULT_ORDER


def normalize_occurrence_op(value: object) -> str:
    text = str(value or DEFAULT_OCCURRENCE_OP).strip().lower()
    return text if text in VALID_OCCURRENCE_OPS else DEFAULT_OCCURRENCE_OP


def clamp_int(value: object, default: int, low: int, high: int) -> int:
    try:
        num = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return max(low, min(high, num))


def clamp_target_percentage(value: object) -> float:
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_TARGET_PERCENTAGE
    if num != num or num in (float("inf"), float("-inf")):
        return DEFAULT_TARGET_PERCENTAGE
    return round(max(0.0, min(100.0, num)), 1)


def normalize_frequency_source(value: object) -> int | None:
    if value is None or value == "" or value == 0:
        return None
    try:
        num = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return num if 1 <= num <= 11 else None


@dataclass
class NoteTypeMapping:
    """Which fields of one note type hold the word and reading, and which card counts."""

    mid: int
    name: str
    word_field: str
    reading_field: str
    template_ord: int
    template_name: str
    parse_words: bool = False
    # Saved field positions, used only to hint what a renamed field is called now.
    word_ord: int | None = None
    reading_ord: int | None = None

    def fingerprint(self, parse_words: bool | None = None) -> str:
        parse = self.parse_words if parse_words is None else parse_words
        raw = json.dumps([self.word_field, "" if parse else self.reading_field, self.template_ord, parse])
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]


@dataclass
class DeckSync:
    deck_id: int
    deck_name: str
    note_types: dict[int, NoteTypeMapping] = field(default_factory=dict)

    def to_config(self) -> dict[str, Any]:
        return {
            "deck_id": self.deck_id,
            "deck_name": self.deck_name,
            "note_types": {
                str(m.mid): {
                    "name": m.name,
                    "word_field": m.word_field,
                    "reading_field": m.reading_field,
                    "template_ord": m.template_ord,
                    "template_name": m.template_name,
                    "parse_words": m.parse_words,
                    "word_ord": m.word_ord,
                    "reading_ord": m.reading_ord,
                }
                for m in self.note_types.values()
            },
        }


@dataclass
class CoverageSettings:
    enabled: bool = True
    enabled_tabs: list[str] = field(default_factory=lambda: list(DEFAULT_ENABLED_TABS))
    default_tab: str = DEFAULT_TAB
    sort_by: str = DEFAULT_SORT_BY
    sort_order: str = ""
    position: str = DEFAULT_POSITION
    width: str = DEFAULT_WIDTH
    max_decks: int = DEFAULT_MAX_DECKS
    show_known_words: bool = True
    show_thumbnails: bool = True
    show_daily_delta: bool = True
    show_unique_coverage: bool = True
    show_sentence_stats: bool = True
    auto_refresh_minutes: int = DEFAULT_AUTO_REFRESH_MINUTES
    refresh_after_review: bool = True
    collapsed: bool = False
    pinned_deck_ids: list[int] = field(default_factory=list)
    tabs_version: int = 2

    @property
    def effective_sort_order(self) -> str:
        return normalize_sort_order(self.sort_order, self.sort_by)

    @property
    def sort_order_int(self) -> int:
        return 0 if self.effective_sort_order == "asc" else 1

    @classmethod
    def from_config(cls, conf: dict[str, Any] | None) -> "CoverageSettings":
        conf = conf or {}
        enabled_tabs = normalize_enabled_tabs(conf.get("enabled_tabs"))
        default_tab = normalize_tab(conf.get("default_tab", DEFAULT_TAB))
        # Upgrade saved configs from before 'in_anki' existed so the new tab is enabled by default.
        is_legacy_saved = "tabs_version" not in conf and "max_decks" in conf and "enabled_tabs" in conf
        if is_legacy_saved and "in_anki" not in enabled_tabs:
            enabled_tabs = ["in_anki"] + enabled_tabs
            if default_tab == "ongoing":
                default_tab = "in_anki"
        if default_tab not in enabled_tabs:
            default_tab = enabled_tabs[0]
        sort_by = normalize_sort_by(conf.get("sort_by", DEFAULT_SORT_BY))
        sort_order = normalize_sort_order(conf.get("sort_order"), sort_by)
        return cls(
            enabled=bool(conf.get("enabled", True)),
            enabled_tabs=enabled_tabs,
            default_tab=default_tab,
            sort_by=sort_by,
            sort_order=sort_order,
            position=normalize_position(conf.get("position", DEFAULT_POSITION)),
            width=normalize_width(conf.get("width", DEFAULT_WIDTH)),
            max_decks=clamp_max_decks(conf.get("max_decks", DEFAULT_MAX_DECKS)),
            show_known_words=bool(conf.get("show_known_words", True)),
            show_thumbnails=bool(conf.get("show_thumbnails", True)),
            show_daily_delta=bool(conf.get("show_daily_delta", True)),
            show_unique_coverage=bool(conf.get("show_unique_coverage", True)),
            show_sentence_stats=bool(conf.get("show_sentence_stats", True)),
            auto_refresh_minutes=clamp_auto_refresh_minutes(
                conf.get("auto_refresh_minutes", DEFAULT_AUTO_REFRESH_MINUTES)
            ),
            refresh_after_review=bool(conf.get("refresh_after_review", True)),
            collapsed=bool(conf.get("collapsed", False)),
            pinned_deck_ids=normalize_pinned_ids(conf.get("pinned_deck_ids")),
            tabs_version=2,
        )

    def to_config(self) -> dict[str, Any]:
        enabled_tabs = normalize_enabled_tabs(self.enabled_tabs)
        default_tab = normalize_tab(self.default_tab)
        if default_tab not in enabled_tabs:
            default_tab = enabled_tabs[0]
        sort_by = normalize_sort_by(self.sort_by)
        return {
            "enabled": bool(self.enabled),
            "enabled_tabs": enabled_tabs,
            "default_tab": default_tab,
            "sort_by": sort_by,
            "sort_order": normalize_sort_order(self.sort_order, sort_by),
            "position": normalize_position(self.position),
            "width": normalize_width(self.width),
            "max_decks": clamp_max_decks(self.max_decks),
            "show_known_words": bool(self.show_known_words),
            "show_thumbnails": bool(self.show_thumbnails),
            "show_daily_delta": bool(self.show_daily_delta),
            "show_unique_coverage": bool(self.show_unique_coverage),
            "show_sentence_stats": bool(self.show_sentence_stats),
            "auto_refresh_minutes": clamp_auto_refresh_minutes(self.auto_refresh_minutes),
            "refresh_after_review": bool(self.refresh_after_review),
            "collapsed": bool(self.collapsed),
            "pinned_deck_ids": normalize_pinned_ids(self.pinned_deck_ids),
            "tabs_version": 2,
        }


@dataclass
class DownloadPreferences:
    mode: str = DEFAULT_DOWNLOAD_MODE
    manual_type: int = DEFAULT_MANUAL_TYPE
    order: int = DEFAULT_ORDER
    min_frequency: int = 0
    max_frequency: int = DEFAULT_MAX_DECK_RANGE
    frequency_source: int | None = None
    occurrence_op: str = DEFAULT_OCCURRENCE_OP
    occurrence_threshold: int = DEFAULT_OCCURRENCE_THRESHOLD
    target_percentage: float = DEFAULT_TARGET_PERCENTAGE
    start_from_known: bool = True
    exclude_kana: bool = False
    exclude_example_sentences: bool = False
    exclude_mature_mastered_blacklisted: bool = False
    exclude_all_tracked_words: bool = False

    def to_config(self) -> dict[str, Any]:
        return {
            "mode": normalize_download_mode(self.mode),
            "manual_type": normalize_manual_type(self.manual_type),
            "order": normalize_order(self.order),
            "min_frequency": clamp_int(self.min_frequency, 0, 0, MAX_GLOBAL_FREQ),
            "max_frequency": clamp_int(self.max_frequency, DEFAULT_MAX_DECK_RANGE, 0, MAX_GLOBAL_FREQ),
            "frequency_source": normalize_frequency_source(self.frequency_source),
            "occurrence_op": normalize_occurrence_op(self.occurrence_op),
            "occurrence_threshold": clamp_int(self.occurrence_threshold, DEFAULT_OCCURRENCE_THRESHOLD, 1, 100000),
            "target_percentage": clamp_target_percentage(self.target_percentage),
            "start_from_known": bool(self.start_from_known),
            "exclude_kana": bool(self.exclude_kana),
            "exclude_example_sentences": bool(self.exclude_example_sentences),
            "exclude_mature_mastered_blacklisted": bool(self.exclude_mature_mastered_blacklisted),
            "exclude_all_tracked_words": bool(self.exclude_all_tracked_words),
        }

    @classmethod
    def from_config(cls, conf: dict[str, Any] | None) -> "DownloadPreferences":
        conf = conf or {}
        return cls(
            mode=normalize_download_mode(conf.get("mode", DEFAULT_DOWNLOAD_MODE)),
            manual_type=normalize_manual_type(conf.get("manual_type", DEFAULT_MANUAL_TYPE)),
            order=normalize_order(conf.get("order", DEFAULT_ORDER)),
            min_frequency=clamp_int(conf.get("min_frequency"), 0, 0, MAX_GLOBAL_FREQ),
            max_frequency=clamp_int(conf.get("max_frequency"), DEFAULT_MAX_DECK_RANGE, 0, MAX_GLOBAL_FREQ),
            frequency_source=normalize_frequency_source(conf.get("frequency_source")),
            occurrence_op=normalize_occurrence_op(conf.get("occurrence_op", DEFAULT_OCCURRENCE_OP)),
            occurrence_threshold=clamp_int(conf.get("occurrence_threshold"), DEFAULT_OCCURRENCE_THRESHOLD, 1, 100000),
            target_percentage=clamp_target_percentage(conf.get("target_percentage", DEFAULT_TARGET_PERCENTAGE)),
            start_from_known=bool(conf.get("start_from_known", True)),
            exclude_kana=bool(conf.get("exclude_kana", False)),
            exclude_example_sentences=bool(conf.get("exclude_example_sentences", False)),
            exclude_mature_mastered_blacklisted=bool(conf.get("exclude_mature_mastered_blacklisted", False)),
            exclude_all_tracked_words=bool(conf.get("exclude_all_tracked_words", False)),
        )


def normalize_custom_note_type_maps(value: object) -> dict[str, dict[str, str]]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for raw_mid, raw_map in value.items():
        try:
            mid = int(raw_mid)
        except (TypeError, ValueError):
            continue
        if mid <= 0 or not isinstance(raw_map, dict):
            continue
        cleaned: dict[str, str] = {}
        for k, v in raw_map.items():
            ak = str(k or "").strip()
            jv = str(v or "").strip()
            if ak and jv:
                cleaned[ak] = jv
        if cleaned:
            out[str(mid)] = cleaned
    return out


@dataclass
class ImporterSettings:
    enabled: bool = True
    show_toolbar_button: bool = True
    use_parent_deck: bool = False
    parent_deck: str = ""
    add_to_jiten_sync: bool = True
    remember_download_options: bool = True
    enable_deck_updates: bool = True
    auto_update_linked_decks: bool = False
    remove_removed_new_cards: bool = True
    download_prefs: DownloadPreferences = field(default_factory=DownloadPreferences)
    custom_note_type_maps: dict[str, dict[str, str]] = field(default_factory=dict)

    @property
    def effective_parent_deck(self) -> str:
        if not self.use_parent_deck:
            return ""
        return normalize_parent_deck(self.parent_deck)

    @classmethod
    def from_config(cls, conf: dict[str, Any] | None) -> "ImporterSettings":
        conf = conf or {}
        raw_prefs = conf.get("download_prefs")
        prefs = DownloadPreferences.from_config(raw_prefs if isinstance(raw_prefs, dict) else None)
        return cls(
            enabled=bool(conf.get("enabled", True)),
            show_toolbar_button=bool(conf.get("show_toolbar_button", True)),
            use_parent_deck=bool(conf.get("use_parent_deck", False)),
            parent_deck=normalize_parent_deck(conf.get("parent_deck", "")),
            add_to_jiten_sync=bool(conf.get("add_to_jiten_sync", True)),
            remember_download_options=bool(conf.get("remember_download_options", True)),
            enable_deck_updates=bool(conf.get("enable_deck_updates", True)),
            auto_update_linked_decks=bool(conf.get("auto_update_linked_decks", False)),
            remove_removed_new_cards=bool(conf.get("remove_removed_new_cards", True)),
            download_prefs=prefs,
            custom_note_type_maps=normalize_custom_note_type_maps(conf.get("custom_note_type_maps")),
        )

    def to_config(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "enabled": bool(self.enabled),
            "show_toolbar_button": bool(self.show_toolbar_button),
            "use_parent_deck": bool(self.use_parent_deck),
            "parent_deck": normalize_parent_deck(self.parent_deck),
            "add_to_jiten_sync": bool(self.add_to_jiten_sync),
            "remember_download_options": bool(self.remember_download_options),
            "enable_deck_updates": bool(self.enable_deck_updates),
            "auto_update_linked_decks": bool(self.auto_update_linked_decks),
            "remove_removed_new_cards": bool(self.remove_removed_new_cards),
            "download_prefs": self.download_prefs.to_config(),
        }
        cleaned_maps = normalize_custom_note_type_maps(self.custom_note_type_maps)
        if cleaned_maps:
            out["custom_note_type_maps"] = cleaned_maps
        return out


VALID_SENTENCE_MODES = ("random", "easiest", "hardest", "readable")
DEFAULT_SENTENCE_MODE = "random"


def normalize_sentence_mode(value: object) -> str:
    text = str(value or DEFAULT_SENTENCE_MODE).strip().lower()
    return text if text in VALID_SENTENCE_MODES else DEFAULT_SENTENCE_MODE


def normalize_sentence_media_types(value: object) -> list[int]:
    if not isinstance(value, (list, tuple)):
        return []
    seen: set[int] = set()
    result: list[int] = []
    for item in value:
        try:
            mt = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= mt <= 11 and mt not in seen:
            seen.add(mt)
            result.append(mt)
    result.sort()
    return result


def normalize_hidden_list_ids(value: object) -> list[int]:
    if not isinstance(value, (list, tuple)):
        return []
    seen: set[int] = set()
    result: list[int] = []
    for item in value:
        try:
            lid = int(item)
        except (TypeError, ValueError):
            continue
        if lid > 0 and lid not in seen:
            seen.add(lid)
            result.append(lid)
    result.sort()
    return result


VALID_READABLE_STATUSES = (1, 2, 3, 5)
# Core 5 media types shown by default in Card Info: Anime (1), Novel (4), Visual Novel (7), Manga (9), Video Game (6).
DEFAULT_MEDIA_RANK_ORDER: tuple[int, ...] = (1, 4, 7, 9, 6, 2, 3, 8, 5, 10, 11)
DEFAULT_HIDDEN_RANK_MEDIA_TYPES: tuple[int, ...] = (2, 3, 5, 8, 10, 11)


def normalize_readable_statuses(value: object) -> list[int]:
    if not isinstance(value, (list, tuple)):
        return []
    seen: set[int] = set()
    result: list[int] = []
    for item in value:
        try:
            st = int(item)
        except (TypeError, ValueError):
            continue
        if st in VALID_READABLE_STATUSES and st not in seen:
            seen.add(st)
            result.append(st)
    result.sort()
    return result


def normalize_rank_order(value: object) -> list[str]:
    """Normalizes custom frequency rank order tokens ('overall', 'list:<id>', 'media:<type>')."""
    if not isinstance(value, (list, tuple)):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for item in value:
        raw = str(item or "").strip().lower()
        if raw in ("overall", "global"):
            token = "overall"
        elif raw.startswith("list:"):
            try:
                lid = int(raw[5:])
            except ValueError:
                continue
            if lid <= 0:
                continue
            token = f"list:{lid}"
        elif raw.startswith("media:"):
            try:
                mt = int(raw[6:])
            except ValueError:
                continue
            if not (1 <= mt <= 11):
                continue
            token = f"media:{mt}"
        else:
            continue
        if token not in seen:
            seen.add(token)
            result.append(token)
    return result


@dataclass
class CardInfoSettings:
    enabled: bool = True
    show_word_status: bool = True
    show_frequency_ranks: bool = True
    show_overall_rank: bool = True
    show_custom_frequency_lists: bool = True
    hidden_frequency_list_ids: list[int] = field(default_factory=list)
    hidden_rank_media_types: list[int] = field(default_factory=lambda: list(DEFAULT_HIDDEN_RANK_MEDIA_TYPES))
    rank_order: list[str] = field(default_factory=list)
    show_example_sentences: bool = True
    show_furigana: bool = True
    show_tts_audio: bool = True
    sentence_mode: str = DEFAULT_SENTENCE_MODE
    sentence_media_types: list[int] = field(default_factory=list)
    readable_statuses: list[int] = field(default_factory=list)

    @classmethod
    def from_config(cls, conf: dict[str, Any] | None) -> "CardInfoSettings":
        conf = conf or {}
        return cls(
            enabled=bool(conf.get("enabled", True)),
            show_word_status=bool(conf.get("show_word_status", True)),
            show_frequency_ranks=bool(conf.get("show_frequency_ranks", True)),
            show_overall_rank=bool(conf.get("show_overall_rank", True)),
            show_custom_frequency_lists=bool(conf.get("show_custom_frequency_lists", True)),
            hidden_frequency_list_ids=normalize_hidden_list_ids(conf.get("hidden_frequency_list_ids")),
            hidden_rank_media_types=(
                normalize_sentence_media_types(conf.get("hidden_rank_media_types"))
                if "hidden_rank_media_types" in conf
                else list(DEFAULT_HIDDEN_RANK_MEDIA_TYPES)
            ),
            rank_order=normalize_rank_order(conf.get("rank_order")),
            show_example_sentences=bool(conf.get("show_example_sentences", True)),
            show_furigana=bool(conf.get("show_furigana", True)),
            show_tts_audio=bool(conf.get("show_tts_audio", True)),
            sentence_mode=normalize_sentence_mode(conf.get("sentence_mode", DEFAULT_SENTENCE_MODE)),
            sentence_media_types=normalize_sentence_media_types(conf.get("sentence_media_types")),
            readable_statuses=normalize_readable_statuses(conf.get("readable_statuses")),
        )

    def to_config(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "show_word_status": bool(self.show_word_status),
            "show_frequency_ranks": bool(self.show_frequency_ranks),
            "show_overall_rank": bool(self.show_overall_rank),
            "show_custom_frequency_lists": bool(self.show_custom_frequency_lists),
            "hidden_frequency_list_ids": normalize_hidden_list_ids(self.hidden_frequency_list_ids),
            "hidden_rank_media_types": normalize_sentence_media_types(self.hidden_rank_media_types),
            "rank_order": normalize_rank_order(self.rank_order),
            "show_example_sentences": bool(self.show_example_sentences),
            "show_furigana": bool(self.show_furigana),
            "show_tts_audio": bool(self.show_tts_audio),
            "sentence_mode": normalize_sentence_mode(self.sentence_mode),
            "sentence_media_types": normalize_sentence_media_types(self.sentence_media_types),
            "readable_statuses": normalize_readable_statuses(self.readable_statuses),
        }


@dataclass
class DeckToolsSettings:
    enabled: bool = True
    suspend_include_mastered: bool = True
    suspend_include_mature: bool = True
    suspend_include_blacklisted: bool = True
    suspend_include_young: bool = False
    auto_suspend_duplicates: bool = False
    auto_suspend_cross_notetype: bool = False

    @classmethod
    def from_config(cls, conf: dict[str, Any] | None) -> "DeckToolsSettings":
        conf = conf or {}
        return cls(
            enabled=bool(conf.get("enabled", True)),
            suspend_include_mastered=bool(conf.get("suspend_include_mastered", True)),
            suspend_include_mature=bool(conf.get("suspend_include_mature", True)),
            suspend_include_blacklisted=bool(conf.get("suspend_include_blacklisted", True)),
            suspend_include_young=bool(conf.get("suspend_include_young", False)),
            auto_suspend_duplicates=bool(conf.get("auto_suspend_duplicates", False)),
            auto_suspend_cross_notetype=bool(conf.get("auto_suspend_cross_notetype", False)),
        )

    def to_config(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "suspend_include_mastered": bool(self.suspend_include_mastered),
            "suspend_include_mature": bool(self.suspend_include_mature),
            "suspend_include_blacklisted": bool(self.suspend_include_blacklisted),
            "suspend_include_young": bool(self.suspend_include_young),
            "auto_suspend_duplicates": bool(self.auto_suspend_duplicates),
            "auto_suspend_cross_notetype": bool(self.auto_suspend_cross_notetype),
        }


@dataclass
class Settings:
    api_key: str = ""
    api_base: str = DEFAULT_API_BASE
    title_language: str = DEFAULT_TITLE_LANGUAGE
    setup_done: bool = False
    sync_enabled: bool = True
    auto_sync: bool = True
    show_toolbar_button: bool = True
    auto_backup: str = DEFAULT_AUTO_BACKUP
    backup_keep: int = DEFAULT_BACKUP_KEEP
    decks: list[DeckSync] = field(default_factory=list)
    coverage: CoverageSettings = field(default_factory=CoverageSettings)
    importer: ImporterSettings = field(default_factory=ImporterSettings)
    card_info: CardInfoSettings = field(default_factory=CardInfoSettings)
    deck_tools: DeckToolsSettings = field(default_factory=DeckToolsSettings)

    @property
    def base_url(self) -> str:
        return (self.api_base or DEFAULT_API_BASE).strip().rstrip("/")

    @property
    def web_url(self) -> str:
        return web_base_from_api(self.base_url)

    @property
    def account_key_id(self) -> str:
        """Fingerprint of (server, API key) so state and caches follow both."""
        return key_fingerprint(f"{self.base_url}\n{self.api_key.strip()}")

    @property
    def is_upgraded_sync_profile(self) -> bool:
        """True for a Jiten Sync v1 profile opening Jiten Suite for the first time."""
        return not self.setup_done and bool(self.api_key.strip() or self.decks)

    @classmethod
    def from_config(cls, conf: dict[str, Any] | None) -> "Settings":
        conf = conf or {}
        legacy_parse = bool(conf.get("parse_words", False))
        decks = []
        for d in conf.get("decks") or []:
            if not isinstance(d, dict):
                continue
            try:
                deck_id = int(d["deck_id"])
            except (KeyError, TypeError, ValueError):
                continue
            deck_parse = bool(d["parse_words"]) if "parse_words" in d else legacy_parse
            note_types = {}
            raw_nts = d.get("note_types")
            if isinstance(raw_nts, dict):
                for mid_str, m in raw_nts.items():
                    if not isinstance(m, dict):
                        continue
                    try:
                        mid = int(mid_str)
                    except (TypeError, ValueError):
                        continue
                    try:
                        template_ord = int(m.get("template_ord", 0))
                    except (TypeError, ValueError):
                        template_ord = 0
                    note_types[mid] = NoteTypeMapping(
                        mid=mid,
                        name=str(m.get("name", "")),
                        word_field=str(m.get("word_field", "")),
                        reading_field=str(m.get("reading_field", "")),
                        template_ord=template_ord,
                        template_name=str(m.get("template_name", "")),
                        parse_words=bool(m["parse_words"]) if "parse_words" in m else deck_parse,
                        word_ord=m.get("word_ord") if isinstance(m.get("word_ord"), int) else None,
                        reading_ord=m.get("reading_ord") if isinstance(m.get("reading_ord"), int) else None,
                    )
            decks.append(
                DeckSync(
                    deck_id=deck_id,
                    deck_name=str(d.get("deck_name", "")),
                    note_types=note_types,
                )
            )
        raw_cov = conf.get("coverage")
        raw_imp = conf.get("importer")
        raw_ci = conf.get("card_info")
        raw_dt = conf.get("deck_tools")
        raw_title_lang = conf.get("title_language")
        if raw_title_lang is None and isinstance(raw_cov, dict):
            raw_title_lang = raw_cov.get("title_language")
        if raw_title_lang is None and isinstance(raw_imp, dict):
            raw_title_lang = raw_imp.get("title_language")
        try:
            raw_keep = int(conf.get("backup_keep", DEFAULT_BACKUP_KEEP) or DEFAULT_BACKUP_KEEP)
        except (TypeError, ValueError):
            raw_keep = DEFAULT_BACKUP_KEEP
        return cls(
            api_key=str(conf.get("api_key", "")).strip(),
            api_base=str(conf.get("api_base", DEFAULT_API_BASE)).strip() or DEFAULT_API_BASE,
            title_language=normalize_title_language(raw_title_lang),
            setup_done=bool(conf.get("setup_done", False)),
            sync_enabled=bool(conf.get("sync_enabled", True)),
            auto_sync=bool(conf.get("auto_sync", True)),
            show_toolbar_button=bool(conf.get("show_toolbar_button", True)),
            auto_backup=normalize_auto_backup(conf.get("auto_backup", DEFAULT_AUTO_BACKUP)),
            backup_keep=clamp_backup_keep(raw_keep),
            decks=decks,
            coverage=CoverageSettings.from_config(raw_cov if isinstance(raw_cov, dict) else None),
            importer=ImporterSettings.from_config(raw_imp if isinstance(raw_imp, dict) else None),
            card_info=CardInfoSettings.from_config(raw_ci if isinstance(raw_ci, dict) else None),
            deck_tools=DeckToolsSettings.from_config(raw_dt if isinstance(raw_dt, dict) else None),
        )

    def to_config(self) -> dict[str, Any]:
        return {
            "api_key": self.api_key.strip(),
            "api_base": self.api_base.strip() or DEFAULT_API_BASE,
            "title_language": normalize_title_language(self.title_language),
            "setup_done": bool(self.setup_done),
            "sync_enabled": bool(self.sync_enabled),
            "auto_sync": bool(self.auto_sync),
            "show_toolbar_button": bool(self.show_toolbar_button),
            "auto_backup": normalize_auto_backup(self.auto_backup),
            "backup_keep": clamp_backup_keep(self.backup_keep),
            "decks": [d.to_config() for d in self.decks],
            "coverage": self.coverage.to_config(),
            "importer": self.importer.to_config(),
            "card_info": self.card_info.to_config(),
            "deck_tools": self.deck_tools.to_config(),
        }


def _has_legacy_settings(conf: dict[str, Any]) -> bool:
    return bool(str(conf.get("api_key", "")).strip() or conf.get("decks"))


def load_profile_settings(conf: dict[str, Any] | None, profile_name: str) -> Settings:
    """Loads settings for one Anki profile, falling back to flat single-profile configs."""
    conf = conf or {}
    profiles = conf.get("profiles")
    if isinstance(profiles, dict):
        entry = profiles.get(profile_name)
        if isinstance(entry, dict):
            return Settings.from_config(entry)
        if profiles:
            return Settings()
    if _has_legacy_settings(conf):
        return Settings.from_config(conf)
    return Settings()


def save_profile_settings(conf: dict[str, Any] | None, profile_name: str, settings: Settings) -> dict[str, Any]:
    """Returns an updated add-on config dict with ``profile_name``'s settings saved independently."""
    conf = conf or {}
    raw_profiles = conf.get("profiles")
    profiles: dict[str, dict[str, Any]] = {}
    if isinstance(raw_profiles, dict):
        for name, entry in raw_profiles.items():
            if isinstance(name, str) and isinstance(entry, dict):
                profiles[name] = dict(entry)
    profiles[profile_name] = settings.to_config()
    return {"profiles": profiles}
