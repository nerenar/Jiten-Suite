"""Tests for Coverage cache persistence, daily/weekly deltas, shared CoverCache, and SessionCache."""

from __future__ import annotations

import os
import tempfile
import unittest

from jiten_suite.client import KnownWordAmounts, MediaDeck
from jiten_suite.coverage.cache import CacheStore, DaySnapshot, ProfileCache
from jiten_suite.covers import CoverCache
from jiten_suite.importer.cache import SessionCache
from jiten_suite.settings import Settings


class CoverageAndSharedCacheTests(unittest.TestCase):
    def test_store_roundtrip_and_account_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = CacheStore(tmp)
            cache = ProfileCache(account_key_id="acct_1")
            deck = MediaDeck(deck_id=10, media_type=1, original_title="Test", coverage=80.0, young_coverage=5.0)
            known = KnownWordAmounts(young=100, mature=1000, mastered=200)

            cache.update_from_fetch(
                tab="ongoing",
                decks=[deck],
                total_items=1,
                sort_by="totalCoverage",
                known_words=known,
                fetched_at="2026-12-12T10:00:00Z",
                today="2026-12-12",
            )
            store.save("Main Profile", cache)

            loaded = store.load("Main Profile", "acct_1")
            self.assertEqual(len(loaded.tabs["ongoing"].decks), 1)
            self.assertEqual(loaded.known_words.total_known, 1300)

            other_profile = store.load("Other Profile", "acct_1")
            self.assertEqual(other_profile.tabs, {})
            other_account = store.load("Main Profile", "acct_2")
            self.assertEqual(other_account.tabs, {})

    def test_a_mistyped_key_keeps_the_saved_history(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        from jiten_suite.client import DeckPage, JitenClient, JitenError
        from jiten_suite.coverage.controller import CoverageController

        good, typo, other = (Settings(api_key=key, setup_done=True) for key in ("good", "typo", "other"))
        for settings in (good, typo, other):
            settings.coverage.show_thumbnails = False
        live = [good]
        asked = []

        def answer(client, result):
            asked.append(client.api_key)
            if client.api_key == "typo":
                raise JitenError("auth", "Jiten rejected your API key.")
            return result

        def run(work, ok, fail):
            try:
                result = work()
            except Exception as error:
                fail(error)
            else:
                ok(result)

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(JitenClient, "media_decks", lambda c, **_k: answer(c, DeckPage([], 0))), \
                patch.object(JitenClient, "known_word_amounts", lambda c: answer(c, KnownWordAmounts(young=5))):
            def controller() -> CoverageController:
                return CoverageController(
                    mw=SimpleNamespace(col=None, state="review"), cache_store=CacheStore(tmp),
                    cover_cache=CoverCache(tmp), get_settings=lambda: live[0], save_settings=lambda _s: None,
                    get_profile_name=lambda: "User 1", get_profile_gen=lambda: 1, anki_closing=lambda: False,
                    open_settings=lambda: None, notify=lambda *_a: None, schedule=lambda *_a: None,
                    run_background=run, on_status_changed=lambda: None)

            def change(ctrl: CoverageController, settings: Settings) -> None:
                previous, live[0] = live[0], settings
                ctrl.on_settings_saved(previous, settings)

            saved = ProfileCache(account_key_id=good.account_key_id, known_words=KnownWordAmounts(young=5))
            saved.history["2026-12-20"] = DaySnapshot("2026-12-20", known_total=2)
            CacheStore(tmp).save("User 1", saved)

            ctrl = controller()
            change(ctrl, typo)
            self.assertIn("rejected your API key", ctrl.status_text())  # Still says what's wrong.
            count = len(asked)
            ctrl.refresh()
            self.assertEqual(len(asked), count)  # And doesn't keep asking Jiten with a bad key.
            typo.coverage.default_tab = "in_anki"  # Nothing to fetch, so this saves without asking Jiten.
            typo.coverage.show_known_words = False
            ctrl.refresh(force=True, tab="in_anki")
            self.assertIn("2026-12-20", CacheStore(tmp).load("User 1", good.account_key_id).history)

            change(ctrl, good)
            self.assertIn("2026-12-20", ctrl._load_cache(good).history)
            self.assertNotIn("rejected", ctrl.status_text())

            change(ctrl, typo)
            ctrl = controller()  # Restarted before fixing the key.
            ctrl.refresh()
            self.assertIn("rejected your API key", ctrl.status_text())
            change(ctrl, good)
            self.assertIn("2026-12-20", ctrl._load_cache(good).history)

            change(ctrl, other)  # A different account that works still starts its own history.
            self.assertEqual(CacheStore(tmp).load("User 1", other.account_key_id).known_words.young, 5)
            self.assertNotIn("2026-12-20", ctrl._load_cache(other).history)

    def test_daily_delta_same_day_and_next_day_rollover(self) -> None:
        cache = ProfileCache(account_key_id="acct_1")
        d1 = MediaDeck(deck_id=1, media_type=1, original_title="A", coverage=80.0, young_coverage=5.0)
        k1 = KnownWordAmounts(young=100, mature=900, mastered=0)

        cache.update_from_fetch(
            tab="ongoing",
            decks=[d1],
            total_items=1,
            sort_by="totalCoverage",
            known_words=k1,
            fetched_at="2026-12-11T20:00:00Z",
            today="2026-12-11",
        )
        self.assertEqual(cache.deck_delta(d1, today="2026-12-11"), 0.0)
        self.assertEqual(cache.known_delta(today="2026-12-11"), 0)

        d2 = MediaDeck(deck_id=1, media_type=1, original_title="A", coverage=80.2, young_coverage=5.2)
        k2 = KnownWordAmounts(young=112, mature=900, mastered=0)
        cache.update_from_fetch(
            tab="ongoing",
            decks=[d2],
            total_items=1,
            sort_by="totalCoverage",
            known_words=k2,
            fetched_at="2026-12-11T22:00:00Z",
            today="2026-12-11",
        )
        self.assertAlmostEqual(cache.deck_delta(d2, today="2026-12-11") or 0.0, 0.4)
        self.assertEqual(cache.known_delta(today="2026-12-11"), 12)

        d3 = MediaDeck(deck_id=1, media_type=1, original_title="A", coverage=80.5, young_coverage=5.4)
        k3 = KnownWordAmounts(young=115, mature=905, mastered=0)
        cache.update_from_fetch(
            tab="ongoing",
            decks=[d3],
            total_items=1,
            sort_by="totalCoverage",
            known_words=k3,
            fetched_at="2026-12-12T09:00:00Z",
            today="2026-12-12",
        )
        self.assertAlmostEqual(cache.deck_delta(d3, today="2026-12-12") or 0.0, 0.5)
        self.assertEqual(cache.known_delta(today="2026-12-12"), 8)
        self.assertAlmostEqual(cache.deck_week_delta(d3, today="2026-12-12") or 0.0, 0.9)
        self.assertEqual(cache.known_week_delta(today="2026-12-12"), 20)

    def test_word_deletions_rebase_baselines_without_debt(self) -> None:
        cache = ProfileCache(account_key_id="acct_1")
        # Day 1: start at 5000 known, 80.0% coverage, then learn 40 words (+0.6%).
        cache.update_from_fetch(
            tab="ongoing",
            decks=[MediaDeck(deck_id=1, media_type=1, original_title="A", coverage=80.0)],
            total_items=1,
            sort_by="totalCoverage",
            known_words=KnownWordAmounts(mature=5000),
            fetched_at="2026-12-11T10:00:00Z",
            today="2026-12-11",
        )
        cache.update_from_fetch(
            tab="ongoing",
            decks=[MediaDeck(deck_id=1, media_type=1, original_title="A", coverage=80.6)],
            total_items=1,
            sort_by="totalCoverage",
            known_words=KnownWordAmounts(mature=5040),
            fetched_at="2026-12-11T20:00:00Z",
            today="2026-12-11",
        )
        # Day 2: study 20 words, then delete 1000 words on Jiten, then study 30 more words.
        cache.update_from_fetch(
            tab="ongoing",
            decks=[MediaDeck(deck_id=1, media_type=1, original_title="A", coverage=80.9)],
            total_items=1,
            sort_by="totalCoverage",
            known_words=KnownWordAmounts(mature=5060),
            fetched_at="2026-12-12T09:00:00Z",
            today="2026-12-12",
        )
        d_after_delete = MediaDeck(deck_id=1, media_type=1, original_title="A", coverage=72.9)
        cache.update_from_fetch(
            tab="ongoing",
            decks=[d_after_delete],
            total_items=1,
            sort_by="totalCoverage",
            known_words=KnownWordAmounts(mature=4060),
            fetched_at="2026-12-12T12:00:00Z",
            today="2026-12-12",
        )
        # Prior gains are preserved and no negative debt is introduced.
        self.assertEqual(cache.known_delta(today="2026-12-12"), 20)
        self.assertEqual(cache.known_week_delta(today="2026-12-12"), 60)
        self.assertAlmostEqual(cache.deck_delta(d_after_delete, today="2026-12-12") or 0.0, 0.3)
        self.assertAlmostEqual(cache.deck_week_delta(d_after_delete, today="2026-12-12") or 0.0, 0.9)

        d_after_study = MediaDeck(deck_id=1, media_type=1, original_title="A", coverage=73.3)
        cache.update_from_fetch(
            tab="ongoing",
            decks=[d_after_study],
            total_items=1,
            sort_by="totalCoverage",
            known_words=KnownWordAmounts(mature=4090),
            fetched_at="2026-12-12T15:00:00Z",
            today="2026-12-12",
        )
        self.assertEqual(cache.known_delta(today="2026-12-12"), 50)
        self.assertEqual(cache.known_week_delta(today="2026-12-12"), 90)
        self.assertAlmostEqual(cache.deck_delta(d_after_study, today="2026-12-12") or 0.0, 0.7)
        self.assertAlmostEqual(cache.deck_week_delta(d_after_study, today="2026-12-12") or 0.0, 1.3)

    def test_rebase_never_drives_baselines_negative(self) -> None:
        cache = ProfileCache(account_key_id="acct_1")
        cache.update_from_fetch(
            tab="ongoing",
            decks=[MediaDeck(deck_id=1, media_type=1, original_title="A", coverage=10.0)],
            total_items=1,
            sort_by="totalCoverage",
            known_words=KnownWordAmounts(mature=100),
            today="2026-12-06",
        )
        cache.update_from_fetch(
            tab="ongoing",
            decks=[MediaDeck(deck_id=1, media_type=1, original_title="A", coverage=45.0)],
            total_items=1,
            sort_by="totalCoverage",
            known_words=KnownWordAmounts(mature=2100),
            today="2026-12-11",
        )
        d_dropped = MediaDeck(deck_id=1, media_type=1, original_title="A", coverage=20.0)
        cache.update_from_fetch(
            tab="ongoing",
            decks=[d_dropped],
            total_items=1,
            sort_by="totalCoverage",
            known_words=KnownWordAmounts(mature=600),
            today="2026-12-12",
        )
        self.assertGreaterEqual(cache.history["2026-12-06"].known_total or 0, 0)
        self.assertGreaterEqual(cache.history["2026-12-06"].decks["1"], 0.0)
        self.assertLessEqual(cache.known_week_delta(today="2026-12-12") or 0, 600)
        self.assertLessEqual(cache.deck_week_delta(d_dropped, today="2026-12-12") or 0.0, 20.0)

    def test_append_page_deduplicates_and_tracks_has_more(self) -> None:
        cache = ProfileCache(account_key_id="a")
        p1 = [MediaDeck(deck_id=1, media_type=1, original_title="One")]
        p2 = [
            MediaDeck(deck_id=1, media_type=1, original_title="One"),
            MediaDeck(deck_id=2, media_type=4, original_title="Two"),
        ]
        cache.update_from_fetch(
            tab="planning",
            decks=p1,
            total_items=3,
            sort_by="totalCoverage",
            fetched_at="2026-12-12T10:00:00Z",
            today="2026-12-12",
        )
        self.assertTrue(cache.tabs["planning"].has_more)

        added = cache.append_page(tab="planning", decks=p2, total_items=3, sort_by="totalCoverage", today="2026-12-12")
        self.assertEqual(added, 1)
        self.assertEqual([d.deck_id for d in cache.tabs["planning"].decks], [1, 2])
        self.assertEqual(cache.tabs["planning"].fetched_at, "2026-12-12T10:00:00Z")
        self.assertTrue(cache.tabs["planning"].has_more)

        p3 = [MediaDeck(deck_id=3, media_type=9, original_title="Three")]
        cache.append_page(tab="planning", decks=p3, total_items=3, sort_by="totalCoverage", today="2026-12-12")
        self.assertFalse(cache.tabs["planning"].has_more)

    def test_known_words_from_long_ago_are_not_todays_baseline(self) -> None:
        def fetch(cache: ProfileCache, day: str, known: int) -> None:
            cache.update_from_fetch(
                tab="ongoing", decks=[], total_items=0, sort_by="totalCoverage",
                known_words=KnownWordAmounts(mature=known), fetched_at=f"{day}T12:00:00Z", today=day,
            )

        cache = ProfileCache()
        fetch(cache, "2026-11-01", 5000)
        fetch(cache, "2026-12-10", 5800)
        self.assertEqual(cache.known_delta(today="2026-12-10"), 0)
        fetch(cache, "2026-12-11", 5805)
        self.assertEqual(cache.known_delta(today="2026-12-11"), 5)
        self.assertEqual(cache.known_week_delta(today="2026-12-11"), 5)

        # Loading another page first on the next day must not bring the old total back.
        cache = ProfileCache()
        fetch(cache, "2026-11-01", 5000)
        cache.append_page(tab="ongoing", decks=[], total_items=0, sort_by="totalCoverage", today="2026-12-10")
        fetch(cache, "2026-12-10", 5800)
        self.assertEqual(cache.known_delta(today="2026-12-10"), 0)

    def test_staleness_checks(self) -> None:
        cache = ProfileCache(account_key_id="a")
        self.assertTrue(cache.is_tab_stale("ongoing", sort_by="totalCoverage", max_age_minutes=15, now=1000.0))

        deck = MediaDeck(deck_id=1, media_type=1, original_title="A")
        cache.update_from_fetch(
            tab="ongoing",
            decks=[deck],
            total_items=1,
            sort_by="totalCoverage",
            fetched_at="2026-12-12T10:00:00Z",
            today="2026-12-12",
        )
        ts_exact = 1797069600.0
        self.assertFalse(cache.is_tab_stale("ongoing", sort_by="totalCoverage", max_age_minutes=15, now=ts_exact + 60))
        self.assertTrue(cache.is_tab_stale("ongoing", sort_by="totalCoverage", max_age_minutes=15, now=ts_exact + 901))
        self.assertTrue(cache.is_tab_stale("ongoing", sort_by="difficulty", max_age_minutes=15, now=ts_exact + 60))
        self.assertFalse(cache.is_tab_stale("ongoing", sort_by="totalCoverage", max_age_minutes=0, now=ts_exact + 99999))
        self.assertTrue(cache.is_known_stale(max_age_minutes=15, now=ts_exact + 60))

        cache.update_from_fetch(
            tab="ongoing",
            decks=[deck],
            total_items=1,
            sort_by="totalCoverage",
            known_words=KnownWordAmounts(young=1, mature=2, mastered=3),
            fetched_at="2026-12-12T10:00:00Z",
            today="2026-12-12",
        )
        self.assertFalse(cache.is_known_stale(max_age_minutes=15, now=ts_exact + 60))
        self.assertTrue(cache.is_known_stale(max_age_minutes=15, now=ts_exact + 901))

    def test_shared_cover_cache_bytes_data_uri_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            covers = CoverCache(tmp, max_files=2)
            u1 = "https://cdn.jiten.moe/1.jpg?width=160"
            u2 = "https://cdn.jiten.moe/2.png?width=160"
            u3 = "https://cdn.jiten.moe/3.webp?width=160"

            covers.put(u1, b"img1", "image/jpeg")
            self.assertEqual(covers.get_bytes(u1), b"img1")
            uri1 = covers.get_data_uri(u1)
            self.assertIsNotNone(uri1)
            self.assertTrue((uri1 or "").startswith("data:image/jpeg;base64,"))

            # Unsupported MIME is ignored.
            covers.put("https://cdn.jiten.moe/x.svg", b"<svg/>", "image/svg+xml")
            self.assertIsNone(covers.get_bytes("https://cdn.jiten.moe/x.svg"))

            covers.put(u2, b"img2", "image/png")
            files = sorted(os.listdir(tmp))
            for i, name in enumerate(files):
                os.utime(os.path.join(tmp, name), (1000 + i, 1000 + i))

            covers.put(u3, b"img3", "image/webp")
            self.assertEqual(len(os.listdir(tmp)), 2)
            self.assertTrue(covers.has(u3))

            removed = covers.clear()
            self.assertEqual(removed, 2)
            self.assertEqual(os.listdir(tmp), [])
            self.assertEqual(covers.clear(), 0)

    def test_clear_history_keeps_cached_decks(self) -> None:
        cache = ProfileCache(account_key_id="a")
        d = MediaDeck(deck_id=1, media_type=1, original_title="A", coverage=80.0)
        cache.update_from_fetch(tab="ongoing", decks=[d], total_items=1, sort_by="totalCoverage", today="2026-12-12")
        self.assertTrue(cache.history)
        cache.clear_history()
        self.assertEqual(cache.history, {})
        self.assertEqual(len(cache.tabs["ongoing"].decks), 1)

    def test_session_cache_ttl_and_lru(self) -> None:
        cache = SessionCache(max_entries=2, ttl_seconds=10.0)
        cache.set("a", 1, now=100.0)
        cache.set("b", 2, now=101.0)
        self.assertEqual(cache.get("a", now=105.0), (True, 1))
        cache.set("c", 3, now=106.0)
        self.assertEqual(cache.get("b", now=106.0), (False, None))
        self.assertEqual(cache.get("a", now=106.0), (True, 1))
        self.assertEqual(cache.get("a", now=111.0), (False, None))

    def test_session_cache_remove_where_and_personal_invalidation(self) -> None:
        from jiten_suite.client import AUTH_ONLY_SOURCES

        cache = SessionCache(max_entries=10, ttl_seconds=60.0)
        cache.set("list:catalog:acc:{}", "cat", now=10.0)
        cache.set("list:study_decks:acc:{}", "study", now=10.0)
        cache.set("list:ongoing:acc:{}", "ong", now=10.0)
        cache.set("study_count:5:key", 42, now=10.0)
        cache.set("detail:acc:101", "det", now=10.0)

        prefixes = tuple(f"list:{src}:" for src in AUTH_ONLY_SOURCES) + ("study_count:",)
        removed = cache.remove_where(lambda key: key.startswith(prefixes))
        self.assertEqual(removed, 3)
        self.assertEqual(cache.get("list:catalog:acc:{}", now=11.0), (True, "cat"))
        self.assertEqual(cache.get("detail:acc:101", now=11.0), (True, "det"))
        self.assertEqual(cache.get("list:study_decks:acc:{}", now=11.0), (False, None))
        self.assertEqual(cache.get("list:ongoing:acc:{}", now=11.0), (False, None))
        self.assertEqual(cache.get("study_count:5:key", now=11.0), (False, None))

    def test_imported_deck_store_hides_deleted_decks_until_pruned(self) -> None:
        from types import SimpleNamespace
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore

        with tempfile.TemporaryDirectory() as tmp:
            store = ImportedDeckStore(tmp)
            store.record("User 1", ImportedDeckLink(anki_deck_id=10, jiten_deck_id=100, anki_deck_name="Deck A"))
            store.record("User 1", ImportedDeckLink(anki_deck_id=20, jiten_deck_id=200, anki_deck_name="Deck B"))

            # Deck 10 was renamed, deck 20 was deleted from Anki.
            fake_col = SimpleNamespace(
                decks=SimpleNamespace(
                    get=lambda did, default=False: {"id": 10, "name": "Jiten::Deck A"} if did == 10 else default
                )
            )
            live = store.live_links("User 1", fake_col)
            self.assertEqual(len(live), 1)
            self.assertEqual(live[0].anki_deck_id, 10)
            self.assertEqual(live[0].anki_deck_name, "Jiten::Deck A")
            # The deleted deck's link is only hidden, so undoing the deletion brings it back.
            saved = {item.anki_deck_id: item.anki_deck_name for item in ImportedDeckStore(tmp).load("User 1")}
            self.assertEqual(saved, {10: "Jiten::Deck A", 20: "Deck B"})

            # Opening the profile removes it for good.
            self.assertEqual(store.prune_missing("User 1", None), 0)
            self.assertEqual(store.prune_missing("User 1", fake_col), 1)
            self.assertEqual(store.prune_missing("User 1", fake_col), 0)
            self.assertEqual([item.anki_deck_id for item in ImportedDeckStore(tmp).load("User 1")], [10])

    def test_in_anki_tab_resolution_subdeck_merge_and_sorting(self) -> None:
        from jiten_suite.coverage.controller import (
            merge_parent_into_subdeck,
            resolve_active_tab,
            sort_in_anki_decks,
            visible_tabs_for,
        )
        from jiten_suite.settings import CoverageSettings, Settings

        default_settings = Settings()
        self.assertEqual(resolve_active_tab(default_settings, None, has_in_anki=False), "ongoing")
        self.assertEqual(resolve_active_tab(default_settings, None, has_in_anki=True), "in_anki")
        self.assertNotIn("in_anki", visible_tabs_for(default_settings, has_in_anki=False))
        self.assertEqual(visible_tabs_for(default_settings, has_in_anki=True)[0], "in_anki")

        # User who chose Planning as default keeps Planning even when imported decks exist.
        custom_default = Settings(coverage=CoverageSettings(default_tab="planning"))
        self.assertEqual(resolve_active_tab(custom_default, None, has_in_anki=True), "planning")

        # User who disabled In Anki never sees it even with imported decks.
        disabled_in_anki = Settings(coverage=CoverageSettings(enabled_tabs=["ongoing", "planning"]))
        self.assertNotIn("in_anki", visible_tabs_for(disabled_in_anki, has_in_anki=True))
        self.assertEqual(resolve_active_tab(disabled_in_anki, None, has_in_anki=True), "ongoing")

        # Subdeck merges parent title and cover cleanly.
        parent = MediaDeck(
            deck_id=10,
            media_type=1,
            original_title="葬送のフリーレン",
            romaji_title="Sousou no Frieren",
            english_title="Frieren",
            cover_name="https://cdn.jiten.moe/10/cover.jpg",
        )
        sub = MediaDeck(deck_id=11, media_type=1, original_title="Episode 1", coverage=55.0)
        merged = merge_parent_into_subdeck(sub, parent)
        self.assertEqual(merged.title_for("original"), "葬送のフリーレン - Episode 1")
        self.assertEqual(merged.title_for("english"), "Frieren - Episode 1")
        self.assertEqual(merged.cover_name, "https://cdn.jiten.moe/10/cover.jpg")

        # Client-side sorting works across all sort options.
        d_high = MediaDeck(deck_id=1, media_type=1, original_title="Zeta", coverage=90.0, difficulty=4.0)
        d_low = MediaDeck(deck_id=2, media_type=1, original_title="Alpha", coverage=40.0, difficulty=1.5)
        self.assertEqual([d.deck_id for d in sort_in_anki_decks([d_low, d_high], "totalCoverage", "original")], [1, 2])
        self.assertEqual([d.deck_id for d in sort_in_anki_decks([d_low, d_high], "title", "original")], [2, 1])
        self.assertEqual([d.deck_id for d in sort_in_anki_decks([d_low, d_high], "difficulty", "original")], [2, 1])

    def test_invalidate_other_tabs_marks_stale_and_persists(self) -> None:
        cache = ProfileCache(account_key_id="a")
        d = MediaDeck(deck_id=1, media_type=1, original_title="A", coverage=80.0)
        ts = "2026-12-12T10:00:00Z"
        cache.update_from_fetch(tab="in_anki", decks=[d], total_items=1, sort_by="totalCoverage", fetched_at=ts, today="2026-12-12")
        cache.update_from_fetch(tab="ongoing", decks=[d], total_items=1, sort_by="totalCoverage", fetched_at=ts, today="2026-12-12")
        cache.update_from_fetch(tab="planning", decks=[d], total_items=1, sort_by="totalCoverage", fetched_at=ts, today="2026-12-12")

        cache.invalidate_other_tabs(keep_tab="in_anki")
        reloaded = ProfileCache.from_dict(cache.to_dict())
        # Even with max_age_minutes=0 (manual-only), invalidated tabs are stale while keep_tab stays fresh.
        self.assertFalse(reloaded.is_tab_stale("in_anki", sort_by="totalCoverage", max_age_minutes=0))
        self.assertTrue(reloaded.is_tab_stale("ongoing", sort_by="totalCoverage", max_age_minutes=0))
        self.assertTrue(reloaded.is_tab_stale("planning", sort_by="totalCoverage", max_age_minutes=0))
        # Cached decks remain visible until the background refresh finishes.
        self.assertEqual(len(reloaded.tabs["ongoing"].decks), 1)

        # Refreshing ongoing clears its stale flag without touching planning.
        reloaded.update_from_fetch(tab="ongoing", decks=[d], total_items=1, sort_by="totalCoverage", fetched_at=ts, today="2026-12-12")
        self.assertFalse(reloaded.is_tab_stale("ongoing", sort_by="totalCoverage", max_age_minutes=0))
        self.assertTrue(reloaded.is_tab_stale("planning", sort_by="totalCoverage", max_age_minutes=0))

    def test_stale_unvisited_tab_does_not_leak_fake_7d_delta(self) -> None:
        cache = ProfileCache(account_key_id="a")
        d_ongoing = MediaDeck(deck_id=1, media_type=1, original_title="Ongoing", coverage=80.0)
        d_planning = MediaDeck(deck_id=2, media_type=1, original_title="Planning", coverage=60.0)

        # Day 1: user opens both Ongoing and Planning.
        cache.update_from_fetch(
            tab="ongoing",
            decks=[d_ongoing],
            total_items=1,
            sort_by="totalCoverage",
            fetched_at="2026-12-01T10:00:00Z",
            today="2026-12-01",
        )
        cache.update_from_fetch(
            tab="planning",
            decks=[d_planning],
            total_items=1,
            sort_by="totalCoverage",
            fetched_at="2026-12-01T10:05:00Z",
            today="2026-12-01",
        )

        # Day 10: user checks Ongoing (Planning hasn't been touched in 9 days).
        d_ongoing_10 = MediaDeck(deck_id=1, media_type=1, original_title="Ongoing", coverage=82.0)
        cache.update_from_fetch(
            tab="ongoing",
            decks=[d_ongoing_10],
            total_items=1,
            sort_by="totalCoverage",
            fetched_at="2026-12-10T10:00:00Z",
            today="2026-12-10",
        )
        self.assertNotIn("2", cache.history["2026-12-10"].decks)

        # Day 12: user finally opens Planning again (11 days later -> outside 7d window).
        d_planning_12 = MediaDeck(deck_id=2, media_type=1, original_title="Planning", coverage=70.0)
        cache.update_from_fetch(
            tab="planning",
            decks=[d_planning_12],
            total_items=1,
            sort_by="totalCoverage",
            fetched_at="2026-12-12T10:00:00Z",
            today="2026-12-12",
        )
        self.assertIsNone(cache.deck_week_delta(d_planning_12, today="2026-12-12"))
        self.assertEqual(cache.deck_delta(d_planning_12, today="2026-12-12"), 0.0)

    def test_in_anki_fetch_uses_deck_ids_batch_and_falls_back_cleanly(self) -> None:
        from jiten_suite.client import DeckDetailPage, JitenError
        from jiten_suite.coverage.controller import CoverageController

        top10 = MediaDeck(
            deck_id=10,
            media_type=1,
            original_title="Top 10",
            coverage=70.0,
            readable_sentences=60.0,
            i_plus_one_sentences=15.0,
            unique_word_count=1000,
        )
        top20 = MediaDeck(
            deck_id=20,
            media_type=1,
            original_title="Top 20",
            coverage=80.0,
            readable_sentences=75.0,
            i_plus_one_sentences=10.0,
            unique_word_count=2000,
        )
        sub30 = MediaDeck(deck_id=30, media_type=1, original_title="Ep 1", parent_deck_id=10, coverage=65.0)

        # 1) Happy path: batch gets top-level [10, 20] (with sentence stats), known subdeck 30 goes
        #    directly to deck_detail, deleted 999 omitted from batch -> 404 on deck_detail -> missing.
        class _Client:
            def __init__(self) -> None:
                self.batch_calls: list[list[int]] = []
                self.detail_calls: list[int] = []
                self.sentence_calls: list[int] = []

            def media_decks_by_ids(self, deck_ids: list[int]) -> dict[int, MediaDeck]:
                self.batch_calls.append(list(deck_ids))
                return {10: top10, 20: top20}

            def deck_detail(self, deck_id: int) -> DeckDetailPage:
                self.detail_calls.append(deck_id)
                if deck_id == 30:
                    return DeckDetailPage(
                        main_deck=sub30, parent_deck=top10, subdecks=[], total_items=0, page_size=1, offset=0
                    )
                raise JitenError("bad_request", "Not found", status=404)

            def deck_sentence_summary(self, deck_id: int) -> tuple[float, float] | None:
                self.sentence_calls.append(deck_id)
                return (55.0, 12.0)

        client = _Client()
        page, missing = CoverageController._fetch_in_anki_page(
            client,
            [10, 20, 30, 999],
            sort_by="totalCoverage",
            title_language="original",
            known_subdeck_ids={30},
        )
        self.assertEqual(client.batch_calls, [[10, 20, 999]])
        self.assertEqual(sorted(client.detail_calls), [30, 999])
        self.assertEqual(missing, {999})
        self.assertEqual([d.deck_id for d in page.decks], [20, 10, 30])
        # Top-level decks already carry sentence stats from batch -> only subdeck 30 needs /sentence-summary!
        enriched, forbidden = CoverageController._fetch_in_anki_sentences(
            client, page.decks, limit=10, pinned_deck_ids=[]
        )
        self.assertFalse(forbidden)
        self.assertEqual(client.sentence_calls, [30])
        self.assertEqual(next(d for d in enriched if d.deck_id == 30).readable_sentences, 55.0)

        # 2) Batch 500 error falls back to per-deck deck_detail cleanly.
        class _FallbackClient(_Client):
            def media_decks_by_ids(self, deck_ids: list[int]) -> dict[int, MediaDeck]:
                self.batch_calls.append(list(deck_ids))
                raise JitenError("server", "500 on deckIds", status=500)

            def deck_detail(self, deck_id: int) -> DeckDetailPage:
                self.detail_calls.append(deck_id)
                return DeckDetailPage(
                    main_deck=top10 if deck_id == 10 else top20,
                    parent_deck=None,
                    subdecks=[],
                    total_items=0,
                    page_size=1,
                    offset=0,
                )

        fb_client = _FallbackClient()
        fb_page, fb_missing = CoverageController._fetch_in_anki_page(
            fb_client, [10, 20], sort_by="totalCoverage", title_language="original"
        )
        self.assertEqual(fb_client.batch_calls, [[10, 20]])
        self.assertEqual(sorted(fb_client.detail_calls), [10, 20])
        self.assertEqual(fb_missing, set())
        self.assertEqual({d.deck_id for d in fb_page.decks}, {10, 20})

        # 3) Batch 429 rate-limit and 503 overload errors do NOT hammer fallback deck_detail calls.
        for err_kind, err_status in (("rate_limited", 429), ("server", 503)):
            class _StopClient(_Client):
                def media_decks_by_ids(self, deck_ids: list[int]) -> dict[int, MediaDeck]:
                    raise JitenError(err_kind, "Stop", status=err_status)

            stop_client = _StopClient()
            with self.assertRaises(JitenError) as ctx:
                CoverageController._fetch_in_anki_page(
                    stop_client, [10, 20], sort_by="totalCoverage", title_language="original"
                )
            self.assertEqual(ctx.exception.status, err_status)
            self.assertEqual(stop_client.detail_calls, [])


if __name__ == "__main__":
    unittest.main()
