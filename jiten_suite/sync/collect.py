"""Read-only collection scanning and import chunk building for Jiten Sync."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from . import mapping
from .furigana import furigana_to_reading, word_from_field
from ..anki_helpers import safe_deck_and_child_ids
from ..card_info.extract import extract_jiten_word_id
from ..settings import DeckSync, NoteTypeMapping, Settings
from .snapshot import content_hash, signature

_RATED = "r.ease between 1 and 4 and not (r.type = 3 and r.factor = 0)"

FIELD_SEPARATOR = "\x1f"


def _ids(values) -> str:
    return "(" + ",".join(str(int(v)) for v in values) + ")"


@dataclass
class Scan:
    current: dict[int, str] = field(default_factory=dict)
    deck_of: dict[int, int] = field(default_factory=dict)
    parse_of: dict[int, bool] = field(default_factory=dict)
    missing_decks: list[str] = field(default_factory=list)
    texts: dict[int, tuple[str, str]] = field(default_factory=dict)
    embedded_ids: dict[int, tuple[int, int]] = field(default_factory=dict)
    review_counts: dict[int, int] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    unmapped_note_types: list[str] = field(default_factory=list)
    held: set[int] = field(default_factory=set)
    present_decks: set[int] = field(default_factory=set)
    deck_names: dict[int, str] = field(default_factory=dict)
    token_of: dict[int, str] = field(default_factory=dict)


@dataclass
class ChunkBuild:
    entries: list[tuple[int, dict]] = field(default_factory=list)
    covers: dict[int, list[int]] = field(default_factory=dict)
    noop_ids: list[int] = field(default_factory=list)
    skipped: Counter = field(default_factory=Counter)


def prune_missing_decks(col: Any, settings: Settings) -> list[str]:
    if col is None or not settings.decks:
        return []
    kept = []
    removed: list[str] = []
    for deck in settings.decks:
        if col.decks.get(deck.deck_id, default=False):
            kept.append(deck)
        else:
            removed.append(deck.deck_name or str(deck.deck_id))
    if removed:
        settings.decks = kept
    return removed


def scan(
    col: Any,
    settings: Settings,
    *,
    note_word_ids: dict[int, tuple[int, int]] | None = None,
) -> Scan:
    result = Scan()
    unmapped_checks: list[tuple[str, str, str]] = []
    for index, deck in enumerate(settings.decks):
        live = col.decks.get(deck.deck_id, default=False)
        if not live:
            result.missing_decks.append(deck.deck_name)
            continue
        live_name = live["name"] if isinstance(live, dict) and live.get("name") else deck.deck_name
        result.present_decks.add(deck.deck_id)
        result.deck_names[deck.deck_id] = live_name
        if not deck.note_types:
            continue
        deck_ids = _ids(col.decks.deck_and_child_ids(deck.deck_id))
        broken = {}
        for mid, m in deck.note_types.items():
            problem = mapping_problem(col, live_name, m)
            if problem:
                broken[mid] = problem
                result.problems.append(problem)
        fingerprints = {mid: m.fingerprint() for mid, m in deck.note_types.items()}
        field_positions = {mid: _field_positions(col, m) for mid, m in deck.note_types.items() if mid not in broken}
        model_filters = [f"(n.mid = {int(mid)} and c.ord = {int(m.template_ord)})"
                         for mid, m in deck.note_types.items() if mid not in broken]
        model_filters += [f"n.mid = {int(mid)}" for mid in broken]
        rows = col.db.all(
            "select c.id, c.nid, n.mid, c.ord, c.queue, c.type, n.flds,"
            f" (select count(*) from revlog r where r.cid = c.id and {_RATED}),"
            f" (select max(r.id) from revlog r where r.cid = c.id and {_RATED}),"
            " (select max(r.id) from revlog r where r.cid = c.id and not (r.type = 3 and r.factor = 0))"
            " from cards c join notes n on n.id = c.nid"
            f" where (c.did in {deck_ids} or c.odid in {deck_ids}) and ({' or '.join(model_filters)})"
        )
        for card_id, note_id, mid, ord_, queue, ctype, flds, rated, newest_rated, newest_any in rows:
            m = deck.note_types.get(mid)
            if m is None or card_id in result.current or card_id in result.held:
                continue
            if mid in broken:
                result.held.add(card_id)
                continue
            values = flds.split(FIELD_SEPARATOR)
            word_pos, reading_pos = field_positions[mid]
            raw_word = _at(values, word_pos)
            raw_reading = "" if m.parse_words else _at(values, reading_pos)
            embedded = extract_jiten_word_id(values)
            if embedded is None and note_word_ids:
                embedded = note_word_ids.get(int(note_id))
            content = content_hash(raw_word, raw_reading, embedded)
            klass = mapping.queue_class(queue, ctype)
            newest = newest_rated if rated else newest_any
            result.current[card_id] = signature(rated, newest, klass, fingerprints[mid], content)
            result.deck_of[card_id] = index
            result.parse_of[card_id] = m.parse_words
            result.token_of[card_id] = f"{deck.deck_id}:{mid}:{fingerprints[mid]}"
            if klass != "a":
                continue
            word = word_from_field(raw_word) if word_pos is not None else ""
            if word:
                reading = "" if m.parse_words else (furigana_to_reading(raw_reading) if reading_pos is not None else "")
                result.texts[card_id] = (word, reading)
                if embedded is not None:
                    result.embedded_ids[card_id] = embedded
                result.review_counts[card_id] = rated
        unmapped_checks.append((live_name, deck_ids, _ids(deck.note_types)))

    # Check unmapped note types after every deck is scanned so overlapping parent/subdeck configs
    # don't falsely report a note type that is mapped on the other deck.
    for live_name, deck_ids, mapped_mids in unmapped_checks:
        unmapped_rows = col.db.all(
            "select c.id, n.mid from cards c join notes n on n.id = c.nid"
            f" where (c.did in {deck_ids} or c.odid in {deck_ids})"
            f" and n.mid not in {mapped_mids} and c.queue not in (-1, 0) and c.type != 0"
        )
        unmapped_counts: Counter = Counter(
            mid for cid, mid in unmapped_rows if cid not in result.current and cid not in result.held
        )
        for mid, count in unmapped_counts.most_common():
            model = col.models.get(mid)
            if model:
                label = "card" if count == 1 else "cards"
                result.unmapped_note_types.append(f"{live_name} → {model['name']} ({count} studied {label})")
    return result


def mapping_problem(col: Any, deck_name: str, m: NoteTypeMapping) -> str | None:
    """Why a saved note type mapping no longer fits the collection, or None."""
    where = f"Deck \"{deck_name}\", note type \"{m.name}\""
    model = col.models.get(m.mid)
    if not model:
        return f"{where} no longer exists. Edit this deck in Tools → Jiten → Settings…"
    names = col.models.field_names(model)
    checks = [("word", m.word_field, m.word_ord)]
    if not m.parse_words:
        checks.append(("reading", m.reading_field, m.reading_ord))
    for label, name, ord_ in checks:
        if name and name not in names:
            hint = ""
            if ord_ is not None and 0 <= ord_ < len(names) and names[ord_] not in (m.word_field, m.reading_field):
                hint = f" The field in its place is now called \"{names[ord_]}\"."
            return (f"{where}: the {label} field \"{name}\" was renamed or removed.{hint}"
                    " Cards of this note type are paused until you re-select the field in Tools → Jiten → Settings…")
    if not any(t["ord"] == m.template_ord for t in model["tmpls"]):
        return (f"{where}: the card type \"{m.template_name}\" was removed."
                " Cards of this note type are paused until you edit this deck in Tools → Jiten → Settings…")
    return None


def _field_positions(col: Any, m: NoteTypeMapping) -> tuple[int | None, int | None]:
    model = col.models.get(m.mid)
    names = col.models.field_names(model) if model else []
    word = names.index(m.word_field) if m.word_field in names else None
    reading = names.index(m.reading_field) if m.reading_field and m.reading_field in names else None
    return word, reading


def _at(values: list[str], position: int | None) -> str:
    return values[position] if position is not None and position < len(values) else ""


def note_types_in_deck(col: Any, deck_id: int) -> list[tuple[int, str, int]]:
    """(note type id, name, card count) for every note type with cards in the deck or its subdecks."""
    deck_ids = _ids(col.decks.deck_and_child_ids(deck_id))
    rows = col.db.all(
        "select n.mid, count(*) from cards c join notes n on n.id = c.nid"
        f" where c.did in {deck_ids} or c.odid in {deck_ids} group by n.mid"
    )
    result = []
    for mid, count in rows:
        model = col.models.get(mid)
        if model:
            result.append((mid, model["name"], count))
    return sorted(result, key=lambda r: -r[2])


def unsynced_note_types(col: Any, deck_id: int, decks: list[DeckSync]) -> list[tuple[int, str, int]]:
    """The note types from note_types_in_deck that Sync would skip some cards of, because it has no fields for them.

    If the deck isn't inside a synced one, that's all of them, even if some of its subdecks are synced.
    """
    found = note_types_in_deck(col, deck_id)
    if not any(deck_id in safe_deck_and_child_ids(col, deck.deck_id) for deck in decks):
        return found
    skipped = {mid for mid, synced in _note_type_coverage(col, deck_id, decks) if not synced}
    return [item for item in found if item[0] in skipped]


def syncs_some_cards(col: Any, deck_id: int, decks: list[DeckSync]) -> bool:
    """Whether the deck is inside a synced one that has fields for at least some of its cards. An empty deck counts."""
    if not any(deck_id in safe_deck_and_child_ids(col, deck.deck_id) for deck in decks):
        return False
    coverage = _note_type_coverage(col, deck_id, decks)
    return not coverage or any(synced for _mid, synced in coverage)


def _note_type_coverage(col: Any, deck_id: int, decks: list[DeckSync]) -> list[tuple[int, bool]]:
    """Each note type in each of the deck's subdecks, and whether Sync has fields for it there."""
    synced = [(safe_deck_and_child_ids(col, deck.deck_id), deck.note_types) for deck in decks]
    deck_ids = _ids(col.decks.deck_and_child_ids(deck_id))
    rows = col.db.all(
        "select distinct c.did, c.odid, n.mid from cards c join notes n on n.id = c.nid"
        f" where c.did in {deck_ids} or c.odid in {deck_ids}"
    )
    return [
        (mid, any(mid in types and (did in ids or odid in ids) for ids, types in synced))
        for did, odid, mid in rows
    ]


def sample_notes(col: Any, deck_id: int, mid: int, limit: int = 30) -> list[list[str]]:
    """Field values of up to ``limit`` notes of one note type in the deck, newest first, for previews
    in the settings."""
    deck_ids = _ids(col.decks.deck_and_child_ids(deck_id))
    rows = col.db.all(
        "select distinct n.id, n.flds from cards c join notes n on n.id = c.nid"
        f" where n.mid = ? and (c.did in {deck_ids} or c.odid in {deck_ids})"
        " order by n.id desc limit ?", mid, limit)
    return [flds.split(FIELD_SEPARATOR) for _, flds in rows]


_TEMPLATE_REF = re.compile(r"\{\{([^}]+)\}\}")
_SPECIAL_REFS = {"FrontSide", "Tags", "Type", "Deck", "Subdeck", "Card", "CardFlag", "CardID"}


def front_fields(qfmt: str) -> list[str]:
    """Field names shown on a card template's front, in order.

    ``{{furigana:Expression}}`` and similar filters count as ``Expression``. Conditional sections
    (``{{#Field}}``, ``{{^Field}}``, ``{{/Field}}``) and Anki's built-in names don't count.
    """
    names: list[str] = []
    for ref in _TEMPLATE_REF.findall(qfmt or ""):
        ref = ref.strip()
        if not ref or ref[0] in "#^/!":
            continue
        name = ref.split(":")[-1].strip()
        if name and name not in _SPECIAL_REFS and name not in names:
            names.append(name)
    return names


def newest_reviews(col: Any, card_ids: list[int]) -> dict[int, float | None]:
    """Epoch second of each card's newest review as the sync would send it: its newest real answer,
    otherwise its newest review log entry of any other kind (cram answers never count), and finally
    the card's modification time, matching ``mapping.last_review_epoch``."""
    result: dict[int, float | None] = {cid: None for cid in card_ids}
    colliding: list[int] = []
    for i in range(0, len(card_ids), 5000):
        ids = _ids(card_ids[i:i + 5000])
        for cid, newest, total, distinct_secs in col.db.all(
            f"select cid, max(id), count(*), count(distinct id / 1000) from revlog r"
            f" where cid in {ids} and {_RATED} group by cid"
        ):
            if int(total) > int(distinct_secs):
                colliding.append(int(cid))
            else:
                result[int(cid)] = float(int(newest) // 1000)
    # Match mapping.review_times() for any card with multiple rated reviews in the same second.
    for i in range(0, len(colliding), 5000):
        ids = _ids(colliding[i:i + 5000])
        by_cid: dict[int, list[mapping.RevlogRow]] = {}
        for cid, rid in col.db.all(
            f"select cid, id from revlog r where cid in {ids} and {_RATED} order by cid, id"
        ):
            by_cid.setdefault(int(cid), []).append(mapping.RevlogRow(id=int(rid), ease=3, time=0, type=0))
        for cid, rows in by_cid.items():
            times = mapping.review_times(rows)
            if times:
                result[cid] = times[-1]
    for i in range(0, len(card_ids), 5000):
        ids = _ids(card_ids[i:i + 5000])
        for cid, newest in col.db.all(f"select cid, max(id) from revlog r where cid in {ids}"
                                      " and not (r.type = 3 and r.factor = 0) group by cid"):
            if result.get(int(cid)) is None:
                result[int(cid)] = float(int(newest) // 1000)
    missing = [cid for cid, ts in result.items() if ts is None]
    for i in range(0, len(missing), 5000):
        for cid, mod in col.db.all(f"select id, mod from cards where id in {_ids(missing[i:i + 5000])} and mod > 0"):
            result[int(cid)] = float(mod)
    return result


def anki_day(col: Any) -> tuple[int, float]:
    return col.sched.today, mapping.day_start_from_cutoff(col.sched.day_cutoff)


def build_chunk(
    col: Any,
    settings: Settings,
    current_scan: Scan,
    card_ids: list[int],
    *,
    note_word_ids: dict[int, tuple[int, int]] | None = None,
) -> ChunkBuild:
    out = ChunkBuild()
    if not card_ids:
        return out

    today, day_start = anki_day(col)
    cards_with_did = _load_cards_with_did(col, card_ids)
    revlog = _load_revlog(col, card_ids)
    field_names: dict[int, list[str]] = {}
    deck_members_cache: dict[int, set[int]] = {}

    candidates: list[tuple[int, dict]] = []
    for card, did in cards_with_did:
        deck_idx = current_scan.deck_of[card.card_id]
        deck = settings.decks[deck_idx]
        allowed_dids = deck_members_cache.get(deck.deck_id)
        if allowed_dids is None:
            allowed_dids = set(safe_deck_and_child_ids(col, deck.deck_id))
            deck_members_cache[deck.deck_id] = allowed_dids
        home_did = card.odid if card.odid > 0 else did
        if allowed_dids and home_did not in allowed_dids:
            out.skipped["changed during sync"] += 1
            continue
        m = deck.note_types.get(card.mid)
        reason = _skip(card, m)
        word = reading = ""
        if reason is None:
            names = field_names.get(card.mid)
            if names is None:
                model = col.models.get(card.mid)
                names = col.models.field_names(model) if model else []
                field_names[card.mid] = names
            word, reading, reason = _word_and_reading(card, names, m)
        if reason is not None:
            out.noop_ids.append(card.card_id)
            out.skipped[reason] += 1
            continue
        scanned_text = current_scan.texts.get(card.card_id)
        if scanned_text is not None and (word, reading) != scanned_text:
            out.skipped["changed during sync"] += 1
            continue

        state = col.get_card(card.card_id).memory_state
        memory = (state.stability, state.difficulty) if state is not None else None
        embedded = extract_jiten_word_id(card.fields)
        if embedded is None and note_word_ids:
            embedded = note_word_ids.get(int(card.note_id))
        payload = mapping.build_payload(
            card,
            word,
            reading,
            revlog.get(card.card_id, []),
            memory,
            today,
            day_start,
            word_id=(embedded[0] if embedded is not None else None),
            reading_index=(embedded[1] if embedded is not None else None),
        )
        candidates.append((card.card_id, payload))

    kept, folded = mapping.dedupe_payloads(candidates)
    out.entries = kept
    out.covers = {cid: [cid] + folded.get(cid, []) for cid, _ in kept}
    count = sum(len(ids) for ids in folded.values())
    if count:
        out.skipped["duplicate word"] += count
    return out


def _skip(card: mapping.CardRow, m: NoteTypeMapping | None) -> str | None:
    if m is None:
        return "note type not mapped"
    return mapping.skip_reason(card)


def _word_and_reading(card: mapping.CardRow, names: list[str], m: NoteTypeMapping) -> tuple[str, str, str | None]:
    if m.word_field not in names:
        return "", "", "word field missing"
    word = word_from_field(_field(card, names, m.word_field))
    if not word:
        return "", "", "empty word"
    reading = ""
    if not m.parse_words and m.reading_field and m.reading_field in names:
        reading = furigana_to_reading(_field(card, names, m.reading_field))
    return word, reading, None


def _field(card: mapping.CardRow, names: list[str], name: str) -> str:
    index = names.index(name)
    return card.fields[index] if index < len(card.fields) else ""


def _load_cards_with_did(col: Any, card_ids: list[int]) -> list[tuple[mapping.CardRow, int]]:
    rows = col.db.all(
        "select c.id, c.nid, n.mid, c.ord, c.queue, c.type, c.due, c.odue, c.odid,"
        " c.ivl, c.factor, c.lapses, c.reps, c.mod, n.flds, c.did"
        f" from cards c join notes n on n.id = c.nid where c.id in {_ids(card_ids)}"
    )
    cards: list[tuple[mapping.CardRow, int]] = []
    for r in rows:
        cards.append((
            mapping.CardRow(
                card_id=r[0], note_id=r[1], mid=r[2], ord=r[3], queue=r[4], type=r[5], due=r[6], odue=r[7],
                odid=r[8], ivl=r[9], factor=r[10], lapses=r[11], reps=r[12], mod=r[13],
                fields=r[14].split(FIELD_SEPARATOR),
            ),
            int(r[15]),
        ))
    return cards


def _load_revlog(col: Any, card_ids: list[int]) -> dict[int, list[mapping.RevlogRow]]:
    rows = col.db.all(
        f"select cid, id, ease, time, type, factor from revlog where cid in {_ids(card_ids)} order by id"
    )
    result: dict[int, list[mapping.RevlogRow]] = {}
    for cid, rid, ease, time_ms, rtype, factor in rows:
        result.setdefault(cid, []).append(
            mapping.RevlogRow(id=rid, ease=ease, time=time_ms, type=rtype, factor=factor))
    return result
