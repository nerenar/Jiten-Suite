"""Scan, match, suspend, and revert logic for already-known Jiten words."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, NamedTuple

from ..anki_helpers import (
    find_sync_mapping,
    is_cram_filtered_card,
    iter_chunks,
    kata_to_hira,
    safe_deck_and_child_ids,
)
from ..card_info.extract import extract_jiten_word_id, extract_word_and_reading
from ..importer.field_map import note_type_mapping_from_field_map
from ..settings import Settings
from ..sync.furigana import furigana_to_reading
from ..sync.snapshot import SnapshotStore

_KANA_ONLY_RE = re.compile(r"^[\u3040-\u309f\u30a0-\u30ffー・\s]+$")
_HAS_HIRAGANA_RE = re.compile(r"[\u3041-\u3096]")

SUSPEND_TAG = "jiten::suspended"
SUSPEND_KNOWN_UNDO_LABEL = "Jiten: Suspend known cards"
REVERT_SUSPEND_UNDO_LABEL = "Jiten: Revert suspended cards"
UNSUSPEND_ALL_UNDO_LABEL = "Jiten: Unsuspend all jiten::suspended cards"
AUTO_SUSPEND_SYNC_UNDO_LABEL = "Jiten: Suspend duplicate new cards"
AUTO_SUSPEND_SYNC_LOOKBACK_MS = 30 * 86400 * 1000
_UNTOUCHED_NEW_CARD_SQL = (
    "and c.odid = 0 and c.queue = 0 and c.type = 0 and c.reps = 0 and c.lapses = 0"
    " and (c.flags & 7) = 0"
    " and not exists (select 1 from revlog r where r.cid = c.id)"
)
RESOLVED_MATCH_TTL = 30 * 86400.0
RESOLVED_MISS_TTL = 3 * 86400.0

KNOWN_STATE_YOUNG = 1
KNOWN_STATE_MATURE = 2
KNOWN_STATE_BLACKLISTED = 3
KNOWN_STATE_MASTERED = 5

CATEGORY_LABELS: dict[str, str] = {
    "mastered": "Mastered",
    "mature": "Mature",
    "blacklisted": "Blacklisted",
    "young": "Young",
}
CATEGORY_ORDER: tuple[str, ...] = ("mastered", "mature", "blacklisted", "young")


def classify_known_states(states: list[int] | tuple[int, ...] | set[int]) -> str:
    if not states:
        return ""
    state_set = set(states)
    if KNOWN_STATE_MASTERED in state_set:
        return "mastered"
    if KNOWN_STATE_MATURE in state_set:
        return "mature"
    if KNOWN_STATE_BLACKLISTED in state_set:
        return "blacklisted"
    if KNOWN_STATE_YOUNG in state_set:
        return "young"
    return ""


def build_known_state_index(
    known_states: dict[tuple[int, int], list[int]],
    *,
    include_mastered: bool = True,
    include_mature: bool = True,
    include_blacklisted: bool = True,
    include_young: bool = False,
) -> dict[tuple[int, int], str]:
    allowed: set[str] = set()
    if include_mastered:
        allowed.add("mastered")
    if include_mature:
        allowed.add("mature")
    if include_blacklisted:
        allowed.add("blacklisted")
    if include_young:
        allowed.add("young")
    if not allowed:
        return {}

    index: dict[tuple[int, int], str] = {}
    for key, states in known_states.items():
        cat = classify_known_states(states)
        if cat and cat in allowed:
            index[key] = cat
    return index


def collect_resolved_word_keys(
    scan: "DeckNewScan",
    newly_resolved: dict[bool, dict[tuple[str, str], tuple[int, int] | None]],
) -> list[tuple[int, int]]:
    keys: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for cand in scan.candidates:
        wid = cand.word_id
        ridx = cand.reading_index
        if wid is None or ridx is None:
            hit = (newly_resolved.get(cand.parse_words) or {}).get((cand.word, cand.reading))
            if hit is not None:
                wid, ridx = hit
        if wid is None or ridx is None or wid <= 0 or ridx < 0:
            continue
        key = (int(wid), int(ridx))
        if key not in seen:
            seen.add(key)
            keys.append(key)
    return keys


@dataclass
class NewCardCandidate:
    card_id: int
    note_id: int
    word: str
    reading: str
    parse_words: bool
    word_id: int | None = None
    reading_index: int | None = None


@dataclass
class DeckNewScan:
    deck_id: int
    deck_name: str
    total_new_cards: int = 0
    candidates: list[NewCardCandidate] = field(default_factory=list)
    unresolved_by_parse: dict[bool, list[tuple[str, str]]] = field(default_factory=dict)
    include_subdecks: bool = True


@dataclass
class SuspendMatch:
    card_id: int
    note_id: int
    word: str
    reading: str
    word_id: int
    reading_index: int
    category: str


@dataclass
class SuspendPlan:
    deck_id: int
    deck_name: str
    total_new_cards: int
    japanese_new_cards: int
    unresolved_cards: int
    matches: list[SuspendMatch] = field(default_factory=list)
    counts_by_category: dict[str, int] = field(default_factory=dict)
    include_subdecks: bool = True


@dataclass
class SuspendApplyResult:
    batch_id: int
    suspended_count: int
    skipped_count: int
    tag_added: str
    suspended_card_ids: list[int] = field(default_factory=list)


@dataclass
class RevertResult:
    unsuspended_count: int
    skipped_count: int
    deck_name: str
    tags_removed: int = 0
    restored_card_ids: list[int] = field(default_factory=list)


class WordLookup:
    """Per-scan field mappings, embedded IDs and cached Jiten matches for Deck Tools."""

    def __init__(
        self,
        col: Any,
        settings: Settings,
        store: SnapshotStore | None,
        now: float,
        note_word_ids: dict[int, tuple[int, int]] | None = None,
        deck_field_maps: dict[tuple[int, int], dict[str, str]] | None = None,
    ):
        self.col = col
        self.settings = settings
        self._note_word_ids: dict[int, tuple[int, int]] = dict(note_word_ids) if note_word_ids else {}
        self._deck_field_maps: dict[tuple[int, int], dict[str, str]] = dict(deck_field_maps) if deck_field_maps else {}
        self._fields: dict[int, list[str]] = {}
        self._children: dict[int, set[int]] = {}
        self._missing: dict[bool, set[tuple[str, str]]] = {False: set(), True: set()}
        self._cached = {
            parse: store.get_resolved(settings.base_url, parse, now, RESOLVED_MATCH_TTL, RESOLVED_MISS_TTL)
            if store is not None else {}
            for parse in (False, True)
        }

    def extract(
        self,
        did: int,
        mid: int,
        raw_flds: str,
        *,
        note_id: int = 0,
    ) -> tuple[str, str, bool, tuple[int, int] | None]:
        if mid not in self._fields:
            model = self.col.models.get(mid)
            self._fields[mid] = self.col.models.field_names(model) if model else []
        fields = str(raw_flds or "").split("\x1f")
        _, mapping = find_sync_mapping(self.col, did, mid, self.settings, deck_children_cache=self._children)
        if mapping is None and self._deck_field_maps:
            mapping = note_type_mapping_from_field_map(mid, self._deck_field_maps.get((int(did), int(mid))))
        word, reading, parse = extract_word_and_reading(self._fields[mid], fields, mapping=mapping)
        hit = extract_jiten_word_id(fields)
        if hit is None and note_id > 0:
            hit = self._note_word_ids.get(note_id)
        if hit is None and word:
            pair = (word, reading)
            if pair in self._cached[parse]:
                hit = self._cached[parse][pair]  # A cached miss also suppresses a new request.
            else:
                self._missing[parse].add(pair)
        return word, reading, parse, hit

    def unresolved(self) -> dict[bool, list[tuple[str, str]]]:
        return {p: sorted(pairs) for p, pairs in self._missing.items() if pairs}


def collect_new_deck_cards(
    col: Any,
    deck_id: int,
    settings: Settings,
    store: SnapshotStore,
    *,
    include_subdecks: bool = True,
    now: float | None = None,
    note_word_ids: dict[int, tuple[int, int]] | None = None,
    deck_field_maps: dict[tuple[int, int], dict[str, str]] | None = None,
) -> DeckNewScan:
    """Scans all unreviewed new cards (queue == 0, type == 0) in a deck."""
    ts = time.time() if now is None else now
    deck_obj = col.decks.get(int(deck_id), default=False) if col is not None else False
    deck_name = str(deck_obj.get("name") or "") if isinstance(deck_obj, dict) else ""
    deck_ids = sorted(safe_deck_and_child_ids(col, deck_id)) if include_subdecks else [int(deck_id)]
    if not deck_ids:
        return DeckNewScan(deck_id=int(deck_id), deck_name=deck_name)

    placeholders = ",".join("?" for _ in deck_ids)
    rows = col.db.all(
        f"select c.id, c.nid, c.did, n.mid, n.flds from cards c join notes n on n.id = c.nid"
        f" where c.did in ({placeholders}) and c.queue = 0 and c.type = 0"
        f" order by c.due asc, c.id asc",
        *deck_ids,
    )

    lookup = WordLookup(
        col,
        settings,
        store,
        ts,
        note_word_ids=note_word_ids,
        deck_field_maps=deck_field_maps,
    )
    candidates: list[NewCardCandidate] = []
    for cid, nid, did, mid, raw_flds in rows:
        word, reading, parse_words, hit = lookup.extract(int(did), int(mid), raw_flds, note_id=int(nid))
        if not word and hit is None:
            continue
        candidates.append(NewCardCandidate(
            card_id=int(cid),
            note_id=int(nid),
            word=word or f"#{hit[0]}",
            reading=reading,
            parse_words=parse_words,
            word_id=hit[0] if hit else None,
            reading_index=hit[1] if hit else None,
        ))

    return DeckNewScan(
        deck_id=int(deck_id),
        deck_name=deck_name,
        total_new_cards=len(rows),
        candidates=candidates,
        unresolved_by_parse=lookup.unresolved(),
        include_subdecks=include_subdecks,
    )


def match_known_cards(
    scan: DeckNewScan,
    newly_resolved: dict[bool, dict[tuple[str, str], tuple[int, int] | None]],
    known_index: dict[tuple[int, int], str],
) -> SuspendPlan:
    """Computes which New cards in `scan` match a known Jiten word."""
    matches: list[SuspendMatch] = []
    counts: dict[str, int] = {}
    unresolved_cards = 0

    for cand in scan.candidates:
        wid = cand.word_id
        ridx = cand.reading_index
        if wid is None or ridx is None:
            hit = (newly_resolved.get(cand.parse_words) or {}).get((cand.word, cand.reading))
            if hit is not None:
                wid, ridx = hit
        if wid is None or ridx is None:
            unresolved_cards += 1
            continue
        cat = known_index.get((wid, ridx))
        if not cat:
            continue
        matches.append(
            SuspendMatch(
                card_id=cand.card_id,
                note_id=cand.note_id,
                word=cand.word,
                reading=cand.reading,
                word_id=wid,
                reading_index=ridx,
                category=cat,
            )
        )
        counts[cat] = counts.get(cat, 0) + 1

    return SuspendPlan(
        deck_id=scan.deck_id,
        deck_name=scan.deck_name,
        total_new_cards=scan.total_new_cards,
        japanese_new_cards=len(scan.candidates),
        unresolved_cards=unresolved_cards,
        matches=matches,
        counts_by_category=counts,
        include_subdecks=scan.include_subdecks,
    )


def apply_suspend_plan(
    col: Any,
    store: SnapshotStore,
    profile: str,
    plan: SuspendPlan,
    *,
    add_tag: bool = True,
    now: float | None = None,
) -> SuspendApplyResult:
    """Suspends matched New cards in a single Anki Undo step and saves a revert batch."""
    if not plan.matches:
        return SuspendApplyResult(batch_id=0, suspended_count=0, skipped_count=0, tag_added="")

    wanted_cids = [m.card_id for m in plan.matches]
    allowed_dids: set[int] | None = None
    if plan.deck_id > 0:
        allowed_dids = (
            set(safe_deck_and_child_ids(col, plan.deck_id))
            if plan.include_subdecks
            else {int(plan.deck_id)}
        )
    still_new_rows: list[tuple[Any, Any]] = []
    for chunk in iter_chunks(wanted_cids):
        placeholders = ",".join("?" for _ in chunk)
        for cid_raw, nid_raw, did_raw in col.db.all(
            f"select id, nid, did from cards where id in ({placeholders}) and queue = 0 and type = 0",
            *chunk,
        ):
            if allowed_dids is not None and int(did_raw) not in allowed_dids:
                continue
            still_new_rows.append((cid_raw, nid_raw))
    live_cids = [int(r[0]) for r in still_new_rows]
    live_nids = sorted({int(r[1]) for r in still_new_rows})
    skipped = len(wanted_cids) - len(live_cids)
    if not live_cids:
        return SuspendApplyResult(batch_id=0, suspended_count=0, skipped_count=skipped, tag_added="")

    undo_pos = col.add_custom_undo_entry(SUSPEND_KNOWN_UNDO_LABEL) if hasattr(col, "add_custom_undo_entry") else None
    tag_used = SUSPEND_TAG if add_tag else ""
    try:
        if hasattr(col.sched, "suspend_cards"):
            col.sched.suspend_cards(live_cids)
        else:
            col.sched.suspendCards(live_cids)

        if add_tag and live_nids:
            if hasattr(col.tags, "bulk_add"):
                col.tags.bulk_add(live_nids, SUSPEND_TAG)
            else:
                for nid in live_nids:
                    note = col.get_note(nid)
                    note.add_tag(SUSPEND_TAG)
                    col.update_note(note)
    finally:
        if undo_pos is not None and hasattr(col, "merge_undo_entries"):
            col.merge_undo_entries(undo_pos)

    ts = time.time() if now is None else now
    batch_id = store.add_suspend_batch(
        profile=profile,
        created_at=ts,
        deck_id=plan.deck_id,
        deck_name=plan.deck_name,
        tag_added=tag_used,
        card_ids=live_cids,
    )
    return SuspendApplyResult(
        batch_id=batch_id,
        suspended_count=len(live_cids),
        skipped_count=skipped,
        tag_added=tag_used,
        suspended_card_ids=list(live_cids),
    )


def revert_suspend_batch(
    col: Any,
    store: SnapshotStore,
    profile: str,
    batch_id: int,
) -> RevertResult:
    """Unsuspends only the still-suspended unreviewed cards from a saved batch (single Undo step)."""
    batch = store.get_suspend_batch(profile, batch_id)
    if batch is None:
        return RevertResult(unsuspended_count=0, skipped_count=0, deck_name="")

    cids = batch["card_ids"]
    deck_name = batch["deck_name"]
    tag_added = batch["tag_added"]
    if not cids:
        store.delete_suspend_batch(profile, batch_id)
        return RevertResult(unsuspended_count=0, skipped_count=0, deck_name=deck_name)

    rows: list[tuple[Any, Any, Any, Any]] = []
    for chunk in iter_chunks(cids):
        placeholders = ",".join("?" for _ in chunk)
        rows.extend(
            col.db.all(
                f"select id, nid, queue, type from cards where id in ({placeholders})",
                *chunk,
            )
        )
    live_cids = [int(r[0]) for r in rows if int(r[2]) == -1 and int(r[3]) == 0]
    all_nids = sorted({int(r[1]) for r in rows})
    skipped = len(cids) - len(live_cids)
    tags_removed = 0

    if live_cids or (tag_added and all_nids):
        undo_pos = (
            col.add_custom_undo_entry(REVERT_SUSPEND_UNDO_LABEL)
            if hasattr(col, "add_custom_undo_entry")
            else None
        )
        try:
            if live_cids:
                if hasattr(col.sched, "unsuspend_cards"):
                    col.sched.unsuspend_cards(live_cids)
                else:
                    col.sched.unsuspendCards(live_cids)

            if tag_added and all_nids:
                # Only keep the Jiten suspend tag on notes that still have a suspended card
                # tracked by Jiten (never because of manually suspended siblings).
                reverted_set = {int(c) for c in cids if int(c) > 0}
                other_tracked_cids = sorted(store.list_tracked_suspended_cards(profile) - reverted_set)
                still_jiten_susp: set[int] = set()
                for chunk in iter_chunks(other_tracked_cids):
                    cid_placeholders = ",".join("?" for _ in chunk)
                    still_jiten_susp.update(
                        int(r[0])
                        for r in col.db.all(
                            f"select distinct nid from cards where id in ({cid_placeholders}) and queue = -1 and type = 0",
                            *chunk,
                        )
                    )
                clean_nids = [nid for nid in all_nids if nid not in still_jiten_susp]
                if clean_nids:
                    tags_removed = len(clean_nids)
                    if hasattr(col.tags, "bulk_remove"):
                        col.tags.bulk_remove(clean_nids, tag_added)
                    else:
                        for nid in clean_nids:
                            note = col.get_note(nid)
                            note.remove_tag(tag_added)
                            col.update_note(note)
        finally:
            if undo_pos is not None and hasattr(col, "merge_undo_entries"):
                col.merge_undo_entries(undo_pos)

    store.delete_suspend_batch(profile, batch_id)
    store.remove_tracked_suspended_cards(profile, cids)
    return RevertResult(
        unsuspended_count=len(live_cids),
        skipped_count=skipped,
        deck_name=deck_name,
        tags_removed=tags_removed,
        restored_card_ids=list(live_cids),
    )


def _collect_unsuspend_all_targets(
    col: Any,
    store: SnapshotStore,
    profile: str,
) -> tuple[list[int], list[int], int]:
    """Returns (confirmed_card_ids, nids_safe_to_untag, untracked_suspended_card_count).

    Only exact cards recorded as suspended by Jiten are selected for unsuspension so manually
    suspended sibling cards are never touched, even when local history is missing or >20 batches old.
    """
    if col is None:
        return [], [], 0
    try:
        tagged_nids = sorted({int(x) for x in col.find_notes(f'tag:"{SUSPEND_TAG}"')})
    except Exception:
        tagged_nids = []
    if not tagged_nids:
        return [], [], 0

    tagged_nid_set = set(tagged_nids)
    tracked_cids = store.list_tracked_suspended_cards(profile)
    confirmed_cids: list[int] = []
    confirmed_nids: set[int] = set()
    for chunk in iter_chunks(sorted(tracked_cids)):
        placeholders = ",".join("?" for _ in chunk)
        for cid_raw, nid_raw in col.db.all(
            f"select id, nid from cards where id in ({placeholders}) and queue = -1 and type = 0",
            *chunk,
        ):
            nid_i = int(nid_raw)
            if nid_i in tagged_nid_set:
                confirmed_cids.append(int(cid_raw))
                confirmed_nids.add(nid_i)

    confirmed_set = set(confirmed_cids)
    untracked_susp_by_nid: dict[int, int] = {}
    for chunk in iter_chunks(tagged_nids):
        placeholders = ",".join("?" for _ in chunk)
        for cid_raw, nid_raw in col.db.all(
            f"select id, nid from cards where nid in ({placeholders}) and queue = -1 and type = 0",
            *chunk,
        ):
            cid_i = int(cid_raw)
            nid_i = int(nid_raw)
            if cid_i not in confirmed_set:
                untracked_susp_by_nid[nid_i] = untracked_susp_by_nid.get(nid_i, 0) + 1

    # Notes where we have a confirmed Jiten card (or no suspended new cards left) are safe to untag.
    # Notes that only have untracked suspended new cards keep the tag so the user can review them.
    clean_tag_nids: list[int] = []
    untracked_cards = 0
    for nid in tagged_nids:
        if nid in confirmed_nids or nid not in untracked_susp_by_nid:
            clean_tag_nids.append(nid)
        else:
            untracked_cards += untracked_susp_by_nid[nid]
    return confirmed_cids, clean_tag_nids, untracked_cards


def count_unsuspend_all_status(
    col: Any,
    store: SnapshotStore,
    profile: str,
) -> tuple[int, int, int]:
    """Returns (confirmed_suspended_cards, safe_to_untag_notes, untracked_tagged_cards)."""
    confirmed_cids, clean_tag_nids, untracked_cards = _collect_unsuspend_all_targets(col, store, profile)
    return len(confirmed_cids), len(clean_tag_nids), untracked_cards


def count_tagged_suspended(
    col: Any,
    store: SnapshotStore | None = None,
    profile: str = "",
) -> tuple[int, int]:
    """Returns (suspended_new_cards, notes_to_untag) eligible for Unsuspend all."""
    if col is None:
        return 0, 0
    if store is not None and profile:
        confirmed_cids, clean_tag_nids, _untracked = _collect_unsuspend_all_targets(col, store, profile)
        return len(confirmed_cids), len(clean_tag_nids)
    try:
        nids = [int(x) for x in col.find_notes(f'tag:"{SUSPEND_TAG}"')]
    except Exception:
        return 0, 0
    if not nids:
        return 0, 0
    susp_count = 0
    for chunk in iter_chunks(nids):
        placeholders = ",".join("?" for _ in chunk)
        susp_count += int(
            col.db.scalar(
                f"select count(*) from cards where nid in ({placeholders}) and queue = -1 and type = 0",
                *chunk,
            )
            or 0
        )
    return susp_count, len(nids)


def unsuspend_all_tagged(col: Any, store: SnapshotStore, profile: str) -> RevertResult:
    """Unsuspends confirmed Jiten-suspended new cards and removes safe jiten::suspended tags."""
    if col is None:
        return RevertResult(unsuspended_count=0, skipped_count=0, deck_name="", tags_removed=0)

    live_cids, clean_tag_nids, untracked_cards = _collect_unsuspend_all_targets(col, store, profile)
    if live_cids or clean_tag_nids:
        undo_pos = (
            col.add_custom_undo_entry(UNSUSPEND_ALL_UNDO_LABEL)
            if hasattr(col, "add_custom_undo_entry")
            else None
        )
        try:
            if live_cids:
                if hasattr(col.sched, "unsuspend_cards"):
                    col.sched.unsuspend_cards(live_cids)
                else:
                    col.sched.unsuspendCards(live_cids)

            if clean_tag_nids:
                if hasattr(col.tags, "bulk_remove"):
                    col.tags.bulk_remove(clean_tag_nids, SUSPEND_TAG)
                else:
                    for nid in clean_tag_nids:
                        note = col.get_note(nid)
                        note.remove_tag(SUSPEND_TAG)
                        col.update_note(note)
        finally:
            if undo_pos is not None and hasattr(col, "merge_undo_entries"):
                col.merge_undo_entries(undo_pos)

    # Cards whose tag was removed by hand stay suspended, so keep their batches undoable.
    for b in store.list_suspend_batches(profile, limit=200):
        still_suspended: list[int] = []
        for chunk in iter_chunks(b["card_ids"]):
            placeholders = ",".join("?" for _ in chunk)
            still_suspended.extend(
                int(cid)
                for cid in col.db.list(
                    f"select id from cards where id in ({placeholders}) and queue = -1 and type = 0",
                    *chunk,
                )
            )
        store.set_suspend_batch_cards(profile, int(b["batch_id"]), still_suspended)
    store.clear_tracked_suspended_cards(profile)

    return RevertResult(
        unsuspended_count=len(live_cids),
        skipped_count=untracked_cards,
        deck_name="all decks",
        tags_removed=len(clean_tag_nids),
        restored_card_ids=list(live_cids),
    )


def connected_jiten_deck_ids(
    col: Any,
    settings: Settings,
    imported_store: Any,
    profile: str,
    *,
    links: Iterable[Any] | None = None,
) -> set[int]:
    """Returns all Anki deck IDs (including subdecks) connected to Jiten via Importer or Sync."""
    if col is None:
        return set()
    dids: set[int] = set()
    resolved_links = links
    if resolved_links is None and imported_store is not None:
        resolved_links = imported_store.live_links(profile, col)
    if resolved_links is not None:
        for link in resolved_links:
            dids.update(safe_deck_and_child_ids(col, int(link.anki_deck_id)))
    if settings.sync_enabled:
        for deck in settings.decks:
            dids.update(safe_deck_and_child_ids(col, int(deck.deck_id)))
    return dids


def allowed_cross_notetype_ords(col: Any, settings: Settings) -> dict[tuple[int, int], set[int]]:
    """Returns {(deck_id, mid): {template_ord}} configured in Jiten Sync for cross-notetype matching."""
    out: dict[tuple[int, int], set[int]] = {}
    if col is None or not settings.sync_enabled:
        return out
    for deck in settings.decks:
        child_dids = safe_deck_and_child_ids(col, int(deck.deck_id))
        for mid, mapping in deck.note_types.items():
            for did in child_dids:
                out.setdefault((int(did), int(mid)), set()).add(int(mapping.template_ord))
    return out


def _extract_strict_identity_detail(
    field_names: list[str],
    field_values: list[str],
    *,
    mapping: Any = None,
    stored_word_id: tuple[int, int] | None = None,
) -> tuple[tuple[int, int] | None, str, tuple[str, str] | None]:
    """Returns (jiten_id, word, strict_text_key) for safe duplicate matching."""
    jiten_id = extract_jiten_word_id(field_values)
    if jiten_id is None and stored_word_id is not None:
        jiten_id = stored_word_id
    word, reading, _parse = extract_word_and_reading(field_names, field_values, mapping=mapping)
    if (
        word
        and not reading
        and mapping is not None
        and getattr(mapping, "word_field", "") in field_names
    ):
        w_idx = field_names.index(mapping.word_field)
        raw_word = field_values[w_idx] if w_idx < len(field_values) else ""
        if "[" in raw_word or "<rt" in raw_word.lower():
            reading = furigana_to_reading(raw_word)
    strict_text: tuple[str, str] | None = None
    if word:
        norm_reading = kata_to_hira(reading.strip()) if reading else ""
        if norm_reading and _HAS_HIRAGANA_RE.search(norm_reading):
            strict_text = (word, norm_reading)
        elif _KANA_ONLY_RE.match(word) and _HAS_HIRAGANA_RE.search(kata_to_hira(word)):
            strict_text = (word, kata_to_hira(word))
    return jiten_id, word, strict_text


def extract_strict_duplicate_identity(
    field_names: list[str],
    field_values: list[str],
    *,
    mapping: Any = None,
    stored_word_id: tuple[int, int] | None = None,
) -> tuple[tuple[int, int] | None, tuple[str, str] | None]:
    """Returns (jiten_id, strict_text_key) for safe automatic duplicate suspension.

    Kanji expressions without a confirmed kana reading return strict_text_key=None so
    ambiguous homographs are never suspended automatically.
    """
    jiten_id, _word, strict_text = _extract_strict_identity_detail(
        field_names,
        field_values,
        mapping=mapping,
        stored_word_id=stored_word_id,
    )
    return jiten_id, strict_text


def strict_identities_match(
    src_id: tuple[int, int] | None,
    src_text: tuple[str, str] | None,
    cand_id: tuple[int, int] | None,
    cand_text: tuple[str, str] | None,
    *,
    src_word: str = "",
    cand_word: str = "",
    allow_text_fallback: bool = True,
) -> bool:
    if src_id is not None and cand_id is not None:
        if src_id != cand_id:
            return False
        if src_word and cand_word and src_word != cand_word:
            return False
        if src_text is not None and cand_text is not None and src_text != cand_text:
            return False
        return True
    if not allow_text_fallback:
        return False
    return src_text is not None and cand_text is not None and src_text == cand_text


@dataclass
class DuplicateNewCardIndex:
    deck_ids: frozenset[int] = field(default_factory=frozenset)
    by_jiten_id: dict[tuple[int, int], list[int]] = field(default_factory=dict)
    by_text_key: dict[tuple[str, str], list[int]] = field(default_factory=dict)
    text_key_ids: dict[tuple[str, str], frozenset[tuple[int, int]]] = field(default_factory=dict)
    note_word_ids: dict[int, tuple[int, int]] = field(default_factory=dict)
    deck_field_maps: dict[tuple[int, int], dict[str, str]] = field(default_factory=dict)

    def lookup(
        self,
        jiten_id: tuple[int, int] | None,
        strict_text: tuple[str, str] | None,
    ) -> list[int]:
        found: list[int] = []
        seen: set[int] = set()
        if jiten_id is not None:
            for cid in self.by_jiten_id.get(jiten_id, ()):
                if cid not in seen:
                    seen.add(cid)
                    found.append(cid)
        if strict_text is not None:
            for cid in self.by_text_key.get(strict_text, ()):
                if cid not in seen:
                    seen.add(cid)
                    found.append(cid)
        return found


def _mapping_for_note(
    col: Any,
    did: int,
    mid: int,
    settings: Settings,
    deck_field_maps: dict[tuple[int, int], dict[str, str]] | None,
    children_cache: dict[int, set[int]],
) -> Any:
    mapping = None
    if settings.sync_enabled:
        _, mapping = find_sync_mapping(col, did, mid, settings, deck_children_cache=children_cache)
    if mapping is None and deck_field_maps:
        mapping = note_type_mapping_from_field_map(mid, deck_field_maps.get((int(did), int(mid))))
    return mapping


def build_duplicate_new_card_index(
    col: Any,
    deck_ids: set[int],
    settings: Settings,
    *,
    note_word_ids: dict[int, tuple[int, int]] | None = None,
    deck_field_maps: dict[tuple[int, int], dict[str, str]] | None = None,
) -> DuplicateNewCardIndex:
    """Indexes untouched new cards across Jiten-connected decks for fast review-time lookup."""
    if col is None or not deck_ids:
        return DuplicateNewCardIndex()
    sorted_dids = sorted(int(d) for d in deck_ids if int(d) > 0)
    if not sorted_dids:
        return DuplicateNewCardIndex()

    stored_ids = note_word_ids or {}
    field_cache: dict[int, list[str]] = {}
    children_cache: dict[int, set[int]] = {}
    by_jiten_id: dict[tuple[int, int], list[int]] = {}
    by_text_key: dict[tuple[str, str], list[int]] = {}
    text_key_ids: dict[tuple[str, str], set[tuple[int, int]]] = {}

    for chunk in iter_chunks(sorted_dids):
        placeholders = ",".join("?" for _ in chunk)
        rows = col.db.all(
            f"select c.id, c.nid, c.did, n.mid, n.flds from cards c join notes n on n.id = c.nid"
            f" where c.did in ({placeholders}) {_UNTOUCHED_NEW_CARD_SQL}",
            *chunk,
        )
        for cid_raw, nid_raw, did_raw, mid_raw, raw_flds in rows:
            cid = int(cid_raw)
            nid = int(nid_raw)
            did = int(did_raw)
            mid = int(mid_raw)
            if mid not in field_cache:
                model = col.models.get(mid)
                field_cache[mid] = col.models.field_names(model) if model else []
            fnames = field_cache[mid]
            if not fnames:
                continue
            mapping = _mapping_for_note(col, did, mid, settings, deck_field_maps, children_cache)
            fvals = str(raw_flds or "").split("\x1f")
            jiten_id, _word, strict_text = _extract_strict_identity_detail(
                fnames,
                fvals,
                mapping=mapping,
                stored_word_id=stored_ids.get(nid),
            )
            if jiten_id is not None:
                by_jiten_id.setdefault(jiten_id, []).append(cid)
            if strict_text is not None:
                by_text_key.setdefault(strict_text, []).append(cid)
                if jiten_id is not None:
                    text_key_ids.setdefault(strict_text, set()).add(jiten_id)

    return DuplicateNewCardIndex(
        deck_ids=frozenset(sorted_dids),
        by_jiten_id=by_jiten_id,
        by_text_key=by_text_key,
        text_key_ids={k: frozenset(ids) for k, ids in text_key_ids.items()},
        note_word_ids=dict(stored_ids),
        deck_field_maps=dict(deck_field_maps or {}),
    )


def max_revlog_id(col: Any) -> int:
    if col is None:
        return 0
    try:
        return int(col.db.scalar("select coalesce(max(id), 0) from revlog") or 0)
    except Exception:
        return 0


class _SourceCardIdentity(NamedTuple):
    nid: int
    did: int
    ord_val: int
    mid: int
    jiten_id: tuple[int, int] | None
    word: str
    strict_text: tuple[str, str] | None


def _extract_source_card_identity(
    col: Any,
    card: Any,
    *,
    settings: Settings,
    connected_dids: set[int],
    note_word_ids: dict[int, tuple[int, int]] | None,
    deck_field_maps: dict[tuple[int, int], dict[str, str]] | None,
    field_cache: dict[int, list[str]],
    children_cache: dict[int, set[int]],
) -> _SourceCardIdentity | None:
    if col is None or card is None or not connected_dids or is_cram_filtered_card(col, card):
        return None
    src_did = int(getattr(card, "odid", 0) or getattr(card, "did", 0) or 0)
    if src_did not in connected_dids:
        return None
    src_nid = int(getattr(card, "nid", 0) or 0)
    src_ord = int(getattr(card, "ord", 0) or 0)
    if src_nid <= 0:
        return None

    try:
        src_note = card.note() if hasattr(card, "note") else col.get_note(src_nid)
    except Exception:
        return None
    src_mid = int(getattr(src_note, "mid", 0) or 0)
    if src_mid not in field_cache:
        src_model = col.models.get(src_mid)
        field_cache[src_mid] = col.models.field_names(src_model) if src_model else []
    src_fnames = field_cache[src_mid]
    if not src_fnames:
        return None
    src_fvals = list(getattr(src_note, "fields", []) or [])
    stored_ids = note_word_ids or {}
    src_mapping = _mapping_for_note(col, src_did, src_mid, settings, deck_field_maps, children_cache)
    src_id, src_word, src_text = _extract_strict_identity_detail(
        src_fnames,
        src_fvals,
        mapping=src_mapping,
        stored_word_id=stored_ids.get(src_nid),
    )
    if src_id is None and src_text is None:
        return None
    return _SourceCardIdentity(
        nid=src_nid,
        did=src_did,
        ord_val=src_ord,
        mid=src_mid,
        jiten_id=src_id,
        word=src_word,
        strict_text=src_text,
    )


def _collect_duplicate_matches_for_identity(
    col: Any,
    src_identity: _SourceCardIdentity,
    *,
    settings: Settings,
    index: DuplicateNewCardIndex,
    connected_dids: set[int],
    note_word_ids: dict[int, tuple[int, int]] | None = None,
    deck_field_maps: dict[tuple[int, int], dict[str, str]] | None = None,
    cross_notetype: bool = False,
    allowed_cross_ords: dict[tuple[int, int], set[int]] | None = None,
    field_cache: dict[int, list[str]],
    children_cache: dict[int, set[int]],
    extra_text_key_ids: dict[tuple[str, str], set[tuple[int, int]]] | None = None,
    get_skip_cids: Callable[[], set[int]] | None = None,
) -> tuple[list[int], set[int]]:
    src_nid, src_did, src_ord, src_mid, src_id, src_word, src_text = src_identity
    known_ids = set(index.text_key_ids.get(src_text, ())) if src_text is not None else set()
    if extra_text_key_ids is not None and src_text is not None:
        known_ids.update(extra_text_key_ids.get(src_text, ()))
    if src_id is not None:
        known_ids.add(src_id)
    allow_text_fallback = src_text is not None and len(known_ids) <= 1
    candidate_cids = index.lookup(src_id, src_text if allow_text_fallback else None)
    if not candidate_cids:
        return [], set()

    stored_ids = note_word_ids or {}
    cross_ords = allowed_cross_ords or {}
    matched: list[tuple[int, int, tuple[int, int] | None]] = []
    for chunk in iter_chunks(candidate_cids):
        placeholders = ",".join("?" for _ in chunk)
        rows = col.db.all(
            f"select c.id, c.nid, c.did, c.ord, n.mid, n.flds from cards c join notes n on n.id = c.nid"
            f" where c.id in ({placeholders}) {_UNTOUCHED_NEW_CARD_SQL}",
            *chunk,
        )
        for cid_raw, nid_raw, did_raw, ord_raw, mid_raw, raw_flds in rows:
            cid = int(cid_raw)
            nid = int(nid_raw)
            did = int(did_raw)
            ord_val = int(ord_raw)
            mid = int(mid_raw)
            if nid == src_nid or did == src_did or did not in connected_dids:
                continue
            if mid == src_mid:
                if ord_val != src_ord:
                    continue
            else:
                if not cross_notetype:
                    continue
                allowed_ords = cross_ords.get((did, mid), {0})
                if ord_val not in allowed_ords:
                    continue
            if mid not in field_cache:
                model = col.models.get(mid)
                field_cache[mid] = col.models.field_names(model) if model else []
            fnames = field_cache[mid]
            if not fnames:
                continue
            cand_mapping = _mapping_for_note(col, did, mid, settings, deck_field_maps, children_cache)
            fvals = str(raw_flds or "").split("\x1f")
            cand_id, cand_word, cand_text = _extract_strict_identity_detail(
                fnames,
                fvals,
                mapping=cand_mapping,
                stored_word_id=stored_ids.get(nid),
            )
            if strict_identities_match(
                src_id,
                src_text,
                cand_id,
                cand_text,
                src_word=src_word,
                cand_word=cand_word,
                allow_text_fallback=allow_text_fallback,
            ):
                matched.append((cid, nid, cand_id))

    if src_id is None:
        live_ids = {cand_id for _cid, _nid, cand_id in matched if cand_id is not None}
        if len(live_ids) > 1:
            return [], set()

    if matched and get_skip_cids is not None:
        skip_cids = get_skip_cids()
        if skip_cids:
            matched = [item for item in matched if item[0] not in skip_cids]

    return [cid for cid, _nid, _cand_id in matched], {nid for _cid, nid, _cand_id in matched}


def _apply_suspend_and_tag(col: Any, valid_cids: list[int], valid_nids: set[int]) -> None:
    if hasattr(col.sched, "suspend_cards"):
        col.sched.suspend_cards(valid_cids)
    else:
        col.sched.suspendCards(valid_cids)
    sorted_nids = sorted(valid_nids)
    if sorted_nids:
        if hasattr(col.tags, "bulk_add"):
            col.tags.bulk_add(sorted_nids, SUSPEND_TAG)
        else:
            for nid in sorted_nids:
                note = col.get_note(nid)
                note.add_tag(SUSPEND_TAG)
                col.update_note(note)


def suspend_duplicate_new_cards_for_review(
    col: Any,
    store: SnapshotStore,
    profile: str,
    card: Any,
    *,
    settings: Settings,
    index: DuplicateNewCardIndex,
    connected_dids: set[int],
    note_word_ids: dict[int, tuple[int, int]] | None = None,
    deck_field_maps: dict[tuple[int, int], dict[str, str]] | None = None,
    cross_notetype: bool = False,
    allowed_cross_ords: dict[tuple[int, int], set[int]] | None = None,
) -> list[int]:
    """Suspends untouched duplicate new cards in other Jiten decks and merges into the review undo step."""
    field_cache: dict[int, list[str]] = {}
    children_cache: dict[int, set[int]] = {}
    src_identity = _extract_source_card_identity(
        col,
        card,
        settings=settings,
        connected_dids=connected_dids,
        note_word_ids=note_word_ids,
        deck_field_maps=deck_field_maps,
        field_cache=field_cache,
        children_cache=children_cache,
    )
    if src_identity is None:
        return []
    valid_cids, valid_nids = _collect_duplicate_matches_for_identity(
        col,
        src_identity,
        settings=settings,
        index=index,
        connected_dids=connected_dids,
        note_word_ids=note_word_ids,
        deck_field_maps=deck_field_maps,
        cross_notetype=cross_notetype,
        allowed_cross_ords=allowed_cross_ords,
        field_cache=field_cache,
        children_cache=children_cache,
        get_skip_cids=lambda: store.list_tracked_suspended_cards(profile),
    )
    if not valid_cids:
        return []

    prev_step = int(col.undo_status().last_step) if hasattr(col, "undo_status") else None
    try:
        _apply_suspend_and_tag(col, valid_cids, valid_nids)
    finally:
        if prev_step is not None and prev_step > 0 and hasattr(col, "merge_undo_entries"):
            col.merge_undo_entries(prev_step)

    store.add_tracked_suspended_cards(profile, valid_cids)
    return valid_cids


def suspend_duplicate_new_cards_for_sync(
    col: Any,
    store: SnapshotStore,
    profile: str,
    reviewed_cids: list[int],
    *,
    settings: Settings,
    index: DuplicateNewCardIndex,
    connected_dids: set[int],
    note_word_ids: dict[int, tuple[int, int]] | None = None,
    deck_field_maps: dict[tuple[int, int], dict[str, str]] | None = None,
    cross_notetype: bool = False,
    allowed_cross_ords: dict[tuple[int, int], set[int]] | None = None,
) -> list[int]:
    """Suspends untouched duplicate new cards for newly synced remote reviews in one undo entry."""
    if col is None or not reviewed_cids or not connected_dids:
        return []
    field_cache: dict[int, list[str]] = {}
    children_cache: dict[int, set[int]] = {}
    batch_identities: list[_SourceCardIdentity] = []
    batch_text_key_ids: dict[tuple[str, str], set[tuple[int, int]]] = {}

    for raw_cid in reviewed_cids:
        cid = int(raw_cid or 0)
        if cid <= 0:
            continue
        try:
            card = col.get_card(cid)
        except Exception:
            continue
        if int(getattr(card, "reps", 0) or 0) <= 0 or int(getattr(card, "type", 0) or 0) == 0:
            continue
        ident = _extract_source_card_identity(
            col,
            card,
            settings=settings,
            connected_dids=connected_dids,
            note_word_ids=note_word_ids,
            deck_field_maps=deck_field_maps,
            field_cache=field_cache,
            children_cache=children_cache,
        )
        if ident is None:
            continue
        batch_identities.append(ident)
        if ident.strict_text is not None and ident.jiten_id is not None:
            batch_text_key_ids.setdefault(ident.strict_text, set()).add(ident.jiten_id)

    tracked_cache: list[set[int] | None] = [None]

    def _get_skip_cids() -> set[int]:
        if tracked_cache[0] is None:
            tracked_cache[0] = store.list_tracked_suspended_cards(profile)
        return tracked_cache[0]

    seen_cids: set[int] = set()
    valid_cids: list[int] = []
    valid_nids: set[int] = set()
    for ident in batch_identities:
        matched_cids, matched_nids = _collect_duplicate_matches_for_identity(
            col,
            ident,
            settings=settings,
            index=index,
            connected_dids=connected_dids,
            note_word_ids=note_word_ids,
            deck_field_maps=deck_field_maps,
            cross_notetype=cross_notetype,
            allowed_cross_ords=allowed_cross_ords,
            field_cache=field_cache,
            children_cache=children_cache,
            extra_text_key_ids=batch_text_key_ids,
            get_skip_cids=_get_skip_cids,
        )
        for m_cid in matched_cids:
            if m_cid not in seen_cids:
                seen_cids.add(m_cid)
                valid_cids.append(m_cid)
        valid_nids.update(matched_nids)

    if not valid_cids:
        return []

    pos = col.add_custom_undo_entry(AUTO_SUSPEND_SYNC_UNDO_LABEL) if hasattr(col, "add_custom_undo_entry") else None
    try:
        _apply_suspend_and_tag(col, valid_cids, valid_nids)
    finally:
        if pos is not None and hasattr(col, "merge_undo_entries"):
            col.merge_undo_entries(pos)

    store.add_tracked_suspended_cards(profile, valid_cids)
    return valid_cids
