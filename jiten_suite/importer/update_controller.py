"""Deck update orchestration for the Jiten Deck Importer module."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import time
from typing import TYPE_CHECKING, Any, Callable

from aqt.operations import QueryOp

from ..client import JitenClient, JitenError, MediaDeck, fetch_media_decks_batch
from ..coverage.cache import utc_now_iso
from ..imported_decks import ImportedDeckLink
from ..settings import Settings
from .importer import IMPORT_UNDO_NAME
from .updater import (
    DeckUpdatePlan,
    DeckUpdateResult,
    apply_deck_update,
    apply_deck_updates,
    merge_link_after_update,
    plan_deck_update,
    read_apkg_notes,
)

if TYPE_CHECKING:
    from .controller import ImporterController


UPDATE_CHECK_INTERVAL_SECONDS = 6 * 3600
STUDY_UPDATE_CHECK_INTERVAL_SECONDS = 120
UPDATE_CHECK_STARTUP_DELAY_MS = 8000
STUDY_UPDATE_STARTUP_DELAY_MS = 1000
MAX_BG_UPDATE_CHECKS = 50

UpdateSignature = tuple[str, int, int, int]


# Undo steps that also change saved deck links.
_LINK_CHANGED = "This deck's link to Jiten has changed. Close this window and open Update again."
_LINK_UNDO_NAMES = ("Jiten: Update ", IMPORT_UNDO_NAME)


@dataclass
class _LinkChange:
    step: int
    links: list[tuple[ImportedDeckLink | None, ImportedDeckLink]]  # (before, after); None if there was no link
    note_id: int
    added: bool
    undone: bool = False


@dataclass(frozen=True)
class _CachedDeckState:
    deck: MediaDeck | None
    has_counts: bool
    unique_word_count: int
    children_deck_count: int
    title: str
    has_badge: bool
    change_label: str


def _update_signature(link: ImportedDeckLink, deck: MediaDeck) -> UpdateSignature:
    if link.is_study_deck:
        return ("study", int(link.study_deck_id or 0), int(deck.unique_word_count or 0), 0)
    return (
        "media",
        link.jiten_deck_id,
        int(deck.unique_word_count or 0),
        int(deck.children_deck_count or 0),
    )


def _link_signature(link: ImportedDeckLink) -> UpdateSignature:
    if link.is_study_deck:
        return ("study", int(link.study_deck_id or 0), link.jiten_unique_word_count, 0)
    return ("media", link.jiten_deck_id, link.jiten_unique_word_count, link.jiten_children_count)


def _pending_key(link: ImportedDeckLink, deck: MediaDeck) -> tuple[str, int]:
    if link.is_study_deck:
        return ("study", int(link.study_deck_id or 0))
    return ("media", int(deck.deck_id))


def _format_update_counts(total_added: int, total_removed: int) -> list[str]:
    parts: list[str] = []
    if total_added:
        parts.append(f"{total_added:,} {'note' if total_added == 1 else 'notes'} added")
    if total_removed:
        parts.append(f"{total_removed:,} untouched new {'note' if total_removed == 1 else 'notes'} removed")
    return parts


def _download_deck_notes(client: JitenClient, link: ImportedDeckLink, payload: dict[str, Any]) -> list[Any]:
    if link.is_study_deck:
        raw = client.download_study_deck(int(link.study_deck_id or 0), payload)
    else:
        raw = client.download_deck(link.jiten_deck_id, payload)
    return read_apkg_notes(raw)


class DeckUpdateController:
    """Manages linked deck update checks, auto-updates, update dialogs, and undo/redo tracking."""

    def __init__(self, host: ImporterController):
        self.host = host
        self.link_changes: deque[_LinkChange] = deque(maxlen=30)
        self.update_dialog: Any = None
        self.update_check_inflight: bool = False
        self.study_update_check_inflight: bool = False
        self._study_poll_seq: int = 0
        self.study_startup_pending: bool = False
        self.polled_decks: dict[int, MediaDeck] = {}
        self.polled_study_decks: dict[int, MediaDeck] = {}
        self.pending_auto_update: dict[tuple[str, int], MediaDeck] = {}
        self.auto_update_attempted: set[UpdateSignature] = set()

    def reset_state(self) -> None:
        self.link_changes.clear()
        self.update_check_inflight = False
        self.study_update_check_inflight = False
        self._study_poll_seq += 1
        self.study_startup_pending = False
        self.polled_decks.clear()
        self.polled_study_decks.clear()
        self.pending_auto_update.clear()
        self.auto_update_attempted.clear()

    def on_account_changed(self) -> None:
        self._study_poll_seq += 1
        self.study_update_check_inflight = False
        self.polled_study_decks.clear()
        self.pending_auto_update = {
            k: v for k, v in self.pending_auto_update.items() if k[0] != "study"
        }
        self.auto_update_attempted.clear()

    def close_dialog(self) -> None:
        if self.update_dialog is not None:
            try:
                self.update_dialog.close()
            except RuntimeError:
                pass
            self.update_dialog = None

    def _dialog_closed(self, _result: int) -> None:
        self.update_dialog = None

    def _prepare_update_dialog(
        self,
        *,
        target_anki_deck_id: int | None = None,
        notify_when_busy: bool = False,
    ) -> bool:
        """Closes any idle update dialog or focuses a matching/busy one. Returns True if caller may open a new dialog."""
        if self.update_dialog is None:
            return True
        try:
            if target_anki_deck_id is not None:
                existing_link = getattr(self.update_dialog, "_link", None)
                if existing_link is not None and existing_link.anki_deck_id == target_anki_deck_id:
                    self.update_dialog.raise_()
                    self.update_dialog.activateWindow()
                    return False
            if not getattr(self.update_dialog, "_busy", False):
                self.update_dialog.close()
                self.update_dialog = None
                return True
            self.update_dialog.raise_()
            self.update_dialog.activateWindow()
            if notify_when_busy and self.host.notify is not None:
                self.host.notify("Wait for the current deck update to finish first.", 3500)
            return False
        except RuntimeError:
            self.update_dialog = None
            return True

    def on_updates_disabled(self, was_enabled: bool) -> None:
        self.pending_auto_update.clear()
        self.close_dialog()
        if was_enabled and self.host.on_link_updated is not None:
            self.host.on_link_updated()

    def on_settings_updated(self, previous: Settings, settings: Settings) -> None:
        if not settings.importer.auto_update_linked_decks:
            self.pending_auto_update.clear()
        if not self.coverage_handles_in_anki(settings):
            self.maybe_check_updates_in_background()
        elif (
            settings.importer.auto_update_linked_decks
            and not previous.importer.auto_update_linked_decks
            and self.host.get_cached_coverage_deck is not None
            and self.host.imported_store is not None
            and self.host.get_profile_name is not None
        ):
            col = getattr(self.host.mw, "col", None)
            if col is not None:
                cached: dict[int, MediaDeck] = {}
                for link in self.host.imported_store.live_links(self.host.get_profile_name(), col):
                    if link.is_study_deck:
                        continue
                    deck = self.host.get_cached_coverage_deck(link.jiten_deck_id)
                    if deck is not None:
                        cached[deck.deck_id] = deck
                if cached:
                    self.maybe_auto_update_decks(cached)
        if settings.importer.auto_update_linked_decks and not previous.importer.auto_update_linked_decks:
            self.maybe_check_study_updates_in_background(force=True)
        elif not previous.importer.enable_deck_updates and settings.importer.enable_deck_updates:
            self.maybe_check_study_updates_in_background(force=True)

    def coverage_handles_in_anki(self, settings: Settings) -> bool:
        """True when Jiten Coverage is already fetching In Anki deck details on startup."""
        cov = settings.coverage
        return bool(
            cov.enabled
            and not cov.collapsed
            and "in_anki" in cov.enabled_tabs
            and cov.default_tab == "in_anki"
            and cov.auto_refresh_minutes > 0
            and settings.api_key.strip()
        )

    def has_cached_update_for_anki_deck(self, anki_deck_id: int) -> bool:
        """Returns True if Importer's fallback update cache shows an update for anki_deck_id."""
        if self.host.imported_store is None or self.host.get_profile_name is None or self.host.anki_closing():
            return False
        settings = self.host.get_settings()
        if not settings.setup_done or not settings.importer.enabled or not settings.importer.enable_deck_updates:
            return False
        col = getattr(self.host.mw, "col", None)
        profile = self.host.get_profile_name()
        link = self.host.imported_store.find_by_anki_deck(profile, int(anki_deck_id), col)
        if link is None or not link.has_saved_options or link.ignore_updates:
            return False
        if link.is_study_deck:
            sid = int(link.study_deck_id or 0)
            polled_study = self.polled_study_decks.get(sid)
            if polled_study is not None:
                if polled_study.building:
                    return False
                return link.has_update(polled_study.unique_word_count, 0)
            _ts, remote_study = self.host.imported_store.load_study_update_cache(profile)
            total = remote_study.get(sid)
            return total is not None and link.has_update(total, 0)
        polled = self.polled_decks.get(link.jiten_deck_id)
        if polled is not None:
            return link.has_update(polled.unique_word_count, polled.children_deck_count)
        _ts, remote_counts = self.host.imported_store.load_update_cache(profile)
        pair = remote_counts.get(link.jiten_deck_id)
        return pair is not None and link.has_update(pair[0], pair[1])

    def maybe_check_study_updates_in_background(self, *, force: bool = False) -> None:
        """Lightweight read-only update check for linked Study Decks via 1 GET /api/srs/study-decks."""
        if (
            self.study_update_check_inflight
            or self.host.anki_closing()
            or self.host.anki_syncing()
            or self.host.imported_store is None
            or self.host.get_profile_name is None
        ):
            return
        settings = self.host.get_settings()
        if (
            not settings.setup_done
            or not settings.importer.enabled
            or not settings.importer.enable_deck_updates
            or not settings.api_key.strip()
        ):
            return
        if self.host.check_rate_limit("fixed") is not None:
            return
        col = getattr(self.host.mw, "col", None)
        if col is None:
            return
        profile = self.host.get_profile_name()
        eligible = [
            link
            for link in self.host.imported_store.live_links(profile, col)
            if link.is_study_deck and link.has_saved_options and not link.ignore_updates
        ]
        if not eligible:
            return

        now = time.time()
        last_checked, existing_remote = self.host.imported_store.load_study_update_cache(profile)
        if not force and last_checked > 0 and (now - last_checked) < STUDY_UPDATE_CHECK_INTERVAL_SECONDS:
            return

        gen = self.host.get_profile_gen()
        account = settings.account_key_id
        client = self.host.make_client(settings)
        wanted_ids = {int(link.study_deck_id or 0) for link in eligible if (link.study_deck_id or 0) > 0}
        self._study_poll_seq += 1
        poll_seq = self._study_poll_seq
        self.study_startup_pending = False
        self.study_update_check_inflight = True

        def fetch() -> dict[int, MediaDeck]:
            page = client.study_decks()
            found: dict[int, MediaDeck] = {}
            for deck in page.decks:
                sid = int(deck.study_deck_id or 0)
                if sid in wanted_ids and not deck.building:
                    found[sid] = deck
            return found

        def ok(found: dict[int, MediaDeck]) -> None:
            if gen != self.host.get_profile_gen() or self.host.anki_closing() or poll_seq != self._study_poll_seq:
                return
            self.study_update_check_inflight = False
            cur_settings = self.host.get_settings()
            if (
                cur_settings.account_key_id != account
                or not cur_settings.setup_done
                or not cur_settings.importer.enabled
                or not cur_settings.importer.enable_deck_updates
            ):
                return
            self.polled_study_decks.update(found)
            merged_counts = dict(existing_remote)
            for sid, deck in found.items():
                merged_counts[sid] = max(0, int(deck.unique_word_count or 0))
            if self.host.imported_store is not None:
                try:
                    self.host.imported_store.save_study_update_cache(profile, time.time(), merged_counts)
                except OSError:
                    pass
                # For legacy Study Deck links with baseline 0 when auto-update is off, seed baseline
                # quietly if total word count matches our imported note count.
                if not cur_settings.importer.auto_update_linked_decks:
                    cur_col = getattr(self.host.mw, "col", None)
                    for link in self.host.imported_store.live_links(profile, cur_col):
                        if not link.needs_study_baseline:
                            continue
                        deck = found.get(int(link.study_deck_id or 0))
                        if deck is None or deck.unique_word_count <= 0:
                            continue
                        if deck.unique_word_count == len(link.imported_note_ids):
                            seeded = replace(link, jiten_unique_word_count=int(deck.unique_word_count))
                            try:
                                self.host.imported_store.update_link(profile, seeded)
                            except OSError:
                                pass
            if found:
                if self.host.on_link_updated is not None:
                    self.host.on_link_updated()
                self.maybe_auto_update_decks({}, study_decks_by_id=found)

        def fail(error: Exception) -> None:
            if gen != self.host.get_profile_gen() or self.host.anki_closing() or poll_seq != self._study_poll_seq:
                return
            self.study_update_check_inflight = False
            if self.host.get_settings().account_key_id != account:
                return
            self.host.record_rate_error("fixed", account, error)

        self.host.run_background(fetch, ok, fail)

    def maybe_check_updates_in_background(self, *, force: bool = False) -> None:
        """Lightweight read-only update check (at most once per 6h) when Coverage In Anki is off."""
        if (
            self.update_check_inflight
            or self.host.anki_closing()
            or self.host.imported_store is None
            or self.host.get_profile_name is None
        ):
            return
        settings = self.host.get_settings()
        if not settings.setup_done or not settings.importer.enabled or not settings.importer.enable_deck_updates:
            return
        if not force and self.coverage_handles_in_anki(settings):
            return
        if self.host.check_rate_limit("fixed") is not None:
            return
        col = getattr(self.host.mw, "col", None)
        if col is None:
            return
        profile = self.host.get_profile_name()
        eligible = [
            link
            for link in self.host.imported_store.live_links(profile, col)
            if not link.is_study_deck and link.has_saved_options and not link.ignore_updates
        ][:MAX_BG_UPDATE_CHECKS]
        if not eligible:
            return

        now = time.time()
        last_checked, existing_remote = self.host.imported_store.load_update_cache(profile)
        if not force and last_checked > 0 and (now - last_checked) < UPDATE_CHECK_INTERVAL_SECONDS:
            return

        gen = self.host.get_profile_gen()
        client = self.host.make_client(settings)
        deck_ids = list(dict.fromkeys(link.jiten_deck_id for link in eligible if link.jiten_deck_id > 0))
        known_subdeck_ids = {link.jiten_deck_id for link in eligible if link.parent_jiten_deck_id}
        self.update_check_inflight = True

        def fetch() -> dict[int, MediaDeck]:
            found = fetch_media_decks_batch(client, deck_ids, known_subdeck_ids=known_subdeck_ids)
            for did in deck_ids:
                if did in found:
                    continue
                try:
                    detail = client.deck_detail(did)
                except JitenError as err:
                    if err.kind in ("auth", "rate_limited", "config", "network", "server"):
                        raise
                    continue
                found[did] = detail.main_deck
            return found

        def ok(found: dict[int, MediaDeck]) -> None:
            if gen != self.host.get_profile_gen() or self.host.anki_closing():
                return
            self.update_check_inflight = False
            self.polled_decks.update(found)
            merged_counts = dict(existing_remote)
            for did, deck in found.items():
                merged_counts[did] = (int(deck.unique_word_count or 0), int(deck.children_deck_count or 0))
            if self.host.imported_store is not None:
                try:
                    self.host.imported_store.save_update_cache(profile, time.time(), merged_counts)
                except OSError:
                    pass
            if found:
                if self.host.on_link_updated is not None:
                    self.host.on_link_updated()
                self.maybe_auto_update_decks(found)

        def fail(error: Exception) -> None:
            if gen != self.host.get_profile_gen() or self.host.anki_closing():
                return
            self.update_check_inflight = False
            self.host.record_rate_error("fixed", settings.account_key_id, error)

        self.host.run_background(fetch, ok, fail)

    def _drain_pending_auto_updates(self) -> None:
        if not self.pending_auto_update:
            return
        queued = dict(self.pending_auto_update)
        self.pending_auto_update.clear()
        media_queued = {did: deck for (kind, did), deck in queued.items() if kind == "media"}
        study_queued = {sid: deck for (kind, sid), deck in queued.items() if kind == "study"}
        self.maybe_auto_update_decks(media_queued, study_decks_by_id=study_queued)

    def on_state_change(self, new_state: str, _old_state: str) -> None:
        """Runs deferred automatic deck updates once the user returns to the main deck screen."""
        if new_state == "deckBrowser":
            self._drain_pending_auto_updates()

    def on_anki_sync_finished(self) -> None:
        if self.host.anki_closing() or self.host.anki_syncing():
            return
        if getattr(self.host.mw, "state", None) == "deckBrowser":
            self._drain_pending_auto_updates()
        self.maybe_check_study_updates_in_background(force=self.study_startup_pending)

    def schedule_startup_checks(self) -> None:
        settings = self.host.get_settings()
        if self.host.schedule is not None and settings.setup_done and settings.importer.enabled:
            scheduled_gen = self.host.get_profile_gen()
            self.study_startup_pending = True

            def _run_study_startup_check() -> None:
                if scheduled_gen != self.host.get_profile_gen():
                    return
                self.maybe_check_study_updates_in_background(force=True)

            def _run_media_startup_check() -> None:
                if scheduled_gen != self.host.get_profile_gen():
                    return
                if not self.coverage_handles_in_anki(self.host.get_settings()):
                    self.maybe_check_updates_in_background()

            self.host.schedule(STUDY_UPDATE_STARTUP_DELAY_MS, _run_study_startup_check)
            self.host.schedule(UPDATE_CHECK_STARTUP_DELAY_MS, _run_media_startup_check)

    def _links_unchanged(self, profile: str, links: list[ImportedDeckLink]) -> bool:
        store = self.host.imported_store
        return store is not None and all(store.is_linked(profile, link) for link in links)

    def save_update(
        self,
        profile: str,
        before: ImportedDeckLink,
        after: ImportedDeckLink,
        result: DeckUpdateResult,
        *,
        notify_error: bool = True,
    ) -> bool:
        if self.host.imported_store is None:
            return False
        try:
            if not self.host.imported_store.update_link(profile, after):
                return False
        except OSError as err:
            if notify_error and self.host.notify is not None:
                self.host.notify(f"Deck updated in Anki, but could not save Jiten link state: {err}", 8000)
            return False
        changed = result.added_note_ids or result.removed_note_ids
        if changed:
            self._track_link_change(before, after, changed[0], added=bool(result.added_note_ids))
        return True

    def track_import(self, before: ImportedDeckLink | None, after: ImportedDeckLink, note_id: int) -> None:
        """Lets undoing an import also undo its link, which matters when the Anki deck stays behind."""
        self._track_link_change(before, after, note_id, added=True)

    def _track_link_change(
        self,
        before: ImportedDeckLink | None,
        after: ImportedDeckLink,
        note_id: int,
        *,
        added: bool,
    ) -> None:
        status = self.host.mw.col.undo_status()
        if not status.undo.startswith(_LINK_UNDO_NAMES):
            return
        # Anki merges a multi-deck update into one step.
        if not self.link_changes or self.link_changes[-1].step != status.last_step:
            self.link_changes.append(_LinkChange(status.last_step, [], note_id, added))
        self.link_changes[-1].links.append((before, after))

    def _record_applied_update(
        self,
        profile: str,
        before: ImportedDeckLink,
        result: DeckUpdateResult,
        *,
        unique_word_count: int | None,
        word_count: int | None = None,
        children_deck_count: int | None,
        imported_at: str,
        download_payload: dict[str, Any] | None = None,
        notify_error: bool = True,
    ) -> tuple[ImportedDeckLink, bool]:
        updated_link = merge_link_after_update(
            before,
            result,
            unique_word_count=unique_word_count,
            word_count=word_count,
            children_deck_count=children_deck_count,
            imported_at=imported_at,
            download_payload=download_payload,
        )
        if not self.save_update(profile, before, updated_link, result, notify_error=notify_error):
            return before, False
        return updated_link, True

    def _persist_link_change(
        self,
        profile: str,
        before: ImportedDeckLink,
        updated: ImportedDeckLink,
        *,
        notify_changed: bool = True,
    ) -> tuple[ImportedDeckLink, bool]:
        if self.host.imported_store is None:
            return before, False
        try:
            if not self.host.imported_store.update_link(profile, updated):
                if notify_changed and self.host.notify is not None:
                    self.host.notify(_LINK_CHANGED, 5000)
                return before, False
        except OSError as err:
            if self.host.notify is not None:
                self.host.notify(f"Could not save Jiten deck link changes: {err}", 7000)
            return before, False
        if notify_changed and self.host.on_link_updated is not None:
            self.host.on_link_updated()
        return updated, True

    def _advance_unchanged_baseline(
        self,
        profile: str,
        link: ImportedDeckLink,
        unique_word_count: int | None,
        children_deck_count: int | None,
        *,
        word_count: int | None = None,
    ) -> ImportedDeckLink:
        synced = replace(
            link,
            jiten_unique_word_count=(
                unique_word_count if unique_word_count is not None else link.jiten_unique_word_count
            ),
            jiten_word_count=(
                0
                if link.is_study_deck
                else (int(word_count) if (word_count is not None and int(word_count) > 0) else link.jiten_word_count)
            ),
            jiten_children_count=(
                children_deck_count if children_deck_count is not None else link.jiten_children_count
            ),
            dismissed_unique_word_count=None,
            dismissed_children_count=None,
        )
        saved_link, _ok = self._persist_link_change(profile, link, synced)
        return saved_link

    def _dismiss_link_update(
        self,
        profile: str,
        link: ImportedDeckLink,
        unique_word_count: int | None,
        children_deck_count: int | None,
        *,
        notify_changed: bool = True,
    ) -> ImportedDeckLink:
        skipped = replace(
            link,
            dismissed_unique_word_count=(
                unique_word_count if unique_word_count is not None else link.jiten_unique_word_count
            ),
            dismissed_children_count=(
                children_deck_count if children_deck_count is not None else link.jiten_children_count
            ),
        )
        saved_link, _ok = self._persist_link_change(profile, link, skipped, notify_changed=notify_changed)
        return saved_link

    def _set_link_notetype(
        self,
        profile: str,
        link: ImportedDeckLink,
        notetype_id: int | None,
        field_map: dict[str, str],
    ) -> tuple[ImportedDeckLink, bool]:
        if notetype_id and notetype_id > 0 and field_map:
            updated = replace(link, target_notetype_id=int(notetype_id), field_map=dict(field_map))
        else:
            updated = replace(link, target_notetype_id=None, field_map={})
        saved_link, ok = self._persist_link_change(profile, link, updated, notify_changed=False)
        if not ok:
            return link, False
        if notetype_id and notetype_id > 0 and field_map:
            self.host.save_custom_notetype_map(int(notetype_id), field_map)
            self.host.register_synced_custom_notetype(
                saved_link.anki_deck_id,
                saved_link.anki_deck_name,
                int(notetype_id),
                field_map,
            )
        if self.host.on_link_updated is not None:
            self.host.on_link_updated()
        return saved_link, True

    def _prune_stale_attempts(self, sig: UpdateSignature) -> None:
        # Clear older signatures for this deck (e.g. 1 -> 3 -> 2 -> 3) while keeping
        # the current sig so an immediate Ctrl+Z Undo isn't immediately re-applied.
        self.auto_update_attempted = {
            s for s in self.auto_update_attempted if not (s[0] == sig[0] and s[1] == sig[1] and s != sig)
        }

    def on_undo(self, out: Any) -> None:
        if not out.operation.startswith(_LINK_UNDO_NAMES):
            return
        for change in self.link_changes:
            if change.step == out.counter and not change.undone:
                self._restore_links(change, undo=True)

    def on_operation_did_execute(self, changes: Any) -> None:
        # Anki has no dedicated Redo hook. Check one affected note per undone update
        # so an unrelated operation cannot restore a link just because labels match.
        if not getattr(changes, "note", False) or not any(c.undone for c in self.link_changes):
            return
        col = self.host.mw.col
        status = col.undo_status()
        if status.undo.startswith(_LINK_UNDO_NAMES):
            for change in self.link_changes:
                if not change.undone:
                    continue
                present = bool(col.db.scalar("select 1 from notes where id=?", change.note_id))
                if present == change.added:
                    self._restore_links(change, undo=False)
                    change.step = status.last_step
        if not status.redo:
            self.link_changes = deque(
                (c for c in self.link_changes if not c.undone), maxlen=self.link_changes.maxlen
            )

    def _restore_links(self, change: _LinkChange, *, undo: bool) -> None:
        if self.host.imported_store is None or self.host.get_profile_name is None:
            return
        profile = self.host.get_profile_name()
        links = self.host.imported_store.load(profile)
        for before, after in change.links:
            if before is None and not undo:
                if self.host.imported_store.replaced_by(profile, after) is None:
                    links.insert(0, after)
                continue
            expected, target = (after, before) if undo else (before, after)
            idx = next((i for i, link in enumerate(links) if link.anki_deck_id == expected.anki_deck_id), None)
            if idx is None or links[idx] != expected:
                continue  # Never recreate a removed link or overwrite a newer one.
            if target is None:
                del links[idx]
            else:
                links[idx] = target
            if undo:
                self.auto_update_attempted.add(_link_signature(after))
        self.host.imported_store.save(profile, links)
        change.undone = undo
        if self.host.on_link_updated is not None:
            self.host.on_link_updated()

    def _should_defer_auto_update(self) -> bool:
        return (
            getattr(self.host.mw, "state", None) != "deckBrowser"
            or self.host.anki_syncing()
            or self.host.has_open_importer_dialog()
            or self.update_dialog is not None
        )

    def maybe_auto_update_decks(
        self,
        decks_by_id: dict[int, MediaDeck],
        *,
        study_decks_by_id: dict[int, MediaDeck] | None = None,
    ) -> None:
        """Automatically updates eligible linked decks when opt-in auto-update is enabled on deckBrowser."""
        study_map = study_decks_by_id or {}
        if (
            (not decks_by_id and not study_map)
            or self.host.anki_closing()
            or self.host.imported_store is None
            or self.host.get_profile_name is None
        ):
            return
        settings = self.host.get_settings()
        if (
            not settings.setup_done
            or not settings.importer.enabled
            or not settings.importer.enable_deck_updates
            or not settings.importer.auto_update_linked_decks
        ):
            return
        col = getattr(self.host.mw, "col", None)
        if col is None:
            return
        profile = self.host.get_profile_name()
        eligible: list[tuple[ImportedDeckLink, MediaDeck]] = []
        for link in self.host.imported_store.live_links(profile, col):
            if not link.has_saved_options or link.ignore_updates:
                continue
            if link.is_study_deck:
                sid = int(link.study_deck_id or 0)
                deck = study_map.get(sid)
                if deck is None or deck.building:
                    continue
                if not link.has_update(deck.unique_word_count, 0) and not (
                    link.needs_study_baseline and deck.unique_word_count > 0
                ):
                    continue
            else:
                deck = decks_by_id.get(link.jiten_deck_id)
                if deck is None or not link.has_update(deck.unique_word_count, deck.children_deck_count):
                    continue
            if _update_signature(link, deck) in self.auto_update_attempted:
                continue
            eligible.append((link, deck))
        if not eligible:
            return

        # Never modify decks while the user is reviewing, browsing, syncing, or inside a dialog.
        if self._should_defer_auto_update() or self.host.is_operation_inflight():
            for _link, deck in eligible:
                self.pending_auto_update[_pending_key(_link, deck)] = deck
            return

        if self.host.check_rate_limit("download") is not None:
            for _link, deck in eligible:
                self.pending_auto_update[_pending_key(_link, deck)] = deck
            return
        if not self.host.begin_deck_operation():
            return

        gen = self.host.get_profile_gen()
        client = self.host.make_client(settings)
        account = settings.account_key_id
        remove_unstudied = bool(settings.importer.remove_removed_new_cards)
        updated_decks: list[str] = []
        skipped_empty_decks: list[str] = []
        link_save_failed_decks: list[str] = []
        total_added = 0
        total_removed = 0

        def finish() -> None:
            if gen != self.host.get_profile_gen():
                return
            self.host.end_deck_operation()
            if self.host.anki_closing():
                return
            if self.host.on_link_updated is not None:
                self.host.on_link_updated()
            if (total_added > 0 or total_removed > 0) and getattr(self.host.mw, "state", None) == "deckBrowser":
                self.host.mw.reset()
            if self.host.notify is not None:
                extra_parts: list[str] = []
                if skipped_empty_decks:
                    skip_label = (
                        skipped_empty_decks[0]
                        if len(skipped_empty_decks) == 1
                        else f"{len(skipped_empty_decks)} decks"
                    )
                    extra_parts.append(f"Skipped {skip_label} (downloaded 0 words, review in Update from Jiten).")
                if link_save_failed_decks:
                    fail_label = (
                        link_save_failed_decks[0]
                        if len(link_save_failed_decks) == 1
                        else f"{len(link_save_failed_decks)} decks"
                    )
                    extra_parts.append(f"Could not save Jiten link state for {fail_label}.")
                if updated_decks and (total_added > 0 or total_removed > 0):
                    parts = _format_update_counts(total_added, total_removed)
                    if len(updated_decks) == 1:
                        msg = f"Updated {updated_decks[0]}: {', '.join(parts)}."
                    else:
                        msg = f"Updated {len(updated_decks)} Jiten decks: {', '.join(parts)}."
                    if extra_parts:
                        msg += " " + " ".join(extra_parts)
                    self.host.notify(msg, 8000 if extra_parts else 6000)
                elif extra_parts:
                    self.host.notify(" ".join(extra_parts), 8000)
            self.host.flush_pending_settings_refresh()

        def still_enabled(current: Settings) -> bool:
            return (
                current.setup_done
                and current.importer.enabled
                and current.importer.enable_deck_updates
                and current.importer.auto_update_linked_decks
                and current.account_key_id == account
            )

        def step(idx: int) -> None:
            nonlocal total_added, total_removed
            if gen != self.host.get_profile_gen():
                return
            if self.host.anki_closing():
                self.host.end_deck_operation()
                return
            if idx >= len(eligible) or not still_enabled(self.host.get_settings()):
                finish()
                return
            # Abort cleanly if user left the deck screen, started syncing, or opened a dialog mid-batch.
            if self._should_defer_auto_update():
                for rem_link, rem_deck in eligible[idx:]:
                    self.pending_auto_update[_pending_key(rem_link, rem_deck)] = rem_deck
                finish()
                return

            link, deck = eligible[idx]
            sig = _update_signature(link, deck)
            self.auto_update_attempted.add(sig)
            payload = dict(link.download_payload or {})

            def fetch_one() -> list[Any]:
                return _download_deck_notes(client, link, payload)

            def fetch_ok(incoming: list[Any]) -> None:
                if gen != self.host.get_profile_gen():
                    return
                if self.host.anki_closing():
                    self.host.end_deck_operation()
                    return
                if self._should_defer_auto_update():
                    self.auto_update_attempted.discard(sig)
                    for rem_link, rem_deck in eligible[idx:]:
                        self.pending_auto_update[_pending_key(rem_link, rem_deck)] = rem_deck
                    finish()
                    return

                cur_settings = self.host.get_settings()
                if (
                    not still_enabled(cur_settings)
                    or self.host.imported_store is None
                    or self.host.imported_store.find_by_anki_deck(profile, link.anki_deck_id) != link
                ):
                    self.auto_update_attempted.discard(sig)
                    finish()
                    return
                allow_removal = remove_unstudied and cur_settings.importer.remove_removed_new_cards

                def apply_one(op_col: Any) -> tuple[DeckUpdatePlan, DeckUpdateResult | None]:
                    if op_col is None:
                        raise RuntimeError("Collection closed")
                    plan = plan_deck_update(
                        op_col,
                        link,
                        incoming,
                        settings=cur_settings,
                        jiten_title=deck.full_title_for(cur_settings.title_language),
                        jiten_unique_word_count=int(deck.unique_word_count or 0),
                        jiten_word_count=0 if link.is_study_deck else int(deck.word_count or 0),
                        jiten_children_count=0 if link.is_study_deck else int(deck.children_deck_count or 0),
                    )
                    # Guard against an unexpectedly empty download silently removing all untouched new notes.
                    if allow_removal and not incoming and plan.to_remove:
                        return plan, None
                    res = apply_deck_update(op_col, plan, remove_unstudied=allow_removal)
                    return plan, res

                def apply_ok(outcome: tuple[DeckUpdatePlan, DeckUpdateResult | None]) -> None:
                    nonlocal total_added, total_removed
                    if gen != self.host.get_profile_gen():
                        return
                    if self.host.anki_closing():
                        self.host.end_deck_operation()
                        return
                    plan, res = outcome
                    if res is None:
                        name = plan.anki_deck_name or deck.full_title_for(cur_settings.title_language)
                        skipped_empty_decks.append(name)
                        step(idx + 1)
                        return
                    added_n = len(res.added_note_ids)
                    removed_n = len(res.removed_note_ids)
                    total_added += added_n
                    total_removed += removed_n
                    if added_n or removed_n:
                        updated_decks.append(plan.anki_deck_name or deck.full_title_for(cur_settings.title_language))
                    _saved_link, saved_ok = self._record_applied_update(
                        profile,
                        link,
                        res,
                        unique_word_count=max(0, int(deck.unique_word_count or 0)),
                        word_count=0 if link.is_study_deck else max(0, int(deck.word_count or 0)),
                        children_deck_count=0 if link.is_study_deck else max(0, int(deck.children_deck_count or 0)),
                        imported_at=utc_now_iso(),
                        notify_error=False,
                    )
                    if saved_ok:
                        self._prune_stale_attempts(sig)
                    else:
                        link_save_failed_decks.append(plan.anki_deck_name or deck.full_title_for(cur_settings.title_language))
                    step(idx + 1)

                def apply_fail(err: Exception) -> None:
                    print(
                        f"Jiten Suite: auto-update apply failed for {link.anki_deck_name or link.anki_deck_id}: {err}"
                    )
                    if gen != self.host.get_profile_gen():
                        return
                    if self.host.anki_closing():
                        self.host.end_deck_operation()
                        return
                    step(idx + 1)

                QueryOp(parent=self.host.mw, op=apply_one, success=apply_ok).failure(apply_fail).run_in_background()

            def fetch_fail(err: Exception) -> None:
                print(
                    f"Jiten Suite: auto-update download failed for {link.anki_deck_name or link.anki_deck_id}: {err}"
                )
                if gen != self.host.get_profile_gen():
                    return
                if self.host.anki_closing():
                    self.host.end_deck_operation()
                    return
                self.host.record_rate_error("download", settings.account_key_id, err)
                if isinstance(err, JitenError) and err.kind in ("rate_limited", "network", "server"):
                    self.auto_update_attempted.discard(sig)
                    if err.kind == "rate_limited":
                        for rem_link, rem_deck in eligible[idx:]:
                            self.pending_auto_update[_pending_key(rem_link, rem_deck)] = rem_deck
                        finish()
                        return
                step(idx + 1)

            self.host.run_background(fetch_one, fetch_ok, fetch_fail)

        step(0)

    def _resolve_cached_deck_state(
        self,
        profile: str,
        link: ImportedDeckLink,
        jiten_deck: MediaDeck | None,
        settings: Settings,
    ) -> _CachedDeckState:
        has_counts = False
        cached_u = 0
        cached_c = 0
        if link.is_study_deck:
            sid = int(link.study_deck_id or 0)
            jiten_deck = self.polled_study_decks.get(sid)
            if jiten_deck is not None:
                has_counts = True
                cached_u = max(0, int(jiten_deck.unique_word_count or 0))
            elif self.host.imported_store is not None:
                _ts, remote_study = self.host.imported_store.load_study_update_cache(profile)
                total = remote_study.get(sid)
                if total is not None:
                    has_counts = True
                    cached_u = max(0, int(total))
            jiten_title = (
                (jiten_deck.full_title_for(settings.title_language) if jiten_deck is not None else "")
                or link.study_deck_title
                or link.anki_deck_name
                or f"Jiten Study Deck #{link.study_deck_id}"
            )
            has_badge = link.has_update(cached_u, 0) if has_counts else False
            change_label = link.update_change_label(cached_u, 0) if has_badge else ""
            return _CachedDeckState(jiten_deck, has_counts, cached_u, cached_c, jiten_title, has_badge, change_label)

        if jiten_deck is None and self.host.get_cached_coverage_deck is not None:
            jiten_deck = self.host.get_cached_coverage_deck(link.jiten_deck_id)
        if jiten_deck is None:
            jiten_deck = self.polled_decks.get(link.jiten_deck_id)

        has_counts = jiten_deck is not None
        cached_u = max(0, int(jiten_deck.unique_word_count or 0)) if jiten_deck is not None else 0
        cached_c = max(0, int(jiten_deck.children_deck_count or 0)) if jiten_deck is not None else 0
        if jiten_deck is None and self.host.imported_store is not None:
            _ts, remote_counts = self.host.imported_store.load_update_cache(profile)
            pair = remote_counts.get(link.jiten_deck_id)
            if pair is not None:
                has_counts = True
                cached_u, cached_c = max(0, int(pair[0])), max(0, int(pair[1]))

        jiten_title = jiten_deck.full_title_for(settings.title_language) if jiten_deck is not None else ""
        has_badge = link.has_update(cached_u, cached_c) if has_counts else False
        change_label = link.update_change_label(cached_u, cached_c) if has_badge else ""
        return _CachedDeckState(jiten_deck, has_counts, cached_u, cached_c, jiten_title, has_badge, change_label)

    def _fetch_deck_update_bundle(
        self,
        client: JitenClient,
        link: ImportedDeckLink,
        payload: dict[str, Any],
        fallback_deck: MediaDeck | None,
    ) -> tuple[list[Any], MediaDeck | None]:
        if link.is_study_deck:
            sid = int(link.study_deck_id or 0)
            study_info: MediaDeck | None = None
            try:
                page = client.study_decks()
                for sd in page.decks:
                    if int(sd.study_deck_id or 0) == sid:
                        study_info = sd
                        break
            except Exception:
                study_info = self.polled_study_decks.get(sid)
            return _download_deck_notes(client, link, payload), study_info

        deck_info = fallback_deck
        try:
            deck_info = client.deck_detail(link.jiten_deck_id).main_deck
        except Exception:
            pass
        return _download_deck_notes(client, link, payload), deck_info

    def open_update_dialog(
        self,
        *,
        jiten_deck_id: int | None = None,
        anki_deck_id: int | None = None,
        jiten_deck: MediaDeck | None = None,
    ) -> None:
        col = getattr(self.host.mw, "col", None)
        if (
            col is None
            or self.host.imported_store is None
            or self.host.get_profile_name is None
            or self.host.anki_closing()
        ):
            return
        settings = self.host.get_settings()
        if not settings.setup_done or not settings.importer.enabled or not settings.importer.enable_deck_updates:
            return
        if self.host.is_operation_inflight():
            if self.host.notify is not None:
                self.host.notify("Another Jiten deck import or update is already running.", 4000)
            return
        profile = self.host.get_profile_name()
        link: ImportedDeckLink | None = None
        if jiten_deck_id is not None:
            link = self.host.imported_store.find_by_jiten_deck(profile, int(jiten_deck_id), col)
        elif anki_deck_id is not None:
            link = self.host.imported_store.find_by_anki_deck(profile, int(anki_deck_id), col)
        if link is None:
            if self.host.notify is not None:
                self.host.notify("This Anki deck is not linked to a Jiten deck.", 4000)
            return

        if link.is_study_deck and not settings.api_key.strip():
            if self.host.notify is not None:
                self.host.notify("Add a Jiten API key in Settings to update this Study Deck.", 4500)
            return

        if not self._prepare_update_dialog(target_anki_deck_id=link.anki_deck_id, notify_when_busy=True):
            return

        cached = self._resolve_cached_deck_state(profile, link, jiten_deck, settings)

        # Track the latest fetched Jiten counts for skip/apply even when opened from deck gear menu.
        latest_counts: dict[str, int | None] = {
            "unique": cached.unique_word_count if cached.has_counts else None,
            "words": (
                max(0, int(cached.deck.word_count or 0))
                if (cached.deck is not None and not link.is_study_deck)
                else None
            ),
            "children": cached.children_deck_count if cached.has_counts else None,
        }
        latest_link_box: list[ImportedDeckLink] = [link]
        gen = self.host.get_profile_gen()

        def on_check(
            payload: dict[str, Any],
            done: Callable[[DeckUpdatePlan | None, Exception | None], None],
        ) -> None:
            limited = self.host.check_rate_limit("download")
            if limited is not None:
                done(None, limited)
                return
            cur_settings = self.host.get_settings()
            client = self.host.make_client(cur_settings)
            cur_link = latest_link_box[0]

            def fetch_step() -> tuple[list[Any], MediaDeck | None]:
                return self._fetch_deck_update_bundle(client, cur_link, payload, cached.deck)

            def fetch_ok(fetched: tuple[list[Any], MediaDeck | None]) -> None:
                if gen != self.host.get_profile_gen() or self.host.anki_closing():
                    return
                incoming, deck_info = fetched
                if deck_info is not None:
                    latest_counts["unique"] = max(0, int(deck_info.unique_word_count or 0))
                    latest_counts["words"] = 0 if cur_link.is_study_deck else max(0, int(deck_info.word_count or 0))
                    latest_counts["children"] = (
                        0 if cur_link.is_study_deck else max(0, int(deck_info.children_deck_count or 0))
                    )
                    if cur_link.is_study_deck:
                        self.polled_study_decks[int(cur_link.study_deck_id or 0)] = deck_info
                elif cur_link.is_study_deck and latest_counts["unique"] is None and incoming:
                    latest_counts["unique"] = len(incoming)
                    latest_counts["children"] = 0
                title = (
                    deck_info.full_title_for(cur_settings.title_language)
                    if deck_info is not None
                    else cached.title
                )

                def plan_step(op_col: Any) -> DeckUpdatePlan:
                    if op_col is None:
                        raise RuntimeError("Collection closed")
                    return plan_deck_update(
                        op_col,
                        latest_link_box[0],
                        incoming,
                        settings=cur_settings,
                        jiten_title=title,
                        jiten_unique_word_count=latest_counts["unique"],
                        jiten_word_count=latest_counts["words"],
                        jiten_children_count=latest_counts["children"],
                        download_payload=payload,
                    )

                def plan_ok(plan: DeckUpdatePlan) -> None:
                    if gen != self.host.get_profile_gen() or self.host.anki_closing():
                        return
                    # If nothing needs adding or removing for a saved-options deck, advance baseline so badge clears.
                    if not plan.has_changes and latest_link_box[0].has_saved_options:
                        latest_link_box[0] = self._advance_unchanged_baseline(
                            profile,
                            latest_link_box[0],
                            latest_counts["unique"],
                            latest_counts["children"],
                            word_count=latest_counts["words"],
                        )
                    done(plan, None)

                def plan_fail(err: Exception) -> None:
                    if gen != self.host.get_profile_gen() or self.host.anki_closing():
                        return
                    done(None, err)

                QueryOp(parent=self.host.mw, op=plan_step, success=plan_ok).failure(plan_fail).run_in_background()

            def fetch_fail(err: Exception) -> None:
                if gen != self.host.get_profile_gen() or self.host.anki_closing():
                    return
                self.host.record_rate_error("download", cur_settings.account_key_id, err)
                done(None, err)

            self.host.run_background(fetch_step, fetch_ok, fetch_fail)

        def on_apply(
            plan: DeckUpdatePlan,
            remove_unstudied: bool,
            payload: dict[str, Any],
            done: Callable[[DeckUpdateResult | None, Exception | None], None],
        ) -> None:
            if not self._links_unchanged(profile, [latest_link_box[0]]):
                done(None, JitenError("config", _LINK_CHANGED))
                return
            if not self.host.begin_deck_operation():
                done(None, JitenError("config", "Another deck operation is already running."))
                return

            def apply_step(op_col: Any) -> DeckUpdateResult:
                if op_col is None:
                    raise RuntimeError("Collection closed")
                return apply_deck_update(op_col, plan, remove_unstudied=remove_unstudied)

            def apply_ok(result: DeckUpdateResult) -> None:
                if gen != self.host.get_profile_gen() or self.host.anki_closing():
                    return
                self.host.end_deck_operation()
                saved_link, saved_ok = self._record_applied_update(
                    profile,
                    latest_link_box[0],
                    result,
                    unique_word_count=latest_counts["unique"],
                    word_count=latest_counts["words"],
                    children_deck_count=latest_counts["children"],
                    imported_at=utc_now_iso(),
                    download_payload=payload,
                )
                latest_link_box[0] = saved_link
                if saved_ok and self.host.on_link_updated is not None:
                    self.host.on_link_updated()
                self.host.mw.reset()
                if saved_ok and self.host.notify is not None:
                    self.host.notify(result.summary(plan.anki_deck_name), 5500)
                done(result, None)
                self.host.flush_pending_settings_refresh()

            def apply_fail(err: Exception) -> None:
                if gen != self.host.get_profile_gen() or self.host.anki_closing():
                    return
                self.host.end_deck_operation()
                done(None, err)
                self.host.flush_pending_settings_refresh()

            QueryOp(parent=self.host.mw, op=apply_step, success=apply_ok).failure(apply_fail).run_in_background()

        def on_skip() -> None:
            if self.host.imported_store is None or self.host.anki_closing():
                return
            latest_link_box[0] = self._dismiss_link_update(
                profile,
                latest_link_box[0],
                latest_counts["unique"],
                latest_counts["children"],
            )

        def on_set_ignore(ignored: bool) -> None:
            if self.host.imported_store is None or self.host.anki_closing():
                return
            saved_link, _ok = self._persist_link_change(
                profile,
                latest_link_box[0],
                replace(latest_link_box[0], ignore_updates=bool(ignored)),
            )
            latest_link_box[0] = saved_link

        def on_set_notetype(notetype_id: int | None, field_map: dict[str, str]) -> bool:
            if self.host.imported_store is None or self.host.anki_closing():
                return False
            saved_link, ok = self._set_link_notetype(profile, latest_link_box[0], notetype_id, field_map)
            latest_link_box[0] = saved_link
            return ok

        def on_unlink() -> tuple[bool, str]:
            if not self._links_unchanged(profile, [latest_link_box[0]]):
                return False, _LINK_CHANGED
            ok, message = self.host.unlink_link(latest_link_box[0])
            if ok and self.host.notify is not None:
                self.host.notify(message, 4000)
            return ok, message

        from .update_ui import DeckUpdateDialog

        dialog = DeckUpdateDialog(
            self.host.mw,
            link=link,
            jiten_title=cached.title,
            change_label=cached.change_label,
            has_update_badge=cached.has_badge,
            authenticated=bool(settings.api_key.strip()),
            download_prefs=settings.importer.download_prefs,
            default_remove_unstudied=settings.importer.remove_removed_new_cards,
            on_check=on_check,
            on_apply=on_apply,
            on_skip=on_skip,
            on_unlink=on_unlink,
            on_set_ignore=on_set_ignore,
            coverage_enabled=settings.coverage.enabled,
            is_in_sync=lambda: self.host.is_in_sync(link.anki_deck_id),
            notetypes=self.host.list_anki_notetypes(),
            saved_notetype_maps=dict(settings.importer.custom_note_type_maps),
            on_set_notetype=on_set_notetype,
        )
        self.update_dialog = dialog
        dialog.finished.connect(self._dialog_closed)
        dialog.show()

    def open_update_all_dialog(self, targets: list[tuple[int, MediaDeck]]) -> None:
        col = getattr(self.host.mw, "col", None)
        if (
            col is None
            or self.host.imported_store is None
            or self.host.get_profile_name is None
            or self.host.anki_closing()
        ):
            return
        settings = self.host.get_settings()
        if not settings.setup_done or not settings.importer.enabled or not settings.importer.enable_deck_updates:
            return
        if self.host.is_operation_inflight():
            if self.host.notify is not None:
                self.host.notify("Another Jiten deck import or update is already running.", 4000)
            return
        profile = self.host.get_profile_name()
        live_links = self.host.imported_store.live_links(profile, col)
        links_by_jiten = {link.jiten_deck_id: link for link in live_links if not link.is_study_deck}
        pairs: list[tuple[ImportedDeckLink, MediaDeck]] = []
        for did, deck in targets:
            link = links_by_jiten.get(int(did))
            if link is not None and link.has_saved_options and not link.ignore_updates:
                pairs.append((link, deck))
        if not pairs:
            return
        if len(pairs) == 1:
            self.open_update_dialog(jiten_deck_id=pairs[0][0].jiten_deck_id, jiten_deck=pairs[0][1])
            return

        if not self._prepare_update_dialog():
            return

        gen = self.host.get_profile_gen()
        dialog_box: list[Any] = [None]

        def _is_dialog_closed() -> bool:
            dlg = dialog_box[0]
            if dlg is None:
                return False
            return bool(getattr(dlg, "_closed", False) or self.update_dialog is not dlg)

        def on_check_all(
            on_progress: Callable[[str], None],
            done: Callable[[list[tuple[ImportedDeckLink, DeckUpdatePlan | None, str | None]]], None],
        ) -> None:
            cur_settings = self.host.get_settings()
            client = self.host.make_client(cur_settings)
            results_acc: list[tuple[ImportedDeckLink, DeckUpdatePlan | None, str | None]] = []

            def step(idx: int) -> None:
                if gen != self.host.get_profile_gen() or self.host.anki_closing() or _is_dialog_closed():
                    return
                if idx >= len(pairs):
                    done(results_acc)
                    return
                link, deck = pairs[idx]
                name = link.anki_deck_name or deck.full_title_for(cur_settings.title_language)
                on_progress(f"Checking {idx + 1} of {len(pairs)}: {name}…")
                payload = dict(link.download_payload or {})

                def fetch_one() -> list[Any]:
                    return _download_deck_notes(client, link, payload)

                def fetch_ok(incoming: list[Any]) -> None:
                    if gen != self.host.get_profile_gen() or self.host.anki_closing() or _is_dialog_closed():
                        return

                    def plan_step(op_col: Any) -> DeckUpdatePlan:
                        if op_col is None:
                            raise RuntimeError("Collection closed")
                        return plan_deck_update(
                            op_col,
                            link,
                            incoming,
                            settings=cur_settings,
                            jiten_title=deck.full_title_for(cur_settings.title_language),
                            jiten_unique_word_count=max(0, int(deck.unique_word_count or 0)),
                            jiten_word_count=0 if link.is_study_deck else max(0, int(deck.word_count or 0)),
                            jiten_children_count=max(0, int(deck.children_deck_count or 0)),
                        )

                    def plan_ok(plan: DeckUpdatePlan) -> None:
                        if gen != self.host.get_profile_gen() or self.host.anki_closing() or _is_dialog_closed():
                            return
                        if not plan.has_changes:
                            self._advance_unchanged_baseline(
                                profile,
                                link,
                                max(0, int(deck.unique_word_count or 0)),
                                max(0, int(deck.children_deck_count or 0)),
                                word_count=0 if link.is_study_deck else max(0, int(deck.word_count or 0)),
                            )
                        results_acc.append((link, plan, None))
                        step(idx + 1)

                    def plan_fail(err: Exception) -> None:
                        if gen != self.host.get_profile_gen() or self.host.anki_closing() or _is_dialog_closed():
                            return
                        results_acc.append((link, None, str(err)))
                        step(idx + 1)

                    QueryOp(parent=self.host.mw, op=plan_step, success=plan_ok).failure(plan_fail).run_in_background()

                def fetch_fail(err: Exception) -> None:
                    if gen != self.host.get_profile_gen() or self.host.anki_closing() or _is_dialog_closed():
                        return
                    self.host.record_rate_error("download", cur_settings.account_key_id, err)
                    # Stop early on rate limit instead of hammering remaining decks.
                    if isinstance(err, JitenError) and err.kind == "rate_limited":
                        err_text = str(err).strip()
                        if "daily" in err_text.lower() or (err.retry_after is not None and err.retry_after > 120):
                            hint = err_text
                        elif err.retry_after is not None and 0 < err.retry_after < 45:
                            hint = f"run Update all again in ~{int(err.retry_after)}s"
                        else:
                            hint = "run Update all again in ~1 min"
                        marker = format_rate_limit_error(hint)
                        results_acc.append((link, None, marker))
                        for rem_link, _rem_deck in pairs[idx + 1 :]:
                            results_acc.append((rem_link, None, marker))
                        done(results_acc)
                        return
                    results_acc.append((link, None, str(err)))
                    step(idx + 1)

                self.host.run_background(fetch_one, fetch_ok, fetch_fail)

            step(0)

        def on_apply_all(
            selected: list[tuple[ImportedDeckLink, DeckUpdatePlan]],
            remove_unstudied: bool,
            done: Callable[[str | None, Exception | None], None],
        ) -> None:
            if not self._links_unchanged(profile, [link for link, _plan in selected]):
                done(None, JitenError("config", _LINK_CHANGED))
                return
            if not self.host.begin_deck_operation():
                done(None, JitenError("config", "Another deck operation is already running."))
                return

            def apply_step(
                op_col: Any,
            ) -> tuple[list[tuple[ImportedDeckLink, DeckUpdatePlan, DeckUpdateResult]], list[tuple[str, Exception]]]:
                if op_col is None:
                    raise RuntimeError("Collection closed")
                return apply_deck_updates(op_col, selected, remove_unstudied=remove_unstudied)

            def apply_ok(
                outcome: tuple[
                    list[tuple[ImportedDeckLink, DeckUpdatePlan, DeckUpdateResult]],
                    list[tuple[str, Exception]],
                ],
            ) -> None:
                if gen != self.host.get_profile_gen() or self.host.anki_closing():
                    return
                self.host.end_deck_operation()
                applied, errors = outcome
                if applied:
                    now_iso = utc_now_iso()
                    total_added = 0
                    total_removed = 0
                    saved_any = False
                    link_save_failed: list[str] = []
                    for link, plan, res in applied:
                        total_added += len(res.added_note_ids)
                        total_removed += len(res.removed_note_ids)
                        _saved_link, saved_ok = self._record_applied_update(
                            profile,
                            link,
                            res,
                            unique_word_count=plan.jiten_unique_word_count,
                            word_count=plan.jiten_word_count,
                            children_deck_count=plan.jiten_children_count,
                            imported_at=now_iso,
                            notify_error=False,
                        )
                        if saved_ok:
                            saved_any = True
                        else:
                            link_save_failed.append(plan.anki_deck_name or link.anki_deck_name or "deck")
                    if saved_any and self.host.on_link_updated is not None:
                        self.host.on_link_updated()
                    self.host.mw.reset()
                    parts = _format_update_counts(total_added, total_removed)
                    deck_word = "deck" if len(applied) == 1 else "decks"
                    summary = f"Updated {len(applied)} {deck_word}: {', '.join(parts) if parts else 'no changes'}."
                    if link_save_failed:
                        fail_label = (
                            link_save_failed[0]
                            if len(link_save_failed) == 1
                            else f"{len(link_save_failed)} decks"
                        )
                        summary += f" Could not save Jiten link state for {fail_label}."
                    if errors:
                        first_name, first_err = errors[0]
                        summary += f" ({len(errors)} failed: {first_name}: {first_err})"
                    if self.host.notify is not None:
                        self.host.notify(summary, 8000 if link_save_failed else 5500)
                    done(summary, None)
                elif errors:
                    first_name, first_err = errors[0]
                    done(None, RuntimeError(f"{first_name}: {first_err}"))
                else:
                    done("No changes made.", None)
                self.host.flush_pending_settings_refresh()

            def apply_fail(err: Exception) -> None:
                if gen != self.host.get_profile_gen() or self.host.anki_closing():
                    return
                self.host.end_deck_operation()
                done(None, err)
                self.host.flush_pending_settings_refresh()

            QueryOp(parent=self.host.mw, op=apply_step, success=apply_ok).failure(apply_fail).run_in_background()

        def on_skip_all() -> None:
            if self.host.imported_store is None or self.host.anki_closing():
                return
            for link, deck in pairs:
                self._dismiss_link_update(
                    profile,
                    link,
                    max(0, int(deck.unique_word_count or 0)),
                    max(0, int(deck.children_deck_count or 0)),
                    notify_changed=False,
                )
            if self.host.on_link_updated is not None:
                self.host.on_link_updated()

        from .update_ui import UpdateAllDecksDialog, format_rate_limit_error

        dialog = UpdateAllDecksDialog(
            self.host.mw,
            deck_count=len(pairs),
            default_remove_unstudied=settings.importer.remove_removed_new_cards,
            on_check_all=on_check_all,
            on_apply_all=on_apply_all,
            on_skip_all=on_skip_all,
        )
        dialog_box[0] = dialog
        self.update_dialog = dialog
        dialog.finished.connect(self._dialog_closed)
        dialog.show()
