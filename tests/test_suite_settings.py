"""Tests for unified Jiten Suite settings, v1->v2 upgrade compatibility, module toggles, and packaging."""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest

from jiten_suite.settings import (
    DEFAULT_API_BASE,
    DEFAULT_AUTO_REFRESH_MINUTES,
    DEFAULT_ENABLED_TABS,
    DEFAULT_MANUAL_TYPE,
    DEFAULT_MAX_DECKS,
    DEFAULT_ORDER,
    DEFAULT_WEB_BASE,
    CoverageSettings,
    DeckSync,
    DownloadPreferences,
    ImporterSettings,
    NoteTypeMapping,
    Settings,
    clamp_auto_refresh_minutes,
    clamp_max_decks,
    load_profile_settings,
    normalize_enabled_tabs,
    normalize_parent_deck,
    normalize_pinned_ids,
    normalize_position,
    normalize_sort_by,
    normalize_tab,
    normalize_title_language,
    save_profile_settings,
    web_base_from_api,
)
from jiten_suite.sync.auto import AutoSync
from jiten_suite.sync.backup import AutoBackup
from jiten_suite.sync.snapshot import SnapshotStore

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_build_module():
    path = os.path.join(ROOT, "tools", "build_ankiaddon.py")
    spec = importlib.util.spec_from_file_location("build_ankiaddon", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


class SuiteSettingsAndUpgradeTests(unittest.TestCase):
    def test_v1_sync_config_upgrades_cleanly_to_v2_suite(self) -> None:
        v1_config = {
            "profiles": {
                "User 1": {
                    "api_key": "ak_existing_v1",
                    "api_base": "https://api.jiten.moe",
                    "auto_sync": True,
                    "show_toolbar_button": False,
                    "auto_backup": "weekly",
                    "backup_keep": 5,
                    "decks": [
                        {
                            "deck_id": 42,
                            "deck_name": "Kaishi 1.5k",
                            "note_types": {
                                "100": {
                                    "name": "Kaishi 1.5k",
                                    "word_field": "Word",
                                    "reading_field": "Word Reading",
                                    "template_ord": 0,
                                    "template_name": "Recognition",
                                    "parse_words": False,
                                    "word_ord": 0,
                                    "reading_ord": 1,
                                }
                            },
                        }
                    ],
                }
            }
        }
        loaded = load_profile_settings(v1_config, "User 1")
        self.assertEqual(loaded.api_key, "ak_existing_v1")
        self.assertFalse(loaded.show_toolbar_button)
        self.assertEqual(loaded.auto_backup, "weekly")
        self.assertEqual(loaded.backup_keep, 5)
        self.assertEqual(len(loaded.decks), 1)
        self.assertEqual(loaded.decks[0].deck_name, "Kaishi 1.5k")
        # All 3 modules default to ON, and setup_done is False so the upgrade screen appears once.
        self.assertFalse(loaded.setup_done)
        self.assertTrue(loaded.is_upgraded_sync_profile)
        self.assertTrue(loaded.sync_enabled)
        self.assertTrue(loaded.coverage.enabled)
        self.assertTrue(loaded.importer.enabled)

        # Fresh install is NOT flagged as an upgraded Sync profile.
        fresh = load_profile_settings({"profiles": {}}, "New User")
        self.assertFalse(fresh.setup_done)
        self.assertFalse(fresh.is_upgraded_sync_profile)
        self.assertTrue(fresh.sync_enabled)
        self.assertTrue(fresh.coverage.enabled)
        self.assertTrue(fresh.importer.enabled)

        # Saved Coverage config from before 'in_anki' existed upgrades to include 'in_anki' once,
        # while an explicit v2 config without 'in_anki' stays unchecked.
        pre_in_anki = CoverageSettings.from_config({
            "enabled_tabs": ["ongoing", "planning", "favourites"],
            "default_tab": "ongoing",
            "max_decks": 5,
        })
        self.assertIn("in_anki", pre_in_anki.enabled_tabs)
        self.assertEqual(pre_in_anki.default_tab, "in_anki")

        explicit_off = CoverageSettings.from_config({
            "enabled_tabs": ["ongoing", "planning"],
            "default_tab": "ongoing",
            "max_decks": 5,
            "tabs_version": 2,
        })
        self.assertNotIn("in_anki", explicit_off.enabled_tabs)
        self.assertEqual(explicit_off.default_tab, "ongoing")

    def test_coverage_and_importer_settings_roundtrip_and_normalization(self) -> None:
        self.assertEqual(normalize_tab("PLANNING"), "planning")
        self.assertEqual(normalize_tab("in_anki"), "in_anki")
        self.assertEqual(normalize_tab("invalid"), "in_anki")
        self.assertEqual(normalize_enabled_tabs(["completed", "paused", "bogus"]), ["paused", "completed"])
        self.assertEqual(normalize_enabled_tabs([]), ["ongoing"])
        self.assertEqual(normalize_title_language("English"), "english")
        self.assertEqual(normalize_title_language("klingon"), "romaji")
        self.assertEqual(normalize_sort_by("difficulty"), "difficulty")
        self.assertEqual(normalize_sort_by("weird"), "totalCoverage")
        self.assertEqual(normalize_position("BELOW"), "below")
        self.assertEqual(normalize_position("middle"), "above")
        self.assertEqual(clamp_max_decks(0), 1)
        self.assertEqual(clamp_max_decks(999), 50)
        self.assertEqual(clamp_max_decks("bad"), DEFAULT_MAX_DECKS)
        self.assertEqual(clamp_auto_refresh_minutes(0), 0)
        self.assertEqual(clamp_auto_refresh_minutes(2), 5)
        self.assertEqual(clamp_auto_refresh_minutes(5000), 1440)
        self.assertEqual(clamp_auto_refresh_minutes("bad"), DEFAULT_AUTO_REFRESH_MINUTES)
        self.assertEqual(normalize_pinned_ids([5, "5", -1, 0, "bad", 12]), [5, 12])
        self.assertEqual(normalize_parent_deck("::Jiten:: Anime ::"), "Jiten::Anime")
        self.assertEqual(web_base_from_api("https://api.jiten.moe"), "https://jiten.moe")
        self.assertEqual(web_base_from_api("https://api.staging.jiten.moe"), "https://staging.jiten.moe")
        self.assertEqual(web_base_from_api("http://localhost:5000"), "http://localhost:5000")

        bad_prefs = DownloadPreferences.from_config(
            {
                "mode": "bogus",
                "manual_type": 999,
                "order": 42,
                "frequency_source": 99,
                "occurrence_op": "nope",
                "occurrence_threshold": -5,
                "target_percentage": float("nan"),
            }
        )
        self.assertEqual((bad_prefs.mode, bad_prefs.manual_type, bad_prefs.order), ("manual", DEFAULT_MANUAL_TYPE, DEFAULT_ORDER))
        self.assertIsNone(bad_prefs.frequency_source)
        self.assertEqual((bad_prefs.occurrence_op, bad_prefs.occurrence_threshold, bad_prefs.target_percentage), ("gte", 1, 80.0))

        custom = Settings(
            api_key="ak_suite",
            title_language="romaji",
            setup_done=True,
            sync_enabled=False,
            coverage=CoverageSettings(
                enabled=True,
                enabled_tabs=["paused", "completed"],
                default_tab="ongoing",
                width="medium",
                show_thumbnails=True,
                pinned_deck_ids=[42, 7],
            ),
            importer=ImporterSettings(
                enabled=False,
                show_toolbar_button=False,
                use_parent_deck=True,
                parent_deck="  Jiten :: Anime :: ",
                add_to_jiten_sync=False,
                download_prefs=DownloadPreferences(mode="occurrence", occurrence_op="lte", occurrence_threshold=4),
            ),
        )
        conf = save_profile_settings({}, "Alice", custom)
        restored = load_profile_settings(conf, "Alice")
        self.assertEqual(restored.title_language, "romaji")
        self.assertTrue(restored.setup_done)
        self.assertFalse(restored.sync_enabled)
        self.assertEqual(restored.coverage.default_tab, "paused")
        self.assertEqual(restored.coverage.width, "medium")
        self.assertEqual(CoverageSettings().width, "narrow")
        self.assertEqual(CoverageSettings.from_config({}).width, "narrow")
        self.assertEqual(CoverageSettings.from_config({"width": "wide"}).width, "narrow")
        self.assertEqual(CoverageSettings.from_config({"width": "bogus"}).width, "narrow")
        self.assertEqual(restored.coverage.pinned_deck_ids, [42, 7])
        self.assertFalse(restored.importer.enabled)
        self.assertFalse(restored.importer.show_toolbar_button)
        self.assertEqual(restored.importer.effective_parent_deck, "Jiten::Anime")
        self.assertEqual(restored.importer.download_prefs.occurrence_threshold, 4)

    def test_disabling_sync_stops_auto_sync_and_auto_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SnapshotStore(os.path.join(tmp, "state.sqlite"))
            deck = DeckSync(1, "Mining", {10: NoteTypeMapping(10, "JP", "Word", "", 0, "Card 1")})
            settings = Settings(api_key="ak_test", decks=[deck], sync_enabled=False, auto_sync=True, auto_backup="daily")

            started = []

            class _FakeRunner:
                def start(self, **kwargs):
                    started.append(kwargs)
                    return True

            auto = AutoSync(_FakeRunner(), lambda: settings, store, lambda: "User 1", lambda _ms, fn: fn())
            self.assertFalse(auto.trigger())
            self.assertEqual(started, [])
            self.assertFalse(auto.status()["enabled"])

            backup_runs = []
            backup = AutoBackup(
                store=store,
                backup_root=os.path.join(tmp, "backups"),
                get_settings=lambda: settings,
                get_profile_name=lambda: "User 1",
                run_in_background=lambda fn, ok, fail: backup_runs.append(True),
            )
            self.assertFalse(backup.maybe_run())
            self.assertEqual(backup_runs, [])

    def test_packaging_checks_and_no_em_dashes_in_sources(self) -> None:
        mod = _load_build_module()
        paths = mod.files()
        self.assertIn("__init__.py", paths)
        self.assertIn("manifest.json", paths)
        self.assertIn("config.json", paths)
        self.assertIn("sync/sync.py", paths)
        self.assertIn("coverage/render.py", paths)
        self.assertIn("importer/importer.py", paths)
        self.assertNotIn("meta.json", paths)
        for p in paths:
            self.assertNotIn("user_files", p)
            self.assertNotIn("__pycache__", p)
            self.assertNotIn("meta.json", p)
        mod.check(paths)

        pkg = os.path.join(ROOT, "jiten_suite")
        for p in paths:
            if not p.endswith(".py"):
                continue
            with open(os.path.join(pkg, p), encoding="utf-8") as handle:
                text = handle.read()
            self.assertNotIn("\u2014", text, f"Found em dash in {p}")

    def test_all_32_module_enable_combinations_behave_independently(self) -> None:
        import itertools
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch

        from jiten_suite.card_info import controller as ci_mod
        from jiten_suite.card_info.controller import CardInfoController
        from jiten_suite.client import MediaDeck
        from jiten_suite.coverage.cache import CacheStore, ProfileCache, TabCache
        from jiten_suite.coverage.controller import CoverageController
        from jiten_suite.covers import CoverCache
        from jiten_suite.deck_tools import controller as dt_mod
        from jiten_suite.deck_tools.controller import DeckToolsController
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore
        from jiten_suite.importer.controller import ImporterController
        from jiten_suite.settings import CardInfoSettings, CoverageSettings, DeckToolsSettings, ImporterSettings
        from jiten_suite.sync.snapshot import SnapshotStore

        class _FakeSignal:
            def connect(self, _fn):
                pass

        class _FakeAction:
            def __init__(self, text, _parent=None):
                self.text = text
                self.triggered = _FakeSignal()

        class _FakeMenu:
            def __init__(self, title="", _parent=None):
                self.title = title
                self.actions: list[str] = []
                self.submenus: list[_FakeMenu] = []

            def addAction(self, act):
                self.actions.append(act.text)

            def addMenu(self, sub):
                self.submenus.append(sub)

        with tempfile.TemporaryDirectory() as tmp:
            cache_store = CacheStore(tmp)
            cover_cache = CoverCache(os.path.join(tmp, "covers"))
            imported_store = ImportedDeckStore(tmp)
            snap_store = SnapshotStore(os.path.join(tmp, "state.sqlite"))

            link = ImportedDeckLink(
                anki_deck_id=10,
                jiten_deck_id=55,
                anki_deck_name="Anime",
                download_payload={"format": 1, "downloadType": 1},
                jiten_unique_word_count=100,
                jiten_children_count=1,
            )
            imported_store.record("User 1", link)
            imported_store.save_update_cache("User 1", 1_700_000_000.0, {55: (120, 2)})

            fake_note = SimpleNamespace(
                mid=1,
                fields=["猫", "ねこ", "<!-- jiten:100:0 -->"],
                cards=lambda: [SimpleNamespace(did=10, odid=0)],
            )
            fake_card = SimpleNamespace(id=7, did=10, odid=0, note=lambda: fake_note)
            fake_col = SimpleNamespace(
                decks=SimpleNamespace(
                    get=lambda did, default=False: {"id": did, "name": "Anime", "dyn": 0} if did == 10 else default,
                    all=lambda: [{"id": 10, "name": "Anime", "dyn": 0}],
                ),
                models=SimpleNamespace(
                    get=lambda mid: {"id": mid, "name": "Lapis"},
                    field_names=lambda _m: ["Expression", "ExpressionReading", "MainDefinition"],
                ),
                get_note=lambda _nid: fake_note,
            )
            fake_mw = SimpleNamespace(col=fake_col, state="deckBrowser", deckBrowser=None)
            fake_browser = SimpleNamespace(selected_notes=lambda: [1])

            with (
                patch.object(dt_mod, "QAction", _FakeAction),
                patch.object(ci_mod, "QAction", _FakeAction),
            ):
                for sync_on, cov_on, imp_on, ci_on, dt_on in itertools.product((False, True), repeat=5):
                    s = Settings(
                        api_key="ak_test",
                        setup_done=True,
                        sync_enabled=sync_on,
                        coverage=CoverageSettings(enabled=cov_on, default_tab="in_anki", auto_refresh_minutes=60),
                        importer=ImporterSettings(enabled=imp_on),
                        card_info=CardInfoSettings(enabled=ci_on),
                        deck_tools=DeckToolsSettings(enabled=dt_on),
                    )
                    # 1. Config round-trip preserves every combination faithfully.
                    rt = load_profile_settings(save_profile_settings({}, "User 1", s), "User 1")
                    self.assertEqual(
                        (rt.sync_enabled, rt.coverage.enabled, rt.importer.enabled, rt.card_info.enabled, rt.deck_tools.enabled),
                        (sync_on, cov_on, imp_on, ci_on, dt_on),
                    )

                    # 2. Coverage update badges/handlers are gated on BOTH coverage and importer.
                    cov_cache = ProfileCache(
                        account_key_id=s.account_key_id,
                        tabs={"in_anki": TabCache(decks=[MediaDeck(deck_id=55, media_type=1, original_title="Anime", unique_word_count=120, children_deck_count=2)])},
                    )
                    cache_store.save("User 1", cov_cache)
                    cov_updates: list[int] = []
                    cov_ctrl = CoverageController(
                        mw=fake_mw,
                        cache_store=cache_store,
                        cover_cache=cover_cache,
                        get_settings=lambda cur=s: cur,
                        save_settings=lambda _x: None,
                        get_profile_name=lambda: "User 1",
                        get_profile_gen=lambda: 1,
                        anki_closing=lambda: False,
                        open_settings=lambda: None,
                        notify=lambda _m, _p: None,
                        schedule=lambda _ms, _fn: None,
                        run_background=lambda _fn, _ok, _fail: None,
                        on_status_changed=lambda: None,
                        imported_store=imported_store,
                        on_update_deck=lambda did, _deck: cov_updates.append(did),
                    )
                    self.assertEqual(cov_ctrl.has_cached_update_for_anki_deck(10), cov_on and imp_on)
                    labels = cov_ctrl._compute_update_labels(s, cov_cache, [link])
                    self.assertEqual(bool(labels), imp_on)
                    cov_ctrl.on_js_message((False, None), "jiten_cov:update:55", None)
                    self.assertEqual(bool(cov_updates), imp_on)

                    # 3. Importer fallback update detection is gated on importer.enabled, and hands off
                    #    to Coverage only when Coverage auto-refreshes In Anki on startup.
                    imp_ctrl = ImporterController(
                        mw=fake_mw,
                        cover_cache=cover_cache,
                        get_settings=lambda cur=s: cur,
                        save_settings=lambda _x: None,
                        get_profile_gen=lambda: 1,
                        anki_closing=lambda: False,
                        open_settings=lambda: None,
                        run_background=lambda _fn, _ok, _fail: None,
                        get_profile_name=lambda: "User 1",
                        imported_store=imported_store,
                    )
                    self.assertEqual(imp_ctrl.has_cached_update_for_anki_deck(10), imp_on)
                    self.assertEqual(imp_ctrl._updater.coverage_handles_in_anki(s), cov_on)

                    # 4. Deck gear menu and Browser menu respect deck_tools and importer independently.
                    dt_ctrl = DeckToolsController(
                        mw=fake_mw,
                        store=snap_store,
                        get_settings=lambda cur=s: cur,
                        save_settings=lambda _x: None,
                        get_profile_name=lambda: "User 1",
                        get_profile_gen=lambda: 1,
                        anki_closing=lambda: False,
                        open_settings=lambda: None,
                        notify=lambda _m, _p: None,
                        run_background=lambda _fn, _ok, _fail: None,
                        imported_store=imported_store,
                        on_update_linked_deck=lambda _did: None,
                        has_cached_update=lambda did: imp_ctrl.has_cached_update_for_anki_deck(did),
                    )
                    deck_menu = _FakeMenu()
                    dt_ctrl.on_deck_options_menu(deck_menu, 10)
                    has_dt_actions = any("Suspend" in a for a in deck_menu.actions)
                    has_upd_action = any("Update from Jiten" in a for a in deck_menu.actions)
                    self.assertEqual(has_dt_actions, dt_on)
                    self.assertEqual(has_upd_action, imp_on)

                    # 5. Card Info answer injection and Browser action respect card_info independently.
                    ci_ctrl = CardInfoController(
                        mw=fake_mw,
                        store=snap_store,
                        get_settings=lambda cur=s: cur,
                        get_profile_gen=lambda: 1,
                        anki_closing=lambda: False,
                        notify=lambda _m, _p: None,
                        run_background=lambda _fn, _ok, _fail: None,
                    )
                    rendered = ci_ctrl.on_card_will_show("<p>ans</p>", fake_card, "reviewAnswer")
                    self.assertEqual("jci-root" in rendered, ci_on)
                    ci_menu = _FakeMenu()
                    ci_ctrl.on_browser_context_menu(fake_browser, ci_menu)
                    self.assertEqual(len(ci_menu.actions), 1 if ci_on else 0)


if __name__ == "__main__":
    unittest.main()
