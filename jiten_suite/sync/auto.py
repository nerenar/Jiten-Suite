"""Automatic push scheduling: after reviews, after Anki syncs, and on profile open."""

from __future__ import annotations

import time
from typing import Callable

from ..settings import Settings
from .snapshot import SnapshotStore
from .sync import PushResult, SyncRunner

CATCH_UP_DELAY_MS = 5000
REVIEW_END_DELAY_MS = 2000
DEFAULT_RATE_LIMIT_PAUSE = 300
BACKOFF_START = 300
BACKOFF_MAX = 900
BACKOFF_KINDS = {"server", "network", "bad_request", "internal", "config"}


class AutoSync:
    def __init__(
        self,
        runner: SyncRunner,
        get_settings: Callable[[], Settings],
        store: SnapshotStore,
        get_profile_name: Callable[[], str],
        schedule: Callable[[int, Callable[[], None]], None],
        now: Callable[[], float] = time.time,
        anki_closing: Callable[[], bool] = lambda: False,
        before_start: Callable[[], None] | None = None,
    ):
        self.runner = runner
        self.get_settings = get_settings
        self.store = store
        self.get_profile_name = get_profile_name
        self.schedule = schedule
        self.now = now
        self.anki_closing = anki_closing
        self.before_start = before_start
        self.anki_syncing = False
        self.closing = False
        self.in_review = False
        self._review_seq = 0

    def sync_will_start(self) -> None:
        self.anki_syncing = True
        self._review_seq += 1
        if self.closing and not self.anki_closing():
            self.closing = False  # cancelled close: closing sync only runs with main window disabled

    def user_pushed(self) -> None:
        self._review_seq += 1
        if not self.anki_closing():
            self.closing = False

    def settings_saved(self) -> None:
        state = self.state()
        had_retry = state.pop("retry_after", None) is not None
        had_failures = state.pop("failures", None) is not None
        if had_retry or had_failures:
            self._save(state)

    def sync_did_finish(self) -> None:
        self.anki_syncing = False
        self.trigger()

    def state_did_change(self, new_state: str, old_state: str) -> None:
        if self.closing and not self.anki_closing():
            self.closing = False
        self.in_review = new_state == "review"
        if new_state == "review":
            self._review_seq += 1
            return
        if old_state == "review" and not self.closing and not self.anki_closing():
            self._review_seq += 1
            seq = self._review_seq
            self.schedule(REVIEW_END_DELAY_MS, lambda: self._after_review(seq))

    def reset_for_profile(self) -> None:
        self.closing = False
        self.anki_syncing = False
        self.in_review = False
        self._review_seq += 1

    def profile_did_open(self) -> None:
        self.reset_for_profile()
        seq = self._review_seq
        self.schedule(CATCH_UP_DELAY_MS, lambda: self._catch_up(seq))

    def profile_will_close(self) -> None:
        self.closing = True
        self.in_review = False
        self._review_seq += 1

    def _catch_up(self, seq: int) -> None:
        if seq != self._review_seq or self.anki_syncing:
            return
        self.trigger()

    def _after_review(self, seq: int) -> None:
        if seq != self._review_seq or self.in_review or self.anki_syncing:
            return
        self.trigger()

    def should_continue(self) -> bool:
        return not self.closing and not self.anki_closing()

    def trigger(self) -> bool:
        if self.closing or self.anki_closing():
            return False
        settings = self.get_settings()
        if (
            not settings.setup_done
            or not settings.sync_enabled
            or not settings.auto_sync
            or not settings.api_key
            or not settings.decks
        ):
            return False
        state = self.state()
        if state.get("paused_key") and state["paused_key"] == settings.account_key_id:
            return False
        if state.get("retry_after", 0) > self.now():
            return False
        if self.before_start is not None:
            self.before_start()
            settings = self.get_settings()
            if (
                not settings.setup_done
                or not settings.sync_enabled
                or not settings.auto_sync
                or not settings.api_key
                or not settings.decks
            ):
                return False
        return self.runner.start(full=False, automatic=True)

    def on_finished(self, result: PushResult) -> None:
        profile = result.profile_name or self.get_profile_name()
        state = self.store.get_meta(self._state_key(profile))
        if result.error_kind == "auth":
            state["paused_key"] = result.key_id or self.get_settings().account_key_id
        elif result.error_kind == "rate_limited":
            state["retry_after"] = self.now() + (result.retry_after or DEFAULT_RATE_LIMIT_PAUSE)
        elif result.error_kind in BACKOFF_KINDS:
            failures = int(state.get("failures", 0)) + 1
            state["failures"] = failures
            state["retry_after"] = self.now() + min(BACKOFF_MAX, BACKOFF_START * 2 ** min(failures - 1, 10))
        elif result.ok:
            state.pop("paused_key", None)
            state.pop("retry_after", None)
            state.pop("failures", None)
        self.store.set_meta(self._state_key(profile), state)

    def status(self) -> dict:
        settings = self.get_settings()
        state = self.state()
        paused = bool(state.get("paused_key")) and state["paused_key"] == settings.account_key_id
        retry_after = state.get("retry_after", 0)
        return {
            "enabled": settings.sync_enabled and settings.auto_sync,
            "paused_for_key": paused,
            "retry_after": retry_after if retry_after > self.now() else 0,
            "failures": int(state.get("failures", 0)),
        }

    def state(self) -> dict:
        return self.store.get_meta(self._state_key())

    def _save(self, state: dict) -> None:
        self.store.set_meta(self._state_key(), state)

    def _state_key(self, profile: str | None = None) -> str:
        return f"{profile or self.get_profile_name()}|auto"
