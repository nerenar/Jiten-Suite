"""Runtime controller for Jiten Card Info (answer-side Reviewer/Previewer bar and Browser menu)."""

from __future__ import annotations

import base64
import json
import random
import secrets
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable

from aqt.qt import QAction

from ..anki_helpers import find_sync_mapping
from ..client import (
    AudioSettings,
    CustomExampleSentence,
    CustomFrequencyList,
    DifficultySentencesPage,
    ExampleSentence,
    JitenClient,
    JitenError,
    TtsAudio,
    WordFrequencyRanks,
    address_problem,
)
from ..importer.cache import RateLimiter, SessionCache
from ..importer.field_map import note_type_mapping_from_field_map
from ..qt_helpers import open_url_safely
from ..settings import CardInfoSettings, Settings
from ..sync.snapshot import SnapshotStore
from .extract import extract_jiten_word_id, extract_word_and_reading
from .render import (
    _ICON_SPEAKER,
    _ICON_STOP,
    format_favourite_text,
    place_card_info,
    render_card_info,
    render_card_info_inner,
)

MAX_ACTIVE_STATES = 8
SENTENCES_PER_BATCH = 3
DIFF_BAND_SIZE = 0.5
READABLE_AUTO_CONTINUE_PAGES = 4
READABLE_FALLBACK_PLUS_NOTE = "Readable (i+1) sentences require Jiten+. Showing random sentences."
READABLE_FALLBACK_KEY_NOTE = "Readable (i+1) sentences require an API key and Jiten+. Showing random sentences."
READABLE_FALLBACK_AUTH_NOTE = "Your Jiten API key was rejected. Showing random sentences."


def _webview_of(context: Any) -> Any:
    """Returns the webview for either a Reviewer (.web) or Previewer (._web)."""
    return getattr(context, "web", None) or getattr(context, "_web", None)


def _stop_anki_audio() -> None:
    """Stops Anki's built-in audio player so Jiten TTS does not overlap card audio."""
    try:
        from aqt.sound import av_player

        if hasattr(av_player, "clear_queue_and_maybe_interrupt"):
            av_player.clear_queue_and_maybe_interrupt()
    except Exception:
        pass


@dataclass
class _SentenceCacheEntry:
    sentences: list[ExampleSentence] = field(default_factory=list)
    exhausted: bool = False
    next_band_min: float = 0.0
    next_band_max: float = 0.0
    readable_seed: int = 0
    readable_cursor: dict[str, int] | None = None
    readable_buffer: list[ExampleSentence] = field(default_factory=list)
    readable_fallback: bool = False
    info_note: str = ""


@dataclass
class _CardState:
    nonce: str
    card_id: int
    word: str
    reading: str
    parse_words: bool
    word_id: int | None = None
    reading_index: int | None = None
    expanded: bool = False
    loading: bool = False
    loading_more: bool = False
    audio_loading_key: str = ""
    fav_busy_key: str = ""
    error: str = ""
    info_note: str = ""
    known_states: list[int] | None = None
    ranks: WordFrequencyRanks | None = None
    ranks_has_lists: bool = False
    custom_sentences: list[CustomExampleSentence] = field(default_factory=list)
    custom_sentences_loaded: bool = False
    sentences: list[ExampleSentence] = field(default_factory=list)
    seen_deck_ids: list[int] = field(default_factory=list)
    exhausted: bool = False
    sentence_sig: str = ""
    next_band_min: float = 0.0
    next_band_max: float = 0.0
    readable_seed: int = 0
    readable_cursor: dict[str, int] | None = None
    readable_buffer: list[ExampleSentence] = field(default_factory=list)
    readable_fallback: bool = False


def _sentence_sig(ci: CardInfoSettings) -> str:
    media = ",".join(str(m) for m in ci.sentence_media_types)
    if ci.sentence_mode == "readable":
        statuses = ",".join(str(s) for s in ci.readable_statuses)
        return f"{ci.sentence_mode}:{media}:{statuses}"
    return f"{ci.sentence_mode}:{media}"


def _reset_sentence_state(state: _CardState, sig: str) -> None:
    state.sentences = []
    state.seen_deck_ids = []
    state.exhausted = False
    state.sentence_sig = sig
    state.next_band_min = 0.0
    state.next_band_max = 0.0
    state.readable_seed = 0
    state.readable_cursor = None
    state.readable_buffer = []
    state.readable_fallback = False
    state.info_note = ""


class CardInfoController:
    def __init__(
        self,
        *,
        mw: Any,
        store: SnapshotStore,
        get_settings: Callable[[], Settings],
        save_settings: Callable[[Settings], None] | None = None,
        get_profile_gen: Callable[[], int],
        anki_closing: Callable[[], bool],
        open_settings: Callable[[], None] | None = None,
        notify: Callable[[str, int], None],
        run_background: Callable[[Callable[[], Any], Callable[[Any], None], Callable[[Exception], None]], None],
        schedule: Callable[[int, Callable[[], None]], None] | None = None,
        confirm_delete: Callable[[str], bool] | None = None,
        get_note_word_ids: Callable[[], dict[int, tuple[int, int]]] | None = None,
        get_deck_field_maps: Callable[[], dict[tuple[int, int], dict[str, str]]] | None = None,
    ):
        self.mw = mw
        self.store = store
        self.get_settings = get_settings
        self.save_settings = save_settings
        self.get_profile_gen = get_profile_gen
        self.anki_closing = anki_closing
        self.open_settings = open_settings
        self.notify = notify
        self.run_background = run_background
        self.schedule = schedule
        self._confirm_delete = confirm_delete
        self._get_note_word_ids = get_note_word_ids
        self._note_word_ids_cache: dict[int, tuple[int, int]] | None = None
        self._get_deck_field_maps = get_deck_field_maps
        self._deck_field_maps_cache: dict[tuple[int, int], dict[str, str]] | None = None

        self._states: OrderedDict[str, _CardState] = OrderedDict()
        self._preview_webs: weakref.WeakSet[Any] = weakref.WeakSet()
        self._status_cache = SessionCache(max_entries=200, ttl_seconds=300.0)
        self._ranks_cache = SessionCache(max_entries=200, ttl_seconds=1800.0)
        self._custom_sent_cache = SessionCache(max_entries=120, ttl_seconds=600.0)
        self._sent_cache = SessionCache(max_entries=120, ttl_seconds=900.0)
        self._audio_settings_cache = SessionCache(max_entries=4, ttl_seconds=600.0)
        self._audio_clip_cache = SessionCache(max_entries=64, ttl_seconds=1800.0)
        self._rate_limiter = RateLimiter()
        self._ranks_dialog: Any = None
        self._preview_settings: Settings | None = None
        self._preview_saved_sentences: dict[str, dict[str, Any]] = {}
        self._preview_fetch_gen: int = 0
        self._audio_active: bool = False
        self._loaded_freq_lists: list[Any] | None = None
        self._loaded_freq_lists_key: str = ""
        self._loaded_freq_lists_no_plus_key: str = ""

    def _track_context_web(self, context: Any) -> Any:
        web = _webview_of(context)
        reviewer = getattr(self.mw, "reviewer", None)
        if web is not None and context is not reviewer:
            try:
                self._preview_webs.add(web)
            except TypeError:
                pass
        return web

    def _clear_caches(self) -> None:
        self._status_cache.clear()
        self._ranks_cache.clear()
        self._custom_sent_cache.clear()
        self._sent_cache.clear()
        self._audio_settings_cache.clear()
        self._audio_clip_cache.clear()
        self._rate_limiter.clear()
        self._loaded_freq_lists = None
        self._loaded_freq_lists_key = ""
        self._loaded_freq_lists_no_plus_key = ""
        self._note_word_ids_cache = None
        self._deck_field_maps_cache = None

    def invalidate_note_word_ids(self) -> None:
        self._note_word_ids_cache = None
        self._deck_field_maps_cache = None

    def _lookup_stored_word_id(self, note_id: int) -> tuple[int, int] | None:
        if note_id <= 0 or self._get_note_word_ids is None:
            return None
        if self._note_word_ids_cache is None:
            try:
                self._note_word_ids_cache = dict(self._get_note_word_ids() or {})
            except Exception:
                self._note_word_ids_cache = {}
        return self._note_word_ids_cache.get(note_id)

    def _lookup_deck_field_map(self, deck_id: int, mid: int) -> dict[str, str] | None:
        if deck_id <= 0 or mid <= 0 or self._get_deck_field_maps is None:
            return None
        if self._deck_field_maps_cache is None:
            try:
                self._deck_field_maps_cache = dict(self._get_deck_field_maps() or {})
            except Exception:
                self._deck_field_maps_cache = {}
        return self._deck_field_maps_cache.get((int(deck_id), int(mid)))

    def _render_settings(self) -> Settings:
        return self._preview_settings if self._preview_settings is not None else self.get_settings()

    def _stash_sentence_state(self, state: _CardState) -> None:
        if state.nonce in self._preview_saved_sentences:
            return
        self._preview_saved_sentences[state.nonce] = {
            "sentences": list(state.sentences),
            "seen_deck_ids": list(state.seen_deck_ids),
            "exhausted": state.exhausted,
            "next_band_min": state.next_band_min,
            "next_band_max": state.next_band_max,
            "readable_seed": state.readable_seed,
            "readable_cursor": dict(state.readable_cursor) if state.readable_cursor is not None else None,
            "readable_buffer": list(state.readable_buffer),
            "readable_fallback": state.readable_fallback,
            "info_note": state.info_note,
            "sentence_sig": state.sentence_sig,
            "error": state.error,
        }

    def _restore_stashed_sentences(self) -> None:
        for nonce, snap in list(self._preview_saved_sentences.items()):
            st = self._states.get(nonce)
            if st is None:
                continue
            st.sentences = list(snap["sentences"])
            st.seen_deck_ids = list(snap["seen_deck_ids"])
            st.exhausted = bool(snap["exhausted"])
            st.next_band_min = float(snap["next_band_min"])
            st.next_band_max = float(snap["next_band_max"])
            st.readable_seed = int(snap["readable_seed"])
            st.readable_cursor = dict(snap["readable_cursor"]) if snap["readable_cursor"] is not None else None
            st.readable_buffer = list(snap["readable_buffer"])
            st.readable_fallback = bool(snap["readable_fallback"])
            st.info_note = str(snap["info_note"])
            st.sentence_sig = str(snap["sentence_sig"])
            st.error = str(snap["error"])
            st.loading = False
        self._preview_saved_sentences.clear()

    def _active_reviewer_expanded_state(self) -> tuple[Any, _CardState] | None:
        if getattr(self.mw, "state", None) != "review":
            return None
        reviewer = getattr(self.mw, "reviewer", None)
        if reviewer is None or getattr(reviewer, "state", None) != "answer":
            return None
        card = getattr(reviewer, "card", None)
        if card is None:
            return None
        cid = int(getattr(card, "id", 0) or 0)
        st = next((s for s in reversed(self._states.values()) if s.card_id == cid), None)
        if st is None or not st.expanded:
            return None
        return reviewer, st

    def set_preview_settings(self, settings: Settings | None) -> None:
        """Temporarily previews Card Info display settings; debounces sentence refetches when needed."""
        if self.anki_closing():
            return
        old = self._render_settings()
        self._preview_settings = settings
        new = self._render_settings()
        if settings is None:
            self._preview_fetch_gen += 1
            restored = bool(self._preview_saved_sentences)
            self._restore_stashed_sentences()
            if (
                not restored
                and old.setup_done == new.setup_done
                and old.title_language == new.title_language
                and old.card_info == new.card_info
            ):
                return
            self._refresh_active_reviewer(new, allow_fetch=False)
            return

        if (
            old.setup_done == new.setup_done
            and old.title_language == new.title_language
            and old.card_info == new.card_info
        ):
            return

        sent_query_changed = _sentence_sig(old.card_info) != _sentence_sig(new.card_info)
        self._refresh_active_reviewer(new, allow_fetch=False)

        if not sent_query_changed:
            return
        if not new.setup_done or not new.card_info.enabled or not new.card_info.show_example_sentences:
            return
        active = self._active_reviewer_expanded_state()
        if active is None:
            return
        _reviewer, st = active
        self._stash_sentence_state(st)
        self._preview_fetch_gen += 1
        req_gen = self._preview_fetch_gen
        profile_gen = self.get_profile_gen()

        def run_fetch() -> None:
            if (
                req_gen != self._preview_fetch_gen
                or profile_gen != self.get_profile_gen()
                or self._preview_settings is None
                or self.anki_closing()
            ):
                return
            cur_active = self._active_reviewer_expanded_state()
            if cur_active is None:
                return
            cur_rev, cur_st = cur_active
            cur = self._render_settings()
            if not cur.setup_done or not cur.card_info.enabled or not cur.card_info.show_example_sentences:
                return
            self._load_initial_info(cur_rev, cur_st)

        if self.schedule is not None:
            self.schedule(450, run_fetch)
        else:
            run_fetch()

    def on_profile_open(self) -> None:
        self._preview_settings = None
        self._preview_fetch_gen += 1
        self._preview_saved_sentences.clear()
        self._audio_active = False
        self._states.clear()
        self._preview_webs.clear()
        self._clear_caches()

    def on_profile_close(self) -> None:
        self._preview_settings = None
        self._preview_fetch_gen += 1
        self._preview_saved_sentences.clear()
        self.stop_audio(force=True)
        if self._ranks_dialog is not None:
            try:
                self._ranks_dialog.reject()
            except RuntimeError:
                pass
            self._ranks_dialog = None
        self._states.clear()
        self._preview_webs.clear()
        self._clear_caches()

    def on_state_change(self, new_state: str, old_state: str) -> None:
        if old_state == "review" and new_state != "review":
            self.stop_audio()

    @property
    def has_active_audio(self) -> bool:
        return self._audio_active

    def stop_audio(self, *, force: bool = False) -> None:
        """Stops any active Card Info TTS audio in the Reviewer and tracked Previewers."""
        if not self._audio_active or (not force and self.anki_closing()):
            return
        self._audio_active = False
        js = (
            "(function(){"
            "if(window.__jciStopAudio){try{window.__jciStopAudio();}catch(e){}}"
            "else if(window.__jciAudio){try{window.__jciAudio.pause();}catch(e){}window.__jciAudio=null;}"
            "})();"
        )
        webs: list[Any] = []
        reviewer = getattr(self.mw, "reviewer", None)
        rev_web = _webview_of(reviewer) if reviewer is not None else None
        if rev_web is not None:
            webs.append(rev_web)
        for pweb in list(self._preview_webs):
            if pweb is not None and pweb not in webs:
                webs.append(pweb)
        for web in webs:
            try:
                web.eval(js)
            except Exception:
                pass

    def on_settings_saved(self, previous: Settings, settings: Settings) -> None:
        self._preview_settings = None
        self._preview_fetch_gen += 1
        self._preview_saved_sentences.clear()
        if previous.account_key_id != settings.account_key_id:
            self._clear_caches()
            for st in self._states.values():
                st.known_states = None
                st.ranks = None
                st.ranks_has_lists = False
                st.custom_sentences = []
                st.custom_sentences_loaded = False
                _reset_sentence_state(st, _sentence_sig(settings.card_info))
        if (
            previous.card_info != settings.card_info
            or previous.title_language != settings.title_language
            or previous.setup_done != settings.setup_done
            or previous.decks != settings.decks
            or previous.account_key_id != settings.account_key_id
        ):
            self._refresh_active_reviewer(settings)

    def _register_state(
        self,
        card_id: int,
        resolved: tuple[int, int] | None,
        word: str,
        reading: str,
        parse_words: bool,
    ) -> _CardState:
        nonce = secrets.token_hex(8)
        state = _CardState(
            nonce=nonce,
            card_id=card_id,
            word=word,
            reading=reading,
            parse_words=parse_words,
            word_id=(resolved[0] if resolved is not None else None),
            reading_index=(resolved[1] if resolved is not None else None),
        )
        self._states[nonce] = state
        reviewer = getattr(self.mw, "reviewer", None)
        rev_card = getattr(reviewer, "card", None) if reviewer is not None else None
        rev_cid = int(getattr(rev_card, "id", 0) or 0) if rev_card is not None else 0
        while len(self._states) > MAX_ACTIVE_STATES:
            victim = next((k for k, st in self._states.items() if st.card_id != rev_cid), None)
            if victim is None:
                self._states.popitem(last=False)
            else:
                self._states.pop(victim, None)
        return state

    def _build_state_for_card(self, col: Any, card: Any, settings: Settings) -> _CardState | None:
        ci = settings.card_info
        if not settings.setup_done or not ci.enabled or col is None or card is None:
            return None
        try:
            note = card.note()
            deck_id = int(getattr(card, "odid", 0) or getattr(card, "did", 0) or 0)
            card_id = int(getattr(card, "id", 0) or 0)
        except Exception:
            return None

        resolved, word, reading, parse_words, _in_synced = self._extract_from_note(col, note, deck_id, settings)
        if resolved is None and not word:
            return None
        return self._register_state(card_id, resolved, word, reading, parse_words)

    @staticmethod
    def _needs_info_load(state: _CardState, settings: Settings, *, include_key_msg: bool = False) -> bool:
        ci = settings.card_info
        needs_status = ci.show_word_status and bool(settings.api_key) and state.known_states is None
        want_lists = ci.show_custom_frequency_lists and bool(settings.api_key)
        needs_ranks = ci.show_frequency_ranks and (
            state.ranks is None or (want_lists and not state.ranks_has_lists)
        )
        needs_custom = ci.show_example_sentences and bool(settings.api_key) and not state.custom_sentences_loaded
        needs_sents = ci.show_example_sentences and not state.sentences and not state.exhausted
        needs_key_msg = (
            include_key_msg
            and ci.show_word_status
            and not ci.show_frequency_ranks
            and not ci.show_example_sentences
            and not settings.api_key
        )
        return needs_status or needs_ranks or needs_custom or needs_sents or needs_key_msg

    def _refresh_active_reviewer(self, settings: Settings, *, allow_fetch: bool = True) -> None:
        """Immediately shows, hides, or updates Card Info on the currently displayed answer card."""
        if self.anki_closing():
            return
        if getattr(self.mw, "state", None) != "review":
            return
        reviewer = getattr(self.mw, "reviewer", None)
        if reviewer is None or getattr(reviewer, "state", None) != "answer":
            return
        card = getattr(reviewer, "card", None)
        web = _webview_of(reviewer)
        col = getattr(self.mw, "col", None)
        if card is None or web is None or col is None:
            return

        card_id = int(getattr(card, "id", 0) or 0)
        ci = settings.card_info
        remove_js = (
            "(function(){"
            "var r=document.getElementById('jci-root');if(r)r.remove();"
            "var s=document.getElementById('jiten-card-info-style');if(s)s.remove();"
            "})();"
        )

        extracted: tuple[tuple[int, int] | None, str, str, bool, bool] | None = None
        should_show = settings.setup_done and ci.enabled
        if should_show:
            try:
                note = card.note()
                deck_id = int(getattr(card, "odid", 0) or getattr(card, "did", 0) or 0)
                extracted = self._extract_from_note(col, note, deck_id, settings)
                if extracted[0] is None and not extracted[1]:
                    should_show = False
            except Exception:
                should_show = False

        if not should_show:
            self.stop_audio()
            for k in [k for k, st in self._states.items() if st.card_id == card_id]:
                self._states.pop(k, None)
            web.eval(remove_js)
            return

        if not ci.show_tts_audio:
            self.stop_audio()

        assert extracted is not None
        resolved, word, reading, parse_words, _in_synced = extracted

        existing = next((st for st in reversed(self._states.values()) if st.card_id == card_id), None)
        if existing is not None:
            mapping_changed = (
                existing.word != word
                or existing.reading != reading
                or existing.parse_words != parse_words
                or (resolved is not None and (existing.word_id, existing.reading_index) != resolved)
            )
            if mapping_changed:
                for k in [k for k, st in self._states.items() if st.card_id == card_id]:
                    self._states.pop(k, None)
                existing = None

        if existing is not None:
            if allow_fetch:
                sig = _sentence_sig(ci)
                if existing.sentence_sig and existing.sentence_sig != sig:
                    _reset_sentence_state(existing, sig)
                if existing.expanded and not existing.loading and self._needs_info_load(existing, settings):
                    self._load_initial_info(reviewer, existing)
                    return
            self._update_dom(reviewer, existing)
            return

        # Inject into DOM instead of re-rendering so Anki doesn't replay card audio.
        state = self._register_state(card_id, resolved, word, reading, parse_words)
        footer = render_card_info(
            state.nonce,
            expanded=False,
            show_word_status=ci.show_word_status,
            show_ranks=ci.show_frequency_ranks,
            show_sentences=ci.show_example_sentences,
            show_furigana=ci.show_furigana,
            show_tts_audio=ci.show_tts_audio,
            can_favourite=bool(settings.api_key),
            word_text=state.word,
            title_language=settings.title_language,
        )
        payload = json.dumps(footer)
        web.eval(
            "(function(){"
            "var r=document.getElementById('jci-root');if(r)r.remove();"
            "var s=document.getElementById('jiten-card-info-style');if(s)s.remove();"
            "var host=document.querySelector('#lapis main')||document.getElementById('qa');"
            f"if(host){{host.insertAdjacentHTML('beforeend',{payload});}}"
            "})();"
        )

    def _extract_from_note(
        self,
        col: Any,
        note: Any,
        deck_id: int,
        settings: Settings,
    ) -> tuple[tuple[int, int] | None, str, str, bool, bool]:
        """Returns (embedded_or_cached_id, word, reading, parse_words, in_synced_deck)."""
        fields = list(getattr(note, "fields", []) or [])
        mid = int(getattr(note, "mid", 0) or 0)
        in_synced, mapping = find_sync_mapping(col, deck_id, mid, settings)
        if mapping is None:
            fmap = self._lookup_deck_field_map(deck_id, mid)
            if fmap:
                mapping = note_type_mapping_from_field_map(mid, fmap)

        embedded = extract_jiten_word_id(fields)
        if embedded is None:
            nid = int(getattr(note, "id", 0) or 0)
            embedded = self._lookup_stored_word_id(nid)
        model = col.models.get(mid) if col is not None else None
        field_names = col.models.field_names(model) if model and col is not None else []
        word, reading, parse_words = extract_word_and_reading(field_names, fields, mapping=mapping)

        if embedded is not None:
            return embedded, word, reading, parse_words, in_synced

        if not word:
            return None, "", "", parse_words, in_synced

        # Reuse Sync's local resolution cache (no network call).
        cached = self.store.get_resolved_one(
            settings.base_url,
            parse_words,
            word,
            reading,
            time.time(),
            30 * 86400.0,
        )
        return cached, word, reading, parse_words, in_synced

    def on_card_will_show(self, text: str, card: Any, kind: str) -> str:
        if self.anki_closing():
            return text
        if kind in ("reviewQuestion", "previewQuestion"):
            if self._audio_active:
                self.stop_audio()
            return text
        if kind not in ("reviewAnswer", "previewAnswer"):
            return text
        if self._audio_active:
            self.stop_audio()
        settings = self._render_settings()
        ci = settings.card_info
        if not settings.setup_done or not ci.enabled:
            return text
        col = getattr(self.mw, "col", None)
        state = self._build_state_for_card(col, card, settings)
        if state is None:
            return text

        footer = render_card_info(
            state.nonce,
            expanded=False,
            show_word_status=ci.show_word_status,
            show_ranks=ci.show_frequency_ranks,
            show_sentences=ci.show_example_sentences,
            show_furigana=ci.show_furigana,
            show_tts_audio=ci.show_tts_audio,
            can_favourite=bool(settings.api_key),
            word_text=state.word,
            title_language=settings.title_language,
        )
        return place_card_info(text, footer)

    def _is_active_context(self, context: Any, state: _CardState) -> bool:
        if self.anki_closing() or self._states.get(state.nonce) is not state:
            return False
        reviewer = getattr(self.mw, "reviewer", None)
        if reviewer is not None and context is reviewer:
            rev_state = getattr(reviewer, "state", None)
            if rev_state is not None and rev_state != "answer":
                return False
            cur_card = getattr(reviewer, "card", None)
            if cur_card is None or int(getattr(cur_card, "id", 0) or 0) != state.card_id:
                return False
            return True
        if getattr(context, "_open", True) is False:
            return False
        card_attr = getattr(context, "card", None)
        cur_card = card_attr() if callable(card_attr) else card_attr
        if cur_card is not None and int(getattr(cur_card, "id", 0) or 0) != state.card_id:
            return False
        state_attr = getattr(context, "state", None)
        cur_state = state_attr() if callable(state_attr) else state_attr
        if isinstance(cur_state, str) and cur_state != "answer":
            return False
        return True

    def _update_dom(self, context: Any, state: _CardState) -> None:
        if not self._is_active_context(context, state):
            return
        web = self._track_context_web(context)
        if web is None:
            return
        settings = self._render_settings()
        ci = settings.card_info
        inner = render_card_info_inner(
            state.nonce,
            expanded=state.expanded,
            loading=state.loading,
            loading_more=state.loading_more,
            audio_loading_key=state.audio_loading_key,
            fav_busy_key=state.fav_busy_key,
            error=state.error,
            info_note=state.info_note,
            known_states=state.known_states,
            ranks=state.ranks,
            custom_sentences=state.custom_sentences,
            sentences=state.sentences,
            exhausted=state.exhausted,
            show_word_status=ci.show_word_status,
            show_ranks=ci.show_frequency_ranks,
            show_overall_rank=ci.show_overall_rank,
            show_custom_lists=ci.show_custom_frequency_lists,
            hidden_list_ids=ci.hidden_frequency_list_ids,
            hidden_media_types=ci.hidden_rank_media_types,
            rank_order=ci.rank_order,
            can_customize_ranks=self.save_settings is not None,
            show_sentences=ci.show_example_sentences,
            show_furigana=ci.show_furigana,
            show_tts_audio=ci.show_tts_audio,
            can_favourite=bool(settings.api_key),
            word_text=state.word,
            title_language=settings.title_language,
        )
        payload = json.dumps(inner)
        nonce_js = json.dumps(state.nonce)
        stop_svg_js = json.dumps(_ICON_STOP)
        web.eval(
            f"(function(){{var el=document.getElementById('jci-root');"
            f"if(el && el.getAttribute('data-jci-nonce')==={nonce_js}){{el.innerHTML={payload};"
            "if(window.__jciAudio && !window.__jciAudio.paused && window.__jciPlayingKey){"
            "var b=el.querySelector('[data-jci-audio-key=\"'+window.__jciPlayingKey+'\"]');"
            f"if(b){{b.setAttribute('data-jci-playing','1');b.innerHTML={stop_svg_js};b.title='Stop audio';b.setAttribute('aria-label','Stop audio');}}"
            "}"
            "}})();"
        )

    def _play_audio_b64(
        self,
        context: Any,
        state: _CardState,
        audio_key: str,
        audio_b64: str,
        content_type: str = "audio/ogg",
    ) -> bool:
        if not self._is_active_context(context, state):
            return False
        web = self._track_context_web(context)
        if web is None:
            return False
        _stop_anki_audio()
        self._audio_active = True
        mime = content_type if content_type.startswith("audio/") else "audio/ogg"
        uri_js = json.dumps(f"data:{mime};base64,{audio_b64}")
        nonce_js = json.dumps(state.nonce)
        key_js = json.dumps(audio_key)
        speaker_svg_js = json.dumps(_ICON_SPEAKER)
        stop_svg_js = json.dumps(_ICON_STOP)
        web.eval(
            "(function(){"
            f"var el=document.getElementById('jci-root');"
            f"if(!el || el.getAttribute('data-jci-nonce')!=={nonce_js})return;"
            "function resetBtns(){"
            "var root=document.getElementById('jci-root');"
            "if(!root)return;"
            "var bs=root.querySelectorAll('[data-jci-playing=\"1\"]');"
            "for(var i=0;i<bs.length;i++){"
            f"bs[i].removeAttribute('data-jci-playing');bs[i].innerHTML={speaker_svg_js};"
            "var ot=bs[i].getAttribute('data-jci-audio-title')||'Play audio';"
            "bs[i].title=ot;bs[i].setAttribute('aria-label',ot);"
            "}"
            "}"
            "window.__jciStopAudio=function(){"
            "if(window.__jciAudio){try{window.__jciAudio.pause();window.__jciAudio.currentTime=0;}catch(e){}}"
            "window.__jciAudio=null;window.__jciPlayingKey=null;resetBtns();"
            "};"
            "window.__jciStopAudio();"
            f"var key={key_js};"
            f"var a=new Audio({uri_js});"
            "window.__jciAudio=a;window.__jciPlayingKey=key;"
            "var btn=el.querySelector('[data-jci-audio-key=\"'+key+'\"]');"
            "if(btn){"
            f"btn.setAttribute('data-jci-playing','1');btn.innerHTML={stop_svg_js};"
            "btn.title='Stop audio';btn.setAttribute('aria-label','Stop audio');"
            "}"
            "function done(){if(window.__jciAudio===a){window.__jciAudio=null;window.__jciPlayingKey=null;resetBtns();}}"
            "a.onended=done;a.onerror=done;"
            "a.play().catch(done);"
            "})();"
        )
        return True

    def _open_url_safely(self, url: str) -> None:
        open_url_safely(url)

    def _record_rate_limit(self, bucket: str, error: Exception, expected_key_id: str) -> None:
        if self.get_settings().account_key_id != expected_key_id:
            return
        self._rate_limiter.record_error(bucket, error)

    def _resolve_word_id(self, client: JitenClient, settings: Settings, state: _CardState) -> tuple[int, int]:
        if state.word_id is not None and state.reading_index is not None:
            return state.word_id, state.reading_index
        if not settings.api_key:
            raise JitenError("auth", "Add a Jiten API key in Settings to look up this word.")
        resolved_map = client.resolve_words([(state.word, state.reading)], state.parse_words)
        hit = resolved_map.get((state.word, state.reading))
        if hit is not None:
            try:
                self.store.put_resolved(settings.base_url, state.parse_words, {(state.word, state.reading): hit}, time.time())
            except Exception:
                pass
            return hit
        raise JitenError("bad_request", f'Could not find "{state.word}" on Jiten.')

    @staticmethod
    def _apply_sentence_cache(state: _CardState, entry: _SentenceCacheEntry, sig: str) -> None:
        state.sentences = list(entry.sentences)
        state.seen_deck_ids = CardInfoController._collect_deck_ids(state.sentences)
        state.exhausted = entry.exhausted
        state.sentence_sig = sig
        state.next_band_min = entry.next_band_min
        state.next_band_max = entry.next_band_max
        state.readable_seed = entry.readable_seed
        state.readable_cursor = dict(entry.readable_cursor) if entry.readable_cursor else None
        state.readable_buffer = list(entry.readable_buffer)
        state.readable_fallback = entry.readable_fallback
        state.info_note = entry.info_note

    @staticmethod
    def _snapshot_sentence_cache(state: _CardState) -> _SentenceCacheEntry:
        return _SentenceCacheEntry(
            sentences=list(state.sentences),
            exhausted=state.exhausted,
            next_band_min=state.next_band_min,
            next_band_max=state.next_band_max,
            readable_seed=state.readable_seed,
            readable_cursor=dict(state.readable_cursor) if state.readable_cursor else None,
            readable_buffer=list(state.readable_buffer),
            readable_fallback=state.readable_fallback,
            info_note=state.info_note,
        )

    @staticmethod
    def _fetch_readable_batch(
        client: JitenClient,
        wid: int,
        ridx: int,
        *,
        media_types: list[int] | None,
        statuses: list[int] | None,
        seed: int,
        cursor: dict[str, int] | None,
    ) -> tuple[list[ExampleSentence], dict[str, int] | None, list[ExampleSentence]]:
        collected: list[ExampleSentence] = []
        cur: dict[str, int] | None = cursor
        for _ in range(READABLE_AUTO_CONTINUE_PAGES):
            page_sents, cur = client.readable_example_sentences(
                wid,
                ridx,
                unknown=0,
                media_types=media_types,
                statuses=statuses,
                sort="Random",
                seed=seed,
                cursor=cur,
            )
            collected.extend(page_sents)
            if collected or cur is None:
                break
        return collected[:SENTENCES_PER_BATCH], cur, collected[SENTENCES_PER_BATCH:]

    @staticmethod
    def _fetch_sentences_first(
        client: JitenClient,
        settings: Settings,
        wid: int,
        ridx: int,
    ) -> _SentenceCacheEntry:
        ci = settings.card_info
        mode = ci.sentence_mode
        media_types = list(ci.sentence_media_types) or None

        if mode in ("easiest", "hardest"):
            descending = mode == "hardest"
            min_d, max_d = (999.0, 999.0 + DIFF_BAND_SIZE) if descending else (0.0, DIFF_BAND_SIZE)
            page = client.example_sentences_by_difficulty(
                wid,
                ridx,
                already_loaded=[],
                min_difficulty=min_d,
                max_difficulty=max_d,
                descending=descending,
                take=SENTENCES_PER_BATCH,
                media_types=media_types,
            )
            if descending:
                next_max = page.searched_band_min
                next_min = next_max - DIFF_BAND_SIZE
                exhausted = len(page.sentences) < SENTENCES_PER_BATCH or next_max <= page.min_difficulty
            else:
                next_min = page.searched_band_max
                next_max = next_min + DIFF_BAND_SIZE
                exhausted = len(page.sentences) < SENTENCES_PER_BATCH or next_min > page.max_difficulty
            return _SentenceCacheEntry(
                sentences=list(page.sentences),
                exhausted=exhausted,
                next_band_min=next_min,
                next_band_max=next_max,
            )

        if mode == "readable":
            fallback_note = READABLE_FALLBACK_KEY_NOTE
            if settings.api_key:
                seed = random.randint(1, 2_000_000_000)
                statuses = list(ci.readable_statuses) or None
                try:
                    first_batch, cursor, buf = CardInfoController._fetch_readable_batch(
                        client,
                        wid,
                        ridx,
                        media_types=media_types,
                        statuses=statuses,
                        seed=seed,
                        cursor=None,
                    )
                    return _SentenceCacheEntry(
                        sentences=first_batch,
                        exhausted=(not buf and cursor is None),
                        readable_seed=seed,
                        readable_cursor=cursor,
                        readable_buffer=buf,
                    )
                except JitenError as exc:
                    if exc.status == 401:
                        fallback_note = READABLE_FALLBACK_AUTH_NOTE
                    elif exc.status == 403:
                        fallback_note = READABLE_FALLBACK_PLUS_NOTE
                    else:
                        raise
            sents = client.random_example_sentences(
                wid,
                ridx,
                already_loaded=[],
                take=SENTENCES_PER_BATCH,
                media_types=media_types,
            )
            return _SentenceCacheEntry(
                sentences=list(sents),
                exhausted=len(sents) < SENTENCES_PER_BATCH,
                readable_fallback=True,
                info_note=fallback_note,
            )

        sents = client.random_example_sentences(
            wid,
            ridx,
            already_loaded=[],
            take=SENTENCES_PER_BATCH,
            media_types=media_types,
        )
        return _SentenceCacheEntry(
            sentences=list(sents),
            exhausted=len(sents) < SENTENCES_PER_BATCH,
        )

    def _load_initial_info(self, context: Any, state: _CardState) -> None:
        settings = self._render_settings()
        ci = settings.card_info
        if not ci.show_word_status and not ci.show_frequency_ranks and not ci.show_example_sentences:
            self._update_dom(context, state)
            return
        if ci.show_word_status and not ci.show_frequency_ranks and not ci.show_example_sentences and not settings.api_key:
            state.error = "Add a Jiten API key in Settings to view Jiten word status."
            self._update_dom(context, state)
            return
        problem = address_problem(settings.base_url)
        if problem:
            state.error = problem
            self._update_dom(context, state)
            return

        sig = _sentence_sig(ci)
        if state.sentence_sig and state.sentence_sig != sig:
            _reset_sentence_state(state, sig)
        elif not state.sentence_sig:
            state.sentence_sig = sig

        want_status = ci.show_word_status and bool(settings.api_key)
        want_ranks = ci.show_frequency_ranks
        want_lists = ci.show_custom_frequency_lists and bool(settings.api_key)
        want_custom = ci.show_example_sentences and bool(settings.api_key)
        want_sents = ci.show_example_sentences

        if state.word_id is not None and state.reading_index is not None:
            base_key = f"{settings.account_key_id}:{state.word_id}:{state.reading_index}"
            ranks_key = f"{base_key}:{'1' if want_lists else '0'}"
            sent_key = f"{base_key}:{sig}"
            st_hit, st_val = self._status_cache.get(base_key) if want_status else (True, state.known_states)
            r_hit, r_val = self._ranks_cache.get(ranks_key) if want_ranks else (True, state.ranks)
            c_hit, c_val = self._custom_sent_cache.get(base_key) if want_custom else (True, state.custom_sentences)
            s_hit, s_val = self._sent_cache.get(sent_key) if want_sents else (True, None)
            if st_hit and r_hit and c_hit and s_hit:
                if want_status:
                    state.known_states = list(st_val) if st_val is not None else []
                if want_ranks:
                    state.ranks = r_val
                    state.ranks_has_lists = want_lists
                if want_custom:
                    state.custom_sentences = list(c_val or [])
                    state.custom_sentences_loaded = True
                if want_sents and isinstance(s_val, _SentenceCacheEntry):
                    self._apply_sentence_cache(state, s_val, sig)
                state.error = ""
                self._update_dom(context, state)
                return

        limited = self._rate_limiter.check("info")
        if limited is not None:
            state.error = str(limited)
            self._update_dom(context, state)
            return

        gen = self.get_profile_gen()
        expected_key = settings.account_key_id
        state.loading = True
        state.error = ""
        self._update_dom(context, state)

        def work() -> tuple[
            int,
            int,
            list[int] | None,
            WordFrequencyRanks | None,
            list[CustomExampleSentence],
            bool,
            _SentenceCacheEntry | None,
        ]:
            client = JitenClient(settings.base_url, settings.api_key, timeout=15.0)
            wid, ridx = self._resolve_word_id(client, settings, state)
            base_key = f"{expected_key}:{wid}:{ridx}"
            sent_key = f"{base_key}:{sig}"

            known_states: list[int] | None = state.known_states
            if want_status and known_states is None:
                hit, cached_st = self._status_cache.get(base_key)
                if hit:
                    known_states = list(cached_st) if cached_st is not None else []
                else:
                    try:
                        known_states = client.word_known_state(wid, ridx)
                        self._status_cache.set(base_key, list(known_states), ttl_seconds=300.0)
                    except JitenError:
                        if not want_ranks and not want_sents:
                            raise
                        known_states = None

            ranks: WordFrequencyRanks | None = state.ranks
            if want_ranks and (ranks is None or (want_lists and not state.ranks_has_lists)):
                ranks_key = f"{base_key}:{'1' if want_lists else '0'}"
                hit, cached_ranks = self._ranks_cache.get(ranks_key)
                if hit:
                    ranks = cached_ranks
                else:
                    ranks = client.frequency_ranks(wid, ridx, include_lists=want_lists)
                    self._ranks_cache.set(ranks_key, ranks, ttl_seconds=1800.0)

            custom_sents: list[CustomExampleSentence] = list(state.custom_sentences)
            custom_loaded = state.custom_sentences_loaded
            if want_custom and not custom_loaded:
                hit, cached_custom = self._custom_sent_cache.get(base_key)
                if hit:
                    custom_sents = list(cached_custom or [])
                    custom_loaded = True
                else:
                    try:
                        custom_sents = client.custom_example_sentences(wid, ridx)
                        self._custom_sent_cache.set(base_key, list(custom_sents), ttl_seconds=600.0)
                        custom_loaded = True
                    except JitenError:
                        custom_sents = []
                        custom_loaded = True

            sent_entry: _SentenceCacheEntry | None = None
            if want_sents and not state.sentences and not state.exhausted:
                hit, cached_entry = self._sent_cache.get(sent_key)
                if hit and isinstance(cached_entry, _SentenceCacheEntry):
                    sent_entry = cached_entry
                else:
                    sent_entry = self._fetch_sentences_first(client, settings, wid, ridx)
                    self._sent_cache.set(sent_key, sent_entry, ttl_seconds=900.0)

            return wid, ridx, known_states, ranks, custom_sents, custom_loaded, sent_entry

        def ok(
            result: tuple[
                int,
                int,
                list[int] | None,
                WordFrequencyRanks | None,
                list[CustomExampleSentence],
                bool,
                _SentenceCacheEntry | None,
            ]
        ) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            state.loading = False
            if self.get_settings().account_key_id != expected_key:
                self._update_dom(context, state)
                return
            wid, ridx, known_states, ranks, custom_sents, custom_loaded, sent_entry = result
            state.word_id = wid
            state.reading_index = ridx
            if want_status:
                state.known_states = known_states
            if want_ranks:
                state.ranks = ranks
                state.ranks_has_lists = want_lists
            if want_custom:
                state.custom_sentences = list(custom_sents)
                state.custom_sentences_loaded = custom_loaded
            if want_sents and sent_entry is not None and state.sentence_sig == sig:
                self._apply_sentence_cache(state, sent_entry, sig)
            state.error = ""
            self._update_dom(context, state)

        def fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            state.loading = False
            if self.get_settings().account_key_id != expected_key:
                self._update_dom(context, state)
                return
            self._record_rate_limit("info", error, expected_key)
            state.error = str(error) if isinstance(error, JitenError) else f"Couldn't load Jiten info: {error}"
            self._update_dom(context, state)

        self.run_background(work, ok, fail)

    def _load_more_sentences(self, context: Any, state: _CardState) -> None:
        if state.loading or state.loading_more or state.exhausted:
            return
        if state.word_id is None or state.reading_index is None:
            return

        settings = self._render_settings()
        ci = settings.card_info
        sig = _sentence_sig(ci)
        wid, ridx = state.word_id, state.reading_index
        sent_key = f"{settings.account_key_id}:{wid}:{ridx}:{sig}"

        # In readable mode, serve buffered sentences from the current page without another request.
        if ci.sentence_mode == "readable" and not state.readable_fallback and state.readable_buffer:
            existing_ids = {s.sentence_id for s in state.sentences if s.sentence_id}
            added = 0
            while state.readable_buffer and added < SENTENCES_PER_BATCH:
                sent = state.readable_buffer.pop(0)
                if sent.sentence_id and sent.sentence_id in existing_ids:
                    continue
                if sent.sentence_id:
                    existing_ids.add(sent.sentence_id)
                state.sentences.append(sent)
                added += 1
            state.seen_deck_ids = self._collect_deck_ids(state.sentences)
            if not state.readable_buffer and state.readable_cursor is None:
                state.exhausted = True
            self._sent_cache.set(sent_key, self._snapshot_sentence_cache(state), ttl_seconds=900.0)
            state.error = ""
            self._update_dom(context, state)
            return

        limited = self._rate_limiter.check("sentences")
        if limited is not None:
            state.error = str(limited)
            self._update_dom(context, state)
            return

        gen = self.get_profile_gen()
        expected_key = settings.account_key_id
        already = list(state.seen_deck_ids)
        mode = ci.sentence_mode
        media_types = list(ci.sentence_media_types) or None
        readable_statuses = list(ci.readable_statuses) or None
        band_min = state.next_band_min
        band_max = state.next_band_max
        readable_seed = state.readable_seed
        readable_cursor = dict(state.readable_cursor) if state.readable_cursor else None
        readable_fallback = state.readable_fallback

        state.loading_more = True
        state.error = ""
        self._update_dom(context, state)

        def work() -> tuple[list[ExampleSentence], DifficultySentencesPage | None, dict[str, int] | None, list[ExampleSentence]]:
            client = JitenClient(settings.base_url, settings.api_key, timeout=15.0)
            if mode in ("easiest", "hardest"):
                page = client.example_sentences_by_difficulty(
                    wid,
                    ridx,
                    already_loaded=already,
                    min_difficulty=band_min,
                    max_difficulty=band_max,
                    descending=(mode == "hardest"),
                    take=SENTENCES_PER_BATCH,
                    media_types=media_types,
                )
                return list(page.sentences), page, None, []
            if mode == "readable" and not readable_fallback:
                if readable_cursor is None:
                    return [], None, None, []
                batch, cur, buf = self._fetch_readable_batch(
                    client,
                    wid,
                    ridx,
                    media_types=media_types,
                    statuses=readable_statuses,
                    seed=readable_seed,
                    cursor=readable_cursor,
                )
                return batch, None, cur, buf
            more = client.random_example_sentences(
                wid,
                ridx,
                already_loaded=already,
                take=SENTENCES_PER_BATCH,
                media_types=media_types,
            )
            return more, None, None, []

        def ok(
            result: tuple[
                list[ExampleSentence],
                DifficultySentencesPage | None,
                dict[str, int] | None,
                list[ExampleSentence],
            ]
        ) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            state.loading_more = False
            if self._render_settings().account_key_id != expected_key or state.sentence_sig != sig:
                self._update_dom(context, state)
                return
            more, diff_page, next_cursor, extra_buf = result
            existing_ids = {s.sentence_id for s in state.sentences if s.sentence_id}
            added = 0
            for sent in more:
                if sent.sentence_id and sent.sentence_id in existing_ids:
                    continue
                if sent.sentence_id:
                    existing_ids.add(sent.sentence_id)
                state.sentences.append(sent)
                added += 1
            state.seen_deck_ids = self._collect_deck_ids(state.sentences)
            if diff_page is not None:
                if mode == "hardest":
                    state.next_band_max = diff_page.searched_band_min
                    state.next_band_min = state.next_band_max - DIFF_BAND_SIZE
                    if added == 0 or len(more) < SENTENCES_PER_BATCH or state.next_band_max <= diff_page.min_difficulty:
                        state.exhausted = True
                else:
                    state.next_band_min = diff_page.searched_band_max
                    state.next_band_max = state.next_band_min + DIFF_BAND_SIZE
                    if added == 0 or len(more) < SENTENCES_PER_BATCH or state.next_band_min > diff_page.max_difficulty:
                        state.exhausted = True
            elif mode == "readable" and not readable_fallback:
                state.readable_cursor = next_cursor
                state.readable_buffer = list(extra_buf)
                if not state.readable_buffer and next_cursor is None:
                    state.exhausted = True
            else:
                if added == 0 or len(more) < SENTENCES_PER_BATCH:
                    state.exhausted = True
            self._sent_cache.set(sent_key, self._snapshot_sentence_cache(state), ttl_seconds=900.0)
            state.error = ""
            self._update_dom(context, state)

        def fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            state.loading_more = False
            if self._render_settings().account_key_id != expected_key or state.sentence_sig != sig:
                self._update_dom(context, state)
                return
            self._record_rate_limit("sentences", error, expected_key)
            state.error = str(error) if isinstance(error, JitenError) else f"Couldn't load more sentences: {error}"
            self._update_dom(context, state)

        self.run_background(work, ok, fail)

    def _get_audio_settings(self, client: JitenClient, settings: Settings) -> AudioSettings:
        if not settings.api_key:
            return AudioSettings()
        cache_key = settings.account_key_id
        hit, cached = self._audio_settings_cache.get(cache_key)
        if hit and isinstance(cached, AudioSettings):
            return cached
        try:
            audio_cfg = client.audio_settings()
        except JitenError:
            # Fall back cleanly to Jiten's default voice if audio settings aren't reachable.
            return AudioSettings()
        self._audio_settings_cache.set(cache_key, audio_cfg, ttl_seconds=600.0)
        return audio_cfg

    def _fetch_tts_clip(
        self,
        client: JitenClient,
        settings: Settings,
        kind: str,
        *,
        word_id: int = 0,
        reading_index: int = 0,
        sentence_id: int = 0,
    ) -> tuple[str, str, bool]:
        audio_cfg = self._get_audio_settings(client, settings)
        voice_kind = "word" if kind == "word" else "sentence"
        voice = audio_cfg.pick_voice(voice_kind)

        def _key_for(v: str) -> str:
            if kind == "word":
                return f"{settings.base_url}:word:{word_id}:{reading_index}:{v}"
            if kind == "custom_sentence":
                return f"{settings.account_key_id}:custom_sent:{sentence_id}:{v}"
            return f"{settings.base_url}:sent:{sentence_id}:{v}"

        hit, cached = self._audio_clip_cache.get(_key_for(voice))
        if hit and isinstance(cached, tuple) and len(cached) == 2:
            return cached[0], cached[1], False

        def _download(v: str) -> TtsAudio:
            if kind == "word":
                return client.word_tts_audio(word_id, reading_index, voice=v)
            if kind == "custom_sentence":
                return client.custom_sentence_tts_audio(sentence_id, voice=v)
            return client.sentence_tts_audio(sentence_id, voice=v)

        try:
            clip = _download(voice)
            used_voice = voice
        except JitenError as exc:
            # If a saved Plus/custom voice is unavailable, retry once with Jiten's default voice.
            if voice and exc.status in (400, 403, 404):
                hit_def, cached_def = self._audio_clip_cache.get(_key_for(""))
                if hit_def and isinstance(cached_def, tuple) and len(cached_def) == 2:
                    return cached_def[0], cached_def[1], False
                clip = _download("")
                used_voice = ""
            else:
                raise

        b64 = base64.b64encode(clip.data).decode("ascii")
        ctype = clip.content_type or "audio/ogg"
        # Never cache a busy-worker fallback clip so replaying tries the configured voice again.
        if not clip.is_fallback:
            self._audio_clip_cache.set(_key_for(used_voice), (b64, ctype), ttl_seconds=1800.0)
        return b64, ctype, clip.is_fallback

    def _play_tts_audio(
        self,
        context: Any,
        state: _CardState,
        kind: str,
        audio_key: str,
        *,
        sentence_id: int = 0,
    ) -> None:
        settings = self._render_settings()
        if not settings.card_info.show_tts_audio or state.audio_loading_key:
            return
        if kind == "custom_sentence":
            if not settings.api_key or not any(s.sentence_id == sentence_id for s in state.custom_sentences):
                return
        elif kind == "sentence":
            if not any(s.sentence_id == sentence_id for s in state.sentences):
                return
        problem = address_problem(settings.base_url)
        if problem:
            self.notify(problem, 4000)
            return
        limited = self._rate_limiter.check("tts")
        if limited is not None:
            self.notify(str(limited), 4000)
            return

        gen = self.get_profile_gen()
        expected_key = settings.account_key_id
        state.audio_loading_key = audio_key
        self._update_dom(context, state)
        # With Anki's autoplay off, the page only allows sound for 5 seconds after a click. Lift that now,
        # because it's too late once a slow clip arrives. Anki turns it back on for the next card.
        allow_late_audio = getattr(_webview_of(context), "setPlaybackRequiresGesture", None)
        if allow_late_audio is not None:
            allow_late_audio(False)

        def work() -> tuple[tuple[int, int] | None, str, str, bool]:
            client = JitenClient(settings.base_url, settings.api_key, timeout=25.0)
            if kind == "word":
                wid, ridx = self._resolve_word_id(client, settings, state)
                b64, ctype, is_fallback = self._fetch_tts_clip(client, settings, "word", word_id=wid, reading_index=ridx)
                return (wid, ridx), b64, ctype, is_fallback
            b64, ctype, is_fallback = self._fetch_tts_clip(client, settings, kind, sentence_id=sentence_id)
            return None, b64, ctype, is_fallback

        def ok(result: tuple[tuple[int, int] | None, str, str, bool]) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            state.audio_loading_key = ""
            if self.get_settings().account_key_id != expected_key:
                self._update_dom(context, state)
                return
            resolved, b64, ctype, is_fallback = result
            if resolved is not None:
                state.word_id, state.reading_index = resolved
            self._update_dom(context, state)
            started = self._play_audio_b64(context, state, audio_key, b64, ctype)
            if started and is_fallback:
                self.notify("Jiten TTS voice is busy. Playing a fallback voice instead.", 4500)

        def fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            state.audio_loading_key = ""
            if self.get_settings().account_key_id != expected_key:
                self._update_dom(context, state)
                return
            self._record_rate_limit("tts", error, expected_key)
            self._update_dom(context, state)
            self.notify(str(error) if isinstance(error, JitenError) else f"Couldn't play audio: {error}", 5000)

        self.run_background(work, ok, fail)

    def _favourite_sentence(self, context: Any, state: _CardState, sentence_id: int) -> None:
        settings = self.get_settings()
        if not settings.api_key or state.fav_busy_key:
            return
        if state.word_id is None or state.reading_index is None:
            return
        sent = next((s for s in state.sentences if s.sentence_id == sentence_id), None)
        if sent is None:
            return
        marked = format_favourite_text(sent, fallback_word=state.word)
        if not marked:
            return
        source = sent.source_title_for(settings.title_language)[:150]
        problem = address_problem(settings.base_url)
        if problem:
            self.notify(problem, 4000)
            return

        gen = self.get_profile_gen()
        expected_key = settings.account_key_id
        wid, ridx = state.word_id, state.reading_index
        state.fav_busy_key = f"sentence:{sentence_id}"
        self._update_dom(context, state)

        def work() -> CustomExampleSentence:
            client = JitenClient(settings.base_url, settings.api_key, timeout=15.0)
            return client.favourite_example_sentence(wid, ridx, text=marked, source=source)

        def ok(created: CustomExampleSentence) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            state.fav_busy_key = ""
            if self.get_settings().account_key_id != expected_key:
                self._update_dom(context, state)
                return
            if not any(c.sentence_id == created.sentence_id and created.sentence_id > 0 for c in state.custom_sentences):
                state.custom_sentences.append(created)
            state.custom_sentences_loaded = True
            self._custom_sent_cache.set(f"{expected_key}:{wid}:{ridx}", list(state.custom_sentences), ttl_seconds=600.0)
            self._update_dom(context, state)

        def fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            state.fav_busy_key = ""
            if self.get_settings().account_key_id != expected_key:
                self._update_dom(context, state)
                return
            self._record_rate_limit("info", error, expected_key)
            self._update_dom(context, state)
            self.notify(str(error) if isinstance(error, JitenError) else f"Couldn't save favourite: {error}", 5000)

        self.run_background(work, ok, fail)

    def _confirm_delete_saved_sentence(self, sentence_text: str) -> bool:
        if self._confirm_delete is not None:
            return bool(self._confirm_delete(sentence_text))
        from aqt.qt import QDialog, QHBoxLayout, QPushButton, Qt, QVBoxLayout

        from ..qt_helpers import fit_dialog_height, qt_enum, wrap_label

        plain = (sentence_text or "").replace("**", "").strip()
        if len(plain) > 120:
            plain = plain[:119] + "…"
        confirm = QDialog(self.mw if hasattr(self.mw, "winId") else None)
        confirm.setWindowTitle("Delete saved sentence")
        confirm.setModal(True)
        layout = QVBoxLayout(confirm)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)
        msg = "Delete this saved sentence from Jiten?"
        if plain:
            msg += f'\n\n"{plain}"'
        msg += "\n\nIf this is a custom sentence, it will be permanently deleted from Jiten."
        lbl = wrap_label(msg)
        lbl.setTextFormat(qt_enum(Qt, "TextFormat", "PlainText"))
        layout.addWidget(lbl)
        btns = QHBoxLayout()
        btns.setSpacing(8)
        btns.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setDefault(True)
        cancel_btn.clicked.connect(confirm.reject)
        del_btn = QPushButton("Delete")
        del_btn.setAutoDefault(False)
        del_btn.clicked.connect(confirm.accept)
        btns.addWidget(cancel_btn)
        btns.addWidget(del_btn)
        layout.addLayout(btns)
        fit_dialog_height(confirm, min_width=400)
        cancel_btn.setFocus()
        accepted_code = qt_enum(QDialog, "DialogCode", "Accepted")
        res = confirm.exec() if hasattr(confirm, "exec") else confirm.exec_()
        return res == accepted_code

    def _unfavourite_sentence(self, context: Any, state: _CardState, custom_sentence_id: int) -> None:
        settings = self.get_settings()
        if not settings.api_key or state.fav_busy_key:
            return
        if state.word_id is None or state.reading_index is None:
            return
        target = next((c for c in state.custom_sentences if c.sentence_id == custom_sentence_id), None)
        if target is None:
            return
        problem = address_problem(settings.base_url)
        if problem:
            self.notify(problem, 4000)
            return
        if not self._confirm_delete_saved_sentence(target.text):
            return

        gen = self.get_profile_gen()
        expected_key = settings.account_key_id
        wid, ridx = state.word_id, state.reading_index
        state.fav_busy_key = f"custom:{custom_sentence_id}"
        self._update_dom(context, state)

        def work() -> None:
            client = JitenClient(settings.base_url, settings.api_key, timeout=15.0)
            try:
                client.delete_custom_example_sentence(custom_sentence_id)
            except JitenError as err:
                if err.status != 404:
                    raise

        def ok(_res: Any) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            state.fav_busy_key = ""
            if self.get_settings().account_key_id != expected_key:
                self._update_dom(context, state)
                return
            state.custom_sentences = [c for c in state.custom_sentences if c.sentence_id != custom_sentence_id]
            self._custom_sent_cache.set(f"{expected_key}:{wid}:{ridx}", list(state.custom_sentences), ttl_seconds=600.0)
            self._update_dom(context, state)

        def fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            state.fav_busy_key = ""
            if self.get_settings().account_key_id != expected_key:
                self._update_dom(context, state)
                return
            self._record_rate_limit("info", error, expected_key)
            self._update_dom(context, state)
            self.notify(
                str(error) if isinstance(error, JitenError) else f"Couldn't delete saved sentence: {error}", 5000
            )

        self.run_background(work, ok, fail)

    def _open_word_page(self, state: _CardState) -> None:
        settings = self.get_settings()
        if address_problem(settings.base_url) is not None:
            return
        if state.word_id is not None and state.reading_index is not None:
            self._open_url_safely(f"{settings.web_url}/vocabulary/{state.word_id}/{state.reading_index}")
            return

        gen = self.get_profile_gen()
        expected_key = settings.account_key_id

        def work() -> tuple[int, int]:
            client = JitenClient(settings.base_url, settings.api_key, timeout=15.0)
            return self._resolve_word_id(client, settings, state)

        def ok(hit: tuple[int, int]) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            if self.get_settings().account_key_id != expected_key:
                return
            state.word_id, state.reading_index = hit
            self._open_url_safely(f"{settings.web_url}/vocabulary/{hit[0]}/{hit[1]}")

        def fail(error: Exception) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            if self.get_settings().account_key_id != expected_key:
                return
            self._record_rate_limit("info", error, expected_key)
            self.notify(str(error), 5000)

        self.run_background(work, ok, fail)

    @staticmethod
    def _collect_deck_ids(sentences: list[ExampleSentence]) -> list[int]:
        ids: list[int] = []
        seen: set[int] = set()
        for sent in sentences:
            for did in (sent.source_deck_id, sent.source_parent_deck_id):
                if did and did not in seen:
                    seen.add(did)
                    ids.append(did)
        return ids

    def on_js_message(self, handled: tuple[bool, Any], message: str, context: Any) -> tuple[bool, Any]:
        if not isinstance(message, str) or not message.startswith("jiten_ci:"):
            return handled
        deck_browser = getattr(self.mw, "deckBrowser", None)
        if deck_browser is not None and context is deck_browser:
            return handled

        parts = message.split(":")
        if len(parts) < 3:
            return (True, None)
        nonce, action = parts[1], parts[2]
        state = self._states.get(nonce)
        if state is None:
            return (True, None)

        if not self._is_active_context(context, state):
            return (True, None)
        self._track_context_web(context)

        if action == "toggle":
            settings = self._render_settings()
            ci = settings.card_info
            if not ci.show_word_status and not ci.show_frequency_ranks and not ci.show_example_sentences:
                return (True, None)
            state.expanded = not state.expanded
            sig = _sentence_sig(ci)
            if state.sentence_sig and state.sentence_sig != sig:
                _reset_sentence_state(state, sig)
            if state.expanded and not state.loading and self._needs_info_load(state, settings, include_key_msg=True):
                self._load_initial_info(context, state)
            else:
                self._update_dom(context, state)
            return (True, None)

        if action == "more":
            self._load_more_sentences(context, state)
            return (True, None)

        if action == "open_word":
            self._open_word_page(state)
            return (True, None)

        if action == "settings":
            if self.open_settings is not None:
                self.open_settings()
            return (True, None)

        if action == "customize_ranks":
            self._open_customize_ranks_dialog(context, state)
            return (True, None)

        if action == "play_word":
            self._play_tts_audio(context, state, "word", "word")
            return (True, None)

        if action == "play_sentence" and len(parts) >= 4 and parts[3].isascii() and parts[3].isdigit():
            sentence_id = int(parts[3])
            if sentence_id > 0:
                self._play_tts_audio(context, state, "sentence", f"sentence:{sentence_id}", sentence_id=sentence_id)
            return (True, None)

        if action == "play_custom_sentence" and len(parts) >= 4 and parts[3].isascii() and parts[3].isdigit():
            custom_id = int(parts[3])
            if custom_id > 0:
                self._play_tts_audio(context, state, "custom_sentence", f"custom:{custom_id}", sentence_id=custom_id)
            return (True, None)

        if action == "favourite" and len(parts) >= 4 and parts[3].isascii() and parts[3].isdigit():
            sentence_id = int(parts[3])
            if sentence_id > 0:
                self._favourite_sentence(context, state, sentence_id)
            return (True, None)

        if action == "unfavourite" and len(parts) >= 4 and parts[3].isascii() and parts[3].isdigit():
            custom_id = int(parts[3])
            if custom_id > 0:
                self._unfavourite_sentence(context, state, custom_id)
            return (True, None)

        if action == "open_deck" and len(parts) >= 4 and parts[3].isascii() and parts[3].isdigit():
            deck_id = int(parts[3])
            if deck_id > 0:
                settings = self.get_settings()
                if address_problem(settings.base_url) is None:
                    self._open_url_safely(f"{settings.web_url}/decks/media/{deck_id}/detail")
            return (True, None)

        return (True, None)

    def _open_customize_ranks_dialog(self, context: Any, state: _CardState) -> None:
        if self.save_settings is None or self.anki_closing() or self._ranks_dialog is not None:
            return
        from .ranks_ui import FrequencyRanksDialog

        settings = self.get_settings()
        ci = settings.card_info
        key_id = settings.account_key_id
        loaded = self._loaded_freq_lists if self._loaded_freq_lists_key == key_id else None
        seed_lists: list[CustomFrequencyList] = []
        if loaded is None and state.ranks is not None and state.ranks.lists:
            seed_lists = [
                CustomFrequencyList(list_id=lr.list_id, name=lr.name)
                for lr in state.ranks.lists
                if lr.list_id > 0 and lr.name
            ]
        gen = self.get_profile_gen()

        def fetch_lists(force: bool, done: Callable[[bool, Any], None]) -> None:
            cur = self.get_settings()
            if not cur.api_key:
                done(False, "Add a Jiten API key to manage saved custom frequency lists.")
                return
            if not force and self._loaded_freq_lists is not None and self._loaded_freq_lists_key == cur.account_key_id:
                done(True, list(self._loaded_freq_lists))
                return
            if not force and self._loaded_freq_lists_no_plus_key == cur.account_key_id:
                done(False, "Saved custom frequency lists require Jiten+.")
                return
            expected_key = cur.account_key_id

            def work() -> list[Any]:
                client = JitenClient(cur.base_url, cur.api_key, timeout=15.0)
                return client.custom_frequency_lists()

            def ok(lists: list[Any]) -> None:
                if gen != self.get_profile_gen() or self.anki_closing():
                    return
                if self.get_settings().account_key_id != expected_key:
                    return
                self._loaded_freq_lists = list(lists)
                self._loaded_freq_lists_key = expected_key
                self._loaded_freq_lists_no_plus_key = ""
                done(True, list(lists))

            def fail(error: Exception) -> None:
                if gen != self.get_profile_gen() or self.anki_closing():
                    return
                if isinstance(error, JitenError) and error.status == 403:
                    if self.get_settings().account_key_id == expected_key:
                        self._loaded_freq_lists_no_plus_key = expected_key
                    done(False, "Saved custom frequency lists require Jiten+.")
                    return
                if isinstance(error, JitenError) and error.status == 401:
                    done(False, "Jiten rejected your API key.")
                    return
                done(False, str(error))

            self.run_background(work, ok, fail)

        prev_preview = self._preview_settings

        def on_preview(
            show_overall: bool,
            hidden_lists: list[int],
            hidden_media: list[int],
            rank_order: list[str],
        ) -> None:
            if gen != self.get_profile_gen() or self.anki_closing():
                return
            draft = Settings.from_config(self._render_settings().to_config())
            draft.card_info.show_overall_rank = show_overall
            draft.card_info.hidden_frequency_list_ids = list(hidden_lists)
            draft.card_info.hidden_rank_media_types = list(hidden_media)
            draft.card_info.rank_order = list(rank_order)
            self._preview_settings = draft
            self._update_dom(context, state)

        dlg = FrequencyRanksDialog(
            self.mw,
            show_overall=ci.show_overall_rank,
            show_custom_lists=ci.show_custom_frequency_lists,
            hidden_list_ids=ci.hidden_frequency_list_ids,
            hidden_media_types=ci.hidden_rank_media_types,
            rank_order=ci.rank_order,
            loaded_lists=loaded,
            initial_lists=seed_lists or None,
            has_api_key=bool(settings.api_key),
            on_fetch_lists=fetch_lists,
            on_preview=on_preview,
        )
        self._ranks_dialog = dlg
        try:
            accepted = dlg.exec() if hasattr(dlg, "exec") else dlg.exec_()
        finally:
            self._ranks_dialog = None
        if not accepted or gen != self.get_profile_gen() or self.anki_closing():
            self._preview_settings = prev_preview
            if gen == self.get_profile_gen() and not self.anki_closing():
                self._update_dom(context, state)
            return
        self._preview_settings = prev_preview
        if dlg.result_loaded_lists is not None:
            self._loaded_freq_lists = list(dlg.result_loaded_lists)
            self._loaded_freq_lists_key = key_id

        live = self.get_settings()
        live.card_info.show_overall_rank = dlg.result_show_overall
        live.card_info.hidden_frequency_list_ids = list(dlg.result_hidden_list_ids)
        live.card_info.hidden_rank_media_types = list(dlg.result_hidden_media_types)
        live.card_info.rank_order = list(dlg.result_rank_order)
        self.save_settings(live)
        # Also refresh Previewer contexts (save_settings refreshes the Reviewer automatically).
        self._update_dom(context, state)

    def on_browser_context_menu(self, browser: Any, menu: Any) -> None:
        if self.anki_closing():
            return
        settings = self.get_settings()
        if not settings.setup_done or not settings.card_info.enabled:
            return
        col = getattr(self.mw, "col", None)
        if col is None:
            return
        try:
            nids = list(browser.selected_notes())
        except Exception:
            return
        if len(nids) != 1:
            return
        try:
            note = col.get_note(nids[0])
            cards = note.cards()
            deck_id = int(getattr(cards[0], "odid", 0) or getattr(cards[0], "did", 0) or 0) if cards else 0
        except Exception:
            return

        resolved, word, reading, parse_words, _in_synced = self._extract_from_note(col, note, deck_id, settings)
        if resolved is None and not word:
            return

        state = _CardState(
            nonce="",
            card_id=0,
            word=word,
            reading=reading,
            parse_words=parse_words,
            word_id=(resolved[0] if resolved is not None else None),
            reading_index=(resolved[1] if resolved is not None else None),
        )
        action = QAction("View word on jiten.moe", menu)
        action.triggered.connect(lambda _checked=False, s=state: self._open_word_page(s))
        menu.addAction(action)
