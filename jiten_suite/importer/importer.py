"""Anki .apkg validation, import, parent deck placement, and Sync registration."""

from __future__ import annotations

import io
import os
import tempfile
import zipfile
from dataclasses import dataclass, field
from typing import Any, Callable

from ..anki_helpers import iter_chunks, safe_deck_and_child_ids
from ..client import MAX_APKG_BYTES
from ..settings import DeckSync, NoteTypeMapping, Settings, normalize_parent_deck

MAX_UNCOMPRESSED_APKG_BYTES = 500 * 1024 * 1024
ANKI_COLLECTION_MEMBERS = ("collection.anki21b", "collection.anki21", "collection.anki2")

WORD_FIELD_CANDIDATES = ("expression", "word", "vocabulary", "vocab", "kanji", "front")
READING_FIELD_CANDIDATES = ("expressionreading", "reading", "kana", "expressionfurigana", "furigana")


IMPORT_UNDO_NAME = "Import Jiten deck"


class ImportValidationError(ValueError):
    pass


@dataclass
class ImportResult:
    added: int = 0
    updated: int = 0
    skipped: int = 0
    found_notes: int = 0
    deck_ids: list[int] = field(default_factory=list)
    deck_names: list[str] = field(default_factory=list)
    primary_deck_id: int | None = None
    primary_deck_name: str = ""
    primary_deck_is_new: bool = False
    note_type_ids: list[int] = field(default_factory=list)
    added_note_ids: list[int] = field(default_factory=list)
    added_word_keys: list[str] = field(default_factory=list)
    added_note_hashes: dict[int, str] = field(default_factory=dict)
    added_note_word_ids: dict[int, tuple[int, int]] = field(default_factory=dict)
    sync_status: str = ""
    sync_message: str = ""

    def summary(self) -> str:
        parts: list[str] = []
        if self.added:
            word = "note" if self.added == 1 else "notes"
            parts.append(f"{self.added:,} {word} added")
        if self.updated:
            parts.append(f"{self.updated:,} updated")
        if self.skipped:
            parts.append(f"{self.skipped:,} skipped")
        counts = ", ".join(parts) if parts else "No new notes added"
        if self.primary_deck_name:
            base = f"Imported into {self.primary_deck_name}: {counts}."
        else:
            base = f"Import complete: {counts}."
        if self.sync_message:
            return f"{base} {self.sync_message}"
        return base


@dataclass
class SyncRegistrationResult:
    status: str  # unavailable, added, updated_existing, already_covered, skipped, error
    message: str = ""
    tokens: list[str] = field(default_factory=list)


def validate_apkg_bytes(data: bytes) -> None:
    """Validates downloaded .apkg bytes before handing them to Anki's importer."""
    if not data:
        raise ImportValidationError("The downloaded deck file is empty.")
    if len(data) > MAX_APKG_BYTES:
        raise ImportValidationError("The downloaded deck file exceeds the 100 MB safety limit.")
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            infos = zf.infolist()
            if not infos:
                raise ImportValidationError("The downloaded deck archive is empty.")
            total_uncompressed = 0
            names: set[str] = set()
            for info in infos:
                total_uncompressed += max(0, info.file_size)
                if total_uncompressed > MAX_UNCOMPRESSED_APKG_BYTES:
                    raise ImportValidationError("The downloaded deck archive expands beyond the safety limit.")
                names.add(info.filename)
            if not any(member in names for member in ANKI_COLLECTION_MEMBERS):
                raise ImportValidationError("The downloaded file is not a valid Anki deck package.")
    except ImportValidationError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise ImportValidationError(f"The downloaded file is not a valid Anki deck archive ({exc}).") from None


def write_temp_apkg(data: bytes) -> str:
    """Validates and writes .apkg bytes to a temporary file. Caller must delete the file."""
    validate_apkg_bytes(data)
    fd, path = tempfile.mkstemp(prefix="jiten_deck_", suffix=".apkg")
    try:
        try:
            handle = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with handle:
            handle.write(data)
        return path
    except Exception:
        remove_temp_file(path)
        raise


def remove_temp_file(path: str | None) -> None:
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def _extract_note_id(entry: Any) -> int | None:
    raw = getattr(entry, "id", entry)
    nid = getattr(raw, "nid", raw)
    try:
        value = int(nid)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _default_import_request(apkg_path: str) -> Any:
    from anki.collection import ImportAnkiPackageRequest

    try:
        from anki.collection import ImportAnkiPackageOptions
    except ImportError:  # Anki 23.10 only has it here.
        from anki.import_export_pb2 import ImportAnkiPackageOptions

    kwargs: dict[str, Any] = {
        "merge_notetypes": False,
        "with_scheduling": False,
        # Never overwrite an existing user-customized Lapis note type (enum value 2 = NEVER).
        "update_notetypes": 2,
    }
    try:
        opts = ImportAnkiPackageOptions(with_deck_configs=False, **kwargs)
    except (TypeError, ValueError):  # Anki 23.10 has no with_deck_configs option.
        opts = ImportAnkiPackageOptions(**kwargs)
    return ImportAnkiPackageRequest(package_path=apkg_path, options=opts)


def _deck_snapshot(col: Any) -> dict[int, str]:
    snapshot: dict[int, str] = {}
    for entry in col.decks.all_names_and_ids():
        did = int(getattr(entry, "id"))
        name = str(getattr(entry, "name"))
        snapshot[did] = name
    return snapshot


def _collect_note_decks_and_mids(col: Any, note_entries: list[Any], limit: int = 25) -> tuple[list[int], list[int]]:
    deck_ids: list[int] = []
    seen_decks: set[int] = set()
    mids: list[int] = []
    seen_mids: set[int] = set()
    for entry in note_entries[:limit]:
        nid = _extract_note_id(entry)
        if nid is None:
            continue
        try:
            note = col.get_note(nid)
        except Exception:
            continue
        mid = int(getattr(note, "mid", 0) or 0)
        if mid > 0 and mid not in seen_mids:
            seen_mids.add(mid)
            mids.append(mid)
        try:
            cards = note.cards()
        except Exception:
            cards = []
        for card in cards:
            did = int(getattr(card, "did", 0) or 0)
            if did > 0 and did not in seen_decks:
                seen_decks.add(did)
                deck_ids.append(did)
    return deck_ids, mids


def _mids_in_deck(col: Any, deck_id: int, limit: int = 20) -> list[int]:
    mids: list[int] = []
    seen: set[int] = set()
    try:
        nids = list(col.find_notes(f"did:{int(deck_id)}"))
    except Exception:
        return mids
    for nid in nids[:limit]:
        try:
            note = col.get_note(nid)
        except Exception:
            continue
        mid = int(getattr(note, "mid", 0) or 0)
        if mid > 0 and mid not in seen:
            seen.add(mid)
            mids.append(mid)
    return mids


def _clean_deck_segment(text: str) -> str:
    return " ".join((text or "").replace("::", " - ").split()).strip()


def _destination_deck_name(leaf: str, parent_deck: str) -> str:
    """The full Anki deck name for an import, placed under the parent deck unless it already names it."""
    leaf = _clean_deck_segment(leaf)
    parent = normalize_parent_deck(parent_deck)
    if parent and leaf and leaf.lower() != parent.lower() and not leaf.lower().startswith(parent.lower() + "::"):
        return f"{parent}::{leaf}"
    return leaf


def _format_deck_leaf_name(name: str, name_prefix: str) -> str:
    clean_prefix = _clean_deck_segment(name_prefix)
    if not clean_prefix:
        return name
    if name.lower().startswith(clean_prefix.lower()):
        return name
    return f"{clean_prefix} - {name}"


def _place_new_decks_under_parent(
    col: Any,
    new_decks: list[tuple[int, str]],
    parent_deck: str,
    *,
    name_prefix: str = "",
    target_deck_name: str = "",
) -> dict[int, tuple[int, str]]:
    """Renames/moves newly created top-level decks using optional target_deck_name, name_prefix, and parent_deck."""
    parent = normalize_parent_deck(parent_deck)
    clean_prefix = _clean_deck_segment(name_prefix)
    clean_target = _clean_deck_segment(target_deck_name)
    if (not parent and not clean_prefix and not clean_target) or not new_decks:
        return {}

    new_names = {name for _, name in new_decks}
    top_new: list[tuple[int, str]] = []
    for did, name in sorted(new_decks, key=lambda pair: pair[1].count("::")):
        parts = name.split("::")
        has_new_ancestor = any("::".join(parts[:i]) in new_names for i in range(1, len(parts)))
        if not has_new_ancestor:
            top_new.append((did, name))

    moved: dict[int, tuple[int, str]] = {}
    prefix = f"{parent}::" if parent else ""
    prefix_lower = prefix.lower()
    parent_lower = parent.lower()
    for idx, (did, name) in enumerate(top_new):
        if clean_target and idx == 0 and len(top_new) == 1:
            leaf_name = clean_target
        else:
            leaf_name = _format_deck_leaf_name(name, clean_prefix)
        leaf_lower = leaf_name.lower()
        # Avoid placing a deck under itself or under one of its own descendants.
        parent_conflicts = bool(
            parent_lower and (parent_lower == name.lower() or parent_lower.startswith(name.lower() + "::"))
        )
        if parent and not parent_conflicts and leaf_lower != parent_lower and not leaf_lower.startswith(prefix_lower):
            target_name = f"{parent}::{leaf_name}"
        else:
            target_name = leaf_name

        # If Anki split a title containing '::' into an empty wrapper + child deck(s), gather all
        # cards across the newly created subtree so none get stranded or double-nested.
        subtree_ids = [int(x) for x in col.decks.deck_and_child_ids(did)]
        is_split_wrapper = len(subtree_ids) > 1 and not list(col.find_cards(f"did:{int(did)}"))

        if target_name == name and not is_split_wrapper:
            moved[did] = (did, name)
            continue

        existing_id = col.decks.id_for_name(target_name)
        if existing_id is not None and int(existing_id) == did and not is_split_wrapper:
            # Case-only rename on the same deck (SQLite COLLATE unicase).
            if target_name != name:
                col.decks.rename(did, target_name)
            moved[did] = (did, target_name)
            continue

        if existing_id is None:
            card_bearing = (
                [c for c in subtree_ids if c != did and list(col.find_cards(f"did:{int(c)}"))]
                if is_split_wrapper
                else []
            )
            if is_split_wrapper and len(card_bearing) == 1:
                leaf_did = card_bearing[0]
                col.decks.rename(leaf_did, target_name)
                for sub_did in reversed(subtree_ids):
                    if sub_did == leaf_did:
                        continue
                    remaining = list(col.find_cards(f"did:{int(sub_did)}"))
                    children = list(col.decks.deck_and_child_ids(sub_did))
                    if not remaining and len(children) <= 1:
                        col.decks.remove([sub_did])
                for sub_did in subtree_ids:
                    moved[sub_did] = (leaf_did, target_name)
            else:
                col.decks.rename(did, target_name)
                moved[did] = (did, target_name)
        else:
            existing_int = int(existing_id)
            for sub_did in subtree_ids:
                if sub_did == existing_int:
                    continue
                card_ids = list(col.find_cards(f"did:{int(sub_did)}"))
                if card_ids:
                    col.set_deck(card_ids, existing_int)
            for sub_did in reversed(subtree_ids):
                if sub_did == existing_int:
                    continue
                remaining = list(col.find_cards(f"did:{int(sub_did)}"))
                children = list(col.decks.deck_and_child_ids(sub_did))
                if not remaining and len(children) <= 1:
                    col.decks.remove([sub_did])
            for sub_did in subtree_ids:
                moved[sub_did] = (existing_int, target_name)
    return moved


def import_apkg_into_collection(
    col: Any,
    apkg_path: str,
    *,
    parent_deck: str = "",
    name_prefix: str = "",
    target_deck_name: str = "",
    request_factory: Callable[[str], Any] | None = None,
) -> ImportResult:
    """Imports a validated .apkg into Anki via col.import_anki_package.

    Must run on Anki's collection queue (inside QueryOp).
    """
    before_decks = _deck_snapshot(col)
    undo_pos = (
        col.add_custom_undo_entry(IMPORT_UNDO_NAME)
        if hasattr(col, "add_custom_undo_entry")
        else None
    )
    moved_map: dict[int, tuple[int, str]] = {}
    collision_dest_id: int | None = None
    try:
        req = (request_factory or _default_import_request)(apkg_path)
        raw_result = col.import_anki_package(req)
        log = getattr(raw_result, "log", None)

        new_entries = list(getattr(log, "new", []) or [])
        updated_entries = list(getattr(log, "updated", []) or [])
        duplicate_entries = list(getattr(log, "duplicate", []) or [])
        first_field_entries = list(getattr(log, "first_field_match", []) or [])
        conflicting_entries = list(getattr(log, "conflicting", []) or [])
        empty_entries = list(getattr(log, "empty_first_field", []) or [])
        missing_nt_entries = list(getattr(log, "missing_notetype", []) or [])
        missing_deck_entries = list(getattr(log, "missing_deck", []) or [])

        added = len(new_entries)
        updated = len(updated_entries)
        skipped = (
            len(duplicate_entries)
            + len(first_field_entries)
            + len(conflicting_entries)
            + len(empty_entries)
            + len(missing_nt_entries)
            + len(missing_deck_entries)
        )
        found_notes = int(getattr(log, "found_notes", 0) or (added + updated + skipped))

        added_note_ids: list[int] = []
        seen_added_nids: set[int] = set()
        for entry in new_entries:
            nid = _extract_note_id(entry)
            if nid is not None and nid not in seen_added_nids:
                seen_added_nids.add(nid)
                added_note_ids.append(nid)

        after_decks = _deck_snapshot(col)
        new_decks = [(did, name) for did, name in after_decks.items() if did not in before_decks]
        new_decks = [(did, name) for did, name in new_decks if did != 1]

        if (parent_deck or name_prefix or target_deck_name) and new_decks:
            moved_map = _place_new_decks_under_parent(
                col,
                new_decks,
                parent_deck,
                name_prefix=name_prefix,
                target_deck_name=target_deck_name,
            )
        elif (parent_deck or name_prefix or target_deck_name) and not new_decks and added_note_ids:
            # Anki merged the incoming notes into an already-existing deck with the same internal name.
            # Move only the newly added cards to the intended destination so the existing deck is untouched.
            added_cids: list[int] = []
            landed_dids: set[int] = set()
            if hasattr(col, "db"):
                for chunk in iter_chunks(added_note_ids):
                    placeholders = ",".join("?" for _ in chunk)
                    for cid_raw, did_raw in col.db.all(
                        f"select id, did from cards where nid in ({placeholders})",
                        *chunk,
                    ):
                        added_cids.append(int(cid_raw))
                        landed_dids.add(int(did_raw))
            else:
                for nid in added_note_ids:
                    try:
                        note = col.get_note(nid)
                    except Exception:
                        continue
                    for card in note.cards():
                        added_cids.append(int(card.id))
                        landed_dids.add(int(card.did))
            if added_cids and hasattr(col, "set_deck"):
                pre_name = next((after_decks[d] for d in landed_dids if d in after_decks), "")
                leaf = _clean_deck_segment(target_deck_name) or _format_deck_leaf_name(pre_name, name_prefix)
                parent = normalize_parent_deck(parent_deck)
                if parent and leaf and leaf.lower() != parent.lower() and not leaf.lower().startswith(parent.lower() + "::"):
                    expected = f"{parent}::{leaf}"
                else:
                    expected = leaf
                if expected:
                    landed_names = {after_decks.get(d, "").lower() for d in landed_dids}
                    if any(name != expected.lower() for name in landed_names):
                        dest_did = int(col.decks.id(expected))
                        col.set_deck(added_cids, dest_did)
                        collision_dest_id = dest_did
                        for old_did in landed_dids:
                            moved_map[old_did] = (dest_did, expected)
    finally:
        if undo_pos is not None and hasattr(col, "merge_undo_entries"):
            col.merge_undo_entries(undo_pos)

    final_decks_snapshot = _deck_snapshot(col)
    note_deck_ids, mids = _collect_note_decks_and_mids(col, new_entries + updated_entries)

    resolved_ids: list[int] = []
    seen_resolved: set[int] = set()

    def _add_deck(did: int) -> None:
        final_id = moved_map[did][0] if did in moved_map else did
        if final_id in final_decks_snapshot and final_id not in seen_resolved:
            seen_resolved.add(final_id)
            resolved_ids.append(final_id)

    if collision_dest_id is not None:
        _add_deck(collision_dest_id)
    for did, _ in new_decks:
        _add_deck(did)
    for did in note_deck_ids:
        _add_deck(did)

    if not resolved_ids and target_deck_name:
        clean_target = _clean_deck_segment(target_deck_name)
        parent = normalize_parent_deck(parent_deck)
        expected = f"{parent}::{clean_target}" if parent else clean_target
        existing_id = col.decks.id_for_name(expected)
        if existing_id is not None:
            _add_deck(int(existing_id))

    if not mids and resolved_ids:
        for did in resolved_ids:
            for mid in _mids_in_deck(col, did):
                if mid not in mids:
                    mids.append(mid)

    resolved_names = [final_decks_snapshot[did] for did in resolved_ids if did in final_decks_snapshot]
    primary_id = resolved_ids[0] if resolved_ids else None
    primary_name = resolved_names[0] if resolved_names else ""

    added_word_keys: list[str] = []
    added_note_hashes: dict[int, str] = {}
    added_note_word_ids: dict[int, tuple[int, int]] = {}
    if added_note_ids and hasattr(col, "db"):
        from .updater import extract_note_keys, note_content_hash, parse_id_key

        seen_keys: set[str] = set()
        fnames_cache: dict[int, list[str]] = {}
        try:
            for chunk in iter_chunks(added_note_ids):
                placeholders = ",".join("?" for _ in chunk)
                for nid_raw, mid, raw_flds, raw_tags in col.db.all(
                    f"select id, mid, flds, tags from notes where id in ({placeholders})",
                    *chunk,
                ):
                    nid_i = int(nid_raw)
                    mid_i = int(mid)
                    flds_s = str(raw_flds or "")
                    tags_s = str(raw_tags or "")
                    added_note_hashes[nid_i] = note_content_hash(flds_s, tags_s)
                    if mid_i not in fnames_cache:
                        model = col.models.get(mid_i)
                        fnames_cache[mid_i] = list(col.models.field_names(model)) if model else []
                    values = flds_s.split("\x1f")
                    ikey, tkey, _word, _reading = extract_note_keys(fnames_cache[mid_i], values)
                    pair = parse_id_key(ikey)
                    if pair is not None:
                        added_note_word_ids[nid_i] = pair
                    for key in (ikey, tkey):
                        if key and key not in seen_keys:
                            seen_keys.add(key)
                            added_word_keys.append(key)
        except Exception:
            pass

    return ImportResult(
        added=added,
        updated=updated,
        skipped=skipped,
        found_notes=found_notes,
        deck_ids=resolved_ids,
        deck_names=resolved_names,
        primary_deck_id=primary_id,
        primary_deck_name=primary_name,
        primary_deck_is_new=primary_id is not None and primary_id not in before_decks,
        note_type_ids=mids,
        added_note_ids=added_note_ids,
        added_word_keys=added_word_keys,
        added_note_hashes=added_note_hashes,
        added_note_word_ids=added_note_word_ids,
    )


def detect_lapis_fields(field_names: list[str]) -> tuple[str, int, str, int]:
    """Picks (word_field, word_ord, reading_field, reading_ord) for a Jiten Lapis note type."""
    if not field_names:
        return "", 0, "", 0

    lowered = {name.strip().lower(): idx for idx, name in enumerate(field_names)}

    word_ord = 0
    for candidate in WORD_FIELD_CANDIDATES:
        if candidate in lowered:
            word_ord = lowered[candidate]
            break

    reading_ord: int | None = None
    for candidate in READING_FIELD_CANDIDATES:
        if candidate in lowered:
            reading_ord = lowered[candidate]
            break
    if reading_ord is None:
        reading_ord = 2 if len(field_names) > 2 else word_ord

    return field_names[word_ord], word_ord, field_names[reading_ord], reading_ord


def build_note_type_mapping(
    col: Any,
    mid: int,
    *,
    custom_field_map: dict[str, str] | None = None,
) -> NoteTypeMapping | None:
    """Builds a Jiten Sync NoteTypeMapping from an imported Anki note type."""
    model = col.models.get(mid)
    if not isinstance(model, dict):
        return None
    flds = model.get("flds") or []
    field_names = [str(f.get("name", "")) for f in flds if isinstance(f, dict)]
    if not field_names:
        return None
    parse_words = False
    if custom_field_map:
        from .field_map import sync_fields_from_field_map

        word_field, reading_field, parse_words = sync_fields_from_field_map(custom_field_map)
        if word_field in field_names:
            word_ord = field_names.index(word_field)
            reading_ord = field_names.index(reading_field) if reading_field in field_names else -1
            if reading_ord < 0:
                reading_field = ""
                parse_words = True
        else:
            word_field, word_ord, reading_field, reading_ord = detect_lapis_fields(field_names)
    else:
        word_field, word_ord, reading_field, reading_ord = detect_lapis_fields(field_names)
    tmpls = model.get("tmpls") or []
    template_name = str(tmpls[0].get("name", "Card 1")) if tmpls and isinstance(tmpls[0], dict) else "Card 1"
    return NoteTypeMapping(
        mid=int(mid),
        name=str(model.get("name", "")),
        word_field=word_field,
        reading_field=reading_field,
        template_ord=0,
        template_name=template_name,
        parse_words=parse_words,
        word_ord=word_ord,
        reading_ord=reading_ord,
    )


def register_deck_with_sync(
    col: Any,
    deck_id: int | None,
    deck_name: str,
    note_type_ids: list[int],
    *,
    get_settings: Callable[[], Settings],
    save_settings: Callable[[Settings], None],
    new_deck: bool = False,
    custom_field_map: dict[str, str] | None = None,
) -> SyncRegistrationResult:
    """Adds an imported deck directly to Jiten Suite's Sync settings.

    Avoids duplicate entries when the deck (or one of its parent decks) is already synced.
    """
    try:
        settings = get_settings()
    except Exception as exc:
        return SyncRegistrationResult("error", f"Could not read Jiten Sync settings: {exc}")

    if not settings.sync_enabled:
        return SyncRegistrationResult("unavailable", "")
    if not deck_id or not note_type_ids:
        return SyncRegistrationResult("skipped", "")

    mappings: dict[int, NoteTypeMapping] = {}
    for mid in note_type_ids:
        mapped = build_note_type_mapping(col, mid, custom_field_map=custom_field_map)
        if mapped is not None:
            mappings[int(mid)] = mapped
    if not mappings:
        return SyncRegistrationResult("skipped", "")

    covering: DeckSync | None = None
    for configured in settings.decks:
        cfg_id = int(configured.deck_id)
        if cfg_id == int(deck_id):
            covering = configured
            break
        try:
            child_ids = set(int(x) for x in col.decks.deck_and_child_ids(cfg_id))
        except Exception:
            child_ids = set()
        if int(deck_id) in child_ids:
            covering = configured
            break

    if covering is not None:
        added_mapping = False
        conflicts: list[str] = []
        for mid, mapped in mappings.items():
            existing = covering.note_types.get(mid)
            if existing is None:
                covering.note_types[mid] = mapped
                added_mapping = True
            elif existing.word_field and mapped.word_field and existing.word_field != mapped.word_field:
                nt_label = existing.name or mapped.name or f"note type #{mid}"
                conflicts.append(f'{nt_label} (Sync uses "{existing.word_field}")')
        if not added_mapping:
            if conflicts:
                return SyncRegistrationResult(
                    "conflict",
                    f"Jiten Sync field mismatch for {', '.join(conflicts)}. Update it in Jiten Sync settings if needed.",
                )
            parent_label = covering.deck_name or deck_name
            if int(covering.deck_id) != int(deck_id):
                return SyncRegistrationResult(
                    "already_covered",
                    f"Already synced via {parent_label} in Jiten Sync.",
                )
            return SyncRegistrationResult("already_covered", "Already configured in Jiten Sync.")
        try:
            save_settings(settings)
        except Exception as exc:
            return SyncRegistrationResult("error", f"Could not update Jiten Sync: {exc}")
        return SyncRegistrationResult(
            "updated_existing",
            # A new mapping can include existing reviews in sibling decks.
            "Updated deck settings. Run Jiten Sync to preview the changes.",
        )

    settings.decks.append(
        DeckSync(
            deck_id=int(deck_id),
            deck_name=deck_name,
            note_types=mappings,
        )
    )
    try:
        save_settings(settings)
    except Exception as exc:
        return SyncRegistrationResult("error", f"Could not save to Jiten Sync: {exc}")
    if not new_deck:
        return SyncRegistrationResult("added", "Added to Jiten Sync. Run Jiten Sync to preview the changes.")
    new_tokens = [f"{int(deck_id)}:{int(mid)}:{mapped.fingerprint()}" for mid, mapped in mappings.items()]
    return SyncRegistrationResult("added", "Added to Jiten Sync.", tokens=new_tokens)


def query_new_card_note_order(col: Any, deck_id: int, note_ids: list[int]) -> list[int]:
    """Returns note IDs among note_ids with New cards (type = 0, including suspended/buried) in deck_id, ordered by due."""
    if col is None or not deck_id or not note_ids:
        return []
    deck_ids = sorted(safe_deck_and_child_ids(col, int(deck_id)))
    if not deck_ids:
        return []
    deck_placeholders = ",".join("?" for _ in deck_ids)
    best_by_nid: dict[int, tuple[int, int]] = {}
    unique_nids = sorted({int(n) for n in note_ids if int(n) > 0})
    for chunk in iter_chunks(unique_nids):
        nid_placeholders = ",".join("?" for _ in chunk)
        rows = col.db.all(
            f"select nid, min(due), min(id) from cards"
            f" where did in ({deck_placeholders})"
            f" and odid = 0 and type = 0"
            f" and nid in ({nid_placeholders})"
            f" group by nid",
            *deck_ids,
            *chunk,
        )
        for nid_raw, due_raw, cid_raw in rows:
            nid = int(nid_raw)
            key = (int(due_raw), int(cid_raw))
            prev = best_by_nid.get(nid)
            if prev is None or key < prev:
                best_by_nid[nid] = key
    return [nid for nid, _key in sorted(best_by_nid.items(), key=lambda pair: (pair[1], pair[0]))]
