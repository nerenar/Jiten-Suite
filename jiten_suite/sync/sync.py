"""Background Anki-to-Jiten review push runner."""

from __future__ import annotations

import json
import time
import traceback
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from . import collect, dedupe, preview
from ..client import RESOLVE_BATCH, RESOLVE_BATCH_PARSED, JitenClient, JitenError, JitenUser
from ..settings import Settings
from .snapshot import SnapshotStore, changed_cards, profile_key

CHUNK_SIZE = 2000
UNMATCHED_WORD_LIMIT = 500
RESOLVE_MAX_AGE = 30 * 24 * 3600
RESOLVE_MAX_AGE_UNMATCHED = 3 * 24 * 3600
SHARED_REASON = "shares a Jiten word"
_CONFIRM_MSG = (
    "Waiting for you to preview the sync: click Jiten Sync in the top bar "
    "(or Tools → Jiten → Sync to Jiten now)."
)
REQUEST_INTERVAL = 1.0
MAX_REQUEST_BYTES = 4_000_000  # uncompressed JSON cap (server cap is 30 MB inflated)
SKIPPABLE_STATUSES = (400, 413, 422)
MAX_REJECTED_REQUESTS = 3


def default_client(base_url: str, api_key: str) -> JitenClient:
    return JitenClient(base_url, api_key, min_interval=REQUEST_INTERVAL)


def split_by_size(entries: list, limit: int | None = None, payload: Callable[[Any], dict] = lambda e: e) -> list[list]:
    limit = limit or MAX_REQUEST_BYTES
    batches: list[list] = []
    current: list = []
    size = 0
    for entry in entries:
        entry_size = len(json.dumps(payload(entry), ensure_ascii=False).encode("utf-8")) + 1
        if current and size + entry_size > limit:
            batches.append(current)
            current, size = [], 0
        current.append(entry)
        size += entry_size
    if current:
        batches.append(current)
    return batches


class Executor(Protocol):
    def run(self, fn: Callable[..., Any], on_success: Callable[[Any], None],
            on_failure: Callable[[Exception], None], *, with_collection: bool, label: str | None) -> None: ...


@dataclass
class PushResult:
    ok: bool = True
    full: bool = False
    automatic: bool = False
    retry_after: int | None = None
    username: str = ""
    cards_checked: int = 0
    cards_sent: int = 0
    imported: int = 0
    updated: int = 0
    skipped_by_jiten: int = 0
    review_logs: int = 0
    shared_cards: int = 0
    unmatched_words: list[str] = field(default_factory=list)
    unmatched_total: int = 0
    not_sent: Counter = field(default_factory=Counter)
    missing_decks: list[str] = field(default_factory=list)
    config_problems: list[str] = field(default_factory=list)
    unmapped_note_types: list[str] = field(default_factory=list)
    error: str = ""
    error_kind: str = ""
    key_id: str = ""
    profile_name: str = ""
    finished_at: str = ""
    scan_dirty_gen: int | None = None

    def summary(self) -> str:
        if not self.ok:
            if self.error_kind in ("cancelled", "confirm", "stopped"):
                return f"Jiten: {self.error}"
            return f"Jiten sync failed: {self.error}"
        if self.cards_sent == 0:
            text = "Jiten: Already up to date."
        else:
            card_word = "card" if self.cards_sent == 1 else "cards"
            text = f"Sent {self.cards_sent} {card_word} to Jiten ({self.imported} new, {self.updated} updated)"
            unmatched_count = max(self.unmatched_total, len(self.unmatched_words))
            if unmatched_count:
                word_label = "word" if unmatched_count == 1 else "words"
                if unmatched_count <= 3 and len(self.unmatched_words) == unmatched_count:
                    shown = "、".join(self.unmatched_words)
                    text += f", {unmatched_count} {word_label} not found ({shown})"
                else:
                    text += f", {unmatched_count} {word_label} not found (see Tools → Jiten → Settings…)"
            text += "."
        if self.config_problems:
            text += " Some notes aren't syncing (a deck's field or card type changed). Open Tools → Jiten → Settings… to fix."
        if self.missing_decks:
            deck_word = "deck no longer exists" if len(self.missing_decks) == 1 else "decks no longer exist"
            text += f" Configured {deck_word}: " + ", ".join(self.missing_decks) + "."
        return text

    def to_meta(self) -> dict:
        return {
            "ok": self.ok, "full": self.full, "automatic": self.automatic, "username": self.username,
            "cards_checked": self.cards_checked,
            "cards_sent": self.cards_sent, "imported": self.imported, "updated": self.updated,
            "skipped_by_jiten": self.skipped_by_jiten, "review_logs": self.review_logs,
            "shared_cards": self.shared_cards,
            "unmatched_words": self.unmatched_words, "unmatched_total": self.unmatched_total,
            "not_sent": dict(self.not_sent),
            "missing_decks": self.missing_decks, "config_problems": self.config_problems,
            "unmapped_note_types": self.unmapped_note_types,
            "error": self.error, "error_kind": self.error_kind,
            "finished_at": self.finished_at,
        }


def consume_new_unmapped_note_types(
    store: SnapshotStore,
    profile: str,
    entries: list[str],
) -> list[str]:
    """Returns unmapped note-type notices not yet shown for this profile, persisting newly seen keys."""
    if not entries or not profile:
        return []
    meta_key = f"sync_notices:{profile}"
    try:
        meta = store.get_meta(meta_key)
    except Exception:
        return []
    seen = {str(item) for item in (meta.get("unmapped_note_types") or []) if item}
    fresh: list[str] = []
    for entry in entries:
        key = str(entry).rsplit(" (", 1)[0].strip()
        if key and key not in seen:
            seen.add(key)
            fresh.append(str(entry))
    if fresh:
        try:
            updated = dict(meta)
            updated["unmapped_note_types"] = sorted(seen)
            store.set_meta(meta_key, updated)
        except Exception:
            pass
    return fresh


def format_unmapped_note_types_notice(entries: list[str]) -> str:
    """Formats a one-time notice explaining that studied cards of unmapped note types were skipped."""
    if not entries:
        return ""
    noun = "Note type" if len(entries) == 1 else "Note types"
    pronoun = "it" if len(entries) == 1 else "them"
    return (
        f"{noun} not synced: {', '.join(entries)}. "
        f"Add {pronoun} in Jiten Settings → Decks to sync → Edit…"
    )


class SyncRunner:
    def __init__(
        self,
        executor: Executor,
        store: SnapshotStore,
        get_settings: Callable[[], Settings],
        get_profile_name: Callable[[], str],
        on_finished: Callable[[PushResult], None] | None = None,
        client_factory: Callable[[str, str], JitenClient] = default_client,
        should_continue: Callable[[], bool] = lambda: True,
        confirm: Callable[[preview.Preview, Callable[[], None], Callable[[], None]], None] | None = None,
        get_session_token: Callable[[], Any] = lambda: None,
        get_note_word_ids: Callable[[str], dict[int, tuple[int, int]]] | None = None,
        get_dirty_gen: Callable[[], int] | None = None,
    ):
        self.executor = executor
        self.store = store
        self.get_settings = get_settings
        self.get_profile_name = get_profile_name
        self.on_finished = on_finished
        self.client_factory = client_factory
        self.should_continue = should_continue
        self.confirm = confirm
        self.get_session_token = get_session_token
        self.get_note_word_ids = get_note_word_ids
        self.get_dirty_gen = get_dirty_gen
        self.active_credentials: tuple[str, str] | None = None
        self.running = False

    def start(self, full: bool = False, automatic: bool = False) -> bool:
        if self.running:
            return False
        self.running = True
        try:
            push = _Push(self, full, automatic)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            self.running = False
            return False
        push._guard(push.begin)()
        return True

    def status(self) -> dict:
        return self.store.get_meta(self.get_profile_name())

    def preconfirm_tokens(self, tokens: list[str] | set[str]) -> None:
        cleaned = {str(t) for t in tokens if t}
        if not cleaned:
            return
        settings = self.get_settings()
        if not settings.api_key:
            return
        meta_key = f"{self.get_profile_name()}|{settings.account_key_id}|preconfirmed"
        meta = self.store.get_meta(meta_key)
        meta["tokens"] = sorted(set(meta.get("tokens", [])) | cleaned)
        self.store.set_meta(meta_key, meta)


class _Push:
    def __init__(self, runner: SyncRunner, full: bool, automatic: bool):
        self.r = runner
        self.full = full
        self.automatic = automatic
        self.settings = runner.get_settings()
        self.profile_name = runner.get_profile_name()
        self.session_token = runner.get_session_token()
        self.client = runner.client_factory(self.settings.base_url, self.settings.api_key)
        self.result = PushResult(full=full, automatic=automatic, key_id=self.settings.account_key_id,
                                 profile_name=self.profile_name)
        runner.active_credentials = (self.settings.base_url, self.settings.api_key)
        self.batch_id = str(uuid.uuid4())
        self.key = ""
        self.scan: collect.Scan | None = None
        self.previous: dict[int, str] = {}
        self.resolved: dict[tuple[bool, str, str], tuple[int, int] | None] = {}
        self.resolve_batches: list[tuple[bool, list[tuple[str, str]]]] = []
        self.resolve_index = 0
        self.plan: dedupe.Plan | None = None
        self.shared_changed: list[int] = []
        self.sigs: dict[int, str] = {}
        self.chunks: list[tuple[bool, list[int]]] = []
        self.chunk_parse = False
        self.index = 0
        self.batches: list[list[tuple[int, dict]]] = []
        self.batch_index = 0
        self.covers: dict[int, list[int]] = {}
        self.rejected: list[str] = []
        self.unmatched: dict[str, None] = {}
        self.unmatched_seen: set[str] = set()
        self.show_progress = full
        self.done = False

    def _guard(self, fn: Callable[..., None]) -> Callable[..., None]:
        def run(*args: Any) -> None:
            if self.done:
                return
            try:
                fn(*args)
            except Exception as error:  # noqa: BLE001
                traceback.print_exc()
                self._fail(f"Unexpected error: {type(error).__name__}: {error}", "internal")
        return run

    def _run(self, fn: Callable[..., Any], on_success: Callable[[Any], None], *, with_collection: bool,
             label: str | None, on_failure: Callable[[Exception], None] | None = None) -> None:
        self.r.executor.run(fn, self._guard(on_success), self._guard(on_failure or self._on_error),
                            with_collection=with_collection, label=label)

    def _may_continue(self) -> bool:
        if (not self.r.should_continue()
                or self.r.get_profile_name() != self.profile_name
                or self.r.get_session_token() != self.session_token):
            self._fail("Stopped because Anki is closing or switching profiles. The rest will be sent next time.", "stopped")
            return False
        live = self.r.get_settings()
        if (
            not live.sync_enabled
            or live.api_key != self.settings.api_key
            or live.base_url != self.settings.base_url
        ):
            self._fail("Stopped because Jiten Sync settings changed.", "stopped")
            return False
        return True

    def begin(self) -> None:
        if not self.settings.api_key:
            return self._fail("No Jiten API key set. Add one in the addon settings.", "auth")
        if not self.settings.decks:
            return self._fail("No decks are set up to sync yet. Add one in the addon settings.", "config")
        cached = self.r.store.get_meta(self._account_key()).get(self.settings.account_key_id)
        if cached:
            return self._after_me(JitenUser(id=cached["id"], username=cached["username"]), remember=False)
        self._run(self.client.me, self._after_me, with_collection=False, label=self._label("Jiten: checking account…"))

    def _account_key(self) -> str:
        return f"{self.profile_name}|accounts"

    def _after_me(self, user: JitenUser, remember: bool = True) -> None:
        if not user.id:
            return self._fail("Jiten didn't return an account for this key.", "auth")
        self.result.username = user.username
        self.key = profile_key(self.profile_name, self.settings.base_url, user.id)
        if not self._may_continue():
            return
        if remember:
            accounts = self.r.store.get_meta(self._account_key())
            accounts[self.settings.account_key_id] = {"id": user.id, "username": user.username}
            self.r.store.set_meta(self._account_key(), accounts)
        if self.r.get_dirty_gen is not None:
            self.result.scan_dirty_gen = self.r.get_dirty_gen()
        self._run(self._scan, self._after_scan, with_collection=True,
                  label=self._label("Jiten: looking for changed cards…"))

    def _scan(self, col: Any) -> tuple[collect.Scan, dict[int, str]]:
        if col is None:
            raise RuntimeError("Collection closed")
        self.note_word_ids = (
            self.r.get_note_word_ids(self.profile_name) if self.r.get_note_word_ids is not None else {}
        )
        scan = collect.scan(col, self.settings, note_word_ids=self.note_word_ids)
        previous: dict[int, str] = {} if self.full else self.r.store.load(self.key)
        return scan, previous

    def _after_scan(self, scanned: tuple[collect.Scan, dict[int, str]]) -> None:
        if not self._may_continue():
            return
        self.scan, self.previous = scanned
        if not self.full:
            self.r.store.forget(
                self.key,
                [cid for cid in self.previous if cid not in self.scan.current and cid not in self.scan.held],
            )
        self.result.missing_decks = self.scan.missing_decks
        self.result.config_problems = self.scan.problems
        self.result.unmapped_note_types = self.scan.unmapped_note_types
        if self.automatic and self.r.confirm is not None:
            # Never look up words from an unconfirmed deck/mapping. Cards whose word is already known go on to
            # _after_resolve: duplicates of a confirmed deck's words need no preview, the rest still ask there.
            if self._has_unknown_unconfirmed_words():
                return self._fail(_CONFIRM_MSG, "confirm")
        by_parse: dict[bool, set[tuple[str, str]]] = {}
        for cid, text in self.scan.texts.items():
            if cid in self.scan.embedded_ids:
                continue
            by_parse.setdefault(self.scan.parse_of.get(cid, False), set()).add(text)
        self.resolved = {}
        self.resolve_batches = []
        now = time.time()
        for parse_mode, pair_set in sorted(by_parse.items()):
            pairs = sorted(pair_set)
            cached = ({} if self.full else self.r.store.get_resolved(
                self.settings.base_url, parse_mode, now, RESOLVE_MAX_AGE, RESOLVE_MAX_AGE_UNMATCHED
            ))
            for pair in pairs:
                if pair in cached:
                    self.resolved[(parse_mode, pair[0], pair[1])] = cached[pair]
            missing = [pair for pair in pairs if pair not in cached]
            batch_size = RESOLVE_BATCH_PARSED if parse_mode else RESOLVE_BATCH
            for i in range(0, len(missing), batch_size):
                self.resolve_batches.append((parse_mode, missing[i:i + batch_size]))
        self.resolve_index = 0
        if len(self.resolve_batches) > 1 or sum(len(b) for _, b in self.resolve_batches) > 20:
            self.show_progress = True
        self._next_resolve_batch()

    def _has_unknown_unconfirmed_words(self) -> bool:
        confirmed = self._confirmed_tokens()
        known: set[tuple[bool, tuple[str, str]]] = set()
        unconfirmed: set[tuple[bool, tuple[str, str]]] = set()
        for cid, text in self.scan.texts.items():
            pair = (self.scan.parse_of.get(cid, False), text)
            if self.scan.token_of.get(cid) in confirmed:
                known.add(pair)
            elif cid not in self.scan.embedded_ids and (
                cid not in self.previous or self.previous[cid].rsplit(":", 1)[0] != self.scan.current[cid]
            ):
                unconfirmed.add(pair)
        unknown = unconfirmed - known
        for parse_mode in {parse for parse, _ in unknown}:
            cached = self.r.store.get_resolved(
                self.settings.base_url, parse_mode, time.time(), RESOLVE_MAX_AGE, RESOLVE_MAX_AGE_UNMATCHED
            )
            if any(parse == parse_mode and text not in cached for parse, text in unknown):
                return True
        return False

    # Cache after each resolve batch so large first syncs checkpoint cleanly.
    def _next_resolve_batch(self) -> None:
        if self.resolve_index >= len(self.resolve_batches):
            return self._after_resolve()
        if not self._may_continue():
            return
        parse_mode, batch = self.resolve_batches[self.resolve_index]
        label = (f"Jiten: matching words ({self.resolve_index + 1}/{len(self.resolve_batches)})…"
                 if len(self.resolve_batches) > 1 else "Jiten: matching words…")
        self._run(lambda: self._resolve_batch(parse_mode, batch),
                  lambda found: self._after_resolve_batch(parse_mode, found),
                  with_collection=False, label=self._label(label))

    def _resolve_batch(self, parse_mode: bool, batch: list[tuple[str, str]]) -> dict[tuple[str, str], tuple[int, int] | None]:
        found = self.client.resolve_words(batch, parse_mode)
        try:
            self.r.store.put_resolved(self.settings.base_url, parse_mode, found, time.time())
        except Exception:  # noqa: BLE001 - folder may be removed during mid-flight uninstall
            pass
        return found

    def _after_resolve_batch(self, parse_mode: bool, found: dict[tuple[str, str], tuple[int, int] | None]) -> None:
        for pair, hit in found.items():
            self.resolved[(parse_mode, pair[0], pair[1])] = hit
        self.resolve_index += 1
        self._next_resolve_batch()

    def _after_resolve(self) -> None:
        if not self._may_continue():
            return
        plan = dedupe.plan(self.scan.current, self.scan.texts, self.scan.review_counts, self.resolved,
                           self.r.store.load_owners(self.key), parse_of=self.scan.parse_of,
                           embedded_ids=self.scan.embedded_ids)
        self.plan = plan
        self.sigs = plan.signatures
        changed = changed_cards(plan.signatures, self.previous)
        self.shared_changed = [cid for cid in changed if cid in plan.shared]
        to_send = [cid for cid in changed if cid not in plan.shared]
        self.result.cards_checked = len(changed)
        by_parse: dict[bool, list[int]] = {}
        for cid in to_send:
            by_parse.setdefault(self.scan.parse_of.get(cid, False), []).append(cid)
        self.chunks = [
            (parse_mode, cids[i:i + CHUNK_SIZE])
            for parse_mode, cids in sorted(by_parse.items())
            for i in range(0, len(cids), CHUNK_SIZE)
        ]
        if len(to_send) > 10 or len(self.chunks) > 1:
            self.show_progress = True
        if self.r.confirm is None:
            return self._commit_plan_and_send()
        confirmed = self._confirmed_tokens()
        # New and suspended cards are in to_send only to be recorded and never reach Jiten.
        # Only preview/confirm tokens that actually have sendable cards in this push.
        sendable = [cid for cid in to_send if cid in self.scan.texts]
        pending_tokens = {self.scan.token_of[cid] for cid in sendable if cid in self.scan.token_of} - confirmed
        if not pending_tokens:
            return self._commit_plan_and_send()
        if self.automatic:
            return self._fail(_CONFIRM_MSG, "confirm")
        self.show_progress = True
        self._ask(sendable, pending_tokens, len(self.shared_changed))

    def _commit_plan_and_send(self) -> None:
        if not self._may_continue():
            return
        if self.full:
            self.r.store.clear(self.key)
        if self.plan is not None:
            self.r.store.save_owners(self.key, self.plan.owners)
            self.result.shared_cards = len(self.plan.shared)
        # Notes sharing a Jiten word with the chosen note never reach Jiten, so they're recorded now.
        self.r.store.record(self.key, {cid: self.sigs[cid] for cid in self.shared_changed})
        if self.shared_changed:
            self.result.not_sent[SHARED_REASON] += len(self.shared_changed)
        self._next_chunk()

    def _confirm_key(self) -> str:
        return f"{self.key}|confirmed"

    def _confirmed_tokens(self) -> set[str]:
        confirmed = set(self.r.store.get_meta(self._confirm_key()).get("tokens", []))
        pre_key = f"{self.profile_name}|{self.settings.account_key_id}|preconfirmed"
        preconfirmed = set(self.r.store.get_meta(pre_key).get("tokens", []))
        return confirmed | preconfirmed

    def _confirmed(self, tokens: set[str]) -> None:
        meta = self.r.store.get_meta(self._confirm_key())
        meta["tokens"] = sorted(set(meta.get("tokens", [])) | tokens)
        self.r.store.set_meta(self._confirm_key(), meta)

    def _ask(self, to_send: list[int], tokens: set[str], shared: int) -> None:
        def gather_local(col):
            if col is None:
                raise RuntimeError("Collection closed")
            return collect.newest_reviews(col, to_send)

        def gather_remote(newest):
            cards = self.client.cards()
            return newest, {(int(c["wordId"]), int(c["readingIndex"])): c for c in cards}

        def show(gathered):
            if not self._may_continue():
                return
            newest, jiten_cards = gathered
            key_of = {
                cid: (
                    self.scan.embedded_ids[cid]
                    if cid in self.scan.embedded_ids
                    else (
                        self.resolved.get((self.scan.parse_of.get(cid, False), *self.scan.texts[cid]))
                        if cid in self.scan.texts else None
                    )
                )
                for cid in to_send
            }
            affected = {self.scan.deck_of[cid] for cid in to_send if cid in self.scan.deck_of}
            names = [self.scan.deck_names.get(d.deck_id, d.deck_name) for i, d in enumerate(self.settings.decks)
                     if d.deck_id in self.scan.present_decks and (not affected or i in affected)]
            p = preview.build(to_send, key_of, newest, jiten_cards, shared, names, texts=self.scan.texts)
            self.r.confirm(p, self._guard(lambda: self._proceed(tokens)), self._guard(self._cancel))

        def after_local(newest):
            if not self._may_continue():
                return
            self._run(lambda: gather_remote(newest), show, with_collection=False,
                      label=self._label("Jiten: checking existing cards…", force=True))

        self._run(gather_local, after_local, with_collection=True,
                  label=self._label("Jiten: preparing a preview…", force=True))

    def _proceed(self, tokens: set[str]) -> None:
        if not self._may_continue():
            return
        self._confirmed(tokens)
        self._commit_plan_and_send()

    def _cancel(self) -> None:
        if not self._may_continue():
            return
        self._fail("Sync cancelled.", "cancelled")

    def _next_chunk(self) -> None:
        if self.index >= len(self.chunks):
            return self._finish()
        if not self._may_continue():
            return
        self.chunk_parse, chunk = self.chunks[self.index]
        label = (f"Jiten: preparing cards ({self.index + 1}/{len(self.chunks)})…"
                 if len(self.chunks) > 1 else "Jiten: preparing cards…")
        def read_chunk(col):
            if col is None:
                raise RuntimeError("Collection closed")
            return collect.build_chunk(
                col,
                self.settings,
                self.scan,
                chunk,
                note_word_ids=getattr(self, "note_word_ids", None),
            )

        self._run(read_chunk, self._after_build,
                  with_collection=True, label=self._label(label))

    def _after_build(self, build: collect.ChunkBuild) -> None:
        if not self._may_continue():
            return
        # Only record noop cards that were already non-sendable at scan time. A card that became
        # suspended or emptied after the scan stays unrecorded so its active signature is never stored.
        safe_noops = {cid: self.sigs[cid] for cid in build.noop_ids if cid not in self.scan.texts}
        self.r.store.record(self.key, safe_noops)
        self.result.not_sent.update(build.skipped)
        self.covers = build.covers
        self.batches = split_by_size(build.entries, payload=lambda entry: entry[1])
        self.batch_index = 0
        self._next_batch()

    def _next_batch(self) -> None:
        if self.batch_index >= len(self.batches):
            self.index += 1
            return self._next_chunk()
        if not self._may_continue():
            return
        batch = self.batches[self.batch_index]
        payloads = [payload for _, payload in batch]
        deck_indices = sorted({self.scan.deck_of[cid] for cid, _ in batch if cid in self.scan.deck_of})
        deck_names = [self.scan.deck_names.get(self.settings.decks[i].deck_id, self.settings.decks[i].deck_name)
                      for i in deck_indices]
        deck_name = ", ".join(deck_names)[:120] if deck_names else None
        if len(self.chunks) > 1:
            label = f"Jiten: sending cards ({self.index + 1}/{len(self.chunks)})…"
        elif len(self.batches) > 1:
            label = f"Jiten: sending cards ({self.batch_index + 1}/{len(self.batches)})…"
        else:
            label = "Jiten: sending cards…"
        self._run(
            lambda: self.client.import_cards(payloads, self.chunk_parse,
                                             batch_id=self.batch_id, deck_name=deck_name),
            lambda response: self._after_batch(batch, response), with_collection=False,
            label=self._label(label, force=len(self.chunks) > 1 or len(self.batches) > 1),
            on_failure=self._on_batch_error,
        )

    def _after_batch(self, batch: list[tuple[int, dict]], response: dict) -> None:
        sent = [cid for kept, _ in batch for cid in self.covers.get(kept, [kept])]
        try:
            self.r.store.record(self.key, {cid: self.sigs[cid] for cid in sent})
        except Exception:  # noqa: BLE001 - folder may be removed during mid-flight uninstall
            pass
        self.result.cards_sent += len(batch)
        self.result.imported += int(response.get("imported", 0) or 0)
        self.result.updated += int(response.get("updated", 0) or 0)
        self.result.skipped_by_jiten += int(response.get("skipped", 0) or 0)
        self.result.review_logs += int(response.get("reviewLogs", 0) or 0)
        for word in (response.get("skippedWords") or []) + (response.get("skippedWordsReadingMismatch") or []):
            w = str(word)
            if w not in self.unmatched_seen:
                self.unmatched_seen.add(w)
                if len(self.unmatched) < UNMATCHED_WORD_LIMIT:
                    self.unmatched[w] = None
        self.batch_index += 1
        self._next_batch()

    def _on_batch_error(self, error: Exception) -> None:
        # Jiten validates a request before changing anything, so a refused request left Jiten
        # untouched. Its cards stay unrecorded for next time while the remaining batches still go out.
        if (isinstance(error, JitenError) and error.kind == "bad_request" and error.status in SKIPPABLE_STATUSES
                and len(self.rejected) + 1 < MAX_REJECTED_REQUESTS):
            self.rejected.append(str(error))
            self.batch_index += 1
            return self._next_batch()
        return self._on_error(error)

    def _label(self, text: str, *, force: bool = False) -> str | None:
        # Skip the modal progress popup on quick incremental pushes so 1-card syncs don't flash center-screen.
        if self.automatic or (not self.show_progress and not force):
            return None
        return text

    def _on_error(self, error: Exception) -> None:
        if not self._may_continue():
            return
        if isinstance(error, JitenError):
            self.result.retry_after = error.retry_after
            if error.kind == "auth" and self.settings.api_key:
                accounts = self.r.store.get_meta(self._account_key())
                if accounts.pop(self.settings.account_key_id, None) is not None:
                    self.r.store.set_meta(self._account_key(), accounts)
            return self._fail(str(error), error.kind)
        return self._fail(f"{type(error).__name__}: {error}", "internal")

    def _fail(self, message: str, kind: str) -> None:
        self.result.ok = False
        self.result.error = message
        self.result.error_kind = kind
        self._finish()

    def _finish(self) -> None:
        if self.done:
            return
        self.done = True
        if self.rejected and self.result.ok:
            self.result.ok = False
            self.result.error_kind = "bad_request"
            req_word = "request" if len(self.rejected) == 1 else "requests"
            self.result.error = (f"Jiten refused {len(self.rejected)} {req_word}. Those cards will be tried again "
                                 f"next time. {self.rejected[0]}")
        self.result.unmatched_words = list(self.unmatched)
        self.result.unmatched_total = len(self.unmatched_seen)
        self.result.finished_at = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")
        try:
            if self.result.error_kind != "cancelled":
                self.r.store.set_meta(self.profile_name, self.result.to_meta())
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        finally:
            self.r.active_credentials = None
            self.r.running = False
        if self.r.on_finished:
            try:
                self.r.on_finished(self.result)
            except Exception:  # noqa: BLE001 - a display problem must not affect the next push
                traceback.print_exc()
