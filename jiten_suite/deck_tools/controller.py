"""Runtime controller for Jiten Deck Tools (Suspend Known Cards and Frequency Reorder)."""

from __future__ import annotations

import time
from typing import Any, Callable

from aqt.qt import QAction

from ..anki_helpers import list_selectable_decks
from ..client import JitenClient, JitenError, address_problem
from ..imported_decks import ImportedDeckStore
from ..importer.cache import SessionCache
from ..settings import Settings
from ..sync.snapshot import SnapshotStore
from .frequency import (
    FrequencyTable,
    RepositionPlan,
    RepositionResult,
    apply_reposition_plan,
    collect_reposition_candidates,
    parse_frequency_csv,
    plan_reposition,
)
from .suspend import (
    RevertResult,
    SuspendApplyResult,
    SuspendPlan,
    apply_suspend_plan,
    build_known_state_index,
    collect_new_deck_cards,
    collect_resolved_word_keys,
    count_tagged_suspended,
    match_known_cards,
    revert_suspend_batch,
    unsuspend_all_tagged,
)
from .ui import ReorderFrequencyDialog, SuspendKnownDialog


class DeckToolsController:
    def __init__(
        self,
        *,
        mw: Any,
        store: SnapshotStore,
        get_settings: Callable[[], Settings],
        save_settings: Callable[[Settings], None],
        get_profile_name: Callable[[], str],
        get_profile_gen: Callable[[], int],
        anki_closing: Callable[[], bool],
        open_settings: Callable[[], None],
        notify: Callable[[str, int], None],
        run_background: Callable[[Callable[[], Any], Callable[[Any], None], Callable[[Exception], None]], None],
        imported_store: ImportedDeckStore | None = None,
        on_update_linked_deck: Callable[[int], None] | None = None,
        on_link_anki_deck: Callable[[int], None] | None = None,
        has_cached_update: Callable[[int], bool] | None = None,
    ):
        self.mw = mw
        self.store = store
        self.get_settings = get_settings
        self.save_settings = save_settings
        self.get_profile_name = get_profile_name
        self.get_profile_gen = get_profile_gen
        self.anki_closing = anki_closing
        self.open_settings = open_settings
        self.notify = notify
        self.run_background = run_background
        self.imported_store = imported_store
        self.on_update_linked_deck = on_update_linked_deck
        self.on_link_anki_deck = on_link_anki_deck
        self.has_cached_update = has_cached_update

        self._dialog: SuspendKnownDialog | None = None
        self._reorder_dialog: ReorderFrequencyDialog | None = None
        self._freq_cache = SessionCache(max_entries=16, ttl_seconds=1800.0)
        self._custom_lists_cache: list[Any] | None = None
        self._custom_lists_key: str = ""
        self._custom_lists_no_plus_key: str = ""
        self._last_session_batch_id: int | None = None

    def on_profile_open(self) -> None:
        self._close_dialog()
        self._freq_cache.clear()
        self._custom_lists_cache = None
        self._custom_lists_key = ""
        self._custom_lists_no_plus_key = ""
        self._last_session_batch_id = None

    def on_profile_close(self) -> None:
        self._close_dialog()
        self._freq_cache.clear()
        self._custom_lists_cache = None
        self._custom_lists_key = ""
        self._custom_lists_no_plus_key = ""
        self._last_session_batch_id = None

    def on_settings_saved(self, previous: Settings, settings: Settings) -> None:
        if previous.account_key_id != settings.account_key_id:
            self._freq_cache.clear()
            self._custom_lists_cache = None
            self._custom_lists_key = ""
            self._custom_lists_no_plus_key = ""
        if previous.deck_tools.enabled and not settings.deck_tools.enabled:
            self._close_dialog()

    def _close_dialog(self) -> None:
        if self._dialog is not None:
            try:
                self._dialog.force_close()
            except RuntimeError:
                pass
            self._dialog = None
        if self._reorder_dialog is not None:
            try:
                self._reorder_dialog.force_close()
            except RuntimeError:
                pass
            self._reorder_dialog = None

    def on_deck_options_menu(self, menu: Any, deck_id: int) -> None:
        if self.anki_closing():
            return
        settings = self.get_settings()
        if not settings.setup_done:
            return
        col = getattr(self.mw, "col", None)
        if col is not None:
            deck = col.decks.get(int(deck_id), default=False)
            if not isinstance(deck, dict) or deck.get("dyn"):
                return
        if settings.deck_tools.enabled:
            act_susp = QAction("Suspend cards already known on Jiten…", menu)
            act_susp.triggered.connect(lambda _checked=False, did=int(deck_id): self.open_suspend_dialog(deck_id=did))
            menu.addAction(act_susp)

            act_order = QAction("Reorder new cards by Jiten frequency…", menu)
            act_order.triggered.connect(lambda _checked=False, did=int(deck_id): self.open_reorder_dialog(deck_id=did))
            menu.addAction(act_order)

        if settings.importer.enabled and self.imported_store is not None:
            link = self.imported_store.find_by_anki_deck(self.get_profile_name(), int(deck_id), col)
            if link is not None:
                if settings.importer.enable_deck_updates and self.on_update_linked_deck is not None:
                    has_upd = bool(self.has_cached_update is not None and self.has_cached_update(int(deck_id)))
                    label = "Update from Jiten… (update available)" if has_upd else "Update from Jiten…"
                    act_update = QAction(label, menu)
                    act_update.triggered.connect(
                        lambda _checked=False, did=int(deck_id): self.on_update_linked_deck(did)  # type: ignore[misc]
                    )
                    menu.addAction(act_update)
            elif self.on_link_anki_deck is not None:
                act_link = QAction("Link to Jiten…", menu)
                act_link.triggered.connect(
                    lambda _checked=False, did=int(deck_id): self.on_link_anki_deck(did)  # type: ignore[misc]
                )
                menu.addAction(act_link)

    def list_batches(self) -> list[dict]:
        return self.store.list_suspend_batches(self.get_profile_name(), limit=10)

    def tagged_counts(self) -> tuple[int, int]:
        return count_tagged_suspended(getattr(self.mw, "col", None))

    def suspend_status_info(self) -> tuple[str, bool, bool]:
        """Returns (summary_text, can_undo_last, can_unsuspend_all) for Settings -> Deck Tools."""
        batches = self.list_batches()
        susp_cards, tagged_notes = self.tagged_counts()
        parts: list[str] = []
        if batches and self._last_session_batch_id is not None and int(batches[0]["batch_id"]) == self._last_session_batch_id:
            latest = batches[0]
            count = len(latest["card_ids"])
            noun = "card" if count == 1 else "cards"
            parts.append(f"Last suspension: {latest['deck_name']} ({count:,} {noun}).")
        if susp_cards > 0:
            c_noun = "card" if susp_cards == 1 else "cards"
            parts.append(f"{susp_cards:,} {c_noun} suspended by Jiten Deck Tools.")
        elif tagged_notes > 0:
            n_noun = "note" if tagged_notes == 1 else "notes"
            parts.append(f"{tagged_notes:,} {n_noun} with leftover Jiten suspend tags.")
        return (" ".join(parts), bool(batches), bool(susp_cards > 0 or tagged_notes > 0))

    def open_suspend_dialog(self, *, deck_id: int | None = None, auto_scan: bool = False) -> None:
        if self.anki_closing():
            return
        col = getattr(self.mw, "col", None)
        if col is None:
            return
        settings = self.get_settings()
        if not settings.api_key.strip():
            self.notify("Add a Jiten API key in Settings first.", 4500)
            self.open_settings()
            return

        if self._dialog is not None:
            try:
                if deck_id is not None:
                    self._dialog.select_deck(deck_id, auto_scan=auto_scan, decks=list_selectable_decks(col))
                self._dialog.raise_()
                self._dialog.activateWindow()
                return
            except RuntimeError:
                self._dialog = None

        decks = list_selectable_decks(col)
        dlg = SuspendKnownDialog(
            self.mw,
            decks=decks,
            defaults=settings.deck_tools,
            initial_deck_id=deck_id,
            auto_scan=auto_scan,
            on_scan=self._run_scan,
            on_apply=self._apply_plan,
            get_batches=self.list_batches,
            on_revert=self._revert_batch,
            get_tagged_counts=self.tagged_counts,
            on_unsuspend_all=self._unsuspend_all,
        )
        dlg.finished.connect(self._on_dialog_closed)
        self._dialog = dlg
        dlg.show()

    def _on_dialog_closed(self, _result: int) -> None:
        self._dialog = None

    def _resolve_missing(
        self,
        client: JitenClient,
        base_url: str,
        unresolved_by_parse: dict[bool, list[tuple[str, str]]],
    ) -> dict[bool, dict[tuple[str, str], tuple[int, int] | None]]:
        newly_resolved: dict[bool, dict[tuple[str, str], tuple[int, int] | None]] = {}
        now = time.time()
        for parse_mode, pairs in unresolved_by_parse.items():
            if not pairs:
                continue
            resolved_map = client.resolve_words(pairs, parse_mode)
            newly_resolved[parse_mode] = resolved_map
            try:
                self.store.put_resolved(base_url, parse_mode, resolved_map, now)
            except Exception:
                pass
        return newly_resolved

    def _run_scan(
        self,
        deck_id: int,
        include_subdecks: bool,
        include_mastered: bool,
        include_mature: bool,
        include_blacklisted: bool,
        include_young: bool,
        done: Callable[[bool, Any], None],
    ) -> None:
        col = getattr(self.mw, "col", None)
        if col is None or self.anki_closing():
            done(False, "No Anki collection is open.")
            return
        settings = self.get_settings()
        if not settings.api_key.strip():
            done(False, "Add a Jiten API key in Settings first.")
            return
        problem = address_problem(settings.base_url)
        if problem:
            done(False, problem)
            return

        note_word_ids = (
            self.imported_store.note_word_ids_map(self.get_profile_name())
            if self.imported_store is not None
            else None
        )
        scan = collect_new_deck_cards(
            col,
            deck_id,
            settings,
            self.store,
            include_subdecks=include_subdecks,
            note_word_ids=note_word_ids,
        )
        if scan.total_new_cards == 0 or not scan.candidates:
            empty_plan = SuspendPlan(
                deck_id=scan.deck_id,
                deck_name=scan.deck_name,
                total_new_cards=scan.total_new_cards,
                japanese_new_cards=len(scan.candidates),
                unresolved_cards=0,
            )
            done(True, empty_plan)
            return

        gen = self.get_profile_gen()

        def work() -> SuspendPlan:
            client = JitenClient(settings.base_url, settings.api_key, timeout=60.0)
            newly_resolved = self._resolve_missing(client, settings.base_url, scan.unresolved_by_parse)
            word_keys = collect_resolved_word_keys(scan, newly_resolved)
            states_by_key = client.lookup_known_states(word_keys) if word_keys else {}
            known_index = build_known_state_index(
                states_by_key,
                include_mastered=include_mastered,
                include_mature=include_mature,
                include_blacklisted=include_blacklisted,
                include_young=include_young,
            )
            return match_known_cards(scan, newly_resolved, known_index)

        def ok(plan: SuspendPlan) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            done(True, plan)

        def fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            msg = str(error) if isinstance(error, JitenError) else f"Couldn't scan Jiten vocabulary: {error}"
            done(False, msg)

        self.run_background(work, ok, fail)

    def _apply_plan(self, plan: SuspendPlan, add_tag: bool) -> SuspendApplyResult:
        col = getattr(self.mw, "col", None)
        if col is None or self.anki_closing():
            return SuspendApplyResult(batch_id=0, suspended_count=0, skipped_count=0, tag_added="")
        res = apply_suspend_plan(col, self.store, self.get_profile_name(), plan, add_tag=add_tag)
        if res.suspended_count > 0:
            if res.batch_id > 0:
                self._last_session_batch_id = int(res.batch_id)
            try:
                self.mw.reset()
            except Exception:
                pass
        return res

    def _revert_batch(self, batch_id: int) -> RevertResult:
        col = getattr(self.mw, "col", None)
        if col is None or self.anki_closing():
            return RevertResult(unsuspended_count=0, skipped_count=0, deck_name="")
        res = revert_suspend_batch(col, self.store, self.get_profile_name(), batch_id)
        if self._last_session_batch_id == int(batch_id):
            self._last_session_batch_id = None
        if res.unsuspended_count > 0 or res.tags_removed > 0:
            try:
                self.mw.reset()
            except Exception:
                pass
        return res

    def _unsuspend_all(self) -> RevertResult:
        col = getattr(self.mw, "col", None)
        if col is None or self.anki_closing():
            return RevertResult(unsuspended_count=0, skipped_count=0, deck_name="", tags_removed=0)
        res = unsuspend_all_tagged(col, self.store, self.get_profile_name())
        self._last_session_batch_id = None
        if res.unsuspended_count > 0 or res.tags_removed > 0:
            try:
                self.mw.reset()
            except Exception:
                pass
        return res

    def unsuspend_all_from_settings(self) -> str:
        res = self._unsuspend_all()
        if res.unsuspended_count > 0:
            noun = "card" if res.unsuspended_count == 1 else "cards"
            return f"Restored {res.unsuspended_count:,} {noun} suspended by Jiten Deck Tools."
        if res.tags_removed > 0:
            noun = "note" if res.tags_removed == 1 else "notes"
            return f"Cleared leftover Jiten suspend tags from {res.tags_removed:,} {noun}."
        return "No cards suspended by Jiten Deck Tools."

    def revert_latest_from_settings(self) -> str:
        batches = self.list_batches()
        if not batches:
            return "No recent Jiten suspensions to undo."
        latest = batches[0]
        res = self._revert_batch(int(latest["batch_id"]))
        if res.unsuspended_count == 0:
            return "No suspended cards left to restore."
        noun = "card" if res.unsuspended_count == 1 else "cards"
        return f"Restored {res.unsuspended_count:,} {noun} in \"{res.deck_name}\"."

    def _load_frequency_table(self, settings: Settings, source_key: str) -> FrequencyTable:
        cache_key = f"{settings.account_key_id if source_key.startswith('custom:') else settings.base_url}:{source_key}"
        hit, cached = self._freq_cache.get(cache_key)
        if hit and isinstance(cached, FrequencyTable):
            return cached
        client = JitenClient(settings.base_url, settings.api_key, timeout=45.0)
        if source_key.startswith("custom:"):
            list_id = int(source_key.split(":", 1)[1])
            raw = client.custom_frequency_list_csv(list_id)
        elif source_key.startswith("media:"):
            mt_id = int(source_key.split(":", 1)[1])
            raw = client.frequency_list_csv(media_type=mt_id)
        else:
            raw = client.frequency_list_csv(media_type=None)
        table = parse_frequency_csv(raw)
        self._freq_cache.set(cache_key, table, ttl_seconds=1800.0)
        return table

    def open_reorder_dialog(self, *, deck_id: int | None = None) -> None:
        if self.anki_closing():
            return
        col = getattr(self.mw, "col", None)
        if col is None:
            return
        settings = self.get_settings()

        if self._reorder_dialog is not None:
            try:
                if deck_id is not None:
                    self._reorder_dialog.select_deck(deck_id, decks=list_selectable_decks(col))
                self._reorder_dialog.raise_()
                self._reorder_dialog.activateWindow()
                return
            except RuntimeError:
                self._reorder_dialog = None

        decks = list_selectable_decks(col)
        dlg = ReorderFrequencyDialog(
            self.mw,
            decks=decks,
            initial_deck_id=deck_id,
            has_api_key=bool(settings.api_key.strip()),
            on_fetch_custom_lists=self._fetch_custom_lists,
            on_preview=self._run_reorder_preview,
            on_apply=self._apply_reorder_plan,
        )
        dlg.finished.connect(self._on_reorder_dialog_closed)
        self._reorder_dialog = dlg
        dlg.show()

    def _on_reorder_dialog_closed(self, _result: int) -> None:
        self._reorder_dialog = None

    def _fetch_custom_lists(self, done: Callable[[bool, Any], None]) -> None:
        settings = self.get_settings()
        if not settings.api_key.strip():
            done(False, "Add a Jiten API key in Settings first.")
            return
        problem = address_problem(settings.base_url)
        if problem:
            done(False, problem)
            return
        expected_key = settings.account_key_id
        if self._custom_lists_cache is not None and self._custom_lists_key == expected_key:
            done(True, list(self._custom_lists_cache))
            return
        if self._custom_lists_no_plus_key == expected_key:
            done(False, "Custom frequency lists require Jiten+.")
            return
        gen = self.get_profile_gen()

        def work() -> Any:
            client = JitenClient(settings.base_url, settings.api_key, timeout=15.0)
            return client.custom_frequency_lists()

        def ok(lists: Any) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            if self.get_settings().account_key_id == expected_key:
                self._custom_lists_cache = list(lists)
                self._custom_lists_key = expected_key
                self._custom_lists_no_plus_key = ""
            done(True, list(lists))

        def fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            if isinstance(error, JitenError) and error.status == 403:
                if self.get_settings().account_key_id == expected_key:
                    self._custom_lists_no_plus_key = expected_key
                done(False, "Custom frequency lists require Jiten+.")
                return
            if isinstance(error, JitenError) and error.status == 401:
                done(False, "Jiten rejected your API key.")
                return
            done(False, str(error) if isinstance(error, JitenError) else f"Couldn't load lists: {error}")

        self.run_background(work, ok, fail)

    def _run_reorder_preview(
        self,
        deck_id: int,
        include_subdecks: bool,
        source_key: str,
        source_label: str,
        done: Callable[[bool, Any], None],
    ) -> None:
        col = getattr(self.mw, "col", None)
        if col is None or self.anki_closing():
            done(False, "No Anki collection is open.")
            return
        settings = self.get_settings()
        problem = address_problem(settings.base_url)
        if problem:
            done(False, problem)
            return

        deck_field_maps: dict[tuple[int, int], dict[str, str]] = {}
        if self.imported_store is not None:
            for link in self.imported_store.live_links(self.get_profile_name(), col):
                if link.has_custom_notetype and link.target_notetype_id:
                    deck_field_maps[(int(link.anki_deck_id), int(link.target_notetype_id))] = dict(link.field_map)

        deck_name, candidates = collect_reposition_candidates(
            col,
            deck_id,
            settings,
            include_subdecks=include_subdecks,
            deck_field_maps=deck_field_maps,
        )
        if not candidates:
            done(
                True,
                RepositionPlan(
                    deck_id=deck_id,
                    deck_name=deck_name,
                    source_label=source_label,
                    total_new_cards=0,
                    matched_count=0,
                    unmatched_count=0,
                    changed_count=0,
                ),
            )
            return

        gen = self.get_profile_gen()

        def work() -> RepositionPlan:
            table = self._load_frequency_table(settings, source_key)
            return plan_reposition(
                deck_id,
                deck_name,
                source_label,
                candidates,
                table,
                include_subdecks=include_subdecks,
            )

        def ok(plan: RepositionPlan) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            done(True, plan)

        def fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            msg = str(error) if isinstance(error, JitenError) else f"Couldn't load frequency list: {error}"
            done(False, msg)

        self.run_background(work, ok, fail)

    def _apply_reorder_plan(self, plan: RepositionPlan) -> RepositionResult:
        col = getattr(self.mw, "col", None)
        if col is None or self.anki_closing():
            return RepositionResult(repositioned_count=0, skipped_count=0)
        res = apply_reposition_plan(col, plan)
        if res.repositioned_count > 0:
            try:
                self.mw.reset()
            except Exception:
                pass
        return res
