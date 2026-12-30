"""UI tests for SettingsDialog. Skipped when Anki's Qt layer (`aqt`) isn't importable."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from aqt.qt import QApplication
    from jiten_suite import settings_ui as settings_ui_module
    from jiten_suite.settings_ui import SettingsDialog
    from jiten_suite.setup_ui import WelcomeDialog
    from jiten_suite.sync import ui as ui_module
    from jiten_suite.sync.ui import DeckDialog, PreviewDialog
except Exception:  # pragma: no cover - depends on the machine
    QApplication = None
    settings_ui_module = None
    SettingsDialog = None
    WelcomeDialog = None
    ui_module = None
    DeckDialog = None
    PreviewDialog = None

from jiten_suite.settings import (
    DEFAULT_API_BASE,
    CardInfoSettings,
    CoverageSettings,
    DeckSync,
    ImporterSettings,
    NoteTypeMapping,
    Settings,
)
from jiten_suite.sync.preview import Preview


class _DummyDecks:
    def get(self, _did, default=False):
        return default


class _DummyCol:
    decks = _DummyDecks()


@unittest.skipIf(SettingsDialog is None, "aqt.qt not installed")
class SettingsDialogBackupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def _make_dialog(self, settings=None, on_backup=None, on_save=None):
        return SettingsDialog(
            parent=None,
            col=_DummyCol(),
            settings=settings or Settings(),
            on_save=on_save or (lambda _s: None),
            on_sync=lambda _full: None,
            on_test=lambda _url, _key, _done: None,
            get_status=lambda: {},
            on_backup=on_backup,
        )

    def test_account_stays_open_while_entering_first_key(self):
        dialog = self._make_dialog()
        self.addCleanup(dialog.force_close)
        self.assertFalse(dialog.account_details.isHidden())
        dialog.key_edit.setText("ak_new")
        self.assertFalse(dialog.account_details.isHidden())
        self.assertTrue(dialog._key_hint.isHidden())

    def test_saved_account_collapses_without_losing_edits_or_exposing_key(self):
        dialog = self._make_dialog(settings=Settings(api_key="ak_saved"))
        self.addCleanup(dialog.force_close)
        self.assertTrue(dialog.account_details.isHidden())
        self.assertTrue(dialog.account_summary.isHidden())
        self.assertEqual(dialog.account_summary.text(), "")
        dialog.account_toggle.click()
        self.assertFalse(dialog.account_details.isHidden())
        self.assertEqual(dialog._collect().to_config(), dialog._saved_config)
        dialog.key_edit.setText("ak_changed")
        dialog.show_key.setChecked(True)
        dialog.custom_url_check.setChecked(True)
        dialog.url_edit.setText("http://localhost:5000")
        dialog.account_toggle.click()
        self.assertTrue(dialog.account_details.isHidden())
        self.assertEqual(dialog.account_summary.text(), "Custom server")
        self.assertEqual(dialog._collect().api_key, "ak_changed")
        self.assertEqual(dialog._collect().api_base, "http://localhost:5000")
        dialog.account_toggle.click()
        self.assertFalse(dialog.show_key.isChecked())
        self.assertEqual(dialog.key_edit.echoMode(), settings_ui_module._ECHO_PASSWORD)
        self.assertFalse(dialog.url_edit.isHidden())

    def test_omits_backup_button_when_callback_not_provided(self):
        dialog = self._make_dialog(on_backup=None)
        self.addCleanup(dialog.close)
        self.assertIsNone(dialog.backup_button)
        self.assertIsNone(dialog.backup_label)
        self.assertTrue(dialog.toolbar_check.isChecked())
        self.assertEqual(dialog.backup_combo.currentData(), "daily")
        self.assertEqual(dialog.backup_keep_spin.value(), 3)
        self.assertFalse(dialog.backup_keep_spin.isHidden())
        dialog.toolbar_check.setChecked(False)
        dialog.backup_combo.setCurrentIndex(dialog.backup_combo.findData("off"))
        self.assertTrue(dialog.backup_keep_spin.isHidden())
        dialog.backup_combo.setCurrentIndex(dialog.backup_combo.findData("weekly"))
        self.assertFalse(dialog.backup_keep_spin.isHidden())
        dialog.backup_keep_spin.setValue(5)
        collected = dialog._collect()
        self.assertFalse(collected.show_toolbar_button)
        self.assertEqual(collected.auto_backup, "weekly")
        self.assertEqual(collected.backup_keep, 5)

    def test_sync_buttons_require_key_and_deck_and_cancel_guards_unsaved_changes(self):
        dialog = self._make_dialog(settings=Settings())
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.sync_button.isEnabled())
        self.assertFalse(dialog.full_button.isEnabled())

        # Clean cancel closes without prompting.
        with patch.object(settings_ui_module.QMessageBox, "question") as ask:
            dialog.reject()
        ask.assert_not_called()

        # Dirty cancel (or Esc/X) prompts before discarding.
        dialog2 = self._make_dialog(
            settings=Settings(api_key="ak_test", decks=[DeckSync(deck_id=10, deck_name="Mining")])
        )
        self.addCleanup(dialog2.force_close)
        self.assertTrue(dialog2.sync_button.isEnabled())
        dialog2.key_edit.setText("ak_changed")
        with patch.object(settings_ui_module.QMessageBox, "question", return_value=0) as ask:
            dialog2.reject()
        ask.assert_called_once()

    def test_requires_api_key_before_opening_file_dialog(self):
        calls = []
        dialog = self._make_dialog(on_backup=lambda *args: calls.append(args))
        self.addCleanup(dialog.close)
        with patch.object(settings_ui_module.QFileDialog, "getSaveFileName") as picker:
            dialog.backup_button.click()
        picker.assert_not_called()
        self.assertEqual(calls, [])
        self.assertIn("API key", dialog.backup_label.text())

    def test_rejects_plain_http_for_remote_host_before_opening_file_dialog(self):
        calls = []
        dialog = self._make_dialog(
            settings=Settings(api_key="ak_test", api_base="http://example.com"),
            on_backup=lambda *args: calls.append(args),
        )
        self.addCleanup(dialog.close)
        with patch.object(settings_ui_module.QFileDialog, "getSaveFileName") as picker:
            dialog.backup_button.click()
        picker.assert_not_called()
        self.assertEqual(calls, [])
        self.assertIn("https://", dialog.backup_label.text())
        self.assertFalse(dialog.account_details.isHidden())

    def test_cancel_file_dialog_does_not_download(self):
        calls = []
        dialog = self._make_dialog(
            settings=Settings(api_key="ak_test"),
            on_backup=lambda *args: calls.append(args),
        )
        self.addCleanup(dialog.close)
        with patch.object(settings_ui_module.QFileDialog, "getSaveFileName", return_value=("", "")):
            dialog.backup_button.click()
        self.assertEqual(calls, [])
        self.assertTrue(dialog.backup_button.isEnabled())
        self.assertEqual(dialog.backup_label.text(), "")

    def test_uses_unsaved_on_screen_credentials_and_updates_status(self):
        calls = []
        dialog = self._make_dialog(
            settings=Settings(api_key="ak_old", api_base=DEFAULT_API_BASE),
            on_backup=lambda api_base, api_key, path, done: calls.append((api_base, api_key, path, done)),
        )
        self.addCleanup(dialog.close)
        dialog.account_toggle.click()
        dialog.key_edit.setText("  ak_new  ")
        dialog.custom_url_check.setChecked(True)
        dialog.url_edit.setText("http://localhost:5000")
        dialog.account_toggle.click()
        self.assertTrue(dialog.account_details.isHidden())
        self.assertFalse(dialog.backup_button.isHidden())

        with patch.object(settings_ui_module.QFileDialog, "getSaveFileName", return_value=("/tmp/jiten-backup.json", "JSON (*.json)")):
            dialog.backup_button.click()

        self.assertEqual(len(calls), 1)
        api_base, api_key, path, done = calls[0]
        self.assertEqual((api_base, api_key, path), ("http://localhost:5000", "ak_new", "/tmp/jiten-backup.json"))
        self.assertFalse(dialog.backup_button.isEnabled())
        self.assertEqual(dialog.backup_label.text(), "Downloading…")

        done(True, "Saved (12 KB) to /tmp/jiten-backup.json")
        self.assertTrue(dialog.backup_button.isEnabled())
        self.assertFalse(dialog.backup_label.isHidden())
        self.assertTrue(dialog.account_details.isHidden())
        self.assertEqual(dialog.backup_label.text(), "Saved (12 KB) to /tmp/jiten-backup.json")

    def test_callback_after_dialog_closed_does_not_raise(self):
        calls = []
        dialog = self._make_dialog(
            settings=Settings(api_key="ak_test"),
            on_backup=lambda *args: calls.append(args),
        )
        with patch.object(settings_ui_module.QFileDialog, "getSaveFileName", return_value=("/tmp/jiten-backup.json", "")):
            dialog.backup_button.click()
        done = calls[0][3]
        dialog.close()
        self._app.processEvents()
        done(True, "Saved (1 KB) to /tmp/jiten-backup.json")

    def test_save_warns_when_missing_decks_or_missing_api_key(self):
        saved = []
        # When Sync is the only enabled module, saving with a key and no decks warns.
        from jiten_suite.settings import DeckToolsSettings

        d_no_decks = self._make_dialog(
            settings=Settings(
                api_key="ak_test",
                decks=[],
                coverage=CoverageSettings(enabled=False),
                importer=ImporterSettings(enabled=False),
                card_info=CardInfoSettings(enabled=False),
                deck_tools=DeckToolsSettings(enabled=False),
            ),
            on_save=lambda s: saved.append(s),
        )
        self.addCleanup(d_no_decks.close)
        with patch.object(settings_ui_module.QMessageBox, "question", return_value=settings_ui_module.QMessageBox.StandardButton.No) as q:
            d_no_decks._save_clicked()
        q.assert_called_once()
        self.assertIn("decks", q.call_args[0][2])
        self.assertEqual(saved, [])

        # When Coverage is also enabled, saving an API key without Sync decks succeeds without warning.
        d_cov_on = self._make_dialog(
            settings=Settings(api_key="ak_test", decks=[]),
            on_save=lambda s: saved.append(s),
        )
        self.addCleanup(d_cov_on.close)
        with patch.object(settings_ui_module.QMessageBox, "question") as q:
            d_cov_on._save_clicked()
        q.assert_not_called()
        self.assertEqual(len(saved), 1)
        saved.clear()

        deck = DeckSync(deck_id=10, deck_name="Mining", note_types={
            100: NoteTypeMapping(100, "Vocab", "Word", "", 0, "Card 1"),
        })
        d_no_key = self._make_dialog(
            settings=Settings(api_key="", decks=[deck]),
            on_save=lambda s: saved.append(s),
        )
        self.addCleanup(d_no_key.close)
        with patch.object(settings_ui_module.QMessageBox, "question", return_value=settings_ui_module.QMessageBox.StandardButton.No) as q:
            d_no_key._save_clicked()
        q.assert_called_once()
        self.assertIn("API key", q.call_args[0][2])
        self.assertEqual(saved, [])

        with patch.object(settings_ui_module.QMessageBox, "question", return_value=settings_ui_module._MSG_YES):
            d_no_key._save_clicked()
        self.assertEqual(len(saved), 1)

    def test_module_toggles_and_welcome_dialog(self):
        # Module toggles in SettingsDialog
        dialog = self._make_dialog(settings=Settings(api_key="ak_test"))
        self.addCleanup(dialog.force_close)
        self.assertTrue(dialog.sync_enabled_check.isChecked())
        self.assertTrue(dialog.cov_enabled_check.isChecked())
        self.assertTrue(dialog.imp_enabled_check.isChecked())
        self.assertTrue(dialog.ci_enabled_check.isChecked())

        dialog.sync_enabled_check.setChecked(False)
        self.assertFalse(dialog.sync_body.isEnabled())
        self.assertFalse(dialog.imp_add_sync_check.isEnabled())
        dialog.cov_enabled_check.setChecked(False)
        self.assertFalse(dialog.cov_body.isEnabled())
        dialog.imp_toolbar_check.setChecked(False)
        dialog.imp_enabled_check.setChecked(False)
        self.assertFalse(dialog.imp_body.isEnabled())
        dialog.ci_enabled_check.setChecked(False)
        self.assertFalse(dialog.ci_body.isEnabled())

        collected = dialog._collect()
        self.assertTrue(collected.setup_done)
        self.assertFalse(collected.sync_enabled)
        self.assertFalse(collected.coverage.enabled)
        self.assertFalse(collected.importer.enabled)
        self.assertFalse(collected.importer.show_toolbar_button)
        self.assertFalse(collected.card_info.enabled)

        # WelcomeDialog for new user vs upgraded v1 Sync user
        calls = []
        w_new = WelcomeDialog(None, Settings(), lambda *args: calls.append(args))
        self.addCleanup(w_new.force_close)
        self.assertIn("Welcome", w_new.windowTitle())
        self.assertTrue(w_new.sync_check.isChecked())
        self.assertTrue(w_new.coverage_check.isChecked())
        self.assertTrue(w_new.importer_check.isChecked())
        self.assertTrue(w_new.card_info_check.isChecked())
        self.assertTrue(w_new.deck_tools_check.isChecked())
        w_new.importer_check.setChecked(False)
        w_new.primary_button.click()
        self.assertEqual(calls, [(True, True, False, True, True, True)])

        calls.clear()
        upgraded = Settings(api_key="ak_v1", decks=[DeckSync(deck_id=1, deck_name="Core")])
        self.assertTrue(upgraded.is_upgraded_sync_profile)
        w_up = WelcomeDialog(None, upgraded, lambda *args: calls.append(args))
        self.addCleanup(w_up.force_close)
        self.assertIn("Jiten Sync is now Jiten Suite", w_up.windowTitle())
        w_up.coverage_check.setChecked(False)
        w_up.card_info_check.setChecked(False)
        w_up.deck_tools_check.setChecked(False)
        w_up.primary_button.click()
        self.assertEqual(calls, [(True, False, True, False, False, False)])

    def test_welcome_actions_stay_visible_with_large_text_on_short_screens(self):
        from aqt.qt import QScrollArea

        original = self._app.font()
        large = self._app.font()
        large.setPointSize(15)
        self._app.setFont(large)
        self.addCleanup(self._app.setFont, original)
        welcome = WelcomeDialog(None, Settings(), lambda *args: None)
        self.addCleanup(welcome.force_close)
        welcome.resize(560, 480)
        welcome.show()
        self._app.processEvents()
        self.assertLessEqual(welcome.height(), 480)
        scroll = welcome.findChild(QScrollArea)
        self.assertGreater(scroll.verticalScrollBar().maximum(), 0)
        for action in (welcome.secondary_button, welcome.primary_button):
            self.assertTrue(welcome.rect().contains(action.geometry()))
            self.assertFalse(scroll.isAncestorOf(action))

    def test_sync_external_state_and_reload_decks_do_not_crash(self):
        from jiten_suite.settings import DownloadPreferences

        saved = []
        holder: list[SettingsDialog] = []

        def on_save(s: Settings) -> None:
            saved.append(s)
            holder[0].sync_external_state(s)

        dialog = self._make_dialog(
            settings=Settings(
                api_key="ak_test",
                importer=ImporterSettings(download_prefs=DownloadPreferences(mode="occurrences", occurrence_threshold=5)),
            ),
            on_save=on_save,
        )
        holder.append(dialog)
        self.addCleanup(dialog.force_close)

        # Clicking Save invokes on_save -> sync_external_state cleanly.
        dialog._save_clicked()
        self.assertEqual(len(saved), 1)
        self.assertEqual(dialog.settings.importer.download_prefs.occurrence_threshold, 5)

        # External deck reload while Settings is open also succeeds cleanly.
        new_deck = DeckSync(
            deck_id=42,
            deck_name="Imported",
            note_types={1: NoteTypeMapping(1, "Lapis", "Expression", "ExpressionReading", 0, "Mining")},
        )
        dialog.reload_decks([new_deck])
        self.assertEqual(dialog.deck_list.count(), 1)
        self.assertEqual(dialog._saved_config["decks"][0]["deck_id"], 42)

    def test_hidden_sub_options_keep_their_values(self):
        settings = Settings(api_key="ak_test", auto_backup="off", backup_keep=7)
        settings.importer = ImporterSettings(
            use_parent_deck=False, parent_deck="Mine", enable_deck_updates=False, auto_update_linked_decks=True
        )
        settings.card_info.show_frequency_ranks = False
        settings.card_info.show_custom_frequency_lists = True
        settings.card_info.show_example_sentences = False
        settings.card_info.show_furigana = False
        dialog = self._make_dialog(settings=settings)
        self.addCleanup(dialog.force_close)
        sub_options = (
            dialog.backup_keep_spin, dialog._imp_update_opts, dialog._ci_rank_opts, dialog._ci_sent_opts
        )
        self.assertTrue(all(widget.isHidden() for widget in sub_options))
        # The parent deck name stays visible, so people can see there's something to type.
        self.assertFalse(dialog.imp_parent_edit.isHidden() or dialog.imp_parent_edit.isEnabled())
        self.assertTrue(dialog._ci_sent_opts.isAncestorOf(dialog.ci_furigana_check))
        self.assertEqual(dialog._collect().to_config(), {**settings.to_config(), "setup_done": True})

        dialog.backup_combo.setCurrentIndex(dialog.backup_combo.findData("daily"))
        for check in (
            dialog.imp_use_parent_check, dialog.imp_updates_enabled_check, dialog.ci_ranks_check, dialog.ci_sentences_check
        ):
            check.setChecked(True)
        self.assertFalse(any(widget.isHidden() for widget in sub_options))
        self.assertTrue(dialog.imp_parent_edit.isEnabled())
        now = dialog._collect()
        self.assertEqual((now.backup_keep, now.importer.parent_deck), (7, "Mine"))
        self.assertTrue(now.importer.auto_update_linked_decks)
        self.assertTrue(now.card_info.show_custom_frequency_lists)
        self.assertFalse(now.card_info.show_furigana)

    def test_outside_changes_alone_are_not_unsaved_changes(self):
        for maps in ({}, {"42": {"Word": "Front"}}):
            dialog = self._make_dialog(settings=Settings(api_key="ak_test"))
            self.addCleanup(dialog.force_close)
            outside = Settings(api_key="ak_test")
            outside.coverage.collapsed = True
            outside.importer.custom_note_type_maps = maps
            dialog.sync_external_state(outside)
            self.assertEqual(dialog._collect().to_config(), dialog._saved_config)

    def test_outside_changes_keep_an_unsaved_sort(self):
        for changes in ({"collapsed": True}, {"pinned_deck_ids": [5]}, {"width": "medium"}):
            with self.subTest(changes):
                dialog = self._make_dialog(settings=Settings(api_key="ak_test"))
                self.addCleanup(dialog.force_close)
                dialog.cov_sort_combo.setCurrentIndex(dialog.cov_sort_combo.findData("title"))
                outside = Settings(api_key="ak_test")
                for key, value in changes.items():
                    setattr(outside.coverage, key, value)
                dialog.sync_external_state(outside)
                self.assertEqual(dialog._collect().coverage.sort_by, "title")
                self.assertNotEqual(dialog._collect().to_config(), dialog._saved_config)

                # Sorting in Coverage itself still updates Settings.
                outside.coverage.sort_by, outside.coverage.sort_order = "difficulty", "desc"
                dialog.sync_external_state(outside)
                self.assertEqual(dialog._collect().to_config(), dialog._saved_config)

    def test_outside_deck_changes_keep_unsaved_deck_edits(self):
        def deck(did, word="Expression", mids=(1,)):
            types = {mid: NoteTypeMapping(mid, f"Type {mid}", word, "Reading", 0, "Card 1") for mid in mids}
            return DeckSync(deck_id=did, deck_name=f"Deck {did}", note_types=types)

        def reloaded(edited, outside):
            dialog = self._make_dialog(settings=Settings(api_key="ak_test", decks=[deck(1), deck(2), deck(3)]))
            self.addCleanup(dialog.force_close)
            dialog.settings.decks = edited
            dialog.reload_decks(outside)
            self.assertEqual(dialog.deck_list.count(), len(dialog.settings.decks))
            self.assertEqual(dialog._saved_config["decks"], [d.to_config() for d in outside])
            return dialog.settings.decks

        saved = [deck(1), deck(2), deck(3)]
        # Edited 1, removed 2 and added 4 here, then Deck Importer added 5.
        edited = [deck(1, "Word"), deck(3), deck(4)]
        self.assertEqual(reloaded(edited, [*saved, deck(5)]), [*edited, deck(5)])
        # Nothing unsaved, so the outside list is used as it is.
        self.assertEqual(reloaded(list(saved), [deck(5), *saved]), [deck(5), *saved])
        # Deck 3 was deleted in Anki.
        self.assertEqual(reloaded(edited, saved[:2]), [deck(1, "Word"), deck(4)])
        # An import added a note type to deck 1, which was also edited here.
        both = reloaded([deck(1, "Word"), deck(2), deck(3)], [deck(1, mids=(1, 9)), deck(2), deck(3)])
        self.assertEqual(both[0].note_types[1].word_field, "Word")
        self.assertIn(9, both[0].note_types)
        # Importing into a deck that was removed here adds it back.
        self.assertIn(deck(2, mids=(1, 9)), reloaded(edited, [deck(1), deck(2, mids=(1, 9)), deck(3)]))

    def test_outside_changes_keep_unsaved_update_and_rank_edits(self):
        def outside(**card_info) -> Settings:
            s = Settings(api_key="ak_test")
            s.coverage.collapsed = True
            for key, value in card_info.items():
                setattr(s.card_info, key, value)
            return s

        saved = []
        dialog = self._make_dialog(settings=Settings(api_key="ak_test"), on_save=saved.append)
        self.addCleanup(dialog.force_close)
        self.assertTrue(dialog.imp_remove_unstudied_check.isChecked())
        dialog.imp_remove_unstudied_check.setChecked(False)
        dialog._ci_show_overall = False
        dialog._ci_hidden_list_ids = {7}
        dialog._ci_hidden_media_types = {1}
        dialog._ci_rank_order = ["media:2", "overall"]
        edited = dialog._collect().to_config()

        # Collapsing Coverage saves settings that still have the old checkbox and ranks.
        for _ in range(2):
            dialog.sync_external_state(outside())
        now = dialog._collect().to_config()
        self.assertTrue(now["coverage"]["collapsed"])
        self.assertFalse(now["importer"]["remove_removed_new_cards"])
        self.assertEqual(now["card_info"], edited["card_info"])
        self.assertNotEqual(now, dialog._saved_config)  # Still counts as unsaved.

        dialog._save_clicked()
        self.assertFalse(saved[-1].importer.remove_removed_new_cards)
        self.assertEqual(saved[-1].to_config()["card_info"], edited["card_info"])

    def test_outside_update_and_rank_changes_still_reach_settings(self):
        dialog = self._make_dialog(settings=Settings(api_key="ak_test"))
        self.addCleanup(dialog.force_close)
        changed = Settings(api_key="ak_test")
        changed.importer.remove_removed_new_cards = False
        changed.card_info.show_overall_rank = False
        changed.card_info.hidden_frequency_list_ids = [7]
        dialog.sync_external_state(changed)
        self.assertFalse(dialog.imp_remove_unstudied_check.isChecked())
        self.assertFalse(dialog._ci_show_overall)
        self.assertEqual(dialog._ci_hidden_list_ids, {7})
        self.assertEqual(dialog._collect().to_config()["card_info"], dialog._saved_config["card_info"])
        self.assertFalse(dialog._saved_config["importer"]["remove_removed_new_cards"])

    def test_importer_dialog_initializes_and_respects_sync_toggle(self):
        from jiten_suite.client import DeckPage, MediaDeck
        from jiten_suite.importer.ui import ImporterDialog

        def fake_fetch(_query, done):
            done(DeckPage(decks=[], total_items=0, page_size=20, offset=0), None)

        dlg = ImporterDialog(
            parent=None,
            settings=Settings(api_key="", sync_enabled=True),
            on_open_settings=lambda: None,
            on_fetch_decks=fake_fetch,
            on_fetch_detail=lambda _id, _off, done: done(None, None),
            on_count=lambda _id, _p, done: done(0, None),
            on_get_cached_count=lambda _id, _p: None,
            on_get_cached_detail=lambda _id: None,
            on_load_cover=lambda _c, done: done(None),
            on_import=lambda *args: None,
            on_save_prefs=lambda _o: None,
        )
        self.addCleanup(dlg.force_close)
        self.assertFalse(dlg.add_sync_check.isHidden())
        self.assertFalse(dlg._source_buttons["ongoing"].isEnabled())

        dlg.update_settings(Settings(api_key="ak_test", sync_enabled=False))
        self.assertTrue(dlg.add_sync_check.isHidden())
        self.assertTrue(dlg._source_buttons["ongoing"].isEnabled())

        for did in (500, 501):
            deck = MediaDeck(deck_id=did, media_type=1, original_title="Show", unique_word_count=100)
            dlg._populate_deck_list(DeckPage(decks=[deck], total_items=1, page_size=20, offset=0))
            self.assertEqual(dlg._selected_target.deck_id, did)
        dlg._populate_deck_list(DeckPage(decks=[], total_items=0, page_size=20, offset=0))
        self.assertIsNone(dlg._selected_target)
        self.assertFalse(dlg.import_btn.isEnabled())

    def test_importer_sentence_unlock_needs_jiten_plus_and_order_survives_word_lists(self):
        from jiten_suite.client import (
            ORDER_CHRONOLOGICAL, ORDER_DECK_FREQ, ORDER_GLOBAL_FREQ, ORDER_IMPORT_ORDER, ORDER_SENTENCE_UNLOCK, DeckPage,
            MediaDeck,
        )
        from jiten_suite.importer.ui import ImporterDialog

        checks = []
        settings = Settings(api_key="ak_test", setup_done=True)
        settings.importer.download_prefs.order = ORDER_SENTENCE_UNLOCK
        dlg = ImporterDialog(
            None,
            settings=settings,
            on_open_settings=lambda: None,
            on_fetch_decks=lambda _q, _d: None,
            on_fetch_detail=lambda _did, _d: None,
            on_count=lambda *_a, **_k: None,
            on_get_cached_count=lambda *_a, **_k: None,
            on_get_cached_detail=lambda _did: None,
            on_load_cover=lambda _u, _cb: None,
            on_import=lambda *_a, **_k: None,
            on_save_prefs=lambda _o: None,
            on_check_plus=checks.append,
        )
        self.addCleanup(dlg.force_close)
        show = MediaDeck(deck_id=1, media_type=1, original_title="Show", unique_word_count=100)
        words = MediaDeck(deck_id=2, media_type=0, original_title="Words", unique_word_count=100,
                          study_deck_id=2, study_deck_type=2)
        dlg._populate_deck_list(DeckPage(decks=[show, words], total_items=2, page_size=20, offset=0))

        def unlock_enabled():
            idx = dlg.order_combo.findData(ORDER_SENTENCE_UNLOCK)
            return dlg.order_combo.model().item(idx).isEnabled()

        # Offered until Jiten says the account doesn't have Jiten+.
        self.assertTrue(unlock_enabled())
        self.assertEqual(dlg.order_combo.currentData(), ORDER_SENTENCE_UNLOCK)
        checks[0](False)
        self.assertFalse(unlock_enabled())
        self.assertEqual(dlg.order_combo.currentData(), ORDER_DECK_FREQ)
        self.assertEqual(dlg._options.order, ORDER_DECK_FREQ)
        checks[0](True)
        self.assertTrue(unlock_enabled())

        # A word list uses its own order without losing the one chosen for normal decks.
        for order in (ORDER_CHRONOLOGICAL, ORDER_SENTENCE_UNLOCK):
            dlg.order_combo.setCurrentIndex(dlg.order_combo.findData(order))
            dlg.deck_list.setCurrentRow(1)
            self.assertEqual(dlg.order_combo.currentData(), ORDER_IMPORT_ORDER)
            dlg.deck_list.setCurrentRow(0)
            self.assertEqual(dlg.order_combo.currentData(), order)

        # Word lists share their own choice, including Import order.
        words2 = MediaDeck(deck_id=3, media_type=0, original_title="More words", unique_word_count=100,
                           study_deck_id=3, study_deck_type=2)
        dlg._populate_deck_list(DeckPage(decks=[show, words, words2], total_items=3, page_size=20, offset=0))
        for order in (ORDER_GLOBAL_FREQ, ORDER_IMPORT_ORDER):
            dlg.deck_list.setCurrentRow(1)
            dlg.order_combo.setCurrentIndex(dlg.order_combo.findData(order))
            dlg.deck_list.setCurrentRow(2)
            self.assertEqual(dlg.order_combo.currentData(), order)
            dlg.deck_list.setCurrentRow(0)
            self.assertEqual(dlg.order_combo.currentData(), ORDER_SENTENCE_UNLOCK)

        # A late answer about Jiten+ doesn't undo the order picked for a word list.
        dlg.deck_list.setCurrentRow(1)
        dlg.order_combo.setCurrentIndex(dlg.order_combo.findData(ORDER_DECK_FREQ))
        checks[0](False)
        self.assertEqual(dlg.order_combo.currentData(), ORDER_DECK_FREQ)
        dlg.deck_list.setCurrentRow(0)
        self.assertFalse(unlock_enabled())

        # Another account is checked again.
        dlg.update_settings(Settings(api_key="ak_other", setup_done=True))
        self.assertEqual(len(checks), 2)

    def test_jiten_plus_is_checked_once_per_session(self):
        from jiten_suite.client import JitenClient, JitenError
        from jiten_suite.importer.controller import ImporterController

        settings = Settings(api_key="ak_test", setup_done=True)
        replies = [JitenError("server", "down"), {"tier": "none"}, {"tier": "trial"}]
        calls = []

        def request(_client, _method, path, **_kwargs):
            calls.append(path)
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        def run(work, ok, fail):
            try:
                value = work()
            except Exception as error:
                return fail(error)
            ok(value)

        ctrl = ImporterController(
            mw=SimpleNamespace(col=None), cover_cache=None, get_settings=lambda: settings, save_settings=lambda _s: None,
            get_profile_gen=lambda: 1, anki_closing=lambda: False, open_settings=lambda: None, run_background=run,
        )
        found = []
        with patch.object(JitenClient, "_request", request):
            ctrl._check_plus(found.append)
            self.assertEqual(found, [])  # Unknown, so nothing is blocked.
            ctrl._rate_limiter.clear()
            ctrl._check_plus(found.append)
            ctrl._check_plus(found.append)
            self.assertEqual((found, len(calls)), ([False, False], 2))
            settings.api_key = "ak_other"
            ctrl._check_plus(found.append)
            settings.api_key = ""
            ctrl._check_plus(found.append)
        self.assertEqual(found, [False, False, True, False])
        self.assertEqual(calls, ["/api/jiten-plus/status"] * 3)

    def test_importer_names_episode_study_decks_after_their_parent(self):
        from jiten_suite.client import DeckPage, MediaDeck
        from jiten_suite.importer.ui import ImporterDialog, _DeckRowWidget

        dlg = ImporterDialog(
            None,
            settings=Settings(api_key="ak_test", setup_done=True, title_language="english"),
            on_open_settings=lambda: None,
            on_fetch_decks=lambda _q, _d: None,
            on_fetch_detail=lambda _did, _d: None,
            on_count=lambda *_a, **_k: None,
            on_get_cached_count=lambda *_a, **_k: None,
            on_get_cached_detail=lambda _did: None,
            on_load_cover=lambda _u, _cb: None,
            on_import=lambda *_a, **_k: None,
            on_save_prefs=lambda _o: None,
        )
        self.addCleanup(dlg.force_close)
        show = "Love Live! Nijigasaki Gakuen School Idol Club"
        deck = MediaDeck(
            deck_id=11, media_type=1, original_title="Episode 1", study_deck_id=5, study_deck_type=0,
            unique_word_count=200, parent_original_title="虹ヶ咲", parent_english_title=show,
        )
        dlg._populate_deck_list(DeckPage(decks=[deck], total_items=1, page_size=20, offset=0))
        self.assertEqual(dlg.detail_title.text(), f"{show} - Episode 1")
        self.assertEqual(dlg.detail_subtitle.text(), "虹ヶ咲")
        self.assertEqual(dlg._desired_deck_name(), f"{show} - Episode 1")
        dlg.set_preview_title_language("original")
        self.assertEqual(dlg.detail_title.text(), "虹ヶ咲 - Episode 1")
        self.assertEqual(dlg.detail_subtitle.text(), show)
        self.assertEqual(dlg._row_widgets[11].title_label.toolTip() or dlg._row_widgets[11].title_label.text(),
                         "虹ヶ咲 - Episode 1")

        # An episode picked under its show in the catalog reads the same.
        dlg._selected_root = MediaDeck(20, 1, "虹ヶ咲", english_title=show)
        dlg._show_detail_titles(MediaDeck(21, 1, "Episode 2"))
        self.assertEqual((dlg.detail_title.text(), dlg.detail_subtitle.text()), ("虹ヶ咲 - Episode 2", show))

        # A long name is shortened before the episode.
        row = _DeckRowWidget(deck, title_language="english", show_coverage=True)
        self.addCleanup(row.close)
        row.resize(290, 74)
        row.show()
        self._app.processEvents()
        self.assertTrue(row.title_label.text().endswith("… - Episode 1"), row.title_label.text())
        self.assertEqual(row.title_label.toolTip(), f"{show} - Episode 1")

    def test_importer_dialog_ignores_saved_prefs_when_remember_is_off(self):
        from jiten_suite.client import ORDER_DECK_FREQ, ORDER_RANDOM
        from jiten_suite.importer.ui import ImporterDialog
        from jiten_suite.settings import DownloadPreferences, ImporterSettings

        settings = Settings(
            api_key="ak_test",
            setup_done=True,
            importer=ImporterSettings(
                remember_download_options=False,
                download_prefs=DownloadPreferences(exclude_kana=True, order=ORDER_RANDOM),
            ),
        )
        dlg = ImporterDialog(
            None,
            settings=settings,
            on_open_settings=lambda: None,
            on_fetch_decks=lambda _q, _d: None,
            on_fetch_detail=lambda _did, _d: None,
            on_count=lambda *_a, **_k: None,
            on_get_cached_count=lambda *_a, **_k: None,
            on_get_cached_detail=lambda _did: None,
            on_load_cover=lambda _u, _cb: None,
            on_import=lambda *_a, **_k: None,
            on_save_prefs=lambda _o: None,
        )
        self.addCleanup(dlg.force_close)
        self.assertFalse(dlg.exclude_kana_check.isChecked())
        self.assertEqual(dlg.order_combo.currentData(), ORDER_DECK_FREQ)


class _DeckEntry:
    def __init__(self, deck_id, name):
        self.id = deck_id
        self.name = name


class _DeckCol:
    def __init__(self):
        self._model = {
            "id": 100,
            "name": "JP Vocab",
            "flds": [{"name": "SentenceFurigana"}, {"name": "Word"}, {"name": "WordReading"}],
            "tmpls": [
                {"name": "Audio", "ord": 0, "qfmt": "{{SentenceFurigana}}"},
                {"name": "Vocab", "ord": 1, "qfmt": "{{Word}}"},
            ],
        }
        self.decks = self
        self.models = self

    def all_names_and_ids(self, **_kwargs):
        return [_DeckEntry(10, "Mining")]

    def get(self, item_id, default=None):
        return self._model if item_id == 100 else default

    def field_names(self, model):
        return [f["name"] for f in model["flds"]]


@unittest.skipIf(DeckDialog is None, "aqt.qt not installed")
class DeckAndPreviewDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def test_new_deck_never_auto_picks_fields_and_requires_word_choice(self):
        col = _DeckCol()
        samples = [["昨日[きのう]食[た]べた", "食べる", "たべる"]]
        with patch.object(ui_module.collect, "note_types_in_deck", return_value=[(100, "JP Vocab", 50)]), \
             patch.object(ui_module.collect, "sample_notes", return_value=samples):
            dialog = DeckDialog(None, col, None, set())
        self.addCleanup(dialog.close)

        row = dialog._rows[0]
        self.assertFalse(row["check"].isChecked())
        self.assertEqual(row["word"].currentData(), "")
        self.assertEqual(row["reading"].currentData(), "")
        self.assertEqual(row["example"].text(), "(choose a word field)")

        # Ticking the row without choosing a Word field must warn and refuse to accept.
        row["check"].setChecked(True)
        with patch.object(ui_module.QMessageBox, "warning") as warn:
            dialog._accept()
        warn.assert_called_once()
        self.assertIsNone(dialog.result_deck)

        # Choosing Word updates Example, follows the matching card template, and accepts cleanly.
        row["word"].setCurrentIndex(row["word"].findData("Word"))
        self.assertEqual(row["example"].text(), "食べる")
        self.assertEqual(row["template"].currentData(), 1)
        row["reading"].setCurrentIndex(row["reading"].findData("WordReading"))
        self.assertEqual(row["example"].text(), "食べる (たべる)")
        self.assertFalse(row["reading"].isHidden())

        # Checking Parse conjugated words hides Reading and drops the reading from Example.
        row["parse"].setChecked(True)
        self.assertTrue(row["reading"].isHidden())
        self.assertEqual(row["example"].text(), "食べる")

        dialog._accept()
        self.assertIsNotNone(dialog.result_deck)
        mapping = dialog.result_deck.note_types[100]
        self.assertTrue(mapping.parse_words)
        self.assertEqual((mapping.word_field, mapping.reading_field, mapping.template_ord), ("Word", "", 1))

    def test_only_jitens_own_note_type_has_its_fields_filled_in(self):
        def rows(name, fields, existing=None):
            col = _DeckCol()
            col.models._model["flds"] = [{"name": field} for field in fields]
            with patch.object(ui_module.collect, "note_types_in_deck", return_value=[(100, name, 5)]), \
                 patch.object(ui_module.collect, "sample_notes", return_value=[["猫", "ねこ"]]):
                dialog = DeckDialog(None, col, existing, set())
            self.addCleanup(dialog.close)
            row = dialog._rows[0]
            return row["check"].isChecked(), row["word"].currentData(), row["reading"].currentData(), row["example"].text()

        fields = ["Expression", "ExpressionReading"]
        self.assertEqual(rows("Lapis (Jiten)", fields), (True, "Expression", "ExpressionReading", "猫 (ねこ)"))
        self.assertEqual(rows("Lapis", fields)[:3], (False, "", ""))
        self.assertEqual(rows("Lapis (Jiten)", ["Expression", "Reading"])[:3], (False, "", ""))  # Fields were renamed.
        # Left out of this deck before, so it stays unticked.
        other = NoteTypeMapping(mid=5, name="Other", word_field="W", reading_field="", template_ord=0, template_name="")
        self.assertFalse(rows("Lapis (Jiten)", fields, DeckSync(deck_id=10, deck_name="Mining", note_types={5: other}))[0])

    def test_link_window_offers_jiten_sync(self):
        from jiten_suite.importer.ui import _LinkDeckDialog

        states = {1: "available", 2: "synced", 3: "available"}
        dialog = _LinkDeckDialog(None, "X", [(1, "A"), (2, "B"), (3, "C")], get_sync_state=states.get)
        self.addCleanup(dialog.close)
        check = dialog.sync_check
        self.assertFalse(check.isHidden())
        self.assertTrue(check.wanted())  # On unless the user turns it off.
        check.setChecked(False)
        self.assertFalse(check.wanted())
        dialog.deck_combo.setCurrentIndex(1)
        self.assertEqual((check.text(), check.isEnabled(), check.wanted()), ("Already in Jiten Sync", False, False))
        dialog.deck_combo.setCurrentIndex(2)
        self.assertEqual((check.text(), check.isEnabled(), check.isChecked()), ("Also add to Jiten Sync", True, True))
        check.setChecked(False)
        dialog.deck_combo.setCurrentIndex(0)
        self.assertFalse(check.wanted())  # Stays off for other decks.
        off = _LinkDeckDialog(None, "X", [(1, "A")], get_sync_state=lambda _did: "")
        self.addCleanup(off.close)
        self.assertTrue(off.sync_check.isHidden())
        self.assertFalse(off.sync_check.wanted())

    def test_existing_deck_preserves_saved_mapping(self):
        col = _DeckCol()
        existing = DeckSync(
            deck_id=10,
            deck_name="Mining",
            note_types={100: NoteTypeMapping(100, "JP Vocab", "Word", "WordReading", 1, "Vocab", parse_words=True)},
        )
        with patch.object(ui_module.collect, "note_types_in_deck", return_value=[(100, "JP Vocab", 50)]), \
             patch.object(ui_module.collect, "sample_notes", return_value=[["x", "猫", "ねこ"]]):
            dialog = DeckDialog(None, col, existing, set())
        self.addCleanup(dialog.close)

        row = dialog._rows[0]
        self.assertTrue(row["check"].isChecked())
        self.assertTrue(row["parse"].isChecked())
        self.assertTrue(row["reading"].isHidden())
        self.assertEqual(row["word"].currentData(), "Word")
        self.assertEqual(row["reading"].currentData(), "WordReading")
        self.assertEqual(row["template"].currentData(), 1)

    def test_preview_dialog_warns_only_on_high_unmatched(self):
        p_bad = Preview(cards_to_send=1, new_on_jiten=1, unmatched=9,
                        sample_matched=["猫"], sample_unmatched=["to eat", "a sentence"])
        d_bad = PreviewDialog(None, p_bad, lambda _p, _d: None)
        self.addCleanup(d_bad.close)
        self.assertIsNotNone(d_bad.unmatched_warning)

        p_ok = Preview(cards_to_send=95, new_on_jiten=95, unmatched=5, sample_matched=["猫"])
        d_ok = PreviewDialog(None, p_ok, lambda _p, _d: None)
        self.addCleanup(d_ok.close)
        self.assertIsNone(d_ok.unmatched_warning)

    def test_preview_dialog_marked_card_singular_and_plural_grammar(self):
        p_one = Preview(cards_to_send=1, anki_schedule=1, special={"Mastered": ["本"]}, special_counts={"Mastered": 1})
        d_one = PreviewDialog(None, p_one, lambda _p, _d: None)
        self.addCleanup(d_one.close)
        labels_one = [w.text() for w in d_one.findChildren(ui_module.QLabel)]
        self.assertTrue(any("1 marked card on Jiten will become a normal review card:" in t for t in labels_one))

        p_two = Preview(cards_to_send=2, anki_schedule=2, special={"Mastered": ["本", "猫"]}, special_counts={"Mastered": 2})
        d_two = PreviewDialog(None, p_two, lambda _p, _d: None)
        self.addCleanup(d_two.close)
        labels_two = [w.text() for w in d_two.findChildren(ui_module.QLabel)]
        self.assertTrue(any("2 marked cards on Jiten will become a normal review card:" not in t
                            and "2 marked cards on Jiten will become normal review cards:" in t for t in labels_two))

    def test_deck_dialog_overlap_warning_for_parent_and_subdeck(self):
        decks = [
            SimpleNamespace(id=1, name="Japanese"),
            SimpleNamespace(id=2, name="Japanese::Mining"),
        ]
        col = SimpleNamespace(
            decks=SimpleNamespace(
                all_names_and_ids=lambda **_k: decks,
                get=lambda did, default=False: {"id": did, "name": next(d.name for d in decks if d.id == did)},
            ),
            models=SimpleNamespace(get=lambda _mid: None, field_names=lambda _m: []),
        )
        with patch.object(ui_module.collect, "note_types_in_deck", return_value=[]):
            d_child = DeckDialog(None, col, None, taken_deck_ids={1}, existing_names=["Japanese"])
            self.addCleanup(d_child.close)
            self.assertFalse(d_child.overlap_label.isHidden())
            self.assertIn("parent deck", d_child.overlap_label.text())

            d_parent = DeckDialog(None, col, None, taken_deck_ids={2}, existing_names=["Japanese::Mining"])
            self.addCleanup(d_parent.close)
            self.assertFalse(d_parent.overlap_label.isHidden())
            self.assertIn("subdeck", d_parent.overlap_label.text())

    def test_frequency_rank_order_survives_delayed_list_loading(self):
        from jiten_suite.card_info.ranks_ui import FrequencyRanksDialog, default_rank_tokens
        from jiten_suite.client import CustomFrequencyList

        lists = [CustomFrequencyList(10, "Anime Core"), CustomFrequencyList(20, "VN Top")]
        saved = default_rank_tokens()
        saved.insert(0, "list:20")
        saved.insert(2, "list:10")
        for scenario in ("loaded", "pending", "failed", "moved while loading"):
            with self.subTest(scenario=scenario):
                callbacks = []
                dlg = FrequencyRanksDialog(
                    None, show_overall=True, show_custom_lists=True,
                    hidden_list_ids=[10], hidden_media_types=[], rank_order=saved,
                    has_api_key=True, on_fetch_lists=lambda force, done: callbacks.append(done),
                )
                self.addCleanup(dlg.close)
                expected = saved.copy()
                if scenario == "moved while loading":
                    dlg.list_widget.setCurrentRow(1)
                    dlg._move_selected(-1)
                    expected[1], expected[3] = expected[3], expected[1]
                if scenario == "failed":
                    callbacks[0](False, "Offline")
                elif scenario != "pending":
                    callbacks[0](True, lists)
                    self.assertEqual(dlg.list_widget.item(0).text(), "VN Top")
                    self.assertEqual(dlg.list_widget.item(2).text(), "Anime Core")
                dlg._accept_changes()
                self.assertEqual(dlg.result_rank_order, expected)
                self.assertEqual(dlg.result_hidden_list_ids, [10])

    def test_frequency_ranks_dialog_reorder_hide_and_reset(self):
        from jiten_suite.card_info.ranks_ui import FrequencyRanksDialog
        from jiten_suite.client import CustomFrequencyList
        from jiten_suite.settings import DEFAULT_HIDDEN_RANK_MEDIA_TYPES

        lists = [CustomFrequencyList(10, "Anime Core"), CustomFrequencyList(20, "VN Top")]
        dlg = FrequencyRanksDialog(
            None,
            show_overall=True,
            show_custom_lists=True,
            hidden_list_ids=[],
            hidden_media_types=list(DEFAULT_HIDDEN_RANK_MEDIA_TYPES),
            rank_order=[],
            loaded_lists=lists,
            has_api_key=True,
        )
        self.addCleanup(dlg.close)

        # Default order puts custom lists first, then Global, then core 5 media types checked.
        self.assertEqual(dlg.list_widget.item(2).text(), "Global")
        # Move "VN Top" (row 1) up to row 0, hide all media types, and uncheck overall (row 2).
        dlg.list_widget.setCurrentRow(1)
        dlg._move_selected(-1)
        dlg._hide_media()
        dlg.list_widget.item(2).setCheckState(ui_module._enum(ui_module.Qt, "CheckState", "Unchecked"))
        dlg._accept_changes()

        self.assertFalse(dlg.result_show_overall)
        self.assertEqual(dlg.result_rank_order[:3], ["list:20", "list:10", "overall"])
        self.assertEqual(len(dlg.result_hidden_media_types), 11)

        # Reset defaults clears custom order and restores core 5 media types enabled.
        dlg._reset_defaults()
        dlg._accept_changes()
        self.assertTrue(dlg.result_show_overall)
        self.assertEqual(dlg.result_rank_order, [])
        self.assertEqual(dlg.result_hidden_list_ids, [])
        self.assertEqual(dlg.result_hidden_media_types, list(DEFAULT_HIDDEN_RANK_MEDIA_TYPES))

    def test_frequency_ranks_dialog_hides_jiten_plus_error_on_auto_load(self):
        from jiten_suite.card_info.ranks_ui import FrequencyRanksDialog
        from jiten_suite.settings import DEFAULT_HIDDEN_RANK_MEDIA_TYPES

        calls: list[bool] = []

        def fake_fetch(force: bool, done):
            calls.append(force)
            done(False, "Saved custom frequency lists require Jiten+.")

        dlg = FrequencyRanksDialog(
            None,
            show_overall=True,
            show_custom_lists=True,
            hidden_list_ids=[],
            hidden_media_types=list(DEFAULT_HIDDEN_RANK_MEDIA_TYPES),
            rank_order=[],
            loaded_lists=None,
            has_api_key=True,
            on_fetch_lists=fake_fetch,
        )
        self.addCleanup(dlg.close)

        # Auto-load stays quiet on Jiten+ 403 so non-Jiten+ users aren't nagged.
        self.assertEqual(calls, [False])
        self.assertEqual(dlg.status_label.text(), "")
        self.assertTrue(dlg.status_label.isHidden())

        # Clicking Refresh lists explicitly explains why custom lists didn't load.
        dlg.refresh_btn.click()
        self.assertEqual(calls, [False, True])
        self.assertEqual(dlg.status_label.text(), "Saved custom frequency lists require Jiten+.")
        self.assertFalse(dlg.status_label.isHidden())

    def test_frequency_ranks_dialog_preserves_drag_reorder_without_rows_moved(self):
        from jiten_suite.card_info.ranks_ui import FrequencyRanksDialog
        from jiten_suite.card_info.render import render_card_info_inner
        from jiten_suite.client import FrequencyRankEntry, WordFrequencyRanks
        from jiten_suite.settings import DEFAULT_HIDDEN_RANK_MEDIA_TYPES

        dlg = FrequencyRanksDialog(
            None,
            show_overall=True,
            show_custom_lists=False,
            hidden_list_ids=[],
            hidden_media_types=list(DEFAULT_HIDDEN_RANK_MEDIA_TYPES),
            rank_order=[],
            loaded_lists=[],
            has_api_key=False,
        )
        self.addCleanup(dlg.close)

        # Simulate Qt InternalMove drag-and-drop (which moves items without emitting rowsMoved):
        # Move Web novel (media:8) right after Visual novel (row 4), check it, and uncheck Manga/Video game.
        wn_row = next(
            i for i in range(dlg.list_widget.count()) if dlg.list_widget.item(i).data(ui_module._enum(ui_module.Qt, "ItemDataRole", "UserRole")) == "media:8"
        )
        wn_item = dlg.list_widget.takeItem(wn_row)
        wn_item.setCheckState(ui_module._enum(ui_module.Qt, "CheckState", "Checked"))
        dlg.list_widget.insertItem(4, wn_item)
        for i in range(dlg.list_widget.count()):
            item = dlg.list_widget.item(i)
            tok = item.data(ui_module._enum(ui_module.Qt, "ItemDataRole", "UserRole"))
            if tok in ("media:9", "media:6"):
                item.setCheckState(ui_module._enum(ui_module.Qt, "CheckState", "Unchecked"))
        dlg._accept_changes()

        self.assertEqual(dlg.result_rank_order[:5], ["overall", "media:1", "media:4", "media:7", "media:8"])

        ranks = WordFrequencyRanks(
            global_rank=FrequencyRankEntry(rank=500, amount=100, percentage=10.0),
            by_type={
                1: FrequencyRankEntry(rank=800, amount=10),   # Anime
                4: FrequencyRankEntry(rank=400, amount=10),   # Novel
                7: FrequencyRankEntry(rank=900, amount=10),   # VN
                8: FrequencyRankEntry(rank=100, amount=10),   # WN (lowest rank, should still be last)
            },
        )
        html = render_card_info_inner(
            "n1",
            expanded=True,
            ranks=ranks,
            show_overall_rank=dlg.result_show_overall,
            show_custom_lists=False,
            hidden_media_types=dlg.result_hidden_media_types,
            rank_order=dlg.result_rank_order,
            show_sentences=False,
        )
        positions = [html.index(s) for s in ("Global #500", "Anime #800", "Novel #400", "VN #900", "Web Novel #100")]
        self.assertEqual(positions, sorted(positions))

    def test_update_all_decks_dialog_keeps_distinct_anki_decks_for_same_jiten_deck(self):
        from jiten_suite.imported_decks import ImportedDeckLink
        from jiten_suite.importer.update_ui import UpdateAllDecksDialog
        from jiten_suite.importer.updater import DeckUpdatePlan, IncomingNote

        link_a = ImportedDeckLink(anki_deck_id=101, anki_deck_name="Yotsuba Full", jiten_deck_id=42)
        link_b = ImportedDeckLink(anki_deck_id=202, anki_deck_name="Yotsuba Top 500", jiten_deck_id=42)
        def _note(word: str, reading: str, wid: int) -> IncomingNote:
            return IncomingNote(
                model_name="Lapis",
                field_names=["Expression"],
                fields={"Expression": word},
                tags=[],
                word=word,
                reading=reading,
                id_key=f"id:{wid}:0",
            )

        plan_a = DeckUpdatePlan(
            anki_deck_id=101,
            anki_deck_name="Yotsuba Full",
            jiten_deck_id=42,
            to_add=[_note("猫", "ねこ", 1)],
        )
        plan_b = DeckUpdatePlan(
            anki_deck_id=202,
            anki_deck_name="Yotsuba Top 500",
            jiten_deck_id=42,
            to_add=[_note("犬", "いぬ", 2), _note("鳥", "とり", 3)],
        )

        callbacks = []

        def fake_check_all(_on_progress, on_done):
            callbacks.append(on_done)

        dlg = UpdateAllDecksDialog(
            None,
            deck_count=2,
            default_remove_unstudied=True,
            on_check_all=fake_check_all,
            on_apply_all=lambda _sel, _rem, _done: None,
            on_skip_all=lambda: None,
        )
        self.addCleanup(dlg.close)

        # Skip all stays disabled while checking.
        self.assertFalse(dlg.skip_all_btn.isEnabled())

        callbacks[0]([(link_a, plan_a, None), (link_b, plan_b, None)])
        self.assertTrue(dlg.skip_all_btn.isEnabled())
        selected = dlg._selected_entries()
        self.assertEqual([link.anki_deck_id for link, _ in selected], [101, 202])
        self.assertEqual(sum(len(p.to_add) for _, p in selected), 3)

    def test_settings_account_toggle_label_and_filter_menu_reset(self):
        from jiten_suite.settings import Settings
        from jiten_suite.settings_ui import SettingsDialog

        col = _DummyCol()
        dlg = SettingsDialog(
            parent=None,
            col=col,
            settings=Settings(api_key="test-key-123"),
            get_status=lambda: {},
            on_save=lambda _s: None,
            on_test=lambda _b, _k, _d: None,
            on_sync=lambda _f: None,
        )
        self.addCleanup(dlg.force_close)

        # Collapsed account header uses clear API key wording.
        self.assertTrue(dlg.account_details.isHidden())
        self.assertEqual(dlg.account_toggle.text(), "Edit API key")
        dlg.account_toggle.click()
        self.assertFalse(dlg.account_details.isHidden())
        self.assertEqual(dlg.account_toggle.text(), "Hide")

        # Checking every individual media filter cleanly collapses to "All media" only.
        for act in dlg._ci_media_actions.values():
            act.setChecked(True)
        dlg._on_ci_media_toggled()
        self.assertTrue(dlg._ci_media_all_action.isChecked())
        self.assertFalse(any(act.isChecked() for act in dlg._ci_media_actions.values()))
        self.assertEqual(dlg.ci_media_btn.text(), "All media")

    def test_settings_live_preview_emits_on_visual_changes_and_clears_on_close(self):
        from jiten_suite.settings import Settings
        from jiten_suite.settings_ui import SettingsDialog

        previews: list[Settings | None] = []
        saved: list[Settings] = []
        dlg = SettingsDialog(
            parent=None,
            col=_DummyCol(),
            settings=Settings(api_key="test-key-123"),
            get_status=lambda: {},
            on_save=lambda s: saved.append(s),
            on_test=lambda _b, _k, _d: None,
            on_sync=lambda _f: None,
            on_preview=lambda s: previews.append(s),
        )
        self.addCleanup(dlg.force_close)

        # Loading the dialog must not emit a premature preview.
        self.assertEqual(previews, [])

        # Non-visual edits (API key, auto-sync) should not trigger live preview.
        dlg.auto_check.setChecked(not dlg.auto_check.isChecked())
        self.assertEqual(previews, [])

        # Visual display edits trigger live preview without saving.
        dlg.cov_thumbs_check.setChecked(False)
        self.assertEqual(len(previews), 1)
        self.assertFalse(previews[-1].coverage.show_thumbnails)
        self.assertEqual(saved, [])

        dlg.ci_furigana_check.setChecked(False)
        self.assertEqual(len(previews), 2)
        self.assertFalse(previews[-1].card_info.show_furigana)

        # Closing/canceling clears live preview back to saved settings.
        dlg.force_close()
        self.assertIsNone(previews[-1])
        self.assertEqual(saved, [])

    def test_reorder_dialog_auto_loads_custom_lists_and_stays_quiet_on_error(self):
        from jiten_suite.client import CustomFrequencyList
        from jiten_suite.deck_tools.ui import ReorderFrequencyDialog

        # With saved custom lists: automatically populated without a manual button.
        dlg = ReorderFrequencyDialog(
            None,
            decks=[(1, "Yotsuba&!")],
            has_api_key=True,
            on_fetch_custom_lists=lambda done: done(True, [CustomFrequencyList(7, "My Anime Core")]),
            on_preview=lambda *a: None,
            on_apply=lambda *a: None,
        )
        self.addCleanup(dlg.force_close)
        self.assertFalse(hasattr(dlg, "load_lists_btn"))
        self.assertGreaterEqual(dlg.source_combo.findData("custom:7"), 0)
        self.assertEqual(dlg.source_combo.currentData(), "global")

        # On 403 (non-Jiten+): stays silent and leaves status label clean.
        dlg2 = ReorderFrequencyDialog(
            None,
            decks=[(1, "Yotsuba&!")],
            has_api_key=True,
            on_fetch_custom_lists=lambda done: done(False, "Custom frequency lists require Jiten+."),
            on_preview=lambda *a: None,
            on_apply=lambda *a: None,
        )
        self.addCleanup(dlg2.force_close)
        self.assertIn("Click Preview order", dlg2.status_label.text())

    def test_closing_the_reorder_window_while_it_checks_says_so(self):
        from aqt.qt import QWidget
        from jiten_suite.deck_tools import controller as controller_module

        parent = QWidget()
        self.addCleanup(parent.deleteLater)
        parent.col = _DummyCol()
        messages, finish = [], []
        ctrl = controller_module.DeckToolsController(
            mw=parent, store=None, get_settings=lambda: Settings(api_key="ak_test"), save_settings=lambda _s: None,
            get_profile_name=lambda: "User 1", get_profile_gen=lambda: 1, anki_closing=lambda: False,
            open_settings=lambda: None, notify=lambda text, *_a: messages.append(text), run_background=lambda *_a: None,
        )
        ctrl._run_reorder_preview = lambda *a: finish.append(a[-1])
        with patch.object(controller_module, "list_selectable_decks", return_value=[(1, "Mining")]):
            for case, expected in (("idle", 0), ("checking", 1), ("finished", 0), ("Anki closes it", 0)):
                with self.subTest(case):
                    messages.clear()
                    ctrl.open_reorder_dialog()
                    dialog = ctrl._reorder_dialog
                    if case != "idle":
                        dialog.preview_btn.click()
                    if case == "finished":
                        finish[-1](False, "Couldn't reach Jiten.")
                    dialog.force_close() if case == "Anki closes it" else dialog.close()
                    self.assertEqual(len(messages), expected)
                    self.assertIsNone(ctrl._reorder_dialog)

    def test_reorder_dialog_shows_progress_and_time_left(self):
        import time

        from jiten_suite.deck_tools.sentence_order import SentenceProgress
        from jiten_suite.deck_tools.ui import ReorderFrequencyDialog

        progress, finish = SentenceProgress(), []
        dlg = ReorderFrequencyDialog(
            None, decks=[(1, "Mining")], on_preview=lambda *a: finish.append(a[-1]), on_apply=lambda *a: None,
            on_list_fields=lambda *a: ["Sentence"], get_sentence_field=lambda _d: "Sentence", get_progress=lambda: progress,
        )
        self.addCleanup(dlg.force_close)
        dlg.sort_combo.setCurrentIndex(1)
        dlg.preview_btn.click()
        self.assertFalse(dlg.progress_bar.isHidden())
        self.assertEqual(dlg.progress_bar.maximum(), 0)
        dlg._show_progress()
        self.assertEqual(dlg.status_label.text(), "Reading the sentences…")

        progress.total, progress.checked, progress.chars_left = 20_000, 8_000, 300_000
        progress.minute_chars_left, progress.minute_ends = 0, time.monotonic() + 43
        dlg._show_progress()
        self.assertEqual(dlg.status_label.text(), "Checked 8,000 of 20,000 sentences · about 1 min 43 s left")
        self.assertEqual((dlg.progress_bar.value(), dlg.progress_bar.maximum()), (8_000, 20_000))
        progress.waiting = True
        dlg._show_progress()
        self.assertIn("Waiting 43 s before the next batch…", dlg.status_label.text())

        finish[0](False, "Couldn't reach Jiten.")
        self.assertTrue(dlg.progress_bar.isHidden())
        self.assertFalse(dlg._progress_timer.isActive())
        self.assertEqual(dlg.status_label.text(), "Couldn't reach Jiten.")

        dlg.preview_btn.click()
        dlg.sort_combo.setCurrentIndex(0)  # Changing an option cancels the check.
        self.assertTrue(dlg.progress_bar.isHidden())
        self.assertFalse(dlg._progress_timer.isActive())

    def test_reorder_dialog_replaces_custom_lists_when_the_account_changes(self):
        from jiten_suite.client import CustomFrequencyList
        from jiten_suite.deck_tools.ui import ReorderFrequencyDialog

        lists = [CustomFrequencyList(7, "Old A"), CustomFrequencyList(8, "Old B")]
        dlg = ReorderFrequencyDialog(
            None, decks=[(1, "Mining")], has_api_key=True, on_fetch_custom_lists=lambda done: done(True, lists),
            on_preview=lambda *a: None, on_apply=lambda *a: None,
        )
        self.addCleanup(dlg.force_close)
        dlg.source_combo.setCurrentIndex(dlg.source_combo.findData("custom:7"))
        lists[:] = [CustomFrequencyList(9, "New")]
        dlg.account_changed()
        shown = [dlg.source_combo.itemData(i) for i in range(dlg.source_combo.count())]
        self.assertEqual([key for key in shown if key.startswith("custom:")], ["custom:9"])
        self.assertEqual(dlg.source_combo.currentData(), "global")

    def test_reorder_dialog_says_why_no_card_could_be_sorted(self):
        from jiten_suite.deck_tools.frequency import RepositionItem, RepositionPlan
        from jiten_suite.deck_tools.ui import _PLAIN_TEXT, ReorderFrequencyDialog

        dlg = ReorderFrequencyDialog(
            None, decks=[(1, "Mining")], on_preview=lambda *a: None, on_apply=lambda *a: None)
        self.addCleanup(dlg.force_close)
        dlg._populate_preview(RepositionPlan(
            1, "Mining", "", 3, 0, 3, 0, [RepositionItem(5, "空欄", "", None, "", "empty field")],
            summary="Not sorted: 3", unmatched_reasons={"empty field": 2, 'no "<b>" field': 1}))
        self.assertEqual(
            dlg.status_label.text(),
            'No Japanese words found in this field (2 empty field, 1 no "<b>" field). Try another one.')
        self.assertEqual(dlg.status_label.textFormat(), _PLAIN_TEXT)
        self.assertEqual(dlg.preview_list.item(0).text(), "New #1 · 空欄 (empty field)")
        self.assertFalse(dlg.apply_btn.isEnabled())

        # The same goes for a frequency list that has none of the words.
        dlg.preview_list.clear()
        dlg._populate_preview(RepositionPlan(1, "Mining", "Global", 1, 0, 1, 0, [RepositionItem(5, "空欄", "", None)]))
        self.assertEqual(dlg.preview_list.item(0).text(), "New #1 · 空欄 (unmatched)")
        self.assertFalse(dlg.apply_btn.isEnabled())

    def test_reorder_preview_lists_the_unsorted_cards_and_wraps_long_rows(self):
        from jiten_suite.deck_tools.frequency import RepositionItem, RepositionPlan
        from jiten_suite.deck_tools.ui import MAX_REORDER_ROWS, ReorderFrequencyDialog

        dlg = ReorderFrequencyDialog(
            None, decks=[(1, "Mining")], on_preview=lambda *a: None, on_apply=lambda *a: None)
        self.addCleanup(dlg.force_close)

        def preview(count):
            items = [RepositionItem(i, "今日はとても長い話をします。" * 4, "", None, "", "i+9: " + "、".join(["長い言葉"] * 9))
                     for i in range(count - 1)] + [RepositionItem(count, "空欄", "", None, "", "empty field")]
            dlg._populate_preview(RepositionPlan(1, "Mining", "", count, count - 1, 1, 0, items, summary="Sorted"))
            return dlg.preview_list

        rows = preview(1200)
        self.assertEqual(rows.count(), 1200)
        self.assertEqual(rows.item(1199).text(), "New #1,200 · 空欄 (empty field)")
        dlg.show()
        QApplication.processEvents()
        self.assertEqual(rows.horizontalScrollBar().maximum(), 0)
        self.assertGreater(rows.visualItemRect(rows.item(0)).height(), rows.visualItemRect(rows.item(1199)).height())
        dlg.preview_list.clear()
        rows = preview(MAX_REORDER_ROWS + 3)
        self.assertEqual(rows.item(rows.count() - 1).text(), "…and 3 more cards")

    def test_reorder_dialog_opens_with_the_last_used_order(self):
        from jiten_suite.client import CustomFrequencyList
        from jiten_suite.deck_tools.ui import ReorderFrequencyDialog

        saved, loads = {}, []

        def reopen(field="Sentence"):
            dlg = ReorderFrequencyDialog(
                None, decks=[(1, "Mining")], has_api_key=True, on_fetch_custom_lists=loads.append,
                on_preview=lambda *a: None, on_apply=lambda *a: None,
                on_list_fields=lambda *a: ["Word", "Sentence"], get_sentence_field=lambda _did: field,
                saved_order=dict(saved), on_order_chosen=saved.__setitem__)
            self.addCleanup(dlg.force_close)
            return dlg

        def chosen(dlg):
            return dlg.sort_combo.currentData(), dlg.source_combo.currentData()

        dlg = reopen()
        self.assertEqual(chosen(dlg), ("frequency", "global"))
        dlg.sort_combo.setCurrentIndex(1)
        dlg = reopen()
        self.assertEqual(chosen(dlg), ("sentence", "global"))
        self.assertEqual(dlg.field_combo.currentData(), "Sentence")
        self.assertTrue(dlg.preview_btn.isEnabled())
        self.assertIn("Click Preview order to check", dlg.status_label.text())
        self.assertIn("Choose the field", reopen(field="").status_label.text())

        dlg.sort_combo.setCurrentIndex(0)
        dlg.source_combo.setCurrentIndex(2)
        self.assertEqual(chosen(reopen()), ("frequency", dlg.source_combo.itemData(2)))

        # A custom list is selected once the lists have loaded.
        lists = [CustomFrequencyList(7, "Mine"), CustomFrequencyList(8, "Other")]
        loads[-1](True, lists)
        dlg = reopen()
        loads[-1](True, lists)
        dlg.source_combo.setCurrentIndex(dlg.source_combo.findData("custom:8"))
        self.assertEqual(saved["source"], "custom:8")
        dlg = reopen()
        self.assertEqual(chosen(dlg), ("frequency", "global"))
        loads[-1](True, lists)
        self.assertEqual(chosen(dlg), ("frequency", "custom:8"))

        dlg = reopen()  # The list is gone, or loading failed.
        loads[-1](True, lists[:1])
        self.assertEqual(chosen(dlg), ("frequency", "global"))
        reopen()
        loads[-1](False, "offline")
        self.assertEqual(saved["source"], "custom:8")  # Only the user's own choices are saved.

        dlg = reopen()  # The user chose something else, or started a preview, before the lists loaded.
        dlg.preview_btn.click()
        loads[-1](True, lists)
        self.assertEqual(chosen(dlg), ("frequency", "global"))
        dlg = reopen()
        dlg.source_combo.setCurrentIndex(1)
        picked = dlg.source_combo.currentData()
        loads[-1](True, lists)
        self.assertEqual(chosen(dlg), ("frequency", picked))

    def test_reorder_dialog_explains_gather_order_only_for_subdecks(self):
        from jiten_suite.deck_tools.ui import ReorderFrequencyDialog

        dlg = ReorderFrequencyDialog(
            None, decks=[(1, "Plain"), (2, "Show"), (3, "Show::Episode 1")],
            on_preview=lambda *a: None, on_apply=lambda *a: None,
        )
        self.addCleanup(dlg.force_close)
        dlg.show()
        self.assertFalse(dlg.gather_hint.isVisible())
        dlg.deck_combo.setCurrentIndex(1)
        self.assertTrue(dlg.gather_hint.isVisible())
        dlg.subdecks_check.setChecked(False)
        self.assertFalse(dlg.gather_hint.isVisible())

    def test_reorder_dialog_switches_between_frequency_and_unknown_words(self):
        from jiten_suite.deck_tools.ui import ReorderFrequencyDialog

        previews = []
        fields = {1: ["Word", "Sentence"], 2: ["Front", "Back", "Sentence"]}
        saved = {}
        cancelled = []
        dlg = ReorderFrequencyDialog(
            None,
            decks=[(1, "Mining"), (2, "Core")],
            on_preview=lambda *args: previews.append(args),
            on_apply=lambda *a: None,
            on_list_fields=lambda deck_id, _subdecks: fields[deck_id],
            get_sentence_field=lambda deck_id: saved.get(deck_id, ""),
            on_field_chosen=saved.__setitem__,
            on_cancel_preview=lambda: cancelled.append(True),
        )
        self.addCleanup(dlg.force_close)
        dlg.show()
        self.assertTrue(dlg.source_combo.isVisible())
        self.assertFalse(dlg.field_combo.isVisible())
        dlg.preview_btn.click()
        self.assertEqual(previews[-1][:3], (1, True, "global"))

        dlg.sort_combo.setCurrentIndex(1)
        self.assertFalse(dlg.source_combo.isVisible())
        self.assertTrue(dlg.field_combo.isVisible())
        self.assertIn("sent to Jiten", dlg.sort_hint.text())
        self.assertFalse(dlg.preview_btn.isEnabled())  # Nothing is sent until the user picks a field.
        dlg.preview_btn.click()
        self.assertEqual(len(previews), 1)
        dlg.field_combo.setCurrentIndex(dlg.field_combo.findData("Sentence"))
        dlg.preview_btn.click()
        self.assertEqual(previews[-1][2], "sentence:Sentence")

        cancelled.clear()
        dlg.subdecks_check.toggle()  # Any change stops the check that's still running.
        self.assertEqual(len(cancelled), 1)
        dlg.subdecks_check.toggle()  # Nothing is running now.
        self.assertEqual(len(cancelled), 1)

        dlg.deck_combo.setCurrentIndex(1)  # Each deck needs its own choice.
        self.assertEqual(dlg.field_combo.currentData(), "")
        self.assertGreater(dlg.field_combo.findData("Back"), 0)
        self.assertFalse(dlg.preview_btn.isEnabled())
        dlg.deck_combo.setCurrentIndex(0)  # The first deck's choice is remembered.
        self.assertEqual(dlg.field_combo.currentData(), "Sentence")
        self.assertTrue(dlg.preview_btn.isEnabled())
        self.assertEqual(saved, {1: "Sentence"})
        dlg.subdecks_check.toggle()
        self.assertEqual(dlg.field_combo.currentData(), "Sentence")

        fields[1] = ["Word", "Example"]  # The field was renamed.
        dlg.deck_combo.setCurrentIndex(1)
        dlg.deck_combo.setCurrentIndex(0)
        self.assertEqual(dlg.field_combo.currentData(), "")
        self.assertFalse(dlg.preview_btn.isEnabled())
        dlg.sort_combo.setCurrentIndex(0)
        self.assertTrue(dlg.preview_btn.isEnabled())

    def test_importer_subtitle_elides_instead_of_being_cut_off(self):
        from jiten_suite.client import MediaDeck
        from jiten_suite.importer.ui import _DeckRowWidget

        deck = MediaDeck(deck_id=10, media_type=7, original_title="Title", unique_word_count=21_949, children_deck_count=4)
        row = _DeckRowWidget(deck, title_language="original", show_coverage=True)
        self.addCleanup(row.close)
        row.resize(200, 74)
        row.show()
        self._app.processEvents()
        label = row.meta_label
        self.assertTrue(label.text().endswith("…"), label.text())
        self.assertIn("21,949 unique · 4 subdecks", label.toolTip())
        self.assertLessEqual(label.fontMetrics().horizontalAdvance(label.text()), label.width())
        row.resize(600, 74)
        self._app.processEvents()
        self.assertTrue(label.text().endswith("4 subdecks"), label.text())
        self.assertEqual(label.toolTip(), "")

    def test_importer_title_elides_and_recovers_on_resize_and_language_change(self):
        from jiten_suite.client import MediaDeck
        from jiten_suite.importer.ui import _DeckRowWidget

        title = "Love Live! Nijigasaki Gakuen School Idol Club Season 2"
        deck = MediaDeck(deck_id=10, media_type=1, original_title=title, english_title="Short")
        row = _DeckRowWidget(deck, title_language="original", show_coverage=True)
        self.addCleanup(row.close)
        row.resize(290, 74)
        row.show()
        self._app.processEvents()
        label = row.title_label
        self.assertTrue(label.text().endswith("…"))
        self.assertEqual(label.toolTip(), title)

        before = label.width()
        row.set_in_anki(True)
        self._app.processEvents()
        self.assertLess(label.width(), before)
        self.assertTrue(label.text().endswith("…"))
        self.assertLessEqual(label.fontMetrics().horizontalAdvance(label.text()), label.width())

        row.set_title_language("english")
        self.assertEqual(label.text(), "Short")
        self.assertEqual(label.toolTip(), "")
        row.set_title_language("original")
        row.resize(label.fontMetrics().horizontalAdvance(title) + 240, 74)
        self._app.processEvents()
        self.assertEqual(label.text(), title)
        self.assertEqual(label.toolTip(), "")

    def test_importer_dialog_live_previews_and_reverts_title_language(self):
        from jiten_suite.client import DeckPage, MediaDeck
        from jiten_suite.importer.ui import ImporterDialog
        from jiten_suite.settings import Settings

        deck = MediaDeck(
            deck_id=10,
            media_type=9,
            original_title="よつばと！",
            romaji_title="Yotsubato!",
            english_title="Yotsuba&!",
            unique_word_count=500,
        )
        page = DeckPage(decks=[deck], total_items=1, page_size=20, offset=0)
        dlg = ImporterDialog(
            None,
            Settings(api_key="test-key", title_language="original"),
            on_open_settings=lambda: None,
            on_fetch_decks=lambda _q, done: done(page, None),
            on_fetch_detail=lambda *_a: None,
            on_count=lambda *_a, **_kw: None,
            on_get_cached_count=lambda *_a, **_kw: None,
            on_get_cached_detail=lambda *_a, **_kw: None,
            on_load_cover=lambda *_a: None,
            on_import=lambda *_a: None,
            on_save_prefs=lambda *_a: None,
        )
        self.addCleanup(dlg.close)

        self.assertEqual(dlg._row_widgets[10].title_label.text(), "よつばと！")
        self.assertEqual(dlg.detail_title.text(), "よつばと！")

        dlg.set_preview_title_language("english")
        self.assertEqual(dlg._row_widgets[10].title_label.text(), "Yotsuba&!")
        self.assertEqual(dlg.detail_title.text(), "Yotsuba&!")
        self.assertIn("Yotsuba&!", dlg.dest_preview_label.text())

        dlg.set_preview_title_language(None)
        self.assertEqual(dlg._row_widgets[10].title_label.text(), "よつばと！")
        self.assertEqual(dlg.detail_title.text(), "よつばと！")

    def test_frequency_ranks_dialog_emits_live_preview_on_edits(self):
        from jiten_suite.card_info.ranks_ui import FrequencyRanksDialog
        from jiten_suite.settings import DEFAULT_HIDDEN_RANK_MEDIA_TYPES

        events: list[tuple[bool, list[int], list[int], list[str]]] = []
        dlg = FrequencyRanksDialog(
            None,
            show_overall=True,
            show_custom_lists=False,
            hidden_list_ids=[],
            hidden_media_types=list(DEFAULT_HIDDEN_RANK_MEDIA_TYPES),
            rank_order=[],
            loaded_lists=[],
            has_api_key=False,
            on_preview=lambda so, hl, hm, ro: events.append((so, hl, hm, ro)),
        )
        self.addCleanup(dlg.close)

        self.assertEqual(events, [])
        # Unchecking Global emits live preview immediately.
        dlg.list_widget.item(0).setCheckState(ui_module._enum(ui_module.Qt, "CheckState", "Unchecked"))
        self.assertEqual(len(events), 1)
        self.assertFalse(events[-1][0])

        # Moving Anime up to row 0 emits updated order.
        dlg.list_widget.setCurrentRow(1)
        dlg._move_selected(-1)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[-1][3][:2], ["media:1", "overall"])

        # Hide media emits a single consolidated preview (all 11 media hidden).
        dlg._hide_media()
        self.assertEqual(len(events), 3)
        self.assertEqual(len(events[-1][2]), 11)

        # Reset defaults emits clean defaults.
        dlg._reset_defaults()
        self.assertEqual(len(events), 4)
        self.assertTrue(events[-1][0])
        self.assertEqual(events[-1][3], [])

    def test_suspend_known_dialog_constructs_cleanly(self):
        from jiten_suite.deck_tools.ui import SuspendKnownDialog
        from jiten_suite.settings import DeckToolsSettings

        dlg = SuspendKnownDialog(
            None,
            decks=[(1, "Yotsuba&!")],
            defaults=DeckToolsSettings(),
            on_scan=lambda *a: None,
            on_apply=lambda *a: None,
            get_batches=lambda: [],
            on_revert=lambda *a: None,
            get_tagged_counts=lambda: (0, 0),
            on_unsuspend_all=lambda: None,
        )
        self.addCleanup(dlg.force_close)
        self.assertEqual(dlg.deck_combo.currentData(), 1)

    def test_reopening_deck_tools_for_another_deck_drops_the_old_preview(self):
        from jiten_suite.deck_tools.ui import ReorderFrequencyDialog, SuspendKnownDialog
        from jiten_suite.settings import DeckToolsSettings

        decks = [(1, "Anime A"), (2, "Zeta B")]
        suspend = SuspendKnownDialog(
            None, decks=decks, defaults=DeckToolsSettings(), on_scan=lambda *a: None, on_apply=lambda *a: None,
            get_batches=lambda: [], on_revert=lambda *a: None,
        )
        reorder = ReorderFrequencyDialog(
            None, decks=decks, has_api_key=False, on_fetch_custom_lists=lambda done: None,
            on_preview=lambda *a: None, on_apply=lambda *a: None,
        )
        for dlg in (suspend, reorder):
            self.addCleanup(dlg.force_close)
            for scanning in (False, True):
                with self.subTest(dialog=type(dlg).__name__, scanning=scanning):
                    dlg.select_deck(2, decks=decks)
                    dlg._plan = object()
                    dlg.apply_btn.setEnabled(True)
                    dlg._scanning = scanning
                    gen = dlg._request_gen

                    # The first deck is the one Qt doesn't send a change signal for.
                    dlg.select_deck(1, decks=decks)
                    self.assertEqual(dlg.deck_combo.currentData(), 1)
                    self.assertIsNone(dlg._plan)
                    self.assertFalse(dlg.apply_btn.isEnabled())
                    self.assertGreater(dlg._request_gen, gen)  # a scan still running is ignored

    def _importer_dialog(self, settings=None, **callbacks):
        from jiten_suite.importer.ui import ImporterDialog

        args = dict(
            on_open_settings=lambda: None, on_fetch_decks=lambda *_a: None, on_fetch_detail=lambda *_a: None,
            on_count=lambda *_a, **_kw: None, on_get_cached_count=lambda *_a, **_kw: None,
            on_get_cached_detail=lambda *_a, **_kw: None, on_load_cover=lambda *_a: None,
            on_import=lambda *_a, **_kw: None, on_save_prefs=lambda *_a: None,
        )
        args.update(callbacks)
        dlg = ImporterDialog(None, settings=settings or Settings(setup_done=True), **args)
        self.addCleanup(dlg.force_close)
        return dlg

    def test_import_range_is_not_capped_at_the_decks_current_size(self):
        from jiten_suite.client import DOWNLOAD_TYPE_TOP_DECK_FREQ, DOWNLOAD_TYPE_TOP_GLOBAL_FREQ, MediaDeck
        from jiten_suite.settings import DEFAULT_MAX_DECK_RANGE, MAX_GLOBAL_FREQ

        payloads, prefs = [], []
        dlg = self._importer_dialog(on_import=lambda _did, p, *_a, **_kw: payloads.append(p), on_save_prefs=prefs.append)

        def do_import():
            dlg._busy_import = False
            dlg._import_clicked()
            return payloads[-1]["maxFrequency"], prefs[-1].max_frequency

        small = MediaDeck(1, 1, "Small", unique_word_count=300)
        big = MediaDeck(2, 1, "Big", unique_word_count=12_000)
        dlg._select_root_deck(small)
        self.assertEqual(dlg.max_freq_spin.value(), 300)  # the box still shows the deck's size
        self.assertEqual(do_import(), (DEFAULT_MAX_DECK_RANGE, DEFAULT_MAX_DECK_RANGE))

        # Changing another option on a small deck doesn't shrink the range for the next one.
        dlg.exclude_kana_check.setChecked(True)
        dlg._select_root_deck(big)
        self.assertEqual(dlg.max_freq_spin.value(), DEFAULT_MAX_DECK_RANGE)
        self.assertEqual(do_import()[0], DEFAULT_MAX_DECK_RANGE)

        # Reaching the end of a big deck also leaves room for new words.
        dlg.max_freq_spin.setValue(12_000)
        self.assertEqual(do_import()[0], MAX_GLOBAL_FREQ)

        # A smaller range is the user's choice and is kept as typed.
        dlg._select_root_deck(small)
        dlg.max_freq_spin.setValue(100)
        self.assertEqual(do_import(), (100, 100))

        # A global frequency limit doesn't carry over to a deck range.
        combo = dlg.manual_type_combo
        combo.setCurrentIndex(combo.findData(DOWNLOAD_TYPE_TOP_GLOBAL_FREQ))
        self.assertEqual(do_import()[0], 30_000)
        combo.setCurrentIndex(combo.findData(DOWNLOAD_TYPE_TOP_DECK_FREQ))
        self.assertEqual(do_import()[0], DEFAULT_MAX_DECK_RANGE)

    def test_importing_into_a_deck_with_cards_asks_first(self):
        from jiten_suite.client import MediaDeck
        from jiten_suite.importer import ui as importer_ui

        imports, destination = [], ["Jiten - Ongoing", 50]
        dlg = self._importer_dialog(
            Settings(api_key="ak_test", setup_done=True),
            on_import=lambda *_a, **_kw: imports.append(1),
            on_count_destination=lambda *_a, **_kw: tuple(destination),
        )
        dlg._select_root_deck(MediaDeck(0, 0, "Jiten - Ongoing", media_list_status=2))
        yes = importer_ui._enum(importer_ui.QMessageBox, "StandardButton", "Yes")
        no = importer_ui._enum(importer_ui.QMessageBox, "StandardButton", "No")
        with patch.object(importer_ui.QMessageBox, "question", return_value=no) as ask:
            dlg._import_clicked()
            self.assertEqual(imports, [])
            self.assertIn("already has 50 cards", ask.call_args.args[2])
            ask.return_value = yes
            dlg._import_clicked()
            self.assertEqual(imports, [1])

            # Nothing to ask about for a new or empty deck, or a custom note type (which skips duplicates).
            ask.reset_mock()
            dlg._busy_import = False
            destination[:] = ["", 0]
            dlg._import_clicked()
            dlg._busy_import = False
            destination[:] = ["Jiten - Ongoing", 50]
            dlg._selected_notetype_id, dlg._selected_field_map = 5, {"Front": "Expression"}
            dlg._import_clicked()
            ask.assert_not_called()
            self.assertEqual(len(imports), 3)

    def test_dragging_over_the_deck_list_keeps_the_clicked_deck(self):
        from aqt.qt import QPoint, Qt
        from jiten_suite.client import DeckPage, MediaDeck
        from jiten_suite.qt_helpers import qt_enum

        try:
            from PyQt6.QtTest import QTest
        except ImportError:
            from PyQt5.QtTest import QTest

        dlg = self._importer_dialog()
        decks = [MediaDeck(i, 1, f"Deck {i}") for i in range(1, 31)]
        dlg._populate_deck_list(DeckPage(decks=decks, total_items=30, page_size=50, offset=0))
        dlg.show()
        QApplication.processEvents()
        rows, view = dlg.deck_list, dlg.deck_list.viewport()
        left = qt_enum(Qt, "MouseButton", "LeftButton")

        def middle(row):
            return rows.visualItemRect(rows.item(row)).center()

        picked = []
        rows.currentRowChanged.connect(picked.append)
        QTest.mousePress(view, left, pos=middle(1))
        for row in (2, 3, 4):
            QTest.mouseMove(view, middle(row))
        QTest.mouseMove(view, QPoint(20, view.height() + 40))
        QApplication.processEvents()
        QTest.mouseRelease(view, left, pos=middle(4))
        self.assertEqual((picked, rows.verticalScrollBar().value()), ([1], 0))
        QTest.mouseClick(view, left, pos=middle(3))
        self.assertEqual(picked, [1, 3])

    def test_importing_a_linked_deck_again_makes_a_separate_deck(self):
        from aqt.qt import QDialog, QLabel, QPushButton
        from jiten_suite.client import MediaDeck
        from jiten_suite.imported_decks import ImportedDeckLink

        link = ImportedDeckLink(1, 42, "Yotsuba", download_payload={"format": 1})
        imports, updates = [], []
        dlg = self._importer_dialog(
            Settings(api_key="ak_test", setup_done=True),
            on_import=lambda *_a, **kw: imports.append(kw.get("separate_deck", False)),
            on_get_link=lambda deck_id: link if deck_id == 42 else None,
            on_open_update=lambda *_a: updates.append(1),
        )
        dlg._select_root_deck(MediaDeck(42, 1, "Yotsuba"))

        def click(button_text):
            def show(window):
                text = window.findChild(QLabel).text()
                self.assertIn("Updating adds new words to the existing deck with its saved options.", text)
                self.assertIn("Importing again creates a duplicate deck with the options you chose here.", text)
                next(b for b in window.findChildren(QPushButton) if b.text() == button_text).click()
                return 0

            with patch.object(QDialog, "exec", show, create=True), patch.object(QDialog, "exec_", show, create=True):
                dlg._import_clicked()
            dlg._busy_import = False

        click("Cancel")
        self.assertEqual((imports, updates), ([], []))
        click("Update existing deck")
        self.assertEqual((imports, updates), ([], [1]))
        click("Import duplicate deck")
        self.assertEqual((imports, updates), ([True], [1]))

        dlg._select_root_deck(MediaDeck(7, 1, "New title"))
        dlg._import_clicked()
        self.assertEqual(imports, [True, False])

    def test_forms_fill_their_width_and_leave_room_for_macos_controls(self):
        from aqt.qt import QFormLayout, QPushButton
        from jiten_suite.importer.ui import ImporterDialog
        from jiten_suite.qt_helpers import form_layout, native_shortcut, qt_enum
        from jiten_suite.settings import Settings

        self.assertEqual(
            form_layout().fieldGrowthPolicy(), qt_enum(QFormLayout, "FieldGrowthPolicy", "AllNonFixedFieldsGrow")
        )
        self.assertIn("Z", native_shortcut("Ctrl+Z"))

        settings = Settings(api_key="test-key")
        settings_dialog = SettingsDialog(
            parent=None, col=_DummyCol(), settings=settings, get_status=lambda: {}, on_save=lambda _s: None,
            on_test=lambda *a: None, on_sync=lambda _f: None,
        )
        self.addCleanup(settings_dialog.force_close)
        importer = ImporterDialog(
            None, settings,
            on_open_settings=lambda: None, on_fetch_decks=lambda *a: None,
            on_fetch_detail=lambda *a: None, on_count=lambda *a: None,
            on_get_cached_count=lambda *a: None, on_get_cached_detail=lambda *a: None,
            on_load_cover=lambda *a: None, on_import=lambda *a: None, on_save_prefs=lambda *a: None,
        )
        self.addCleanup(importer.force_close)
        checked = 0
        for dialog in (settings_dialog, importer):
            for form in dialog.findChildren(QFormLayout):
                host = form.parentWidget()
                if host is None or host.layout() is not form:
                    continue
                checked += 1
                has_button = any(b.parentWidget() is host for b in host.findChildren(QPushButton))
                nested = form is settings_dialog._account_form  # Its button is in a row that makes its own room.
                self.assertGreaterEqual(form.contentsMargins().bottom(), 8 if has_button and not nested else 4)
        self.assertEqual(checked, 5)

    def test_importer_covers_use_the_screens_full_resolution(self):
        from aqt.qt import QBuffer, QByteArray, QPixmap
        from jiten_suite.importer.ui import _scaled_pixmap

        source = QPixmap(380, 540)
        source.fill()
        data = QByteArray()
        buffer = QBuffer(data)
        source.save(buffer, "PNG")
        cover = _scaled_pixmap(bytes(data), 38, 54, 2.0)
        self.assertEqual((cover.width(), cover.height(), cover.devicePixelRatio()), (76, 108, 2.0))

    def test_all_dialogs_construct_and_close_cleanly(self):
        from jiten_suite.card_info.ranks_ui import FrequencyRanksDialog
        from jiten_suite.deck_tools.ui import ReorderFrequencyDialog, SuspendKnownDialog
        from jiten_suite.imported_decks import ImportedDeckLink
        from jiten_suite.importer.ui import ImporterDialog, _LinkDeckDialog
        from jiten_suite.importer.update_ui import DeckUpdateDialog, UpdateAllDecksDialog
        from jiten_suite.settings import DEFAULT_HIDDEN_RANK_MEDIA_TYPES, DeckToolsSettings, Settings
        from jiten_suite.settings_ui import SettingsDialog
        from jiten_suite.setup_ui import WelcomeDialog
        from jiten_suite.sync.preview import Preview
        from jiten_suite.sync.ui import PreviewDialog

        settings = Settings(api_key="test-key")
        link = ImportedDeckLink(anki_deck_id=1, anki_deck_name="Yotsuba&!", jiten_deck_id=42)
        dialogs = [
            WelcomeDialog(None, settings, lambda *a: None),
            SettingsDialog(
                parent=None, col=_DummyCol(), settings=settings,
                get_status=lambda: {}, on_save=lambda _s: None,
                on_test=lambda *a: None, on_sync=lambda _f: None,
                on_backup=lambda *a: None, on_open_suspend_known=lambda: None,
                on_open_reorder_freq=lambda: None, on_revert_last_suspend=lambda: "",
                on_unsuspend_all_jiten=lambda: "",
                get_suspend_status=lambda: ("2 cards suspended by Jiten Deck Tools.", True, True),
            ),
            PreviewDialog(None, Preview(cards_to_send=3, new_on_jiten=3), lambda *a: None),
            ImporterDialog(
                None, settings,
                on_open_settings=lambda: None, on_fetch_decks=lambda *a: None,
                on_fetch_detail=lambda *a: None, on_count=lambda *a: None,
                on_get_cached_count=lambda *a: None, on_get_cached_detail=lambda *a: None,
                on_load_cover=lambda *a: None, on_import=lambda *a: None,
                on_save_prefs=lambda *a: None,
            ),
            _LinkDeckDialog(None, "Yotsuba&!", [(1, "Yotsuba&!")], current_link_name=""),
            DeckUpdateDialog(
                None, link=link, jiten_title="Yotsuba&!", change_label="New words",
                has_update_badge=True, authenticated=True, download_prefs=settings.importer.download_prefs,
                default_remove_unstudied=True, on_check=lambda *a: None, on_apply=lambda *a: None,
                on_skip=lambda: None, on_unlink=lambda: (True, ""),
                on_set_ignore=lambda *a: None,
            ),
            UpdateAllDecksDialog(
                None, deck_count=2, default_remove_unstudied=True,
                on_check_all=lambda *a: None, on_apply_all=lambda *a: None,
                on_skip_all=lambda: None,
            ),
            FrequencyRanksDialog(
                None, show_overall=True, show_custom_lists=True,
                hidden_list_ids=[], hidden_media_types=list(DEFAULT_HIDDEN_RANK_MEDIA_TYPES),
                rank_order=[], loaded_lists=[], has_api_key=True,
            ),
            SuspendKnownDialog(
                None, decks=[(1, "Yotsuba&!")], defaults=DeckToolsSettings(),
                on_scan=lambda *a: None, on_apply=lambda *a: None,
                get_batches=lambda: [], on_revert=lambda *a: None,
                get_tagged_counts=lambda: (0, 0), on_unsuspend_all=lambda: None,
            ),
            ReorderFrequencyDialog(
                None, decks=[(1, "Yotsuba&!")], has_api_key=True,
                on_fetch_custom_lists=lambda *a: None, on_preview=lambda *a: None,
                on_apply=lambda *a: None,
            ),
        ]
        from jiten_suite import __version__
        self.assertIn(f"v{__version__}", dialogs[1].version_label.text())
        self.assertEqual(dialogs[1].changelog_button.text(), "Changelog")
        self.assertEqual(dialogs[1].changelog_button.toolTip(), "https://github.com/nerenar/Jiten-Suite/blob/main/CHANGELOG.md")
        for dlg in dialogs:
            if hasattr(dlg, "force_close"):
                dlg.force_close()
            else:
                dlg.close()

    def test_settings_multiselect_menus_stay_open_when_toggling_items(self):
        from aqt.qt import QMouseEvent, QPointF
        from jiten_suite.settings import Settings
        from jiten_suite.settings_ui import SettingsDialog, _enum

        dlg = SettingsDialog(
            parent=None,
            col=_DummyCol(),
            settings=Settings(api_key="test-key"),
            get_status=lambda: {},
            on_save=lambda _s: None,
            on_test=lambda *a: None,
            on_sync=lambda _f: None,
        )
        self.addCleanup(dlg.force_close)

        menu = dlg._ci_media_menu
        menu.show()
        self.addCleanup(menu.close)
        anime_act = dlg._ci_media_actions[1]
        rect = menu.actionGeometry(anime_act)
        center = rect.center()
        ev_type = _enum(QMouseEvent, "Type", "MouseButtonRelease")
        left_btn = _enum(ui_module.Qt, "MouseButton", "LeftButton")
        no_mod = _enum(ui_module.Qt, "KeyboardModifier", "NoModifier")
        ev = QMouseEvent(ev_type, QPointF(center), left_btn, left_btn, no_mod)
        menu.mouseReleaseEvent(ev)

        self.assertTrue(anime_act.isChecked())
        self.assertTrue(menu.isVisible())
        self.assertEqual(dlg.ci_media_btn.text(), "Anime")

    def test_welcome_connect_step_validates_tests_and_completes(self):
        from jiten_suite.settings import Settings

        completed: list[tuple] = []
        test_calls: list[tuple[str, str]] = []

        def fake_test(api_base: str, api_key: str, done):
            test_calls.append((api_base, api_key))
            if api_key == "ak_good":
                done(True, "Connected as alice.")
            else:
                done(False, "Invalid API key.")

        dlg = WelcomeDialog(
            None,
            Settings(),
            lambda *args: completed.append(args),
            on_test=fake_test,
        )
        self.addCleanup(dlg.force_close)
        self.assertEqual(dlg._pages.currentIndex(), 0)

        # Clicking "Connect Jiten account…" moves to Step 2 instead of closing.
        dlg.primary_button.click()
        self.assertEqual(dlg._pages.currentIndex(), 1)
        self.assertEqual(completed, [])

        # Empty key shows inline error without calling on_test.
        dlg.connect_button.click()
        self.assertEqual(test_calls, [])
        self.assertIn("API key", dlg.connect_status_label.text())

        # Invalid custom server URL is rejected before calling on_test.
        dlg.key_edit.setText("ak_good")
        dlg.custom_url_check.setChecked(True)
        dlg.url_edit.setText("http://example.com")
        dlg.connect_button.click()
        self.assertEqual(test_calls, [])
        self.assertIn("https", dlg.connect_status_label.text().lower())

        # Back returns to Step 1 and preserves inputs.
        dlg.back_button.click()
        self.assertEqual(dlg._pages.currentIndex(), 0)
        dlg.primary_button.click()
        self.assertEqual(dlg._pages.currentIndex(), 1)

        # Valid key on default server connects and switches footer to Open Settings / Done.
        dlg.custom_url_check.setChecked(False)
        dlg.key_edit.setText("ak_bad")
        dlg.connect_button.click()
        self.assertEqual(len(test_calls), 1)
        self.assertEqual(dlg.result_api_key, "")
        self.assertFalse(dlg.done_button.isVisible())

        dlg.key_edit.setText("ak_good")
        dlg.connect_button.click()
        self.assertEqual(test_calls[-1], ("", "ak_good"))
        self.assertEqual(dlg.result_api_key, "ak_good")
        self.assertEqual(dlg.result_api_base, "")
        self.assertIn("Connected as alice", dlg.connect_status_label.text())
        self.assertFalse(dlg.done_button.isHidden())
        self.assertFalse(dlg.connect_settings_button.isHidden())
        self.assertTrue(dlg.connect_button.isHidden())
        self.assertFalse(dlg.connect_hint_label.isHidden())

        # Clicking Done completes without opening Settings while keeping result_api_key.
        dlg.done_button.click()
        self.assertEqual(completed, [(True, True, True, True, True, False)])
        self.assertEqual(dlg.result_api_key, "ak_good")

    def test_importer_study_deck_order_and_global_dynamic_options(self):
        from jiten_suite.client import (
            DOWNLOAD_TYPE_FULL,
            DOWNLOAD_TYPE_TOP_DECK_FREQ,
            ORDER_CHRONOLOGICAL,
            ORDER_DECK_FREQ,
            ORDER_IMPORT_ORDER,
            STUDY_DECK_TYPE_GLOBAL_DYNAMIC,
            STUDY_DECK_TYPE_SMART,
            STUDY_DECK_TYPE_STATIC_LIST,
            MediaDeck,
        )
        from jiten_suite.importer.ui import ImporterDialog
        from jiten_suite.settings import Settings

        dlg = ImporterDialog(
            None,
            settings=Settings(api_key="ak_test", setup_done=True),
            on_open_settings=lambda: None,
            on_fetch_decks=lambda _q, _d: None,
            on_fetch_detail=lambda _did, _d: None,
            on_count=lambda *_a, **_k: None,
            on_get_cached_count=lambda *_a, **_k: None,
            on_get_cached_detail=lambda _did: None,
            on_load_cover=lambda _u, _cb: None,
            on_import=lambda *_a, **_k: None,
            on_save_prefs=lambda _o: None,
            on_get_study_link=lambda sid: object() if sid == 10 else None,
        )
        self.addCleanup(dlg.force_close)

        # Global frequency study deck hides strategy/order group and keeps exclusions visible.
        global_deck = MediaDeck(
            deck_id=10,
            media_type=0,
            original_title="Global 1k-5k",
            study_deck_id=10,
            study_deck_type=STUDY_DECK_TYPE_GLOBAL_DYNAMIC,
            unique_word_count=4000,
        )
        self.assertTrue(dlg._is_deck_in_anki(global_deck, set()))
        self.assertFalse(
            dlg._is_deck_in_anki(
                MediaDeck(deck_id=99, media_type=0, original_title="Other", study_deck_id=99, study_deck_type=STUDY_DECK_TYPE_STATIC_LIST),
                set(),
            )
        )
        dlg._select_root_deck(global_deck)
        self.assertTrue(dlg._strat_group.isHidden())
        self.assertFalse(dlg.exclude_kana_check.isHidden())

        # Smart deck shows strategy/order, defaults to Full deck + Smart order (4), omits Chronological.
        smart_deck = MediaDeck(
            deck_id=11,
            media_type=0,
            original_title="Smart Deck",
            study_deck_id=11,
            study_deck_type=STUDY_DECK_TYPE_SMART,
            unique_word_count=500,
        )
        dlg._select_root_deck(smart_deck)
        self.assertFalse(dlg._strat_group.isHidden())
        self.assertEqual(dlg.manual_type_combo.currentData(), DOWNLOAD_TYPE_FULL)
        self.assertEqual(dlg.order_combo.currentData(), ORDER_IMPORT_ORDER)
        self.assertEqual(dlg.order_combo.currentText(), "Smart order")
        self.assertEqual(dlg.order_combo.findData(ORDER_CHRONOLOGICAL), -1)

        # Static word list defaults to Full deck + Import order.
        word_list = MediaDeck(
            deck_id=12,
            media_type=0,
            original_title="My Word List",
            study_deck_id=12,
            study_deck_type=STUDY_DECK_TYPE_STATIC_LIST,
            unique_word_count=200,
        )
        dlg._select_root_deck(word_list)
        self.assertEqual(dlg.manual_type_combo.currentData(), DOWNLOAD_TYPE_FULL)
        self.assertEqual(dlg.order_combo.currentData(), ORDER_IMPORT_ORDER)
        self.assertEqual(dlg.order_combo.currentText(), "Import order")

        # Switching back to a normal media deck restores Top deck frequency, Deck frequency, and Chronological.
        media_deck = MediaDeck(deck_id=50, media_type=1, original_title="Yotsuba", unique_word_count=1000)
        dlg._select_root_deck(media_deck)
        self.assertEqual(dlg.manual_type_combo.currentData(), DOWNLOAD_TYPE_TOP_DECK_FREQ)
        self.assertEqual(dlg.order_combo.currentData(), ORDER_DECK_FREQ)
        self.assertGreaterEqual(dlg.order_combo.findData(ORDER_CHRONOLOGICAL), 0)

    def test_settings_action_buttons_do_not_silently_save_and_welcome_back_clears_key(self):
        saved_calls = []
        refreshed = []
        dlg = SettingsDialog(
            parent=None,
            col=_DummyCol(),
            settings=Settings(api_key="ak_test", setup_done=True),
            on_save=lambda s: saved_calls.append(s),
            on_sync=lambda _f: None,
            on_test=lambda _u, _k, _d: None,
            get_status=lambda: {},
            on_refresh_coverage=lambda: refreshed.append(True),
        )
        self.addCleanup(dlg.force_close)
        # Toggle an unrelated setting without saving, then click Refresh now and decline the save prompt.
        dlg.imp_auto_update_check.setChecked(True)
        with patch.object(settings_ui_module.QMessageBox, "question", return_value=0) as ask:
            dlg._refresh_coverage_clicked()
        ask.assert_called_once()
        self.assertEqual(saved_calls, [])
        self.assertEqual(refreshed, [])

        # WelcomeDialog: Connect -> Back -> Continue without an account must NOT keep result_api_key.
        completed = []
        wd = WelcomeDialog(
            None,
            Settings(),
            lambda *a: completed.append(a),
            on_test=lambda _u, _k, done: done(True, "Connected as alice"),
        )
        self.addCleanup(wd.force_close)
        wd._show_connect_step()
        wd.key_edit.setText("ak_secret")
        wd._on_connect_clicked()
        self.assertEqual(wd.result_api_key, "ak_secret")
        wd._show_modules_step()
        wd.secondary_button.click()
        self.assertEqual(wd.result_api_key, "")
        self.assertEqual(len(completed), 1)

    def test_no_part_of_a_window_opens_as_its_own_window(self) -> None:
        """On macOS this left Deck Importer behind Anki's main window."""
        from jiten_suite.card_info.ranks_ui import FrequencyRanksDialog
        from jiten_suite.importer.field_map_ui import FieldMappingDialog
        from aqt.qt import QDialog, QEvent, QObject, QWidget
        from jiten_suite.client import DeckPage, MediaDeck
        from jiten_suite.deck_tools.ui import ReorderFrequencyDialog, SuspendKnownDialog
        from jiten_suite.imported_decks import ImportedDeckLink
        from jiten_suite.importer.ui import ImporterDialog, _LinkDeckDialog
        from jiten_suite.importer.update_ui import DeckUpdateDialog, UpdateAllDecksDialog
        from jiten_suite.settings import DeckToolsSettings, DownloadPreferences

        strays: list[str] = []

        class Watcher(QObject):
            def eventFilter(self, obj, event):  # noqa: N802
                if event.type() == QEvent.Type.Show and isinstance(obj, QWidget) and obj.isWindow():
                    if not isinstance(obj, QDialog):
                        strays.append(f"{type(obj).__name__} {obj.property('text') or ''}")
                return False

        def nothing(*_args, **_kwargs):
            return None

        note_types = [(1, "My cards", ["Word", "Reading"])]
        decks = [(1, "Mining"), (2, "Mining::Anime")]
        link = ImportedDeckLink(
            anki_deck_id=10, jiten_deck_id=42, anki_deck_name="Yotsuba", download_payload={"format": 1, "downloadType": 1}
        )
        watcher = Watcher()
        self._app.installEventFilter(watcher)
        self.addCleanup(self._app.removeEventFilter, watcher)
        importer = ImporterDialog(
            None, settings=Settings(api_key="x", setup_done=True), on_open_settings=nothing, on_fetch_decks=nothing,
            on_fetch_detail=nothing, on_count=nothing, on_get_cached_count=nothing, on_get_cached_detail=nothing,
            on_load_cover=nothing, on_import=nothing, on_save_prefs=nothing, on_list_anki_decks=lambda _id: (decks, None, True),
            on_link_deck=nothing, on_get_linked_ids=lambda: {42}, on_list_notetypes=lambda: note_types,
        )
        importer._populate_deck_list(
            DeckPage(decks=[MediaDeck(deck_id=42, media_type=1, original_title="Yotsuba")], total_items=1)
        )
        windows = [
            importer,
            DeckUpdateDialog(
                None, link=link, jiten_title="Yotsuba", change_label="+1 subdeck", has_update_badge=True,
                authenticated=True, download_prefs=DownloadPreferences(), default_remove_unstudied=False,
                on_check=nothing, on_apply=nothing, on_skip=nothing, on_unlink=lambda: (True, ""), on_set_ignore=nothing,
                notetypes=note_types, on_set_notetype=lambda *_a: True,
            ),
            DeckUpdateDialog(
                None, link=ImportedDeckLink(anki_deck_id=11, jiten_deck_id=43, anki_deck_name="Linked by hand"),
                jiten_title="Yotsuba", change_label="", has_update_badge=False, authenticated=True,
                download_prefs=DownloadPreferences(), default_remove_unstudied=False, on_check=nothing, on_apply=nothing,
                on_skip=nothing, on_unlink=lambda: (True, ""), on_set_ignore=nothing,
            ),
            SuspendKnownDialog(
                None, decks=decks, defaults=DeckToolsSettings(), on_scan=nothing, on_apply=nothing,
                get_batches=lambda: [], on_revert=nothing,
            ),
            ReorderFrequencyDialog(None, decks=decks, on_preview=nothing, on_apply=nothing),
            FrequencyRanksDialog(
                None, show_overall=True, show_custom_lists=True, hidden_list_ids=[], hidden_media_types=[],
                rank_order=[], has_api_key=True, on_fetch_lists=nothing,
            ),
            _LinkDeckDialog(None, "Yotsuba", decks, current_link_name="Mining", allow_unlink=True),
            FieldMappingDialog(None, notetype_name="My cards", anki_fields=["Word", "Reading"], initial_map=None),
            UpdateAllDecksDialog(
                None, deck_count=2, default_remove_unstudied=True, on_check_all=nothing, on_apply_all=nothing,
                on_skip_all=nothing,
            ),
            WelcomeDialog(None, Settings(), nothing, on_test=nothing),
            PreviewDialog(None, Preview(cards_to_send=3, jiten_cards=5, anki_schedule=2), nothing),
            SettingsDialog(
                parent=None, col=_DummyCol(), settings=Settings(api_key="x"), on_save=nothing, on_sync=nothing,
                on_test=nothing, get_status=lambda: {}, on_backup=nothing, on_open_backups=nothing,
                on_refresh_coverage=nothing, get_coverage_status=lambda: "Updated just now", on_clear_covers=lambda: "",
                on_clear_history=lambda: "", on_open_importer=nothing, on_fetch_frequency_lists=nothing,
                on_open_suspend_known=nothing, on_open_reorder_freq=nothing, on_revert_last_suspend=lambda: "",
                on_unsuspend_all_jiten=lambda: "", get_suspend_status=lambda: ("2 cards suspended.", True, True),
                on_preview=nothing,
            ),
        ]
        for window in windows:
            self.addCleanup(window.close)
            window.show()
        QApplication.processEvents()
        self.assertEqual(strays, [])
        self.assertTrue(importer.link_btn.isVisibleTo(importer))
        self.assertTrue(importer.add_sync_check.isVisibleTo(importer.add_sync_check.parentWidget()))
        self.assertTrue(windows[3].subdecks_check.isVisible())

    def test_long_deck_names_leave_room_for_labels(self) -> None:
        from aqt.qt import QLabel
        from jiten_suite.deck_tools.ui import ReorderFrequencyDialog, SuspendKnownDialog
        from jiten_suite.settings import DeckToolsSettings

        decks = [(1, "A deck with a very long name " * 6)]
        windows = [
            SuspendKnownDialog(
                None, decks=decks, defaults=DeckToolsSettings(), on_scan=lambda *_a: None, on_apply=lambda *_a: None,
                get_batches=lambda: [], on_revert=lambda *_a: None,
            ),
            ReorderFrequencyDialog(None, decks=decks, on_preview=lambda *_a: None, on_apply=lambda *_a: None),
        ]
        for window in windows:
            self.addCleanup(window.close)
            window.show()
            QApplication.processEvents()
            label = next(item for item in window.findChildren(QLabel) if item.text() == "Deck")
            self.assertGreaterEqual(label.width(), label.sizeHint().width())
            self.assertLessEqual(window.width(), 600)

    def test_setup_window_fits_without_scrolling(self) -> None:
        from aqt.qt import QEvent, QProxyStyle, QRect, QScrollArea, QStyle

        class RoomyStyle(QProxyStyle):  # macOS uses margins about this wide.
            def pixelMetric(self, metric, option=None, widget=None):  # noqa: N802
                names = ("PM_LayoutLeftMargin", "PM_LayoutTopMargin", "PM_LayoutRightMargin", "PM_LayoutBottomMargin")
                if metric in [getattr(QStyle.PixelMetric, name) for name in names]:
                    return 20
                return super().pixelMetric(metric, option, widget)

        def delete_closed_windows() -> None:
            """Changing the style can crash Qt while closed windows are still waiting to be deleted."""
            QApplication.sendPostedEvents(None, getattr(QEvent, "Type", QEvent).DeferredDelete)

        # Qt5's offscreen screen is only 800x600, where this window does need to scroll.
        screen = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 1920, 1080))
        screen_patch = patch.object(QApplication, "primaryScreen", lambda: screen)
        screen_patch.start()
        self.addCleanup(screen_patch.stop)

        old_style = self._app.style().objectName()
        delete_closed_windows()
        self._app.setStyle(RoomyStyle("Fusion"))
        self.addCleanup(self._app.setStyle, old_style or "Fusion")
        self.addCleanup(delete_closed_windows)  # Runs after the window below closes.

        def check(step: str) -> None:
            QApplication.processEvents()
            for area in dlg.findChildren(QScrollArea):
                if area.isVisible():
                    self.assertEqual(area.verticalScrollBar().maximum(), 0, step)

        def reject(_base, _key, done) -> None:
            done(False, "Jiten rejected the API key. Check it in Settings.")

        dlg = WelcomeDialog(None, Settings(), lambda *_a: None, on_test=reject)
        self.addCleanup(dlg.force_close)
        dlg.show()
        check("features")
        dlg.primary_button.click()
        check("connect")
        dlg.custom_url_check.setChecked(True)
        dlg.key_edit.setText("wrong")
        dlg.connect_button.click()
        self.assertTrue(dlg.connect_status_label.isVisible())
        check("rejected key")

    def test_wrapped_labels_keep_height_for_width(self) -> None:
        """Qt5 cuts off the last lines of wrapped text without it."""
        from jiten_suite.importer.update_ui import _wrap
        from jiten_suite.qt_helpers import wrap_label

        for label in (wrap_label("text"), _wrap("text"), _wrap("text", can_grow=True)):
            self.assertTrue(label.sizePolicy().hasHeightForWidth())

    def test_long_lists_scroll_instead_of_filling_the_screen(self) -> None:
        from aqt.qt import QComboBox
        from jiten_suite.qt_helpers import fit_combo

        combo = fit_combo(QComboBox())
        self.addCleanup(combo.deleteLater)
        combo.addItems([f"Field {i}" for i in range(60)])
        combo.show()
        combo.showPopup()
        view = combo.view()
        self.assertGreater(view.verticalScrollBar().maximum(), 0)
        self.assertLess(view.window().height(), view.sizeHintForRow(0) * 15)
        combo.hidePopup()

    def test_deck_update_windows_never_cut_off_wrapped_text(self) -> None:
        from aqt.qt import QDialog, QLabel
        from jiten_suite.client import JitenError
        from jiten_suite.imported_decks import ImportedDeckLink
        from jiten_suite.importer.update_ui import DeckUpdateDialog
        from jiten_suite.settings import DownloadPreferences

        name = "A deck with a long name::and an even longer subdeck name that needs a few lines"
        link = ImportedDeckLink(
            anki_deck_id=10, jiten_deck_id=42, anki_deck_name=name, download_payload={"format": 1, "downloadType": 1}
        )
        cut: list[str] = []

        def check(window: QDialog) -> int:
            window.show()
            QApplication.processEvents()
            for label in window.findChildren(QLabel):
                if label.isVisible() and label.wordWrap() and label.heightForWidth(label.width()) > label.height():
                    cut.append(label.text())
            return 0

        old_font = self._app.font()
        self.addCleanup(self._app.setFont, old_font)
        for points in (old_font.pointSizeF(), 12, 18):
            font = self._app.font()
            font.setPointSizeF(points)
            self._app.setFont(font)
            for repeats in (1, 3, 6):
                error = JitenError("network", "Couldn't reach Jiten: " + "a long reason why this did not work " * repeats)
                with self.subTest(points=points, repeats=repeats):
                    cut.clear()
                    dlg = DeckUpdateDialog(
                        None, link=link, jiten_title=name, change_label="+1 subdeck", has_update_badge=True,
                        authenticated=True, download_prefs=DownloadPreferences(), default_remove_unstudied=False,
                        on_check=lambda _payload, done, error=error: done(None, error), on_apply=lambda *_a: None,
                        on_skip=lambda: None, on_unlink=lambda: (True, ""), on_set_ignore=lambda _v: None,
                    )
                    self.addCleanup(dlg.close)
                    check(dlg)
                    with patch.object(QDialog, "exec", check):
                        dlg._on_unlink_clicked()
                    self.assertEqual(cut, [])

    def test_unlink_prompt_says_what_changes(self):
        from aqt.qt import QDialog, QLabel

        from jiten_suite.imported_decks import ImportedDeckLink
        from jiten_suite.importer.update_ui import confirm_unlink

        link = ImportedDeckLink(anki_deck_id=10, jiten_deck_id=42, anki_deck_name="Mining")
        shown = []

        def ask(window) -> int:
            shown.append(window.findChild(QLabel).text())
            return 0

        with patch.object(QDialog, "exec", ask):
            for coverage, updates, sync in ((True, True, True), (True, True, False), (False, True, True), (False, False, False)):
                self.assertFalse(confirm_unlink(
                    None, link, coverage_enabled=coverage, updates_enabled=updates, in_sync=sync))
        question = 'Unlink "Mining" from Jiten?'
        self.assertEqual(shown, [
            f"{question}\n\nIt will be removed from Jiten Coverage and deck update checks. It will stay in Jiten Sync.",
            f"{question}\n\nIt will be removed from Jiten Coverage and deck update checks.",
            f"{question}\n\nDeck update checks will stop for this deck. It will stay in Jiten Sync.",
            f"{question}",
        ])

    def test_deck_update_dialog_remove_toggle_does_not_mutate_global_pref(self):
        from jiten_suite.imported_decks import ImportedDeckLink
        from jiten_suite.importer.update_ui import DeckUpdateDialog
        from jiten_suite.importer.updater import DeckUpdatePlan, IncomingNote, RemovableNote
        from jiten_suite.settings import DownloadPreferences

        link = ImportedDeckLink(
            anki_deck_id=10,
            jiten_deck_id=42,
            anki_deck_name="Yotsuba",
            download_payload={"format": 1, "downloadType": 1},
        )
        plan = DeckUpdatePlan(
            anki_deck_id=10,
            anki_deck_name="Yotsuba",
            jiten_deck_id=42,
            jiten_title="Yotsuba",
            to_add=[
                IncomingNote(
                    model_name="Lapis",
                    field_names=["Expression", "ExpressionReading"],
                    fields={"Expression": "牛乳", "ExpressionReading": "ぎゅうにゅう"},
                    tags=[],
                    word="牛乳",
                    reading="ぎゅうにゅう",
                    id_key="id:1:0",
                )
            ],
            to_remove=[RemovableNote(note_id=5, word="犬", reading="いぬ", id_key="id:2:0")],
            already_present=2,
            skipped_deleted=1,
            protected_removed=0,
        )
        dlg = DeckUpdateDialog(
            None,
            link=link,
            jiten_title="Yotsuba",
            change_label="+1 subdeck",
            has_update_badge=True,
            authenticated=True,
            download_prefs=DownloadPreferences(),
            default_remove_unstudied=False,
            on_check=lambda _payload, done: done(plan, None),
            on_apply=lambda *_a: None,
            on_skip=lambda: None,
            on_unlink=lambda: (True, ""),
            on_set_ignore=lambda _v: None,
        )
        self.addCleanup(dlg.close)
        QApplication.processEvents()
        self.assertFalse(dlg.remove_check.isHidden())
        self.assertIn("untouched new note", dlg.remove_check.text())
        self.assertIn("Skipped 1 previously deleted note", dlg.status_label.text())
        dlg.remove_check.setChecked(True)
        self.assertTrue(dlg.remove_check.isChecked())
        dlg.remove_check.setChecked(False)
        self.assertFalse(dlg.remove_check.isChecked())
        dlg.reject()

        # Failed on_set_notetype (returns False) reverts selection and does not show "saved".
        dlg_fail = DeckUpdateDialog(
            None,
            link=link,
            jiten_title="Yotsuba",
            change_label="",
            has_update_badge=False,
            authenticated=True,
            download_prefs=DownloadPreferences(),
            default_remove_unstudied=False,
            on_check=lambda _payload, done: done(plan, None),
            on_apply=lambda *_a: None,
            on_skip=lambda: None,
            on_unlink=lambda: (True, ""),
            on_set_ignore=lambda _v: None,
            notetypes=[(50, "Custom JP", ["Word", "Def"])],
            on_set_notetype=lambda _mid, _fmap: False,
        )
        self.addCleanup(dlg_fail.close)
        QApplication.processEvents()
        dlg_fail._commit_notetype(50, {"Word": "Expression"})
        self.assertIsNone(dlg_fail._selected_notetype_id)
        self.assertEqual(dlg_fail._selected_field_map, {})
        self.assertNotIn("saved", dlg_fail.notetype_hint.text())

    def test_settings_enable_deck_updates_toggle_controls_sub_options(self):
        dlg = SettingsDialog(
            parent=None,
            col=_DummyCol(),
            settings=Settings(api_key="ak_test", setup_done=True),
            on_save=lambda _s: None,
            on_sync=lambda _f: None,
            on_test=lambda _u, _k, _d: None,
            get_status=lambda: {},
        )
        self.addCleanup(dlg.force_close)
        self.assertTrue(dlg.imp_updates_enabled_check.isChecked())
        self.assertFalse(dlg._imp_update_opts.isHidden())
        dlg.imp_updates_enabled_check.setChecked(False)
        self.assertTrue(dlg._imp_update_opts.isHidden())
        collected = dlg._collect()
        self.assertFalse(collected.importer.enable_deck_updates)

        dlg.backup_keep_spin.setValue(1)
        self.assertEqual(dlg._backup_unit_label.text(), "backup")
        dlg.backup_keep_spin.setValue(3)
        self.assertEqual(dlg._backup_unit_label.text(), "backups")

    def test_multi_deck_update_dialog_distinguishes_failed_checks(self):
        from jiten_suite.imported_decks import ImportedDeckLink
        from jiten_suite.importer.update_ui import UpdateAllDecksDialog
        from jiten_suite.importer.updater import DeckUpdatePlan

        link1 = ImportedDeckLink(anki_deck_id=10, jiten_deck_id=1, anki_deck_name="Deck A", download_payload={"deckId": 1})
        link2 = ImportedDeckLink(anki_deck_id=20, jiten_deck_id=2, anki_deck_name="Deck B", download_payload={"deckId": 2})
        empty_plan = DeckUpdatePlan(
            anki_deck_id=10,
            anki_deck_name="Deck A",
            jiten_deck_id=1,
            incoming_total=1,
            deck_total_notes=1,
            to_add=[],
            to_remove=[],
            already_present=1,
            skipped_deleted=0,
            protected_removed=0,
        )

        cases = [
            ([(link1, empty_plan, None), (link2, empty_plan, None)], "All decks are up to date."),
            ([(link1, empty_plan, None), (link2, None, "boom")], "No updates found. 1 deck couldn't be checked."),
            ([(link1, None, "a"), (link2, None, "b")], "Couldn't check any decks for updates."),
        ]
        for results, expected in cases:
            dlg = UpdateAllDecksDialog(
                None,
                deck_count=2,
                default_remove_unstudied=False,
                on_check_all=lambda _progress, done, res=results: done(res),
                on_apply_all=lambda *_a: None,
                on_skip_all=lambda: None,
            )
            self.addCleanup(dlg.close)
            QApplication.processEvents()
            self.assertEqual(dlg.status_label.text(), expected)

    def test_multi_deck_update_dialog_shows_rate_limit_status(self):
        from jiten_suite.imported_decks import ImportedDeckLink
        from jiten_suite.importer.update_ui import UpdateAllDecksDialog, format_rate_limit_error
        from jiten_suite.importer.updater import DeckUpdatePlan, IncomingNote

        link1 = ImportedDeckLink(anki_deck_id=10, jiten_deck_id=1, anki_deck_name="Deck A", download_payload={"deckId": 1})
        link2 = ImportedDeckLink(anki_deck_id=20, jiten_deck_id=2, anki_deck_name="Deck B", download_payload={"deckId": 2})
        link3 = ImportedDeckLink(anki_deck_id=30, jiten_deck_id=3, anki_deck_name="Deck C", download_payload={"deckId": 3})
        note = IncomingNote(
            model_name="Lapis",
            field_names=["Expression"],
            fields={"Expression": "猫"},
            tags=[],
            word="猫",
            reading="ねこ",
            id_key="id:1:0",
        )
        actionable_plan = DeckUpdatePlan(
            anki_deck_id=10,
            anki_deck_name="Deck A",
            jiten_deck_id=1,
            to_add=[note],
        )
        empty_plan = DeckUpdatePlan(
            anki_deck_id=10,
            anki_deck_name="Deck A",
            jiten_deck_id=1,
            incoming_total=1,
            deck_total_notes=1,
        )
        rl_min = format_rate_limit_error("run Update all again in ~1 min")
        rl_daily = format_rate_limit_error("Daily deck limit reached.")

        # Actionable deck + 2 waiting for rate limit: first deck stays selectable and status mentions the waiting ones.
        dlg = UpdateAllDecksDialog(
            None,
            deck_count=3,
            default_remove_unstudied=False,
            on_check_all=lambda _p, done: done([(link1, actionable_plan, None), (link2, None, rl_min), (link3, None, rl_min)]),
            on_apply_all=lambda *_a: None,
            on_skip_all=lambda: None,
        )
        self.addCleanup(dlg.close)
        QApplication.processEvents()
        self.assertTrue(dlg.apply_btn.isEnabled())
        self.assertEqual(dlg.list_widget.item(1).text(), "Deck B  (not checked: Jiten rate limit)")
        self.assertEqual(dlg.list_widget.item(2).text(), "Deck C  (not checked: Jiten rate limit)")
        self.assertIn("1 deck selected: 1 new note to add", dlg.status_label.text())
        self.assertIn("2 not checked due to Jiten's rate limit (run Update all again in ~1 min)", dlg.status_label.text())

        # All decks paused on per-minute rate limit vs daily quota message.
        dlg_all = UpdateAllDecksDialog(
            None,
            deck_count=2,
            default_remove_unstudied=False,
            on_check_all=lambda _p, done: done([(link1, None, rl_min), (link2, None, rl_min)]),
            on_apply_all=lambda *_a: None,
            on_skip_all=lambda: None,
        )
        self.addCleanup(dlg_all.close)
        QApplication.processEvents()
        self.assertFalse(dlg_all.apply_btn.isEnabled())
        self.assertEqual(dlg_all.status_label.text(), "Paused at Jiten's rate limit (run Update all again in ~1 min).")

        dlg_daily = UpdateAllDecksDialog(
            None,
            deck_count=2,
            default_remove_unstudied=False,
            on_check_all=lambda _p, done: done([(link1, None, rl_daily), (link2, None, rl_daily)]),
            on_apply_all=lambda *_a: None,
            on_skip_all=lambda: None,
        )
        self.addCleanup(dlg_daily.close)
        QApplication.processEvents()
        self.assertEqual(dlg_daily.status_label.text(), "Daily deck limit reached.")

        # Up-to-date deck + 1 rate-limited deck.
        dlg_uptodate = UpdateAllDecksDialog(
            None,
            deck_count=2,
            default_remove_unstudied=False,
            on_check_all=lambda _p, done: done([(link1, empty_plan, None), (link2, None, rl_min)]),
            on_apply_all=lambda *_a: None,
            on_skip_all=lambda: None,
        )
        self.addCleanup(dlg_uptodate.close)
        QApplication.processEvents()
        self.assertEqual(
            dlg_uptodate.status_label.text(),
            "No updates found in checked decks. 1 deck not checked due to Jiten's rate limit (run Update all again in ~1 min).",
        )

    def test_gear_menu_link_to_jiten_and_importer_focus_for_link(self):
        import tempfile
        from types import SimpleNamespace

        from aqt.qt import QMenu

        from jiten_suite.client import DeckPage, MediaDeck
        from jiten_suite.deck_tools.controller import DeckToolsController
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore
        from jiten_suite.importer.ui import ImporterDialog
        from jiten_suite.settings import ImporterSettings, Settings
        from jiten_suite.sync.snapshot import SnapshotStore

        with tempfile.TemporaryDirectory() as tmp:
            store = SnapshotStore(os.path.join(tmp, "snap.sqlite"))
            imp_store = ImportedDeckStore(os.path.join(tmp, "imported.json"))
            imp_store.record(
                "User 1",
                ImportedDeckLink(anki_deck_id=10, anki_deck_name="Linked Deck", jiten_deck_id=42),
            )
            fake_mw = SimpleNamespace(
                col=SimpleNamespace(
                    decks=SimpleNamespace(get=lambda did, default=False: {"id": did, "name": "D", "dyn": 0})
                )
            )

            settings = Settings(api_key="ak_test", setup_done=True)
            linked_calls: list[int] = []
            unlinked_calls: list[int] = []
            dt = DeckToolsController(
                mw=fake_mw,
                store=store,
                get_settings=lambda: settings,
                save_settings=lambda _s: None,
                get_profile_name=lambda: "User 1",
                get_profile_gen=lambda: 1,
                anki_closing=lambda: False,
                open_settings=lambda: None,
                notify=lambda *_a: None,
                run_background=lambda *_a: None,
                imported_store=imp_store,
                on_update_linked_deck=lambda _did: None,
                on_link_anki_deck=lambda did: linked_calls.append(did),
                on_unlink_anki_deck=lambda did: unlinked_calls.append(did),
            )

            # Unlinked deck -> shows Link to Jiten…
            m_unlinked = QMenu()
            dt.on_deck_options_menu(m_unlinked, 20)
            unlinked_labels = [a.text() for a in m_unlinked.actions()]
            self.assertIn("Link to Jiten…", unlinked_labels)
            self.assertFalse(any("Update from Jiten" in a or "Unlink" in a for a in unlinked_labels))
            next(a for a in m_unlinked.actions() if a.text() == "Link to Jiten…").trigger()
            self.assertEqual(linked_calls, [20])

            # Linked deck -> shows Update from Jiten…, not Link to Jiten…
            m_linked = QMenu()
            dt.on_deck_options_menu(m_linked, 10)
            linked_labels = [a.text() for a in m_linked.actions()]
            self.assertNotIn("Link to Jiten…", linked_labels)
            self.assertTrue(any("Update from Jiten" in a for a in linked_labels))
            next(a for a in m_linked.actions() if a.text() == "Unlink from Jiten…").trigger()
            self.assertEqual(unlinked_calls, [10])

            # With linked deck updates off, it can still be unlinked.
            settings = Settings(api_key="ak_test", setup_done=True, importer=ImporterSettings(enable_deck_updates=False))
            m_no_updates = QMenu()
            dt.on_deck_options_menu(m_no_updates, 10)
            labels = [a.text() for a in m_no_updates.actions()]
            self.assertIn("Unlink from Jiten…", labels)
            self.assertFalse(any("Update from Jiten" in a for a in labels))

            # Importer disabled -> shows neither
            settings = Settings(api_key="ak_test", setup_done=True, importer=ImporterSettings(enabled=False))
            m_off = QMenu()
            dt.on_deck_options_menu(m_off, 20)
            dt.on_deck_options_menu(m_off, 10)
            self.assertFalse(any("Link to" in a.text() or "Unlink" in a.text() for a in m_off.actions()))

            # ImporterDialog initial_search + focus_for_link from non-catalog tab
            queries: list[str] = []
            deck = MediaDeck(deck_id=10, media_type=9, original_title="よつばと！", english_title="Yotsuba&!", unique_word_count=500)
            page = DeckPage(decks=[deck], total_items=1, page_size=10, offset=0)

            def fetch_decks(query, done):
                queries.append(query.get("title_filter", ""))
                done(page, None)

            link_calls: list[tuple[int, int, str, int | None]] = []
            notices: list[str] = []
            dlg = ImporterDialog(
                None,
                Settings(api_key="test-key"),
                on_open_settings=lambda: None,
                on_fetch_decks=fetch_decks,
                on_fetch_detail=lambda *_a: None,
                on_count=lambda *_a: None,
                on_get_cached_count=lambda *_a: None,
                on_get_cached_detail=lambda *_a: None,
                on_load_cover=lambda *_a: None,
                on_import=lambda *_a: None,
                on_save_prefs=lambda *_a: None,
                on_link_deck=lambda jid, aid, aname, pjid: (link_calls.append((jid, aid, aname, pjid)) or True, f"Linked to {aname}."),
                on_notify=lambda msg, _ms: notices.append(msg),
                on_get_sync_state=lambda did: "available" if did == 30 else "synced",
                on_add_to_sync=lambda did, _parent: f"Added {did} to Jiten Sync.",
                initial_search="Yotsuba&!",
                preferred_link_deck_id=20,
                preferred_link_deck_name="Yotsuba&!",
            )
            self.addCleanup(dlg.close)
            self.assertEqual(dlg.windowTitle(), "Link Anki deck to Jiten")
            self.assertFalse(dlg._link_banner.isHidden())
            self.assertIn("Yotsuba&!", dlg._link_banner_label.text())
            self.assertTrue(dlg.import_btn.isHidden())
            self.assertTrue(dlg._strat_group.isHidden())
            self.assertTrue(dlg._opt_group.isHidden())
            self.assertTrue(dlg._dest_group.isHidden())
            self.assertTrue(dlg.count_label.isHidden())
            self.assertEqual(dlg.link_btn.text(), "Link deck")
            self.assertEqual(dlg.link_btn.objectName(), "jimp-primary")
            self.assertEqual(dlg.search_edit.text(), "Yotsuba&!")
            self.assertEqual(queries, ["Yotsuba&!"])

            # Switch to import mode restores normal Importer UI
            self.assertEqual(dlg.link_sync_check.text(), "Already in Jiten Sync")
            dlg.exit_link_mode()
            self.assertTrue(dlg.link_sync_check.isHidden())
            self.assertEqual(dlg.windowTitle(), "Import from Jiten")
            self.assertTrue(dlg._link_banner.isHidden())
            self.assertFalse(dlg.import_btn.isHidden())
            self.assertFalse(dlg._opt_group.isHidden())
            self.assertEqual(dlg.link_btn.objectName(), "jimp-secondary")

            # Re-enter link mode from another tab and click Link deck directly
            dlg._select_source("ongoing")
            dlg.focus_for_link(search_text="Bakemonogatari", anki_deck_id=30, anki_deck_name="My Bake Deck")
            self.assertEqual(dlg._source, "catalog")
            self.assertEqual(dlg.search_edit.text(), "Bakemonogatari")
            self.assertIn("My Bake Deck", dlg._link_banner_label.text())
            self.assertEqual(queries[-1], "Bakemonogatari")

            self.assertTrue(dlg.link_sync_check.isChecked())
            dlg._link_clicked()
            self.assertEqual(link_calls, [(10, 30, "My Bake Deck", None)])
            self.assertEqual(notices, ["Linked to My Bake Deck. Added 30 to Jiten Sync."])

    def test_field_mapping_dialog_defaults_blank_and_validates(self):
        from jiten_suite.importer.field_map_ui import FieldMappingDialog

        dlg = FieldMappingDialog(
            None,
            notetype_name="NHK Custom",
            anki_fields=["Word", "Meaning", "Notes"],
            initial_map=None,
        )
        self.addCleanup(dlg.close)
        # Never auto-guesses fields on first open; no error shown until user tries to save.
        self.assertEqual(dlg.current_map(), {})
        self.assertEqual(dlg.save_btn.text(), "Save")
        self.assertEqual(dlg.status_label.text(), "")

        # Clicking Save without a word field mapped shows error and grows dialog without squashing combos.
        initial_h = dlg.height()
        meaning_combo = dlg._combos["Meaning"]
        meaning_combo.setCurrentIndex(meaning_combo.findData("MainDefinition"))
        dlg._on_save()
        self.assertEqual(dlg.result_map, {})
        self.assertIn("before saving", dlg.status_label.text())
        self.assertGreater(dlg.height(), initial_h)
        for combo in dlg._combos.values():
            self.assertGreaterEqual(combo.sizeHint().height(), 18)

        # Mapping Expression to a non-first field clears error and shows the first-field note.
        notes_combo = dlg._combos["Notes"]
        notes_combo.setCurrentIndex(notes_combo.findData("Expression"))
        self.assertIn("first field", dlg.status_label.text())

        # Mapping Expression to the first field clears the first-field warning and saves cleanly.
        notes_combo.setCurrentIndex(0)
        word_combo = dlg._combos["Word"]
        word_combo.setCurrentIndex(word_combo.findData("Expression"))
        self.assertEqual(dlg.status_label.text(), "")
        dlg._on_save()
        self.assertEqual(dlg.result_map, {"Word": "Expression", "Meaning": "MainDefinition"})

    def test_study_deck_pager_hidden_and_links_loaded_once_for_25_rows(self):
        from jiten_suite.client import DeckPage, MediaDeck
        from jiten_suite.importer.ui import ImporterDialog

        study_decks = [
            MediaDeck(
                deck_id=0,
                study_deck_id=100 + i,
                study_deck_type=3,
                media_type=0,
                original_title=f"Study {i}",
                unique_word_count=10 + i,
            )
            for i in range(25)
        ]
        batch_calls = 0
        per_row_calls = 0

        def get_linked_study_ids() -> set[int]:
            nonlocal batch_calls
            batch_calls += 1
            return {100, 105}

        def get_study_link(_sid: int):
            nonlocal per_row_calls
            per_row_calls += 1
            return None

        def fake_fetch(query, done):
            if query.get("source") == "study_decks":
                done(DeckPage(decks=study_decks, total_items=25, offset=0), None)
            else:
                done(DeckPage(decks=[MediaDeck(deck_id=1, media_type=1, original_title="Cat")], total_items=25, offset=0), None)

        dlg = ImporterDialog(
            None,
            settings=Settings(api_key="ak_test", setup_done=True),
            on_open_settings=lambda: None,
            on_fetch_decks=fake_fetch,
            on_fetch_detail=lambda *_a: None,
            on_count=lambda *_a, **_kw: None,
            on_get_cached_count=lambda *_a, **_kw: None,
            on_get_cached_detail=lambda *_a, **_kw: None,
            on_load_cover=lambda *_a: None,
            on_import=lambda *_a, **_kw: None,
            on_save_prefs=lambda *_a: None,
            on_get_linked_ids=lambda: set(),
            on_get_linked_study_ids=get_linked_study_ids,
            on_get_study_link=get_study_link,
        )
        self.addCleanup(dlg.force_close)
        # Catalog tab keeps pager visible and shows Page 1 / 2 with Next enabled.
        self.assertFalse(dlg.pager_widget.isHidden())
        self.assertEqual(dlg.page_label.text(), "Page 1 / 2")
        self.assertTrue(dlg.next_btn.isEnabled())

        # Next right after typing shows the first page of the new search, and turns the page otherwise.
        offsets = []
        dlg.on_fetch_decks = lambda query, done: (offsets.append(query["offset"]), fake_fetch(query, done))
        dlg.search_edit.setText("cat")
        dlg._next_page()
        self.assertFalse(dlg._search_timer.isActive())
        dlg._next_page()
        self.assertEqual(offsets, [0, dlg._page_size])
        dlg.on_fetch_decks = fake_fetch
        dlg.search_edit.setText("")

        # Switch to Study Decks (25 items returned at once): pager is hidden and link set is loaded once (not 25x).
        batch_calls = 0
        per_row_calls = 0
        dlg._select_source("study_decks")
        self.assertEqual(dlg.deck_list.count(), 25)
        self.assertTrue(dlg.pager_widget.isHidden())
        self.assertEqual(batch_calls, 1)
        self.assertEqual(per_row_calls, 0)

    def test_settings_deck_tools_auto_suspend_toggle_and_roundtrip(self):
        from jiten_suite.settings import DeckToolsSettings, Settings
        from jiten_suite.settings_ui import SettingsDialog

        dlg = SettingsDialog(
            parent=None,
            col=_DummyCol(),
            settings=Settings(api_key="test-key-123", deck_tools=DeckToolsSettings()),
            get_status=lambda: {},
            on_save=lambda _s: None,
            on_test=lambda _b, _k, _d: None,
            on_sync=lambda _f: None,
        )
        self.addCleanup(dlg.force_close)

        self.assertFalse(dlg.dt_auto_suspend_dups_check.isChecked())
        self.assertTrue(dlg.dt_auto_suspend_cross_wrap.isHidden())

        dlg.dt_auto_suspend_dups_check.setChecked(True)
        self.assertFalse(dlg.dt_auto_suspend_cross_wrap.isHidden())
        dlg.dt_auto_suspend_cross_check.setChecked(True)

        collected = dlg._collect()
        self.assertTrue(collected.deck_tools.auto_suspend_duplicates)
        self.assertTrue(collected.deck_tools.auto_suspend_cross_notetype)

        dlg.dt_auto_suspend_dups_check.setChecked(False)
        self.assertTrue(dlg.dt_auto_suspend_cross_wrap.isHidden())


if __name__ == "__main__":
    unittest.main()
