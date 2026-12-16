"""Per-profile tracking of Jiten decks imported into Anki for Coverage ('In Anki') and deck updates."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from typing import Any

from .anki_helpers import profile_slug as _profile_slug
from .covers import write_atomic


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
    jiten_children_count: int = 0
    dismissed_unique_word_count: int | None = None
    dismissed_children_count: int | None = None
    ignore_updates: bool = False
    imported_note_ids: list[int] = field(default_factory=list)
    imported_word_keys: list[str] = field(default_factory=list)
    imported_note_hashes: dict[int, str] = field(default_factory=dict)
    study_deck_id: int | None = None
    study_deck_title: str = ""

    @property
    def is_study_deck(self) -> bool:
        return self.study_deck_id is not None and self.study_deck_id > 0

    @property
    def has_saved_options(self) -> bool:
        return isinstance(self.download_payload, dict) and bool(self.download_payload)

    def has_update(self, unique_word_count: int, children_deck_count: int) -> bool:
        """Returns True when Jiten's current counts differ from both our baseline and any skipped state."""
        if self.is_study_deck or self.ignore_updates or not self.has_saved_options:
            return False
        if self.jiten_unique_word_count <= 0 and self.jiten_children_count <= 0:
            return False
        cur_u = max(0, int(unique_word_count or 0))
        cur_c = max(0, int(children_deck_count or 0))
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

    def update_change_label(self, unique_word_count: int, children_deck_count: int) -> str:
        """Short human-readable description of what changed on Jiten since last import/update."""
        parts: list[str] = []
        cur_c = max(0, int(children_deck_count or 0))
        cur_u = max(0, int(unique_word_count or 0))
        if cur_c != self.jiten_children_count and (self.jiten_children_count > 0 or cur_c > 0):
            diff_c = cur_c - self.jiten_children_count
            if diff_c > 0:
                word = "subdeck" if diff_c == 1 else "subdecks"
                parts.append(f"+{diff_c} {word}")
            else:
                parts.append(f"{self.jiten_children_count} -> {cur_c} subdecks")
        if self.jiten_unique_word_count > 0 and cur_u != self.jiten_unique_word_count:
            diff_u = cur_u - self.jiten_unique_word_count
            if diff_u > 0:
                u_word = "unique word" if diff_u == 1 else "unique words"
                parts.append(f"+{diff_u:,} {u_word}")
            else:
                u_word = "unique word" if cur_u == 1 else "unique words"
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
        return cls(
            anki_deck_id=anki_id,
            jiten_deck_id=0 if study_id is not None else jiten_id,
            anki_deck_name=str(data.get("anki_deck_name") or ""),
            parent_jiten_deck_id=None if study_id is not None else parent_id,
            imported_at=str(data.get("imported_at") or ""),
            download_payload=payload,
            jiten_unique_word_count=0 if study_id is not None else _nonneg_int(data.get("jiten_unique_word_count")),
            jiten_children_count=0 if study_id is not None else _nonneg_int(data.get("jiten_children_count")),
            dismissed_unique_word_count=None if study_id is not None else _opt_nonneg_int(data.get("dismissed_unique_word_count")),
            dismissed_children_count=None if study_id is not None else _opt_nonneg_int(data.get("dismissed_children_count")),
            ignore_updates=False if study_id is not None else bool(data.get("ignore_updates", False)),
            imported_note_ids=_clean_int_list(data.get("imported_note_ids")),
            imported_word_keys=_clean_str_list(data.get("imported_word_keys")),
            imported_note_hashes=_clean_hash_map(data.get("imported_note_hashes")),
            study_deck_id=study_id,
            study_deck_title=str(data.get("study_deck_title") or ""),
        )


class ImportedDeckStore:
    """Persists imported Jiten deck links per Anki profile inside user_files/."""

    def __init__(self, root_dir: str):
        self.root_dir = root_dir

    def _path(self, profile_name: str) -> str:
        return os.path.join(self.root_dir, f"imported_decks_{_profile_slug(profile_name)}.json")

    def _read_raw(self, profile_name: str) -> dict[str, Any]:
        try:
            with open(self._path(profile_name), "r", encoding="utf-8") as handle:
                parsed = json.load(handle)
        except (OSError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def load(self, profile_name: str) -> list[ImportedDeckLink]:
        parsed = self._read_raw(profile_name)
        raw_items = parsed.get("decks")
        if not isinstance(raw_items, list):
            return []
        links: list[ImportedDeckLink] = []
        for item in raw_items:
            link = ImportedDeckLink.from_dict(item)
            if link is not None:
                links.append(link)
        return links

    def save(self, profile_name: str, links: list[ImportedDeckLink]) -> None:
        existing = self._read_raw(profile_name)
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
        payload = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        write_atomic(self._path(profile_name), payload)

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

    def save_update_cache(
        self,
        profile_name: str,
        checked_at: float,
        remote_counts: dict[int, tuple[int, int]],
    ) -> None:
        """Persists fallback update check timestamp and remote deck counts alongside saved links."""
        existing = self._read_raw(profile_name)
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
        payload = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        write_atomic(self._path(profile_name), payload)

    @staticmethod
    def _matches_link(existing_item: ImportedDeckLink, target: ImportedDeckLink) -> bool:
        if existing_item.anki_deck_id == target.anki_deck_id:
            return True
        if existing_item.is_study_deck and target.is_study_deck:
            return existing_item.study_deck_id == target.study_deck_id
        if not existing_item.is_study_deck and not target.is_study_deck:
            return existing_item.jiten_deck_id == target.jiten_deck_id
        return False

    def record(self, profile_name: str, link: ImportedDeckLink) -> list[ImportedDeckLink]:
        existing = self.load(profile_name)
        kept = [item for item in existing if not self._matches_link(item, link)]
        updated = [link] + kept
        self.save(profile_name, updated)
        return updated

    def update_link(self, profile_name: str, updated_link: ImportedDeckLink) -> list[ImportedDeckLink]:
        existing = self.load(profile_name)
        out: list[ImportedDeckLink] = []
        replaced = False
        for item in existing:
            if self._matches_link(item, updated_link):
                if not replaced:
                    out.append(updated_link)
                    replaced = True
            else:
                out.append(item)
        if not replaced:
            out.insert(0, updated_link)
        self.save(profile_name, out)
        return out

    def remove_for_jiten_deck(self, profile_name: str, jiten_deck_id: int) -> bool:
        existing = self.load(profile_name)
        target = int(jiten_deck_id)
        kept = [item for item in existing if item.is_study_deck or item.jiten_deck_id != target]
        if len(kept) == len(existing):
            return False
        self.save(profile_name, kept)
        return True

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
        links = self.load(profile_name)
        if not links or col is None:
            return links
        live: list[ImportedDeckLink] = []
        changed = False
        for link in links:
            deck = col.decks.get(link.anki_deck_id, default=False)
            if not deck:
                changed = True
                continue
            live_name = deck.get("name") if isinstance(deck, dict) else ""
            if live_name and live_name != link.anki_deck_name:
                link = replace(link, anki_deck_name=str(live_name))
                changed = True
            live.append(link)
        if changed:
            try:
                self.save(profile_name, live)
            except OSError:
                pass
        return live
