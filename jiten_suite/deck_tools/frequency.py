"""Frequency CSV parsing and New-card repositioning for Jiten Deck Tools."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from typing import Any

from ..anki_helpers import find_sync_mapping, iter_chunks, kata_to_hira, safe_deck_and_child_ids
from ..card_info.extract import extract_word_and_reading
from ..settings import NoteTypeMapping, Settings


@dataclass
class FrequencyTable:
    by_pair: dict[tuple[str, str], int] = field(default_factory=dict)
    by_word: dict[str, int] = field(default_factory=dict)
    row_count: int = 0

    def lookup(self, word: str, reading: str = "") -> int | None:
        w = (word or "").strip()
        if not w:
            return None
        r = (reading or "").strip()
        if r:
            hit = self.by_pair.get((w, r))
            if hit is not None:
                return hit
            hira = kata_to_hira(r)
            if hira != r:
                hit = self.by_pair.get((w, hira))
                if hit is not None:
                    return hit
        hit = self.by_word.get(w)
        if hit is not None:
            return hit
        hira_w = kata_to_hira(w)
        if hira_w != w:
            return self.by_word.get(hira_w)
        return None


def parse_frequency_csv(raw: bytes) -> FrequencyTable:
    """Parses Jiten's UTF-8 Word,Form,Rank CSV into a fast lookup table."""
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    by_pair: dict[tuple[str, str], int] = {}
    by_word: dict[str, int] = {}
    row_count = 0

    for idx, row in enumerate(reader):
        if len(row) < 3:
            continue
        word = row[0].strip()
        form = row[1].strip()
        rank_raw = row[2].strip()
        if idx == 0 and word.lower() == "word" and rank_raw.lower() == "rank":
            continue
        try:
            rank = int(rank_raw)
        except ValueError:
            continue
        if not word or rank <= 0:
            continue
        row_count += 1
        if form:
            pair = (word, form)
            prev = by_pair.get(pair)
            if prev is None or rank < prev:
                by_pair[pair] = rank
            hira_form = kata_to_hira(form)
            if hira_form != form:
                h_pair = (word, hira_form)
                prev_h = by_pair.get(h_pair)
                if prev_h is None or rank < prev_h:
                    by_pair[h_pair] = rank
        prev_w = by_word.get(word)
        if prev_w is None or rank < prev_w:
            by_word[word] = rank
        hira_word = kata_to_hira(word)
        if hira_word != word:
            prev_hw = by_word.get(hira_word)
            if prev_hw is None or rank < prev_hw:
                by_word[hira_word] = rank

    return FrequencyTable(by_pair=by_pair, by_word=by_word, row_count=row_count)


@dataclass
class RepositionCandidate:
    card_id: int
    note_id: int
    current_due: int
    word: str
    reading: str
    template_name: str = ""


@dataclass
class RepositionItem:
    card_id: int
    word: str
    reading: str
    rank: int | None
    template_name: str = ""


@dataclass
class RepositionPlan:
    deck_id: int
    deck_name: str
    source_label: str
    total_new_cards: int
    matched_count: int
    unmatched_count: int
    changed_count: int
    ordered: list[RepositionItem] = field(default_factory=list)
    include_subdecks: bool = True


@dataclass
class RepositionResult:
    repositioned_count: int
    skipped_count: int


def collect_reposition_candidates(
    col: Any,
    deck_id: int,
    settings: Settings,
    *,
    include_subdecks: bool = True,
    deck_field_maps: dict[tuple[int, int], dict[str, str]] | None = None,
) -> tuple[str, list[RepositionCandidate]]:
    """Collects all unreviewed New cards (queue == 0, type == 0) ordered by current due position."""
    deck_obj = col.decks.get(int(deck_id), default=False) if col is not None else False
    deck_name = str(deck_obj.get("name") or "") if isinstance(deck_obj, dict) else ""
    deck_ids = sorted(safe_deck_and_child_ids(col, deck_id)) if include_subdecks else [int(deck_id)]
    if not deck_ids:
        return deck_name, []

    placeholders = ",".join("?" for _ in deck_ids)
    rows = col.db.all(
        f"select c.id, c.nid, c.did, c.due, c.ord, n.mid, n.flds from cards c join notes n on n.id = c.nid"
        f" where c.did in ({placeholders}) and c.queue = 0 and c.type = 0"
        f" order by c.due asc, c.id asc",
        *deck_ids,
    )

    # Count new cards per note to label sibling cards.
    nid_counts: dict[int, int] = {}
    for row in rows:
        nid_i = int(row[1])
        nid_counts[nid_i] = nid_counts.get(nid_i, 0) + 1

    field_names_cache: dict[int, list[str]] = {}
    template_names_cache: dict[int, list[str]] = {}
    deck_children_cache: dict[int, set[int]] = {}
    candidates: list[RepositionCandidate] = []
    for cid, nid, did, due, ord_i, mid, raw_flds in rows:
        mid_i = int(mid)
        if mid_i not in field_names_cache:
            model = col.models.get(mid_i)
            field_names_cache[mid_i] = col.models.field_names(model) if model else []
            tmpls = model.get("tmpls", []) if isinstance(model, dict) else []
            template_names_cache[mid_i] = [str(t.get("name") or "") for t in tmpls]
        fields = str(raw_flds or "").split("\x1f")
        _in_synced, mapping = find_sync_mapping(
            col,
            int(did),
            mid_i,
            settings,
            deck_children_cache=deck_children_cache,
        )
        if mapping is None:
            fmap = (deck_field_maps or {}).get((int(did), mid_i))
            if fmap:
                from ..importer.field_map_ui import sync_fields_from_field_map

                wf, rf, pw = sync_fields_from_field_map(fmap)
                if wf:
                    mapping = NoteTypeMapping(
                        mid=mid_i,
                        name="",
                        word_field=wf,
                        reading_field=rf,
                        template_ord=0,
                        template_name="",
                        parse_words=pw,
                    )
        word, reading, _parse = extract_word_and_reading(field_names_cache[mid_i], fields, mapping=mapping)
        tmpl_label = ""
        if nid_counts.get(int(nid), 0) > 1:
            t_names = template_names_cache.get(mid_i, [])
            idx_ord = int(ord_i)
            tmpl_label = t_names[idx_ord] if 0 <= idx_ord < len(t_names) and t_names[idx_ord] else f"Card {idx_ord + 1}"
        candidates.append(
            RepositionCandidate(
                card_id=int(cid),
                note_id=int(nid),
                current_due=int(due),
                word=word,
                reading=reading,
                template_name=tmpl_label,
            )
        )
    return deck_name, candidates


def plan_reposition(
    deck_id: int,
    deck_name: str,
    source_label: str,
    candidates: list[RepositionCandidate],
    freq_table: FrequencyTable,
    *,
    include_subdecks: bool = True,
) -> RepositionPlan:
    """Orders matched New cards by ascending Jiten frequency rank, keeping unmatched cards at the end."""
    matched: list[tuple[int, int, int, RepositionCandidate]] = []
    unmatched: list[tuple[int, int, RepositionCandidate]] = []
    for pos, cand in enumerate(candidates):
        rank = freq_table.lookup(cand.word, cand.reading) if cand.word else None
        if rank is not None:
            matched.append((rank, pos, cand.card_id, cand))
        else:
            unmatched.append((pos, cand.card_id, cand))

    matched.sort(key=lambda item: (item[0], item[1], item[2]))
    ordered: list[RepositionItem] = [
        RepositionItem(
            card_id=c.card_id,
            word=c.word,
            reading=c.reading,
            rank=rank,
            template_name=c.template_name,
        )
        for rank, _pos, _cid, c in matched
    ]
    ordered.extend(
        RepositionItem(
            card_id=c.card_id,
            word=c.word,
            reading=c.reading,
            rank=None,
            template_name=c.template_name,
        )
        for _pos, _cid, c in unmatched
    )

    old_ids = [c.card_id for c in candidates]
    new_ids = [item.card_id for item in ordered]
    changed = sum(1 for a, b in zip(old_ids, new_ids) if a != b)

    return RepositionPlan(
        deck_id=int(deck_id),
        deck_name=deck_name,
        source_label=source_label,
        total_new_cards=len(candidates),
        matched_count=len(matched),
        unmatched_count=len(unmatched),
        changed_count=changed,
        ordered=ordered,
        include_subdecks=include_subdecks,
    )


def apply_reposition_plan(col: Any, plan: RepositionPlan) -> RepositionResult:
    """Repositions New cards in Anki inside a single atomic Undo step."""
    if not plan.ordered:
        return RepositionResult(repositioned_count=0, skipped_count=0)

    wanted_cids = [item.card_id for item in plan.ordered]
    allowed_dids: set[int] | None = None
    if plan.deck_id > 0:
        allowed_dids = (
            set(safe_deck_and_child_ids(col, plan.deck_id))
            if plan.include_subdecks
            else {int(plan.deck_id)}
        )
    still_new: set[int] = set()
    for chunk in iter_chunks(wanted_cids):
        placeholders = ",".join("?" for _ in chunk)
        for cid_raw, did_raw in col.db.all(
            f"select id, did from cards where id in ({placeholders}) and queue = 0 and type = 0",
            *chunk,
        ):
            if allowed_dids is not None and int(did_raw) not in allowed_dids:
                continue
            still_new.add(int(cid_raw))
    live_cids = [cid for cid in wanted_cids if cid in still_new]
    skipped = len(wanted_cids) - len(live_cids)
    if not live_cids:
        return RepositionResult(repositioned_count=0, skipped_count=skipped)

    undo_pos = (
        col.add_custom_undo_entry("Jiten: Reorder new cards by frequency")
        if hasattr(col, "add_custom_undo_entry")
        else None
    )
    try:
        if hasattr(col.sched, "reposition_new_cards"):
            col.sched.reposition_new_cards(
                live_cids,
                starting_from=1,
                step_size=1,
                randomize=False,
                shift_existing=False,
            )
        else:
            col.sched.sortCards(live_cids, start=1, step=1, shuffle=False, shift=False)
    finally:
        if undo_pos is not None and hasattr(col, "merge_undo_entries"):
            col.merge_undo_entries(undo_pos)

    return RepositionResult(repositioned_count=len(live_cids), skipped_count=skipped)
