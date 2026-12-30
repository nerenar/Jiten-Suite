"""Runtime controller for the Jiten Deck Importer module."""

from __future__ import annotations

from dataclasses import replace
import json
import threading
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
from ..imported_decks import ImportedDeckLink, ImportedDeckStore, merge_imported_note_tracking
from ..settings import DeckSync, Settings
from .cache import RateLimiter, SessionCache
from .field_map import is_default_jiten_notetype, list_anki_notetypes
from .importer import (
    ImportResult,
    _clean_deck_segment,
    _destination_deck_name,
    build_note_type_mapping,
    import_apkg_into_collection,
    query_new_card_note_order,
    register_deck_with_sync,
    remove_temp_file,
    validate_apkg_bytes,
    write_temp_apkg,
)
from .update_controller import DeckUpdateController
from .updater import import_custom_notes_into_collection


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

        self._session_cache = SessionCache(max_entries=160, ttl_seconds=300.0)
        self._username_by_key: dict[str, str] = {}
        self._username_lock = threading.Lock()
        self._plus_by_key: dict[str, bool] = {}  # Checked once per session for each account.
        self._dialog: Any = None
        self._rate_limiter = RateLimiter()
        self._import_inflight: bool = False
        self._saving_from_dialog: bool = False
        self._pending_settings_refresh: bool = False
        self._updater = DeckUpdateController(self)

    def is_operation_inflight(self) -> bool:
        return self._import_inflight

    def begin_deck_operation(self) -> bool:
        if self._import_inflight:
            return False
        self._import_inflight = True
        return True

    def end_deck_operation(self) -> None:
        self._import_inflight = False

    def has_open_importer_dialog(self) -> bool:
        return self._dialog is not None

    def make_client(self, settings: Settings | None = None) -> JitenClient:
        cfg = settings or self.get_settings()
        return JitenClient(cfg.base_url, cfg.api_key, timeout=25.0)

    def check_rate_limit(self, bucket: str) -> JitenError | None:
        return self._rate_limiter.check(bucket)

    def record_rate_error(self, bucket: str, account_key_id: str, error: Exception) -> None:
        if self.get_settings().account_key_id == account_key_id:
            self._rate_limiter.record_error(bucket, error)

    def _reset_state(self) -> None:
        self._session_cache.clear()
        self._rate_limiter.clear()
        with self._username_lock:
            self._username_by_key.clear()
        self._plus_by_key.clear()
        self._import_inflight = False
        self._pending_settings_refresh = False
        self._updater.reset_state()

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
            self._updater.on_account_changed()
            with self._username_lock:
                self._username_by_key.clear()
        if not settings.importer.enabled:
            self._updater.pending_auto_update.clear()
            self.close_dialog()
            return
        if not settings.importer.enable_deck_updates:
            self._updater.on_updates_disabled(previous.importer.enable_deck_updates)
        else:
            self._updater.on_settings_updated(previous, settings)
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

    def flush_pending_settings_refresh(self) -> None:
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

    def _check_plus(self, done: Callable[[bool], None]) -> None:
        """Reports whether the account has Jiten+. Says nothing if that can't be checked."""
        settings = self.get_settings()
        key = settings.account_key_id
        if not settings.api_key.strip():
            done(False)
            return
        if key in self._plus_by_key:
            done(self._plus_by_key[key])
            return

        def ok(has_plus: bool) -> None:
            if self.get_settings().account_key_id == key:
                self._plus_by_key[key] = has_plus
                done(has_plus)

        self._run_lookup(settings, self.make_client(settings).has_jiten_plus, ok, lambda _value, _error: None)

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

        client = self.make_client(settings)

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
        client = self.make_client(settings)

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

        client = self.make_client(settings)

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
        client = self.make_client(settings)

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

    def list_anki_notetypes(self) -> list[tuple[int, str, list[str]]]:
        return list_anki_notetypes(getattr(self.mw, "col", None))

    def save_custom_notetype_map(self, notetype_id: int, field_map: dict[str, str]) -> None:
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

    def register_synced_custom_notetype(
        self,
        anki_deck_id: int,
        anki_deck_name: str,
        notetype_id: int,
        field_map: dict[str, str],
    ) -> None:
        col = getattr(self.mw, "col", None)
        if col is None or notetype_id <= 0 or not field_map:
            return
        cur_settings = self.get_settings()
        already_synced = cur_settings.sync_enabled and any(
            int(d.deck_id) == int(anki_deck_id)
            or int(anki_deck_id) in safe_deck_and_child_ids(col, int(d.deck_id))
            for d in cur_settings.decks
        )
        if not already_synced:
            return
        self._saving_from_dialog = True
        try:
            reg = register_deck_with_sync(
                col,
                anki_deck_id,
                anki_deck_name,
                [int(notetype_id)],
                new_deck=False,
                get_settings=self.get_settings,
                save_settings=self.save_settings,
                custom_field_map=field_map,
            )
        finally:
            self._saving_from_dialog = False
        if reg.status == "conflict" and reg.message and self.notify is not None:
            self.notify(reg.message, 8000)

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
        word_count: int = 0,
        children_deck_count: int = 0,
        target_notetype_id: int | None = None,
        custom_field_map: dict[str, str] | None = None,
        separate_deck: bool = False,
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
            self.save_custom_notetype_map(int(target_notetype_id), saved_custom_map)

        gen = self.get_profile_gen()
        settings = self.get_settings()
        client = self.make_client(settings)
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
                    if separate_deck:
                        eff_target = self._unused_deck_name(col, eff_target, parent_deck)
                    elif (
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
                link_save_error: OSError | None = None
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
                            prior = self.imported_store.find_by_study_deck(profile, int(study_deck_id or 0), self.mw.col)
                        else:
                            prior = self.imported_store.find_by_jiten_deck(profile, int(deck_id), self.mw.col)
                        prior_for_deck = prior if (prior and prior.anki_deck_id == result.primary_deck_id) else None
                        tracking = merge_imported_note_tracking(
                            prior_for_deck,
                            added_note_ids=result.added_note_ids,
                            added_word_keys=result.added_word_keys,
                            added_note_hashes=result.added_note_hashes,
                            added_note_word_ids=result.added_note_word_ids,
                        )
                        added_order = query_new_card_note_order(
                            self.mw.col,
                            result.primary_deck_id,
                            result.added_note_ids,
                        )
                        if prior_for_deck is None:
                            expected_order = added_order
                        elif prior_for_deck.expected_new_order:
                            seen_order = set(prior_for_deck.expected_new_order)
                            expected_order = list(prior_for_deck.expected_new_order) + [
                                nid for nid in added_order if nid not in seen_order
                            ]
                        else:
                            expected_order = []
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
                                imported_note_ids=tracking.note_ids,
                                expected_new_order=expected_order,
                                imported_word_keys=tracking.word_keys,
                                imported_note_hashes=tracking.note_hashes,
                                study_deck_id=int(study_deck_id or 0),
                                study_deck_title=target_deck_name or result.primary_deck_name,
                                target_notetype_id=link_notetype_id,
                                field_map=link_field_map,
                                imported_note_word_ids=tracking.note_word_ids,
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
                                jiten_word_count=0 if is_media_study_deck else max(0, int(word_count or 0)),
                                jiten_children_count=0 if is_media_study_deck else max(0, int(children_deck_count or 0)),
                                dismissed_unique_word_count=None,
                                dismissed_children_count=None,
                                ignore_updates=bool(prior.ignore_updates) if prior else False,
                                imported_note_ids=tracking.note_ids,
                                expected_new_order=expected_order,
                                imported_word_keys=tracking.word_keys,
                                imported_note_hashes=tracking.note_hashes,
                                target_notetype_id=link_notetype_id,
                                field_map=link_field_map,
                                imported_note_word_ids=tracking.note_word_ids,
                            )
                        try:
                            replaced_link = self.imported_store.replaced_by(profile, recorded_link)
                            self.imported_store.record(profile, recorded_link)
                            # Undoing a new deck hides its link by itself, unless it replaced an older link.
                            if result.added_note_ids and (replaced_link is not None or not result.primary_deck_is_new):
                                self._updater.track_import(replaced_link, recorded_link, result.added_note_ids[0])
                        except OSError as err:
                            link_save_error = err
                            recorded_link = None
                if recorded_link is not None and self.on_deck_imported is not None:
                    self.on_deck_imported(recorded_link)
                self.mw.reset()
                if link_save_error is not None and self.notify is not None:
                    self.notify(
                        f"Deck imported into Anki, but could not save Jiten link: {link_save_error}",
                        8000,
                    )
                elif self._dialog is None and self.notify is not None:
                    self.notify(result.summary(), 5000)
                on_done(result, None)
                self.flush_pending_settings_refresh()

            def import_fail(error: Exception) -> None:
                remove_temp_file(temp_path)
                if gen != self.get_profile_gen() or self.anki_closing():
                    return
                self._import_inflight = False
                if self._dialog is None and self.notify is not None:
                    self.notify(f"Jiten deck import failed: {error}", 7000)
                on_done(None, error)
                self.flush_pending_settings_refresh()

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
            self.flush_pending_settings_refresh()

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

    @staticmethod
    def _unused_deck_name(col: Any, target_name: str, parent_deck: str) -> str:
        """target_name, or "target_name (2)" and so on if Anki already has that deck."""
        leaf = name = _clean_deck_segment(target_name) or "Jiten Deck"
        number = 1
        while col.decks.id_for_name(_destination_deck_name(name, parent_deck)) is not None:
            number += 1
            name = f"{leaf} ({number})"
        return name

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
        leaf = _clean_deck_segment(target_name)
        if not leaf:
            return target_name

        def full_name(candidate_leaf: str) -> str:
            return _destination_deck_name(candidate_leaf, parent_deck)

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

    def _cards_in_destination(
        self,
        target_deck_name: str,
        parent_deck: str,
        *,
        jiten_deck_id: int = 0,
        study_deck_id: int = 0,
    ) -> tuple[str, int]:
        """Returns (deck name, card count) for the Anki deck an import would go into, or ("", 0) if it's new."""
        col = getattr(self.mw, "col", None)
        if col is None or not target_deck_name:
            return "", 0
        if self.imported_store is not None and self.get_profile_name is not None:
            target_deck_name = self._avoid_linked_name_collision(
                col,
                self.get_profile_name(),
                target_deck_name,
                parent_deck=parent_deck,
                jiten_deck_id=jiten_deck_id,
                study_deck_id=study_deck_id,
            )
        name = _destination_deck_name(target_deck_name, parent_deck)
        did = col.decks.id_for_name(name) if name else None
        if did is None:
            return "", 0
        return name, int(col.db.scalar("select count() from cards where did = ? or odid = ?", did, did) or 0)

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

    def _get_linked_study_ids(self) -> set[int]:
        col = getattr(self.mw, "col", None)
        if col is None or self.imported_store is None or self.get_profile_name is None:
            return set()
        return {
            int(link.study_deck_id)
            for link in self.imported_store.live_links(self.get_profile_name(), col)
            if link.is_study_deck and (link.study_deck_id or 0) > 0
        }

    def unlink_link(self, link: ImportedDeckLink) -> tuple[bool, str]:
        if link.is_study_deck:
            return self._unlink_anki_deck(link.anki_deck_id)
        return self._unlink_existing_deck(link.jiten_deck_id)

    def confirm_and_unlink(self, anki_deck_id: int) -> None:
        """Unlinks a deck from its gear menu, after asking."""
        col = getattr(self.mw, "col", None)
        if col is None or self.imported_store is None or self.get_profile_name is None or self.anki_closing():
            return
        if self.is_operation_inflight():
            self._notify_unlink("Another Jiten deck import or update is already running.")
            return
        profile = self.get_profile_name()
        link = self.imported_store.find_by_anki_deck(profile, int(anki_deck_id), col)
        if link is None:
            return
        from .update_ui import confirm_unlink

        gen = self.get_profile_gen()
        settings = self.get_settings()
        accepted = confirm_unlink(
            self.mw, link, coverage_enabled=settings.coverage.enabled,
            updates_enabled=settings.importer.enable_deck_updates, in_sync=self.is_in_sync(anki_deck_id))
        if not accepted or gen != self.get_profile_gen() or self.anki_closing():
            return
        if not self.imported_store.is_linked(profile, link):
            self._notify_unlink("This deck's link to Jiten has changed. Nothing was unlinked.")
            return
        _ok, message = self.unlink_link(link)
        self._notify_unlink(message)

    def _notify_unlink(self, message: str) -> None:
        if self.notify is not None:
            self.notify(message, 4000)

    def _after_unlink(self) -> None:
        if self.on_deck_unlinked is not None:
            self.on_deck_unlinked()
        if self._dialog is not None:
            try:
                self._dialog.refresh_links()
            except RuntimeError:
                self._dialog = None

    def _unlink_existing_deck(self, jiten_deck_id: int) -> tuple[bool, str]:
        if self.imported_store is None or self.get_profile_name is None:
            return False, "Could not remove deck link."
        try:
            removed = self.imported_store.remove_for_jiten_deck(self.get_profile_name(), int(jiten_deck_id))
        except OSError as error:
            return False, f"Could not remove deck link: {error}"
        if not removed:
            return False, "This deck is not currently linked."
        self._after_unlink()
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
        self._after_unlink()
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
        return True, f"Linked to {anki_deck_name}. Added to Jiten Coverage."

    def is_in_sync(self, anki_deck_id: int) -> bool:
        """Whether Jiten Sync is on and syncs at least some of the deck's cards, itself or through a parent."""
        from ..sync.collect import syncs_some_cards

        col = getattr(self.mw, "col", None)
        settings = self.get_settings()
        return col is not None and settings.sync_enabled and syncs_some_cards(col, int(anki_deck_id), settings.decks)

    def _sync_state(self, anki_deck_id: int) -> str:
        """Whether a deck can be added to Jiten Sync: "available", "synced", or "" if Sync is off."""
        col = getattr(self.mw, "col", None)
        settings = self.get_settings()
        if col is None or not settings.sync_enabled:
            return ""
        from ..sync.collect import unsynced_note_types

        covered = self.is_in_sync(anki_deck_id)
        return "synced" if covered and not unsynced_note_types(col, int(anki_deck_id), settings.decks) else "available"

    def _add_linked_deck_to_sync(self, anki_deck_id: int, parent: Any) -> str:
        """Adds a linked deck to Jiten Sync, asking for the fields unless it only has Jiten's own note type.

        If a synced deck already contains it, only the note types that don't sync yet are added. They're never added
        to a parent deck, since that would start syncing its other subdecks too.
        """
        from ..sync.collect import unsynced_note_types
        from ..sync.ui import DeckDialog

        col = getattr(self.mw, "col", None)
        if col is None or self._sync_state(anki_deck_id) != "available":
            return ""
        decks = self.get_settings().decks
        note_types = unsynced_note_types(col, int(anki_deck_id), decks)
        if not note_types:
            return "Not added to Jiten Sync, because the deck has no cards yet."
        if all(is_default_jiten_notetype(name) for _mid, name, _count in note_types):
            mappings = {int(mid): build_note_type_mapping(col, int(mid)) for mid, _name, _count in note_types}
            chosen = DeckSync(
                deck_id=int(anki_deck_id),
                deck_name=str(col.decks.name(int(anki_deck_id))),
                note_types={mid: mapped for mid, mapped in mappings.items() if mapped is not None},
            )
            if not chosen.note_types:
                return "Not added to Jiten Sync."
        else:
            gen = self.get_profile_gen()
            names = [col.decks.name_if_exists(deck.deck_id) or deck.deck_name for deck in decks]
            dialog = DeckDialog(
                parent, col, None, set(), existing_names=names, only_deck_id=int(anki_deck_id),
                only_note_types={int(mid) for mid, _name, _count in note_types})
            accepted = dialog.exec()
            if gen != self.get_profile_gen() or self.anki_closing():
                return ""
            chosen = dialog.result_deck if accepted else None
            if chosen is None:
                return "Not added to Jiten Sync."
            if self._sync_state(anki_deck_id) != "available":
                return ""
        self._saving_from_dialog = True
        try:
            settings = self.get_settings()
            own = next((deck for deck in settings.decks if deck.deck_id == chosen.deck_id), None)
            if own is not None:
                own.note_types = {**own.note_types, **chosen.note_types}
            else:
                settings.decks.append(chosen)
            self.save_settings(settings)
        except Exception as error:
            return f"Could not save to Jiten Sync: {error}"
        finally:
            self._saving_from_dialog = False
        return "Added to Jiten Sync. Run Jiten Sync to preview the changes."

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
            on_check_plus=self._check_plus,
            on_import=self._download_and_import,
            on_save_prefs=self._save_download_prefs,
            on_list_anki_decks=self._list_anki_decks,
            on_link_deck=self._link_existing_deck,
            on_unlink_deck=self._unlink_existing_deck,
            on_get_sync_state=self._sync_state,
            on_add_to_sync=self._add_linked_deck_to_sync,
            on_get_link=self._get_link_for_jiten_deck,
            on_get_study_link=self._get_link_for_study_deck,
            on_open_update=self._open_update_from_importer,
            on_count_destination=self._cards_in_destination,
            on_get_linked_ids=self._get_linked_jiten_ids,
            on_get_linked_study_ids=self._get_linked_study_ids,
            on_list_notetypes=self.list_anki_notetypes,
            on_save_notetype_map=self.save_custom_notetype_map,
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

    def has_cached_update_for_anki_deck(self, anki_deck_id: int) -> bool:
        """Returns True if Importer's fallback update cache shows an update for anki_deck_id."""
        return self._updater.has_cached_update_for_anki_deck(anki_deck_id)

    def maybe_check_study_updates_in_background(self, *, force: bool = False) -> None:
        """Lightweight read-only update check for linked Study Decks via 1 GET /api/srs/study-decks."""
        self._updater.maybe_check_study_updates_in_background(force=force)

    def maybe_check_updates_in_background(self, *, force: bool = False) -> None:
        """Lightweight read-only update check (at most once per 6h) when Coverage In Anki is off."""
        self._updater.maybe_check_updates_in_background(force=force)

    def on_state_change(self, new_state: str, _old_state: str) -> None:
        """Runs deferred automatic deck updates once the user returns to the main deck screen."""
        self._updater.on_state_change(new_state, _old_state)

    def on_undo(self, out: Any) -> None:
        self._updater.on_undo(out)

    def on_operation_did_execute(self, changes: Any) -> None:
        self._updater.on_operation_did_execute(changes)

    def maybe_auto_update_decks(
        self,
        decks_by_id: dict[int, MediaDeck],
        *,
        study_decks_by_id: dict[int, MediaDeck] | None = None,
    ) -> None:
        """Automatically updates eligible linked decks when opt-in auto-update is enabled on deckBrowser."""
        self._updater.maybe_auto_update_decks(decks_by_id, study_decks_by_id=study_decks_by_id)

    def open_update_dialog(
        self,
        *,
        jiten_deck_id: int | None = None,
        anki_deck_id: int | None = None,
        jiten_deck: MediaDeck | None = None,
    ) -> None:
        self._updater.open_update_dialog(
            jiten_deck_id=jiten_deck_id,
            anki_deck_id=anki_deck_id,
            jiten_deck=jiten_deck,
        )

    def open_update_all_dialog(self, targets: list[tuple[int, MediaDeck]]) -> None:
        self._updater.open_update_all_dialog(targets)

    def close_dialog(self) -> None:
        if self._dialog is not None:
            try:
                self._dialog.force_close()
            except RuntimeError:
                pass
            self._dialog = None
        self._updater.close_dialog()

    def on_anki_sync_finished(self) -> None:
        self._updater.on_anki_sync_finished()

    def on_profile_open(self) -> None:
        self._reset_state()
        if self.imported_store is not None and self.get_profile_name is not None:
            try:
                self.imported_store.prune_missing(self.get_profile_name(), getattr(self.mw, "col", None))
            except OSError as error:
                print(f"Jiten Suite: could not remove links to deleted decks: {error}")
        self._updater.schedule_startup_checks()

    def on_profile_close(self) -> None:
        self._reset_state()
        self.close_dialog()
