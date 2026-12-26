"""Per-profile tracking of Jiten decks imported into Anki for Coverage ('In Anki') and deck updates."""

from __future__ import annotations

import functools
import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable

from .anki_helpers import profile_slug as _profile_slug, safe_deck_and_child_ids
from .client import DOWNLOAD_TYPE_TOP_CHRONOLOGICAL, DOWNLOAD_TYPE_TOP_DECK_FREQ
from .covers import write_atomic
from .settings import open_ended_max


def _opt_nonneg_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _nonneg_int(value: object) -> int:
    parsed = _opt_nonneg_int(value)
    return parsed if parsed is not None else 0


def _repair_capped_range(payload: dict[str, Any], unique_word_count: int) -> None:
    """Raises a saved range that ends exactly at the deck's size.

    Up to 1.0.2, imports saved the deck's size at the time as the limit, so updates missed words added later.
    Any other limit was chosen by the user and stays as it is.
    """
    if payload.get("downloadType") not in (DOWNLOAD_TYPE_TOP_DECK_FREQ, DOWNLOAD_TYPE_TOP_CHRONOLOGICAL):
        return
    if unique_word_count > 0 and payload.get("maxFrequency") == unique_word_count:
        payload["maxFrequency"] = open_ended_max(unique_word_count)


def _clean_int_list(value: object) -> list[int]:
    if not isinstance(value, (list, tuple)):
        return []
    seen: set[int] = set()
    out: list[int] = []
    for item in value:
        if isinstance(item, bool):
            continue
        try:
            num = int(item)
        except (TypeError, ValueError):
            continue
        if num > 0 and num not in seen:
            seen.add(num)
            out.append(num)
    return out


def _clean_str_list(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            continue
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _clean_hash_map(value: object) -> dict[int, str]:
    if not isinstance(value, dict):
        return {}
    out: dict[int, str] = {}
    for k, v in value.items():
        try:
            nid = int(k)
        except (TypeError, ValueError):
            continue
        if nid > 0 and isinstance(v, str) and v:
            out[nid] = v
    return out


def _clean_field_map(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in value.items():
        ak = str(k or "").strip()
        jv = str(v or "").strip()
        if ak and jv:
            out[ak] = jv
    return out


def _clean_word_id_map(value: object) -> dict[int, tuple[int, int]]:
    if not isinstance(value, dict):
        return {}
    out: dict[int, tuple[int, int]] = {}
    for k, v in value.items():
        try:
            nid = int(k)
        except (TypeError, ValueError):
            continue
        if nid <= 0 or not isinstance(v, (list, tuple)) or len(v) < 2:
            continue
        try:
            wid = int(v[0])
            ridx = int(v[1])
        except (TypeError, ValueError):
            continue
        if wid > 0 and 0 <= ridx <= 255:
            out[nid] = (wid, ridx)
    return out


@dataclass(frozen=True)
class ImportedNoteTracking:
    """Merged per-link note tracking state used by initial imports and incremental updates."""

    note_ids: list[int]
    word_keys: list[str]
    note_hashes: dict[int, str]
    note_word_ids: dict[int, tuple[int, int]]


def merge_imported_note_tracking(
    prior: ImportedDeckLink | None,
    *,
    added_note_ids: Iterable[int] = (),
    added_word_keys: Iterable[str] = (),
    added_note_hashes: dict[int, str] | None = None,
    added_note_word_ids: dict[int, tuple[int, int]] | None = None,
    removed_note_ids: Iterable[int] = (),
    removed_word_keys: Iterable[str] = (),
) -> ImportedNoteTracking:
    """Merges added and updater-removed note records onto a prior link while preserving order."""
    removed_nids = set(removed_note_ids)
    kept_nids = [nid for nid in (prior.imported_note_ids if prior else ()) if nid not in removed_nids]
    seen_nids = set(kept_nids)
    for nid in added_note_ids:
        if nid not in seen_nids:
            seen_nids.add(nid)
            kept_nids.append(nid)

    # Drop keys for notes that the updater itself removed (so if a later reparse restores them,
    # they aren't mistaken for user-deleted cards), while keeping keys for manually deleted cards.
    removed_keys = set(removed_word_keys)
    kept_keys = [k for k in (prior.imported_word_keys if prior else ()) if k not in removed_keys]
    seen_keys = set(kept_keys)
    for key in added_word_keys:
        if key not in seen_keys:
            seen_keys.add(key)
            kept_keys.append(key)

    kept_hashes = {
        nid: h
        for nid, h in (prior.imported_note_hashes.items() if prior else ())
        if nid not in removed_nids
    }
    for nid, h in (added_note_hashes or {}).items():
        if nid > 0 and h:
            kept_hashes[nid] = h

    kept_word_ids = {
        nid: pair
        for nid, pair in (prior.imported_note_word_ids.items() if prior else ())
        if nid not in removed_nids
    }
    for nid, pair in (added_note_word_ids or {}).items():
        if nid > 0:
            kept_word_ids[nid] = pair

    return ImportedNoteTracking(
        note_ids=kept_nids,
        word_keys=kept_keys,
        note_hashes=kept_hashes,
        note_word_ids=kept_word_ids,
    )


@dataclass
class ImportedDeckLink:
    """Links an Anki deck ID to the Jiten media deck (or study deck) it was imported from."""

    anki_deck_id: int
    jiten_deck_id: int
    anki_deck_name: str = ""
    parent_jiten_deck_id: int | None = None
    imported_at: str = ""
    # Saved download options & baseline stats for detecting and applying Jiten deck updates.
    download_payload: dict[str, Any] | None = None
    jiten_unique_word_count: int = 0
    jiten_word_count: int = 0
    jiten_children_count: int = 0
    dismissed_unique_word_count: int | None = None
    dismissed_children_count: int | None = None
    ignore_updates: bool = False
    imported_note_ids: list[int] = field(default_factory=list)
    expected_new_order: list[int] = field(default_factory=list)
    imported_word_keys: list[str] = field(default_factory=list)
    imported_note_hashes: dict[int, str] = field(default_factory=dict)
    study_deck_id: int | None = None
    study_deck_title: str = ""
    target_notetype_id: int | None = None
    field_map: dict[str, str] = field(default_factory=dict)
    imported_note_word_ids: dict[int, tuple[int, int]] = field(default_factory=dict)

    def connects_same_decks(self, other: "ImportedDeckLink") -> bool:
        return (self.anki_deck_id, self.jiten_deck_id, self.study_deck_id or 0) == (
            other.anki_deck_id, other.jiten_deck_id, other.study_deck_id or 0
        )

    @property
    def is_study_deck(self) -> bool:
        return self.study_deck_id is not None and self.study_deck_id > 0

    @property
    def has_saved_options(self) -> bool:
        return isinstance(self.download_payload, dict) and bool(self.download_payload)

    @property
    def has_custom_notetype(self) -> bool:
        return bool(self.target_notetype_id and self.target_notetype_id > 0 and self.field_map)

    @property
    def needs_study_baseline(self) -> bool:
        return bool(
            self.is_study_deck
            and self.has_saved_options
            and not self.ignore_updates
            and self.jiten_unique_word_count <= 0
        )

    def has_update(self, unique_word_count: int, children_deck_count: int = 0) -> bool:
        """Returns True when Jiten's current counts differ from both our baseline and any skipped state."""
        if self.ignore_updates or not self.has_saved_options:
            return False
        cur_u = max(0, int(unique_word_count or 0))
        cur_c = 0 if self.is_study_deck else max(0, int(children_deck_count or 0))
        if self.is_study_deck:
            if self.jiten_unique_word_count <= 0 or cur_u <= 0:
                return False
            if cur_u == self.jiten_unique_word_count:
                return False
            if self.dismissed_unique_word_count is not None and cur_u == self.dismissed_unique_word_count:
                return False
            return True
        if self.jiten_unique_word_count <= 0 and self.jiten_children_count <= 0:
            return False
        if cur_u <= 0 and cur_c <= 0:
            return False
        if cur_u == self.jiten_unique_word_count and cur_c == self.jiten_children_count:
            return False
        if (
            self.dismissed_unique_word_count is not None
            and cur_u == self.dismissed_unique_word_count
            and cur_c == (self.dismissed_children_count if self.dismissed_children_count is not None else cur_c)
        ):
            return False
        return True

    def update_change_label(self, unique_word_count: int, children_deck_count: int = 0) -> str:
        """Short human-readable description of what changed on Jiten since last import/update."""
        parts: list[str] = []
        cur_c = 0 if self.is_study_deck else max(0, int(children_deck_count or 0))
        cur_u = max(0, int(unique_word_count or 0))
        if not self.is_study_deck and cur_c != self.jiten_children_count and (self.jiten_children_count > 0 or cur_c > 0):
            diff_c = cur_c - self.jiten_children_count
            if diff_c > 0:
                word = "subdeck" if diff_c == 1 else "subdecks"
                parts.append(f"+{diff_c} {word}")
            else:
                parts.append(f"{self.jiten_children_count} -> {cur_c} subdecks")
        if self.jiten_unique_word_count > 0 and cur_u != self.jiten_unique_word_count:
            diff_u = cur_u - self.jiten_unique_word_count
            word_unit_s = "word" if self.is_study_deck else "unique word"
            word_unit_p = "words" if self.is_study_deck else "unique words"
            if diff_u > 0:
                u_word = word_unit_s if diff_u == 1 else word_unit_p
                parts.append(f"+{diff_u:,} {u_word}")
            else:
                u_word = word_unit_s if cur_u == 1 else word_unit_p
                parts.append(f"{self.jiten_unique_word_count:,} -> {cur_u:,} {u_word}")
        return ", ".join(parts) if parts else "Updated on Jiten"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "anki_deck_id": int(self.anki_deck_id),
            "jiten_deck_id": int(self.jiten_deck_id),
            "anki_deck_name": self.anki_deck_name,
            "parent_jiten_deck_id": self.parent_jiten_deck_id,
            "imported_at": self.imported_at,
        }
        if isinstance(self.download_payload, dict) and self.download_payload:
            out["download_payload"] = dict(self.download_payload)
        if self.jiten_unique_word_count > 0:
            out["jiten_unique_word_count"] = int(self.jiten_unique_word_count)
        if self.jiten_word_count > 0:
            out["jiten_word_count"] = int(self.jiten_word_count)
        if self.jiten_children_count > 0:
            out["jiten_children_count"] = int(self.jiten_children_count)
        if self.dismissed_unique_word_count is not None:
            out["dismissed_unique_word_count"] = int(self.dismissed_unique_word_count)
        if self.dismissed_children_count is not None:
            out["dismissed_children_count"] = int(self.dismissed_children_count)
        if self.ignore_updates:
            out["ignore_updates"] = True
        if self.imported_note_ids:
            out["imported_note_ids"] = _clean_int_list(self.imported_note_ids)
        if self.expected_new_order:
            out["expected_new_order"] = _clean_int_list(self.expected_new_order)
        if self.imported_word_keys:
            out["imported_word_keys"] = _clean_str_list(self.imported_word_keys)
        if self.imported_note_hashes:
            out["imported_note_hashes"] = {
                str(int(nid)): h for nid, h in self.imported_note_hashes.items() if int(nid) > 0 and h
            }
        if self.is_study_deck:
            out["study_deck_id"] = int(self.study_deck_id or 0)
            if self.study_deck_title:
                out["study_deck_title"] = self.study_deck_title
        if self.target_notetype_id and self.target_notetype_id > 0:
            out["target_notetype_id"] = int(self.target_notetype_id)
        cleaned_map = _clean_field_map(self.field_map)
        if cleaned_map:
            out["field_map"] = cleaned_map
        if self.imported_note_word_ids:
            out["imported_note_word_ids"] = {
                str(int(nid)): [int(pair[0]), int(pair[1])]
                for nid, pair in self.imported_note_word_ids.items()
                if int(nid) > 0 and int(pair[0]) > 0 and 0 <= int(pair[1]) <= 255
            }
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ImportedDeckLink | None":
        if not isinstance(data, dict):
            return None
        try:
            anki_id = int(data.get("anki_deck_id") or 0)
            jiten_id = int(data.get("jiten_deck_id") or 0)
        except (TypeError, ValueError):
            return None
        raw_study = data.get("study_deck_id")
        try:
            study_id = int(raw_study) if raw_study is not None else None
        except (TypeError, ValueError):
            study_id = None
        if study_id is not None and study_id <= 0:
            study_id = None
        if anki_id <= 0 or (jiten_id <= 0 and study_id is None):
            return None
        raw_parent = data.get("parent_jiten_deck_id")
        try:
            parent_id = int(raw_parent) if raw_parent is not None else None
        except (TypeError, ValueError):
            parent_id = None
        if parent_id is not None and parent_id <= 0:
            parent_id = None
        raw_payload = data.get("download_payload")
        payload = dict(raw_payload) if isinstance(raw_payload, dict) and raw_payload else None
        if payload is not None:
            _repair_capped_range(payload, _nonneg_int(data.get("jiten_unique_word_count")))
        raw_target_mid = data.get("target_notetype_id")
        try:
            target_mid = int(raw_target_mid) if raw_target_mid is not None else None
        except (TypeError, ValueError):
            target_mid = None
        if target_mid is not None and target_mid <= 0:
            target_mid = None
        return cls(
            anki_deck_id=anki_id,
            jiten_deck_id=0 if study_id is not None else jiten_id,
            anki_deck_name=str(data.get("anki_deck_name") or ""),
            parent_jiten_deck_id=None if study_id is not None else parent_id,
            imported_at=str(data.get("imported_at") or ""),
            download_payload=payload,
            jiten_unique_word_count=_nonneg_int(data.get("jiten_unique_word_count")),
            jiten_word_count=0 if study_id is not None else _nonneg_int(data.get("jiten_word_count")),
            jiten_children_count=0 if study_id is not None else _nonneg_int(data.get("jiten_children_count")),
            dismissed_unique_word_count=_opt_nonneg_int(data.get("dismissed_unique_word_count")),
            dismissed_children_count=None if study_id is not None else _opt_nonneg_int(data.get("dismissed_children_count")),
            ignore_updates=bool(data.get("ignore_updates", False)),
            imported_note_ids=_clean_int_list(data.get("imported_note_ids")),
            expected_new_order=_clean_int_list(data.get("expected_new_order")),
            imported_word_keys=_clean_str_list(data.get("imported_word_keys")),
            imported_note_hashes=_clean_hash_map(data.get("imported_note_hashes")),
            study_deck_id=study_id,
            study_deck_title=str(data.get("study_deck_title") or ""),
            target_notetype_id=target_mid,
            field_map=_clean_field_map(data.get("field_map")),
            imported_note_word_ids=_clean_word_id_map(data.get("imported_note_word_ids")),
        )


def _locked(method: Callable[..., Any]) -> Callable[..., Any]:
    """Runs a read-then-save method as one step, since imports can save from a background thread."""

    @functools.wraps(method)
    def run(self: "ImportedDeckStore", *args: Any, **kwargs: Any) -> Any:
        with self._save_lock:
            return method(self, *args, **kwargs)

    return run


class ImportedDeckStore:
    """Persists imported Jiten deck links per Anki profile inside user_files/."""

    def __init__(
        self,
        root_dir: str,
        *,
        on_corrupt_backup: Callable[[str, str], None] | None = None,
    ):
        self.root_dir = root_dir
        self._on_corrupt_backup = on_corrupt_backup
        self._backed_up_corrupt: set[str] = set()
        self._save_lock = threading.RLock()
        self._cache_lock = threading.Lock()
        self._raw_cache: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}
        self._links_cache: dict[str, tuple[tuple[int, int, int], tuple[ImportedDeckLink, ...]]] = {}

    def _path(self, profile_name: str) -> str:
        return os.path.join(self.root_dir, f"imported_decks_{_profile_slug(profile_name)}.json")

    @staticmethod
    def _file_stat_key(path: str) -> tuple[int, int, int] | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (int(st.st_mtime_ns), int(st.st_size), int(st.st_ino))

    def _write_doc(
        self,
        path: str,
        doc: dict[str, Any],
        links: list[ImportedDeckLink] | None = None,
    ) -> None:
        payload = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        write_atomic(path, payload)
        self._backed_up_corrupt.discard(path)
        stat_after = self._file_stat_key(path)
        with self._cache_lock:
            if stat_after is None:
                self._raw_cache.pop(path, None)
                self._links_cache.pop(path, None)
                return
            prev_raw = self._raw_cache.get(path)
            prev_links = self._links_cache.get(path)
            self._raw_cache[path] = (stat_after, doc)
            if links is not None:
                self._links_cache[path] = (stat_after, tuple(links))
            elif prev_raw is not None and prev_links is not None and prev_links[0] == prev_raw[0]:
                self._links_cache[path] = (stat_after, prev_links[1])
            else:
                self._links_cache.pop(path, None)

    def _invalidate_cache(self, path: str) -> None:
        with self._cache_lock:
            self._raw_cache.pop(path, None)
            self._links_cache.pop(path, None)

    def _read_raw_checked(self, profile_name: str) -> tuple[dict[str, Any], bool]:
        path = self._path(profile_name)
        stat_key = self._file_stat_key(path)
        if stat_key is not None:
            with self._cache_lock:
                cached = self._raw_cache.get(path)
                if cached is not None and cached[0] == stat_key:
                    return cached[1], False
        try:
            with open(path, "r", encoding="utf-8") as handle:
                parsed = json.load(handle)
        except FileNotFoundError:
            self._invalidate_cache(path)
            return {}, False
        except (OSError, ValueError):
            self._invalidate_cache(path)
            return {}, True
        if not isinstance(parsed, dict):
            self._invalidate_cache(path)
            return {}, True
        if "decks" in parsed and not isinstance(parsed.get("decks"), list):
            self._invalidate_cache(path)
            return {}, True
        # Sync reads this file on a background thread. Skip caching when a save landed mid-read,
        # so old contents are never cached under the new file's stat key.
        if stat_key is not None and self._file_stat_key(path) == stat_key:
            with self._cache_lock:
                self._raw_cache[path] = (stat_key, parsed)
                cached_links = self._links_cache.get(path)
                if cached_links is not None and cached_links[0] != stat_key:
                    self._links_cache.pop(path, None)
        return parsed, False

    def _backup_corrupt_file(self, profile_name: str) -> str | None:
        path = self._path(profile_name)
        if path in self._backed_up_corrupt or not os.path.exists(path):
            return None
        backup = f"{path}.corrupt"
        if os.path.exists(backup):
            ts = int(time.time())
            candidate = f"{path}.corrupt.{ts}"
            suffix = 1
            while os.path.exists(candidate):
                candidate = f"{path}.corrupt.{ts}.{suffix}"
                suffix += 1
            backup = candidate
        try:
            shutil.copy2(path, backup)
        except OSError:
            return None
        self._backed_up_corrupt.add(path)
        if self._on_corrupt_backup is not None:
            self._on_corrupt_backup(path, backup)
        return backup

    def _read_raw(self, profile_name: str) -> dict[str, Any]:
        parsed, corrupt = self._read_raw_checked(profile_name)
        if corrupt:
            self._backup_corrupt_file(profile_name)
        return parsed

    def load(self, profile_name: str) -> list[ImportedDeckLink]:
        path = self._path(profile_name)
        stat_key = self._file_stat_key(path)
        if stat_key is not None:
            with self._cache_lock:
                cached = self._links_cache.get(path)
                if cached is not None and cached[0] == stat_key:
                    return list(cached[1])
        parsed, corrupt = self._read_raw_checked(profile_name)
        if corrupt:
            self._backup_corrupt_file(profile_name)
            return []
        raw_items = parsed.get("decks")
        if not isinstance(raw_items, list):
            return []
        links: list[ImportedDeckLink] = []
        for item in raw_items:
            link = ImportedDeckLink.from_dict(item)
            if link is not None:
                links.append(link)
        if stat_key is not None and self._file_stat_key(path) == stat_key:
            with self._cache_lock:
                self._links_cache[path] = (stat_key, tuple(links))
        return links

    @_locked
    def save(self, profile_name: str, links: list[ImportedDeckLink]) -> None:
        existing, corrupt = self._read_raw_checked(profile_name)
        path = self._path(profile_name)
        if corrupt and path not in self._backed_up_corrupt:
            if self._backup_corrupt_file(profile_name) is None:
                raise OSError(f"Could not back up unreadable linked-decks file before saving: {path}")
        doc: dict[str, Any] = {"version": 1, "decks": [link.to_dict() for link in links]}
        if isinstance(existing.get("last_update_check"), (int, float)):
            doc["last_update_check"] = float(existing["last_update_check"])
        if isinstance(existing.get("remote_counts"), dict):
            valid_ids = {str(link.jiten_deck_id) for link in links if not link.is_study_deck and link.jiten_deck_id > 0}
            kept_remote = {
                k: v for k, v in existing["remote_counts"].items() if k in valid_ids
            }
            if kept_remote:
                doc["remote_counts"] = kept_remote
        if isinstance(existing.get("last_study_update_check"), (int, float)):
            doc["last_study_update_check"] = float(existing["last_study_update_check"])
        if isinstance(existing.get("remote_study_counts"), dict):
            valid_study = {
                str(link.study_deck_id) for link in links if link.is_study_deck and (link.study_deck_id or 0) > 0
            }
            kept_study = {
                k: v for k, v in existing["remote_study_counts"].items() if k in valid_study
            }
            if kept_study:
                doc["remote_study_counts"] = kept_study
        self._write_doc(path, doc, links=links)

    def load_update_cache(self, profile_name: str) -> tuple[float, dict[int, tuple[int, int]]]:
        """Returns (last_checked_epoch, {jiten_deck_id: (unique_word_count, children_deck_count)})."""
        parsed = self._read_raw(profile_name)
        raw_ts = parsed.get("last_update_check")
        ts = float(raw_ts) if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) else 0.0
        counts: dict[int, tuple[int, int]] = {}
        raw_counts = parsed.get("remote_counts")
        if isinstance(raw_counts, dict):
            for k, v in raw_counts.items():
                try:
                    did = int(k)
                except (TypeError, ValueError):
                    continue
                if did > 0 and isinstance(v, (list, tuple)) and len(v) >= 2:
                    u = _nonneg_int(v[0])
                    c = _nonneg_int(v[1])
                    counts[did] = (u, c)
        return ts, counts

    @_locked
    def save_update_cache(
        self,
        profile_name: str,
        checked_at: float,
        remote_counts: dict[int, tuple[int, int]],
    ) -> None:
        """Persists fallback update check timestamp and remote deck counts alongside saved links."""
        existing, corrupt = self._read_raw_checked(profile_name)
        if corrupt:
            self._backup_corrupt_file(profile_name)
            return
        decks = existing.get("decks") if isinstance(existing.get("decks"), list) else []
        doc: dict[str, Any] = {
            "version": 1,
            "decks": decks,
            "last_update_check": float(checked_at),
            "remote_counts": {
                str(int(did)): [max(0, int(u)), max(0, int(c))]
                for did, (u, c) in remote_counts.items()
                if int(did) > 0
            },
        }
        if isinstance(existing.get("last_study_update_check"), (int, float)):
            doc["last_study_update_check"] = float(existing["last_study_update_check"])
        if isinstance(existing.get("remote_study_counts"), dict):
            doc["remote_study_counts"] = existing["remote_study_counts"]
        self._write_doc(self._path(profile_name), doc)

    def load_study_update_cache(self, profile_name: str) -> tuple[float, dict[int, int]]:
        parsed = self._read_raw(profile_name)
        raw_ts = parsed.get("last_study_update_check")
        ts = float(raw_ts) if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) else 0.0
        counts: dict[int, int] = {}
        raw_counts = parsed.get("remote_study_counts")
        if isinstance(raw_counts, dict):
            for k, v in raw_counts.items():
                try:
                    sid = int(k)
                except (TypeError, ValueError):
                    continue
                if sid > 0:
                    counts[sid] = _nonneg_int(v)
        return ts, counts

    @_locked
    def save_study_update_cache(
        self,
        profile_name: str,
        checked_at: float,
        remote_counts: dict[int, int],
    ) -> None:
        existing, corrupt = self._read_raw_checked(profile_name)
        if corrupt:
            self._backup_corrupt_file(profile_name)
            return
        decks = existing.get("decks") if isinstance(existing.get("decks"), list) else []
        doc: dict[str, Any] = {
            "version": 1,
            "decks": decks,
            "last_study_update_check": float(checked_at),
            "remote_study_counts": {
                str(int(sid)): max(0, int(total))
                for sid, total in remote_counts.items()
                if int(sid) > 0
            },
        }
        if isinstance(existing.get("last_update_check"), (int, float)):
            doc["last_update_check"] = float(existing["last_update_check"])
        if isinstance(existing.get("remote_counts"), dict):
            doc["remote_counts"] = existing["remote_counts"]
        self._write_doc(self._path(profile_name), doc)

    @staticmethod
    def note_word_ids_from_links(links: Iterable[ImportedDeckLink]) -> dict[int, tuple[int, int]]:
        out: dict[int, tuple[int, int]] = {}
        for link in links:
            if link.imported_note_word_ids:
                out.update(link.imported_note_word_ids)
        return out

    def note_word_ids_map(self, profile_name: str) -> dict[int, tuple[int, int]]:
        return self.note_word_ids_from_links(self.load(profile_name))

    @staticmethod
    def _matches_link(existing_item: ImportedDeckLink, target: ImportedDeckLink) -> bool:
        if existing_item.anki_deck_id == target.anki_deck_id:
            return True
        if existing_item.is_study_deck and target.is_study_deck:
            return existing_item.study_deck_id == target.study_deck_id
        if not existing_item.is_study_deck and not target.is_study_deck:
            return existing_item.jiten_deck_id == target.jiten_deck_id
        return False

    def replaced_by(self, profile_name: str, link: ImportedDeckLink) -> ImportedDeckLink | None:
        """The saved link that recording this one would replace."""
        return next((item for item in self.load(profile_name) if self._matches_link(item, link)), None)

    @_locked
    def record(self, profile_name: str, link: ImportedDeckLink) -> list[ImportedDeckLink]:
        existing = self.load(profile_name)
        kept = [item for item in existing if not self._matches_link(item, link)]
        updated = [link] + kept
        self.save(profile_name, updated)
        return updated

    @_locked
    def update_link(self, profile_name: str, updated_link: ImportedDeckLink) -> bool:
        """Saves new details for a link. Returns False if that Anki deck and Jiten deck aren't linked anymore.

        An Update window can stay open while its link is removed or moves to another deck. It must not bring it back.
        """
        links = self.load(profile_name)
        index = next((i for i, item in enumerate(links) if item.connects_same_decks(updated_link)), None)
        if index is None:
            return False
        links[index] = updated_link
        self.save(profile_name, links)
        return True

    def is_linked(self, profile_name: str, link: ImportedDeckLink) -> bool:
        return any(item.connects_same_decks(link) for item in self.load(profile_name))

    @_locked
    def remove_for_jiten_deck(self, profile_name: str, jiten_deck_id: int) -> bool:
        existing = self.load(profile_name)
        target = int(jiten_deck_id)
        kept = [item for item in existing if item.is_study_deck or item.jiten_deck_id != target]
        if len(kept) == len(existing):
            return False
        self.save(profile_name, kept)
        return True

    @_locked
    def remove_for_anki_deck(self, profile_name: str, anki_deck_id: int) -> bool:
        existing = self.load(profile_name)
        target = int(anki_deck_id)
        kept = [item for item in existing if item.anki_deck_id != target]
        if len(kept) == len(existing):
            return False
        self.save(profile_name, kept)
        return True

    def find_by_anki_deck(self, profile_name: str, anki_deck_id: int, col: Any = None) -> ImportedDeckLink | None:
        links = self.live_links(profile_name, col) if col is not None else self.load(profile_name)
        target = int(anki_deck_id)
        for link in links:
            if link.anki_deck_id == target:
                return link
        return None

    def find_by_jiten_deck(self, profile_name: str, jiten_deck_id: int, col: Any = None) -> ImportedDeckLink | None:
        links = self.live_links(profile_name, col) if col is not None else self.load(profile_name)
        target = int(jiten_deck_id)
        for link in links:
            if not link.is_study_deck and link.jiten_deck_id == target:
                return link
        return None

    def find_by_study_deck(self, profile_name: str, study_deck_id: int, col: Any = None) -> ImportedDeckLink | None:
        links = self.live_links(profile_name, col) if col is not None else self.load(profile_name)
        target = int(study_deck_id)
        for link in links:
            if link.is_study_deck and link.study_deck_id == target:
                return link
        return None

    def live_links(self, profile_name: str, col: Any) -> list[ImportedDeckLink]:
        """Links whose Anki deck exists. Others are hidden, not deleted, so undoing a deck deletion restores them."""
        links = self.load(profile_name)
        if not links or col is None:
            return links
        live: list[ImportedDeckLink] = []
        renamed: dict[int, str] = {}
        for link in links:
            deck = col.decks.get(link.anki_deck_id, default=False)
            if not deck:
                continue
            live_name = deck.get("name") if isinstance(deck, dict) else ""
            if live_name and live_name != link.anki_deck_name:
                link = replace(link, anki_deck_name=str(live_name))
                renamed[link.anki_deck_id] = link.anki_deck_name
            live.append(link)
        if renamed:
            self._save_deck_names(profile_name, renamed)
        return live

    @_locked
    def _save_deck_names(self, profile_name: str, names: dict[int, str]) -> None:
        links = [
            replace(link, anki_deck_name=names.get(link.anki_deck_id, link.anki_deck_name))
            for link in self.load(profile_name)
        ]
        try:
            self.save(profile_name, links)
        except OSError:
            pass

    @_locked
    def prune_missing(self, profile_name: str, col: Any) -> int:
        """Drops links to deleted decks. Only call on profile open, when a deletion can't be undone anymore."""
        if col is None:
            return 0
        links = self.load(profile_name)
        kept = [link for link in links if col.decks.get(link.anki_deck_id, default=False)]
        if len(kept) < len(links):
            self.save(profile_name, kept)
        return len(links) - len(kept)

    @staticmethod
    def deck_field_maps_from_links(
        links: Iterable[ImportedDeckLink],
        col: Any = None,
    ) -> dict[tuple[int, int], dict[str, str]]:
        """Returns {(anki_deck_id, target_notetype_id): field_map} for linked custom-notetype decks (including subdecks)."""
        exact: dict[tuple[int, int], dict[str, str]] = {}
        inherited: dict[tuple[int, int], dict[str, str]] = {}
        for link in links:
            if not link.has_custom_notetype or not link.target_notetype_id:
                continue
            mid = int(link.target_notetype_id)
            fmap = dict(link.field_map)
            exact[(int(link.anki_deck_id), mid)] = fmap
            if col is not None:
                for child_did in safe_deck_and_child_ids(col, int(link.anki_deck_id)):
                    if child_did != int(link.anki_deck_id):
                        inherited[(int(child_did), mid)] = fmap
        out = dict(inherited)
        out.update(exact)
        return out

    def deck_field_maps(self, profile_name: str, col: Any = None) -> dict[tuple[int, int], dict[str, str]]:
        return self.deck_field_maps_from_links(self.load(profile_name), col)
