"""Runtime controller for the Jiten Coverage Deck Browser module."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any, Callable

from ..client import (
    DeckPage,
    JitenClient,
    JitenError,
    KnownWordAmounts,
    MediaDeck,
    address_problem,
    fetch_media_decks_batch,
    join_titles,
    resolve_cover_url,
)
from ..covers import CoverCache
from ..imported_decks import ImportedDeckLink, ImportedDeckStore
from ..qt_helpers import open_url_safely
from ..settings import (
    MAX_MAX_DECKS,
    VALID_SORT_BY,
    VALID_WIDTHS,
    Settings,
    default_sort_order,
    normalize_sort_order,
    normalize_width,
)
from .cache import CacheError, CacheStore, ProfileCache, TabCache, utc_now_iso
from .render import format_relative_time, ordered_decks, place_in_stats, render_widget, render_widget_inner

REVIEW_REFRESH_COOLDOWN_SECONDS = 120.0
MANUAL_REFRESH_COOLDOWN_SECONDS = 3.0
POST_REVIEW_DELAY_MS = 12_000
POST_SYNC_DELAY_MS = 5_000
STARTUP_DELAY_MS = 1_500
COVER_FETCH_WORKERS = 4
IN_ANKI_FETCH_WORKERS = 2
MAX_IN_ANKI_FETCH = 50
MAX_IN_ANKI_SENTENCE_FETCH = 15


def merge_parent_into_subdeck(main_deck: MediaDeck, parent_deck: MediaDeck | None) -> MediaDeck:
    """Combines parent media titles and cover into a subdeck so it reads clearly in 'In Anki'."""
    if parent_deck is None:
        return main_deck
    orig = join_titles(parent_deck.original_title, main_deck.original_title)
    romaji_base = parent_deck.romaji_title or parent_deck.original_title
    romaji_sub = main_deck.romaji_title or main_deck.original_title
    romaji = join_titles(romaji_base, romaji_sub)
    eng_base = parent_deck.english_title or parent_deck.romaji_title or parent_deck.original_title
    eng_sub = main_deck.english_title or main_deck.romaji_title or main_deck.original_title
    english = join_titles(eng_base, eng_sub)
    cover = main_deck.cover_name
    if not cover or cover == "nocover.jpg":
        cover = parent_deck.cover_name
    return replace(
        main_deck,
        original_title=orig,
        romaji_title=romaji,
        english_title=english,
        cover_name=cover,
    )


def sort_in_anki_decks(
    decks: list[MediaDeck],
    sort_by: str,
    title_language: str,
    sort_order: str = "",
) -> list[MediaDeck]:
    """Client-side sort for the 'In Anki' tab matching Jiten's server sort options."""
    order = normalize_sort_order(sort_order, sort_by)
    asc = order == "asc"
    if sort_by == "coverage":
        return sorted(
            decks,
            key=lambda d: (
                d.coverage if asc else -d.coverage,
                d.total_coverage if asc else -d.total_coverage,
                d.title_for(title_language).lower(),
            ),
        )
    if sort_by == "uTotalCoverage":
        return sorted(
            decks,
            key=lambda d: (
                d.total_unique_coverage if asc else -d.total_unique_coverage,
                d.total_coverage if asc else -d.total_coverage,
                d.title_for(title_language).lower(),
            ),
        )
    if sort_by == "title":
        return sorted(decks, key=lambda d: d.title_for(title_language).lower(), reverse=not asc)
    if sort_by == "difficulty":
        return sorted(
            decks,
            key=lambda d: (
                (d.difficulty if asc else -d.difficulty) if d.difficulty >= 0 else 999.0,
                d.title_for(title_language).lower(),
            ),
        )
    return sorted(
        decks,
        key=lambda d: (
            d.total_coverage if asc else -d.total_coverage,
            d.coverage if asc else -d.coverage,
            d.title_for(title_language).lower(),
        ),
    )


def visible_tabs_for(settings: Settings, has_in_anki: bool) -> list[str]:
    """Tabs currently shown in the widget (hides 'in_anki' when no imported decks exist)."""
    enabled = list(settings.coverage.enabled_tabs)
    filtered = [t for t in enabled if t != "in_anki" or has_in_anki]
    return filtered if filtered else enabled


def resolve_active_tab(settings: Settings, current_tab: str | None, has_in_anki: bool) -> str:
    """Prefer the current tab, then the configured default, Ongoing or the first visible tab."""
    visible = visible_tabs_for(settings, has_in_anki)
    if current_tab in visible:
        return current_tab
    if settings.coverage.default_tab in visible:
        return settings.coverage.default_tab
    if "ongoing" in visible:
        return "ongoing"
    return visible[0] if visible else "ongoing"


class CoverageController:
    def __init__(
        self,
        *,
        mw: Any,
        cache_store: CacheStore,
        cover_cache: CoverCache,
        get_settings: Callable[[], Settings],
        save_settings: Callable[[Settings], None],
        get_profile_name: Callable[[], str],
        get_profile_gen: Callable[[], int],
        anki_closing: Callable[[], bool],
        open_settings: Callable[[], None],
        notify: Callable[[str, int], None],
        schedule: Callable[[int, Callable[[], None]], None],
        run_background: Callable[[Callable[[], Any], Callable[[Any], None], Callable[[Exception], None]], None],
        on_status_changed: Callable[[], None],
        imported_store: ImportedDeckStore | None = None,
        on_update_deck: Callable[[int, MediaDeck | None], None] | None = None,
        on_update_all_decks: Callable[[list[tuple[int, MediaDeck]]], None] | None = None,
        on_in_anki_fetched: Callable[[list[MediaDeck]], None] | None = None,
        on_refreshed: Callable[[str, bool], None] | None = None,
    ):
        self.mw = mw
        self.cache_store = cache_store
        self.cover_cache = cover_cache
        self.imported_store = imported_store
        self.on_update_deck = on_update_deck
        self.on_update_all_decks = on_update_all_decks
        self.on_in_anki_fetched = on_in_anki_fetched
        self.on_refreshed = on_refreshed
        self.get_settings = get_settings
        self.save_settings = save_settings
        self.get_profile_name = get_profile_name
        self.get_profile_gen = get_profile_gen
        self.anki_closing = anki_closing
        self.open_settings = open_settings
        self.notify = notify
        self.schedule = schedule
        self.run_background = run_background
        self.on_status_changed = on_status_changed

        self._active_tab: str | None = None
        self._preview_settings: Settings | None = None
        self._preview_tab: str | None = None
        self._extra_visible: int = 0
        self._inflight: bool = False
        self._pending_refresh: tuple[bool, str | None] | None = None
        self._missing_in_anki_ids: set[int] = set()
        self._sentence_summary_no_plus_key: str = ""
        self._loading_more: bool = False
        self._covers_inflight: bool = False
        self._reviewed_since_browser: bool = False
        self._review_refresh_seq: int = 0
        self._last_review_refresh: float = 0.0
        self._last_manual_success: float = 0.0

    def _visible_limit(self, settings: Settings) -> int:
        return settings.coverage.max_decks + self._extra_visible

    def _live_imported_links(self) -> list[ImportedDeckLink]:
        if self.imported_store is None or self.anki_closing():
            return []
        return [
            link
            for link in self.imported_store.live_links(self.get_profile_name(), getattr(self.mw, "col", None))
            if not link.is_study_deck
        ]

    def _render_settings(self) -> Settings:
        return self._preview_settings if self._preview_settings is not None else self.get_settings()

    def _current_tab(self, settings: Settings, *, has_in_anki: bool | None = None) -> str:
        if has_in_anki is None:
            has_in_anki = bool(self._live_imported_links())
        preferred = self._preview_tab if self._preview_settings is not None and self._preview_tab is not None else self._active_tab
        return resolve_active_tab(settings, preferred, has_in_anki)

    def set_preview_settings(self, settings: Settings | None) -> None:
        """Temporarily previews Coverage visual settings without writing to disk or fetching."""
        if self.anki_closing():
            return
        old = self._render_settings()
        self._preview_settings = settings
        if settings is None:
            self._preview_tab = None
        elif settings.coverage.default_tab != old.coverage.default_tab:
            self._preview_tab = settings.coverage.default_tab
        new = self._render_settings()
        if (
            old.setup_done == new.setup_done
            and old.title_language == new.title_language
            and old.coverage == new.coverage
            and old.importer.enabled == new.importer.enabled
        ):
            return
        was_visible = old.setup_done and old.coverage.enabled
        now_visible = new.setup_done and new.coverage.enabled
        layout_changed = was_visible != now_visible or old.coverage.position != new.coverage.position
        self.redraw_deck_browser(full=layout_changed)
        if (
            now_visible
            and new.coverage.show_thumbnails
            and new.api_key
            and (
                not old.coverage.show_thumbnails
                or not was_visible
                or new.coverage.max_decks > old.coverage.max_decks
                or new.coverage.default_tab != old.coverage.default_tab
            )
        ):
            self._fetch_covers_for_visible_tab()

    def _load_cache(self, settings: Settings) -> ProfileCache:
        return self.cache_store.load(self.get_profile_name(), settings.account_key_id)

    def _save_cache(self, profile_name: str, cache: ProfileCache) -> None:
        if self.anki_closing():
            return
        self.cache_store.save(profile_name, cache)

    def _prepare_render_cache(
        self,
        settings: Settings,
        live_links: list[ImportedDeckLink],
        *,
        active_tab: str | None = None,
    ) -> ProfileCache:
        cache = self._load_cache(settings)
        in_anki_tab = cache.tabs.get("in_anki")
        if in_anki_tab is not None:
            live_ids = {link.jiten_deck_id for link in live_links}
            filtered = [d for d in in_anki_tab.decks if d.deck_id in live_ids]
            filtered = sort_in_anki_decks(
                filtered,
                settings.coverage.sort_by,
                settings.title_language,
                settings.coverage.effective_sort_order,
            )
            cache.tabs["in_anki"] = TabCache(
                decks=filtered,
                total_items=len(filtered),
                sort_by=in_anki_tab.sort_by,
                sort_order=in_anki_tab.sort_order,
                fetched_at=in_anki_tab.fetched_at,
            )
        if self._preview_settings is not None and active_tab and active_tab != "in_anki":
            tab_cache = cache.tabs.get(active_tab)
            if tab_cache is not None and (
                tab_cache.sort_by != settings.coverage.sort_by
                or tab_cache.sort_order != settings.coverage.effective_sort_order
            ):
                sorted_decks = sort_in_anki_decks(
                    list(tab_cache.decks),
                    settings.coverage.sort_by,
                    settings.title_language,
                    settings.coverage.effective_sort_order,
                )
                cache.tabs[active_tab] = TabCache(
                    decks=sorted_decks,
                    total_items=tab_cache.total_items,
                    sort_by=settings.coverage.sort_by,
                    sort_order=settings.coverage.effective_sort_order,
                    fetched_at=tab_cache.fetched_at,
                )
        return cache

    def get_cached_in_anki_deck(self, jiten_deck_id: int) -> MediaDeck | None:
        """Returns the cached In Anki MediaDeck for jiten_deck_id, if present."""
        if self.anki_closing():
            return None
        settings = self.get_settings()
        cache = self._load_cache(settings)
        in_anki_tab = cache.tabs.get("in_anki")
        if in_anki_tab is None:
            return None
        target = int(jiten_deck_id)
        for deck in in_anki_tab.decks:
            if deck.deck_id == target:
                return deck
        return None

    def has_cached_update_for_anki_deck(self, anki_deck_id: int) -> bool:
        """Returns True if cached In Anki deck metadata shows an update is available for anki_deck_id."""
        if self.imported_store is None or self.anki_closing():
            return False
        settings = self.get_settings()
        if (
            not settings.setup_done
            or not settings.coverage.enabled
            or not settings.importer.enabled
            or not settings.importer.enable_deck_updates
        ):
            return False
        col = getattr(self.mw, "col", None)
        link = self.imported_store.find_by_anki_deck(self.get_profile_name(), int(anki_deck_id), col)
        if link is None or link.is_study_deck or not link.has_saved_options or link.ignore_updates:
            return False
        cache = self._load_cache(settings)
        in_anki_tab = cache.tabs.get("in_anki")
        if in_anki_tab is None:
            return False
        for deck in in_anki_tab.decks:
            if deck.deck_id == link.jiten_deck_id:
                return link.has_update(deck.unique_word_count, deck.children_deck_count)
        return False

    def _compute_update_labels(
        self,
        settings: Settings,
        cache: ProfileCache,
        live_links: list[ImportedDeckLink],
    ) -> dict[int, str]:
        if (
            not settings.importer.enabled
            or not settings.importer.enable_deck_updates
            or not live_links
            or self.on_update_deck is None
        ):
            return {}
        links_by_jiten = {link.jiten_deck_id: link for link in live_links}
        labels: dict[int, str] = {}
        seen_ids: set[int] = set()
        in_anki_tab = cache.tabs.get("in_anki")
        if in_anki_tab is not None:
            for deck in in_anki_tab.decks:
                seen_ids.add(deck.deck_id)
                link = links_by_jiten.get(deck.deck_id)
                if link is not None and link.has_update(deck.unique_word_count, deck.children_deck_count):
                    labels[deck.deck_id] = link.update_change_label(deck.unique_word_count, deck.children_deck_count)
        if self.imported_store is not None:
            _ts, remote_counts = self.imported_store.load_update_cache(self.get_profile_name())
            for did, (u_cnt, c_cnt) in remote_counts.items():
                if did in seen_ids:
                    continue
                link = links_by_jiten.get(did)
                if link is not None and link.has_update(u_cnt, c_cnt):
                    labels[did] = link.update_change_label(u_cnt, c_cnt)
        return labels

    def _build_cover_lookup(self, settings: Settings) -> Callable[[str], str | None]:
        def cover_uri_for(cover_name: str) -> str | None:
            if not settings.coverage.show_thumbnails:
                return None
            url = resolve_cover_url(cover_name, settings.base_url)
            return self.cover_cache.get_data_uri(url) if url else None

        return cover_uri_for

    def redraw_deck_browser(self, *, full: bool = False) -> None:
        if self.anki_closing():
            return
        if getattr(self.mw, "state", None) != "deckBrowser":
            return
        deck_browser = getattr(self.mw, "deckBrowser", None)
        if deck_browser is None:
            return
        settings = self._render_settings()
        if not settings.setup_done or not settings.coverage.enabled:
            deck_browser.refresh()
            return
        web = getattr(deck_browser, "web", None)
        if full or web is None:
            deck_browser.refresh()
            return

        live_links = self._live_imported_links()
        has_in_anki = bool(live_links)
        tab = self._current_tab(settings, has_in_anki=has_in_anki)
        cache = self._prepare_render_cache(settings, live_links, active_tab=tab)
        anki_names = {link.jiten_deck_id: link.anki_deck_name for link in live_links if link.anki_deck_name}
        update_labels = self._compute_update_labels(settings, cache, live_links)
        inner_html = render_widget_inner(
            settings,
            cache,
            active_tab=tab,
            visible_limit=self._visible_limit(settings),
            loading=self._inflight,
            loading_more=self._loading_more,
            cover_uri_for=self._build_cover_lookup(settings),
            has_in_anki=has_in_anki,
            anki_names=anki_names,
            update_labels=update_labels,
        )
        payload = json.dumps(inner_html)
        web.eval(
            f"(function(){{var el=document.getElementById('jcov-root');if(el){{el.innerHTML={payload};}}}})();"
        )

    def on_settings_saved(self, previous: Settings, settings: Settings) -> None:
        self._preview_settings = None
        self._preview_tab = None
        prev_cov = previous.coverage
        cov = settings.coverage
        has_in_anki = bool(self._live_imported_links())
        visible = visible_tabs_for(settings, has_in_anki)

        if cov.default_tab != prev_cov.default_tab or self._active_tab not in visible or cov.max_decks != prev_cov.max_decks:
            if cov.default_tab != prev_cov.default_tab or self._active_tab not in visible:
                self._active_tab = resolve_active_tab(settings, None, has_in_anki)
            self._extra_visible = 0

        was_visible = previous.setup_done and prev_cov.enabled
        now_visible = settings.setup_done and cov.enabled
        layout_changed = was_visible != now_visible or cov.position != prev_cov.position
        self.redraw_deck_browser(full=layout_changed)
        self.on_status_changed()

        if not now_visible or not settings.api_key or cov.collapsed:
            return

        if settings.account_key_id != previous.account_key_id:
            self._missing_in_anki_ids.clear()
            self._sentence_summary_no_plus_key = ""
        cache = self._load_cache(settings)
        active = self._current_tab(settings, has_in_anki=has_in_anki)
        sort_changed = (
            cov.sort_by != prev_cov.sort_by
            or cov.effective_sort_order != prev_cov.effective_sort_order
        )
        needs_api_fetch = (
            not was_visible
            or settings.account_key_id != previous.account_key_id
            or (sort_changed and active != "in_anki")
            or (cov.show_known_words and not prev_cov.show_known_words)
            or (cov.show_sentence_stats and not prev_cov.show_sentence_stats and active == "in_anki")
            or active not in cache.tabs
            or (
                active != "in_anki"
                and cov.max_decks > prev_cov.max_decks
                and cache.tabs[active].has_more
                and len(cache.tabs[active].decks) < cov.max_decks
            )
        )
        needs_covers = cov.show_thumbnails and (
            not prev_cov.show_thumbnails
            or cov.max_decks > prev_cov.max_decks
            or (sort_changed and active == "in_anki")
        )
        if needs_api_fetch:
            self.refresh(force=True, manual=False)
        elif needs_covers:
            self._fetch_covers_for_visible_tab()

    def on_deck_imported(self, link: ImportedDeckLink) -> None:
        """Called after Deck Importer adds a deck so 'In Anki' appears and loads live coverage."""
        if self.anki_closing() or getattr(link, "is_study_deck", False):
            return
        self._missing_in_anki_ids.discard(int(link.jiten_deck_id))
        settings = self.get_settings()
        cov = settings.coverage
        if not settings.setup_done or not cov.enabled or "in_anki" not in cov.enabled_tabs:
            return
        if cov.default_tab == "in_anki":
            self._active_tab = "in_anki"
            self._extra_visible = 0
        self.redraw_deck_browser()
        if settings.api_key and not cov.collapsed:
            self.refresh(force=True, tab="in_anki", manual=False)

    def on_deck_unlinked(self) -> None:
        """Called after unlinking an existing deck so Coverage removes it from 'In Anki' immediately."""
        if self.anki_closing():
            return
        settings = self.get_settings()
        if not settings.setup_done or not settings.coverage.enabled:
            return
        if self._active_tab == "in_anki" and not self._live_imported_links():
            self._active_tab = resolve_active_tab(settings, None, False)
            self._extra_visible = 0
        self.redraw_deck_browser()

    def status_text(self) -> str:
        settings = self.get_settings()
        if not settings.coverage.enabled:
            return "Jiten Coverage is disabled."
        if not settings.api_key:
            return "Not configured yet."
        cache = self._load_cache(settings)
        tab = self._current_tab(settings)
        rel = format_relative_time(cache.last_updated_at(tab))
        if self._inflight:
            return "Refreshing coverage…"
        if cache.last_error is not None:
            return f"{rel}. Last error: {cache.last_error.message}"
        return f"{rel}."

    def clear_cover_cache(self) -> str:
        removed = self.cover_cache.clear()
        settings = self.get_settings()
        if settings.setup_done and settings.coverage.enabled:
            self.redraw_deck_browser()
            if settings.api_key and settings.coverage.show_thumbnails:
                self._fetch_covers_for_visible_tab()
        if removed == 0:
            return "Cover cache is already empty."
        noun = "cover" if removed == 1 else "covers"
        return f"Cleared {removed} cached {noun}."

    def clear_change_history(self) -> str:
        settings = self.get_settings()
        cache = self._load_cache(settings)
        if not cache.history:
            return "Change history is already empty."
        cache.clear_history()
        self._save_cache(self.get_profile_name(), cache)
        if settings.setup_done and settings.coverage.enabled:
            self.redraw_deck_browser()
        return "Coverage history cleared."

    def _apply_sort(self, sort_by: str) -> None:
        if sort_by not in VALID_SORT_BY:
            return
        settings = self.get_settings()
        if sort_by == settings.coverage.sort_by:
            return
        settings.coverage.sort_by = sort_by
        settings.coverage.sort_order = default_sort_order(sort_by)
        self._extra_visible = 0
        self.save_settings(settings)

    def _toggle_sort_order(self) -> None:
        settings = self.get_settings()
        cur = settings.coverage.effective_sort_order
        settings.coverage.sort_order = "desc" if cur == "asc" else "asc"
        self._extra_visible = 0
        self.save_settings(settings)

    @staticmethod
    def _open_url_safely(url: str) -> None:
        open_url_safely(url)

    def _fetch_missing_covers(self, client: JitenClient, decks: list[Any], *, limit: int) -> int:
        pending: list[tuple[str, str]] = []
        seen_urls: set[str] = set()
        for deck in decks[:limit]:
            url = resolve_cover_url(deck.cover_name, client.base_url)
            if not url or url in seen_urls or self.cover_cache.has(url):
                continue
            seen_urls.add(url)
            pending.append((deck.cover_name, url))
        if not pending:
            return 0

        def fetch_one(item: tuple[str, str]) -> int:
            cover_name, url = item
            result = client.fetch_cover(cover_name)
            if result is None:
                return 0
            raw, mime = result
            try:
                self.cover_cache.put(url, raw, mime)
            except OSError:
                return 0
            return 1

        workers = min(COVER_FETCH_WORKERS, len(pending))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return sum(pool.map(fetch_one, pending))

    @staticmethod
    def _select_in_anki_ids(live_links: list[ImportedDeckLink], pinned_ids: list[int]) -> list[int]:
        """Picks up to MAX_IN_ANKI_FETCH linked Jiten deck IDs, keeping pinned decks first."""
        pinned_set = set(pinned_ids)
        pinned_links = [link.jiten_deck_id for link in live_links if link.jiten_deck_id in pinned_set]
        other_links = [link.jiten_deck_id for link in live_links if link.jiten_deck_id not in pinned_set]
        return (pinned_links + other_links)[:MAX_IN_ANKI_FETCH]

    @staticmethod
    def _fetch_in_anki_page(
        client: JitenClient,
        deck_ids: list[int],
        *,
        sort_by: str,
        title_language: str,
        sort_order: str = "",
        known_subdeck_ids: set[int] | None = None,
    ) -> tuple[DeckPage, set[int]]:
        unique_ids = list(dict.fromkeys(int(d) for d in deck_ids if int(d or 0) > 0))
        fetched_by_id = fetch_media_decks_batch(client, unique_ids, known_subdeck_ids=known_subdeck_ids)
        fatal: list[JitenError] = []
        missing: set[int] = set()
        remaining_ids = [did for did in unique_ids if did not in fetched_by_id]

        def fetch_one(deck_id: int) -> MediaDeck | None:
            if fatal:
                return None
            try:
                detail = client.deck_detail(deck_id)
                return merge_parent_into_subdeck(detail.main_deck, detail.parent_deck)
            except JitenError as err:
                if err.kind in ("auth", "rate_limited", "config", "network", "server"):
                    fatal.append(err)
                elif err.kind == "bad_request" or err.status == 404:
                    missing.add(deck_id)
                return None

        if remaining_ids:
            workers = min(IN_ANKI_FETCH_WORKERS, max(1, len(remaining_ids)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for deck in pool.map(fetch_one, remaining_ids):
                    if deck is not None:
                        fetched_by_id[deck.deck_id] = deck
        if fatal:
            raise fatal[0]
        fetched = [fetched_by_id[did] for did in unique_ids if did in fetched_by_id]
        ordered = sort_in_anki_decks(fetched, sort_by, title_language, sort_order)
        page = DeckPage(decks=ordered, total_items=len(ordered), page_size=max(1, len(ordered)), offset=0)
        return page, missing

    @staticmethod
    def _fetch_in_anki_sentences(
        client: JitenClient,
        decks: list[MediaDeck],
        *,
        limit: int,
        pinned_deck_ids: list[int],
        cached_sentences: dict[int, tuple[float, float]] | None = None,
    ) -> tuple[list[MediaDeck], bool]:
        """Populates readable/i+1 sentence percentages for In Anki decks via /sentence-summary (Jiten+)."""
        if not decks:
            return decks, False
        stats_by_id: dict[int, tuple[float, float]] = dict(cached_sentences or {})
        ranked = ordered_decks(decks, pinned_deck_ids)
        fetch_cap = max(1, min(int(limit), MAX_IN_ANKI_SENTENCE_FETCH))
        candidates = [
            d
            for d in ranked[:fetch_cap]
            if d.readable_sentences is None and d.deck_id not in stats_by_id and d.has_example_sentences
        ]
        forbidden = False
        if candidates:
            stop = False
            # Probe one deck first so non-Jiten+ accounts only make a single 403 call.
            first = candidates[0]
            try:
                summary = client.deck_sentence_summary(first.deck_id)
                if summary is not None:
                    stats_by_id[first.deck_id] = summary
            except JitenError as err:
                stop = True
                if err.status == 403:
                    forbidden = True

            rest = candidates[1:] if not stop else []
            if rest:
                def fetch_one(deck_id: int) -> tuple[int, tuple[float, float] | None]:
                    nonlocal stop, forbidden
                    if stop:
                        return deck_id, None
                    try:
                        return deck_id, client.deck_sentence_summary(deck_id)
                    except JitenError as err:
                        if err.status == 403:
                            forbidden = True
                            stop = True
                        elif err.kind in ("auth", "rate_limited", "config", "network", "server"):
                            stop = True
                        return deck_id, None

                workers = min(IN_ANKI_FETCH_WORKERS, len(rest))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    for did, summary in pool.map(fetch_one, [d.deck_id for d in rest]):
                        if summary is not None:
                            stats_by_id[did] = summary

        if not stats_by_id:
            return decks, forbidden
        updated: list[MediaDeck] = []
        for deck in decks:
            pair = stats_by_id.get(deck.deck_id)
            if deck.readable_sentences is None and pair is not None:
                updated.append(replace(deck, readable_sentences=pair[0], i_plus_one_sentences=pair[1]))
            else:
                updated.append(deck)
        return updated, forbidden

    def _queue_pending_refresh(self, force: bool, tab: str | None) -> None:
        if self._pending_refresh is None:
            self._pending_refresh = (force, tab)
            return
        prev_force, prev_tab = self._pending_refresh
        self._pending_refresh = (prev_force or force, tab or prev_tab)

    def _drain_pending_refresh(self) -> None:
        if self._pending_refresh is None or self._inflight or self._loading_more:
            return
        pending_force, pending_tab = self._pending_refresh
        self._pending_refresh = None
        self.refresh(force=pending_force, tab=pending_tab, manual=False)

    def refresh(
        self,
        *,
        force: bool = False,
        ignore_stale: bool = False,
        tab: str | None = None,
        manual: bool = False,
    ) -> None:
        if self.anki_closing():
            return
        settings = self.get_settings()
        cov = settings.coverage
        if not cov.enabled:
            return
        if not manual and not settings.setup_done:
            return
        if not settings.api_key:
            if manual:
                self.open_settings()
            return
        if self._inflight or self._loading_more:
            if manual:
                self.notify("Jiten Coverage is already refreshing.", 2500)
            else:
                self._queue_pending_refresh(force, tab)
            return

        if manual:
            self._missing_in_anki_ids.clear()

        live_links = self._live_imported_links()
        has_in_anki = bool(live_links)
        visible = visible_tabs_for(settings, has_in_anki)
        target_tab = tab if tab in visible else self._current_tab(settings, has_in_anki=has_in_anki)
        cache = self._load_cache(settings)

        in_anki_ids = self._select_in_anki_ids(live_links, cov.pinned_deck_ids)
        in_anki_subdeck_ids = {link.jiten_deck_id for link in live_links if link.parent_jiten_deck_id}
        if target_tab == "in_anki" and not in_anki_ids and not cov.show_known_words:
            cache.tabs["in_anki"] = TabCache(decks=[], total_items=0, sort_by=cov.sort_by, fetched_at=utc_now_iso())
            self._save_cache(self.get_profile_name(), cache)
            self.redraw_deck_browser()
            return

        now = time.time()
        if (
            cache.last_error is not None
            and cache.last_error.kind == "rate_limited"
            and cache.last_error.retry_until > now
        ):
            if manual:
                wait = max(1, int(cache.last_error.retry_until - now))
                self.notify(f"Jiten is rate-limiting requests. Try again in {wait}s.", 4000)
            return

        if manual and (time.monotonic() - self._last_manual_success) < MANUAL_REFRESH_COOLDOWN_SECONDS:
            return

        # For 'in_anki', also consider stale if a newly imported deck isn't in cache yet (ignoring 404'd IDs).
        in_anki_missing = False
        if target_tab == "in_anki":
            cached_in_anki = cache.tabs.get("in_anki")
            cached_ids = {d.deck_id for d in cached_in_anki.decks} if cached_in_anki else set()
            in_anki_missing = any(
                did not in cached_ids and did not in self._missing_in_anki_ids for did in in_anki_ids
            )

        if not force:
            if cache.last_error is not None:
                if cache.last_error.kind == "auth":
                    return
                if cache.last_error.retry_until > now:
                    return
            tab_stale = in_anki_missing or cache.is_tab_stale(
                target_tab,
                sort_by=cov.sort_by,
                sort_order=cov.effective_sort_order,
                max_age_minutes=cov.auto_refresh_minutes,
                now=now,
            )
            if not ignore_stale and not tab_stale:
                if cov.show_thumbnails:
                    self._fetch_covers_for_visible_tab()
                return

        gen = self.get_profile_gen()
        profile_name = self.get_profile_name()
        cover_limit = self._visible_limit(settings)
        page_limit = min(MAX_MAX_DECKS, max(25, cover_limit))
        want_known = cov.show_known_words and (
            force
            or ignore_stale
            or cache.is_known_stale(max_age_minutes=cov.auto_refresh_minutes, now=now)
        )
        want_in_anki_sentences = (
            target_tab == "in_anki"
            and cov.show_sentence_stats
            and self._sentence_summary_no_plus_key != settings.account_key_id
        )
        cached_other_sentences: dict[int, tuple[float, float]] = {}
        if want_in_anki_sentences and not force and not ignore_stale:
            for tab_key, other_tab in cache.tabs.items():
                if tab_key == "in_anki" or other_tab.stale:
                    continue
                for d in other_tab.decks:
                    if d.readable_sentences is not None:
                        cached_other_sentences[d.deck_id] = (
                            d.readable_sentences,
                            d.i_plus_one_sentences or 0.0,
                        )
        self._inflight = True
        self.redraw_deck_browser()
        self.on_status_changed()

        def work() -> tuple[DeckPage, KnownWordAmounts | None, set[int], bool]:
            client = JitenClient(settings.base_url, settings.api_key, timeout=20.0)
            missing_ids: set[int] = set()
            sentence_forbidden = False
            if target_tab == "in_anki":
                if in_anki_ids:
                    page, missing_ids = self._fetch_in_anki_page(
                        client,
                        in_anki_ids,
                        sort_by=cov.sort_by,
                        title_language=settings.title_language,
                        sort_order=cov.effective_sort_order,
                        known_subdeck_ids=in_anki_subdeck_ids,
                    )
                    if want_in_anki_sentences and page.decks:
                        enriched, sentence_forbidden = self._fetch_in_anki_sentences(
                            client,
                            page.decks,
                            limit=cover_limit,
                            pinned_deck_ids=cov.pinned_deck_ids,
                            cached_sentences=cached_other_sentences,
                        )
                        page = DeckPage(
                            decks=enriched,
                            total_items=page.total_items,
                            page_size=page.page_size,
                            offset=page.offset,
                        )
                else:
                    page = DeckPage(decks=[], total_items=0, page_size=1, offset=0)
            else:
                page = client.media_decks(
                    source=target_tab,
                    sort_by=cov.sort_by,
                    sort_order=cov.sort_order_int,
                    limit=page_limit,
                )
            known = client.known_word_amounts() if want_known else None
            if cov.show_thumbnails and page.decks:
                ranked = ordered_decks(page.decks, cov.pinned_deck_ids)
                self._fetch_missing_covers(client, ranked, limit=cover_limit)
            return page, known, missing_ids, sentence_forbidden

        def ok(result: tuple[DeckPage, KnownWordAmounts | None, set[int], bool]) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            self._inflight = False
            if manual:
                self._last_manual_success = time.monotonic()
            live_settings = self.get_settings()
            if live_settings.account_key_id != settings.account_key_id:
                self.redraw_deck_browser()
                self.on_status_changed()
                self._drain_pending_refresh()
                return
            page, known, missing_ids, sentence_forbidden = result
            if sentence_forbidden:
                self._sentence_summary_no_plus_key = settings.account_key_id
            if target_tab == "in_anki":
                self._missing_in_anki_ids.update(missing_ids)
            latest_cache = self._load_cache(live_settings)
            latest_cache.update_from_fetch(
                tab=target_tab,
                decks=page.decks,
                total_items=page.total_items,
                sort_by=cov.sort_by,
                sort_order=cov.effective_sort_order,
                known_words=known,
            )
            if force or ignore_stale or manual:
                latest_cache.invalidate_other_tabs(keep_tab=target_tab)
            self._save_cache(profile_name, latest_cache)
            self.redraw_deck_browser()
            self.on_status_changed()
            if target_tab == "in_anki" and page.decks and self.on_in_anki_fetched is not None:
                self.on_in_anki_fetched(list(page.decks))
            if self.on_refreshed is not None:
                self.on_refreshed(target_tab, bool(manual))
            if manual and getattr(self.mw, "state", None) != "deckBrowser":
                self.notify("Jiten Coverage updated.", 3000)
            self._drain_pending_refresh()

        def fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            self._inflight = False
            live_settings = self.get_settings()
            if live_settings.account_key_id != settings.account_key_id:
                self.redraw_deck_browser()
                self.on_status_changed()
                self._drain_pending_refresh()
                return
            if isinstance(error, JitenError):
                kind = error.kind
                message = str(error)
                retry_after = error.retry_after
            else:
                kind = "network"
                message = f"Couldn't refresh Jiten coverage: {error}"
                retry_after = None

            retry_until = 0.0
            if retry_after:
                retry_until = time.time() + retry_after
            elif kind in ("server", "network", "rate_limited"):
                retry_until = time.time() + 180.0

            latest_cache = self._load_cache(live_settings)
            latest_cache.last_error = CacheError(
                kind=kind,
                message=message,
                at=utc_now_iso(),
                retry_until=retry_until,
            )
            self._save_cache(profile_name, latest_cache)
            self.redraw_deck_browser()
            self.on_status_changed()
            if manual:
                self.notify(message, 6000)
            # Drop pending refresh after auth/rate-limit/network failures so we honor backoff.
            if kind in ("auth", "rate_limited", "network", "server"):
                self._pending_refresh = None
            else:
                self._drain_pending_refresh()

        self.run_background(work, ok, fail)

    def load_more_decks(self) -> None:
        if self.anki_closing() or self._inflight or self._loading_more:
            return
        settings = self.get_settings()
        cov = settings.coverage
        if not cov.enabled or not settings.api_key:
            return
        target_tab = self._current_tab(settings)
        if target_tab == "in_anki":
            return
        cache = self._load_cache(settings)
        now = time.time()
        if (
            cache.last_error is not None
            and cache.last_error.kind == "rate_limited"
            and cache.last_error.retry_until > now
        ):
            wait = max(1, int(cache.last_error.retry_until - now))
            self.notify(f"Jiten is rate-limiting requests. Try again in {wait}s.", 4000)
            return
        tab_cache = cache.tabs.get(target_tab)
        if tab_cache is None or not tab_cache.has_more:
            return

        gen = self.get_profile_gen()
        profile_name = self.get_profile_name()
        offset = len(tab_cache.decks)
        sort_by = tab_cache.sort_by
        sort_order = normalize_sort_order(tab_cache.sort_order, sort_by)
        sort_order_int = 0 if sort_order == "asc" else 1
        self._loading_more = True
        self.redraw_deck_browser()

        def work() -> DeckPage:
            client = JitenClient(settings.base_url, settings.api_key, timeout=20.0)
            page = client.media_decks(
                source=target_tab,
                sort_by=sort_by,
                sort_order=sort_order_int,
                limit=25,
                offset=offset,
            )
            if cov.show_thumbnails and page.decks:
                self._fetch_missing_covers(client, page.decks, limit=10)
            return page

        def ok(page: DeckPage) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            self._loading_more = False
            live_settings = self.get_settings()
            if live_settings.account_key_id != settings.account_key_id:
                self.redraw_deck_browser()
                self._drain_pending_refresh()
                return
            latest_cache = self._load_cache(live_settings)
            latest_cache.append_page(
                tab=target_tab,
                decks=page.decks,
                total_items=page.total_items,
                sort_by=sort_by,
                sort_order=sort_order,
            )
            self._save_cache(profile_name, latest_cache)
            if page.decks:
                self._extra_visible += 10
            self.redraw_deck_browser()
            self._drain_pending_refresh()

        def fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            self._loading_more = False
            if isinstance(error, JitenError) and error.kind == "rate_limited":
                live_settings = self.get_settings()
                if live_settings.account_key_id == settings.account_key_id:
                    latest_cache = self._load_cache(live_settings)
                    latest_cache.last_error = CacheError(
                        kind="rate_limited",
                        message=str(error),
                        at=utc_now_iso(),
                        retry_until=time.time() + (error.retry_after or 60),
                    )
                    self._save_cache(profile_name, latest_cache)
            self.redraw_deck_browser()
            msg = str(error) if isinstance(error, JitenError) else f"Couldn't load more decks: {error}"
            self.notify(msg, 5000)
            self._drain_pending_refresh()

        self.run_background(work, ok, fail)

    def _fetch_covers_for_visible_tab(self) -> None:
        if self.anki_closing() or self._covers_inflight:
            return
        settings = self._render_settings()
        cov = settings.coverage
        if not cov.enabled or not settings.api_key or not cov.show_thumbnails:
            return
        live_links = self._live_imported_links()
        tab = self._current_tab(settings, has_in_anki=bool(live_links))
        cache = self._prepare_render_cache(settings, live_links, active_tab=tab)
        tab_cache = cache.tabs.get(tab)
        if tab_cache is None or not tab_cache.decks:
            return
        ranked = ordered_decks(tab_cache.decks, cov.pinned_deck_ids)
        limit = self._visible_limit(settings)
        missing = [
            d
            for d in ranked[:limit]
            if (url := resolve_cover_url(d.cover_name, settings.base_url)) and not self.cover_cache.has(url)
        ]
        if not missing:
            return

        gen = self.get_profile_gen()
        client = JitenClient(settings.base_url, settings.api_key, timeout=20.0)
        self._covers_inflight = True

        def work() -> int:
            return self._fetch_missing_covers(client, missing, limit=len(missing))

        def ok(count: int) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            self._covers_inflight = False
            if count > 0:
                self.redraw_deck_browser()

        def fail(_error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            self._covers_inflight = False

        self.run_background(work, ok, fail)

    def on_deck_browser_render(self, deck_browser: Any, content: Any) -> None:
        if self.anki_closing():
            return
        settings = self._render_settings()
        if not settings.setup_done or not settings.coverage.enabled:
            return
        live_links = self._live_imported_links()
        has_in_anki = bool(live_links)
        tab = self._current_tab(settings, has_in_anki=has_in_anki)
        cache = self._prepare_render_cache(settings, live_links, active_tab=tab)
        anki_names = {link.jiten_deck_id: link.anki_deck_name for link in live_links if link.anki_deck_name}
        update_labels = self._compute_update_labels(settings, cache, live_links)

        widget_html = render_widget(
            settings,
            cache,
            active_tab=tab,
            visible_limit=self._visible_limit(settings),
            loading=self._inflight,
            loading_more=self._loading_more,
            cover_uri_for=self._build_cover_lookup(settings),
            has_in_anki=has_in_anki,
            anki_names=anki_names,
            update_labels=update_labels,
        )
        content.stats = place_in_stats(content.stats, widget_html, settings.coverage.position)

    def on_js_message(self, handled: tuple[bool, Any], message: str, context: Any) -> tuple[bool, Any]:
        if not isinstance(message, str) or not message.startswith("jiten_cov:"):
            return handled
        deck_browser = getattr(self.mw, "deckBrowser", None)
        if deck_browser is not None and context is not deck_browser:
            return handled

        parts = message.split(":")
        action = parts[1] if len(parts) > 1 else ""

        if action == "settings":
            self.open_settings()
            return (True, None)

        if action == "refresh":
            self.refresh(force=True, manual=True)
            return (True, None)

        if action == "tab" and len(parts) >= 3:
            settings = self._render_settings()
            live_links = self._live_imported_links()
            visible = visible_tabs_for(settings, bool(live_links))
            if parts[2] not in visible:
                return (True, None)
            if self._preview_settings is not None:
                self._preview_tab = parts[2]
                self._extra_visible = 0
                self.redraw_deck_browser()
                return (True, None)
            self._active_tab = parts[2]
            self._extra_visible = 0
            self.redraw_deck_browser()
            cache = self._load_cache(settings)
            needs_fetch = cache.is_tab_stale(
                self._active_tab,
                sort_by=settings.coverage.sort_by,
                sort_order=settings.coverage.effective_sort_order,
                max_age_minutes=settings.coverage.auto_refresh_minutes,
            )
            if self._active_tab == "in_anki" and not needs_fetch:
                cached_tab = cache.tabs.get("in_anki")
                cached_ids = {d.deck_id for d in cached_tab.decks} if cached_tab else set()
                in_anki_ids = self._select_in_anki_ids(live_links, settings.coverage.pinned_deck_ids)
                if any(did not in cached_ids and did not in self._missing_in_anki_ids for did in in_anki_ids):
                    needs_fetch = True
            if needs_fetch:
                self.refresh(force=False, tab=self._active_tab, manual=False)
            elif settings.coverage.show_thumbnails:
                self._fetch_covers_for_visible_tab()
            return (True, None)

        if action == "toggle_collapse":
            settings = self.get_settings()
            settings.coverage.collapsed = not settings.coverage.collapsed
            self.save_settings(settings)
            if not settings.coverage.collapsed:
                self.refresh(force=False, manual=False)
            return (True, None)

        if action == "show_more":
            self._extra_visible += 10
            self.redraw_deck_browser()
            self._fetch_covers_for_visible_tab()
            return (True, None)

        if action == "show_fewer":
            self._extra_visible = 0
            self.redraw_deck_browser()
            return (True, None)

        if action == "toggle_expand":
            if self._extra_visible > 0:
                self._extra_visible = 0
                self.redraw_deck_browser()
            else:
                self._extra_visible += 10
                self.redraw_deck_browser()
                self._fetch_covers_for_visible_tab()
            return (True, None)

        if action == "load_more":
            self.load_more_decks()
            return (True, None)

        if action == "sort" and len(parts) >= 3 and parts[2] in VALID_SORT_BY:
            self._apply_sort(parts[2])
            return (True, None)

        if action == "toggle_sort_order":
            self._toggle_sort_order()
            return (True, None)

        if action == "cycle_width":
            settings = self.get_settings()
            current = normalize_width(settings.coverage.width)
            next_idx = (VALID_WIDTHS.index(current) + 1) % len(VALID_WIDTHS)
            settings.coverage.width = VALID_WIDTHS[next_idx]
            self.save_settings(settings)
            return (True, None)

        if action == "pin" and len(parts) >= 3 and parts[2].isascii() and parts[2].isdigit():
            deck_id = int(parts[2])
            if deck_id > 0:
                settings = self.get_settings()
                pinned = list(settings.coverage.pinned_deck_ids)
                if deck_id in pinned:
                    pinned = [d for d in pinned if d != deck_id]
                else:
                    pinned.append(deck_id)
                settings.coverage.pinned_deck_ids = pinned
                self.save_settings(settings)
                if settings.coverage.show_thumbnails:
                    self._fetch_covers_for_visible_tab()
            return (True, None)

        if action == "update_all":
            if self.on_update_all_decks is not None:
                settings = self.get_settings()
                if not settings.importer.enabled or not settings.importer.enable_deck_updates:
                    return (True, None)
                live_links = self._live_imported_links()
                cache = self._load_cache(settings)
                in_anki_tab = cache.tabs.get("in_anki")
                links_by_jiten = {link.jiten_deck_id: link for link in live_links}
                targets: list[tuple[int, MediaDeck]] = []
                seen_ids: set[int] = set()
                if in_anki_tab is not None:
                    for item in in_anki_tab.decks:
                        link = links_by_jiten.get(item.deck_id)
                        if link is not None and link.has_update(item.unique_word_count, item.children_deck_count):
                            targets.append((item.deck_id, item))
                            seen_ids.add(item.deck_id)
                if self.imported_store is not None:
                    _ts, remote_counts = self.imported_store.load_update_cache(self.get_profile_name())
                    for did, link in links_by_jiten.items():
                        if did in seen_ids:
                            continue
                        counts = remote_counts.get(did)
                        if counts is None:
                            continue
                        u_cnt, c_cnt = counts
                        if link.has_update(u_cnt, c_cnt):
                            targets.append((
                                did,
                                MediaDeck(
                                    deck_id=did,
                                    media_type=0,
                                    original_title=link.anki_deck_name,
                                    unique_word_count=u_cnt,
                                    children_deck_count=c_cnt,
                                ),
                            ))
                            seen_ids.add(did)
                if targets:
                    self.on_update_all_decks(targets)
            return (True, None)

        if action == "update" and len(parts) >= 3 and parts[2].isascii() and parts[2].isdigit():
            deck_id = int(parts[2])
            if deck_id > 0 and self.on_update_deck is not None:
                settings = self.get_settings()
                if not settings.importer.enabled or not settings.importer.enable_deck_updates:
                    return (True, None)
                cache = self._load_cache(settings)
                cached_deck: MediaDeck | None = None
                in_anki_tab = cache.tabs.get("in_anki")
                if in_anki_tab is not None:
                    for item in in_anki_tab.decks:
                        if item.deck_id == deck_id:
                            cached_deck = item
                            break
                self.on_update_deck(deck_id, cached_deck)
            return (True, None)

        if action == "open" and len(parts) >= 3 and parts[2].isascii() and parts[2].isdigit():
            deck_id = int(parts[2])
            if deck_id > 0:
                settings = self.get_settings()
                if address_problem(settings.base_url) is None:
                    self._open_url_safely(f"{settings.web_url}/decks/media/{deck_id}/detail")
            return (True, None)

        if action == "open_site":
            settings = self.get_settings()
            if address_problem(settings.base_url) is None:
                self._open_url_safely(settings.web_url)
            return (True, None)

        return (True, None)

    def on_sync_finished(self, cards_sent: int) -> None:
        """Directly schedules a Coverage refresh after Sync pushes new reviews to Jiten."""
        if cards_sent <= 0 or self.anki_closing():
            return
        settings = self.get_settings()
        cov = settings.coverage
        if not settings.setup_done or not cov.enabled or not settings.api_key or cov.collapsed:
            return
        if not cov.refresh_after_review:
            return
        scheduled_gen = self.get_profile_gen()
        self._review_refresh_seq += 1
        seq = self._review_refresh_seq
        self._last_review_refresh = time.monotonic()

        def _after_sync() -> None:
            if seq != self._review_refresh_seq or scheduled_gen != self.get_profile_gen() or self.anki_closing():
                return
            live = self.get_settings()
            if not live.setup_done or not live.coverage.enabled or not live.api_key or live.coverage.collapsed:
                return
            self.refresh(force=False, ignore_stale=True, manual=False)

        self.schedule(POST_SYNC_DELAY_MS, _after_sync)

    def on_state_change(self, new_state: str, old_state: str) -> None:
        if new_state == "review":
            self._reviewed_since_browser = True
            return
        if new_state == "deckBrowser" and self._reviewed_since_browser:
            self._reviewed_since_browser = False
            settings = self.get_settings()
            cov = settings.coverage
            if not settings.setup_done or not cov.enabled or not settings.api_key:
                return
            if not cov.refresh_after_review or cov.collapsed:
                return
            now = time.monotonic()
            if (now - self._last_review_refresh) < REVIEW_REFRESH_COOLDOWN_SECONDS:
                return
            self._last_review_refresh = now
            scheduled_gen = self.get_profile_gen()
            self._review_refresh_seq += 1
            seq = self._review_refresh_seq

            def _after_review() -> None:
                if seq != self._review_refresh_seq or scheduled_gen != self.get_profile_gen() or self.anki_closing():
                    return
                if getattr(self.mw, "state", None) != "deckBrowser":
                    return
                live = self.get_settings()
                if not live.setup_done or not live.coverage.enabled or not live.api_key:
                    return
                if not live.coverage.refresh_after_review or live.coverage.collapsed:
                    return
                self.refresh(force=False, ignore_stale=True, manual=False)

            self.schedule(POST_REVIEW_DELAY_MS, _after_review)

    def on_profile_open(self) -> None:
        self._preview_settings = None
        self._preview_tab = None
        self._extra_visible = 0
        self._reviewed_since_browser = False
        self._review_refresh_seq += 1
        self._missing_in_anki_ids.clear()
        self._sentence_summary_no_plus_key = ""
        self._pending_refresh = None
        self._last_review_refresh = 0.0
        self._last_manual_success = 0.0
        settings = self.get_settings()
        has_in_anki = bool(self._live_imported_links())
        self._active_tab = resolve_active_tab(settings, None, has_in_anki)
        if settings.setup_done and settings.coverage.enabled and settings.api_key and not settings.coverage.collapsed:
            scheduled_gen = self.get_profile_gen()
            self.schedule(
                STARTUP_DELAY_MS,
                lambda: self.refresh(force=False, manual=False) if scheduled_gen == self.get_profile_gen() else None,
            )

    def on_profile_close(self) -> None:
        self._preview_settings = None
        self._preview_tab = None
        self._inflight = False
        self._pending_refresh = None
        self._missing_in_anki_ids.clear()
        self._sentence_summary_no_plus_key = ""
        self._review_refresh_seq += 1
        self._loading_more = False
        self._covers_inflight = False
