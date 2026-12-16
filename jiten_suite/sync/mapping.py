"""Converts an Anki card and review log into a Jiten import payload."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

FSRS_LEARNING = 1
FSRS_REVIEW = 2
FSRS_RELEARNING = 3

QUEUE_SUSPENDED = -1
QUEUE_NEW = 0

TYPE_NEW = 0
TYPE_LEARNING = 1
TYPE_REVIEW = 2
TYPE_RELEARNING = 3

REVLOG_STATE = {0: FSRS_LEARNING, 1: FSRS_REVIEW, 2: FSRS_RELEARNING}

# Intraday learning due values are epoch seconds; day numbers are small offsets from collection creation.
EPOCH_SECONDS_THRESHOLD = 1_000_000_000

DAY_SECONDS = 86_400


@dataclass
class CardRow:
    card_id: int
    note_id: int
    mid: int
    ord: int
    queue: int
    type: int
    due: int
    odue: int
    odid: int
    ivl: int
    factor: int
    lapses: int
    reps: int
    mod: int
    fields: list[str] = field(default_factory=list)


@dataclass
class RevlogRow:
    id: int
    ease: int
    time: int
    type: int
    factor: int | None = None


REVLOG_FILTERED = 3


def is_cram(row: RevlogRow) -> bool:
    return row.type == REVLOG_FILTERED and row.factor == 0


def queue_class(queue: int, card_type: int) -> str:
    if queue == QUEUE_SUSPENDED:
        return "s"
    if queue == QUEUE_NEW or card_type == TYPE_NEW:
        return "n"
    return "a"


def skip_reason(card: CardRow) -> str | None:
    if card.queue == QUEUE_SUSPENDED:
        return "suspended"
    if card.queue == QUEUE_NEW or card.type == TYPE_NEW:
        return "new"
    return None


def card_state(card: CardRow) -> int:
    if card.type in (TYPE_LEARNING, TYPE_RELEARNING):
        return FSRS_LEARNING
    return FSRS_REVIEW


def rated_reviews(revlog: list[RevlogRow]) -> list[RevlogRow]:
    return sorted((r for r in revlog if 1 <= r.ease <= 4 and not is_cram(r)), key=lambda r: r.id)


def review_times(rated: list[RevlogRow]) -> list[float]:
    # Whole seconds match Jiten's archive resolution; shift colliding same-second reviews by +1s.
    times: list[float] = []
    previous_second: int | None = None
    for r in rated:
        second = r.id // 1000
        if previous_second is not None and second <= previous_second:
            second = previous_second + 1
        times.append(float(second))
        previous_second = second
    return times


def last_review_epoch(card: CardRow, revlog: list[RevlogRow]) -> float | None:
    times = review_times(rated_reviews(revlog))
    if times:
        return times[-1]
    other = [r.id for r in revlog if not is_cram(r)]
    if other:
        return max(other) / 1000
    if card.mod > 0:
        return float(card.mod)
    return None


def day_start_from_cutoff(day_cutoff: float) -> float:
    try:
        return (datetime.fromtimestamp(day_cutoff) - timedelta(days=1)).timestamp()
    except (OverflowError, OSError, ValueError):
        return float(day_cutoff - DAY_SECONDS)


def due_epoch(card: CardRow, today: int, day_start: float) -> float:
    raw = card.odue if (card.odid and (card.odue or card.type == TYPE_REVIEW)) else card.due
    if raw > EPOCH_SECONDS_THRESHOLD:
        return float(raw)
    # Use local calendar days so DST transitions don't shift midnight rollovers by a day.
    try:
        start = datetime.fromtimestamp(day_start)
        return (start + timedelta(days=raw - today)).timestamp()
    except (OverflowError, OSError, ValueError):
        return day_start + (raw - today) * DAY_SECONDS


def stability_difficulty(card: CardRow, memory_state: tuple[float, float] | None) -> tuple[float, float]:
    if memory_state is not None:
        stability, difficulty = float(memory_state[0]), float(memory_state[1])
        if math.isfinite(stability) and math.isfinite(difficulty):
            return max(0.0, stability), _clamp(difficulty, 1.0, 10.0)
    stability = float(card.ivl) if card.ivl > 0 else 0.0
    difficulty = _clamp(10 - (card.factor - 1300) / 170.0, 1.0, 10.0)
    return stability, difficulty


def build_payload(
    card: CardRow,
    word: str,
    reading: str,
    revlog: list[RevlogRow],
    memory_state: tuple[float, float] | None,
    today: int,
    day_start: float,
    *,
    word_id: int | None = None,
    reading_index: int | None = None,
) -> dict:
    last_review = last_review_epoch(card, revlog)
    due = _safe_iso(due_epoch(card, today, day_start)) or _safe_iso(last_review) or iso_utc(_now())
    stability, difficulty = stability_difficulty(card, memory_state)

    card_part: dict = {
        "Word": word,
        "Stability": stability,
        "Difficulty": difficulty,
        "Reps": max(0, int(card.reps or 0)),
        "Lapses": max(0, int(card.lapses or 0)),
        "Due": due,
        "State": card_state(card),
    }
    if reading:
        card_part["Reading"] = reading
    if word_id is not None and word_id > 0 and reading_index is not None and 0 <= reading_index <= 255:
        card_part["WordId"] = int(word_id)
        card_part["ReadingIndex"] = int(reading_index)
    last_review_iso = _safe_iso(last_review)
    if last_review_iso:
        card_part["LastReview"] = last_review_iso

    logs = []
    rated = rated_reviews(revlog)
    for r, when in zip(rated, review_times(rated)):
        stamp = _safe_iso(when)
        if not stamp:
            continue
        duration = max(0, min(int(r.time or 0), 3_600_000))
        log: dict = {"Rating": r.ease, "ReviewDateTime": stamp, "ReviewDuration": duration}
        state = REVLOG_STATE.get(r.type)
        if state is not None:
            log["State"] = state
        logs.append(log)

    return {"Card": card_part, "ReviewLogs": logs}


def dedupe_payloads(entries: list[tuple[int, dict]]) -> tuple[list[tuple[int, dict]], dict[int, list[int]]]:
    best: dict[tuple, tuple[int, dict]] = {}
    folded: dict[tuple, list[int]] = {}
    for card_id, payload in entries:
        card_part = payload["Card"]
        wid = card_part.get("WordId")
        ridx = card_part.get("ReadingIndex")
        if wid is not None and ridx is not None:
            key: tuple = ("id", int(wid), int(ridx), card_part["Word"], card_part.get("Reading", ""))
        else:
            key = ("text", card_part["Word"], card_part.get("Reading", ""))
        current = best.get(key)
        if current is None:
            best[key] = (card_id, payload)
            continue
        if payload["Card"].get("LastReview", "") > current[1]["Card"].get("LastReview", ""):
            folded.setdefault(key, []).append(current[0])
            best[key] = (card_id, payload)
        else:
            folded.setdefault(key, []).append(card_id)
    return list(best.values()), {best[key][0]: ids for key, ids in folded.items()}


def iso_utc(dt: datetime) -> str:
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _safe_iso(epoch_seconds: float | None) -> str | None:
    if epoch_seconds is None:
        return None
    try:
        return iso_utc(datetime.fromtimestamp(epoch_seconds, tz=timezone.utc))
    except (OverflowError, OSError, ValueError):
        return None


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))
