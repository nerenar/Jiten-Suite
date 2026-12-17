"""Scan, match, suspend, and revert logic for already-known Jiten words."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from ..anki_helpers import find_sync_mapping, iter_chunks, safe_deck_and_child_ids
from ..card_info.extract import extract_jiten_word_id, extract_word_and_reading
from ..settings import Settings
from ..sync.snapshot import SnapshotStore

SUSPEND_TAG = "jiten::suspended"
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


@dataclass
class RevertResult:
    unsuspended_count: int
    skipped_count: int
    deck_name: str
    tags_removed: int = 0


class WordLookup:
    """Per-scan field mappings, embedded IDs and cached Jiten matches for Deck Tools."""

    def __init__(
        self,
        col: Any,
        settings: Settings,
        store: SnapshotStore | None,
        now: float,
        note_word_ids: dict[int, tuple[int, int]] | None = None,
    ):
        self.col = col
        self.settings = settings
        self._note_word_ids: dict[int, tuple[int, int]] = dict(note_word_ids) if note_word_ids else {}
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
) -> DeckNewScan:
    """Scans all unreviewed new cards (queue == 0, type == 0) in a deck on the main thread."""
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

    lookup = WordLookup(col, settings, store, ts, note_word_ids=note_word_ids)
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

    undo_pos = col.add_custom_undo_entry("Jiten: Suspend known cards") if hasattr(col, "add_custom_undo_entry") else None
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
            col.add_custom_undo_entry("Jiten: Revert suspended cards")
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
                # tracked by another Jiten suspend batch (never because of manually suspended siblings).
                other_batch_cids = sorted({
                    int(c)
                    for b in store.list_suspend_batches(profile, limit=200)
                    if int(b["batch_id"]) != int(batch_id)
                    for c in b.get("card_ids", [])
                    if int(c) > 0
                })
                still_jiten_susp: set[int] = set()
                for chunk in iter_chunks(other_batch_cids):
                    cid_placeholders = ",".join("?" for _ in chunk)
                    still_jiten_susp.update(
                        int(r[0])
                        for r in col.db.all(
                            f"select distinct nid from cards where id in ({cid_placeholders}) and queue = -1",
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
    return RevertResult(
        unsuspended_count=len(live_cids),
        skipped_count=skipped,
        deck_name=deck_name,
        tags_removed=tags_removed,
    )


def count_tagged_suspended(col: Any) -> tuple[int, int]:
    """Returns (suspended_new_cards, tagged_notes) for notes carrying jiten::suspended."""
    if col is None:
        return 0, 0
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
    """Unsuspend new cards on tagged notes and remove the tag.

    If any saved batch still matches cards, only restore cards recorded in those batches.
    """
    if col is None:
        return RevertResult(unsuspended_count=0, skipped_count=0, deck_name="", tags_removed=0)
    try:
        nids = sorted({int(x) for x in col.find_notes(f'tag:"{SUSPEND_TAG}"')})
    except Exception:
        nids = []
    if not nids:
        for b in store.list_suspend_batches(profile, limit=50):
            store.delete_suspend_batch(profile, int(b["batch_id"]))
        return RevertResult(unsuspended_count=0, skipped_count=0, deck_name="", tags_removed=0)

    batches = store.list_suspend_batches(profile, limit=200)
    batch_cids = sorted({int(c) for b in batches for c in b.get("card_ids", []) if int(c) > 0})
    recorded_cids_by_nid: dict[int, set[int]] = {}
    for chunk in iter_chunks(batch_cids):
        placeholders = ",".join("?" for _ in chunk)
        for cid_raw, nid_raw in col.db.all(
            f"select id, nid from cards where id in ({placeholders})",
            *chunk,
        ):
            recorded_cids_by_nid.setdefault(int(nid_raw), set()).add(int(cid_raw))

    live_cids: list[int] = []
    has_batch_history = bool(recorded_cids_by_nid)
    for chunk in iter_chunks(nids):
        placeholders = ",".join("?" for _ in chunk)
        for cid_raw, nid_raw in col.db.all(
            f"select id, nid from cards where nid in ({placeholders}) and queue = -1 and type = 0",
            *chunk,
        ):
            cid_i = int(cid_raw)
            nid_i = int(nid_raw)
            recorded = recorded_cids_by_nid.get(nid_i)
            # When batch history exists, only restore exact card(s) Jiten suspended so manually suspended siblings stay untouched.
            if (recorded is not None and cid_i in recorded) or (not has_batch_history and recorded is None):
                live_cids.append(cid_i)

    undo_pos = (
        col.add_custom_undo_entry("Jiten: Unsuspend all jiten::suspended cards")
        if hasattr(col, "add_custom_undo_entry")
        else None
    )
    try:
        if live_cids:
            if hasattr(col.sched, "unsuspend_cards"):
                col.sched.unsuspend_cards(live_cids)
            else:
                col.sched.unsuspendCards(live_cids)

        # Strip even if already unsuspended manually.
        if hasattr(col.tags, "bulk_remove"):
            col.tags.bulk_remove(nids, SUSPEND_TAG)
        else:
            for nid in nids:
                note = col.get_note(nid)
                note.remove_tag(SUSPEND_TAG)
                col.update_note(note)
    finally:
        if undo_pos is not None and hasattr(col, "merge_undo_entries"):
            col.merge_undo_entries(undo_pos)

    for b in store.list_suspend_batches(profile, limit=50):
        store.delete_suspend_batch(profile, int(b["batch_id"]))

    return RevertResult(
        unsuspended_count=len(live_cids),
        skipped_count=0,
        deck_name="all decks",
        tags_removed=len(nids),
    )
