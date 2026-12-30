"""Orders New cards by how many words in their own sentence are unknown on Jiten (i+0, i+1, i+2...)."""

from __future__ import annotations

import heapq
import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Tuple

from ..anki_helpers import safe_deck_and_child_ids
from ..card_info.extract import has_japanese
from ..client import JitenClient, JitenError
from ..importer.field_map import is_default_jiten_notetype
from ..sync.furigana import field_text, strip_ruby
from .frequency import RepositionItem, RepositionPlan

# The same rules as Jiten's own i+1 sentences: names, particles and auxiliaries never count as unknown.
KNOWN_STATES = frozenset({1, 2, 3, 5, 6})  # Young, Mature, Blacklisted, Mastered, Redundant
NAME_ENTRY_IDS = range(5_000_000, 8_000_000)
FUNCTION_WORD_TYPES = frozenset({"particle", "auxiliary", "auxiliary verb", "auxiliary adjective"})

PARSE_BATCH_CHARS = 20_000  # Jiten accepts 81,000 per request.
PARSE_CHARS_PER_MINUTE = 200_000  # Only for the time estimate. If Jiten changes it, its own wait times still apply.
PARSE_MIN_CHARGE = 1_000  # Shorter requests count as this many characters.
MAX_SENTENCE_CHARS = 1_000  # Anything longer isn't a sentence.
MAX_RATE_LIMIT_WAIT = 90  # Seconds. Jiten's parser limit refills every minute.
MAX_RATE_LIMIT_RETRIES = 3
UNRANKED = 1_000_000_000

_BREAK = re.compile(r"<br\s*/?>|</(?:div|p|li)\s*>", re.I)
_SPACE = re.compile(r"\s+")
_FURIGANA = re.compile(r"[^\s\[\]]\[[ぁ-ゖァ-ヺー・、,/\s]+\]")
_KANJI = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff々〆ヵヶ]")
_CLOZE = re.compile(r"\{\{c[\d,]+::((?:(?!\{\{c[\d,]+::).)*?)(?:::(?:(?!\{\{c[\d,]+::).)*?)?\}\}", re.I | re.S)


WordForm = Tuple[int, int]  # (word ID, reading index). Jiten counts each form of a word separately.


class SentenceCheckStopped(Exception):
    """The preview isn't wanted anymore."""


@dataclass
class SentenceProgress:
    """How far a check is. The background check writes to it and the window reads it."""

    total: int = 0
    checked: int = 0
    chars_left: int = 0
    minute_chars_left: int = PARSE_CHARS_PER_MINUTE  # What Jiten still accepts in the current minute.
    minute_ends: float = 0.0  # time.monotonic()
    waiting: bool = False  # Jiten said to wait until minute_ends.

    def before_request(self) -> None:
        self.waiting = False
        now = time.monotonic()
        if now >= self.minute_ends:
            self.minute_chars_left, self.minute_ends = PARSE_CHARS_PER_MINUTE, now + 60

    def after_request(self, batch: list[str]) -> None:
        size = sum(map(len, batch))
        self.checked += len(batch)
        self.chars_left -= size
        self.minute_chars_left -= max(size, PARSE_MIN_CHARGE)

    def limited(self, wait: int) -> None:
        self.minute_chars_left, self.minute_ends, self.waiting = 0, time.monotonic() + wait, True

    def wait_left(self) -> int:
        return max(0, math.ceil(self.minute_ends - time.monotonic())) if self.waiting else 0

    def seconds_left(self) -> int:
        """Time spent waiting for Jiten's limit, which is nearly all of it. 0 if the rest fits in this minute."""
        over = self.chars_left - max(0, self.minute_chars_left)
        if over <= 0:
            return 0
        minutes = math.ceil(over / PARSE_CHARS_PER_MINUTE)
        return max(0, math.ceil(self.minute_ends - time.monotonic())) + 60 * (minutes - 1)


@dataclass(frozen=True)
class SentenceWords:
    """One sentence as Jiten split it."""

    parsed: bool = False
    unknown: dict[WordForm, int] = field(default_factory=dict)  # {word form: frequency rank, 0 if unranked}
    spellings: dict[WordForm, str] = field(default_factory=dict)
    rarest: int = 0  # Rank of the rarest word, known or not. Orders sentences without unknown words.


@dataclass(frozen=True)
class SentencePlace:
    index: int  # Position in the list given to order_sentences.
    unknown_count: int | None  # Unknown words left when the card comes up, or None if nothing was parsed.
    new_words: tuple[WordForm, ...] = ()


def sentence_from_field(value: str | None) -> str:
    """Plain sentence text without HTML, audio tags, furigana or cloze markers."""
    text, found = value or "", 1
    while found:  # Clozes can be nested, so work from the inside out.
        text, found = _CLOZE.subn(r"\1", text)
    text = field_text(_BREAK.sub(" ", text))
    # Anki's furigana format puts a space before each annotated word, and Jiten splits words at spaces.
    return _SPACE.sub("" if _FURIGANA.search(text) else " ", strip_ruby(text)).strip()


def reasons_text(reasons: dict[str, int]) -> str:
    """The reasons in parentheses, such as " (3 empty field, 2 no Japanese)". A single one needs no count."""
    if not reasons:
        return ""
    if len(reasons) == 1:
        return f" ({next(iter(reasons))})"
    return f" ({', '.join(f'{count:,} {reason}' for reason, count in reasons.items())})"


def _why_not_sent(text: str) -> str:
    """Why a sentence isn't sent to Jiten, or "" if it is."""
    if not text:
        return "empty field"
    if len(text) > MAX_SENTENCE_CHARS:
        return "too long"
    return "" if has_japanese(text) else "no Japanese"


def _counts(word: dict[str, Any]) -> bool:
    if int(word["wordId"]) in NAME_ENTRY_IDS:
        return False
    types = word.get("partsOfSpeech") or [""]
    return types[0] not in FUNCTION_WORD_TYPES


def _batches(sentences: Iterable[str]) -> Iterable[list[str]]:
    batch: list[str] = []
    size = 0
    for text in sentences:
        if batch and size + len(text) > PARSE_BATCH_CHARS:
            yield batch
            batch, size = [], 0
        batch.append(text)
        size += len(text)
    if batch:
        yield batch


def _parse(
    client: JitenClient, batch: list[str], stopped: Callable[[], bool], progress: SentenceProgress
) -> dict[str, Any]:
    """Parses one batch, waiting out Jiten's per-minute limit."""
    for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
        if stopped():
            raise SentenceCheckStopped
        progress.before_request()
        try:
            data = client.parse_sentences(batch)
            progress.after_request(batch)
            return data
        except JitenError as error:
            wait = error.retry_after or 0
            if error.kind != "rate_limited" or not 0 < wait <= MAX_RATE_LIMIT_WAIT or attempt == MAX_RATE_LIMIT_RETRIES:
                raise
        progress.limited(wait)
        for _ in range(wait):
            if stopped():
                raise SentenceCheckStopped
            time.sleep(1)
    raise AssertionError("unreachable")


def find_unknown_words(
    client: JitenClient,
    sentences: Iterable[str],
    *,
    stopped: Callable[[], bool] = lambda: False,
    progress: SentenceProgress | None = None,
) -> dict[str, SentenceWords]:
    """Splits sentences with Jiten's parser and keeps the words the user doesn't know."""
    out: dict[str, SentenceWords] = {}
    wanted = dict.fromkeys(text for text in sentences if not _why_not_sent(text))
    progress = progress or SentenceProgress()
    progress.chars_left = sum(map(len, wanted))
    progress.minute_ends = time.monotonic() + 60
    progress.total = len(wanted)
    for batch in _batches(wanted):
        data = _parse(client, batch, stopped, progress)
        words = {(w["wordId"], w["readingIndex"]): w for w in data["vocabulary"]}
        for text, tokens in zip(batch, data["tokens"]):
            unknown: dict[WordForm, int] = {}
            spellings: dict[WordForm, str] = {}
            rarest = 0
            for token in tokens:
                form = (token["wordId"], token["readingIndex"])
                word = words.get(form)
                if word is None or not _counts(word):
                    continue
                rank = int(word.get("frequencyRank") or 0)
                rarest = max(rarest, rank or UNRANKED)
                if KNOWN_STATES.isdisjoint(word.get("knownState") or ()):
                    unknown[form] = rank
                    spellings[form] = str(word.get("spelling") or "")
            out[text] = SentenceWords(parsed=bool(tokens), unknown=unknown, spellings=spellings, rarest=rarest)
    return out


def order_sentences(sentences: list[SentenceWords]) -> list[SentencePlace]:
    """Fewest unknown words first, then the most common unknown words, then the current order.

    Sentences without unknown words go by their rarest word instead.

    A word counts as known once an earlier card has shown it. As on Jiten, knowing a
    kanji form also covers the word's kana forms, but not the other way around.
    """
    left = [dict(item.unknown) for item in sentences]
    by_form: dict[WordForm, list[int]] = {}
    kana_forms: dict[int, set[WordForm]] = {}
    for idx, words in enumerate(left):
        for form in words:
            by_form.setdefault(form, []).append(idx)
            if not _KANJI.search(sentences[idx].spellings.get(form, "")):
                kana_forms.setdefault(form[0], set()).add(form)

    def key(idx: int) -> tuple[int, int, int]:
        rarest = max((rank or UNRANKED for rank in left[idx].values()), default=sentences[idx].rarest)
        return len(left[idx]), rarest, idx

    heap = [key(idx) for idx, item in enumerate(sentences) if item.parsed]
    heapq.heapify(heap)
    placed: set[int] = set()
    out: list[SentencePlace] = []
    while heap:
        entry = heapq.heappop(heap)
        idx = entry[2]
        if idx in placed or entry != key(idx):
            continue  # A newer entry for this card is in the heap.
        placed.add(idx)
        new_words = tuple(left[idx])
        out.append(SentencePlace(idx, len(new_words), new_words))
        for shown in new_words:
            has_kanji = _KANJI.search(sentences[idx].spellings.get(shown, ""))
            for form in {shown} | (kana_forms.get(shown[0], set()) if has_kanji else set()):
                for other in by_form[form]:
                    if other not in placed and left[other].pop(form, None) is not None:
                        heapq.heappush(heap, key(other))
    out.extend(SentencePlace(idx, None) for idx, item in enumerate(sentences) if not item.parsed)
    return out


@dataclass(frozen=True)
class SentenceCard:
    card_id: int
    note_id: int
    sentence: str
    template_name: str = ""
    label: str = ""  # Shown in the preview if there's no sentence. Never sent to Jiten.
    not_sent: str = ""  # Why the sentence can't be checked, or "" if it can.


def _note_label(fields: list[str]) -> str:
    """Something to recognize a note by: its first field with Japanese, or else its first field with text."""
    texts = [text for text in map(sentence_from_field, fields) if text]
    return next(filter(has_japanese, texts), texts[0] if texts else "")


def _new_card_filter(col: Any, deck_id: int, include_subdecks: bool) -> str:
    ids = safe_deck_and_child_ids(col, deck_id) if include_subdecks else [int(deck_id)]
    return f"c.did in ({','.join(str(int(did)) for did in sorted(ids)) or '0'}) and c.queue = 0 and c.type = 0"


def list_note_fields(col: Any, deck_id: int, include_subdecks: bool = True) -> list[str]:
    """Field names of the note types that have New cards in the deck."""
    mids = col.db.list(
        "select distinct n.mid from cards c join notes n on n.id = c.nid"
        f" where {_new_card_filter(col, deck_id, include_subdecks)}"
    )
    names: dict[str, None] = {}
    for mid in mids:
        model = col.models.get(int(mid))
        names.update(dict.fromkeys(col.models.field_names(model) if model else []))
    return list(names)


def known_sentence_field(col: Any, deck_id: int, field_maps: dict[tuple[int, int], dict[str, str]]) -> str:
    """The sentence field if it's certain for all of the deck's New cards, or "". Never guesses from names or content.

    It's certain on Jiten's own note type, and where the user mapped Jiten's sentence to a field (field_maps).
    """
    found: set[str] = set()
    for did, mid in col.db.all(
        "select distinct c.did, n.mid from cards c join notes n on n.id = c.nid"
        f" where {_new_card_filter(col, deck_id, True)}"
    ):
        model = col.models.get(int(mid)) or {}
        if is_default_jiten_notetype(model.get("name", "")):
            field_name = "Sentence"
        else:
            mapped = field_maps.get((int(did), int(mid))) or {}
            field_name = next((mine for mine, jiten in mapped.items() if jiten == "Sentence"), "")
        found.add(field_name if model and field_name in col.models.field_names(model) else "")
    return found.pop() if len(found) == 1 else ""


def collect_sentence_cards(
    col: Any, deck_id: int, field_name: str, *, include_subdecks: bool = True
) -> tuple[str, list[SentenceCard]]:
    """The deck's New cards in their current order, each with the sentence on its note."""
    deck = col.decks.get(int(deck_id), default=False)
    deck_name = str(deck.get("name") or "") if isinstance(deck, dict) else ""
    rows = col.db.all(
        "select c.id, c.nid, c.ord, n.mid, n.flds from cards c join notes n on n.id = c.nid"
        f" where {_new_card_filter(col, deck_id, include_subdecks)} order by c.due, c.id"
    )
    per_note = Counter(row[1] for row in rows)
    note_types: dict[int, tuple[int | None, list[str]]] = {}
    cards: list[SentenceCard] = []
    for cid, nid, ord_, mid, flds in rows:
        if mid not in note_types:
            model = col.models.get(int(mid))
            names = col.models.field_names(model) if model else []
            note_types[mid] = (
                names.index(field_name) if field_name in names else None,
                [str(t.get("name") or "") for t in (model or {}).get("tmpls", [])],
            )
        index, templates = note_types[mid]
        fields = str(flds or "").split("\x1f")
        sentence = sentence_from_field(fields[index]) if index is not None and index < len(fields) else ""
        template = templates[ord_] if per_note[nid] > 1 and ord_ < len(templates) else ""
        label = "" if sentence else _note_label(fields)
        not_sent = f'no "{field_name}" field' if index is None else _why_not_sent(sentence)
        cards.append(SentenceCard(int(cid), int(nid), sentence, template, label, not_sent))
    return deck_name, cards


def plan_sentence_order(
    deck_id: int,
    deck_name: str,
    cards: list[SentenceCard],
    found: dict[str, SentenceWords],
    *,
    include_subdecks: bool = True,
) -> RepositionPlan:
    """Orders the cards by unknown words. Cards from the same note stay together."""
    by_note: dict[int, list[SentenceCard]] = {}
    for card in cards:
        by_note.setdefault(card.note_id, []).append(card)
    notes = list(by_note.values())
    sentences = [found.get(note[0].sentence, SentenceWords()) for note in notes]

    ordered: list[RepositionItem] = []
    totals: Counter[int] = Counter()
    reasons: Counter[str] = Counter()
    places = order_sentences(sentences)
    for place in places:
        words = sentences[place.index]
        for card in notes[place.index]:
            if place.unknown_count is None:
                detail = card.not_sent or "no words found by Jiten"  # Its parser skips a few words, such as ばった.
                reasons[detail] += 1
            else:
                totals[min(place.unknown_count, 2)] += 1
                spellings = [words.spellings[form] for form in place.new_words if words.spellings.get(form)]
                detail = f"i+{place.unknown_count}" + (f": {'、'.join(spellings)}" if spellings else "")
            ordered.append(RepositionItem(card.card_id, card.sentence or card.label, "", None, card.template_name, detail))

    matched = sum(totals.values())
    unmatched = len(cards) - matched
    summary = f"As you reach each card: i+0: {totals[0]:,} · i+1: {totals[1]:,} · i+2 or more: {totals[2]:,}"
    if unmatched:
        summary += f" · Not sorted: {unmatched:,}{reasons_text(dict(reasons.most_common()))}"
    if places and (places[0].unknown_count or 0) > 1:
        summary += (
            "\nNo i+1 sentences yet, so this starts with the easiest ones."
            " If you already know some of these words, sync to Jiten first."
        )
    return RepositionPlan(
        deck_id=int(deck_id),
        deck_name=deck_name,
        source_label="unknown words",
        total_new_cards=len(cards),
        matched_count=matched,
        unmatched_count=unmatched,
        changed_count=sum(card.card_id != item.card_id for card, item in zip(cards, ordered)),
        ordered=ordered,
        include_subdecks=include_subdecks,
        summary=summary,
        unmatched_reasons=dict(reasons.most_common()),
    )
