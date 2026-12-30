"""Tests for the pure HTML/CSS Deck Browser Coverage widget renderer."""

from __future__ import annotations

import unittest

from jiten_suite.client import KnownWordAmounts, MediaDeck
from jiten_suite.coverage.cache import CacheError, ProfileCache
from jiten_suite.coverage.render import (
    format_pct_delta,
    format_relative_time,
    ordered_decks,
    place_in_stats,
    render_widget,
    render_widget_inner,
)
from jiten_suite.settings import CoverageSettings, Settings


class CoverageRenderTests(unittest.TestCase):
    def test_unconfigured_shows_setup_prompt(self) -> None:
        html_out = render_widget(Settings(api_key=""), ProfileCache(), active_tab="ongoing")
        self.assertIn("Add your Jiten API key", html_out)
        self.assertIn("pycmd('jiten_cov:settings')", html_out)

    def test_renders_known_strip_decks_deltas_and_escapes_html(self) -> None:
        settings = Settings(
            api_key="k",
            title_language="original",
            coverage=CoverageSettings(
                max_decks=2,
                show_known_words=True,
                show_daily_delta=True,
                show_unique_coverage=True,
                show_sentence_stats=True,
            ),
        )
        cache = ProfileCache(account_key_id=settings.account_key_id)
        d1 = MediaDeck(
            deck_id=101,
            media_type=1,
            original_title='<script>alert("x")</script>',
            coverage=80.0,
            young_coverage=5.0,
            unique_coverage=60.0,
            young_unique_coverage=4.0,
            readable_sentences=65.4,
            i_plus_one_sentences=15.0,
            word_count=1000,
        )
        d2 = MediaDeck(deck_id=102, media_type=4, original_title="Novel 2", coverage=70.0, young_coverage=2.0)
        d3 = MediaDeck(deck_id=103, media_type=9, original_title="Manga 3", coverage=90.0, young_coverage=1.0)
        k1 = KnownWordAmounts(young=100, mature=900, mastered=200)

        cache.update_from_fetch(
            tab="ongoing",
            decks=[d1, d2, d3],
            total_items=3,
            sort_by="totalCoverage",
            known_words=k1,
            fetched_at="2026-12-12T10:00:00Z",
            today="2026-12-12",
        )
        d1_up = MediaDeck(
            deck_id=101,
            media_type=1,
            original_title='<script>alert("x")</script>',
            coverage=80.5,
            young_coverage=5.0,
            unique_coverage=60.0,
            young_unique_coverage=4.0,
            readable_sentences=65.4,
            i_plus_one_sentences=15.0,
            word_count=1000,
        )
        k2 = KnownWordAmounts(young=105, mature=900, mastered=200)
        cache.update_from_fetch(
            tab="ongoing",
            decks=[d1_up, d2, d3],
            total_items=3,
            sort_by="totalCoverage",
            known_words=k2,
            fetched_at="2026-12-12T10:05:00Z",
            today="2026-12-12",
        )

        out = render_widget(
            settings,
            cache,
            active_tab="ongoing",
            expanded=False,
            now=1797069900.0 + 300,
            today="2026-12-12",
        )
        self.assertNotIn("<script>", out)
        self.assertIn("&lt;script&gt;", out)
        self.assertIn("1,205 known", out)
        self.assertIn("+5", out)
        self.assertIn("85.5%", out)
        self.assertIn('title="Today">+0.5%</span>', out)
        self.assertNotIn("+0.5% 7d", out)
        self.assertIn("Unique", out)
        self.assertIn("Sentences", out)
        self.assertIn("65%", out)
        self.assertIn("Show all 3", out)
        self.assertNotIn("Manga 3", out)
        self.assertIn("pycmd('jiten_cov:open:101')", out)

        out_expanded = render_widget(settings, cache, active_tab="ongoing", expanded=True, today="2026-12-12")
        self.assertIn("Manga 3", out_expanded)
        self.assertIn("Show fewer", out_expanded)

    def test_minimal_row_tooltip_and_pinning(self) -> None:
        settings = Settings(api_key="k", coverage=CoverageSettings(max_decks=2, pinned_deck_ids=[103]))
        cache = ProfileCache(account_key_id=settings.account_key_id)
        d1 = MediaDeck(deck_id=101, media_type=7, original_title="First", coverage=90.0, word_count=1000)
        d2 = MediaDeck(deck_id=102, media_type=4, original_title="Second", coverage=85.0, word_count=2000)
        d3 = MediaDeck(deck_id=103, media_type=9, original_title="Pinned Manga", coverage=60.0, word_count=500)
        cache.update_from_fetch(tab="planning", decks=[d1, d2, d3], total_items=3, sort_by="totalCoverage")

        ranked = ordered_decks([d1, d2, d3], [103])
        self.assertEqual([d.deck_id for d in ranked], [103, 101, 102])

        out = render_widget(settings, cache, active_tab="planning", expanded=False)
        self.assertIn("Pinned Manga", out)
        self.assertIn("First", out)
        self.assertIn(">VN<", out)
        self.assertNotIn("Second", out)
        self.assertIn("is-pinned", out)
        self.assertIn("pycmd('jiten_cov:pin:103')", out)
        self.assertIn('title="Pinned Manga (Manga)\nClick to open on jiten.moe"', out)
        self.assertIn('id="jcov-root"', out)
        inner = render_widget_inner(settings, cache, active_tab="planning", expanded=False)
        self.assertNotIn("<style", inner)
        self.assertIn("Pinned Manga", inner)
        self.assertIn('<a href="#" class="jcov-link"', out)
        self.assertIn('class="jcov-sort-btn"', out)
        self.assertIn("jcov-sort-menu", out)
        self.assertIn("pycmd('jiten_cov:sort:totalCoverage')", out)
        self.assertIn("pycmd('jiten_cov:toggle_sort_order')", out)
        self.assertIn("<span>Coverage</span>", out)

    def test_enabled_tabs_filtering_and_clean_known_tooltip(self) -> None:
        settings = Settings(
            api_key="k",
            coverage=CoverageSettings(enabled_tabs=["ongoing", "paused", "completed"], default_tab="paused"),
        )
        cache = ProfileCache(
            account_key_id=settings.account_key_id,
            known_words=KnownWordAmounts(
                young=10,
                mature=200,
                mastered=50,
                word_set_mastered=99,
                derivation_covered=40,
                blacklisted=12,
            ),
        )
        out = render_widget(settings, cache, active_tab="paused")
        self.assertIn("Ongoing", out)
        self.assertIn("Paused", out)
        self.assertIn("Completed", out)
        self.assertNotIn("Planning", out)
        self.assertNotIn("Favourites", out)
        self.assertIn("359 known", out)
        self.assertIn("149 mastered", out)
        self.assertIn("99 from word sets", out)

    def test_tiny_daily_and_weekly_deltas_and_load_more(self) -> None:
        self.assertEqual(format_pct_delta(0.04), "+0.04%")
        self.assertEqual(format_pct_delta(0.45), "+0.5%")
        self.assertEqual(format_pct_delta(-0.02), "-0.02%")

        settings = Settings(api_key="k", coverage=CoverageSettings(max_decks=1, show_daily_delta=True))
        cache = ProfileCache(account_key_id=settings.account_key_id)
        d_day1 = MediaDeck(deck_id=1, media_type=4, original_title="Novel", coverage=70.0)
        d_day2 = MediaDeck(deck_id=1, media_type=4, original_title="Novel", coverage=70.6)
        d_day2_later = MediaDeck(deck_id=1, media_type=4, original_title="Novel", coverage=70.64)
        d_other = MediaDeck(deck_id=2, media_type=1, original_title="Anime", coverage=80.0)

        cache.update_from_fetch(
            tab="planning",
            decks=[d_day1, d_other],
            total_items=74,
            sort_by="totalCoverage",
            known_words=KnownWordAmounts(mature=1000),
            today="2026-12-06",
        )
        cache.update_from_fetch(
            tab="planning",
            decks=[d_day2, d_other],
            total_items=74,
            sort_by="totalCoverage",
            known_words=KnownWordAmounts(mature=1050),
            today="2026-12-11",
        )
        cache.update_from_fetch(
            tab="planning",
            decks=[d_day2_later, d_other],
            total_items=74,
            sort_by="totalCoverage",
            known_words=KnownWordAmounts(mature=1062),
            today="2026-12-12",
        )

        collapsed = render_widget(settings, cache, active_tab="planning", expanded=False, today="2026-12-12")
        self.assertIn("Show more (1 of 74)", collapsed)
        self.assertNotIn("+0.04%", collapsed)
        self.assertIn(">+0.6% 6d</span>", collapsed)
        self.assertIn("+12", collapsed)
        self.assertIn(">+62 6d</span>", collapsed)

        # Full 7-day baseline shows 7d.
        cache.history["2026-12-05"] = cache.history["2026-12-06"]
        full_week = render_widget(settings, cache, active_tab="planning", expanded=False, today="2026-12-12")
        self.assertIn(">+0.6% 7d</span>", full_week)
        self.assertIn(">+62 7d</span>", full_week)

        expanded = render_widget(settings, cache, active_tab="planning", expanded=True, today="2026-12-12")
        self.assertIn("Load more (2 of 74)", expanded)
        self.assertIn("pycmd('jiten_cov:load_more')", expanded)
        self.assertIn("Show fewer", expanded)

        # Stepping visible_limit by +10 shows 15 of 25 cached decks before Load more.
        settings25 = Settings(api_key="k", coverage=CoverageSettings(max_decks=5))
        cache25 = ProfileCache(account_key_id=settings25.account_key_id)
        decks25 = [MediaDeck(deck_id=i, media_type=1, original_title=f"Show {i}", coverage=90.0 - i) for i in range(1, 26)]
        cache25.update_from_fetch(tab="planning", decks=decks25, total_items=60, sort_by="totalCoverage", today="2026-12-12")
        step0 = render_widget(settings25, cache25, active_tab="planning", visible_limit=5, today="2026-12-12")
        self.assertIn("Show more (5 of 60)", step0)
        self.assertNotIn("Show fewer", step0)
        step1 = render_widget(settings25, cache25, active_tab="planning", visible_limit=15, today="2026-12-12")
        self.assertIn("Show more (15 of 60)", step1)
        self.assertIn("Show 15", step1)
        self.assertNotIn("Show 16", step1)
        self.assertIn("Show fewer", step1)
        step2 = render_widget(settings25, cache25, active_tab="planning", visible_limit=25, today="2026-12-12")
        self.assertIn("Load more (25 of 60)", step2)
        self.assertIn("Show fewer", step2)

    def test_place_in_stats_keeps_studied_line_first(self) -> None:
        studied = "<br>Studied 42 cards today"
        heatmap = '<style>.hm{}</style><div id="review-heatmap">HM</div>'
        widget = '<div id="jcov-root">JC</div>'

        self.assertEqual(place_in_stats(studied + heatmap, widget, "below"), studied + heatmap + widget)
        self.assertEqual(place_in_stats(studied + heatmap, widget, "above"), studied + widget + heatmap)
        self.assertEqual(place_in_stats(studied, widget, "above"), studied + widget)

        styled_studied = '<style>.s{}</style><div id="today-stats">Studied 42 cards today</div>'
        self.assertEqual(place_in_stats(styled_studied + heatmap, widget, "above"), styled_studied + widget + heatmap)
        self.assertEqual(place_in_stats(styled_studied, widget, "above"), styled_studied + widget)

        # Must not splice inside another add-on's <script> tag or inside a wrapper <div>,
        # and must place before top-level add-on wrapper <div>s even without an id attribute.
        script_addon = studied + '<script>var s = "<div id=\\"x\\"></div>";</script><div id="hm">HM</div>'
        placed = place_in_stats(script_addon, widget, "above")
        self.assertIn('<script>var s = "<div id=\\"x\\"></div>";</script>' + widget + '<div id="hm">HM</div>', placed)

        nested_addon = studied + '<div class="wrap"><div id="inner">IN</div></div>'
        self.assertEqual(place_in_stats(nested_addon, widget, "above"), studied + widget + '<div class="wrap"><div id="inner">IN</div></div>')

        # Anki 26.11 wraps the Studied today line in <div id="studiedToday">; keep that first.
        anki26_studied = '<div id="studiedToday"><span>Studied 42 cards today</span></div>'
        class_heatmap = '<div class="review-heatmap"><div id="hm">HM</div></div>'
        self.assertEqual(
            place_in_stats(anki26_studied + class_heatmap, widget, "above"),
            anki26_studied + widget + class_heatmap,
        )
        self.assertEqual(
            place_in_stats(anki26_studied + class_heatmap, widget, "below"),
            anki26_studied + class_heatmap + widget,
        )

        # Must ignore HTML comments before other add-on blocks
        comment_and_div = studied + '<!-- <div id="fake"></div> --><div data-id="1">D</div><div id="real">R</div>'
        placed_real = place_in_stats(comment_and_div, widget, "above")
        self.assertEqual(placed_real, studied + '<!-- <div id="fake"></div> -->' + widget + '<div data-id="1">D</div><div id="real">R</div>')

    def test_row_keyboard_handler_ignores_nested_buttons_and_forces_ltr(self) -> None:
        settings = Settings(api_key="k")
        cache = ProfileCache(account_key_id=settings.account_key_id)
        d1 = MediaDeck(deck_id=1, media_type=1, original_title="Anime")
        cache.update_from_fetch(tab="ongoing", decks=[d1], total_items=1, sort_by="totalCoverage")
        out = render_widget(settings, cache, active_tab="ongoing")
        self.assertIn("if(event.target.closest('button,a'))return;", out)
        self.assertIn("direction: ltr;", out)

    def test_thumbnails_only_accept_data_image_uris(self) -> None:
        settings = Settings(api_key="k", coverage=CoverageSettings(show_thumbnails=True))
        cache = ProfileCache(account_key_id=settings.account_key_id)
        d1 = MediaDeck(deck_id=1, media_type=1, original_title="Safe", cover_name="ok")
        d2 = MediaDeck(deck_id=2, media_type=4, original_title="Blocked", cover_name="bad")
        cache.update_from_fetch(tab="ongoing", decks=[d1, d2], total_items=2, sort_by="totalCoverage")

        def lookup(name: str) -> str | None:
            if name == "ok":
                return "data:image/jpeg;base64,AAAA"
            return "https://evil.example/track.png"

        out = render_widget(settings, cache, active_tab="ongoing", cover_uri_for=lookup)
        self.assertIn('src="data:image/jpeg;base64,AAAA"', out)
        self.assertNotIn("evil.example", out)
        self.assertIn("jcov-thumb-ph", out)

    def test_collapsed_and_error_states(self) -> None:
        settings = Settings(api_key="k", coverage=CoverageSettings(collapsed=True))
        cache = ProfileCache(
            account_key_id=settings.account_key_id,
            known_words=KnownWordAmounts(young=10, mature=20, mastered=30),
        )
        collapsed_out = render_widget(settings, cache, active_tab="ongoing")
        self.assertIn("60 known", collapsed_out)
        self.assertNotIn('<div class="jcov-body">', collapsed_out)

        settings.coverage.collapsed = False
        cache.last_error = CacheError(kind="network", message="Couldn't reach <host>", at="2026-12-12T10:00:00Z")
        err_out = render_widget(settings, cache, active_tab="ongoing")
        self.assertIn("Couldn&#x27;t reach &lt;host&gt;", err_out)

    def test_relative_time_formatting(self) -> None:
        base = 1797069600.0
        self.assertEqual(format_relative_time(None), "Never updated")
        self.assertEqual(format_relative_time("2026-12-12T10:00:00Z", now=base + 20), "Updated just now")
        self.assertEqual(format_relative_time("2026-12-12T10:00:00Z", now=base + 480), "Updated 8m ago")
        self.assertEqual(format_relative_time("2026-12-12T10:00:00Z", now=base + 7200), "Updated 2h ago")
        self.assertEqual(format_relative_time("2026-12-12T10:00:00Z", now=base + 172800), "Updated 2d ago")

    def test_in_anki_tab_visibility_and_anki_tooltip(self) -> None:
        settings = Settings(api_key="k")
        cache = ProfileCache(account_key_id=settings.account_key_id)
        d = MediaDeck(deck_id=77, media_type=1, original_title="Spongebob - Volume 1", coverage=62.0)
        cache.update_from_fetch(tab="in_anki", decks=[d], total_items=1, sort_by="totalCoverage")

        # Without imported decks, the "In Anki" tab is hidden from the tab bar.
        no_imports = render_widget(settings, cache, active_tab="ongoing", has_in_anki=False)
        self.assertNotIn("In Anki", no_imports)
        self.assertIn("Ongoing", no_imports)

        # With imported decks, "In Anki" appears and shows the Anki deck name in tooltip, clicking opens Jiten.
        with_imports = render_widget(
            settings,
            cache,
            active_tab="in_anki",
            has_in_anki=True,
            anki_names={77: "Jiten::Spongebob - Volume 1"},
        )
        self.assertIn("In Anki", with_imports)
        self.assertIn("Anki deck: Jiten::Spongebob - Volume 1", with_imports)
        self.assertIn("pycmd('jiten_cov:open:77')", with_imports)

    def test_negative_deltas_are_hidden(self) -> None:
        settings = Settings(
            api_key="k",
            coverage=CoverageSettings(show_known_words=True, show_daily_delta=True),
        )
        cache = ProfileCache(account_key_id=settings.account_key_id)
        d1 = MediaDeck(deck_id=10, media_type=1, original_title="Anime", coverage=80.0)
        d2 = MediaDeck(deck_id=10, media_type=1, original_title="Anime", coverage=78.5)
        cache.update_from_fetch(
            tab="ongoing",
            decks=[d1],
            total_items=1,
            sort_by="totalCoverage",
            known_words=KnownWordAmounts(mature=500),
            today="2026-12-12",
        )
        cache.update_from_fetch(
            tab="ongoing",
            decks=[d2],
            total_items=1,
            sort_by="totalCoverage",
            known_words=KnownWordAmounts(mature=485),
            today="2026-12-12",
        )
        out = render_widget(settings, cache, active_tab="ongoing", today="2026-12-12")
        self.assertIn("485 known", out)
        self.assertIn("78.5%", out)
        self.assertNotIn("-15", out)
        self.assertNotIn("-1.5%", out)
        self.assertNotIn("jcov-delta-down", out)

    def test_sort_popdown_menu_and_invert_order(self) -> None:
        settings = Settings(
            api_key="k",
            coverage=CoverageSettings(sort_by="totalCoverage", sort_order="desc"),
        )
        cache = ProfileCache(account_key_id=settings.account_key_id)
        d1 = MediaDeck(deck_id=1, media_type=1, original_title="Alpha", coverage=40.0, difficulty=1.5)
        d2 = MediaDeck(deck_id=2, media_type=1, original_title="Beta", coverage=80.0, difficulty=4.0)
        cache.update_from_fetch(tab="ongoing", decks=[d2, d1], total_items=2, sort_by="totalCoverage", sort_order="desc")

        out = render_widget(settings, cache, active_tab="ongoing")
        self.assertIn("jcov-sort-menu", out)
        self.assertIn("pycmd('jiten_cov:sort:difficulty')", out)
        self.assertIn("pycmd('jiten_cov:toggle_sort_order')", out)
        self.assertIn('title="Descending"', out)

        settings.coverage.sort_order = "asc"
        out_asc = render_widget(settings, cache, active_tab="ongoing")
        self.assertIn('title="Ascending"', out_asc)

        # Cache becomes stale when sort_order changes on a server tab.
        self.assertTrue(
            cache.is_tab_stale("ongoing", sort_by="totalCoverage", sort_order="asc", max_age_minutes=60)
        )
        self.assertFalse(
            cache.is_tab_stale("ongoing", sort_by="totalCoverage", sort_order="desc", max_age_minutes=60)
        )

        # Client-side 'In Anki' sorting respects asc & desc for every sort key.
        from jiten_suite.coverage.controller import sort_in_anki_decks

        self.assertEqual([d.deck_id for d in sort_in_anki_decks([d1, d2], "totalCoverage", "original", "desc")], [2, 1])
        self.assertEqual([d.deck_id for d in sort_in_anki_decks([d1, d2], "totalCoverage", "original", "asc")], [1, 2])
        self.assertEqual([d.deck_id for d in sort_in_anki_decks([d1, d2], "title", "original", "asc")], [1, 2])
        self.assertEqual([d.deck_id for d in sort_in_anki_decks([d1, d2], "title", "original", "desc")], [2, 1])
        self.assertEqual([d.deck_id for d in sort_in_anki_decks([d1, d2], "difficulty", "original", "asc")], [1, 2])
        self.assertEqual([d.deck_id for d in sort_in_anki_decks([d1, d2], "difficulty", "original", "desc")], [2, 1])

    def test_width_classes_and_header_cycle_button(self) -> None:
        cache = ProfileCache(account_key_id=Settings(api_key="k").account_key_id)
        d1 = MediaDeck(deck_id=1, media_type=1, original_title="Alpha", coverage=40.0)
        cache.update_from_fetch(tab="ongoing", decks=[d1], total_items=1, sort_by="totalCoverage")

        for width, label in (("narrow", "Narrow"), ("medium", "Medium")):
            settings = Settings(api_key="k", coverage=CoverageSettings(width=width))
            out = render_widget(settings, cache, active_tab="ongoing")
            self.assertIn(f'class="jcov-panel jcov-w-{width} jcov-three-tabs"', out)
            self.assertIn("pycmd('jiten_cov:cycle_width')", out)
            self.assertIn(f'title="Width: {label}"', out)

        collapsed = Settings(api_key="k", coverage=CoverageSettings(width="narrow", collapsed=True))
        collapsed_out = render_widget(collapsed, cache, active_tab="ongoing")
        self.assertIn('class="jcov-panel jcov-w-narrow"', collapsed_out)
        self.assertNotIn("jiten_cov:cycle_width", collapsed_out)

    def test_live_preview_redraws_and_reverts(self) -> None:
        import tempfile
        from types import SimpleNamespace
        from jiten_suite.coverage.cache import CacheStore
        from jiten_suite.coverage.controller import CoverageController
        from jiten_suite.covers import CoverCache

        with tempfile.TemporaryDirectory() as tmp:
            store = CacheStore(tmp)
            covers = CoverCache(tmp)
            saved = Settings(api_key="k", setup_done=True, coverage=CoverageSettings(enabled=True, show_known_words=True))
            cache = ProfileCache(account_key_id=saved.account_key_id, known_words=KnownWordAmounts(mature=10, young=5))
            cache.update_from_fetch(
                tab="ongoing",
                decks=[MediaDeck(deck_id=1, media_type=1, original_title="Alpha", coverage=40.0)],
                total_items=1,
                sort_by="totalCoverage",
            )
            store.save("User 1", cache)

            evals: list[str] = []
            refreshes: list[bool] = []
            web = SimpleNamespace(eval=lambda js: evals.append(js))
            db = SimpleNamespace(web=web, refresh=lambda: refreshes.append(True))
            mw = SimpleNamespace(state="deckBrowser", deckBrowser=db)

            ctrl = CoverageController(
                mw=mw,
                cache_store=store,
                cover_cache=covers,
                get_settings=lambda: saved,
                save_settings=lambda _s: None,
                get_profile_name=lambda: "User 1",
                get_profile_gen=lambda: 1,
                anki_closing=lambda: False,
                open_settings=lambda: None,
                notify=lambda *_a: None,
                schedule=lambda *_a: None,
                run_background=lambda *_a: (_ for _ in ()).throw(AssertionError("no network")),
                on_status_changed=lambda: None,
            )

            # In-place display toggle previews via JS eval without full deckBrowser refresh or network.
            draft = Settings.from_config(saved.to_config())
            draft.coverage.show_known_words = False
            ctrl.set_preview_settings(draft)
            self.assertEqual(len(evals), 1)
            self.assertNotIn("15 known", evals[-1])
            self.assertEqual(refreshes, [])

            # Position change triggers full refresh to move above/below other widgets.
            draft2 = Settings.from_config(draft.to_config())
            draft2.coverage.position = "below"
            ctrl.set_preview_settings(draft2)
            self.assertEqual(len(refreshes), 1)

            # Clearing preview reverts back to saved position & Known Words visible.
            ctrl.set_preview_settings(None)
            self.assertEqual(len(refreshes), 2)
            self.assertEqual(ctrl._render_settings().coverage.position, "above")
            self.assertTrue(ctrl._render_settings().coverage.show_known_words)

    def test_deck_detail_null_data_raises_404(self) -> None:
        from unittest.mock import patch
        from jiten_suite.client import JitenClient, JitenError

        client = JitenClient("http://localhost:5000", "ak_test")
        with patch.object(client, "_request", return_value={"data": None, "totalItems": 0}):
            with self.assertRaises(JitenError) as ctx:
                client.deck_detail(99999)
        self.assertEqual(ctx.exception.status, 404)

    def test_update_all_includes_fallback_cached_updates(self) -> None:
        import tempfile
        from types import SimpleNamespace
        from jiten_suite.coverage.cache import CacheStore
        from jiten_suite.coverage.controller import CoverageController
        from jiten_suite.covers import CoverCache
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore

        with tempfile.TemporaryDirectory() as tmp:
            store = CacheStore(tmp)
            covers = CoverCache(tmp)
            imp_store = ImportedDeckStore(tmp)
            link = ImportedDeckLink(
                jiten_deck_id=77,
                anki_deck_id=10,
                anki_deck_name="Frieren",
                jiten_unique_word_count=100,
                jiten_children_count=0,
                download_payload={"format": 1},
            )
            imp_store.save("User 1", [link])
            imp_store.save_update_cache("User 1", 1000.0, {77: (125, 0)})

            saved = Settings(api_key="ak_test", setup_done=True)
            db = SimpleNamespace()
            mw = SimpleNamespace(
                state="deckBrowser",
                deckBrowser=db,
                col=SimpleNamespace(decks=SimpleNamespace(get=lambda did, default=False: {"id": did, "name": "Frieren"})),
            )
            received: list[list[tuple[int, MediaDeck]]] = []
            ctrl = CoverageController(
                mw=mw,
                cache_store=store,
                cover_cache=covers,
                get_settings=lambda: saved,
                save_settings=lambda _s: None,
                get_profile_name=lambda: "User 1",
                get_profile_gen=lambda: 1,
                anki_closing=lambda: False,
                open_settings=lambda: None,
                notify=lambda *_a: None,
                schedule=lambda *_a: None,
                run_background=lambda *_a: None,
                on_status_changed=lambda: None,
                imported_store=imp_store,
                on_update_all_decks=lambda targets: received.append(targets),
            )
            ctrl.on_js_message((False, None), "jiten_cov:update_all", db)
            self.assertEqual(len(received), 1)
            self.assertEqual([did for did, _d in received[0]], [77])
            self.assertEqual(received[0][0][1].unique_word_count, 125)

    def test_decks_shown_above_25_loads_that_many(self) -> None:
        import os
        import tempfile
        from types import SimpleNamespace
        from unittest import mock

        from jiten_suite.client import DeckPage
        from jiten_suite.coverage.cache import CacheStore
        from jiten_suite.coverage.controller import CoverageController
        from jiten_suite.covers import CoverCache

        with tempfile.TemporaryDirectory() as tmpdir:
            store = CacheStore(os.path.join(tmpdir, "cache"))
            saved = Settings(api_key="ak_x", setup_done=True)
            saved.coverage.default_tab = "ongoing"
            saved.coverage.show_thumbnails = False
            limits: list[int] = []

            class FakeClient:
                def __init__(self, *_a, **_k) -> None:
                    pass

                def media_decks(self, *, limit, **_k):
                    limits.append(limit)
                    decks = [MediaDeck(deck_id=i, media_type=1, original_title=f"D{i}") for i in range(1, limit + 1)]
                    return DeckPage(decks=decks, total_items=60, page_size=limit, offset=0)

                def known_word_amounts(self):
                    return None

            ctrl = CoverageController(
                mw=SimpleNamespace(state="review", col=None),
                cache_store=store,
                cover_cache=CoverCache(os.path.join(tmpdir, "covers")),
                get_settings=lambda: saved,
                save_settings=lambda _s: None,
                get_profile_name=lambda: "User 1",
                get_profile_gen=lambda: 1,
                anki_closing=lambda: False,
                open_settings=lambda: None,
                notify=lambda *_a: None,
                schedule=lambda *_a: None,
                run_background=lambda work, ok, _fail: ok(work()),
                on_status_changed=lambda: None,
            )
            with mock.patch("jiten_suite.coverage.controller.JitenClient", FakeClient):
                ctrl.refresh(force=True)
                self.assertEqual(limits, [25])
                for shown, expected in ((20, [25]), (40, [25, 40]), (50, [25, 40, 50])):
                    previous = Settings.from_config(saved.to_config())
                    saved.coverage.max_decks = shown
                    ctrl.on_settings_saved(previous, saved)
                    self.assertEqual(limits, expected)
                # Expanding the list never asks for more than Jiten sends at once.
                ctrl._extra_visible = 30
                ctrl.refresh(force=True)
                self.assertEqual(limits[-1], 50)

    def test_in_anki_sentence_summary_enrichment_skips_manga_and_stops_on_403(self) -> None:
        from jiten_suite.client import JitenClient, JitenError
        from jiten_suite.coverage.controller import CoverageController

        # 1. JitenClient.deck_sentence_summary parsing
        client = JitenClient("https://api.jiten.moe", "ak_test")
        client._request = lambda *_a, **_k: {"hasData": True, "total": 1000, "readable": 625, "oneUnknown": 150}
        self.assertEqual(client.deck_sentence_summary(10), (62.5, 15.0))
        client._request = lambda *_a, **_k: {"hasData": False, "total": 0, "readable": 0, "oneUnknown": 0}
        self.assertIsNone(client.deck_sentence_summary(10))

        # 2. _fetch_in_anki_sentences skips Manga (media_type=9), reuses cache, and fetches Anime (1) & Novel (4)
        calls: list[int] = []

        class _FakeClient:
            def deck_sentence_summary(self, did: int):
                calls.append(did)
                return (70.0, 12.5) if did == 1 else (55.0, 20.0)

        decks = [
            MediaDeck(deck_id=1, media_type=1, original_title="Anime Deck", coverage=80.0),
            MediaDeck(deck_id=2, media_type=9, original_title="Manga Deck", coverage=75.0),
            MediaDeck(deck_id=3, media_type=4, original_title="Cached Novel", coverage=60.0),
            MediaDeck(deck_id=4, media_type=4, original_title="Novel Deck", coverage=50.0),
        ]
        enriched, forbidden = CoverageController._fetch_in_anki_sentences(
            _FakeClient(),
            decks,
            limit=10,
            pinned_deck_ids=[],
            cached_sentences={3: (42.0, 18.0)},
        )
        self.assertFalse(forbidden)
        self.assertEqual(sorted(calls), [1, 4])
        by_id = {d.deck_id: d for d in enriched}
        self.assertEqual((by_id[1].readable_sentences, by_id[1].i_plus_one_sentences), (70.0, 12.5))
        self.assertIsNone(by_id[2].readable_sentences)
        self.assertEqual((by_id[3].readable_sentences, by_id[3].i_plus_one_sentences), (42.0, 18.0))
        self.assertEqual((by_id[4].readable_sentences, by_id[4].i_plus_one_sentences), (55.0, 20.0))

        # 3. Single 403 probe stops immediately for non-Jiten+ users
        probe_calls: list[int] = []

        class _ForbiddenClient:
            def deck_sentence_summary(self, did: int):
                probe_calls.append(did)
                raise JitenError("auth", "Jiten+ required", status=403)

        enriched_403, forbidden_403 = CoverageController._fetch_in_anki_sentences(
            _ForbiddenClient(),
            [decks[0], decks[3]],
            limit=10,
            pinned_deck_ids=[],
        )
        self.assertTrue(forbidden_403)
        self.assertEqual(probe_calls, [1])
        self.assertIsNone(enriched_403[0].readable_sentences)


if __name__ == "__main__":
    unittest.main()
