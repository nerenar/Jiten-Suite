"""Per-profile atomic JSON cache and rolling daily/weekly delta snapshots for Jiten Coverage."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from ..anki_helpers import profile_slug as _profile_slug
from ..client import KnownWordAmounts, MediaDeck
from ..covers import write_atomic

MAX_HISTORY_DAYS = 35
WEEK_WINDOW_DAYS = 7


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def local_today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _parse_day(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def parse_iso_timestamp(value: str | None) -> float | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


@dataclass
class TabCache:
    decks: list[MediaDeck] = field(default_factory=list)
    total_items: int = 0
    sort_by: str = "totalCoverage"
    sort_order: str = ""
    fetched_at: str = ""
    stale: bool = False

    @property
    def has_more(self) -> bool:
        return self.total_items > len(self.decks)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "decks": [d.to_dict() for d in self.decks],
            "total_items": self.total_items,
            "sort_by": self.sort_by,
            "sort_order": self.sort_order,
            "fetched_at": self.fetched_at,
        }
        if self.stale:
            out["stale"] = True
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "TabCache":
        data = data or {}
        raw_decks = data.get("decks") or []
        decks = [MediaDeck.from_dict(item) for item in raw_decks if isinstance(item, dict)]
        return cls(
            decks=decks,
            total_items=max(len(decks), int(data.get("total_items") or len(decks))),
            sort_by=str(data.get("sort_by") or "totalCoverage"),
            sort_order=str(data.get("sort_order") or ""),
            fetched_at=str(data.get("fetched_at") or ""),
            stale=bool(data.get("stale", False)),
        )


@dataclass
class DaySnapshot:
    """Start-of-day baseline for one local calendar date."""

    date: str
    known_total: int | None = None
    decks: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "known_total": self.known_total,
            "decks": dict(self.decks),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "DaySnapshot | None":
        if not isinstance(data, dict) or not data.get("date"):
            return None
        known_raw = data.get("known_total")
        known_total = int(known_raw) if isinstance(known_raw, int) else None
        raw_decks = data.get("decks")
        decks: dict[str, float] = {}
        if isinstance(raw_decks, dict):
            for key, val in raw_decks.items():
                try:
                    decks[str(key)] = float(val)
                except (TypeError, ValueError):
                    pass
        return cls(date=str(data["date"]), known_total=known_total, decks=decks)


@dataclass
class CacheError:
    kind: str
    message: str
    at: str
    retry_until: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "message": self.message,
            "at": self.at,
            "retry_until": self.retry_until,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "CacheError | None":
        if not isinstance(data, dict) or not data.get("message"):
            return None
        try:
            retry_until = float(data.get("retry_until") or 0.0)
        except (TypeError, ValueError):
            retry_until = 0.0
        return cls(
            kind=str(data.get("kind") or "network"),
            message=str(data.get("message") or ""),
            at=str(data.get("at") or ""),
            retry_until=retry_until,
        )


@dataclass
class ProfileCache:
    account_key_id: str = ""
    known_words: KnownWordAmounts | None = None
    known_fetched_at: str = ""
    tabs: dict[str, TabCache] = field(default_factory=dict)
    history: dict[str, DaySnapshot] = field(default_factory=dict)
    last_error: CacheError | None = None

    def last_updated_at(self, tab: str) -> str:
        tab_cache = self.tabs.get(tab)
        if tab_cache and tab_cache.fetched_at:
            return tab_cache.fetched_at
        return self.known_fetched_at

    def is_known_stale(self, *, max_age_minutes: int, now: float | None = None) -> bool:
        if self.known_words is None or not self.known_fetched_at:
            return True
        if max_age_minutes <= 0:
            return False
        ts = parse_iso_timestamp(self.known_fetched_at)
        if ts is None:
            return True
        current = time.time() if now is None else now
        return (current - ts) >= max_age_minutes * 60

    def is_tab_stale(
        self,
        tab: str,
        *,
        sort_by: str,
        sort_order: str = "",
        max_age_minutes: int,
        now: float | None = None,
    ) -> bool:
        tab_cache = self.tabs.get(tab)
        if tab_cache is None or not tab_cache.fetched_at or tab_cache.stale:
            return True
        if tab != "in_anki":
            if tab_cache.sort_by != sort_by:
                return True
            if sort_order and tab_cache.sort_order and tab_cache.sort_order != sort_order:
                return True
            if sort_order and not tab_cache.sort_order:
                default_ord = "asc" if sort_by in ("title", "difficulty") else "desc"
                if sort_order != default_ord:
                    return True
        if max_age_minutes <= 0:
            return False
        ts = parse_iso_timestamp(tab_cache.fetched_at)
        if ts is None:
            return True
        current = time.time() if now is None else now
        return (current - ts) >= max_age_minutes * 60

    def _window_snapshot_with_days(
        self, today: str, days: int, predicate: Callable[[DaySnapshot], bool]
    ) -> tuple[DaySnapshot, int] | None:
        today_date = _parse_day(today)
        if today_date is None:
            return None
        target = today_date - timedelta(days=days)
        prior_days: list[tuple[date, DaySnapshot]] = []
        for day_str, snap in self.history.items():
            if not predicate(snap):
                continue
            parsed = _parse_day(day_str)
            if parsed is None or parsed >= today_date or parsed < target:
                continue
            prior_days.append((parsed, snap))
        if not prior_days:
            return None
        prior_days.sort(key=lambda pair: pair[0])
        snap_date, snap = prior_days[0]
        return snap, max(1, (today_date - snap_date).days)

    def _window_snapshot(self, today: str, days: int, predicate: Callable[[DaySnapshot], bool]) -> DaySnapshot | None:
        hit = self._window_snapshot_with_days(today, days, predicate)
        return hit[0] if hit is not None else None

    def deck_delta(self, deck: MediaDeck, today: str | None = None) -> float | None:
        """Change in total coverage (mature + young) since today's baseline."""
        day = today or local_today()
        snap = self.history.get(day)
        if snap is None:
            return None
        prev = snap.decks.get(str(deck.deck_id))
        if prev is None:
            return None
        diff = round(deck.total_coverage - prev, 2)
        return diff if abs(diff) >= 0.01 else 0.0

    def deck_week_delta_with_days(self, deck: MediaDeck, today: str | None = None) -> tuple[float, int] | None:
        """Change in total coverage over up to the past 7 days and the actual span in days."""
        day = today or local_today()
        did = str(deck.deck_id)
        hit = self._window_snapshot_with_days(day, WEEK_WINDOW_DAYS, lambda s: did in s.decks)
        if hit is None:
            return None
        snap, span_days = hit
        prev = snap.decks.get(did)
        if prev is None:
            return None
        diff = round(deck.total_coverage - prev, 2)
        return (diff if abs(diff) >= 0.01 else 0.0), span_days

    def deck_week_delta(self, deck: MediaDeck, today: str | None = None) -> float | None:
        """Change in total coverage over the past 7 days (or since earliest prior snapshot)."""
        hit = self.deck_week_delta_with_days(deck, today=today)
        return hit[0] if hit is not None else None

    def known_delta(self, today: str | None = None) -> int | None:
        day = today or local_today()
        snap = self.history.get(day)
        if snap is None or snap.known_total is None or self.known_words is None:
            return None
        return self.known_words.total_known - snap.known_total

    def known_week_delta_with_days(self, today: str | None = None) -> tuple[int, int] | None:
        day = today or local_today()
        hit = self._window_snapshot_with_days(day, WEEK_WINDOW_DAYS, lambda s: s.known_total is not None)
        if hit is None or self.known_words is None:
            return None
        snap, span_days = hit
        if snap.known_total is None:
            return None
        return (self.known_words.total_known - snap.known_total), span_days

    def known_week_delta(self, today: str | None = None) -> int | None:
        hit = self.known_week_delta_with_days(today=today)
        return hit[0] if hit is not None else None

    def _rebase_on_drops(
        self,
        *,
        decks: list[MediaDeck],
        known_words: KnownWordAmounts | None,
        prev_known_total: int | None,
        prev_deck_totals: dict[str, float],
    ) -> None:
        """Shifts saved baselines down when counts drop so deletions never create delta debt."""
        if known_words is not None:
            current_known = known_words.total_known
            if prev_known_total is not None and current_known < prev_known_total:
                drop = prev_known_total - current_known
                for snap in self.history.values():
                    if snap.known_total is not None:
                        snap.known_total = max(0, snap.known_total - drop)
            for snap in self.history.values():
                if snap.known_total is not None and snap.known_total > current_known:
                    snap.known_total = current_known
        for d in decks:
            did = str(d.deck_id)
            current_cov = d.total_coverage
            prev_cov = prev_deck_totals.get(did)
            if prev_cov is not None and current_cov < prev_cov:
                drop = prev_cov - current_cov
                for snap in self.history.values():
                    if did in snap.decks:
                        snap.decks[did] = max(0.0, round(snap.decks[did] - drop, 4))
            for snap in self.history.values():
                if did in snap.decks and snap.decks[did] > current_cov:
                    snap.decks[did] = current_cov

    def _record_baseline(
        self,
        *,
        decks: list[MediaDeck],
        known_words: KnownWordAmounts | None,
        day: str,
        prev_known_total: int | None,
        prev_deck_totals: dict[str, float],
    ) -> None:
        snap = self.history.get(day)
        if snap is None:
            base_decks: dict[str, float] = {}
            for d in decks:
                did = str(d.deck_id)
                base_decks[did] = prev_deck_totals.get(did, d.total_coverage)
            base_known = prev_known_total if self._known_total_is_recent(day) else None
            if base_known is None and known_words is not None:
                base_known = known_words.total_known
            self.history[day] = DaySnapshot(date=day, known_total=base_known, decks=base_decks)
        else:
            if snap.known_total is None and known_words is not None:
                snap.known_total = known_words.total_known
            for d in decks:
                snap.decks.setdefault(str(d.deck_id), d.total_coverage)
        self._rebase_on_drops(
            decks=decks,
            known_words=known_words,
            prev_known_total=prev_known_total,
            prev_deck_totals=prev_deck_totals,
        )
        self._prune_history(day)

    def _prune_history(self, today: str) -> None:
        today_date = _parse_day(today)
        if today_date is None:
            return
        cutoff = today_date - timedelta(days=MAX_HISTORY_DAYS)
        stale = [
            key
            for key in self.history
            if (parsed := _parse_day(key)) is not None and parsed < cutoff
        ]
        for key in stale:
            del self.history[key]

    def _known_total_is_recent(self, today: str) -> bool:
        """False when the saved known total is too old to be the baseline for today's change."""
        today_date, fetched_day = _parse_day(today), _parse_day(self.known_fetched_at[:10])
        return today_date is None or fetched_day is None or (today_date - fetched_day).days <= 2

    def _existing_deck_totals(self, today: str | None = None) -> dict[str, float]:
        today_date = _parse_day(today) if today else None
        totals: dict[str, float] = {}
        for existing_tab in sorted(self.tabs.values(), key=lambda t: t.fetched_at):
            if today_date is not None and existing_tab.fetched_at:
                fetched_day = _parse_day(existing_tab.fetched_at[:10])
                if fetched_day is not None and (today_date - fetched_day).days > 2:
                    continue
            for d in existing_tab.decks:
                totals[str(d.deck_id)] = d.total_coverage
        return totals

    def update_from_fetch(
        self,
        *,
        tab: str,
        decks: list[MediaDeck],
        total_items: int,
        sort_by: str,
        sort_order: str = "",
        known_words: KnownWordAmounts | None = None,
        fetched_at: str | None = None,
        today: str | None = None,
    ) -> None:
        """Applies fresh page-1 API data and maintains rolling daily/weekly baselines."""
        stamp = fetched_at or utc_now_iso()
        day = today or local_today()

        prev_known_total = self.known_words.total_known if self.known_words is not None else None
        prev_deck_totals = self._existing_deck_totals(day)
        self._record_baseline(
            decks=decks,
            known_words=known_words,
            day=day,
            prev_known_total=prev_known_total,
            prev_deck_totals=prev_deck_totals,
        )

        self.tabs[tab] = TabCache(
            decks=list(decks),
            total_items=max(len(decks), total_items),
            sort_by=sort_by,
            sort_order=sort_order,
            fetched_at=stamp,
        )
        if known_words is not None:
            self.known_words = known_words
            self.known_fetched_at = stamp
        self.last_error = None

    def invalidate_other_tabs(self, *, keep_tab: str) -> None:
        """Marks every cached tab except keep_tab stale so switching to it refreshes in the background."""
        for key, tab_cache in self.tabs.items():
            if key != keep_tab:
                tab_cache.stale = True

    def append_page(
        self,
        *,
        tab: str,
        decks: list[MediaDeck],
        total_items: int,
        sort_by: str,
        sort_order: str = "",
        today: str | None = None,
    ) -> int:
        """Appends a subsequent page of decks to an existing tab without duplicating IDs."""
        day = today or local_today()
        prev_known_total = self.known_words.total_known if self.known_words is not None else None
        prev_deck_totals = self._existing_deck_totals(day)
        self._record_baseline(
            decks=decks,
            known_words=None,
            day=day,
            prev_known_total=prev_known_total,
            prev_deck_totals=prev_deck_totals,
        )

        existing = self.tabs.get(tab)
        if existing is None or existing.sort_by != sort_by or (sort_order and existing.sort_order and existing.sort_order != sort_order):
            self.tabs[tab] = TabCache(
                decks=list(decks),
                total_items=max(len(decks), total_items),
                sort_by=sort_by,
                sort_order=sort_order,
                fetched_at=utc_now_iso(),
            )
            return len(decks)

        seen = {d.deck_id for d in existing.decks}
        added = 0
        for d in decks:
            if d.deck_id not in seen:
                seen.add(d.deck_id)
                existing.decks.append(d)
                added += 1
        existing.total_items = max(len(existing.decks), total_items)
        if not existing.fetched_at:
            existing.fetched_at = utc_now_iso()
        self.last_error = None
        return added

    def has_data(self) -> bool:
        """True once Jiten has answered for this account."""
        return self.known_words is not None or bool(self.history) or any(tab.decks for tab in self.tabs.values())

    def clear_history(self) -> None:
        """Clears saved daily/weekly baseline snapshots while keeping cached deck lists."""
        self.history.clear()

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "account_key_id": self.account_key_id,
            "known_words": self.known_words.to_dict() if self.known_words is not None else None,
            "known_fetched_at": self.known_fetched_at,
            "tabs": {name: tab.to_dict() for name, tab in self.tabs.items()},
            "history": {day: snap.to_dict() for day, snap in sorted(self.history.items())},
            "last_error": self.last_error.to_dict() if self.last_error is not None else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ProfileCache":
        if not isinstance(data, dict):
            return cls()
        raw_known = data.get("known_words")
        known_words = KnownWordAmounts.from_dict(raw_known) if isinstance(raw_known, dict) else None
        raw_tabs = data.get("tabs")
        tabs: dict[str, TabCache] = {}
        if isinstance(raw_tabs, dict):
            for name, entry in raw_tabs.items():
                if isinstance(name, str) and isinstance(entry, dict):
                    tabs[name] = TabCache.from_dict(entry)

        history: dict[str, DaySnapshot] = {}
        raw_history = data.get("history")
        if isinstance(raw_history, dict):
            for day, entry in raw_history.items():
                snap = DaySnapshot.from_dict(entry)
                if snap is not None:
                    history[snap.date] = snap
        return cls(
            account_key_id=str(data.get("account_key_id") or ""),
            known_words=known_words,
            known_fetched_at=str(data.get("known_fetched_at") or ""),
            tabs=tabs,
            history=history,
            last_error=CacheError.from_dict(data.get("last_error")),
        )


class CacheStore:
    """Persists one ProfileCache file per Anki profile inside user_files/."""

    def __init__(self, root_dir: str):
        self.root_dir = root_dir
        self._unsaved: dict[str, dict[str, Any]] = {}  # {path: data} of an account that has only failed so far.

    def _path(self, profile_name: str) -> str:
        return os.path.join(self.root_dir, f"coverage_cache_{_profile_slug(profile_name)}.json")

    @staticmethod
    def _read(path: str) -> dict[str, Any]:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                parsed = json.load(handle)
        except (OSError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def load(self, profile_name: str, account_key_id: str) -> ProfileCache:
        path = self._path(profile_name)
        for data in (self._read(path), self._unsaved.get(path) or {}):
            if str(data.get("account_key_id") or "") == account_key_id:
                return ProfileCache.from_dict(data)
        return ProfileCache(account_key_id=account_key_id)

    def save(self, profile_name: str, cache: ProfileCache) -> None:
        """Saves the cache, but never replaces another account's data with an empty one.

        A mistyped API key looks like a new account, and its error would otherwise wipe the saved history.
        """
        path = self._path(profile_name)
        data = cache.to_dict()
        if not cache.has_data():
            saved = ProfileCache.from_dict(self._read(path))
            if saved.account_key_id != cache.account_key_id and saved.has_data():
                self._unsaved[path] = data
                return
        self._unsaved.pop(path, None)
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        write_atomic(path, payload)
