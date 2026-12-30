"""Runtime controller for Jiten Deck Tools (Suspend Known Cards and Frequency Reorder)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import time
from typing import Any, Callable

from aqt.qt import QAction

from ..anki_helpers import iter_chunks, list_selectable_decks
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
from .sentence_order import (
    SentenceCard,
    SentenceCheckStopped,
    SentenceProgress,
    collect_sentence_cards,
    find_unknown_words,
    known_sentence_field,
    list_note_fields,
    plan_sentence_order,
)
from .suspend import (
    AUTO_SUSPEND_SYNC_LOOKBACK_MS,
    AUTO_SUSPEND_SYNC_UNDO_LABEL,
    DuplicateNewCardIndex,
    REVERT_SUSPEND_UNDO_LABEL,
    RevertResult,
    SUSPEND_KNOWN_UNDO_LABEL,
    SuspendApplyResult,
    SuspendPlan,
    UNSUSPEND_ALL_UNDO_LABEL,
    allowed_cross_notetype_ords,
    apply_suspend_plan,
    build_duplicate_new_card_index,
    build_known_state_index,
    collect_new_deck_cards,
    collect_resolved_word_keys,
    connected_jiten_deck_ids,
    count_tagged_suspended,
    count_unsuspend_all_status,
    match_known_cards,
    max_revlog_id,
    revert_suspend_batch,
    suspend_duplicate_new_cards_for_review,
    suspend_duplicate_new_cards_for_sync,
    unsuspend_all_tagged,
)
from .ui import ReorderFrequencyDialog, SuspendKnownDialog


@dataclass
class _SuspendUndoEntry:
    step: int
    profile: str
    kind: str  # "suspend", "revert", "auto_suspend", or "auto_suspend_sync"
    card_ids: list[int]
    batch_id: int = 0
    op_name: str = ""
    undone: bool = False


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
        notify_after_sync: Callable[[str, int], None] | None = None,
        schedule: Callable[[int, Callable[[], None]], None] | None = None,
        run_background: Callable[[Callable[[], Any], Callable[[Any], None], Callable[[Exception], None]], None],
        run_with_collection: Callable[[Callable[[Any], Any], Callable[[Any], None], Callable[[Exception], None]], None] | None = None,
        imported_store: ImportedDeckStore | None = None,
        on_update_linked_deck: Callable[[int], None] | None = None,
        on_link_anki_deck: Callable[[int], None] | None = None,
        on_unlink_anki_deck: Callable[[int], None] | None = None,
        has_cached_update: Callable[[int], bool] | None = None,
        on_status_changed: Callable[[], None] | None = None,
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
        self.notify_after_sync = notify_after_sync or notify
        self.schedule = schedule
        self.run_background = run_background
        self.run_with_collection = run_with_collection
        self.imported_store = imported_store
        self.on_update_linked_deck = on_update_linked_deck
        self.on_link_anki_deck = on_link_anki_deck
        self.on_unlink_anki_deck = on_unlink_anki_deck
        self.has_cached_update = has_cached_update
        self.on_status_changed = on_status_changed

        self._dialog: SuspendKnownDialog | None = None
        self._reorder_dialog: ReorderFrequencyDialog | None = None
        self._freq_cache = SessionCache(max_entries=16, ttl_seconds=1800.0)
        self._custom_lists_cache: list[Any] | None = None
        self._custom_lists_key: str = ""
        self._custom_lists_no_plus_key: str = ""
        self._last_session_batch_id: int | None = None
        self._undo_entries: deque[_SuspendUndoEntry] = deque(maxlen=100)
        self._dup_index: DuplicateNewCardIndex | None = None
        self._dup_index_dirty: bool = True
        self._dup_index_building: bool = False
        self._dup_index_gen: int = 0
        self._in_auto_suspend: bool = False
        self._review_auto_suspended_cids: set[int] = set()
        self._pre_sync_window_ms: int | None = None
        self._pre_sync_revlog_ids: set[int] | None = None
        self._pre_sync_profile: str = ""
        self._skip_sync_catchup: bool = False
        self._sync_catchup_inflight: bool = False
        self._sync_catchup_rerun: bool = False
        self._scan_seq: int = 0
        self._reorder_seq: int = 0
        self._reorder_progress: SentenceProgress | None = None

    def invalidate_duplicate_index(self) -> None:
        self._dup_index = None
        self._dup_index_dirty = True
        self._dup_index_gen += 1

    @staticmethod
    def _auto_suspend_active(settings: Settings) -> bool:
        return bool(
            settings.setup_done
            and settings.deck_tools.enabled
            and settings.deck_tools.auto_suspend_duplicates
        )

    @staticmethod
    def _dup_cursor_key(profile: str) -> str:
        return f"dup_cursor:{profile}"

    def _init_dup_enabled_at_ms(self, col: Any, profile: str, *, force: bool = False) -> int:
        key = self._dup_cursor_key(profile)
        meta = self.store.get_meta(key)
        if not force:
            raw = meta.get("enabled_at_ms")
            if isinstance(raw, (int, float)) and int(raw) > 0:
                return int(raw)
        ts = max(int(time.time() * 1000), max_revlog_id(col))
        updated = dict(meta)
        updated["enabled_at_ms"] = ts
        if force:
            updated.pop("pending_cids", None)
        self.store.set_meta(key, updated)
        return ts

    def _get_pending_sync_cids(self, profile: str) -> list[int]:
        raw = self.store.get_meta(self._dup_cursor_key(profile)).get("pending_cids")
        if not isinstance(raw, list):
            return []
        return [int(c) for c in raw if isinstance(c, int) and c > 0]

    def _set_pending_sync_cids(self, profile: str, card_ids: list[int]) -> None:
        key = self._dup_cursor_key(profile)
        meta = dict(self.store.get_meta(key))
        clean = sorted({int(c) for c in card_ids if int(c) > 0})
        if clean:
            meta["pending_cids"] = clean
        else:
            meta.pop("pending_cids", None)
        self.store.set_meta(key, meta)

    def _capture_pre_sync_revlog(self, col: Any, profile: str) -> None:
        enabled_at_ms = self._init_dup_enabled_at_ms(col, profile, force=False)
        now_ms = int(time.time() * 1000)
        window_ms = max(enabled_at_ms, now_ms - AUTO_SUSPEND_SYNC_LOOKBACK_MS)
        self._pre_sync_window_ms = window_ms
        self._pre_sync_profile = profile
        self._pre_sync_revlog_ids = {
            int(r[0]) for r in col.db.all("select id from revlog where id > ?", window_ms)
        }

    def on_profile_open(self) -> None:
        self._close_dialog()
        self._freq_cache.clear()
        self._custom_lists_cache = None
        self._custom_lists_key = ""
        self._custom_lists_no_plus_key = ""
        self._last_session_batch_id = None
        self._undo_entries.clear()
        self._review_auto_suspended_cids.clear()
        self._pre_sync_window_ms = None
        self._pre_sync_revlog_ids = None
        self._pre_sync_profile = ""
        self._skip_sync_catchup = False
        self._dup_index_building = False
        self._sync_catchup_inflight = False
        self._sync_catchup_rerun = False
        self._scan_seq += 1
        self._reorder_seq += 1
        self.invalidate_duplicate_index()
        col = getattr(self.mw, "col", None)
        if col is not None and self._auto_suspend_active(self.get_settings()):
            profile = self.get_profile_name()
            self._init_dup_enabled_at_ms(col, profile, force=False)
            if self._get_pending_sync_cids(profile) and self.schedule is not None:
                gen = self.get_profile_gen()
                self.schedule(
                    1500,
                    lambda: self.drain_pending_sync_catchup() if gen == self.get_profile_gen() else None,
                )

    def on_profile_close(self) -> None:
        self._close_dialog()
        self._freq_cache.clear()
        self._custom_lists_cache = None
        self._custom_lists_key = ""
        self._custom_lists_no_plus_key = ""
        self._last_session_batch_id = None
        self._undo_entries.clear()
        self._review_auto_suspended_cids.clear()
        self._skip_sync_catchup = True
        self._dup_index_building = False
        self._sync_catchup_inflight = False
        self._sync_catchup_rerun = False
        self._scan_seq += 1
        self._reorder_seq += 1
        col = getattr(self.mw, "col", None)
        if col is not None and self._auto_suspend_active(self.get_settings()):
            try:
                self._capture_pre_sync_revlog(col, self.get_profile_name())
            except Exception:
                self._pre_sync_window_ms = None
                self._pre_sync_revlog_ids = None
        else:
            self._pre_sync_window_ms = None
            self._pre_sync_revlog_ids = None
            self._pre_sync_profile = ""
        self.invalidate_duplicate_index()

    def on_settings_saved(self, previous: Settings, settings: Settings) -> None:
        if previous.account_key_id != settings.account_key_id:
            self._freq_cache.clear()
            self._custom_lists_cache = None
            self._custom_lists_key = ""
            self._custom_lists_no_plus_key = ""
            if self._dialog is not None:
                self._dialog._invalidate_plan()  # Its preview belongs to the old account.
            if self._reorder_dialog is not None:
                self._reorder_dialog.account_changed()
        if previous.deck_tools.enabled and not settings.deck_tools.enabled:
            self._close_dialog()
        prev_active = self._auto_suspend_active(previous)
        now_active = self._auto_suspend_active(settings)
        if not prev_active and now_active:
            col = getattr(self.mw, "col", None)
            if col is not None:
                self._init_dup_enabled_at_ms(col, self.get_profile_name(), force=True)
        elif prev_active and not now_active:
            self._set_pending_sync_cids(self.get_profile_name(), [])
        self.invalidate_duplicate_index()

    def _close_dialog(self) -> None:
        self._scan_seq += 1
        self._reorder_seq += 1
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

            act_order = QAction("Reorder new cards…", menu)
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
                if self.on_unlink_anki_deck is not None:
                    act_unlink = QAction("Unlink from Jiten…", menu)
                    act_unlink.triggered.connect(
                        lambda _checked=False, did=int(deck_id): self.on_unlink_anki_deck(did)  # type: ignore[misc]
                    )
                    menu.addAction(act_unlink)
            elif self.on_link_anki_deck is not None:
                act_link = QAction("Link to Jiten…", menu)
                act_link.triggered.connect(
                    lambda _checked=False, did=int(deck_id): self.on_link_anki_deck(did)  # type: ignore[misc]
                )
                menu.addAction(act_link)

    def list_batches(self) -> list[dict]:
        return self.store.list_suspend_batches(self.get_profile_name(), limit=10)

    def tagged_counts(self) -> tuple[int, int]:
        return count_tagged_suspended(getattr(self.mw, "col", None), self.store, self.get_profile_name())

    def suspend_status_info(self) -> tuple[str, bool, bool]:
        """Returns (summary_text, can_undo_last, can_unsuspend_all) for Settings -> Deck Tools."""
        batches = self.list_batches()
        susp_cards, tagged_notes, untracked_cards = count_unsuspend_all_status(
            getattr(self.mw, "col", None),
            self.store,
            self.get_profile_name(),
        )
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
        if untracked_cards > 0:
            u_noun = "card" if untracked_cards == 1 else "cards"
            parts.append(
                f"{untracked_cards:,} tagged {u_noun} without local Jiten history (check tag:jiten::suspended in Browser)."
            )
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
        self._scan_seq += 1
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

        profile = self.get_profile_name()
        gen = self.get_profile_gen()
        self._scan_seq += 1
        req_seq = self._scan_seq
        links = self.imported_store.load(profile) if self.imported_store is not None else []
        note_word_ids = (
            ImportedDeckStore.note_word_ids_from_links(links)
            if self.imported_store is not None
            else None
        )

        def run_local_scan(target_col: Any) -> Any:
            deck_field_maps = (
                ImportedDeckStore.deck_field_maps_from_links(links, target_col)
                if self.imported_store is not None
                else None
            )
            return collect_new_deck_cards(
                target_col,
                deck_id,
                settings,
                self.store,
                include_subdecks=include_subdecks,
                note_word_ids=note_word_ids,
                deck_field_maps=deck_field_maps,
            )

        def after_local_scan(scan: Any) -> None:
            if gen != self.get_profile_gen() or self.anki_closing() or req_seq != self._scan_seq:
                return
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
                if gen != self.get_profile_gen() or self.anki_closing() or req_seq != self._scan_seq:
                    return
                done(True, plan)

            def fail(error: Exception) -> None:
                if gen != self.get_profile_gen() or self.anki_closing() or req_seq != self._scan_seq:
                    return
                msg = str(error) if isinstance(error, JitenError) else f"Couldn't scan Jiten vocabulary: {error}"
                done(False, msg)

            self.run_background(work, ok, fail)

        def local_scan_failed(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing() or req_seq != self._scan_seq:
                return
            done(False, f"Couldn't scan deck: {error}")

        if self.run_with_collection is not None:
            self.run_with_collection(run_local_scan, after_local_scan, local_scan_failed)
        else:
            after_local_scan(run_local_scan(col))

    def _remember_undo(
        self,
        col: Any,
        profile: str,
        kind: str,
        card_ids: list[int],
        *,
        batch_id: int = 0,
    ) -> None:
        if not card_ids or not hasattr(col, "undo_status"):
            return
        try:
            status = col.undo_status()
            if kind == "auto_suspend" or status.undo.startswith("Jiten: "):
                self._undo_entries.append(
                    _SuspendUndoEntry(
                        step=int(status.last_step),
                        profile=profile,
                        kind=kind,
                        card_ids=list(card_ids),
                        batch_id=int(batch_id),
                        op_name=str(status.undo or ""),
                    )
                )
        except Exception:
            pass

    @staticmethod
    def _undo_kind_for_op(op_name: str) -> str:
        if op_name == SUSPEND_KNOWN_UNDO_LABEL:
            return "suspend"
        if op_name == AUTO_SUSPEND_SYNC_UNDO_LABEL:
            return "auto_suspend_sync"
        if op_name in (REVERT_SUSPEND_UNDO_LABEL, UNSUSPEND_ALL_UNDO_LABEL):
            return "revert"
        # Anki localizes "Answer Card", so merged review auto-suspend entries fall back to step/op matching.
        return "auto_suspend"

    def _load_duplicate_index_inputs(
        self,
        col: Any,
        settings: Settings,
        profile: str,
    ) -> tuple[set[int], dict[int, tuple[int, int]] | None, dict[tuple[int, int], dict[str, str]] | None]:
        links = self.imported_store.live_links(profile, col) if self.imported_store is not None else []
        connected_dids = connected_jiten_deck_ids(col, settings, self.imported_store, profile, links=links)
        if not connected_dids:
            return set(), None, None
        note_word_ids = (
            ImportedDeckStore.note_word_ids_from_links(links)
            if self.imported_store is not None
            else None
        )
        deck_field_maps = (
            ImportedDeckStore.deck_field_maps_from_links(links, col)
            if self.imported_store is not None
            else None
        )
        return connected_dids, note_word_ids, deck_field_maps

    def _build_duplicate_index(self, col: Any, settings: Settings, profile: str) -> DuplicateNewCardIndex:
        connected_dids, note_word_ids, deck_field_maps = self._load_duplicate_index_inputs(col, settings, profile)
        if not connected_dids:
            return DuplicateNewCardIndex()
        return build_duplicate_new_card_index(
            col,
            connected_dids,
            settings,
            note_word_ids=note_word_ids,
            deck_field_maps=deck_field_maps,
        )

    def _warm_duplicate_index_async(self) -> None:
        if (
            self._dup_index_building
            or self._sync_catchup_inflight
            or self.anki_closing()
            or self.run_with_collection is None
        ):
            return
        col = getattr(self.mw, "col", None)
        if col is None:
            return
        settings = self.get_settings()
        if not self._auto_suspend_active(settings):
            return
        profile = self.get_profile_name()
        connected_dids, note_word_ids, deck_field_maps = self._load_duplicate_index_inputs(col, settings, profile)
        if not connected_dids:
            self._dup_index = DuplicateNewCardIndex()
            self._dup_index_dirty = False
            return
        profile_gen = self.get_profile_gen()
        index_gen = self._dup_index_gen
        self._dup_index_building = True

        def op(bg_col: Any) -> DuplicateNewCardIndex:
            return build_duplicate_new_card_index(
                bg_col,
                connected_dids,
                settings,
                note_word_ids=note_word_ids,
                deck_field_maps=deck_field_maps,
            )

        def ok(index: DuplicateNewCardIndex) -> None:
            if profile_gen != self.get_profile_gen():
                return
            self._dup_index_building = False
            if self.anki_closing():
                return
            if index_gen != self._dup_index_gen:
                self._rewarm_duplicate_index_in_review()
                return
            self._dup_index = index
            self._dup_index_dirty = False

        def fail(error: Exception) -> None:
            print(f"Jiten Suite: duplicate index build failed: {type(error).__name__}: {error}")
            if profile_gen != self.get_profile_gen():
                return
            self._dup_index_building = False

        self.run_with_collection(op, ok, fail)

    def _rewarm_duplicate_index_in_review(self) -> None:
        """Rebuilds a discarded index in the background so the next answer doesn't have to."""
        if getattr(self.mw, "state", None) == "review" and (self._dup_index is None or self._dup_index_dirty):
            self._warm_duplicate_index_async()

    def on_state_change(self, new_state: str, old_state: str) -> None:
        if self.anki_closing():
            return
        if new_state == "review" and old_state != "review":
            self._review_auto_suspended_cids.clear()
            if self._dup_index is None or self._dup_index_dirty:
                self._warm_duplicate_index_async()
        elif old_state == "review" and new_state != "review":
            if self._review_auto_suspended_cids:
                count = len(self._review_auto_suspended_cids)
                self._review_auto_suspended_cids.clear()
                noun = "card" if count == 1 else "cards"
                self.notify(f"Jiten: Suspended {count:,} duplicate new {noun} in other decks.", 5000)

    def on_reviewer_did_answer_card(self, card: Any, ease: int) -> list[int]:
        if int(ease or 0) < 2 or self.anki_closing():
            return []
        col = getattr(self.mw, "col", None)
        if col is None:
            return []
        settings = self.get_settings()
        if not self._auto_suspend_active(settings):
            return []
        profile = self.get_profile_name()
        if self._dup_index is None or self._dup_index_dirty:
            self._dup_index = self._build_duplicate_index(col, settings, profile)
            self._dup_index_dirty = False
            self._dup_index_gen += 1

        connected_dids = set(self._dup_index.deck_ids)
        if not connected_dids:
            return []
        raw_odid = int(getattr(card, "odid", 0) or 0)
        raw_did = int(getattr(card, "did", 0) or 0)
        if (raw_odid or raw_did) not in connected_dids:
            return []

        cross_nt = bool(settings.deck_tools.auto_suspend_cross_notetype)
        cross_ords = allowed_cross_notetype_ords(col, settings) if cross_nt else None
        self._in_auto_suspend = True
        try:
            cids = suspend_duplicate_new_cards_for_review(
                col,
                self.store,
                profile,
                card,
                settings=settings,
                index=self._dup_index,
                connected_dids=connected_dids,
                note_word_ids=self._dup_index.note_word_ids,
                deck_field_maps=self._dup_index.deck_field_maps,
                cross_notetype=cross_nt,
                allowed_cross_ords=cross_ords,
            )
        finally:
            self._in_auto_suspend = False

        if cids:
            self._remember_undo(col, profile, "auto_suspend", cids)
            self._review_auto_suspended_cids.update(cids)
            self._notify_status_changed()
        return cids

    def on_anki_sync_will_start(self) -> None:
        col = getattr(self.mw, "col", None)
        settings = self.get_settings()
        if self.anki_closing():
            self._skip_sync_catchup = True
            if self._pre_sync_window_ms is None and col is not None and self._auto_suspend_active(settings):
                try:
                    self._capture_pre_sync_revlog(col, self.get_profile_name())
                except Exception:
                    pass
            return
        self._skip_sync_catchup = False
        if not self._auto_suspend_active(settings):
            self._pre_sync_window_ms = None
            self._pre_sync_revlog_ids = None
            self._pre_sync_profile = ""
            return
        if col is None:
            return
        self._capture_pre_sync_revlog(col, self.get_profile_name())

    @staticmethod
    def _filter_connected_reviewed_cids(
        col: Any,
        reviewed_cids: list[int],
        connected_dids: set[int],
    ) -> list[int]:
        if col is None or not reviewed_cids or not connected_dids:
            return []
        ordered = list(dict.fromkeys(int(c) for c in reviewed_cids if int(c or 0) > 0))
        if not ordered:
            return []
        eligible: set[int] = set()
        for chunk in iter_chunks(ordered, 500):
            placeholders = ",".join("?" for _ in chunk)
            rows = col.db.all(
                f"select id, did, odid from cards where id in ({placeholders}) and reps > 0 and type != 0",
                *chunk,
            )
            for cid_raw, did_raw, odid_raw in rows:
                home_did = int(odid_raw or 0) or int(did_raw or 0)
                if home_did in connected_dids:
                    eligible.add(int(cid_raw))
        return [cid for cid in ordered if cid in eligible]

    def _remove_pending_sync_cids(self, profile: str, processed_cids: list[int]) -> None:
        if not processed_cids:
            return
        existing = self._get_pending_sync_cids(profile)
        if not existing:
            return
        drop = {int(c) for c in processed_cids}
        remaining = [cid for cid in existing if cid not in drop]
        if len(remaining) != len(existing):
            self._set_pending_sync_cids(profile, remaining)

    def _apply_sync_duplicate_catchup(
        self,
        col: Any,
        settings: Settings,
        profile: str,
        reviewed_cids: list[int],
        index: DuplicateNewCardIndex,
    ) -> list[int]:
        connected_dids = set(index.deck_ids)
        if not connected_dids or not reviewed_cids:
            return []
        cross_nt = bool(settings.deck_tools.auto_suspend_cross_notetype)
        cross_ords = allowed_cross_notetype_ords(col, settings) if cross_nt else None

        self._in_auto_suspend = True
        try:
            suspended = suspend_duplicate_new_cards_for_sync(
                col,
                self.store,
                profile,
                reviewed_cids,
                settings=settings,
                index=index,
                connected_dids=connected_dids,
                note_word_ids=index.note_word_ids,
                deck_field_maps=index.deck_field_maps,
                cross_notetype=cross_nt,
                allowed_cross_ords=cross_ords,
            )
        finally:
            self._in_auto_suspend = False

        if suspended:
            self._remember_undo(col, profile, "auto_suspend_sync", suspended)
            try:
                self.mw.reset()
            except Exception:
                pass
            self._notify_status_changed()
            noun = "card" if len(suspended) == 1 else "cards"
            self.notify_after_sync(
                f"Jiten: Suspended {len(suspended):,} duplicate new {noun} in other decks after sync.",
                5500,
            )
        return suspended

    def _run_sync_duplicate_catchup(
        self,
        col: Any,
        settings: Settings,
        profile: str,
        reviewed_cids: list[int],
    ) -> list[int]:
        if not reviewed_cids:
            return []
        connected_dids, note_word_ids, deck_field_maps = self._load_duplicate_index_inputs(col, settings, profile)
        if not connected_dids:
            return []
        relevant_cids = self._filter_connected_reviewed_cids(col, reviewed_cids, connected_dids)
        if not relevant_cids:
            return []
        index = build_duplicate_new_card_index(
            col,
            connected_dids,
            settings,
            note_word_ids=note_word_ids,
            deck_field_maps=deck_field_maps,
        )
        return self._apply_sync_duplicate_catchup(col, settings, profile, relevant_cids, index)

    def _dispatch_sync_duplicate_catchup(
        self,
        col: Any,
        settings: Settings,
        profile: str,
        reviewed_cids: list[int],
        *,
        clear_pending: bool,
    ) -> list[int]:
        if not reviewed_cids:
            if clear_pending:
                self._set_pending_sync_cids(profile, [])
            return []
        if self.run_with_collection is None:
            suspended = self._run_sync_duplicate_catchup(col, settings, profile, reviewed_cids)
            if clear_pending:
                self._remove_pending_sync_cids(profile, reviewed_cids)
            return suspended

        index_inputs = self._load_duplicate_index_inputs(col, settings, profile)
        connected_dids, note_word_ids, deck_field_maps = index_inputs
        relevant_cids = (
            self._filter_connected_reviewed_cids(col, reviewed_cids, connected_dids)
            if connected_dids
            else []
        )
        if not relevant_cids:
            if clear_pending:
                self._remove_pending_sync_cids(profile, reviewed_cids)
            return []

        # Persist relevant incoming cids before launching background indexing so closing or errors never drop them.
        existing_pending = self._get_pending_sync_cids(profile)
        dropped_irrelevant = set(reviewed_cids) - set(relevant_cids)
        merged_pending = [cid for cid in existing_pending if cid not in dropped_irrelevant] + relevant_cids
        self._set_pending_sync_cids(profile, merged_pending)

        if self._sync_catchup_inflight:
            self._sync_catchup_rerun = True
            return []

        profile_gen = self.get_profile_gen()
        index_gen = self._dup_index_gen
        batch_cids = list(relevant_cids)
        self._sync_catchup_inflight = True

        def op(bg_col: Any) -> DuplicateNewCardIndex:
            return build_duplicate_new_card_index(
                bg_col,
                connected_dids,
                settings,
                note_word_ids=note_word_ids,
                deck_field_maps=deck_field_maps,
            )

        def ok(index: DuplicateNewCardIndex) -> None:
            if profile_gen != self.get_profile_gen():
                return
            self._sync_catchup_inflight = False
            if self.anki_closing():
                return
            live_col = getattr(self.mw, "col", None)
            live_settings = self.get_settings()
            if live_col is None or not self._auto_suspend_active(live_settings):
                return
            # Links or settings changed while indexing (e.g. a deck was unlinked): start over with the
            # current ones. Anki also refreshes after every sync, so the generation alone isn't enough.
            live_inputs = self._load_duplicate_index_inputs(live_col, live_settings, profile)
            if live_inputs != index_inputs or live_settings != settings:
                self._sync_catchup_rerun = False
                self.drain_pending_sync_catchup()
                return
            if index_gen == self._dup_index_gen:
                self._dup_index = index
                self._dup_index_dirty = False
            # Turning the option off clears pending reviews, even if it's back on by now.
            pending = set(self._get_pending_sync_cids(profile))
            still_pending = [cid for cid in batch_cids if cid in pending]
            if still_pending:
                self._apply_sync_duplicate_catchup(live_col, live_settings, profile, still_pending, index)
                self._remove_pending_sync_cids(profile, still_pending)
            if self._sync_catchup_rerun:
                self._sync_catchup_rerun = False
                self.drain_pending_sync_catchup()

        def fail(error: Exception) -> None:
            print(f"Jiten Suite: post-sync duplicate check failed: {type(error).__name__}: {error}")
            if profile_gen != self.get_profile_gen():
                return
            self._sync_catchup_inflight = False
            self._sync_catchup_rerun = False

        self.run_with_collection(op, ok, fail)
        return []

    def drain_pending_sync_catchup(self) -> list[int]:
        """Processes incoming remote reviews that arrived during a previous closing sync."""
        if self.anki_closing():
            return []
        col = getattr(self.mw, "col", None)
        if col is None:
            return []
        settings = self.get_settings()
        if not self._auto_suspend_active(settings):
            return []
        profile = self.get_profile_name()
        pending = self._get_pending_sync_cids(profile)
        if not pending:
            return []
        return self._dispatch_sync_duplicate_catchup(col, settings, profile, pending, clear_pending=True)

    def on_anki_sync_finished(self) -> list[int]:
        self.invalidate_duplicate_index()
        window_ms = self._pre_sync_window_ms
        pre_ids = self._pre_sync_revlog_ids
        pre_profile = self._pre_sync_profile
        skip = self._skip_sync_catchup
        self._pre_sync_window_ms = None
        self._pre_sync_revlog_ids = None
        self._pre_sync_profile = ""
        self._skip_sync_catchup = False
        col = getattr(self.mw, "col", None)
        if col is None:
            return []
        settings = self.get_settings()
        if not self._auto_suspend_active(settings):
            return []

        new_cids: list[int] = []
        seen_cids: set[int] = set()
        if window_ms is not None and pre_ids is not None:
            rows = col.db.all(
                "select id, cid from revlog where id > ? and ease >= 2 and not (type = 3 and factor = 0)",
                window_ms,
            )
            for rid_raw, cid_raw in rows:
                rid = int(rid_raw)
                cid = int(cid_raw)
                if rid in pre_ids or cid <= 0 or cid in seen_cids:
                    continue
                seen_cids.add(cid)
                new_cids.append(cid)

        profile = pre_profile or self.get_profile_name()
        if skip or self.anki_closing():
            if new_cids:
                existing = self._get_pending_sync_cids(profile)
                self._set_pending_sync_cids(profile, existing + new_cids)
            return []

        pending = self._get_pending_sync_cids(profile)
        if pending:
            for cid in pending:
                if cid not in seen_cids:
                    seen_cids.add(cid)
                    new_cids.append(cid)
        return self._dispatch_sync_duplicate_catchup(
            col,
            settings,
            profile,
            new_cids,
            clear_pending=bool(pending),
        )

    def _notify_status_changed(self) -> None:
        if self.on_status_changed is not None:
            try:
                self.on_status_changed()
            except Exception:
                pass

    def _apply_plan(self, plan: SuspendPlan, add_tag: bool) -> SuspendApplyResult:
        col = getattr(self.mw, "col", None)
        if col is None or self.anki_closing():
            return SuspendApplyResult(batch_id=0, suspended_count=0, skipped_count=0, tag_added="")
        profile = self.get_profile_name()
        res = apply_suspend_plan(col, self.store, profile, plan, add_tag=add_tag)
        if res.suspended_count > 0:
            if res.batch_id > 0:
                self._last_session_batch_id = int(res.batch_id)
                self._remember_undo(col, profile, "suspend", res.suspended_card_ids, batch_id=res.batch_id)
            try:
                self.mw.reset()
            except Exception:
                pass
            self._notify_status_changed()
        return res

    def on_undo(self, out: Any) -> None:
        op = str(getattr(out, "operation", "") or "")
        counter = int(getattr(out, "counter", -1))
        target_kind = self._undo_kind_for_op(op)
        changed = False
        for entry in self._undo_entries:
            if entry.step != counter or entry.undone or entry.kind != target_kind:
                continue
            if entry.kind == "suspend":
                if entry.batch_id > 0:
                    self.store.delete_suspend_batch(entry.profile, entry.batch_id)
                    if self._last_session_batch_id == entry.batch_id:
                        self._last_session_batch_id = None
                self.store.remove_tracked_suspended_cards(entry.profile, entry.card_ids)
                self.invalidate_duplicate_index()
            elif entry.kind == "auto_suspend_sync":
                self.store.remove_tracked_suspended_cards(entry.profile, entry.card_ids)
                self.invalidate_duplicate_index()
            elif entry.kind == "auto_suspend":
                self.store.remove_tracked_suspended_cards(entry.profile, entry.card_ids)
                self._review_auto_suspended_cids.difference_update(entry.card_ids)
            else:
                self.store.add_tracked_suspended_cards(entry.profile, entry.card_ids)
            entry.undone = True
            changed = True
        if changed:
            self._notify_status_changed()

    def on_operation_did_execute(self, changes: Any, handler: Any = None) -> None:
        is_reviewer_answer = handler is not None and handler is getattr(self.mw, "reviewer", None)
        col = getattr(self.mw, "col", None)
        redone_auto_suspend = False

        if (getattr(changes, "card", False) or getattr(changes, "note", False)) and any(
            e.undone for e in self._undo_entries
        ):
            if col is not None and hasattr(col, "undo_status"):
                status = col.undo_status()
                redo_kind = self._undo_kind_for_op(str(status.undo or ""))
                changed = False
                expected_queue = -1 if redo_kind in ("suspend", "auto_suspend", "auto_suspend_sync") else 0
                for entry in self._undo_entries:
                    if not entry.undone or entry.kind != redo_kind or not entry.card_ids:
                        continue
                    if redo_kind == "auto_suspend" and (not entry.op_name or status.undo != entry.op_name):
                        continue
                    cid0 = entry.card_ids[0]
                    queue = col.db.scalar("select queue from cards where id=?", cid0)
                    if queue != expected_queue:
                        continue
                    if redo_kind in ("suspend", "auto_suspend_sync"):
                        self.store.add_tracked_suspended_cards(entry.profile, entry.card_ids)
                    elif redo_kind == "auto_suspend":
                        self.store.add_tracked_suspended_cards(entry.profile, entry.card_ids)
                        if getattr(self.mw, "state", None) == "review":
                            self._review_auto_suspended_cids.update(entry.card_ids)
                        redone_auto_suspend = True
                    else:
                        self.store.remove_tracked_suspended_cards(entry.profile, entry.card_ids)
                        self.invalidate_duplicate_index()
                    entry.undone = False
                    entry.step = int(status.last_step)
                    changed = True
                if not status.redo:
                    self._undo_entries = deque(
                        (e for e in self._undo_entries if not e.undone),
                        maxlen=self._undo_entries.maxlen,
                    )
                if changed:
                    self._notify_status_changed()

        if (
            not self._in_auto_suspend
            and not is_reviewer_answer
            and not redone_auto_suspend
            and (self._dup_index is not None or self._dup_index_building or self._sync_catchup_inflight)
            and (
                getattr(changes, "note", False)
                or getattr(changes, "deck", False)
                or getattr(changes, "notetype", False)
                or getattr(changes, "card", False)
            )
        ):
            self.invalidate_duplicate_index()
            self._rewarm_duplicate_index_in_review()

    def _revert_batch(self, batch_id: int) -> RevertResult:
        col = getattr(self.mw, "col", None)
        if col is None or self.anki_closing():
            return RevertResult(unsuspended_count=0, skipped_count=0, deck_name="")
        profile = self.get_profile_name()
        res = revert_suspend_batch(col, self.store, profile, batch_id)
        if res.restored_card_ids:
            self._remember_undo(col, profile, "revert", res.restored_card_ids)
        if self._last_session_batch_id == int(batch_id):
            self._last_session_batch_id = None
        if res.unsuspended_count > 0 or res.tags_removed > 0:
            self.invalidate_duplicate_index()
            try:
                self.mw.reset()
            except Exception:
                pass
            self._notify_status_changed()
        return res

    def _unsuspend_all(self) -> RevertResult:
        col = getattr(self.mw, "col", None)
        if col is None or self.anki_closing():
            return RevertResult(unsuspended_count=0, skipped_count=0, deck_name="", tags_removed=0)
        profile = self.get_profile_name()
        res = unsuspend_all_tagged(col, self.store, profile)
        if res.restored_card_ids:
            self._remember_undo(col, profile, "revert", res.restored_card_ids)
        self._last_session_batch_id = None
        if res.unsuspended_count > 0 or res.tags_removed > 0:
            self.invalidate_duplicate_index()
            try:
                self.mw.reset()
            except Exception:
                pass
            self._notify_status_changed()
        return res

    def unsuspend_all_from_settings(self) -> str:
        res = self._unsuspend_all()
        extra = ""
        if res.skipped_count > 0:
            s_noun = "card" if res.skipped_count == 1 else "cards"
            extra = f" Left {res.skipped_count:,} tagged {s_noun} without local Jiten history suspended."
        if res.unsuspended_count > 0:
            noun = "card" if res.unsuspended_count == 1 else "cards"
            return f"Restored {res.unsuspended_count:,} {noun} suspended by Jiten Deck Tools.{extra}"
        if res.tags_removed > 0:
            noun = "note" if res.tags_removed == 1 else "notes"
            return f"Cleared leftover Jiten suspend tags from {res.tags_removed:,} {noun}.{extra}"
        if extra:
            return extra.strip()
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
            on_list_fields=self._list_note_fields,
            get_sentence_field=self._sentence_field,
            on_field_chosen=self._save_sentence_field,
            on_cancel_preview=self._cancel_reorder_preview,
            get_progress=lambda: self._reorder_progress,
            saved_order=self._saved_reorder_order(),
            on_order_chosen=self._save_reorder_order,
            on_apply=self._apply_reorder_plan,
        )
        dlg.finished.connect(self._on_reorder_dialog_closed)
        self._reorder_dialog = dlg
        dlg.show()

    def _cancel_reorder_preview(self) -> None:
        self._reorder_seq += 1

    def _on_reorder_dialog_closed(self, _result: int) -> None:
        self._cancel_reorder_preview()
        if self._reorder_dialog is not None and self._reorder_dialog.closed_while_loading():
            self.notify("Jiten: Sorting stopped because you closed the window. No cards were moved.", 5000)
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

        def outdated() -> bool:
            return (
                gen != self.get_profile_gen()
                or self.anki_closing()
                or self.get_settings().account_key_id != expected_key
            )

        def ok(lists: Any) -> None:
            if outdated():
                return
            self._custom_lists_cache = list(lists)
            self._custom_lists_key = expected_key
            self._custom_lists_no_plus_key = ""
            done(True, list(lists))

        def fail(error: Exception) -> None:
            if outdated():
                return
            if isinstance(error, JitenError) and error.status == 403:
                self._custom_lists_no_plus_key = expected_key
                done(False, "Custom frequency lists require Jiten+.")
                return
            if isinstance(error, JitenError) and error.status == 401:
                done(False, "Jiten rejected your API key.")
                return
            done(False, str(error) if isinstance(error, JitenError) else f"Couldn't load lists: {error}")

        self.run_background(work, ok, fail)

    def _list_note_fields(self, deck_id: int, include_subdecks: bool) -> list[str]:
        col = getattr(self.mw, "col", None)
        return [] if col is None or self.anki_closing() else list_note_fields(col, deck_id, include_subdecks)

    def _reorder_order_key(self) -> str:
        return f"reorder_order:{self.get_profile_name()}"

    def _saved_reorder_order(self) -> dict[str, str]:
        """The sort order and frequency list last chosen in the reorder window."""
        try:
            return dict(self.store.get_meta(self._reorder_order_key()))
        except Exception:
            return {}

    def _save_reorder_order(self, name: str, value: str) -> None:
        try:
            self.store.set_meta(self._reorder_order_key(), {**self._saved_reorder_order(), name: value})
        except Exception as error:
            print(f"Jiten Suite: could not save the sort order: {error!r}")

    def _sentence_fields_key(self) -> str:
        return f"sentence_fields:{self.get_profile_name()}"

    def _saved_sentence_field(self, deck_id: int) -> str:
        try:
            return str(self.store.get_meta(self._sentence_fields_key()).get(str(deck_id)) or "")
        except Exception:
            return ""

    def _sentence_field(self, deck_id: int) -> str:
        """The field the user last chose for this deck, or else the one it certainly has."""
        saved = self._saved_sentence_field(deck_id)
        col = getattr(self.mw, "col", None)
        if saved or col is None or self.anki_closing():
            return saved
        links = self.imported_store.load(self.get_profile_name()) if self.imported_store is not None else []
        return known_sentence_field(col, deck_id, ImportedDeckStore.deck_field_maps_from_links(links, col))

    def _save_sentence_field(self, deck_id: int, field_name: str) -> None:
        try:
            key = self._sentence_fields_key()
            fields = {**self.store.get_meta(key), str(deck_id): field_name}
            self.store.set_meta(key, {did: name for did, name in fields.items() if name})
        except Exception as error:
            print(f"Jiten Suite: could not save the sentence field: {error!r}")

    def _run_sentence_preview(
        self, deck_id: int, include_subdecks: bool, field_name: str, done: Callable[[bool, Any], None]
    ) -> None:
        settings = self.get_settings()
        if not settings.api_key.strip():
            done(False, "Add a Jiten API key in Settings to sort by unknown words.")
            return
        gen = self.get_profile_gen()
        self._reorder_seq += 1
        req_seq = self._reorder_seq
        progress = self._reorder_progress = SentenceProgress()

        def stopped() -> bool:
            return gen != self.get_profile_gen() or self.anki_closing() or req_seq != self._reorder_seq

        def scan(col: Any) -> tuple[str, list[SentenceCard]]:
            return collect_sentence_cards(col, deck_id, field_name, include_subdecks=include_subdecks)

        def after_scan(result: tuple[str, list[SentenceCard]]) -> None:
            if stopped():
                return
            deck_name, cards = result

            def work() -> RepositionPlan:
                client = JitenClient(settings.base_url, settings.api_key, timeout=45.0)
                found = find_unknown_words(client, (card.sentence for card in cards), stopped=stopped, progress=progress)
                return plan_sentence_order(deck_id, deck_name, cards, found, include_subdecks=include_subdecks)

            self.run_background(work, lambda plan: None if stopped() else done(True, plan), fail)

        def fail(error: Exception) -> None:
            if stopped() or isinstance(error, SentenceCheckStopped):
                return
            done(False, str(error) if isinstance(error, JitenError) else f"Couldn't check the sentences: {error}")

        if self.run_with_collection is not None:
            self.run_with_collection(scan, after_scan, fail)
        else:
            after_scan(scan(self.mw.col))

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
        if source_key.startswith("sentence:"):
            self._run_sentence_preview(deck_id, include_subdecks, source_key.split(":", 1)[1], done)
            return

        profile = self.get_profile_name()
        gen = self.get_profile_gen()
        self._reorder_seq += 1
        req_seq = self._reorder_seq
        links = self.imported_store.load(profile) if self.imported_store is not None else []

        def run_local_scan(target_col: Any) -> tuple[str, list[Any]]:
            deck_field_maps = (
                ImportedDeckStore.deck_field_maps_from_links(links, target_col)
                if self.imported_store is not None
                else {}
            )
            return collect_reposition_candidates(
                target_col,
                deck_id,
                settings,
                include_subdecks=include_subdecks,
                deck_field_maps=deck_field_maps,
            )

        def after_local_scan(scan_result: tuple[str, list[Any]]) -> None:
            if gen != self.get_profile_gen() or self.anki_closing() or req_seq != self._reorder_seq:
                return
            deck_name, candidates = scan_result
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
                if gen != self.get_profile_gen() or self.anki_closing() or req_seq != self._reorder_seq:
                    return
                done(True, plan)

            def fail(error: Exception) -> None:
                if gen != self.get_profile_gen() or self.anki_closing() or req_seq != self._reorder_seq:
                    return
                msg = str(error) if isinstance(error, JitenError) else f"Couldn't load frequency list: {error}"
                done(False, msg)

            self.run_background(work, ok, fail)

        def local_scan_failed(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing() or req_seq != self._reorder_seq:
                return
            done(False, f"Couldn't scan deck: {error}")

        if self.run_with_collection is not None:
            self.run_with_collection(run_local_scan, after_local_scan, local_scan_failed)
        else:
            after_local_scan(run_local_scan(col))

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
