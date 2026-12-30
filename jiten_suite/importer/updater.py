"""Non-destructive Jiten deck updater: diffs a fresh .apkg against a linked Anki deck."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import tempfile
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..anki_helpers import find_sync_mapping, iter_chunks, kata_to_hira, safe_deck_and_child_ids
from ..card_info.extract import extract_jiten_word_id, extract_word_and_reading
from ..client import (
    DOWNLOAD_TYPE_FULL,
    DOWNLOAD_TYPE_OCCURRENCE_COUNT,
    DOWNLOAD_TYPE_TARGET_COVERAGE,
    DOWNLOAD_TYPE_TOP_CHRONOLOGICAL,
    DOWNLOAD_TYPE_TOP_DECK_FREQ,
    DOWNLOAD_TYPE_TOP_GLOBAL_FREQ,
    ORDER_RANDOM,
)
from ..imported_decks import ImportedDeckLink, merge_imported_note_tracking
from ..settings import NoteTypeMapping, Settings
from .field_map import (
    sync_fields_from_field_map,
    validate_saved_field_map,
)
from .importer import (
    IMPORT_UNDO_NAME,
    ImportResult,
    ImportValidationError,
    _clean_deck_segment,
    _destination_deck_name,
    query_new_card_note_order,
    remove_temp_file,
    validate_apkg_bytes,
)

# Fields Jiten .apkg exports always leave empty. If any of these has content on a New card,
# treat the note as user-enriched (e.g. Yomitan audio/image) and never auto-remove it.
_USER_ENRICHED_FIELDS = frozenset(
    {
        "expressionaudio",
        "sentenceaudio",
        "picture",
        "definitionpicture",
        "hint",
        "selectiontext",
    }
)


# Updates never move the cards of the next new notes in a deck. One may already be studied on another
# device, and moving it before that review syncs would reset it to New. Notes are counted rather than
# cards because Anki can bury siblings, showing only one card per note a day.
PROTECTED_UPCOMING_NOTES = 50


def _is_kana_only(text: str) -> bool:
    if not text:
        return False
    for ch in text:
        code = ord(ch)
        if not ((0x3041 <= code <= 0x3096) or (0x30A1 <= code <= 0x30F6) or ch in ("ー", "・", "ゝ", "ゞ", "ヽ", "ヾ")):
            return False
    return True


def describe_download_payload(payload: dict[str, Any] | None) -> str:
    """Short human-readable summary of a saved Jiten DeckDownloadRequest payload."""
    if not isinstance(payload, dict) or not payload:
        return ""
    dtype = payload.get("downloadType")
    parts: list[str] = []
    if dtype == DOWNLOAD_TYPE_FULL:
        parts.append("Full deck")
    elif dtype == DOWNLOAD_TYPE_TOP_GLOBAL_FREQ:
        parts.append(f"Global freq {payload.get('minFrequency', 0)}-{payload.get('maxFrequency', 0)}")
    elif dtype == DOWNLOAD_TYPE_TOP_DECK_FREQ:
        parts.append(f"Deck freq {payload.get('minFrequency', 0)}-{payload.get('maxFrequency', 0)}")
    elif dtype == DOWNLOAD_TYPE_TOP_CHRONOLOGICAL:
        parts.append(f"Chronological {payload.get('minFrequency', 0)}-{payload.get('maxFrequency', 0)}")
    elif dtype == DOWNLOAD_TYPE_TARGET_COVERAGE:
        pct = payload.get("targetPercentage")
        parts.append(f"Target {pct}%" if pct is not None else "Target coverage")
    elif dtype == DOWNLOAD_TYPE_OCCURRENCE_COUNT:
        if payload.get("maxOccurrences") is not None:
            parts.append(f"Occurrences <= {payload.get('maxOccurrences')}")
        elif payload.get("minOccurrences") is not None:
            parts.append(f"Occurrences >= {payload.get('minOccurrences')}")
        else:
            parts.append("By occurrences")
    else:
        parts.append("Saved import options")

    if payload.get("excludeAllTrackedWords"):
        parts.append("Exclude all tracked")
    elif payload.get("excludeMatureMasteredBlacklisted"):
        parts.append("Exclude known")
    if payload.get("excludeKana"):
        parts.append("Exclude kana")
    return " · ".join(parts)


def note_content_hash(raw_flds: str, raw_tags: str = "") -> str:
    """Short fingerprint of an Anki note's fields and normalized tags."""
    norm_tags = " ".join(sorted({t.lower() for t in (raw_tags or "").split() if t}))
    payload = f"{raw_flds or ''}\x1e{norm_tags}".encode("utf-8")
    return hashlib.sha1(payload).hexdigest()[:12]


def make_id_key(word_id: int, reading_index: int) -> str:
    return f"id:{int(word_id)}:{int(reading_index)}"


def parse_id_key(id_key: str | None) -> tuple[int, int] | None:
    if not id_key or not id_key.startswith("id:"):
        return None
    parts = id_key.split(":")
    if len(parts) != 3:
        return None
    try:
        wid = int(parts[1])
        ridx = int(parts[2])
    except (TypeError, ValueError):
        return None
    if wid > 0 and 0 <= ridx <= 255:
        return wid, ridx
    return None


def make_text_key(word: str, reading: str) -> str:
    norm_reading = kata_to_hira(reading) if reading else ""
    if not norm_reading and _is_kana_only(word):
        norm_reading = kata_to_hira(word)
    return f"txt:{word}\x1f{norm_reading}"


def extract_note_keys(
    field_names: list[str],
    field_values: list[str],
    *,
    mapping: NoteTypeMapping | None = None,
) -> tuple[str | None, str | None, str, str]:
    """Returns (id_key, text_key, word, reading) for one Anki note."""
    embedded = extract_jiten_word_id(field_values)
    id_key = make_id_key(embedded[0], embedded[1]) if embedded is not None else None
    word, reading, _ = extract_word_and_reading(
        field_names,
        field_values,
        mapping=mapping,
        require_japanese=False,
    )
    text_key = make_text_key(word, reading) if word else None
    return id_key, text_key, word, reading


@dataclass
class IncomingNote:
    model_name: str
    field_names: list[str]
    fields: dict[str, str]
    tags: list[str]
    word: str
    reading: str
    id_key: str | None = None
    text_key: str | None = None

    @property
    def primary_key(self) -> str | None:
        return self.id_key or self.text_key


@dataclass
class RemovableNote:
    note_id: int
    word: str
    reading: str
    id_key: str | None = None
    text_key: str | None = None
    expected_hash: str | None = None

    @property
    def primary_key(self) -> str | None:
        return self.id_key or self.text_key


@dataclass
class DeckUpdatePlan:
    anki_deck_id: int
    anki_deck_name: str
    jiten_deck_id: int
    jiten_title: str = ""
    jiten_unique_word_count: int | None = None
    jiten_word_count: int | None = None
    jiten_children_count: int | None = None
    to_add: list[IncomingNote] = field(default_factory=list)
    to_remove: list[RemovableNote] = field(default_factory=list)
    already_present: int = 0
    skipped_deleted: int = 0
    protected_removed: int = 0
    target_notetype_id: int | None = None
    field_map: dict[str, str] | None = None
    missing_custom_notetype: bool = False
    incoming_total: int = 0
    deck_total_notes: int = 0
    expected_new_order: list[int] = field(default_factory=list)
    use_jiten_order: bool = False
    add_ranks: list[int] = field(default_factory=list)  # place in Jiten's list for each to_add note
    existing_ranks: dict[int, int] = field(default_factory=dict)  # the same for notes already in the deck

    @property
    def has_changes(self) -> bool:
        return bool(self.to_add or self.to_remove)


@dataclass
class DeckUpdateResult:
    added_note_ids: list[int] = field(default_factory=list)
    added_word_keys: list[str] = field(default_factory=list)
    added_note_hashes: dict[int, str] = field(default_factory=dict)
    added_note_word_ids: dict[int, tuple[int, int]] = field(default_factory=dict)
    removed_note_ids: list[int] = field(default_factory=list)
    removed_word_keys: list[str] = field(default_factory=list)
    skipped_remove_count: int = 0
    actual_new_order: list[int] | None = None
    follows_jiten_order: bool = False

    def summary(self, deck_name: str = "") -> str:
        parts: list[str] = []
        if self.added_note_ids:
            noun = "note" if len(self.added_note_ids) == 1 else "notes"
            parts.append(f"{len(self.added_note_ids):,} {noun} added")
        if self.removed_note_ids:
            noun = "untouched new note" if len(self.removed_note_ids) == 1 else "untouched new notes"
            parts.append(f"{len(self.removed_note_ids):,} {noun} removed")
        counts = ", ".join(parts) if parts else "No changes made"
        if deck_name:
            return f"Updated {deck_name}: {counts}."
        return f"Deck updated: {counts}."


def _decompress_zstd(data: bytes) -> bytes:
    try:
        from compression import zstd as std_zstd  # type: ignore[import-not-found]

        return std_zstd.decompress(data)
    except Exception:
        pass
    try:
        import zstandard  # type: ignore[import-not-found]

        return zstandard.ZstdDecompressor().decompress(data)
    except Exception as exc:
        raise ImportValidationError(
            f"Cannot read zstd-compressed .apkg collection ({exc})."
        ) from None


def _read_models_from_db(db: sqlite3.Connection) -> dict[int, tuple[str, list[str]]]:
    """Reads {mid: (model_name, field_names)} from either older col.models JSON or newer notetypes tables."""
    models: dict[int, tuple[str, list[str]]] = {}
    try:
        row = db.execute("select models from col limit 1").fetchone()
    except sqlite3.Error:
        row = None
    if row and row[0]:
        try:
            parsed = json.loads(str(row[0]))
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and parsed:
            for raw_mid, entry in parsed.items():
                if not isinstance(entry, dict):
                    continue
                try:
                    mid = int(raw_mid)
                except (TypeError, ValueError):
                    continue
                name = str(entry.get("name") or "")
                flds = entry.get("flds") or []
                names = [str(f.get("name") or "") for f in flds if isinstance(f, dict)]
                if names:
                    models[mid] = (name, names)
            if models:
                return models

    # Fallback for Anki 2.1.50+ schema (notetypes + fields tables).
    try:
        nt_rows = db.execute("select id, name from notetypes").fetchall()
        fld_rows = db.execute("select ntid, ord, name from fields order by ntid, ord").fetchall()
    except sqlite3.Error:
        return models
    fields_by_nt: dict[int, list[str]] = {}
    for ntid, _ord, fname in fld_rows:
        fields_by_nt.setdefault(int(ntid), []).append(str(fname or ""))
    for ntid, nt_name in nt_rows:
        mid = int(ntid)
        names = fields_by_nt.get(mid, [])
        if names:
            models[mid] = (str(nt_name or ""), names)
    return models


def read_apkg_notes(apkg_bytes: bytes) -> list[IncomingNote]:
    """Extracts ordered notes from a validated Jiten .apkg archive without importing into Anki."""
    validate_apkg_bytes(apkg_bytes)
    with zipfile.ZipFile(io.BytesIO(apkg_bytes), "r") as zf:
        names = set(zf.namelist())
        if "collection.anki21b" in names:
            db_bytes = _decompress_zstd(zf.read("collection.anki21b"))
        elif "collection.anki21" in names:
            db_bytes = zf.read("collection.anki21")
        elif "collection.anki2" in names:
            db_bytes = zf.read("collection.anki2")
        else:
            raise ImportValidationError("The downloaded file is not a valid Anki deck package.")

    fd, tmp_path = tempfile.mkstemp(prefix="jiten_apkg_read_", suffix=".sqlite")
    try:
        try:
            handle = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with handle:
            handle.write(db_bytes)
        db = sqlite3.connect(f"{Path(tmp_path).as_uri()}?mode=ro", uri=True)
        try:
            models = _read_models_from_db(db)
            rows = db.execute(
                "select n.id, n.mid, n.tags, n.flds "
                "from notes n "
                "left join cards c on c.nid = n.id "
                "group by n.id "
                "order by coalesce(min(c.due), n.id), n.id"
            ).fetchall()
        finally:
            db.close()
    except sqlite3.Error as exc:
        raise ImportValidationError(f"Could not read notes from downloaded deck ({exc}).") from None
    finally:
        remove_temp_file(tmp_path)

    notes: list[IncomingNote] = []
    seen_keys: set[str] = set()
    for _nid, mid, raw_tags, raw_flds in rows:
        model_info = models.get(int(mid))
        if model_info is None:
            raise ImportValidationError("The downloaded deck package contains an unrecognized note type.")
        model_name, field_names = model_info
        values = str(raw_flds or "").split("\x1f")
        if len(values) < len(field_names):
            values.extend([""] * (len(field_names) - len(values)))
        field_map = {field_names[i]: values[i] for i in range(len(field_names))}
        tags = [t for t in str(raw_tags or "").split() if t]
        id_key, text_key, word, reading = extract_note_keys(field_names, values)
        dedupe_key = id_key or text_key
        if dedupe_key:
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)
        notes.append(
            IncomingNote(
                model_name=model_name,
                field_names=list(field_names),
                fields=field_map,
                tags=tags,
                word=word,
                reading=reading,
                id_key=id_key,
                text_key=text_key,
            )
        )
    return notes


def _has_user_enriched_fields(field_names: list[str], field_values: list[str]) -> bool:
    for idx, name in enumerate(field_names):
        if name.strip().lower() in _USER_ENRICHED_FIELDS:
            if idx < len(field_values) and field_values[idx].strip():
                return True
    return False


def _model_field_names_lower(model: dict[str, Any]) -> list[str]:
    return [
        str(f.get("name") or "").strip().lower()
        for f in (model.get("flds") or [])
        if isinstance(f, dict) and str(f.get("name") or "").strip()
    ]


def _pick_target_notetype_id(
    col: Any,
    deck_mid_counts: Counter[int],
    incoming_notes: list[IncomingNote],
) -> int | None:
    incoming_fields_lower: set[str] = set()
    incoming_first_field = ""
    incoming_model_name = ""
    if incoming_notes:
        incoming_model_name = incoming_notes[0].model_name.strip().lower()
        incoming_names = [name.strip().lower() for name in incoming_notes[0].field_names if name.strip()]
        incoming_fields_lower = set(incoming_names)
        if incoming_names:
            incoming_first_field = incoming_names[0]

    def _is_compatible(flds_list: list[str]) -> bool:
        if not flds_list:
            return False
        if not incoming_fields_lower:
            return True
        # Require the target note type's first (sort) field and incoming's primary word field to match,
        # so adding incoming notes never creates blank-front cards on an unrelated note type.
        if flds_list[0] not in incoming_fields_lower:
            return False
        if incoming_first_field and incoming_first_field not in set(flds_list):
            return False
        return True

    for mid, _count in deck_mid_counts.most_common():
        model = col.models.get(mid)
        if not isinstance(model, dict):
            continue
        if _is_compatible(_model_field_names_lower(model)):
            return mid

    try:
        all_models = list(col.models.all())
    except Exception:
        all_models = []
    if incoming_model_name:
        for model in all_models:
            if isinstance(model, dict) and str(model.get("name") or "").strip().lower() == incoming_model_name:
                mid = int(model.get("id") or 0)
                if mid > 0 and _is_compatible(_model_field_names_lower(model)):
                    return mid

    best_mid: int | None = None
    best_overlap = 1
    for model in all_models:
        if not isinstance(model, dict):
            continue
        mid = int(model.get("id") or 0)
        if mid <= 0:
            continue
        flds_list = _model_field_names_lower(model)
        if not _is_compatible(flds_list):
            continue
        overlap = len(set(flds_list) & incoming_fields_lower)
        if overlap > best_overlap:
            best_overlap = overlap
            best_mid = mid
    return best_mid


def _untouched_note_ids(
    col: Any,
    note_ids: list[int],
    allowed_deck_ids: set[int],
    *,
    allow_suspended: bool = False,
) -> set[int]:
    """Every sibling must be New in this deck, including after a review count reset."""
    seen: set[int] = set()
    protected: set[int] = set()
    for chunk in iter_chunks(note_ids):
        placeholders = ",".join("?" for _ in chunk)
        for nid, did, ctype, queue, reps, flags, history in col.db.all(
            f"""select nid, did, type, queue, reps, flags,
                       exists(select 1 from revlog where cid = c.id)
                from cards c where nid in ({placeholders})""",
            *chunk,
        ):
            seen.add(nid)
            inactive = queue != 0 and not (allow_suspended and queue < 0)
            if did not in allowed_deck_ids or ctype or inactive or reps or flags or history:
                protected.add(nid)
    return seen - protected


def _uses_random_new_order(col: Any, deck_id: int) -> bool:
    """True if the deck's preset inserts new cards in random order."""
    conf = col.decks.config_dict_for_deck_id(int(deck_id))
    return int((conf.get("new") or {}).get("order", 1)) == 0


def _shows_lowest_positions_first(col: Any, deck_id: int) -> bool:
    """True if this deck and its parents gather new cards by "Deck" or "Ascending position".

    Any other order can show cards beyond the protected ones first. Parents count because Anki uses the
    preset of the deck being studied.
    """
    deck_ids = [int(deck_id)] + [int(parent["id"]) for parent in col.decks.parents(int(deck_id))]
    return all(
        int(col.decks.config_dict_for_deck_id(did).get("newGatherPriority", 0)) in (0, 1)
        for did in deck_ids
    )


def _last_protected_card(col: Any, deck_id: int, added_note_ids: list[int]) -> tuple[int, int] | None:
    """(position, card ID) of the last upcoming card that must stay put. Skips suspended and buried cards."""
    added = set(added_note_ids)
    upcoming: set[int] = set()
    last = None
    for nid, due, cid in col.db.all(
        "select nid, due, id from cards where did = ? and type = 0 and queue = 0 order by due, id", int(deck_id)
    ):
        if nid in added:
            continue
        if nid not in upcoming and len(upcoming) >= PROTECTED_UPCOMING_NOTES:
            break
        upcoming.add(nid)
        last = (due, cid)
    return last


def _jiten_note_order(current: list[int], ranks: dict[int, int], added: list[int]) -> list[int]:
    """Sorts notes by Jiten's list. A note Jiten no longer lists stays behind the note it follows now."""
    followers: dict[int | None, list[int]] = {}
    anchor: int | None = None
    listed: list[int] = []
    for nid in current:
        if nid in ranks:
            anchor = nid
            listed.append(nid)
        else:
            followers.setdefault(anchor, []).append(nid)
    ordered = list(followers.get(None, []))
    for nid in sorted(listed + added, key=lambda n: ranks[n]):
        ordered.append(nid)
        ordered.extend(followers.get(nid, []))
    return ordered


def _apply_jiten_order(col: Any, plan: DeckUpdatePlan, added_note_ids: list[int]) -> bool:
    """Moves the deck's untouched New cards into Jiten's order. Returns False if the order was left alone."""
    if not plan.use_jiten_order or not added_note_ids or len(plan.add_ranks) != len(added_note_ids):
        return False
    if _uses_random_new_order(col, plan.anki_deck_id):
        return False
    if not _shows_lowest_positions_first(col, plan.anki_deck_id):
        return False
    # Cards in subdecks stay put: each subdeck has its own upcoming cards, and the user chose to move them there.
    movable = _untouched_note_ids(
        col, plan.expected_new_order + added_note_ids, {int(plan.anki_deck_id)}, allow_suspended=True
    )
    added = [nid for nid in added_note_ids if nid in movable]
    if not added:
        return False
    tracked = movable.difference(added)
    current = query_new_card_note_order(col, plan.anki_deck_id, list(tracked))
    if current != [nid for nid in plan.expected_new_order if nid in tracked]:
        return False  # The user reordered these cards.

    card_ids: dict[int, list[int]] = {}
    position: dict[int, int] = {}
    for chunk in iter_chunks(sorted(movable)):
        placeholders = ",".join("?" for _ in chunk)
        for cid, nid, due in col.db.all(
            f"select id, nid, due from cards where nid in ({placeholders}) order by id",
            *chunk,
        ):
            if position.setdefault(nid, due) != due:
                return False  # The user moved one card of a note away from its siblings.
            card_ids.setdefault(nid, []).append(cid)

    last_position = -1
    protected = _last_protected_card(col, plan.anki_deck_id, added_note_ids)
    if protected is not None:
        last_position = protected[0]
        for nid in tracked:
            if (position[nid], card_ids[nid][0]) <= protected:
                del position[nid]
        current = [nid for nid in current if nid in position]

    ranks = {**plan.existing_ranks, **dict(zip(added_note_ids, plan.add_ranks))}
    ordered = _jiten_note_order(current, ranks, added)
    in_place = sorted((position[nid], card_ids[nid][0], nid) for nid in ordered)
    if ordered == [nid for _due, _cid, nid in in_place] and (protected is None or in_place[0][:2] > protected):
        return True

    # Reuse the positions these notes already hold, so other cards don't move. Jiten exports every card
    # at position 0, so tied positions are spread out just enough to give each note its own place.
    moved = []
    for nid, due in zip(ordered, sorted(position.values())):
        last_position = max(due, last_position + 1)
        if position[nid] == last_position:
            continue
        for cid in card_ids[nid]:
            card = col.get_card(cid)
            card.due = last_position
            moved.append(card)
    if moved:
        col.update_cards(moved)
    # Cards added later must still go to the end.
    if last_position >= int(col.get_config("nextPos", 1)):
        col.set_config("nextPos", last_position + 1, undoable=True)
    return True


def plan_deck_update(
    col: Any,
    link: ImportedDeckLink,
    incoming_notes: list[IncomingNote],
    *,
    settings: Settings | None = None,
    jiten_title: str = "",
    jiten_unique_word_count: int | None = None,
    jiten_word_count: int | None = None,
    jiten_children_count: int | None = None,
    download_payload: dict[str, Any] | None = None,
) -> DeckUpdatePlan:
    deck = col.decks.get(int(link.anki_deck_id), default=False)
    deck_name = str(deck.get("name") or link.anki_deck_name) if isinstance(deck, dict) else link.anki_deck_name
    deck_ids = sorted(safe_deck_and_child_ids(col, int(link.anki_deck_id)))
    allowed_deck_ids = set(deck_ids)

    note_rows: list[tuple[int, int, int, str, str]] = []
    for chunk in iter_chunks(deck_ids, size=450):
        placeholders = ",".join("?" for _ in chunk)
        rows = col.db.all(
            f"select distinct n.id, n.mid, case when c.odid > 0 then c.odid else c.did end, n.flds, n.tags "
            f"from cards c join notes n on n.id = c.nid "
            f"where c.did in ({placeholders}) or c.odid in ({placeholders})",
            *chunk,
            *chunk,
        )
        for nid, mid, did_i, raw_flds, raw_tags in rows:
            note_rows.append((int(nid), int(mid), int(did_i), str(raw_flds or ""), str(raw_tags or "")))

    notes_by_id: dict[int, tuple[int, int, str, str]] = {}
    for nid, mid, did_i, raw_flds, raw_tags in note_rows:
        if nid not in notes_by_id:
            notes_by_id[nid] = (mid, did_i, raw_flds, raw_tags)

    field_names_cache: dict[int, list[str]] = {}
    deck_children_cache: dict[int, set[int]] = {}
    deck_mid_counts: Counter[int] = Counter()
    existing_id_keys: dict[str, list[int]] = {}
    existing_text_keys_without_id: dict[str, list[int]] = {}
    existing_words_without_reading: dict[str, list[int]] = {}
    all_existing_text_keys: dict[str, list[int]] = {}
    existing_meta: dict[int, tuple[str | None, str | None, str, str, bool, str]] = {}

    custom_sync_mapping: NoteTypeMapping | None = None
    if link.has_custom_notetype and link.target_notetype_id:
        wf, rf, pw = sync_fields_from_field_map(link.field_map)
        if wf:
            custom_sync_mapping = NoteTypeMapping(
                mid=int(link.target_notetype_id),
                name="",
                word_field=wf,
                reading_field=rf,
                template_ord=0,
                template_name="",
                parse_words=pw,
            )

    for nid, (mid, did_i, raw_flds, raw_tags) in notes_by_id.items():
        deck_mid_counts[mid] += 1
        if mid not in field_names_cache:
            model = col.models.get(mid)
            field_names_cache[mid] = list(col.models.field_names(model)) if model else []
        fnames = field_names_cache[mid]
        values = raw_flds.split("\x1f")
        mapping = None
        if settings is not None:
            _in_sync, mapping = find_sync_mapping(
                col,
                did_i,
                mid,
                settings,
                deck_children_cache=deck_children_cache,
            )
        if mapping is None and custom_sync_mapping is not None and mid == custom_sync_mapping.mid:
            mapping = custom_sync_mapping
        id_key, text_key, word, reading = extract_note_keys(fnames, values, mapping=mapping)
        if id_key is None:
            stored_pair = link.imported_note_word_ids.get(nid)
            if stored_pair is not None:
                id_key = make_id_key(stored_pair[0], stored_pair[1])
        if id_key:
            existing_id_keys.setdefault(id_key, []).append(nid)
        elif text_key:
            existing_text_keys_without_id.setdefault(text_key, []).append(nid)
            if word and not reading and not _is_kana_only(word):
                existing_words_without_reading.setdefault(word, []).append(nid)
        if text_key:
            all_existing_text_keys.setdefault(text_key, []).append(nid)
        enriched = _has_user_enriched_fields(fnames, values)
        content_fp = note_content_hash(raw_flds, raw_tags)
        existing_meta[nid] = (id_key, text_key, word, reading, enriched, content_fp)

    incoming_id_keys = {n.id_key for n in incoming_notes if n.id_key}
    incoming_text_keys = {n.text_key for n in incoming_notes if n.text_key}
    incoming_words = {n.word for n in incoming_notes if n.word}
    incoming_text_keys_without_id = {n.text_key for n in incoming_notes if not n.id_key and n.text_key}
    previously_imported_keys = set(link.imported_word_keys)
    has_prev_id_keys = any(k.startswith("id:") for k in previously_imported_keys)

    to_add: list[IncomingNote] = []
    add_ranks: list[int] = []
    existing_ranks: dict[int, int] = {}
    already_present = 0
    skipped_deleted = 0
    for rank, note in enumerate(incoming_notes):
        present: list[int] = []
        if note.id_key and note.id_key in existing_id_keys:
            present = existing_id_keys[note.id_key]
        elif note.id_key and note.text_key and note.text_key in existing_text_keys_without_id:
            present = existing_text_keys_without_id[note.text_key]
        elif not note.id_key and note.text_key and note.text_key in all_existing_text_keys:
            present = all_existing_text_keys[note.text_key]
        elif note.word and note.word in existing_words_without_reading:
            present = existing_words_without_reading[note.word]

        if present:
            for nid in present:
                existing_ranks.setdefault(nid, rank)
            already_present += 1
            continue

        if note.id_key and has_prev_id_keys:
            was_imported_before = note.id_key in previously_imported_keys
        else:
            was_imported_before = bool(
                (note.id_key and note.id_key in previously_imported_keys)
                or (note.text_key and note.text_key in previously_imported_keys)
            )
        if was_imported_before:
            skipped_deleted += 1
            continue

        to_add.append(note)
        add_ranks.append(rank)

    # Guardrail: only consider notes we explicitly recorded as imported by Jiten for this deck.
    to_remove: list[RemovableNote] = []
    protected_removed = 0
    imported_nid_candidates = [nid for nid in link.imported_note_ids if nid in existing_meta]
    if imported_nid_candidates:
        untouched = _untouched_note_ids(col, imported_nid_candidates, allowed_deck_ids)
        for nid in imported_nid_candidates:
            id_key, text_key, word, reading, enriched, content_fp = existing_meta[nid]
            if not id_key and not text_key:
                continue
            still_in_incoming = False
            if id_key and id_key in incoming_id_keys:
                still_in_incoming = True
            elif not id_key and text_key and text_key in incoming_text_keys:
                still_in_incoming = True
            elif id_key and text_key and text_key in incoming_text_keys_without_id:
                still_in_incoming = True
            elif id_key and not incoming_id_keys and text_key and text_key in incoming_text_keys:
                still_in_incoming = True
            elif nid in existing_words_without_reading.get(word, ()) and word in incoming_words:
                still_in_incoming = True  # Matched by word alone, as when deciding what to add.
            if still_in_incoming:
                continue

            saved_hash = link.imported_note_hashes.get(nid)
            unverified_or_edited = (not saved_hash) or (content_fp != saved_hash)
            if nid not in untouched or enriched or unverified_or_edited:
                protected_removed += 1
                continue

            to_remove.append(
                RemovableNote(
                    note_id=nid,
                    word=word,
                    reading=reading,
                    id_key=id_key,
                    text_key=text_key,
                    expected_hash=saved_hash or content_fp,
                )
            )

    plan_field_map: dict[str, str] | None = None
    missing_custom_notetype = False
    if link.has_custom_notetype and link.target_notetype_id:
        custom_model = col.models.get(int(link.target_notetype_id))
        if isinstance(custom_model, dict):
            custom_fields = list(col.models.field_names(custom_model))
            cleaned_map, is_complete = validate_saved_field_map(link.field_map, custom_fields)
            if is_complete:
                target_mid: int | None = int(link.target_notetype_id)
                plan_field_map = cleaned_map
            else:
                target_mid = None
                missing_custom_notetype = True
        else:
            target_mid = None
            missing_custom_notetype = True
    else:
        target_mid = _pick_target_notetype_id(col, deck_mid_counts, incoming_notes)
    payload = download_payload or link.download_payload or {}
    return DeckUpdatePlan(
        anki_deck_id=int(link.anki_deck_id),
        anki_deck_name=deck_name,
        jiten_deck_id=int(link.jiten_deck_id),
        jiten_title=jiten_title,
        jiten_unique_word_count=(
            max(0, int(jiten_unique_word_count)) if jiten_unique_word_count is not None else None
        ),
        jiten_word_count=(
            max(0, int(jiten_word_count)) if jiten_word_count is not None else None
        ),
        jiten_children_count=(
            max(0, int(jiten_children_count)) if jiten_children_count is not None else None
        ),
        to_add=to_add,
        to_remove=to_remove,
        already_present=already_present,
        skipped_deleted=skipped_deleted,
        protected_removed=protected_removed,
        target_notetype_id=target_mid,
        field_map=plan_field_map,
        missing_custom_notetype=missing_custom_notetype,
        incoming_total=len(incoming_notes),
        deck_total_notes=len(notes_by_id),
        expected_new_order=list(link.expected_new_order),
        use_jiten_order=bool(link.expected_new_order) and payload.get("order") != ORDER_RANDOM,
        add_ranks=add_ranks,
        existing_ranks=existing_ranks,
    )


def _populate_anki_note(
    note: Any,
    incoming: IncomingNote,
    *,
    field_map: dict[str, str] | None = None,
) -> None:
    target_names = list(note.keys())
    lower_incoming = {k.strip().lower(): v for k, v in incoming.fields.items()}
    if field_map:
        for fname in target_names:
            jiten_field = field_map.get(fname)
            if not jiten_field:
                continue
            if jiten_field in incoming.fields:
                note[fname] = incoming.fields[jiten_field]
            else:
                key = jiten_field.strip().lower()
                if key in lower_incoming:
                    note[fname] = lower_incoming[key]
    else:
        for fname in target_names:
            if fname in incoming.fields:
                note[fname] = incoming.fields[fname]
            else:
                key = fname.strip().lower()
                if key in lower_incoming:
                    note[fname] = lower_incoming[key]
    for tag in incoming.tags:
        note.add_tag(tag)


def apply_deck_update(
    col: Any,
    plan: DeckUpdatePlan,
    *,
    remove_unstudied: bool = True,
    undo_name: str = "Jiten: Update deck",
) -> DeckUpdateResult:
    """Applies a DeckUpdatePlan inside a single Anki undo entry. Must run inside QueryOp."""
    if not plan.to_add and (not remove_unstudied or not plan.to_remove):
        return DeckUpdateResult()

    if plan.to_add and not col.decks.get(int(plan.anki_deck_id), default=False):
        raise RuntimeError("This deck is no longer in Anki.")  # Anki would put the new cards in Default.
    if plan.to_add and plan.missing_custom_notetype:
        raise RuntimeError(
            "Your selected custom note type or mapped fields are no longer available in Anki. "
            "Open Update from Jiten to choose another note type or remap fields."
        )
    model = col.models.get(plan.target_notetype_id) if plan.target_notetype_id else None
    if plan.to_add and model is None:
        raise RuntimeError(
            "Could not find a matching note type in Anki for the new cards. "
            "Import the deck once via Jiten Import first."
        )
    if plan.to_add and model is not None and plan.field_map:
        model_fields = list(col.models.field_names(model))
        _cleaned_map, is_complete = validate_saved_field_map(plan.field_map, model_fields)
        if not is_complete:
            raise RuntimeError(
                "One or more mapped fields on this custom note type were renamed or deleted in Anki. "
                "Open Update from Jiten and click Map fields to update the mapping."
            )

    # Re-verify untouched New card guardrails immediately before deleting (no race with reviews/moves/edits).
    verified_remove_notes: list[RemovableNote] = []
    skipped_remove = 0
    if remove_unstudied and plan.to_remove:
        allowed_deck_ids = safe_deck_and_child_ids(col, int(plan.anki_deck_id))
        wanted_ids = [item.note_id for item in plan.to_remove]
        untouched = _untouched_note_ids(col, wanted_ids, allowed_deck_ids)
        notes_raw_by_nid: dict[int, tuple[int, str, str]] = {}
        for chunk in iter_chunks(wanted_ids):
            placeholders = ",".join("?" for _ in chunk)
            for nid, mid, raw_flds, raw_tags in col.db.all(
                f"select id, mid, flds, tags from notes where id in ({placeholders})",
                *chunk,
            ):
                notes_raw_by_nid[int(nid)] = (int(mid), str(raw_flds or ""), str(raw_tags or ""))
        recheck_fnames: dict[int, list[str]] = {}
        for item in plan.to_remove:
            raw_note = notes_raw_by_nid.get(item.note_id)
            if item.note_id not in untouched or raw_note is None:
                skipped_remove += 1
                continue
            mid, raw_flds, raw_tags = raw_note
            if mid not in recheck_fnames:
                n_model = col.models.get(mid)
                recheck_fnames[mid] = list(col.models.field_names(n_model)) if n_model else []
            enriched = _has_user_enriched_fields(recheck_fnames[mid], raw_flds.split("\x1f"))
            edited = item.expected_hash and note_content_hash(raw_flds, raw_tags) != item.expected_hash
            if not enriched and not edited:
                verified_remove_notes.append(item)
            else:
                skipped_remove += 1

    undo_pos = col.add_custom_undo_entry(undo_name) if hasattr(col, "add_custom_undo_entry") else None
    added_note_ids: list[int] = []
    added_word_keys: list[str] = []
    added_note_hashes: dict[int, str] = {}
    added_note_word_ids: dict[int, tuple[int, int]] = {}
    removed_note_ids: list[int] = []
    removed_word_keys: list[str] = []
    follows_jiten_order = False

    try:
        if plan.to_add and model is not None:
            built_notes: list[tuple[Any, IncomingNote]] = []
            for inc in plan.to_add:
                note = col.new_note(model)
                _populate_anki_note(note, inc, field_map=plan.field_map)
                target_keys = list(note.keys())
                if plan.field_map:
                    mapped_present = any(
                        str(note[k] or "").strip() for k in target_keys if k in plan.field_map
                    )
                    if inc.word and not mapped_present:
                        raise RuntimeError(
                            "None of the mapped fields matched Jiten's exported cards. "
                            "Check your field mapping in Update from Jiten."
                        )
                elif target_keys and inc.word and not str(note[target_keys[0]] or "").strip():
                    raise RuntimeError(
                        "The deck's note type doesn't match Jiten's fields. "
                        "Import the deck once via Jiten Import first."
                    )
                built_notes.append((note, inc))

            use_bulk = hasattr(col, "add_notes")
            if use_bulk:
                try:
                    from anki.collection import AddNoteRequest

                    requests = [
                        AddNoteRequest(note=note, deck_id=int(plan.anki_deck_id))
                        for note, _ in built_notes
                    ]
                    col.add_notes(requests)
                except (ImportError, AttributeError, TypeError):
                    use_bulk = False

            if not use_bulk:
                for note, _ in built_notes:
                    col.add_note(note, int(plan.anki_deck_id))

            for note, inc in built_notes:
                nid = int(getattr(note, "id", 0) or 0)
                if nid > 0:
                    added_note_ids.append(nid)
                    pair = parse_id_key(inc.id_key)
                    if pair is not None:
                        added_note_word_ids[nid] = pair
                if inc.id_key:
                    added_word_keys.append(inc.id_key)
                if inc.text_key:
                    added_word_keys.append(inc.text_key)

            if added_note_ids and hasattr(col, "db"):
                for chunk in iter_chunks(added_note_ids):
                    placeholders = ",".join("?" for _ in chunk)
                    for nid_raw, raw_flds, raw_tags in col.db.all(
                        f"select id, flds, tags from notes where id in ({placeholders})",
                        *chunk,
                    ):
                        added_note_hashes[int(nid_raw)] = note_content_hash(
                            str(raw_flds or ""),
                            str(raw_tags or ""),
                        )

        if verified_remove_notes:
            nids_to_delete = [item.note_id for item in verified_remove_notes]
            if hasattr(col, "remove_notes"):
                col.remove_notes(nids_to_delete)
            else:
                col.remNotes(nids_to_delete)
            removed_note_ids = list(nids_to_delete)
            for item in verified_remove_notes:
                if item.id_key:
                    removed_word_keys.append(item.id_key)
                if item.text_key:
                    removed_word_keys.append(item.text_key)

        try:
            follows_jiten_order = _apply_jiten_order(col, plan, added_note_ids)
        except Exception as error:  # noqa: BLE001
            # The notes are already added, so finish the update and leave them at the end.
            print(f"Jiten Suite: could not keep Jiten's card order: {type(error).__name__}: {error}")
    finally:
        if undo_pos is not None and hasattr(col, "merge_undo_entries"):
            col.merge_undo_entries(undo_pos)

    actual_new_order: list[int] | None = None
    if plan.expected_new_order and hasattr(col, "db"):
        removed_set = set(removed_note_ids)
        candidate_nids = [nid for nid in plan.expected_new_order if nid not in removed_set] + added_note_ids
        actual_new_order = query_new_card_note_order(col, plan.anki_deck_id, candidate_nids)

    return DeckUpdateResult(
        added_note_ids=added_note_ids,
        added_word_keys=added_word_keys,
        added_note_hashes=added_note_hashes,
        added_note_word_ids=added_note_word_ids,
        removed_note_ids=removed_note_ids,
        removed_word_keys=removed_word_keys,
        skipped_remove_count=skipped_remove,
        actual_new_order=actual_new_order,
        follows_jiten_order=follows_jiten_order,
    )


def apply_deck_updates(
    col: Any,
    selected: list[tuple[ImportedDeckLink, DeckUpdatePlan]],
    *,
    remove_unstudied: bool = True,
) -> tuple[
    list[tuple[ImportedDeckLink, DeckUpdatePlan, DeckUpdateResult]],
    list[tuple[str, Exception]],
]:
    """Applies several updates as one undo entry. Returns (applied, errors), so one failure doesn't stop the rest."""
    deck_word = "deck" if len(selected) == 1 else "decks"
    undo_pos = (
        col.add_custom_undo_entry(f"Jiten: Update {len(selected)} {deck_word}")
        if hasattr(col, "add_custom_undo_entry")
        else None
    )
    applied: list[tuple[ImportedDeckLink, DeckUpdatePlan, DeckUpdateResult]] = []
    errors: list[tuple[str, Exception]] = []
    for link, plan in selected:
        try:
            applied.append((link, plan, apply_deck_update(col, plan, remove_unstudied=remove_unstudied)))
        except Exception as err:  # noqa: BLE001
            errors.append((plan.anki_deck_name or link.anki_deck_name or "deck", err))
        finally:
            # Merge after every deck: Anki only keeps about 30 undo steps, so one merge at the end can fail.
            if undo_pos is not None and hasattr(col, "merge_undo_entries"):
                col.merge_undo_entries(undo_pos)
    return applied, errors


def import_custom_notes_into_collection(
    col: Any,
    raw_apkg: bytes,
    *,
    target_deck_name: str,
    target_notetype_id: int,
    field_map: dict[str, str],
    parent_deck: str = "",
    settings: Settings | None = None,
) -> ImportResult:
    """Imports Jiten .apkg notes directly into a user's custom Anki note type without creating Lapis."""
    incoming = read_apkg_notes(raw_apkg)
    if not incoming:
        raise ImportValidationError("This deck has no words to import.")
    model = col.models.get(int(target_notetype_id))
    if not isinstance(model, dict):
        raise RuntimeError("The selected custom note type no longer exists in Anki.")
    model_fields = list(col.models.field_names(model))
    cleaned_map, is_complete = validate_saved_field_map(field_map, model_fields)
    if not is_complete:
        raise RuntimeError(
            "One or more mapped fields on this custom note type are missing or no Word field is mapped. "
            "Click Map fields to update the mapping before importing."
        )

    full_name = _destination_deck_name(_clean_deck_segment(target_deck_name) or "Jiten Deck", parent_deck)

    existing_id = col.decks.id_for_name(full_name) if hasattr(col.decks, "id_for_name") else None
    deck_is_new = existing_id is None
    # Creating the deck is its own undo step, so merge it with the notes.
    undo_pos = (
        col.add_custom_undo_entry(IMPORT_UNDO_NAME)
        if deck_is_new and hasattr(col, "add_custom_undo_entry")
        else None
    )
    try:
        deck_id = int(col.decks.id(full_name))
        live_deck = col.decks.get(deck_id, default=False)
        live_name = str(live_deck.get("name") or full_name) if isinstance(live_deck, dict) else full_name

        temp_link = ImportedDeckLink(
            anki_deck_id=deck_id,
            jiten_deck_id=0,
            anki_deck_name=live_name,
            target_notetype_id=int(target_notetype_id),
            field_map=cleaned_map,
        )
        plan = plan_deck_update(col, temp_link, incoming, settings=settings)
        update_result = apply_deck_update(col, plan, remove_unstudied=False, undo_name=IMPORT_UNDO_NAME)
    finally:
        if undo_pos is not None and hasattr(col, "merge_undo_entries"):
            col.merge_undo_entries(undo_pos)
    return ImportResult(
        added=len(update_result.added_note_ids),
        updated=0,
        skipped=plan.already_present,
        found_notes=len(incoming),
        deck_ids=[deck_id],
        deck_names=[live_name],
        primary_deck_id=deck_id,
        primary_deck_name=live_name,
        primary_deck_is_new=deck_is_new,
        note_type_ids=[int(target_notetype_id)],
        added_note_ids=list(update_result.added_note_ids),
        added_word_keys=list(update_result.added_word_keys),
        added_note_hashes=dict(update_result.added_note_hashes),
        added_note_word_ids=dict(update_result.added_note_word_ids),
    )


def merge_link_after_update(
    link: ImportedDeckLink,
    result: DeckUpdateResult,
    *,
    unique_word_count: int | None,
    word_count: int | None = None,
    children_deck_count: int | None,
    imported_at: str,
    download_payload: dict[str, Any] | None = None,
) -> ImportedDeckLink:
    """Returns an updated ImportedDeckLink reflecting applied additions, removals, and fresh Jiten counts."""
    tracking = merge_imported_note_tracking(
        link,
        added_note_ids=result.added_note_ids,
        added_word_keys=result.added_word_keys,
        added_note_hashes=result.added_note_hashes,
        added_note_word_ids=result.added_note_word_ids,
        removed_note_ids=result.removed_note_ids,
        removed_word_keys=result.removed_word_keys,
    )
    expected_order: list[int] = []
    if link.expected_new_order:
        removed_set = set(result.removed_note_ids)
        prior_kept = [nid for nid in link.expected_new_order if nid not in removed_set]
        if result.actual_new_order is not None:
            added_set = set(result.added_note_ids)
            actual_existing = [nid for nid in result.actual_new_order if nid not in added_set]
            actual_existing_set = set(actual_existing)
            expected_existing = [nid for nid in prior_kept if nid in actual_existing_set]
            if result.follows_jiten_order or actual_existing == expected_existing:
                expected_order = list(result.actual_new_order)
            else:
                expected_order = prior_kept
        else:
            seen = set(prior_kept)
            expected_order = prior_kept + [nid for nid in result.added_note_ids if nid > 0 and nid not in seen]

    return ImportedDeckLink(
        anki_deck_id=link.anki_deck_id,
        jiten_deck_id=link.jiten_deck_id,
        anki_deck_name=link.anki_deck_name,
        parent_jiten_deck_id=link.parent_jiten_deck_id,
        imported_at=imported_at,
        download_payload=dict(download_payload) if download_payload else link.download_payload,
        jiten_unique_word_count=(
            max(0, int(unique_word_count))
            if unique_word_count is not None
            else link.jiten_unique_word_count
        ),
        jiten_word_count=(
            0
            if link.is_study_deck
            else (int(word_count) if (word_count is not None and int(word_count) > 0) else link.jiten_word_count)
        ),
        jiten_children_count=(
            max(0, int(children_deck_count))
            if children_deck_count is not None
            else link.jiten_children_count
        ),
        dismissed_unique_word_count=None,
        dismissed_children_count=None,
        ignore_updates=link.ignore_updates,
        imported_note_ids=tracking.note_ids,
        expected_new_order=expected_order,
        imported_word_keys=tracking.word_keys,
        imported_note_hashes=tracking.note_hashes,
        study_deck_id=link.study_deck_id,
        study_deck_title=link.study_deck_title,
        target_notetype_id=link.target_notetype_id,
        field_map=dict(link.field_map),
        imported_note_word_ids=tracking.note_word_ids,
    )
