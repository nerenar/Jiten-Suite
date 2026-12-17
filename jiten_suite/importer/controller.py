"""Runtime controller for the Jiten Deck Importer module."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import json
import threading
import time
from typing import Any, Callable

from aqt.operations import QueryOp

from ..anki_helpers import list_selectable_decks, safe_deck_and_child_ids
from ..client import (
    AUTH_ONLY_SOURCES,
    DeckDetailPage,
    DeckPage,
    DownloadOptions,
    JitenClient,
    JitenError,
    MediaDeck,
    count_cache_key,
    resolve_cover_url,
)
from ..covers import CoverCache
from ..coverage.cache import utc_now_iso
from ..imported_decks import ImportedDeckLink, ImportedDeckStore
from ..settings import Settings
from .cache import RateLimiter, SessionCache
from .field_map_ui import clean_field_map_for_notetype, list_anki_notetypes
from .importer import (
    ImportResult,
    import_apkg_into_collection,
    register_deck_with_sync,
    remove_temp_file,
    validate_apkg_bytes,
    write_temp_apkg,
)
from .updater import (
    DeckUpdatePlan,
    DeckUpdateResult,
    apply_deck_update,
    import_custom_notes_into_collection,
    merge_link_after_update,
    plan_deck_update,
    read_apkg_notes,
)


UPDATE_CHECK_INTERVAL_SECONDS = 6 * 3600
STUDY_UPDATE_CHECK_INTERVAL_SECONDS = 120
UPDATE_CHECK_STARTUP_DELAY_MS = 8000
STUDY_UPDATE_STARTUP_DELAY_MS = 1000
MAX_BG_UPDATE_CHECKS = 20


@dataclass
class _LinkChange:
    step: int
    links: list[tuple[ImportedDeckLink, ImportedDeckLink]]
    note_id: int
    added: bool
    undone: bool = False


class ImporterController:
    def __init__(
        self,
        *,
        mw: Any,
        cover_cache: CoverCache,
        get_settings: Callable[[], Settings],
        save_settings: Callable[[Settings], None],
        get_profile_gen: Callable[[], int],
        anki_closing: Callable[[], bool],
        anki_syncing: Callable[[], bool] = lambda: False,
        open_settings: Callable[[], None],
        run_background: Callable[[Callable[[], Any], Callable[[Any], None], Callable[[Exception], None]], None],
        schedule: Callable[[int, Callable[[], None]], None] | None = None,
        on_preconfirm_sync: Callable[[list[str]], None] | None = None,
        get_profile_name: Callable[[], str] | None = None,
        imported_store: ImportedDeckStore | None = None,
        on_deck_imported: Callable[[ImportedDeckLink], None] | None = None,
        on_deck_unlinked: Callable[[], None] | None = None,
        on_link_updated: Callable[[], None] | None = None,
        get_cached_coverage_deck: Callable[[int], MediaDeck | None] | None = None,
        notify: Callable[[str, int], None] | None = None,
    ):
        self.mw = mw
        self.cover_cache = cover_cache
        self.get_settings = get_settings
        self.save_settings = save_settings
        self.get_profile_gen = get_profile_gen
        self.anki_closing = anki_closing
        self.anki_syncing = anki_syncing
        self.open_settings = open_settings
        self.run_background = run_background
        self.schedule = schedule
        self.on_preconfirm_sync = on_preconfirm_sync
        self.get_profile_name = get_profile_name
        self.imported_store = imported_store
        self.on_deck_imported = on_deck_imported
        self.on_deck_unlinked = on_deck_unlinked
        self.on_link_updated = on_link_updated
        self.get_cached_coverage_deck = get_cached_coverage_deck
        self.notify = notify

        self._link_changes: deque[_LinkChange] = deque(maxlen=30)
        self._session_cache = SessionCache(max_entries=160, ttl_seconds=300.0)
        self._username_by_key: dict[str, str] = {}
        self._username_lock = threading.Lock()
        self._dialog: Any = None
        self._update_dialog: Any = None
        self._rate_limiter = RateLimiter()
        self._import_inflight: bool = False
        self._update_check_inflight: bool = False
        self._study_update_check_inflight: bool = False
        self._study_startup_pending: bool = False
        self._polled_decks: dict[int, MediaDeck] = {}
        self._polled_study_decks: dict[int, MediaDeck] = {}
        self._pending_auto_update: dict[tuple[str, int], MediaDeck] = {}
        self._auto_update_attempted: set[tuple[str, int, int, int]] = set()
        self._saving_from_dialog: bool = False
        self._pending_settings_refresh: bool = False

    def _client(self, settings: Settings | None = None) -> JitenClient:
        cfg = settings or self.get_settings()
        return JitenClient(cfg.base_url, cfg.api_key, timeout=25.0)

    def _set_remove_removed_pref(self, checked: bool) -> None:
        if self.anki_closing():
            return
        cur = self.get_settings()
        if cur.importer.remove_removed_new_cards == bool(checked):
            return
        cur.importer.remove_removed_new_cards = bool(checked)
        self._saving_from_dialog = True
        try:
            self.save_settings(cur)
        finally:
            self._saving_from_dialog = False

    def _reset_state(self) -> None:
        self._link_changes.clear()
        self._session_cache.clear()
        self._rate_limiter.clear()
        with self._username_lock:
            self._username_by_key.clear()
        self._import_inflight = False
        self._update_check_inflight = False
        self._study_update_check_inflight = False
        self._study_startup_pending = False
        self._polled_decks.clear()
        self._polled_study_decks.clear()
        self._pending_auto_update.clear()
        self._auto_update_attempted.clear()
        self._pending_settings_refresh = False

    def set_preview_settings(self, settings: Settings | None) -> None:
        """Previews Media titles language live inside an open Deck Importer window."""
        if self._dialog is None or self.anki_closing():
            return
        try:
            self._dialog.set_preview_title_language(settings.title_language if settings is not None else None)
        except RuntimeError:
            self._dialog = None

    def on_settings_saved(self, previous: Settings, settings: Settings) -> None:
        if previous.account_key_id != settings.account_key_id:
            self._session_cache.clear()
            self._rate_limiter.clear()
            self._polled_study_decks.clear()
            self._auto_update_attempted.clear()
            with self._username_lock:
                self._username_by_key.clear()
        if not settings.importer.enabled:
            self._pending_auto_update.clear()
            self.close_dialog()
            return
        if not settings.importer.enable_deck_updates:
            self._pending_auto_update.clear()
            if self._update_dialog is not None:
                try:
                    self._update_dialog.close()
                except RuntimeError:
                    pass
                self._update_dialog = None
            if previous.importer.enable_deck_updates and self.on_link_updated is not None:
                self.on_link_updated()
            return
        if not settings.importer.auto_update_linked_decks:
            self._pending_auto_update.clear()
        if not self._coverage_handles_in_anki(settings):
            self.maybe_check_updates_in_background()
        elif (
            settings.importer.auto_update_linked_decks
            and not previous.importer.auto_update_linked_decks
            and self.get_cached_coverage_deck is not None
            and self.imported_store is not None
            and self.get_profile_name is not None
        ):
            col = getattr(self.mw, "col", None)
            if col is not None:
                cached: dict[int, MediaDeck] = {}
                for link in self.imported_store.live_links(self.get_profile_name(), col):
                    if link.is_study_deck:
                        continue
                    deck = self.get_cached_coverage_deck(link.jiten_deck_id)
                    if deck is not None:
                        cached[deck.deck_id] = deck
                if cached:
                    self.maybe_auto_update_decks(cached)
        if settings.importer.auto_update_linked_decks and not previous.importer.auto_update_linked_decks:
            self.maybe_check_study_updates_in_background(force=True)
        elif not previous.importer.enable_deck_updates and settings.importer.enable_deck_updates:
            self.maybe_check_study_updates_in_background(force=True)
        if self._saving_from_dialog:
            return
        relevant_changed = (
            previous.account_key_id != settings.account_key_id
            or previous.title_language != settings.title_language
            or previous.sync_enabled != settings.sync_enabled
            or previous.importer != settings.importer
        )
        if not relevant_changed:
            return
        if self._import_inflight:
            self._pending_settings_refresh = True
            return
        if self._dialog is not None:
            try:
                self._dialog.update_settings(settings)
            except RuntimeError:
                self._dialog = None

    def _flush_pending_settings_refresh(self) -> None:
        if not self._pending_settings_refresh:
            return
        self._pending_settings_refresh = False
        if self._dialog is not None:
            try:
                self._dialog.update_settings(self.get_settings())
            except RuntimeError:
                self._dialog = None

    def _save_download_prefs(self, options: DownloadOptions) -> None:
        settings = self.get_settings()
        if not settings.importer.remember_download_options:
            return
        new_prefs = options.to_preferences()
        if settings.importer.download_prefs != new_prefs:
            settings.importer.download_prefs = new_prefs
            self._saving_from_dialog = True
            try:
                self.save_settings(settings)
            finally:
                self._saving_from_dialog = False

    def _run_lookup(
        self,
        settings: Settings,
        fetch: Callable[[], Any],
        ok: Callable[[Any], None],
        done: Callable[[Any, Exception | None], None],
    ) -> None:
        limited = self._rate_limiter.check("fixed")
        if limited is not None:
            done(None, limited)
            return

        gen = self.get_profile_gen()

        def success(value: Any) -> None:
            if gen == self.get_profile_gen() and not self.anki_closing():
                ok(value)

        def fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            if self.get_settings().account_key_id == settings.account_key_id:
                self._rate_limiter.record_error("fixed", error)
            done(None, error)

        self.run_background(fetch, success, fail)

    def _invalidate_personal_list_cache(self) -> None:
        prefixes = tuple(f"list:{src}:" for src in AUTH_ONLY_SOURCES) + ("study_count:",)
        self._session_cache.remove_where(lambda key: key.startswith(prefixes))

    def _fetch_decks(
        self,
        query: dict[str, Any],
        done: Callable[[DeckPage | None, Exception | None], None],
    ) -> None:
        settings = self.get_settings()
        source = str(query.get("source") or "catalog")
        cache_key = f"list:{source}:{settings.account_key_id}:{json.dumps(query, sort_keys=True)}"
        hit, cached = self._session_cache.get(cache_key)
        if hit:
            done(cached, None)
            return

        client = self._client(settings)

        def fetch() -> DeckPage:
            if source == "study_decks":
                return client.study_decks(title_filter=str(query.get("title_filter") or ""))
            return client.media_decks(
                source=source,
                title_filter=str(query.get("title_filter") or ""),
                media_type=query.get("media_type"),
                sort_by=str(query.get("sort_by") or "popularity"),
                sort_order=int(query.get("sort_order", 1)),
                limit=int(query.get("limit", 20)),
                offset=int(query.get("offset", 0)),
            )

        def ok(page: DeckPage) -> None:
            self._session_cache.set(cache_key, page, ttl_seconds=180.0)
            done(page, None)

        self._run_lookup(settings, fetch, ok, done)

    @staticmethod
    def _detail_cache_key(settings: Settings, deck_id: int) -> str:
        return f"detail:{settings.account_key_id}:{int(deck_id)}"

    def _get_cached_detail(self, deck_id: int) -> DeckDetailPage | None:
        settings = self.get_settings()
        hit, cached = self._session_cache.get(self._detail_cache_key(settings, deck_id))
        return cached if hit else None

    def _fetch_detail(
        self,
        deck_id: int,
        offset: int,
        done: Callable[[DeckDetailPage | None, Exception | None], None],
    ) -> None:
        settings = self.get_settings()
        client = self._client(settings)

        def fetch() -> DeckDetailPage:
            return client.deck_detail(deck_id, offset=offset)

        def ok(page: DeckDetailPage) -> None:
            key = self._detail_cache_key(settings, deck_id)
            hit, existing = self._session_cache.get(key)
            if offset == 0:
                self._session_cache.set(key, page, ttl_seconds=600.0)
            elif hit and existing is not None:
                merged_subs = list(existing.subdecks)
                seen = {d.deck_id for d in merged_subs}
                for sub in page.subdecks:
                    if sub.deck_id not in seen:
                        seen.add(sub.deck_id)
                        merged_subs.append(sub)
                merged = DeckDetailPage(
                    main_deck=page.main_deck,
                    subdecks=merged_subs,
                    total_items=max(page.total_items, len(merged_subs)),
                    page_size=page.page_size,
                    offset=0,
                )
                self._session_cache.set(key, merged, ttl_seconds=600.0)
            done(page, None)

        self._run_lookup(settings, fetch, ok, done)

    def _resolve_username(self, client: JitenClient, settings: Settings) -> str:
        with self._username_lock:
            cached = self._username_by_key.get(settings.account_key_id)
        if cached:
            return cached
        user = client.me()
        profile_name = user.display_name or user.username
        if not profile_name:
            raise JitenError("server", "Couldn't retrieve your Jiten username.")
        with self._username_lock:
            self._username_by_key[settings.account_key_id] = profile_name
        return profile_name

    @staticmethod
    def _count_cache_key(
        settings: Settings,
        deck_id: int,
        payload: dict[str, Any],
        *,
        study_deck_id: int | None = None,
        media_list_status: int | None = None,
    ) -> str:
        if media_list_status is not None:
            prefix = f"list_count:{int(media_list_status)}:"
            key_id = int(media_list_status)
        elif study_deck_id is not None:
            prefix = f"study_count:{int(study_deck_id)}:"
            key_id = int(study_deck_id)
        else:
            prefix = "count:"
            key_id = deck_id
        return prefix + count_cache_key(key_id, payload, settings.account_key_id)

    def _get_cached_count(
        self,
        deck_id: int,
        payload: dict[str, Any],
        *,
        study_deck_id: int | None = None,
        media_list_status: int | None = None,
    ) -> int | None:
        settings = self.get_settings()
        key = self._count_cache_key(
            settings,
            deck_id,
            payload,
            study_deck_id=study_deck_id,
            media_list_status=media_list_status,
        )
        hit, cached = self._session_cache.get(key)
        return cached if hit else None

    def _fetch_count(
        self,
        deck_id: int,
        payload: dict[str, Any],
        done: Callable[[int | None, Exception | None], None],
        *,
        study_deck_id: int | None = None,
        media_list_status: int | None = None,
    ) -> None:
        settings = self.get_settings()
        key = self._count_cache_key(
            settings,
            deck_id,
            payload,
            study_deck_id=study_deck_id,
            media_list_status=media_list_status,
        )
        hit, cached = self._session_cache.get(key)
        if hit:
            done(cached, None)
            return

        client = self._client(settings)

        def fetch() -> int:
            if media_list_status is not None:
                username = self._resolve_username(client, settings)
                return client.media_list_vocabulary_count(username, media_list_status, payload)
            if study_deck_id is not None:
                return client.study_deck_vocabulary_count(study_deck_id, payload)
            return client.vocabulary_count(deck_id, payload)

        def ok(count: int) -> None:
            self._session_cache.set(key, count, ttl_seconds=300.0)
            done(count, None)

        self._run_lookup(settings, fetch, ok, done)

    def _load_cover(self, cover_name: str, done: Callable[[bytes | None], None]) -> None:
        settings = self.get_settings()
        url = resolve_cover_url(cover_name, settings.base_url)
        if not url:
            done(None)
            return
        cached = self.cover_cache.get_bytes(url)
        if cached is not None:
            done(cached)
            return

        gen = self.get_profile_gen()
        client = self._client(settings)

        def fetch() -> bytes | None:
            fetched = client.fetch_cover(cover_name)
            if fetched is None:
                return None
            data, mime = fetched
            try:
                self.cover_cache.put(url, data, mime)
            except OSError:
                pass
            return data

        def ok(data: bytes | None) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            done(data)

        def fail(_error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            done(None)

        self.run_background(fetch, ok, fail)

    def _list_anki_notetypes(self) -> list[tuple[int, str, list[str]]]:
        return list_anki_notetypes(getattr(self.mw, "col", None))

    def _save_custom_notetype_map(self, notetype_id: int, field_map: dict[str, str]) -> None:
        if self.anki_closing() or notetype_id <= 0 or not field_map:
            return
        cur = self.get_settings()
        key = str(int(notetype_id))
        cleaned = {str(k).strip(): str(v).strip() for k, v in field_map.items() if str(k).strip() and str(v).strip()}
        if not cleaned:
            return
        if cur.importer.custom_note_type_maps.get(key) == cleaned:
            return
        cur.importer.custom_note_type_maps[key] = cleaned
        self._saving_from_dialog = True
        try:
            self.save_settings(cur)
        finally:
            self._saving_from_dialog = False

    def _download_and_import(
        self,
        deck_id: int,
        payload: dict[str, Any],
        parent_deck: str,
        name_prefix: str,
        target_deck_name: str,
        add_to_jiten_sync: bool,
        parent_jiten_deck_id: int | None,
        on_progress: Callable[[str], None],
        on_done: Callable[[ImportResult | None, Exception | None], None],
        *,
        study_deck_id: int | None = None,
        media_list_status: int | None = None,
        link_media_deck: bool = True,
        unique_word_count: int = 0,
        children_deck_count: int = 0,
        target_notetype_id: int | None = None,
        custom_field_map: dict[str, str] | None = None,
    ) -> None:
        if self._import_inflight:
            on_done(None, JitenError("config", "Another deck import is already running."))
            return
        limited = self._rate_limiter.check("download")
        if limited is not None:
            on_done(None, limited)
            return

        use_custom_notetype = bool(target_notetype_id and target_notetype_id > 0 and custom_field_map)
        saved_custom_map = dict(custom_field_map) if use_custom_notetype and custom_field_map else {}
        if use_custom_notetype and target_notetype_id:
            self._save_custom_notetype_map(int(target_notetype_id), saved_custom_map)

        gen = self.get_profile_gen()
        settings = self.get_settings()
        client = self._client(settings)
        self._import_inflight = True

        def download_step() -> str | bytes:
            if media_list_status is not None:
                username = self._resolve_username(client, settings)
                raw = client.download_media_list(username, media_list_status, payload)
            elif study_deck_id is not None:
                raw = client.download_study_deck(study_deck_id, payload)
            else:
                raw = client.download_deck(deck_id, payload)
            if use_custom_notetype:
                validate_apkg_bytes(raw)
                return raw
            return write_temp_apkg(raw)

        def download_ok(downloaded: str | bytes) -> None:
            temp_path = downloaded if isinstance(downloaded, str) else None
            if gen != self.get_profile_gen() or self.anki_closing():
                remove_temp_file(temp_path)
                return
            on_progress("Importing deck into Anki…")

            def import_step(col: Any) -> ImportResult:
                try:
                    if col is None:
                        raise RuntimeError("Collection closed")
                    eff_target = target_deck_name
                    if (
                        eff_target
                        and self.imported_store is not None
                        and self.get_profile_name is not None
                    ):
                        eff_target = self._avoid_linked_name_collision(
                            col,
                            self.get_profile_name(),
                            eff_target,
                            parent_deck=parent_deck,
                            jiten_deck_id=int(deck_id) if link_media_deck else 0,
                            study_deck_id=int(study_deck_id or 0) if (not link_media_deck and study_deck_id) else 0,
                        )
                    if use_custom_notetype and isinstance(downloaded, bytes) and target_notetype_id:
                        custom_name = eff_target or name_prefix
                        return import_custom_notes_into_collection(
                            col,
                            downloaded,
                            target_deck_name=custom_name,
                            target_notetype_id=int(target_notetype_id),
                            field_map=saved_custom_map,
                            parent_deck=parent_deck,
                            settings=settings,
                        )
                    assert temp_path is not None
                    return import_apkg_into_collection(
                        col,
                        temp_path,
                        parent_deck=parent_deck,
                        name_prefix=name_prefix,
                        target_deck_name=eff_target,
                    )
                finally:
                    remove_temp_file(temp_path)

            def import_ok(result: ImportResult) -> None:
                if gen != self.get_profile_gen() or self.anki_closing():
                    return
                self._import_inflight = False
                if add_to_jiten_sync and self.mw.col is not None:
                    self._saving_from_dialog = True
                    try:
                        reg = register_deck_with_sync(
                            self.mw.col,
                            result.primary_deck_id,
                            result.primary_deck_name,
                            result.note_type_ids,
                            new_deck=result.primary_deck_is_new,
                            get_settings=self.get_settings,
                            save_settings=self.save_settings,
                            custom_field_map=saved_custom_map if use_custom_notetype else None,
                        )
                    finally:
                        self._saving_from_dialog = False
                    if reg.tokens and self.on_preconfirm_sync is not None:
                        self.on_preconfirm_sync(reg.tokens)
                    result.sync_status = reg.status
                    result.sync_message = reg.message
                recorded_link: ImportedDeckLink | None = None
                should_record_media = bool(link_media_deck and result.primary_deck_id)
                should_record_study = bool(
                    not link_media_deck and study_deck_id is not None and int(study_deck_id) > 0 and result.primary_deck_id
                )
                if (should_record_media or should_record_study) and self.imported_store is not None and self.get_profile_name is not None:
                    profile = self.get_profile_name()
                    existing_at_anki = self.imported_store.find_by_anki_deck(profile, result.primary_deck_id)
                    collides_other_link = False
                    if existing_at_anki is not None:
                        if should_record_study:
                            collides_other_link = existing_at_anki.study_deck_id != int(study_deck_id or 0)
                        else:
                            collides_other_link = existing_at_anki.is_study_deck or existing_at_anki.jiten_deck_id != int(deck_id)
                    if not collides_other_link:
                        if should_record_study:
                            prior = self.imported_store.find_by_study_deck(profile, int(study_deck_id or 0))
                        else:
                            prior = self.imported_store.find_by_jiten_deck(profile, int(deck_id))
                        merged_nids = list(prior.imported_note_ids) if prior and prior.anki_deck_id == result.primary_deck_id else []
                        seen_nids = set(merged_nids)
                        for nid in result.added_note_ids:
                            if nid not in seen_nids:
                                seen_nids.add(nid)
                                merged_nids.append(nid)
                        merged_keys = list(prior.imported_word_keys) if prior and prior.anki_deck_id == result.primary_deck_id else []
                        seen_keys = set(merged_keys)
                        for key in result.added_word_keys:
                            if key not in seen_keys:
                                seen_keys.add(key)
                                merged_keys.append(key)
                        merged_hashes = (
                            dict(prior.imported_note_hashes)
                            if prior and prior.anki_deck_id == result.primary_deck_id
                            else {}
                        )
                        merged_hashes.update(result.added_note_hashes)
                        merged_word_ids = (
                            dict(prior.imported_note_word_ids)
                            if prior and prior.anki_deck_id == result.primary_deck_id
                            else {}
                        )
                        merged_word_ids.update(result.added_note_word_ids)
                        link_notetype_id = int(target_notetype_id) if (use_custom_notetype and target_notetype_id) else None
                        link_field_map = dict(saved_custom_map) if use_custom_notetype else {}
                        if should_record_study:
                            recorded_link = ImportedDeckLink(
                                anki_deck_id=result.primary_deck_id,
                                jiten_deck_id=0,
                                anki_deck_name=result.primary_deck_name,
                                imported_at=utc_now_iso(),
                                download_payload=dict(payload),
                                jiten_unique_word_count=max(0, int(unique_word_count or 0)),
                                ignore_updates=bool(prior.ignore_updates) if prior else False,
                                imported_note_ids=merged_nids,
                                imported_word_keys=merged_keys,
                                imported_note_hashes=merged_hashes,
                                study_deck_id=int(study_deck_id or 0),
                                study_deck_title=target_deck_name or result.primary_deck_name,
                                target_notetype_id=link_notetype_id,
                                field_map=link_field_map,
                                imported_note_word_ids=merged_word_ids,
                            )
                        else:
                            is_media_study_deck = study_deck_id is not None
                            recorded_link = ImportedDeckLink(
                                anki_deck_id=result.primary_deck_id,
                                jiten_deck_id=int(deck_id),
                                anki_deck_name=result.primary_deck_name,
                                parent_jiten_deck_id=parent_jiten_deck_id,
                                imported_at=utc_now_iso(),
                                download_payload=None if is_media_study_deck else dict(payload),
                                jiten_unique_word_count=0 if is_media_study_deck else max(0, int(unique_word_count or 0)),
                                jiten_children_count=0 if is_media_study_deck else max(0, int(children_deck_count or 0)),
                                dismissed_unique_word_count=None,
                                dismissed_children_count=None,
                                ignore_updates=bool(prior.ignore_updates) if prior else False,
                                imported_note_ids=merged_nids,
                                imported_word_keys=merged_keys,
                                imported_note_hashes=merged_hashes,
                                target_notetype_id=link_notetype_id,
                                field_map=link_field_map,
                                imported_note_word_ids=merged_word_ids,
                            )
                        try:
                            self.imported_store.record(profile, recorded_link)
                        except OSError:
                            pass
                if recorded_link is not None and self.on_deck_imported is not None:
                    self.on_deck_imported(recorded_link)
                self.mw.reset()
                if self._dialog is None and self.notify is not None:
                    self.notify(result.summary(), 5000)
                on_done(result, None)
                self._flush_pending_settings_refresh()

            def import_fail(error: Exception) -> None:
                remove_temp_file(temp_path)
                if gen != self.get_profile_gen() or self.anki_closing():
                    return
                self._import_inflight = False
                if self._dialog is None and self.notify is not None:
                    self.notify(f"Jiten deck import failed: {error}", 7000)
                on_done(None, error)
                self._flush_pending_settings_refresh()

            QueryOp(parent=self.mw, op=import_step, success=import_ok).failure(import_fail).run_in_background()

        def download_fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            self._import_inflight = False
            if self.get_settings().account_key_id == settings.account_key_id:
                self._rate_limiter.record_error("download", error)
            if self._dialog is None and self.notify is not None:
                self.notify(f"Jiten deck download failed: {error}", 7000)
            on_done(None, error)
            self._flush_pending_settings_refresh()

        self.run_background(download_step, download_ok, download_fail)

    def _list_anki_decks(
        self,
        jiten_deck_id: int | None = None,
    ) -> tuple[list[tuple[int, str]], ImportedDeckLink | None, bool]:
        """Returns (available_decks, current_link_for_jiten_deck, had_any_decks_in_profile)."""
        col = getattr(self.mw, "col", None)
        if col is None:
            return [], None, False
        all_decks = list_selectable_decks(col)

        current_link: ImportedDeckLink | None = None
        other_linked_ids: set[int] = set()
        if self.imported_store is not None and self.get_profile_name is not None:
            live_links = self.imported_store.live_links(self.get_profile_name(), col)
            for link in live_links:
                if not link.is_study_deck and jiten_deck_id is not None and link.jiten_deck_id == int(jiten_deck_id):
                    current_link = link
                else:
                    other_linked_ids.add(link.anki_deck_id)

        available = [(did, name) for did, name in all_decks if did not in other_linked_ids]
        return available, current_link, bool(all_decks)

    def _avoid_linked_name_collision(
        self,
        col: Any,
        profile: str,
        target_name: str,
        *,
        parent_deck: str,
        jiten_deck_id: int,
        study_deck_id: int,
    ) -> str:
        """Disambiguates target_name if that Anki deck already exists and is linked to a different Jiten deck."""
        if self.imported_store is None:
            return target_name
        from .importer import _clean_deck_segment
        from ..settings import normalize_parent_deck

        leaf = _clean_deck_segment(target_name)
        if not leaf:
            return target_name
        parent = normalize_parent_deck(parent_deck)

        def full_name(candidate_leaf: str) -> str:
            if parent and candidate_leaf.lower() != parent.lower() and not candidate_leaf.lower().startswith(parent.lower() + "::"):
                return f"{parent}::{candidate_leaf}"
            return candidate_leaf

        existing_id = col.decks.id_for_name(full_name(leaf))
        if existing_id is None:
            return target_name
        existing_link = self.imported_store.find_by_anki_deck(profile, int(existing_id), col)
        if existing_link is None:
            return target_name
        same_target = (
            (study_deck_id > 0 and existing_link.study_deck_id == study_deck_id)
            or (jiten_deck_id > 0 and not existing_link.is_study_deck and existing_link.jiten_deck_id == jiten_deck_id)
        )
        if same_target:
            return target_name
        suffix = "Study Deck" if study_deck_id > 0 else "Jiten"
        candidate = f"{leaf} ({suffix})"
        if col.decks.id_for_name(full_name(candidate)) is None:
            return candidate
        for n in range(2, 100):
            candidate = f"{leaf} ({suffix} {n})"
            if col.decks.id_for_name(full_name(candidate)) is None:
                return candidate
        return candidate

    def _get_link_for_jiten_deck(self, jiten_deck_id: int) -> ImportedDeckLink | None:
        col = getattr(self.mw, "col", None)
        if col is None or self.imported_store is None or self.get_profile_name is None:
            return None
        for link in self.imported_store.live_links(self.get_profile_name(), col):
            if not link.is_study_deck and link.jiten_deck_id == int(jiten_deck_id):
                return link
        return None

    def _get_link_for_study_deck(self, study_deck_id: int) -> ImportedDeckLink | None:
        col = getattr(self.mw, "col", None)
        if col is None or self.imported_store is None or self.get_profile_name is None:
            return None
        for link in self.imported_store.live_links(self.get_profile_name(), col):
            if link.is_study_deck and link.study_deck_id == int(study_deck_id):
                return link
        return None

    def _open_update_from_importer(self, link: ImportedDeckLink, deck: MediaDeck | None = None) -> None:
        self.open_update_dialog(anki_deck_id=link.anki_deck_id, jiten_deck=deck)

    def _get_linked_jiten_ids(self) -> set[int]:
        col = getattr(self.mw, "col", None)
        if col is None or self.imported_store is None or self.get_profile_name is None:
            return set()
        ids: set[int] = set()
        for link in self.imported_store.live_links(self.get_profile_name(), col):
            if link.is_study_deck:
                continue
            ids.add(link.jiten_deck_id)
            if link.parent_jiten_deck_id:
                ids.add(link.parent_jiten_deck_id)
        return ids

    def _unlink_existing_deck(self, jiten_deck_id: int) -> tuple[bool, str]:
        if self.imported_store is None or self.get_profile_name is None:
            return False, "Could not remove deck link."
        try:
            removed = self.imported_store.remove_for_jiten_deck(self.get_profile_name(), int(jiten_deck_id))
        except OSError as error:
            return False, f"Could not remove deck link: {error}"
        if not removed:
            return False, "This deck is not currently linked."
        if self.on_deck_unlinked is not None:
            self.on_deck_unlinked()
        return True, "Unlinked from Jiten."

    def _unlink_anki_deck(self, anki_deck_id: int) -> tuple[bool, str]:
        if self.imported_store is None or self.get_profile_name is None:
            return False, "Could not remove deck link."
        try:
            removed = self.imported_store.remove_for_anki_deck(self.get_profile_name(), int(anki_deck_id))
        except OSError as error:
            return False, f"Could not remove deck link: {error}"
        if not removed:
            return False, "This deck is not currently linked."
        if self.on_deck_unlinked is not None:
            self.on_deck_unlinked()
        return True, "Unlinked from Jiten."

    def _link_existing_deck(
        self,
        jiten_deck_id: int,
        anki_deck_id: int,
        anki_deck_name: str,
        parent_jiten_deck_id: int | None = None,
    ) -> tuple[bool, str]:
        if self.imported_store is None or self.get_profile_name is None:
            return False, "Could not save deck link."
        profile = self.get_profile_name()
        prior = self.imported_store.find_by_jiten_deck(profile, int(jiten_deck_id))
        if prior is not None and not prior.is_study_deck and prior.anki_deck_id == int(anki_deck_id):
            link = replace(
                prior,
                anki_deck_name=anki_deck_name or prior.anki_deck_name,
                parent_jiten_deck_id=(
                    parent_jiten_deck_id if parent_jiten_deck_id is not None else prior.parent_jiten_deck_id
                ),
            )
        else:
            link = ImportedDeckLink(
                anki_deck_id=int(anki_deck_id),
                jiten_deck_id=int(jiten_deck_id),
                anki_deck_name=anki_deck_name,
                parent_jiten_deck_id=parent_jiten_deck_id,
                imported_at=utc_now_iso(),
            )
        try:
            self.imported_store.record(profile, link)
        except OSError as error:
            return False, f"Could not save deck link: {error}"
        if self.on_deck_imported is not None:
            self.on_deck_imported(link)
        settings = self.get_settings()
        if not settings.coverage.enabled:
            if settings.importer.enable_deck_updates:
                return True, f"Linked to {anki_deck_name}. You can update it from its deck gear menu."
            return True, f"Linked to {anki_deck_name}."
        if "in_anki" not in settings.coverage.enabled_tabs:
            return True, f"Linked to {anki_deck_name}. Enable the In Anki tab in Coverage settings to show it."
        if not settings.api_key:
            return True, f"Linked to {anki_deck_name}. Add a Jiten API key in Settings to load coverage."
        return True, f"Linked to {anki_deck_name}. Added to Jiten Coverage (In Anki)."

    def open_importer(
        self,
        *,
        initial_search: str = "",
        preferred_link_deck_id: int | None = None,
        preferred_link_deck_name: str = "",
    ) -> None:
        if self.mw.col is None:
            return
        settings = self.get_settings()
        if not settings.importer.enabled:
            self.open_settings()
            return
        from .ui import ImporterDialog

        if self._dialog is not None:
            try:
                if preferred_link_deck_id is not None or initial_search:
                    self._dialog.focus_for_link(
                        search_text=initial_search,
                        anki_deck_id=preferred_link_deck_id,
                        anki_deck_name=preferred_link_deck_name,
                    )
                else:
                    self._dialog.exit_link_mode()
                self._dialog.raise_()
                self._dialog.activateWindow()
                return
            except RuntimeError:
                self._dialog = None

        self._invalidate_personal_list_cache()
        self._dialog = ImporterDialog(
            parent=self.mw,
            settings=settings,
            on_open_settings=self.open_settings,
            on_fetch_decks=self._fetch_decks,
            on_fetch_detail=self._fetch_detail,
            on_count=self._fetch_count,
            on_get_cached_count=self._get_cached_count,
            on_get_cached_detail=self._get_cached_detail,
            on_load_cover=self._load_cover,
            on_import=self._download_and_import,
            on_save_prefs=self._save_download_prefs,
            on_list_anki_decks=self._list_anki_decks,
            on_link_deck=self._link_existing_deck,
            on_unlink_deck=self._unlink_existing_deck,
            on_get_link=self._get_link_for_jiten_deck,
            on_get_study_link=self._get_link_for_study_deck,
            on_open_update=self._open_update_from_importer,
            on_get_linked_ids=self._get_linked_jiten_ids,
            on_list_notetypes=self._list_anki_notetypes,
            on_save_notetype_map=self._save_custom_notetype_map,
            on_notify=self.notify,
            initial_search=initial_search,
            preferred_link_deck_id=preferred_link_deck_id,
            preferred_link_deck_name=preferred_link_deck_name,
        )
        self._dialog.finished.connect(self._dialog_closed)
        self._dialog.show()

    def open_importer_for_link(self, anki_deck_id: int) -> None:
        col = getattr(self.mw, "col", None)
        if col is None:
            return
        raw_name = ""
        try:
            raw_name = str(col.decks.name(int(anki_deck_id)) or "").strip()
        except Exception:
            raw_name = ""
        leaf = raw_name.split("::")[-1].strip() if raw_name else ""
        if leaf.lower() == "default":
            leaf = ""
        self.open_importer(
            initial_search=leaf,
            preferred_link_deck_id=int(anki_deck_id),
            preferred_link_deck_name=raw_name,
        )

    def _dialog_closed(self, _result: int) -> None:
        self._dialog = None

    def _update_dialog_closed(self, _result: int) -> None:
        self._update_dialog = None

    def _coverage_handles_in_anki(self, settings: Settings) -> bool:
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
        if self.imported_store is None or self.get_profile_name is None or self.anki_closing():
            return False
        settings = self.get_settings()
        if not settings.setup_done or not settings.importer.enabled or not settings.importer.enable_deck_updates:
            return False
        col = getattr(self.mw, "col", None)
        profile = self.get_profile_name()
        link = self.imported_store.find_by_anki_deck(profile, int(anki_deck_id), col)
        if link is None or not link.has_saved_options or link.ignore_updates:
            return False
        if link.is_study_deck:
            sid = int(link.study_deck_id or 0)
            polled_study = self._polled_study_decks.get(sid)
            if polled_study is not None:
                if polled_study.building:
                    return False
                return link.has_update(polled_study.unique_word_count, 0)
            _ts, remote_study = self.imported_store.load_study_update_cache(profile)
            total = remote_study.get(sid)
            if total is None:
                return False
            return link.has_update(total, 0)
        polled = self._polled_decks.get(link.jiten_deck_id)
        if polled is not None:
            return link.has_update(polled.unique_word_count, polled.children_deck_count)
        _ts, remote_counts = self.imported_store.load_update_cache(profile)
        pair = remote_counts.get(link.jiten_deck_id)
        if pair is None:
            return False
        return link.has_update(pair[0], pair[1])

    def maybe_check_study_updates_in_background(self, *, force: bool = False) -> None:
        """Lightweight read-only update check for linked Study Decks via 1 GET /api/srs/study-decks."""
        if (
            self._study_update_check_inflight
            or self.anki_closing()
            or self.anki_syncing()
            or self.imported_store is None
            or self.get_profile_name is None
        ):
            return
        settings = self.get_settings()
        if (
            not settings.setup_done
            or not settings.importer.enabled
            or not settings.importer.enable_deck_updates
            or not settings.api_key.strip()
        ):
            return
        if self._rate_limiter.check("fixed") is not None:
            return
        col = getattr(self.mw, "col", None)
        if col is None:
            return
        profile = self.get_profile_name()
        live_links = self.imported_store.live_links(profile, col)
        eligible = [
            link
            for link in live_links
            if link.is_study_deck and link.has_saved_options and not link.ignore_updates
        ]
        if not eligible:
            return

        now = time.time()
        last_checked, existing_remote = self.imported_store.load_study_update_cache(profile)
        if not force and last_checked > 0 and (now - last_checked) < STUDY_UPDATE_CHECK_INTERVAL_SECONDS:
            return

        gen = self.get_profile_gen()
        client = self._client(settings)
        wanted_ids = {int(link.study_deck_id or 0) for link in eligible if (link.study_deck_id or 0) > 0}
        self._study_startup_pending = False
        self._study_update_check_inflight = True

        def fetch() -> dict[int, MediaDeck]:
            page = client.study_decks()
            found: dict[int, MediaDeck] = {}
            for deck in page.decks:
                sid = int(deck.study_deck_id or 0)
                if sid in wanted_ids and not deck.building:
                    found[sid] = deck
            return found

        def ok(found: dict[int, MediaDeck]) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            self._study_update_check_inflight = False
            self._polled_study_decks.update(found)
            merged_counts = dict(existing_remote)
            for sid, deck in found.items():
                merged_counts[sid] = max(0, int(deck.unique_word_count or 0))
            if self.imported_store is not None:
                try:
                    self.imported_store.save_study_update_cache(profile, time.time(), merged_counts)
                except OSError:
                    pass
                cur_settings = self.get_settings()
                # For legacy Study Deck links with baseline 0 when auto-update is off, seed baseline
                # quietly if total word count matches our imported note count.
                if not cur_settings.importer.auto_update_linked_decks:
                    cur_col = getattr(self.mw, "col", None)
                    for link in self.imported_store.live_links(profile, cur_col):
                        if not link.needs_study_baseline:
                            continue
                        deck = found.get(int(link.study_deck_id or 0))
                        if deck is None or deck.unique_word_count <= 0:
                            continue
                        if deck.unique_word_count == len(link.imported_note_ids):
                            seeded = replace(link, jiten_unique_word_count=int(deck.unique_word_count))
                            try:
                                self.imported_store.update_link(profile, seeded)
                            except OSError:
                                pass
            if found:
                if self.on_link_updated is not None:
                    self.on_link_updated()
                self.maybe_auto_update_decks({}, study_decks_by_id=found)

        def fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            self._study_update_check_inflight = False
            if self.get_settings().account_key_id == settings.account_key_id:
                self._rate_limiter.record_error("fixed", error)

        self.run_background(fetch, ok, fail)

    def maybe_check_updates_in_background(self, *, force: bool = False) -> None:
        """Lightweight read-only update check (at most once per 6h) when Coverage In Anki is off."""
        if (
            self._update_check_inflight
            or self.anki_closing()
            or self.imported_store is None
            or self.get_profile_name is None
        ):
            return
        settings = self.get_settings()
        if not settings.setup_done or not settings.importer.enabled or not settings.importer.enable_deck_updates:
            return
        if not force and self._coverage_handles_in_anki(settings):
            return
        if self._rate_limiter.check("fixed") is not None:
            return
        col = getattr(self.mw, "col", None)
        if col is None:
            return
        profile = self.get_profile_name()
        live_links = self.imported_store.live_links(profile, col)
        eligible = [
            link
            for link in live_links
            if not link.is_study_deck and link.has_saved_options and not link.ignore_updates
        ][:MAX_BG_UPDATE_CHECKS]
        if not eligible:
            return

        now = time.time()
        last_checked, existing_remote = self.imported_store.load_update_cache(profile)
        if not force and last_checked > 0 and (now - last_checked) < UPDATE_CHECK_INTERVAL_SECONDS:
            return

        gen = self.get_profile_gen()
        client = self._client(settings)
        deck_ids = [link.jiten_deck_id for link in eligible]
        self._update_check_inflight = True

        def fetch() -> dict[int, MediaDeck]:
            found: dict[int, MediaDeck] = {}
            for did in deck_ids:
                try:
                    detail = client.deck_detail(did)
                except JitenError as err:
                    if err.kind in ("auth", "rate_limited", "config", "network", "server"):
                        raise
                    continue
                found[did] = detail.main_deck
            return found

        def ok(found: dict[int, MediaDeck]) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            self._update_check_inflight = False
            self._polled_decks.update(found)
            merged_counts = dict(existing_remote)
            for did, deck in found.items():
                merged_counts[did] = (int(deck.unique_word_count or 0), int(deck.children_deck_count or 0))
            if self.imported_store is not None:
                try:
                    self.imported_store.save_update_cache(profile, time.time(), merged_counts)
                except OSError:
                    pass
            if found:
                if self.on_link_updated is not None:
                    self.on_link_updated()
                self.maybe_auto_update_decks(found)

        def fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            self._update_check_inflight = False
            if self.get_settings().account_key_id == settings.account_key_id:
                self._rate_limiter.record_error("fixed", error)

        self.run_background(fetch, ok, fail)

    def on_state_change(self, new_state: str, _old_state: str) -> None:
        """Runs deferred automatic deck updates once the user returns to the main deck screen."""
        if new_state != "deckBrowser" or not self._pending_auto_update:
            return
        queued = dict(self._pending_auto_update)
        self._pending_auto_update.clear()
        media_queued = {did: deck for (kind, did), deck in queued.items() if kind == "media"}
        study_queued = {sid: deck for (kind, sid), deck in queued.items() if kind == "study"}
        self.maybe_auto_update_decks(media_queued, study_decks_by_id=study_queued)

    def _save_update(
        self, profile: str, before: ImportedDeckLink, after: ImportedDeckLink, result: DeckUpdateResult
    ) -> None:
        if self.imported_store is None:
            return
        try:
            self.imported_store.update_link(profile, after)
        except OSError:
            return
        changed = result.added_note_ids or result.removed_note_ids
        if changed:
            status = self.mw.col.undo_status()
            if not status.undo.startswith("Jiten: Update "):
                return
            # Anki merges a multi-deck update into one step.
            if not self._link_changes or self._link_changes[-1].step != status.last_step:
                self._link_changes.append(_LinkChange(status.last_step, [], changed[0], bool(result.added_note_ids)))
            self._link_changes[-1].links.append((before, after))

    def on_undo(self, out: Any) -> None:
        if not out.operation.startswith("Jiten: Update "):
            return
        for change in self._link_changes:
            if change.step == out.counter and not change.undone:
                self._restore_links(change, undo=True)

    def on_operation_did_execute(self, changes: Any) -> None:
        # Anki has no dedicated Redo hook. Check one affected note per undone update
        # so an unrelated operation cannot restore a link just because labels match.
        if not getattr(changes, "note", False) or not any(c.undone for c in self._link_changes):
            return
        col = self.mw.col
        status = col.undo_status()
        if status.undo.startswith("Jiten: Update "):
            for change in self._link_changes:
                if not change.undone:
                    continue
                present = bool(col.db.scalar("select 1 from notes where id=?", change.note_id))
                if present == change.added:
                    self._restore_links(change, undo=False)
                    change.step = status.last_step
        if not status.redo:
            self._link_changes = deque((c for c in self._link_changes if not c.undone), maxlen=self._link_changes.maxlen)

    def _restore_links(self, change: _LinkChange, *, undo: bool) -> None:
        if self.imported_store is None or self.get_profile_name is None:
            return
        profile = self.get_profile_name()
        links = self.imported_store.load(profile)
        positions = {link.anki_deck_id: i for i, link in enumerate(links)}
        for before, after in change.links:
            expected, target = (after, before) if undo else (before, after)
            idx = positions.get(expected.anki_deck_id)
            if idx is None or links[idx] != expected:
                continue  # Never recreate a removed link or overwrite a newer one.
            links[idx] = target
            if undo:
                if after.is_study_deck:
                    self._auto_update_attempted.add(
                        ("study", int(after.study_deck_id or 0), after.jiten_unique_word_count, 0)
                    )
                else:
                    self._auto_update_attempted.add(
                        ("media", after.jiten_deck_id, after.jiten_unique_word_count, after.jiten_children_count)
                    )
        self.imported_store.save(profile, links)
        change.undone = undo
        if self.on_link_updated is not None:
            self.on_link_updated()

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
            or self.anki_closing()
            or self.imported_store is None
            or self.get_profile_name is None
        ):
            return
        settings = self.get_settings()
        if (
            not settings.setup_done
            or not settings.importer.enabled
            or not settings.importer.enable_deck_updates
            or not settings.importer.auto_update_linked_decks
        ):
            return
        col = getattr(self.mw, "col", None)
        if col is None:
            return
        profile = self.get_profile_name()
        live_links = self.imported_store.live_links(profile, col)
        eligible: list[tuple[ImportedDeckLink, MediaDeck]] = []
        for link in live_links:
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
                sig = ("study", sid, int(deck.unique_word_count or 0), 0)
            else:
                deck = decks_by_id.get(link.jiten_deck_id)
                if deck is None:
                    continue
                if not link.has_update(deck.unique_word_count, deck.children_deck_count):
                    continue
                sig = ("media", link.jiten_deck_id, int(deck.unique_word_count or 0), int(deck.children_deck_count or 0))
            if sig in self._auto_update_attempted:
                continue
            eligible.append((link, deck))
        if not eligible:
            return

        def _pending_key(item_link: ImportedDeckLink, item_deck: MediaDeck) -> tuple[str, int]:
            if item_link.is_study_deck:
                return ("study", int(item_link.study_deck_id or 0))
            return ("media", int(item_deck.deck_id))

        # Never modify decks while the user is reviewing, browsing, syncing, or inside a dialog.
        if (
            getattr(self.mw, "state", None) != "deckBrowser"
            or self.anki_syncing()
            or self._import_inflight
            or self._dialog is not None
            or self._update_dialog is not None
        ):
            for _link, deck in eligible:
                self._pending_auto_update[_pending_key(_link, deck)] = deck
            return

        if self._rate_limiter.check("download") is not None:
            return

        gen = self.get_profile_gen()
        client = self._client(settings)
        account = settings.account_key_id
        remove_unstudied = bool(settings.importer.remove_removed_new_cards)
        self._import_inflight = True
        updated_decks: list[str] = []
        total_added = 0
        total_removed = 0

        def finish() -> None:
            if gen != self.get_profile_gen():
                return
            self._import_inflight = False
            if self.anki_closing():
                return
            if self.on_link_updated is not None:
                self.on_link_updated()
            if (total_added > 0 or total_removed > 0) and getattr(self.mw, "state", None) == "deckBrowser":
                self.mw.reset()
            if updated_decks and (total_added > 0 or total_removed > 0) and self.notify is not None:
                parts: list[str] = []
                if total_added:
                    parts.append(f"{total_added:,} {'note' if total_added == 1 else 'notes'} added")
                if total_removed:
                    parts.append(f"{total_removed:,} untouched new {'note' if total_removed == 1 else 'notes'} removed")
                if len(updated_decks) == 1:
                    msg = f"Updated {updated_decks[0]}: {', '.join(parts)}."
                else:
                    msg = f"Updated {len(updated_decks)} Jiten decks: {', '.join(parts)}."
                self.notify(msg, 6000)
            self._flush_pending_settings_refresh()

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
            if gen != self.get_profile_gen():
                return
            if self.anki_closing():
                self._import_inflight = False
                return
            if idx >= len(eligible):
                finish()
                return
            if not still_enabled(self.get_settings()):
                finish()
                return
            # Abort cleanly if user left the deck screen, started syncing, or opened a dialog mid-batch.
            if getattr(self.mw, "state", None) != "deckBrowser" or self._update_dialog is not None or self.anki_syncing():
                for rem_link, rem_deck in eligible[idx:]:
                    self._pending_auto_update[_pending_key(rem_link, rem_deck)] = rem_deck
                finish()
                return

            link, deck = eligible[idx]
            if link.is_study_deck:
                sig = ("study", int(link.study_deck_id or 0), int(deck.unique_word_count or 0), 0)
            else:
                sig = ("media", link.jiten_deck_id, int(deck.unique_word_count or 0), int(deck.children_deck_count or 0))
            self._auto_update_attempted.add(sig)
            payload = dict(link.download_payload or {})

            def fetch_one() -> list[Any]:
                if link.is_study_deck:
                    raw = client.download_study_deck(int(link.study_deck_id or 0), payload)
                else:
                    raw = client.download_deck(link.jiten_deck_id, payload)
                return read_apkg_notes(raw)

            def fetch_ok(incoming: list[Any]) -> None:
                if gen != self.get_profile_gen():
                    return
                if self.anki_closing():
                    self._import_inflight = False
                    return
                if getattr(self.mw, "state", None) != "deckBrowser" or self._update_dialog is not None or self.anki_syncing():
                    self._auto_update_attempted.discard(sig)
                    for rem_link, rem_deck in eligible[idx:]:
                        self._pending_auto_update[_pending_key(rem_link, rem_deck)] = rem_deck
                    finish()
                    return

                cur_settings = self.get_settings()
                if (
                    not still_enabled(cur_settings)
                    or self.imported_store.find_by_anki_deck(profile, link.anki_deck_id) != link
                ):
                    self._auto_update_attempted.discard(sig)
                    finish()
                    return
                allow_removal = remove_unstudied and cur_settings.importer.remove_removed_new_cards

                def apply_one(op_col: Any) -> tuple[DeckUpdatePlan, DeckUpdateResult]:
                    if op_col is None:
                        raise RuntimeError("Collection closed")
                    plan = plan_deck_update(
                        op_col,
                        link,
                        incoming,
                        settings=cur_settings,
                        jiten_title=deck.title_for(cur_settings.title_language),
                        jiten_unique_word_count=int(deck.unique_word_count or 0),
                        jiten_children_count=0 if link.is_study_deck else int(deck.children_deck_count or 0),
                    )
                    res = apply_deck_update(op_col, plan, remove_unstudied=allow_removal)
                    return plan, res

                def apply_ok(outcome: tuple[DeckUpdatePlan, DeckUpdateResult]) -> None:
                    nonlocal total_added, total_removed
                    if gen != self.get_profile_gen():
                        return
                    if self.anki_closing():
                        self._import_inflight = False
                        return
                    plan, res = outcome
                    added_n = len(res.added_note_ids)
                    removed_n = len(res.removed_note_ids)
                    total_added += added_n
                    total_removed += removed_n
                    if added_n or removed_n:
                        updated_decks.append(plan.anki_deck_name or deck.title_for(cur_settings.title_language))
                    updated_link = merge_link_after_update(
                        link,
                        res,
                        unique_word_count=max(0, int(deck.unique_word_count or 0)),
                        children_deck_count=0 if link.is_study_deck else max(0, int(deck.children_deck_count or 0)),
                        imported_at=utc_now_iso(),
                    )
                    self._save_update(profile, link, updated_link, res)
                    # Clear older signatures for this deck (e.g. 1 -> 3 -> 2 -> 3) while keeping
                    # the current sig so an immediate Ctrl+Z Undo isn't immediately re-applied.
                    self._auto_update_attempted = {
                        s for s in self._auto_update_attempted
                        if not (s[0] == sig[0] and s[1] == sig[1] and s != sig)
                    }
                    step(idx + 1)

                def apply_fail(err: Exception) -> None:
                    print(
                        f"Jiten Suite: auto-update apply failed for {link.anki_deck_name or link.anki_deck_id}: {err}"
                    )
                    if gen != self.get_profile_gen():
                        return
                    if self.anki_closing():
                        self._import_inflight = False
                        return
                    step(idx + 1)

                QueryOp(parent=self.mw, op=apply_one, success=apply_ok).failure(apply_fail).run_in_background()

            def fetch_fail(err: Exception) -> None:
                print(
                    f"Jiten Suite: auto-update download failed for {link.anki_deck_name or link.anki_deck_id}: {err}"
                )
                if gen != self.get_profile_gen():
                    return
                if self.anki_closing():
                    self._import_inflight = False
                    return
                if self.get_settings().account_key_id == settings.account_key_id:
                    self._rate_limiter.record_error("download", err)
                if isinstance(err, JitenError) and err.kind in ("rate_limited", "network", "server"):
                    self._auto_update_attempted.discard(sig)
                    if err.kind == "rate_limited":
                        finish()
                        return
                step(idx + 1)

            self.run_background(fetch_one, fetch_ok, fetch_fail)

        step(0)

    def open_update_dialog(
        self,
        *,
        jiten_deck_id: int | None = None,
        anki_deck_id: int | None = None,
        jiten_deck: MediaDeck | None = None,
    ) -> None:
        col = getattr(self.mw, "col", None)
        if col is None or self.imported_store is None or self.get_profile_name is None or self.anki_closing():
            return
        settings = self.get_settings()
        if not settings.setup_done or not settings.importer.enabled or not settings.importer.enable_deck_updates:
            return
        if self._import_inflight:
            if self.notify is not None:
                self.notify("Another Jiten deck import or update is already running.", 4000)
            return
        profile = self.get_profile_name()
        link: ImportedDeckLink | None = None
        if jiten_deck_id is not None:
            link = self.imported_store.find_by_jiten_deck(profile, int(jiten_deck_id), col)
        elif anki_deck_id is not None:
            link = self.imported_store.find_by_anki_deck(profile, int(anki_deck_id), col)
        if link is None:
            if self.notify is not None:
                self.notify("This Anki deck is not linked to a Jiten deck.", 4000)
            return

        if link.is_study_deck and not settings.api_key.strip():
            if self.notify is not None:
                self.notify("Add a Jiten API key in Settings to update this Study Deck.", 4500)
            return

        if self._update_dialog is not None:
            try:
                existing_link = getattr(self._update_dialog, "_link", None)
                if existing_link is not None and existing_link.anki_deck_id == link.anki_deck_id:
                    self._update_dialog.raise_()
                    self._update_dialog.activateWindow()
                    return
                if not getattr(self._update_dialog, "_busy", False):
                    self._update_dialog.close()
                    self._update_dialog = None
                else:
                    self._update_dialog.raise_()
                    self._update_dialog.activateWindow()
                    if self.notify is not None:
                        self.notify("Wait for the current deck update to finish first.", 3500)
                    return
            except RuntimeError:
                self._update_dialog = None

        has_cached_counts = False
        cached_u = 0
        cached_c = 0
        if link.is_study_deck:
            sid = int(link.study_deck_id or 0)
            jiten_deck = self._polled_study_decks.get(sid)
            if jiten_deck is not None:
                has_cached_counts = True
                cached_u = max(0, int(jiten_deck.unique_word_count or 0))
            else:
                _ts, remote_study = self.imported_store.load_study_update_cache(profile)
                total = remote_study.get(sid)
                if total is not None:
                    has_cached_counts = True
                    cached_u = max(0, int(total))
            jiten_title = (
                (jiten_deck.title_for(settings.title_language) if jiten_deck is not None else "")
                or link.study_deck_title
                or link.anki_deck_name
                or f"Jiten Study Deck #{link.study_deck_id}"
            )
            has_badge = link.has_update(cached_u, 0) if has_cached_counts else False
            change_label = link.update_change_label(cached_u, 0) if has_badge else ""
        else:
            if jiten_deck is None and self.get_cached_coverage_deck is not None:
                jiten_deck = self.get_cached_coverage_deck(link.jiten_deck_id)
            if jiten_deck is None:
                jiten_deck = self._polled_decks.get(link.jiten_deck_id)

            has_cached_counts = jiten_deck is not None
            cached_u = max(0, int(jiten_deck.unique_word_count or 0)) if jiten_deck is not None else 0
            cached_c = max(0, int(jiten_deck.children_deck_count or 0)) if jiten_deck is not None else 0
            if jiten_deck is None:
                _ts, remote_counts = self.imported_store.load_update_cache(profile)
                pair = remote_counts.get(link.jiten_deck_id)
                if pair is not None:
                    has_cached_counts = True
                    cached_u, cached_c = max(0, int(pair[0])), max(0, int(pair[1]))

            jiten_title = jiten_deck.title_for(settings.title_language) if jiten_deck is not None else ""
            has_badge = link.has_update(cached_u, cached_c) if has_cached_counts else False
            change_label = link.update_change_label(cached_u, cached_c) if has_badge else ""

        # Track the latest fetched Jiten counts for skip/apply even when opened from deck gear menu.
        latest_counts: dict[str, int | None] = {
            "unique": cached_u if has_cached_counts else None,
            "children": cached_c if has_cached_counts else None,
        }
        latest_link_box: list[ImportedDeckLink] = [link]
        gen = self.get_profile_gen()

        def on_check(
            payload: dict[str, Any],
            done: Callable[[DeckUpdatePlan | None, Exception | None], None],
        ) -> None:
            limited = self._rate_limiter.check("download")
            if limited is not None:
                done(None, limited)
                return
            cur_settings = self.get_settings()
            client = self._client(cur_settings)
            cur_link = latest_link_box[0]

            def fetch_step() -> tuple[list[Any], MediaDeck | None]:
                if cur_link.is_study_deck:
                    sid = int(cur_link.study_deck_id or 0)
                    study_info: MediaDeck | None = None
                    try:
                        page = client.study_decks()
                        for sd in page.decks:
                            if int(sd.study_deck_id or 0) == sid:
                                study_info = sd
                                break
                    except Exception:
                        study_info = self._polled_study_decks.get(sid)
                    raw = client.download_study_deck(sid, payload)
                    incoming = read_apkg_notes(raw)
                    return incoming, study_info
                deck_info = jiten_deck
                try:
                    detail = client.deck_detail(cur_link.jiten_deck_id)
                    deck_info = detail.main_deck
                except Exception:
                    pass
                raw = client.download_deck(cur_link.jiten_deck_id, payload)
                incoming = read_apkg_notes(raw)
                return incoming, deck_info

            def fetch_ok(fetched: tuple[list[Any], MediaDeck | None]) -> None:
                if gen != self.get_profile_gen() or self.anki_closing():
                    return
                incoming, deck_info = fetched
                if deck_info is not None:
                    latest_counts["unique"] = max(0, int(deck_info.unique_word_count or 0))
                    latest_counts["children"] = (
                        0 if cur_link.is_study_deck else max(0, int(deck_info.children_deck_count or 0))
                    )
                    if cur_link.is_study_deck:
                        self._polled_study_decks[int(cur_link.study_deck_id or 0)] = deck_info
                elif cur_link.is_study_deck and latest_counts["unique"] is None and incoming:
                    latest_counts["unique"] = len(incoming)
                    latest_counts["children"] = 0
                title = (
                    deck_info.title_for(cur_settings.title_language)
                    if deck_info is not None
                    else jiten_title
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
                        jiten_children_count=latest_counts["children"],
                    )

                def plan_ok(plan: DeckUpdatePlan) -> None:
                    if gen != self.get_profile_gen() or self.anki_closing():
                        return
                    # If nothing needs adding or removing for a saved-options deck, advance baseline so badge clears.
                    if not plan.has_changes and latest_link_box[0].has_saved_options and self.imported_store is not None:
                        cur = latest_link_box[0]
                        synced = replace(
                            cur,
                            jiten_unique_word_count=(
                                latest_counts["unique"]
                                if latest_counts["unique"] is not None
                                else cur.jiten_unique_word_count
                            ),
                            jiten_children_count=(
                                latest_counts["children"]
                                if latest_counts["children"] is not None
                                else cur.jiten_children_count
                            ),
                            dismissed_unique_word_count=None,
                            dismissed_children_count=None,
                        )
                        latest_link_box[0] = synced
                        try:
                            self.imported_store.update_link(profile, synced)
                        except OSError:
                            pass
                        if self.on_link_updated is not None:
                            self.on_link_updated()
                    done(plan, None)

                def plan_fail(err: Exception) -> None:
                    if gen != self.get_profile_gen() or self.anki_closing():
                        return
                    done(None, err)

                QueryOp(parent=self.mw, op=plan_step, success=plan_ok).failure(plan_fail).run_in_background()

            def fetch_fail(err: Exception) -> None:
                if gen != self.get_profile_gen() or self.anki_closing():
                    return
                if self.get_settings().account_key_id == cur_settings.account_key_id:
                    self._rate_limiter.record_error("download", err)
                done(None, err)

            self.run_background(fetch_step, fetch_ok, fetch_fail)

        def on_apply(
            plan: DeckUpdatePlan,
            remove_unstudied: bool,
            payload: dict[str, Any],
            done: Callable[[DeckUpdateResult | None, Exception | None], None],
        ) -> None:
            if self._import_inflight:
                done(None, JitenError("config", "Another deck operation is already running."))
                return
            self._import_inflight = True

            def apply_step(op_col: Any) -> DeckUpdateResult:
                if op_col is None:
                    raise RuntimeError("Collection closed")
                return apply_deck_update(op_col, plan, remove_unstudied=remove_unstudied)

            def apply_ok(result: DeckUpdateResult) -> None:
                if gen != self.get_profile_gen() or self.anki_closing():
                    return
                self._import_inflight = False
                updated_link = merge_link_after_update(
                    latest_link_box[0],
                    result,
                    unique_word_count=latest_counts["unique"],
                    children_deck_count=latest_counts["children"],
                    imported_at=utc_now_iso(),
                    download_payload=payload,
                )
                self._save_update(profile, latest_link_box[0], updated_link, result)
                latest_link_box[0] = updated_link
                if self.on_link_updated is not None:
                    self.on_link_updated()
                self.mw.reset()
                if self.notify is not None:
                    self.notify(result.summary(plan.anki_deck_name), 5500)
                done(result, None)
                self._flush_pending_settings_refresh()

            def apply_fail(err: Exception) -> None:
                if gen != self.get_profile_gen() or self.anki_closing():
                    return
                self._import_inflight = False
                done(None, err)
                self._flush_pending_settings_refresh()

            QueryOp(parent=self.mw, op=apply_step, success=apply_ok).failure(apply_fail).run_in_background()

        def on_skip() -> None:
            if self.imported_store is None or self.anki_closing():
                return
            cur = latest_link_box[0]
            skipped = replace(
                cur,
                dismissed_unique_word_count=(
                    latest_counts["unique"]
                    if latest_counts["unique"] is not None
                    else cur.jiten_unique_word_count
                ),
                dismissed_children_count=(
                    latest_counts["children"]
                    if latest_counts["children"] is not None
                    else cur.jiten_children_count
                ),
            )
            latest_link_box[0] = skipped
            try:
                self.imported_store.update_link(profile, skipped)
            except OSError:
                pass
            if self.on_link_updated is not None:
                self.on_link_updated()

        def on_set_ignore(ignored: bool) -> None:
            if self.imported_store is None or self.anki_closing():
                return
            updated = replace(latest_link_box[0], ignore_updates=bool(ignored))
            latest_link_box[0] = updated
            try:
                self.imported_store.update_link(profile, updated)
            except OSError:
                pass
            if self.on_link_updated is not None:
                self.on_link_updated()

        def on_set_notetype(notetype_id: int | None, field_map: dict[str, str]) -> None:
            if self.imported_store is None or self.anki_closing():
                return
            cur = latest_link_box[0]
            if notetype_id and notetype_id > 0 and field_map:
                updated = replace(cur, target_notetype_id=int(notetype_id), field_map=dict(field_map))
                self._save_custom_notetype_map(int(notetype_id), field_map)
            else:
                updated = replace(cur, target_notetype_id=None, field_map={})
            latest_link_box[0] = updated
            try:
                self.imported_store.update_link(profile, updated)
            except OSError:
                pass
            if notetype_id and notetype_id > 0 and field_map and self.mw.col is not None:
                cur_settings = self.get_settings()
                already_synced = cur_settings.sync_enabled and any(
                    int(d.deck_id) == int(updated.anki_deck_id)
                    or int(updated.anki_deck_id) in safe_deck_and_child_ids(self.mw.col, int(d.deck_id))
                    for d in cur_settings.decks
                )
                if already_synced:
                    self._saving_from_dialog = True
                    try:
                        reg = register_deck_with_sync(
                            self.mw.col,
                            updated.anki_deck_id,
                            updated.anki_deck_name,
                            [int(notetype_id)],
                            new_deck=False,
                            get_settings=self.get_settings,
                            save_settings=self.save_settings,
                            custom_field_map=field_map,
                        )
                    finally:
                        self._saving_from_dialog = False
                    if reg.status == "conflict" and reg.message:
                        self.notify(reg.message, 8000)
            if self.on_link_updated is not None:
                self.on_link_updated()

        def on_unlink() -> tuple[bool, str]:
            cur = latest_link_box[0]
            if cur.is_study_deck:
                ok, message = self._unlink_anki_deck(cur.anki_deck_id)
            else:
                ok, message = self._unlink_existing_deck(cur.jiten_deck_id)
            if ok and self.notify is not None:
                self.notify(message, 4000)
            return ok, message

        from .update_ui import DeckUpdateDialog

        dialog = DeckUpdateDialog(
            self.mw,
            link=link,
            jiten_title=jiten_title,
            change_label=change_label,
            has_update_badge=has_badge,
            authenticated=bool(settings.api_key.strip()),
            download_prefs=settings.importer.download_prefs,
            default_remove_unstudied=settings.importer.remove_removed_new_cards,
            on_check=on_check,
            on_apply=on_apply,
            on_skip=on_skip,
            on_unlink=on_unlink,
            on_set_ignore=on_set_ignore,
            on_set_remove_pref=self._set_remove_removed_pref,
            coverage_enabled=settings.coverage.enabled,
            notetypes=self._list_anki_notetypes(),
            saved_notetype_maps=dict(settings.importer.custom_note_type_maps),
            on_set_notetype=on_set_notetype,
        )
        self._update_dialog = dialog
        dialog.finished.connect(self._update_dialog_closed)
        dialog.show()

    def open_update_all_dialog(self, targets: list[tuple[int, MediaDeck]]) -> None:
        col = getattr(self.mw, "col", None)
        if col is None or self.imported_store is None or self.get_profile_name is None or self.anki_closing():
            return
        settings = self.get_settings()
        if not settings.setup_done or not settings.importer.enabled or not settings.importer.enable_deck_updates:
            return
        if self._import_inflight:
            if self.notify is not None:
                self.notify("Another Jiten deck import or update is already running.", 4000)
            return
        profile = self.get_profile_name()
        live_links = self.imported_store.live_links(profile, col)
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

        if self._update_dialog is not None:
            try:
                if not getattr(self._update_dialog, "_busy", False):
                    self._update_dialog.close()
                    self._update_dialog = None
                else:
                    self._update_dialog.raise_()
                    self._update_dialog.activateWindow()
                    return
            except RuntimeError:
                self._update_dialog = None

        gen = self.get_profile_gen()
        dialog_box: list[Any] = [None]

        def _is_dialog_closed() -> bool:
            dlg = dialog_box[0]
            if dlg is None:
                return False
            return bool(getattr(dlg, "_closed", False) or self._update_dialog is not dlg)

        def on_check_all(
            on_progress: Callable[[str], None],
            done: Callable[[list[tuple[ImportedDeckLink, DeckUpdatePlan | None, str | None]]], None],
        ) -> None:
            cur_settings = self.get_settings()
            client = self._client(cur_settings)
            results_acc: list[tuple[ImportedDeckLink, DeckUpdatePlan | None, str | None]] = []

            def step(idx: int) -> None:
                if gen != self.get_profile_gen() or self.anki_closing() or _is_dialog_closed():
                    return
                if idx >= len(pairs):
                    done(results_acc)
                    return
                link, deck = pairs[idx]
                name = link.anki_deck_name or deck.title_for(cur_settings.title_language)
                on_progress(f"Checking {idx + 1} of {len(pairs)}: {name}…")
                payload = dict(link.download_payload or {})

                def fetch_one() -> list[Any]:
                    raw = client.download_deck(link.jiten_deck_id, payload)
                    return read_apkg_notes(raw)

                def fetch_ok(incoming: list[Any]) -> None:
                    if gen != self.get_profile_gen() or self.anki_closing() or _is_dialog_closed():
                        return

                    def plan_step(op_col: Any) -> DeckUpdatePlan:
                        if op_col is None:
                            raise RuntimeError("Collection closed")
                        return plan_deck_update(
                            op_col,
                            link,
                            incoming,
                            settings=cur_settings,
                            jiten_title=deck.title_for(cur_settings.title_language),
                            jiten_unique_word_count=max(0, int(deck.unique_word_count or 0)),
                            jiten_children_count=max(0, int(deck.children_deck_count or 0)),
                        )

                    def plan_ok(plan: DeckUpdatePlan) -> None:
                        if gen != self.get_profile_gen() or self.anki_closing() or _is_dialog_closed():
                            return
                        if not plan.has_changes and self.imported_store is not None:
                            synced = replace(
                                link,
                                jiten_unique_word_count=max(0, int(deck.unique_word_count or 0)),
                                jiten_children_count=max(0, int(deck.children_deck_count or 0)),
                                dismissed_unique_word_count=None,
                                dismissed_children_count=None,
                            )
                            try:
                                self.imported_store.update_link(profile, synced)
                            except OSError:
                                pass
                            if self.on_link_updated is not None:
                                self.on_link_updated()
                        results_acc.append((link, plan, None))
                        step(idx + 1)

                    def plan_fail(err: Exception) -> None:
                        if gen != self.get_profile_gen() or self.anki_closing() or _is_dialog_closed():
                            return
                        results_acc.append((link, None, str(err)))
                        step(idx + 1)

                    QueryOp(parent=self.mw, op=plan_step, success=plan_ok).failure(plan_fail).run_in_background()

                def fetch_fail(err: Exception) -> None:
                    if gen != self.get_profile_gen() or self.anki_closing() or _is_dialog_closed():
                        return
                    if self.get_settings().account_key_id == cur_settings.account_key_id:
                        self._rate_limiter.record_error("download", err)
                    results_acc.append((link, None, str(err)))
                    # Stop early on rate limit instead of hammering remaining decks.
                    if isinstance(err, JitenError) and err.kind == "rate_limited":
                        for rem_link, _rem_deck in pairs[idx + 1 :]:
                            results_acc.append((rem_link, None, "Skipped due to rate limit"))
                        done(results_acc)
                        return
                    step(idx + 1)

                self.run_background(fetch_one, fetch_ok, fetch_fail)

            step(0)

        def on_apply_all(
            selected: list[tuple[ImportedDeckLink, DeckUpdatePlan]],
            remove_unstudied: bool,
            done: Callable[[str | None, Exception | None], None],
        ) -> None:
            if self._import_inflight:
                done(None, JitenError("config", "Another deck operation is already running."))
                return
            self._import_inflight = True

            def apply_step(
                op_col: Any,
            ) -> tuple[list[tuple[ImportedDeckLink, DeckUpdatePlan, DeckUpdateResult]], list[tuple[str, Exception]]]:
                if op_col is None:
                    raise RuntimeError("Collection closed")
                deck_word = "deck" if len(selected) == 1 else "decks"
                undo_pos = (
                    op_col.add_custom_undo_entry(f"Jiten: Update {len(selected)} {deck_word}")
                    if hasattr(op_col, "add_custom_undo_entry")
                    else None
                )
                applied: list[tuple[ImportedDeckLink, DeckUpdatePlan, DeckUpdateResult]] = []
                errors: list[tuple[str, Exception]] = []
                try:
                    for link, plan in selected:
                        try:
                            res = apply_deck_update(op_col, plan, remove_unstudied=remove_unstudied)
                            applied.append((link, plan, res))
                        except Exception as err:
                            errors.append((plan.anki_deck_name or link.anki_deck_name or "deck", err))
                finally:
                    if undo_pos is not None and hasattr(op_col, "merge_undo_entries"):
                        op_col.merge_undo_entries(undo_pos)
                return applied, errors

            def apply_ok(
                outcome: tuple[
                    list[tuple[ImportedDeckLink, DeckUpdatePlan, DeckUpdateResult]],
                    list[tuple[str, Exception]],
                ],
            ) -> None:
                if gen != self.get_profile_gen() or self.anki_closing():
                    return
                self._import_inflight = False
                applied, errors = outcome
                if applied:
                    now_iso = utc_now_iso()
                    total_added = 0
                    total_removed = 0
                    for link, plan, res in applied:
                        total_added += len(res.added_note_ids)
                        total_removed += len(res.removed_note_ids)
                        updated_link = merge_link_after_update(
                            link,
                            res,
                            unique_word_count=plan.jiten_unique_word_count,
                            children_deck_count=plan.jiten_children_count,
                            imported_at=now_iso,
                        )
                        self._save_update(profile, link, updated_link, res)
                    if self.on_link_updated is not None:
                        self.on_link_updated()
                    self.mw.reset()
                    parts: list[str] = []
                    if total_added:
                        parts.append(f"{total_added:,} {'note' if total_added == 1 else 'notes'} added")
                    if total_removed:
                        parts.append(f"{total_removed:,} untouched new {'note' if total_removed == 1 else 'notes'} removed")
                    deck_word = "deck" if len(applied) == 1 else "decks"
                    summary = f"Updated {len(applied)} {deck_word}: {', '.join(parts) if parts else 'no changes'}."
                    if errors:
                        first_name, first_err = errors[0]
                        summary += f" ({len(errors)} failed: {first_name}: {first_err})"
                    if self.notify is not None:
                        self.notify(summary, 5500)
                    done(summary, None)
                elif errors:
                    first_name, first_err = errors[0]
                    done(None, RuntimeError(f"{first_name}: {first_err}"))
                else:
                    done("No changes made.", None)
                self._flush_pending_settings_refresh()

            def apply_fail(err: Exception) -> None:
                if gen != self.get_profile_gen() or self.anki_closing():
                    return
                self._import_inflight = False
                done(None, err)
                self._flush_pending_settings_refresh()

            QueryOp(parent=self.mw, op=apply_step, success=apply_ok).failure(apply_fail).run_in_background()

        def on_skip_all() -> None:
            if self.imported_store is None or self.anki_closing():
                return
            for link, deck in pairs:
                skipped = replace(
                    link,
                    dismissed_unique_word_count=max(0, int(deck.unique_word_count or 0)),
                    dismissed_children_count=max(0, int(deck.children_deck_count or 0)),
                )
                try:
                    self.imported_store.update_link(profile, skipped)
                except OSError:
                    pass
            if self.on_link_updated is not None:
                self.on_link_updated()

        from .update_ui import UpdateAllDecksDialog

        dialog = UpdateAllDecksDialog(
            self.mw,
            deck_count=len(pairs),
            default_remove_unstudied=settings.importer.remove_removed_new_cards,
            on_check_all=on_check_all,
            on_apply_all=on_apply_all,
            on_skip_all=on_skip_all,
            on_set_remove_pref=self._set_remove_removed_pref,
        )
        dialog_box[0] = dialog
        self._update_dialog = dialog
        dialog.finished.connect(self._update_dialog_closed)
        dialog.show()

    def close_dialog(self) -> None:
        if self._dialog is not None:
            try:
                self._dialog.force_close()
            except RuntimeError:
                pass
            self._dialog = None
        if self._update_dialog is not None:
            try:
                self._update_dialog.close()
            except RuntimeError:
                pass
            self._update_dialog = None

    def on_anki_sync_finished(self) -> None:
        if self.anki_closing() or self.anki_syncing():
            return
        if self._pending_auto_update and getattr(self.mw, "state", None) == "deckBrowser":
            queued = dict(self._pending_auto_update)
            self._pending_auto_update.clear()
            media_queued = {did: deck for (kind, did), deck in queued.items() if kind == "media"}
            study_queued = {sid: deck for (kind, sid), deck in queued.items() if kind == "study"}
            self.maybe_auto_update_decks(media_queued, study_decks_by_id=study_queued)
        self.maybe_check_study_updates_in_background(force=self._study_startup_pending)

    def on_profile_open(self) -> None:
        self._reset_state()
        settings = self.get_settings()
        if self.schedule is not None and settings.setup_done and settings.importer.enabled:
            scheduled_gen = self.get_profile_gen()
            self._study_startup_pending = True

            def _run_study_startup_check() -> None:
                if scheduled_gen != self.get_profile_gen():
                    return
                self.maybe_check_study_updates_in_background(force=True)

            def _run_media_startup_check() -> None:
                if scheduled_gen != self.get_profile_gen():
                    return
                if not self._coverage_handles_in_anki(self.get_settings()):
                    self.maybe_check_updates_in_background()

            self.schedule(STUDY_UPDATE_STARTUP_DELAY_MS, _run_study_startup_check)
            self.schedule(UPDATE_CHECK_STARTUP_DELAY_MS, _run_media_startup_check)

    def on_profile_close(self) -> None:
        self._reset_state()
        self.close_dialog()
