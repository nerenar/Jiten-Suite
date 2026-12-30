"""Wires Jiten Sync, Coverage, Deck Importer, Card Info, and Deck Tools into Anki."""

from __future__ import annotations

import html
import json
import os
import textwrap
import time
import traceback
from concurrent.futures import Future
from typing import Any, Callable

from aqt import gui_hooks
from aqt import mw as _mw
from aqt.operations import QueryOp
from aqt.qt import QAction, QDesktopServices, QMenu, QUrl
from aqt.utils import tooltip

from .anki_helpers import is_cram_filtered_card, safe_deck_and_child_ids
from .card_info.controller import CardInfoController
from .client import JitenClient, JitenError, address_problem
from .coverage.cache import CacheStore
from .coverage.controller import CoverageController
from .covers import CoverCache, write_atomic
from .deck_tools.controller import DeckToolsController
from .imported_decks import ImportedDeckStore
from .importer.controller import ImporterController
from .settings import DeckSync, Settings, load_profile_settings, save_profile_settings
from .sync.auto import AutoSync
from .sync.backup import AutoBackup, profile_backup_dir
from .sync.collect import prune_missing_decks
from .sync.snapshot import SnapshotStore
from .sync.sync import (
    PushResult,
    SyncRunner,
    consume_new_unmapped_note_types,
    format_unmapped_note_types_notice,
)

ADDON = __name__.split(".")[0]
PACKAGE_DIR = os.path.dirname(__file__)
USER_FILES_DIR = os.path.join(PACKAGE_DIR, "user_files")
STATE_FILE = os.path.join(USER_FILES_DIR, "sync_state.sqlite")
BACKUP_ROOT = os.path.join(USER_FILES_DIR, "backups")
COVERS_DIR = os.path.join(USER_FILES_DIR, "covers")

WELCOME_DELAY_MS = 400
STATE_NOTICE_DELAY_MS = 1500
ANKI_SYNC_TOAST_GRACE_SECONDS = 2.0

_store: SnapshotStore | None = None
_runner: SyncRunner | None = None
_auto: AutoSync | None = None
_backup: AutoBackup | None = None
_coverage: CoverageController | None = None
_importer: ImporterController | None = None
_card_info: CardInfoController | None = None
_deck_tools: DeckToolsController | None = None
_dialog: Any = None
_welcome_dialog: Any = None
_preview_dialog: Any = None
_menu: Any = None
_sync_action: Any = None
_import_action: Any = None
_refresh_cov_action: Any = None
_suspend_known_action: Any = None
_reorder_freq_action: Any = None
_menu_separator: Any = None
_problems_shown: set[str] = set()
_profile_gen: int = 0
_uninstalling: bool = False
_preview_settings: Settings | None = None
_card_info_active: bool = False
_auto_suspend_active: bool = False
_cram_answer_cids: set[int] = set()
_deck_render_hook: Callable[..., Any] | None = None
_sync_dirty: bool = False
_sync_dirty_gen: int = 0
_last_anki_sync_finished: float = 0.0
# Sync decks removed this session because their Anki deck was deleted, with their list position.
_pruned_sync_decks: list[tuple[int, DeckSync]] = []


def _sync_hot_hook_flags(settings: Settings) -> None:
    global _card_info_active, _auto_suspend_active
    _card_info_active = bool(settings.setup_done and settings.card_info.enabled)
    _auto_suspend_active = bool(
        settings.setup_done and settings.deck_tools.enabled and settings.deck_tools.auto_suspend_duplicates
    )


class AnkiExecutor:
    """Runs a step in the background and reports back on the main thread."""

    def __init__(self, mw: Any):
        self.mw = mw

    def run(
        self,
        fn: Callable[..., Any],
        on_success: Callable[[Any], None],
        on_failure: Callable[[Exception], None],
        *,
        with_collection: bool,
        label: str | None,
    ) -> None:
        if with_collection:
            op = QueryOp(parent=self.mw, op=fn, success=on_success).failure(on_failure)
            if label:
                op = op.with_progress(label)
            op.run_in_background()
            return

        def done(future: Future) -> None:
            try:
                value = future.result()
            except Exception as error:  # noqa: BLE001
                on_failure(error)
                return
            on_success(value)

        if label:
            self.mw.taskman.with_progress(fn, done, parent=self.mw, label=label, uses_collection=False)
        else:
            self.mw.taskman.run_in_background(fn, done, uses_collection=False)


def _safe(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wraps Anki hooks so an unexpected error logs cleanly instead of disabling the hook."""

    def run(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            return None

    run.__name__ = getattr(fn, "__name__", "jiten_suite_hook")
    return run


def _safe_filter(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wraps Anki filter hooks so an error preserves the incoming value instead of returning None."""

    def run(value: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(value, *args, **kwargs)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            return value

    run.__name__ = getattr(fn, "__name__", "jiten_suite_filter")
    return run


def _anki_closing() -> bool:
    if _uninstalling or not os.path.isdir(PACKAGE_DIR):
        return True
    return _mw.col is None or not _mw.isEnabled()


def _profile_name() -> str:
    pm = getattr(_mw, "pm", None)
    return (pm.name if pm is not None else None) or "default"


def _tip(text: str, period: int) -> None:
    if _anki_closing():
        return
    wrapped = "\n".join(textwrap.fill(line, width=60) if line else "" for line in text.splitlines())
    tooltip(html.escape(wrapped).replace("\n", "<br>"), period=period, parent=_mw)


def _tip_after_anki_sync(text: str, period: int) -> None:
    """Delays an automatic toast briefly so Anki's 'Collection synchronized.' toast stays visible."""
    if _last_anki_sync_finished > 0.0:
        remaining_s = _last_anki_sync_finished + ANKI_SYNC_TOAST_GRACE_SECONDS - time.monotonic()
        if remaining_s > 0.05:
            gen = _profile_gen
            _schedule(int(remaining_s * 1000), lambda: _tip(text, period) if gen == _profile_gen else None)
            return
    _tip(text, period)


def _on_anki_sync_will_start() -> None:
    if _auto is not None:
        _safe(_auto.sync_will_start)()
    if _deck_tools is not None:
        _safe(_deck_tools.on_anki_sync_will_start)()


def _on_anki_sync_finished() -> None:
    global _last_anki_sync_finished
    _last_anki_sync_finished = time.monotonic()
    if _auto is not None:
        _safe(_auto.sync_did_finish)()
    if _importer is not None:
        _safe(_importer.on_anki_sync_finished)()
    if _deck_tools is not None:
        _safe(_deck_tools.on_anki_sync_finished)()


def _schedule(ms: int, fn: Callable[[], None]) -> None:
    if _uninstalling:
        return
    _mw.progress.single_shot(ms, _safe(fn), True)


def _background(
    fn: Callable[[], Any],
    on_success: Callable[[Any], None],
    on_failure: Callable[[Exception], None],
) -> None:
    AnkiExecutor(_mw).run(fn, on_success, on_failure, with_collection=False, label=None)


def _background_with_collection(
    fn: Callable[[Any], Any],
    on_success: Callable[[Any], None],
    on_failure: Callable[[Exception], None],
) -> None:
    AnkiExecutor(_mw).run(fn, on_success, on_failure, with_collection=True, label=None)


def load_settings() -> Settings:
    return load_profile_settings(_mw.addonManager.getConfig(ADDON), _profile_name())


def _maybe_backup_if_idle() -> None:
    if _anki_closing():
        return
    if _backup is not None and _mw.col is not None and (_runner is None or not _runner.running):
        _backup.maybe_run()


def _dismiss_preview() -> None:
    if _preview_dialog is not None:
        try:
            _preview_dialog.force_close()
        except RuntimeError:
            pass


def _dismiss_welcome() -> None:
    if _welcome_dialog is not None:
        try:
            _welcome_dialog.force_close()
        except RuntimeError:
            pass


def _sync_settings_changed(previous: Settings, settings: Settings) -> bool:
    return (
        previous.api_key != settings.api_key
        or previous.base_url != settings.base_url
        or previous.setup_done != settings.setup_done
        or previous.sync_enabled != settings.sync_enabled
        or previous.auto_sync != settings.auto_sync
        or previous.decks != settings.decks
    )


def _toolbar_settings() -> Settings:
    return _preview_settings if _preview_settings is not None else load_settings()


def preview_settings(draft: Settings | None) -> None:
    """Applies transient visual settings live while the Settings dialog is open."""
    global _preview_settings
    if _uninstalling or _anki_closing():
        _preview_settings = None
        return
    old_tb = _toolbar_settings()
    old_sync_btn = old_tb.sync_enabled and old_tb.show_toolbar_button
    old_imp_btn = old_tb.setup_done and old_tb.importer.enabled and old_tb.importer.show_toolbar_button
    _preview_settings = draft
    new_tb = _toolbar_settings()
    new_sync_btn = new_tb.sync_enabled and new_tb.show_toolbar_button
    new_imp_btn = new_tb.setup_done and new_tb.importer.enabled and new_tb.importer.show_toolbar_button
    if _coverage is not None:
        _coverage.set_preview_settings(draft)
    if _importer is not None:
        _importer.set_preview_settings(draft)
    if _card_info is not None:
        _card_info.set_preview_settings(draft)
    if old_sync_btn != new_sync_btn or old_imp_btn != new_imp_btn:
        _refresh_toolbar()


def save_settings(settings: Settings, *, clear_backoff: bool = True) -> None:
    global _preview_settings, _sync_dirty
    if _uninstalling or not os.path.isdir(PACKAGE_DIR):
        return
    _preview_settings = None
    previous = load_settings()
    updated = save_profile_settings(_mw.addonManager.getConfig(ADDON), _profile_name(), settings)
    _mw.addonManager.writeConfig(ADDON, updated)
    _sync_hot_hook_flags(settings)

    if settings.setup_done:
        _dismiss_welcome()
    sync_changed = _sync_settings_changed(previous, settings)
    if sync_changed:
        _dismiss_preview()
        if previous.decks != settings.decks:
            _problems_shown.discard("confirm")
        if not settings.sync_enabled or previous.account_key_id != settings.account_key_id:
            _sync_dirty = False
        if clear_backoff and _auto is not None:
            _auto.settings_saved()
    if _coverage is not None:
        _coverage.on_settings_saved(previous, settings)
    if _importer is not None:
        _importer.on_settings_saved(previous, settings)
    if _card_info is not None:
        _card_info.on_settings_saved(previous, settings)
    if _deck_tools is not None:
        _deck_tools.on_settings_saved(previous, settings)

    _refresh_menu()
    _refresh_toolbar()
    if _dialog is not None:
        try:
            _dialog.sync_external_state(settings)
            if previous.decks != settings.decks:
                _dialog.reload_decks(settings.decks)
        except RuntimeError:
            pass
    _refresh_dialog()
    if (
        settings.setup_done
        and settings.sync_enabled
        and _backup is not None
        and _mw.col is not None
        and (sync_changed or previous.auto_backup != settings.auto_backup)
    ):
        scheduled_gen = _profile_gen
        _schedule(2_000, lambda: _maybe_backup_if_idle() if scheduled_gen == _profile_gen else None)


def open_backups_folder() -> None:
    try:
        folder = profile_backup_dir(BACKUP_ROOT, _profile_name())
        os.makedirs(folder, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
    except OSError as error:
        _tip(f"Couldn't open backups folder: {error}", 8000)


def _prune_missing_sync_decks(*, clear_backoff: bool = True) -> list[str]:
    if _anki_closing() or _mw.col is None:
        return []
    settings = load_settings()
    before = list(settings.decks)
    removed = prune_missing_decks(_mw.col, settings)
    if removed:
        kept = {deck.deck_id for deck in settings.decks}
        _pruned_sync_decks.extend((i, deck) for i, deck in enumerate(before) if deck.deck_id not in kept)
        save_settings(settings, clear_backoff=clear_backoff)
    return removed


def _restore_undeleted_sync_decks() -> None:
    """Restores sync configs for decks brought back via Undo."""
    if not _pruned_sync_decks or _mw.col is None:
        return
    back = [item for item in _pruned_sync_decks if _mw.col.decks.get(item[1].deck_id, default=False)]
    if not back:
        return
    _pruned_sync_decks[:] = [item for item in _pruned_sync_decks if item not in back]
    settings = load_settings()
    configured = {deck.deck_id for deck in settings.decks}
    missing = [item for item in back if item[1].deck_id not in configured]
    for index, deck in sorted(missing, key=lambda item: item[0]):
        settings.decks.insert(index, deck)
    if missing:
        save_settings(settings, clear_backoff=False)


def _on_finished(result: PushResult) -> None:
    global _sync_dirty
    if _auto is not None:
        _auto.on_finished(result)
    if result.profile_name and result.profile_name != _profile_name():
        return
    if result.ok and (result.scan_dirty_gen is None or result.scan_dirty_gen == _sync_dirty_gen):
        _sync_dirty = False
    if result.missing_decks:
        _prune_missing_sync_decks(clear_backoff=False)
    new_unmapped = (
        consume_new_unmapped_note_types(_store, _profile_name(), result.unmapped_note_types)
        if (result.ok and result.unmapped_note_types and _store is not None)
        else []
    )
    unmapped_text = format_unmapped_note_types_notice(new_unmapped) if new_unmapped else ""
    has_notice = bool(result.unmatched_words or result.config_problems or result.missing_decks or unmapped_text)
    if not result.automatic:
        if result.error_kind == "cancelled":
            period = 3500
        elif not result.ok:
            period = 9000
        elif unmapped_text:
            period = 9000
        elif result.cards_sent == 0 and not has_notice:
            period = 3500
        else:
            period = 7500 if has_notice else 5500
        msg = f"{result.summary()} {unmapped_text}" if unmapped_text else result.summary()
        _tip(msg, period)
    elif not result.ok and result.error_kind == "confirm":
        if "confirm" not in _problems_shown:
            _problems_shown.add("confirm")
            _tip_after_anki_sync(result.summary(), 10000)
    elif not result.ok and result.error_kind != "stopped":
        _tip_after_anki_sync(result.summary(), 9000)
    elif result.ok and result.cards_sent:
        msg = f"{result.summary()} {unmapped_text}" if unmapped_text else result.summary()
        _tip_after_anki_sync(msg, 9000 if unmapped_text else (7000 if has_notice else 5000))
    elif result.ok and (result.config_problems or result.missing_decks or unmapped_text):
        new = set(result.config_problems + result.missing_decks) - _problems_shown
        if new:
            _problems_shown.update(new)
            msg = f"{result.summary()} {unmapped_text}" if unmapped_text else result.summary()
            _tip_after_anki_sync(msg, 10000)
        elif unmapped_text:
            _tip_after_anki_sync(f"Jiten Sync: {unmapped_text}", 9000)
    if result.ok and _backup is not None:
        _backup.maybe_run()
    if result.ok and result.cards_sent > 0 and _coverage is not None:
        _coverage.on_sync_finished(result.cards_sent)
    _update_toolbar_sync_color()
    _refresh_dialog()


def _refresh_dialog() -> None:
    if _dialog is not None:
        try:
            _dialog.refresh_status()
        except RuntimeError:
            pass


def sync_now(full: bool = False, *, prune: bool = True) -> None:
    if _runner is None or _anki_closing():
        return
    settings = load_settings()
    if not settings.sync_enabled:
        open_settings(initial_tab="sync")
        return
    if prune:
        removed = _prune_missing_sync_decks()
        if removed:
            settings = load_settings()
            if not settings.decks:
                label = "deck" if len(removed) == 1 else "decks"
                _tip(
                    f"Removed missing {label} from Jiten Sync: {', '.join(removed)}. No decks left to sync.",
                    6000,
                )
                return
    if _preview_dialog is not None:
        try:
            _preview_dialog.raise_()
            _preview_dialog.activateWindow()
            return
        except RuntimeError:
            pass
    if _auto is not None:
        _auto.user_pushed()
    if not _runner.start(full=full):
        _tip("Jiten: A sync is already running.", 3000)


def test_connection(api_base: str, api_key: str, done: Callable[[bool, str], None]) -> None:
    client = JitenClient(Settings(api_base=api_base).base_url, api_key)
    problem = address_problem(client.base_url)
    if problem:
        done(False, problem)
        return
    gen = _profile_gen

    def ok(user: Any) -> None:
        if gen != _profile_gen or _anki_closing():
            return
        done(True, f"Connected as {user.username}." if user.username else "Connected.")

    def fail(error: Exception) -> None:
        if gen != _profile_gen or _anki_closing():
            return
        done(False, str(error) if isinstance(error, JitenError) else f"{type(error).__name__}: {error}")

    AnkiExecutor(_mw).run(client.me, ok, fail, with_collection=False, label=None)


def fetch_frequency_lists(api_base: str, api_key: str, done: Callable[[bool, Any], None]) -> None:
    client = JitenClient(Settings(api_base=api_base).base_url, api_key, timeout=15.0)
    if not client.api_key:
        done(False, "No Jiten API key set.")
        return
    problem = address_problem(client.base_url)
    if problem:
        done(False, problem)
        return
    gen = _profile_gen

    def ok(lists: Any) -> None:
        if gen != _profile_gen or _anki_closing():
            return
        done(True, lists)

    def fail(error: Exception) -> None:
        if gen != _profile_gen or _anki_closing():
            return
        if isinstance(error, JitenError) and error.status == 403:
            done(False, "Saved custom frequency lists require Jiten+.")
            return
        if isinstance(error, JitenError) and error.status == 401:
            done(False, "Jiten rejected your API key.")
            return
        done(False, str(error) if isinstance(error, JitenError) else f"{type(error).__name__}: {error}")

    AnkiExecutor(_mw).run(client.custom_frequency_lists, ok, fail, with_collection=False, label=None)


def _confirm(p: Any, proceed: Callable[[], None], cancel: Callable[[], None]) -> None:
    """Shows what the sync will do and waits for the user. Runs on the main thread."""
    global _preview_dialog
    from .sync.ui import PreviewDialog

    _dismiss_preview()
    creds = _runner.active_credentials if _runner is not None else None
    if creds is not None:
        base_url, api_key = creds
    else:
        settings = load_settings()
        base_url, api_key = settings.base_url, settings.api_key
    dialog = PreviewDialog(
        _mw,
        p,
        lambda path, done: download_backup(base_url, api_key, path, done),
    )
    _preview_dialog = dialog
    dialog.finished.connect(_preview_closed)
    dialog.accepted.connect(proceed)
    dialog.rejected.connect(cancel)
    dialog.show()
    # On macOS, Anki's main window comes back in front when the progress window closes, so raise this after that.
    _schedule(50, lambda: _raise_preview(dialog))


def _raise_preview(dialog: Any) -> None:
    if _preview_dialog is dialog:
        dialog.raise_()
        dialog.activateWindow()


def _preview_closed(_result: int) -> None:
    global _preview_dialog
    _preview_dialog = None


def download_backup(api_base: str, api_key: str, path: str, done: Callable[[bool, str], None]) -> None:
    client = JitenClient(Settings(api_base=api_base).base_url, api_key)
    if not client.api_key:
        done(False, "No Jiten API key set.")
        return
    problem = address_problem(client.base_url)
    if problem:
        done(False, problem)
        return

    gen = _profile_gen

    def fetch() -> int:
        data = client.export()
        write_atomic(path, data)
        return len(data)

    def ok(size: int) -> None:
        if gen != _profile_gen or _anki_closing():
            return
        if size >= 1024 * 1024:
            size_text = f"{size / (1024 * 1024):.1f} MB"
        else:
            size_text = f"{max(1, (size + 1023) // 1024) if size else 0} KB"
        done(True, f"Downloaded ({size_text}): {os.path.basename(path)}")

    def fail(error: Exception) -> None:
        if gen != _profile_gen or _anki_closing():
            return
        done(False, f"Backup failed: {error}")

    AnkiExecutor(_mw).run(fetch, ok, fail, with_collection=False, label=None)


def _status() -> dict:
    status = dict(_runner.status()) if _runner else {}
    if _auto is not None:
        status["auto"] = _auto.status()
    if _backup is not None:
        status["backup"] = _backup.status()
    return status


def open_importer() -> None:
    if _importer is not None and not _anki_closing():
        _importer.open_importer()


def refresh_coverage() -> None:
    if _coverage is not None and not _anki_closing():
        _coverage.refresh(force=True, manual=True)


def open_suspend_known() -> None:
    if _deck_tools is not None and not _anki_closing():
        _deck_tools.open_suspend_dialog()


def open_reorder_freq() -> None:
    if _deck_tools is not None and not _anki_closing():
        _deck_tools.open_reorder_dialog()


def open_settings(initial_tab: str = "sync") -> None:
    global _dialog
    if _mw.col is None or _anki_closing():
        return
    _dismiss_welcome()
    _prune_missing_sync_decks(clear_backoff=False)
    from .settings_ui import SettingsDialog

    if _dialog is not None:
        try:
            _dialog.select_tab(initial_tab)
            _dialog.raise_()
            _dialog.activateWindow()
            return
        except RuntimeError:
            _dialog = None

    _dialog = SettingsDialog(
        parent=_mw,
        col=_mw.col,
        settings=load_settings(),
        on_save=save_settings,
        on_sync=sync_now,
        on_test=test_connection,
        get_status=_status,
        on_backup=download_backup,
        on_open_backups=open_backups_folder,
        on_refresh_coverage=refresh_coverage,
        get_coverage_status=(_coverage.status_text if _coverage is not None else None),
        on_clear_covers=(_coverage.clear_cover_cache if _coverage is not None else None),
        on_clear_history=(_coverage.clear_change_history if _coverage is not None else None),
        on_open_importer=open_importer,
        on_fetch_frequency_lists=fetch_frequency_lists,
        on_open_suspend_known=open_suspend_known,
        on_open_reorder_freq=open_reorder_freq,
        on_revert_last_suspend=(_deck_tools.revert_latest_from_settings if _deck_tools is not None else None),
        on_unsuspend_all_jiten=(_deck_tools.unsuspend_all_from_settings if _deck_tools is not None else None),
        get_suspend_status=(_deck_tools.suspend_status_info if _deck_tools is not None else None),
        on_preview=preview_settings,
        initial_tab=initial_tab,
    )
    _dialog.finished.connect(_dialog_closed)
    _dialog.show()


def _dialog_closed(_result: int) -> None:
    global _dialog
    _dialog = None
    preview_settings(None)


def _on_toolbar_sync() -> None:
    if _mw.col is None or _anki_closing():
        return
    settings = load_settings()
    if not settings.sync_enabled or not settings.api_key:
        open_settings(initial_tab="sync")
        return
    removed = _prune_missing_sync_decks()
    settings = load_settings()
    if not settings.decks:
        if removed:
            label = "deck" if len(removed) == 1 else "decks"
            _tip(
                f"Removed missing {label} from Jiten Sync: {', '.join(removed)}. No decks left to sync.",
                6000,
            )
            return
        open_settings(initial_tab="sync")
        return
    sync_now(False, prune=False)


def _jiten_sync_pending(settings: Settings | None = None) -> bool:
    cfg = settings if settings is not None else _toolbar_settings()
    if not cfg.sync_enabled or not cfg.api_key or not cfg.decks:
        return False
    if _sync_dirty:
        return True
    if _runner is not None:
        meta = _runner.status()
        if meta.get("error_kind") == "confirm":
            return True
        if meta.get("finished_at") and not meta.get("ok") and meta.get("error_kind") not in ("cancelled", "stopped"):
            return True
    return False


def _add_normal_sync_class(link_html: str) -> str:
    if 'class="hitem"' in link_html:
        return link_html.replace('class="hitem"', 'class="hitem normal-sync"', 1)
    if "class=hitem" in link_html:
        return link_html.replace("class=hitem", 'class="hitem normal-sync"', 1)
    return link_html


def _jiten_sync_tooltip(settings: Settings) -> str:
    tip = "Sync reviews to Jiten"
    if not settings.api_key or not settings.decks:
        return "Set up Jiten Sync"
    if _runner is not None:
        meta = _runner.status()
        if meta.get("error_kind") == "confirm":
            return "Jiten Sync: click to preview and confirm sync"
        if meta.get("finished_at") and not meta.get("ok") and meta.get("error_kind") not in ("cancelled", "stopped"):
            return "Jiten Sync: last sync failed. Click to retry."
        if _sync_dirty:
            return "Sync reviews to Jiten (unsynced reviews)"
        if meta.get("config_problems") or meta.get("missing_decks"):
            return "Sync reviews to Jiten (a deck or field changed. Open Tools → Jiten → Settings to fix)"
        if meta.get("ok") and meta.get("finished_at"):
            from .sync.ui import _local_time

            return f"Sync reviews to Jiten (last synced {_local_time(meta['finished_at'])})"
    return tip


def _update_toolbar_sync_color(toolbar: Any = None) -> None:
    tb = toolbar if toolbar is not None else getattr(_mw, "toolbar", None)
    web = getattr(tb, "web", None)
    if web is None or _uninstalling:
        return
    settings = _toolbar_settings()
    method = "add" if _jiten_sync_pending(settings) else "remove"
    tip_js = json.dumps(_jiten_sync_tooltip(settings))
    try:
        web.eval(
            "(function(){var el=document.getElementById('jiten_sync');"
            f"if(el){{el.classList.{method}('normal-sync');el.title={tip_js};}}}})();"
        )
    except Exception:
        pass


def _on_reviewer_will_answer_card(
    ease_tuple: tuple[bool, int],
    _reviewer: Any,
    card: Any,
) -> tuple[bool, int]:
    if _anki_closing() or _mw.col is None or card is None:
        return ease_tuple
    cid = int(getattr(card, "id", 0) or 0)
    if cid > 0:
        if len(_cram_answer_cids) > 32:
            _cram_answer_cids.clear()
        if is_cram_filtered_card(_mw.col, card):
            _cram_answer_cids.add(cid)
        else:
            _cram_answer_cids.discard(cid)
    return ease_tuple


def _on_reviewer_did_answer_card(_reviewer: Any, card: Any, ease: int) -> None:
    global _sync_dirty, _sync_dirty_gen
    if _anki_closing() or _mw.col is None:
        return
    cid = int(getattr(card, "id", 0) or 0) if card is not None else 0
    was_cram = (cid > 0 and cid in _cram_answer_cids) or is_cram_filtered_card(_mw.col, card)
    if cid > 0:
        _cram_answer_cids.discard(cid)
    if was_cram:
        return
    if _auto_suspend_active and _deck_tools is not None:
        _safe(_deck_tools.on_reviewer_did_answer_card)(card, ease)
    sync_running = bool(_runner is not None and _runner.running)
    if _sync_dirty and not sync_running:
        return
    settings = load_settings()
    if not settings.sync_enabled or not settings.api_key or not settings.decks:
        return
    target_did = int(getattr(card, "odid", 0) or getattr(card, "did", 0) or 0)
    if target_did <= 0:
        return
    try:
        card_mid = int(card.note().mid)
        card_ord = int(getattr(card, "ord", 0) or 0)
    except Exception:
        return
    for deck in settings.decks:
        mapping = deck.note_types.get(card_mid)
        if (
            mapping is not None
            and card_ord == int(mapping.template_ord)
            and target_did in safe_deck_and_child_ids(_mw.col, deck.deck_id)
        ):
            _sync_dirty_gen += 1
            _sync_dirty = True
            _update_toolbar_sync_color()
            return


def _on_toolbar_init(links: list[str], toolbar: Any) -> None:
    if _uninstalling or not getattr(_mw, "pm", None) or not _mw.pm.name:
        return
    settings = _toolbar_settings()
    if settings.sync_enabled and settings.show_toolbar_button:
        tip = _jiten_sync_tooltip(settings)
        link_html = toolbar.create_link(
            "jiten_sync",
            "Jiten Sync",
            _safe(_on_toolbar_sync),
            tip=tip,
            id="jiten_sync",
        )
        if _jiten_sync_pending(settings):
            link_html = _add_normal_sync_class(link_html)
        links.append(link_html)
    if settings.setup_done and settings.importer.enabled and settings.importer.show_toolbar_button:
        links.append(
            toolbar.create_link(
                "jiten_import",
                "Jiten Import",
                _safe(open_importer),
                tip="Browse and import decks from Jiten",
                id="jiten_import",
            )
        )


def _refresh_toolbar() -> None:
    toolbar = getattr(_mw, "toolbar", None)
    if toolbar is not None and _mw.col is not None and not _uninstalling:
        toolbar.draw()
        if hasattr(toolbar, "redraw"):
            toolbar.redraw()
        elif hasattr(toolbar, "update_sync_status"):
            toolbar.update_sync_status()


def _refresh_menu() -> None:
    if _sync_action is None or _import_action is None or _refresh_cov_action is None:
        return
    if _uninstalling or not getattr(_mw, "pm", None) or not _mw.pm.name:
        return
    settings = load_settings()
    _sync_action.setVisible(settings.sync_enabled)
    _import_action.setVisible(settings.importer.enabled)
    _refresh_cov_action.setVisible(settings.coverage.enabled)
    if _suspend_known_action is not None:
        _suspend_known_action.setVisible(settings.deck_tools.enabled)
    if _reorder_freq_action is not None:
        _reorder_freq_action.setVisible(settings.deck_tools.enabled)
    if _menu_separator is not None:
        any_module = (
            settings.sync_enabled
            or settings.importer.enabled
            or settings.coverage.enabled
            or settings.deck_tools.enabled
        )
        _menu_separator.setVisible(any_module)


def _maybe_show_welcome() -> None:
    global _welcome_dialog
    if _anki_closing() or _dialog is not None or _welcome_dialog is not None:
        return
    settings = load_settings()
    if settings.setup_done:
        return
    from .setup_ui import WelcomeDialog

    dialog_holder: list[Any] = []

    def complete(sync_on: bool, cov_on: bool, imp_on: bool, ci_on: bool, dt_on: bool, want_settings: bool) -> None:
        live = load_settings()
        live.setup_done = True
        live.sync_enabled = sync_on
        live.coverage.enabled = cov_on
        live.importer.enabled = imp_on
        live.card_info.enabled = ci_on
        live.deck_tools.enabled = dt_on
        dlg = dialog_holder[0] if dialog_holder else None
        if dlg is not None and getattr(dlg, "result_api_key", ""):
            live.api_key = str(dlg.result_api_key)
            live.api_base = str(getattr(dlg, "result_api_base", "") or "")
        save_settings(live)
        if sync_on and _auto is not None:
            _auto.profile_did_open()
        if want_settings:
            first_tab = (
                "sync" if sync_on
                else ("coverage" if cov_on else ("importer" if imp_on else ("card_info" if ci_on else ("deck_tools" if dt_on else "sync"))))
            )
            open_settings(initial_tab=first_tab)

    _welcome_dialog = WelcomeDialog(_mw, settings, complete, on_test=test_connection)
    dialog_holder.append(_welcome_dialog)
    _welcome_dialog.finished.connect(_welcome_closed)
    _welcome_dialog.show()


def _welcome_closed(_result: int) -> None:
    global _welcome_dialog
    _welcome_dialog = None


def _on_state_change(new_state: str, old_state: str) -> None:
    if _anki_closing():
        return
    if _auto is not None:
        _safe(_auto.state_did_change)(new_state, old_state)
    if _coverage is not None:
        _safe(_coverage.on_state_change)(new_state, old_state)
    if _card_info is not None:
        _safe(_card_info.on_state_change)(new_state, old_state)
    if _importer is not None:
        _safe(_importer.on_state_change)(new_state, old_state)
    if _deck_tools is not None:
        _safe(_deck_tools.on_state_change)(new_state, old_state)


def _on_deck_browser_render(deck_browser: Any, content: Any) -> None:
    if _coverage is not None and not _anki_closing():
        _coverage.on_deck_browser_render(deck_browser, content)


def _ensure_deck_render_hook_last() -> None:
    if _deck_render_hook is None:
        return
    hook = gui_hooks.deck_browser_will_render_content
    try:
        hook.remove(_deck_render_hook)
    except Exception:
        pass
    hook.append(_deck_render_hook)


def _on_card_will_show(text: str, card: Any, kind: str) -> str:
    if _card_info is not None and not _anki_closing():
        if _card_info_active or _preview_settings is not None or _card_info.has_active_audio:
            return _card_info.on_card_will_show(text, card, kind)
    return text


def _on_browser_context_menu(browser: Any, menu: Any) -> None:
    if _anki_closing():
        return
    if _card_info is not None:
        _card_info.on_browser_context_menu(browser, menu)


def _on_deck_options_menu(menu: Any, deck_id: int) -> None:
    if _deck_tools is not None and not _anki_closing():
        _deck_tools.on_deck_options_menu(menu, deck_id)


def _on_undo(out: Any) -> None:
    if _anki_closing():
        return
    _safe(_restore_undeleted_sync_decks)()
    if _importer is not None:
        _safe(_importer.on_undo)(out)
    if _deck_tools is not None:
        _safe(_deck_tools.on_undo)(out)


def _on_operation_did_execute(changes: Any, handler: Any) -> None:
    if _anki_closing():
        return
    if _importer is not None:
        _safe(_importer.on_operation_did_execute)(changes)
    if _deck_tools is not None:
        _safe(_deck_tools.on_operation_did_execute)(changes, handler)


def _on_deck_imported(link: Any) -> None:
    if _coverage is not None:
        _safe(_coverage.on_deck_imported)(link)
    if _card_info is not None:
        _safe(_card_info.invalidate_note_word_ids)()
    if _deck_tools is not None:
        _safe(_deck_tools.invalidate_duplicate_index)()


def _on_coverage_refreshed(tab: str, manual: bool) -> None:
    if _importer is None or _anki_closing():
        return
    _importer.maybe_check_study_updates_in_background(force=manual)
    if tab != "in_anki":
        _importer.maybe_check_updates_in_background()


def _on_js_message(handled: tuple[bool, Any], message: str, context: Any) -> tuple[bool, Any]:
    if not _anki_closing():
        if _coverage is not None:
            handled = _coverage.on_js_message(handled, message, context)
            if handled[0]:
                return handled
        if _card_info is not None:
            return _card_info.on_js_message(handled, message, context)
    return handled


def _schedule_state_recovery_notice() -> None:
    if _store is None or not _store.recovered_backup:
        return
    backup = os.path.basename(_store.recovered_backup)
    _store.recovered_backup = ""
    _schedule(
        STATE_NOTICE_DELAY_MS,
        lambda: _tip(
            f"Jiten Suite's local state file could not be read, so a fresh one was created (backup saved to {backup}). "
            "Your settings are unchanged, though earlier sync and suspension history was reset.",
            12000,
        ),
    )


def _on_profile_open() -> None:
    global _profile_gen, _sync_dirty, _last_anki_sync_finished
    if _uninstalling:
        return
    _profile_gen += 1
    _sync_dirty = False
    _last_anki_sync_finished = 0.0
    _cram_answer_cids.clear()
    _problems_shown.clear()
    _pruned_sync_decks.clear()
    _ensure_deck_render_hook_last()
    settings = load_settings()
    _sync_hot_hook_flags(settings)
    if _coverage is not None:
        _safe(_coverage.on_profile_open)()
    if settings.setup_done:
        if settings.sync_enabled:
            _safe(_prune_missing_sync_decks)()
        if _auto is not None:
            _safe(_auto.profile_did_open)()
        if _backup is not None:
            scheduled_gen = _profile_gen
            _schedule(10_000, lambda: _maybe_backup_if_idle() if scheduled_gen == _profile_gen else None)
    elif _auto is not None:
        _safe(_auto.reset_for_profile)()
    if _importer is not None:
        _safe(_importer.on_profile_open)()
    if _card_info is not None:
        _safe(_card_info.on_profile_open)()
    if _deck_tools is not None:
        _safe(_deck_tools.on_profile_open)()
    _refresh_menu()
    _refresh_toolbar()
    _schedule_state_recovery_notice()

    if not settings.setup_done:
        scheduled_gen = _profile_gen
        _schedule(
            WELCOME_DELAY_MS,
            lambda: _maybe_show_welcome() if scheduled_gen == _profile_gen else None,
        )


def _on_profile_close() -> None:
    global _profile_gen, _preview_settings, _card_info_active, _auto_suspend_active, _sync_dirty, _last_anki_sync_finished
    _profile_gen += 1
    _sync_dirty = False
    _last_anki_sync_finished = 0.0
    _cram_answer_cids.clear()
    _preview_settings = None
    if _uninstalling:
        _card_info_active = False
        _auto_suspend_active = False
    if _auto is not None:
        _safe(_auto.profile_will_close)()
    if _coverage is not None:
        _safe(_coverage.on_profile_close)()
    if _importer is not None:
        _safe(_importer.on_profile_close)()
    if _card_info is not None:
        _safe(_card_info.on_profile_close)()
    if _deck_tools is not None:
        _safe(_deck_tools.on_profile_close)()
    _dismiss_preview()
    if _welcome_dialog is not None:
        try:
            _welcome_dialog.force_close()
        except RuntimeError:
            pass
    if _dialog is not None:
        try:
            _dialog.force_close()
        except RuntimeError:
            pass


def _on_addons_will_delete(_dialog_obj: Any, ids: list[str]) -> None:
    global _uninstalling
    if ADDON in (ids or []):
        _uninstalling = True
        _on_profile_close()


def setup(mw: Any) -> None:
    global _store, _runner, _auto, _backup, _coverage, _importer, _card_info, _deck_tools, _deck_render_hook
    global _menu, _sync_action, _import_action, _refresh_cov_action, _suspend_known_action, _reorder_freq_action, _menu_separator

    store = SnapshotStore(STATE_FILE)
    _store = store
    cover_cache = CoverCache(COVERS_DIR)
    cache_store = CacheStore(USER_FILES_DIR)
    imported_store = ImportedDeckStore(
        USER_FILES_DIR,
        on_corrupt_backup=lambda _path, backup: _tip(
            f"Jiten linked-decks file could not be read. Saved a backup to {os.path.basename(backup)}.",
            9000,
        ),
    )

    _runner = SyncRunner(
        executor=AnkiExecutor(mw),
        store=store,
        get_settings=load_settings,
        get_profile_name=_profile_name,
        on_finished=_on_finished,
        should_continue=lambda: _auto.should_continue() if _auto else True,
        confirm=_confirm,
        get_session_token=lambda: _profile_gen,
        get_note_word_ids=imported_store.note_word_ids_map,
        get_dirty_gen=lambda: _sync_dirty_gen,
    )
    _auto = AutoSync(
        _runner,
        load_settings,
        store,
        _profile_name,
        _schedule,
        anki_closing=_anki_closing,
        before_start=_prune_missing_sync_decks,
    )
    _backup = AutoBackup(
        store=store,
        backup_root=BACKUP_ROOT,
        get_settings=load_settings,
        get_profile_name=_profile_name,
        run_in_background=_background,
        notify=lambda message: _tip(message, 10000),
        anki_closing=_anki_closing,
        paused_for_key=lambda: bool(_auto.status().get("paused_for_key")) if _auto else False,
        on_updated=_refresh_dialog,
        get_profile_gen=lambda: _profile_gen,
    )
    _coverage = CoverageController(
        mw=mw,
        cache_store=cache_store,
        cover_cache=cover_cache,
        get_settings=load_settings,
        save_settings=save_settings,
        get_profile_name=_profile_name,
        get_profile_gen=lambda: _profile_gen,
        anki_closing=_anki_closing,
        open_settings=lambda: open_settings(initial_tab="coverage"),
        notify=_tip,
        schedule=_schedule,
        run_background=_background,
        on_status_changed=_refresh_dialog,
        imported_store=imported_store,
        on_update_deck=lambda jiten_did, deck: (
            _importer.open_update_dialog(jiten_deck_id=jiten_did, jiten_deck=deck)
            if _importer is not None
            else None
        ),
        on_update_all_decks=lambda targets: (
            _importer.open_update_all_dialog(targets) if _importer is not None else None
        ),
        on_in_anki_fetched=lambda decks: (
            _importer.maybe_auto_update_decks({d.deck_id: d for d in decks})
            if _importer is not None
            else None
        ),
        on_refreshed=lambda tab, manual: _on_coverage_refreshed(tab, manual),
    )
    _importer = ImporterController(
        mw=mw,
        cover_cache=cover_cache,
        get_settings=load_settings,
        save_settings=save_settings,
        get_profile_gen=lambda: _profile_gen,
        anki_closing=_anki_closing,
        anki_syncing=lambda: bool(_auto.anki_syncing) if _auto is not None else False,
        open_settings=lambda: open_settings(initial_tab="importer"),
        run_background=_background,
        schedule=_schedule,
        on_preconfirm_sync=_runner.preconfirm_tokens,
        get_profile_name=_profile_name,
        imported_store=imported_store,
        on_deck_imported=_on_deck_imported,
        on_deck_unlinked=lambda: (
            _coverage.on_deck_unlinked() if _coverage is not None else None,
            _card_info.invalidate_note_word_ids() if _card_info is not None else None,
            _deck_tools.invalidate_duplicate_index() if _deck_tools is not None else None,
        ),
        on_link_updated=lambda: (
            _coverage.redraw_deck_browser() if _coverage is not None else None,
            _card_info.invalidate_note_word_ids() if _card_info is not None else None,
            _deck_tools.invalidate_duplicate_index() if _deck_tools is not None else None,
        ),
        get_cached_coverage_deck=lambda jiten_did: (
            _coverage.get_cached_in_anki_deck(jiten_did) if _coverage is not None else None
        ),
        notify=_tip,
    )
    _card_info = CardInfoController(
        mw=mw,
        store=store,
        get_settings=load_settings,
        save_settings=save_settings,
        get_profile_gen=lambda: _profile_gen,
        anki_closing=_anki_closing,
        open_settings=lambda: open_settings(initial_tab="card_info"),
        notify=_tip,
        run_background=_background,
        schedule=_schedule,
        get_note_word_ids=lambda: imported_store.note_word_ids_map(_profile_name()),
        get_deck_field_maps=lambda: imported_store.deck_field_maps(_profile_name(), getattr(mw, "col", None)),
    )
    _deck_tools = DeckToolsController(
        mw=mw,
        store=store,
        get_settings=load_settings,
        save_settings=save_settings,
        get_profile_name=_profile_name,
        get_profile_gen=lambda: _profile_gen,
        anki_closing=_anki_closing,
        open_settings=lambda: open_settings(initial_tab="deck_tools"),
        notify=_tip,
        notify_after_sync=_tip_after_anki_sync,
        schedule=_schedule,
        run_background=_background,
        run_with_collection=_background_with_collection,
        imported_store=imported_store,
        on_update_linked_deck=lambda anki_did: (
            _importer.open_update_dialog(anki_deck_id=anki_did)
            if _importer is not None
            else None
        ),
        on_unlink_anki_deck=lambda anki_did: (
            _importer.confirm_and_unlink(anki_did)
            if _importer is not None
            else None
        ),
        on_link_anki_deck=lambda anki_did: (
            _importer.open_importer_for_link(anki_did)
            if _importer is not None
            else None
        ),
        has_cached_update=lambda anki_did: (
            (_coverage is not None and _coverage.has_cached_update_for_anki_deck(anki_did))
            or (_importer is not None and _importer.has_cached_update_for_anki_deck(anki_did))
        ),
        on_status_changed=_refresh_dialog,
    )

    gui_hooks.sync_will_start.append(_safe(_on_anki_sync_will_start))
    gui_hooks.sync_did_finish.append(_safe(_on_anki_sync_finished))
    gui_hooks.state_did_change.append(_safe(_on_state_change))
    gui_hooks.profile_did_open.append(_safe(_on_profile_open))
    gui_hooks.profile_will_close.append(_safe(_on_profile_close))
    gui_hooks.top_toolbar_did_init_links.append(_safe(_on_toolbar_init))
    if hasattr(gui_hooks, "top_toolbar_did_redraw"):
        gui_hooks.top_toolbar_did_redraw.append(_safe(_update_toolbar_sync_color))
    if hasattr(gui_hooks, "reviewer_will_answer_card"):
        gui_hooks.reviewer_will_answer_card.append(_safe_filter(_on_reviewer_will_answer_card))
    if hasattr(gui_hooks, "reviewer_did_answer_card"):
        gui_hooks.reviewer_did_answer_card.append(_safe(_on_reviewer_did_answer_card))
    _deck_render_hook = _safe(_on_deck_browser_render)
    gui_hooks.deck_browser_will_render_content.append(_deck_render_hook)
    if hasattr(gui_hooks, "main_window_did_init"):
        gui_hooks.main_window_did_init.append(_safe(_ensure_deck_render_hook_last))
    gui_hooks.card_will_show.append(_safe_filter(_on_card_will_show))
    gui_hooks.webview_did_receive_js_message.append(_safe_filter(_on_js_message))
    if hasattr(gui_hooks, "browser_will_show_context_menu"):
        gui_hooks.browser_will_show_context_menu.append(_safe(_on_browser_context_menu))
    if hasattr(gui_hooks, "deck_browser_will_show_options_menu"):
        gui_hooks.deck_browser_will_show_options_menu.append(_safe(_on_deck_options_menu))
    if hasattr(gui_hooks, "state_did_undo"):
        gui_hooks.state_did_undo.append(_safe(_on_undo))
    if hasattr(gui_hooks, "operation_did_execute"):
        gui_hooks.operation_did_execute.append(_safe(_on_operation_did_execute))
    if hasattr(gui_hooks, "addons_dialog_will_delete_addons"):
        gui_hooks.addons_dialog_will_delete_addons.append(_safe(_on_addons_will_delete))

    _menu = QMenu("Jiten", mw)
    settings_action = QAction("Settings…", _menu)
    settings_action.triggered.connect(lambda _checked=False: _safe(open_settings)())
    _menu.addAction(settings_action)

    _menu_separator = _menu.addSeparator()

    _sync_action = QAction("Sync to Jiten now", _menu)
    _sync_action.triggered.connect(lambda _checked=False: _safe(_on_toolbar_sync)())
    _menu.addAction(_sync_action)

    _import_action = QAction("Import deck from Jiten…", _menu)
    _import_action.triggered.connect(lambda _checked=False: _safe(open_importer)())
    _menu.addAction(_import_action)

    _refresh_cov_action = QAction("Refresh coverage", _menu)
    _refresh_cov_action.triggered.connect(lambda _checked=False: _safe(refresh_coverage)())
    _menu.addAction(_refresh_cov_action)

    _suspend_known_action = QAction("Suspend known cards…", _menu)
    _suspend_known_action.triggered.connect(lambda _checked=False: _safe(open_suspend_known)())
    _menu.addAction(_suspend_known_action)

    _reorder_freq_action = QAction("Reorder new cards…", _menu)
    _reorder_freq_action.triggered.connect(lambda _checked=False: _safe(open_reorder_freq)())
    _menu.addAction(_reorder_freq_action)

    mw.form.menuTools.addMenu(_menu)
    mw.addonManager.setConfigAction(ADDON, _safe(open_settings))
