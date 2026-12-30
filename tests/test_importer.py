"""Tests for Deck Importer (.apkg validation, parent deck placement, Sync registration) and media API client."""

from __future__ import annotations

import gzip
import io
import json
import os
import types
import unittest
import urllib.error
import zipfile
from dataclasses import dataclass
from unittest.mock import patch

from jiten_suite.client import (
    DECK_FORMAT_ANKI,
    DOWNLOAD_TYPE_FULL,
    DOWNLOAD_TYPE_OCCURRENCE_COUNT,
    DOWNLOAD_TYPE_TARGET_COVERAGE,
    DOWNLOAD_TYPE_TOP_CHRONOLOGICAL,
    DOWNLOAD_TYPE_TOP_DECK_FREQ,
    DOWNLOAD_TYPE_TOP_GLOBAL_FREQ,
    MAX_COVER_BYTES,
    ORDER_CHRONOLOGICAL,
    ORDER_DECK_FREQ,
    DownloadOptions,
    JitenClient,
    JitenError,
    MediaDeck,
    build_download_payload,
    count_cache_key,
    local_word_count,
    min_target_coverage_for,
    resolve_cover_url,
)
from jiten_suite.importer.importer import (
    _default_import_request,
    ImportValidationError,
    detect_lapis_fields,
    import_apkg_into_collection,
    register_deck_with_sync,
    remove_temp_file,
    validate_apkg_bytes,
    write_temp_apkg,
)
from jiten_suite.settings import DeckSync, NoteTypeMapping, Settings


def _make_apkg_bytes(member: str = "collection.anki21b", content: bytes = b"anki") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member, content)
    return buf.getvalue()


@dataclass
class _FakeDeckNameId:
    id: int
    name: str


@dataclass
class _FakeCard:
    id: int
    did: int
    nid: int


class _FakeNote:
    def __init__(self, nid: int, mid: int, cards: list[_FakeCard]):
        self.id = nid
        self.mid = mid
        self._cards = cards

    def cards(self) -> list[_FakeCard]:
        return list(self._cards)


class _FakeDecks:
    def __init__(self, col: "_FakeCol"):
        self._col = col

    def all_names_and_ids(self) -> list[_FakeDeckNameId]:
        return [_FakeDeckNameId(id=did, name=name) for did, name in self._col.decks_map.items()]

    def get(self, did: int, default: bool = True) -> dict | None:
        name = self._col.decks_map.get(did)
        if name is None:
            return None
        return {"id": did, "name": name}

    def id_for_name(self, name: str) -> int | None:
        for did, dname in self._col.decks_map.items():
            if dname == name:
                return did
        return None

    def rename(self, did: int, new_name: str) -> None:
        old_name = self._col.decks_map[did]
        prefix = old_name + "::"
        self._col.decks_map[did] = new_name
        for other_id, other_name in list(self._col.decks_map.items()):
            if other_name.startswith(prefix):
                self._col.decks_map[other_id] = new_name + "::" + other_name[len(prefix) :]

    def deck_and_child_ids(self, did: int) -> list[int]:
        if did not in self._col.decks_map:
            return []
        root = self._col.decks_map[did]
        prefix = root + "::"
        return [
            other_id
            for other_id, other_name in self._col.decks_map.items()
            if other_id == did or other_name.startswith(prefix)
        ]

    def remove(self, dids: list[int]) -> None:
        for did in dids:
            self._col.decks_map.pop(did, None)


class _FakeModels:
    def __init__(self, models: dict[int, dict]):
        self._models = models

    def get(self, mid: int) -> dict | None:
        return self._models.get(mid)


class _FakeCol:
    def __init__(
        self,
        initial_decks: dict[int, str],
        models: dict[int, dict],
        import_deck_name: str,
        import_deck_id: int = 200,
        import_mid: int = 9001,
    ):
        self.decks_map = dict(initial_decks)
        self.decks = _FakeDecks(self)
        self.models = _FakeModels(models)
        self.cards: dict[int, _FakeCard] = {}
        self.notes: dict[int, _FakeNote] = {}
        self._import_deck_name = import_deck_name
        self._import_deck_id = import_deck_id
        self._import_mid = import_mid

    def import_anki_package(self, req):
        did = self._import_deck_id
        self.decks_map[did] = self._import_deck_name
        c1 = _FakeCard(id=1001, did=did, nid=501)
        c2 = _FakeCard(id=1002, did=did, nid=502)
        self.cards[c1.id] = c1
        self.cards[c2.id] = c2
        self.notes[501] = _FakeNote(501, self._import_mid, [c1])
        self.notes[502] = _FakeNote(502, self._import_mid, [c2])

        def _entry(nid: int):
            return types.SimpleNamespace(id=types.SimpleNamespace(nid=nid))

        log = types.SimpleNamespace(
            new=[_entry(501), _entry(502)],
            updated=[],
            duplicate=[_entry(503)],
            conflicting=[],
            empty_first_field=[],
            missing_notetype=[],
            missing_deck=[],
            found_notes=3,
        )
        return types.SimpleNamespace(log=log)

    def get_note(self, nid: int) -> _FakeNote:
        return self.notes[nid]

    def find_cards(self, query: str) -> list[int]:
        if query.startswith("did:"):
            did = int(query.split(":", 1)[1])
            return [cid for cid, card in self.cards.items() if card.did == did]
        return []

    def find_notes(self, query: str) -> list[int]:
        if query.startswith("did:"):
            did = int(query.split(":", 1)[1])
            return list({card.nid for card in self.cards.values() if card.did == did})
        return []

    def set_deck(self, card_ids: list[int], target_did: int) -> None:
        for cid in card_ids:
            self.cards[cid].did = target_did


class _FakeResponse:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None):
        self._body = body
        self.headers = headers or {}

    def read(self, amt: int = -1) -> bytes:
        if amt is None or amt < 0:
            return self._body
        return self._body[:amt]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


LAPIS_MODEL = {
    "id": 9001,
    "name": "Lapis",
    "flds": [
        {"name": "Expression"},
        {"name": "ExpressionFurigana"},
        {"name": "ExpressionReading"},
        {"name": "MainDefinition"},
    ],
    "tmpls": [{"name": "Mining Card"}],
}


class ImporterTests(unittest.TestCase):
    def test_validate_apkg_bytes(self) -> None:
        with self.assertRaises(ImportValidationError):
            validate_apkg_bytes(b"")
        with self.assertRaises(ImportValidationError):
            validate_apkg_bytes(b"not a zip file")

        empty_zip = io.BytesIO()
        with zipfile.ZipFile(empty_zip, "w"):
            pass
        with self.assertRaises(ImportValidationError):
            validate_apkg_bytes(empty_zip.getvalue())

        wrong_zip = _make_apkg_bytes("readme.txt", b"hello")
        with self.assertRaises(ImportValidationError):
            validate_apkg_bytes(wrong_zip)

        validate_apkg_bytes(_make_apkg_bytes("collection.anki21b"))
        validate_apkg_bytes(_make_apkg_bytes("collection.anki2"))

    def test_temp_apkg_write_and_cleanup(self) -> None:
        path = write_temp_apkg(_make_apkg_bytes())
        try:
            self.assertTrue(os.path.isfile(path))
        finally:
            remove_temp_file(path)
        self.assertFalse(os.path.exists(path))

    def test_import_without_parent_deck(self) -> None:
        col = _FakeCol({1: "Default"}, {9001: LAPIS_MODEL}, "葬送のフリーレン")
        res = import_apkg_into_collection(col, "/tmp/x.apkg", request_factory=lambda p: p)
        self.assertEqual(res.added, 2)
        self.assertEqual(res.skipped, 1)
        self.assertTrue(res.primary_deck_is_new)
        self.assertEqual(res.primary_deck_id, 200)
        self.assertEqual(res.primary_deck_name, "葬送のフリーレン")
        self.assertEqual(res.note_type_ids, [9001])

    def test_import_places_new_deck_under_parent(self) -> None:
        col = _FakeCol({1: "Default"}, {9001: LAPIS_MODEL}, "葬送のフリーレン")
        res = import_apkg_into_collection(col, "/tmp/x.apkg", parent_deck="Jiten", request_factory=lambda p: p)
        self.assertEqual(res.primary_deck_id, 200)
        self.assertEqual(res.primary_deck_name, "Jiten::葬送のフリーレン")
        self.assertEqual(col.decks_map[200], "Jiten::葬送のフリーレン")

    def test_reimport_merges_into_existing_parent_child_deck(self) -> None:
        col = _FakeCol(
            {1: "Default", 50: "Jiten", 51: "Jiten::葬送のフリーレン"},
            {9001: LAPIS_MODEL},
            "葬送のフリーレン",
            import_deck_id=200,
        )
        res = import_apkg_into_collection(col, "/tmp/x.apkg", parent_deck="Jiten", request_factory=lambda p: p)
        self.assertFalse(res.primary_deck_is_new)
        self.assertEqual(res.primary_deck_id, 51)
        self.assertEqual(res.primary_deck_name, "Jiten::葬送のフリーレン")
        self.assertNotIn(200, col.decks_map)
        self.assertTrue(all(card.did == 51 for card in col.cards.values()))

    def test_subdeck_prepends_main_title_with_and_without_parent_deck(self) -> None:
        col1 = _FakeCol({1: "Default"}, {9001: LAPIS_MODEL}, "Volume 1")
        res1 = import_apkg_into_collection(col1, "/tmp/x.apkg", name_prefix="Spongebob", request_factory=lambda p: p)
        self.assertEqual(res1.primary_deck_name, "Spongebob - Volume 1")
        self.assertEqual(col1.decks_map[200], "Spongebob - Volume 1")

        col2 = _FakeCol({1: "Default"}, {9001: LAPIS_MODEL}, "Volume 1")
        res2 = import_apkg_into_collection(
            col2, "/tmp/x.apkg", parent_deck="Jiten", name_prefix="Spongebob", request_factory=lambda p: p
        )
        self.assertEqual(res2.primary_deck_name, "Jiten::Spongebob - Volume 1")
        self.assertEqual(col2.decks_map[200], "Jiten::Spongebob - Volume 1")

        # Doesn't double-prefix if the subdeck name already starts with the main title.
        col3 = _FakeCol({1: "Default"}, {9001: LAPIS_MODEL}, "Spongebob - Volume 1")
        res3 = import_apkg_into_collection(col3, "/tmp/x.apkg", name_prefix="Spongebob", request_factory=lambda p: p)
        self.assertEqual(res3.primary_deck_name, "Spongebob - Volume 1")

        # Re-importing the same subdeck merges cleanly into the existing prefixed deck.
        col4 = _FakeCol(
            {1: "Default", 51: "Spongebob - Volume 1"},
            {9001: LAPIS_MODEL},
            "Volume 1",
            import_deck_id=200,
        )
        res4 = import_apkg_into_collection(col4, "/tmp/x.apkg", name_prefix="Spongebob", request_factory=lambda p: p)
        self.assertEqual(res4.primary_deck_id, 51)
        self.assertEqual(res4.primary_deck_name, "Spongebob - Volume 1")
        self.assertNotIn(200, col4.decks_map)

        # Main deck also uses global title language when target_deck_name is provided.
        col5 = _FakeCol({1: "Default"}, {9001: LAPIS_MODEL}, "葬送のフリーレン")
        res5 = import_apkg_into_collection(
            col5, "/tmp/x.apkg", parent_deck="Jiten", target_deck_name="Frieren", request_factory=lambda p: p
        )
        self.assertEqual(res5.primary_deck_name, "Jiten::Frieren")
        self.assertEqual(col5.decks_map[200], "Jiten::Frieren")

    def test_detect_lapis_fields(self) -> None:
        self.assertEqual(
            detect_lapis_fields(["Expression", "ExpressionFurigana", "ExpressionReading", "MainDefinition"]),
            ("Expression", 0, "ExpressionReading", 2),
        )
        self.assertEqual(detect_lapis_fields(["Word", "Reading"]), ("Word", 0, "Reading", 1))
        self.assertEqual(detect_lapis_fields(["ColA", "ColB", "ColC"]), ("ColA", 0, "ColC", 2))

    def test_direct_sync_registration_new_deck(self) -> None:
        col = _FakeCol({1: "Default", 200: "Jiten::葬送のフリーレン"}, {9001: LAPIS_MODEL}, "葬送のフリーレン")
        settings = Settings(sync_enabled=True)
        saved: list[Settings] = []

        reg = register_deck_with_sync(
            col,
            200,
            "Jiten::葬送のフリーレン",
            [9001],
            new_deck=True,
            get_settings=lambda: settings,
            save_settings=lambda s: saved.append(s),
        )
        self.assertEqual(reg.status, "added")
        self.assertEqual(len(saved), 1)
        self.assertEqual(len(settings.decks), 1)
        added = settings.decks[0]
        self.assertEqual(added.deck_id, 200)
        self.assertEqual(added.deck_name, "Jiten::葬送のフリーレン")
        nt = added.note_types[9001]
        self.assertEqual((nt.word_field, nt.reading_field, nt.word_ord, nt.reading_ord), ("Expression", "ExpressionReading", 0, 2))
        self.assertEqual((nt.template_ord, nt.template_name, nt.parse_words), (0, "Mining Card", False))
        self.assertEqual(reg.tokens, [f"200:9001:{nt.fingerprint()}"])

    def test_import_into_existing_deck_keeps_first_sync_preview(self) -> None:
        col = _FakeCol({1: "Default", 200: "Existing"}, {9001: LAPIS_MODEL}, "Existing")
        reg = register_deck_with_sync(
            col, 200, "Existing", [9001], get_settings=Settings, save_settings=lambda s: None, new_deck=False,
        )
        self.assertEqual(reg.status, "added")
        self.assertEqual(reg.tokens, [])

    def test_preconfirmed_imported_deck_syncs_automatically_without_preview(self) -> None:
        import tempfile
        from jiten_suite.sync.snapshot import SnapshotStore
        from jiten_suite.sync.sync import SyncRunner
        from jiten_suite.client import JitenUser

        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            store = SnapshotStore(os.path.join(tmp, "state.sqlite"))
            nt = NoteTypeMapping(9001, "Lapis", "Expression", "ExpressionReading", 0, "Mining Card")
            settings = Settings(api_key="ak_test", decks=[DeckSync(200, "Jiten::Frieren", {9001: nt})])

            class _InlineExecutor:
                def run(self, fn, on_success, on_failure, *, with_collection, label):
                    try:
                        val = fn(object()) if with_collection else fn()
                    except Exception as err:
                        on_failure(err)
                        return
                    on_success(val)

            class _FakeClient:
                def __init__(self, *_a):
                    self.imported = []

                def me(self):
                    return JitenUser(id="u1", username="tester")

                def resolve_words(self, pairs, parse_words):
                    return {p: (100, 0) for p in pairs}

                def import_cards(self, entries, parse_words, **_kw):
                    self.imported.extend(entries)
                    return {"imported": len(entries), "updated": 0, "reviewLogsAdded": 1}

            fake_client = _FakeClient()
            results = []
            confirm_calls = []
            runner = SyncRunner(
                executor=_InlineExecutor(),
                store=store,
                get_settings=lambda: settings,
                get_profile_name=lambda: "User 1",
                on_finished=results.append,
                client_factory=lambda *a: fake_client,
                confirm=lambda p, ok, cancel: confirm_calls.append(p),
            )
            runner.preconfirm_tokens([f"200:9001:{nt.fingerprint()}"])

            from jiten_suite.sync import collect
            scan = collect.Scan(
                current={1: "1:1000:a:fp:h"},
                deck_of={1: 0},
                parse_of={1: False},
                texts={1: ("猫", "ねこ")},
                review_counts={1: 1},
                present_decks={200},
                deck_names={200: "Jiten::Frieren"},
                token_of={1: f"200:9001:{nt.fingerprint()}"},
            )
            built = collect.ChunkBuild(entries=[(1, {"Card": {"Word": "猫"}, "ReviewLogs": []})], covers={1: [1]})
            with patch("jiten_suite.sync.sync.collect.scan", return_value=scan), \
                 patch("jiten_suite.sync.sync.collect.build_chunk", return_value=built):
                runner.start(full=False, automatic=True)

            self.assertEqual(len(results), 1)
            self.assertTrue(results[0].ok, results[0].error)
            self.assertEqual(results[0].cards_sent, 1)
            self.assertEqual(confirm_calls, [])

            # If the user later changes the field mapping, the new fingerprint still requires confirmation.
            scan_changed = collect.Scan(
                current={2: "1:2000:a:fp2:h"},
                deck_of={2: 0},
                parse_of={2: False},
                texts={2: ("犬", "いぬ")},
                review_counts={2: 1},
                present_decks={200},
                deck_names={200: "Jiten::Frieren"},
                token_of={2: "200:9001:differentfp"},
            )
            with patch("jiten_suite.sync.sync.collect.scan", return_value=scan_changed):
                runner.start(full=False, automatic=True)
            self.assertEqual(len(results), 2)
            self.assertEqual(results[1].error_kind, "confirm")

    def test_direct_sync_registration_covered_by_parent_and_updates_missing_note_type(self) -> None:
        col = _FakeCol(
            {1: "Default", 50: "Jiten", 200: "Jiten::葬送のフリーレン"},
            {9001: LAPIS_MODEL},
            "葬送のフリーレン",
        )
        existing_nt = NoteTypeMapping(9001, "Lapis", "Expression", "ExpressionReading", 0, "Mining Card")
        settings = Settings(decks=[DeckSync(50, "Jiten", {9001: existing_nt})])
        saved: list[Settings] = []
        reg = register_deck_with_sync(
            col, 200, "Jiten::葬送のフリーレン", [9001], get_settings=lambda: settings, save_settings=saved.append
        )
        self.assertEqual(reg.status, "already_covered")
        self.assertEqual(saved, [])

        settings2 = Settings(decks=[DeckSync(50, "Jiten", {})])
        reg2 = register_deck_with_sync(
            col, 200, "Jiten::葬送のフリーレン", [9001], get_settings=lambda: settings2, save_settings=saved.append
        )
        self.assertEqual(reg2.status, "updated_existing")
        self.assertEqual(reg2.tokens, [])
        self.assertEqual(len(saved), 1)
        self.assertIn(9001, settings2.decks[0].note_types)

    def test_direct_sync_registration_skips_when_sync_disabled(self) -> None:
        col = _FakeCol({1: "Default"}, {9001: LAPIS_MODEL}, "Deck")
        settings = Settings(sync_enabled=False)
        saved: list[Settings] = []
        reg = register_deck_with_sync(
            col, 200, "Deck", [9001], get_settings=lambda: settings, save_settings=saved.append
        )
        self.assertEqual(reg.status, "unavailable")
        self.assertEqual(saved, [])

    def test_import_request_on_current_and_oldest_supported_anki(self) -> None:
        import anki.collection
        import anki.import_export_pb2 as pb2

        def check(request) -> None:
            self.assertEqual(request.package_path, "/tmp/deck.apkg")
            self.assertEqual(request.options.update_notetypes, 2)  # Never overwrites the user's note type.
            self.assertFalse(request.options.merge_notetypes)
            self.assertFalse(request.options.with_scheduling)

        check(_default_import_request("/tmp/deck.apkg"))

        # Anki 23.10: not exported from anki.collection, and no with_deck_configs option.
        real_options = pb2.ImportAnkiPackageOptions

        def old_options(**kwargs):
            if "with_deck_configs" in kwargs:
                raise ValueError('Protocol message ImportAnkiPackageOptions has no "with_deck_configs" field.')
            return real_options(**kwargs)

        if hasattr(anki.collection, "ImportAnkiPackageOptions"):
            self.addCleanup(setattr, anki.collection, "ImportAnkiPackageOptions", real_options)
            del anki.collection.ImportAnkiPackageOptions
        with patch.object(pb2, "ImportAnkiPackageOptions", old_options):
            check(_default_import_request("/tmp/deck.apkg"))


class MediaClientTests(unittest.TestCase):
    def test_resolve_cover_url(self) -> None:
        self.assertIsNone(resolve_cover_url("nocover.jpg", "https://api.jiten.moe"))
        self.assertIsNone(resolve_cover_url("https://evil.example/a.jpg", "https://api.jiten.moe"))
        self.assertIsNone(resolve_cover_url("http://cdn.jiten.moe/1/cover.jpg", "https://api.jiten.moe"))
        self.assertEqual(
            resolve_cover_url("https://cdn.jiten.moe/1/cover.jpg", "https://api.jiten.moe"),
            "https://cdn.jiten.moe/1/cover.jpg?width=160",
        )
        self.assertEqual(
            resolve_cover_url("https://cdn.jiten.moe/1/cover.jpg?v=2", "https://api.jiten.moe"),
            "https://cdn.jiten.moe/1/cover.jpg?v=2&width=160",
        )
        self.assertEqual(
            resolve_cover_url("https://cdn.jiten.moe/1/cover.jpg?width=80", "https://api.jiten.moe"),
            "https://cdn.jiten.moe/1/cover.jpg?width=80",
        )

    def test_local_word_count_and_download_payload(self) -> None:
        deck = MediaDeck(deck_id=1, media_type=1, original_title="Test", unique_word_count=3000)
        self.assertEqual(
            local_word_count(deck, DownloadOptions(mode="manual", manual_type=DOWNLOAD_TYPE_FULL), authenticated=True),
            3000,
        )
        self.assertEqual(
            local_word_count(
                deck,
                DownloadOptions(mode="manual", manual_type=DOWNLOAD_TYPE_TOP_DECK_FREQ, min_frequency=100, max_frequency=1500),
                authenticated=False,
            ),
            1400,
        )
        self.assertEqual(
            local_word_count(
                deck,
                DownloadOptions(mode="manual", manual_type=DOWNLOAD_TYPE_TOP_CHRONOLOGICAL, min_frequency=0, max_frequency=5000),
                authenticated=True,
            ),
            3000,
        )
        self.assertIsNone(
            local_word_count(
                deck, DownloadOptions(mode="manual", manual_type=DOWNLOAD_TYPE_FULL, exclude_kana=True), authenticated=False
            )
        )
        self.assertIsNone(
            local_word_count(
                deck, DownloadOptions(mode="manual", manual_type=DOWNLOAD_TYPE_TOP_GLOBAL_FREQ), authenticated=False
            )
        )
        self.assertIsNone(local_word_count(deck, DownloadOptions(mode="occurrence"), authenticated=False))
        self.assertIsNone(local_word_count(deck, DownloadOptions(mode="target"), authenticated=True))

        target_payload = build_download_payload(
            DownloadOptions(
                mode="target",
                target_percentage=85.5,
                start_from_known=True,
                order=ORDER_CHRONOLOGICAL,
                exclude_kana=True,
                exclude_mature_mastered_blacklisted=True,
                exclude_all_tracked_words=True,
                exclude_example_sentences=True,
            ),
            authenticated=True,
            has_example_sentences=True,
        )
        self.assertEqual(target_payload["format"], DECK_FORMAT_ANKI)
        self.assertEqual(target_payload["downloadType"], DOWNLOAD_TYPE_TARGET_COVERAGE)
        self.assertFalse(target_payload["excludeKana"])
        self.assertTrue(target_payload["excludeExampleSentences"])

        with self.assertRaises(JitenError) as ctx:
            build_download_payload(DownloadOptions(mode="target"), authenticated=False)
        self.assertEqual(ctx.exception.kind, "auth")

        occ_payload = build_download_payload(
            DownloadOptions(mode="occurrence", occurrence_op="lte", occurrence_threshold=3, exclude_example_sentences=True),
            authenticated=False,
            has_example_sentences=False,
        )
        self.assertEqual(occ_payload["downloadType"], DOWNLOAD_TYPE_OCCURRENCE_COUNT)
        self.assertEqual(occ_payload["maxOccurrences"], 3)
        self.assertFalse(occ_payload["excludeExampleSentences"])

        p1 = build_download_payload(DownloadOptions(mode="occurrence", order=ORDER_DECK_FREQ), authenticated=False)
        p2 = build_download_payload(
            DownloadOptions(mode="occurrence", order=ORDER_CHRONOLOGICAL, exclude_example_sentences=True),
            authenticated=False,
        )
        self.assertEqual(count_cache_key(10, p1, "acc1"), count_cache_key(10, p2, "acc1"))
        self.assertEqual(min_target_coverage_for(MediaDeck(1, 1, "A", coverage=71.23), True), 71.3)
        self.assertEqual(min_target_coverage_for(MediaDeck(1, 1, "A", coverage=0.0), True), 1.0)
        self.assertEqual(min_target_coverage_for(MediaDeck(1, 1, "A", coverage=0.4), False), 1.0)

        low_target = build_download_payload(
            DownloadOptions(mode="target", target_percentage=0.0, start_from_known=False),
            authenticated=True,
        )
        self.assertEqual(low_target["targetPercentage"], 1.0)

        global_order_payload = build_download_payload(
            DownloadOptions(mode="occurrence", order=2, frequency_source=1),
            authenticated=False,
        )
        self.assertEqual(global_order_payload["frequencySource"], 1)

    def test_client_catalog_known_detail_count_download_and_cover(self) -> None:
        captured = []

        def fake_open(req, timeout=None):
            captured.append(req)
            if "/known-ids/amount" in req.full_url:
                return _FakeResponse(json.dumps({"young": 100, "mature": 200, "mastered": 50}).encode("utf-8"))
            if "/get-media-decks" in req.full_url:
                body = json.dumps(
                    {
                        "data": [
                            {
                                "deckId": 101,
                                "mediaType": 7,
                                "originalTitle": "葬送のフリーレン",
                                "romajiTitle": "Sousou no Frieren",
                                "uniqueWordCount": 4820,
                                "childrenDeckCount": 28,
                                "coverage": 71.4,
                                "youngCoverage": 8.2,
                                "readableSentences": 60.0,
                            }
                        ],
                        "totalItems": 1,
                        "pageSize": 20,
                        "currentOffset": 0,
                    }
                ).encode("utf-8")
                return _FakeResponse(gzip.compress(body), {"Content-Encoding": "gzip"})
            if "/detail" in req.full_url:
                payload = {
                    "data": {
                        "mainDeck": {"deckId": 10, "mediaType": 1, "originalTitle": "Root", "uniqueWordCount": 1000},
                        "subDecks": [{"deckId": 11, "mediaType": 1, "originalTitle": "Ep 1", "uniqueWordCount": 200}],
                    },
                    "totalItems": 2,
                    "pageSize": 1,
                    "currentOffset": 0,
                }
                return _FakeResponse(json.dumps(payload).encode("utf-8"))
            if "/vocabulary-count" in req.full_url:
                return _FakeResponse(b"412")
            if "/download" in req.full_url:
                return _FakeResponse(b"PK\x03\x04fakeapkg")
            if "cdn.jiten.moe" in req.full_url:
                return _FakeResponse(b"\xff\xd8\xffjpeg", {"Content-Type": "image/jpeg"})
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        anon = JitenClient("https://api.jiten.moe", "")
        with patch("jiten_suite.client._OPENER.open", side_effect=fake_open):
            page = anon.media_decks(source="catalog", title_filter="Frieren", media_type=1)
        self.assertEqual(len(page.decks), 1)
        self.assertEqual(page.decks[0].media_label, "Visual Novel")
        self.assertEqual(page.decks[0].media_short_label, "VN")
        self.assertNotIn("Authorization", captured[0].headers)

        with self.assertRaises(JitenError) as ctx:
            anon.media_decks(source="ongoing")
        self.assertEqual(ctx.exception.kind, "auth")

        client = JitenClient("https://api.jiten.moe", "ak_secret")
        with patch("jiten_suite.client._OPENER.open", side_effect=fake_open):
            known = client.known_word_amounts()
            self.assertEqual(known.total_known, 350)
            detail = client.deck_detail(10)
            self.assertTrue(detail.has_more)
            self.assertEqual(client.vocabulary_count(10, {"format": 1}), 412)
            self.assertTrue(client.download_deck(10, {"format": 1}).startswith(b"PK"))
            cover = client.fetch_cover("https://cdn.jiten.moe/10/cover.jpg")
            self.assertEqual(cover, (b"\xff\xd8\xffjpeg", "image/jpeg"))
        self.assertNotIn("Authorization", captured[-1].headers)

        # Oversized or SVG covers are rejected.
        with patch(
            "jiten_suite.client._OPENER.open",
            return_value=_FakeResponse(b"x" * (MAX_COVER_BYTES + 10), {"Content-Type": "image/jpeg"}),
        ):
            self.assertIsNone(client.fetch_cover("https://cdn.jiten.moe/10/huge.jpg"))
        with patch(
            "jiten_suite.client._OPENER.open",
            return_value=_FakeResponse(b"<svg/>", {"Content-Type": "image/svg+xml"}),
        ):
            self.assertIsNone(client.fetch_cover("https://cdn.jiten.moe/10/bad.svg"))

        err_429 = urllib.error.HTTPError(
            "https://api.jiten.moe/api/media-deck/1/download",
            429,
            "Too Many Requests",
            {"Retry-After": "45"},
            io.BytesIO(b"Daily deck download quota reached."),
        )
        with patch("jiten_suite.client._OPENER.open", side_effect=err_429):
            with self.assertRaises(JitenError) as ctx2:
                client.download_deck(1, {"format": 1})
        self.assertEqual((ctx2.exception.kind, ctx2.exception.retry_after), ("rate_limited", 45))
        self.assertIn("Daily deck download quota reached.", str(ctx2.exception))

    def test_best_matching_deck_index_and_link_existing_deck(self) -> None:
        from jiten_suite.covers import CoverCache
        from jiten_suite.imported_decks import ImportedDeckStore
        from jiten_suite.importer.controller import ImporterController
        from jiten_suite.importer.ui import best_matching_deck_index

        decks = [
            (10, "Core 2k"),
            (20, "Jiten::Death Note"),
            (30, "Anime::Spongebob - Volume 1"),
        ]
        main = MediaDeck(deck_id=100, media_type=1, original_title="デスノート", english_title="Death Note")
        self.assertEqual(best_matching_deck_index(decks, main, main, "Death Note"), 1)

        root = MediaDeck(deck_id=200, media_type=1, original_title="スポンジボブ", english_title="Spongebob")
        sub = MediaDeck(deck_id=201, media_type=1, original_title="第1巻", english_title="Volume 1")
        self.assertEqual(best_matching_deck_index(decks, sub, root, "Spongebob - Volume 1"), 2)

        # Unrelated deck with same generic subdeck leaf ('Volume 1') must not beat series-qualified match.
        ambig_decks = [
            (1, "Anime::Bleach::Volume 1"),
            (2, "Jiten::Spongebob::Volume 1"),
        ]
        self.assertEqual(best_matching_deck_index(ambig_decks, sub, root, "Spongebob - Volume 1"), 1)

        # Case-insensitive deck rename must not self-merge or delete an empty deck.
        case_col = _FakeCol({1: "Default"}, {9001: LAPIS_MODEL}, "Re:ZERO")
        case_col.decks.id_for_name = lambda name: next(
            (did for did, dname in case_col.decks_map.items() if dname.lower() == name.lower()),
            None,
        )
        case_res = import_apkg_into_collection(
            case_col,
            "/tmp/x.apkg",
            target_deck_name="Re:Zero",
            request_factory=lambda p: p,
        )
        self.assertEqual(case_res.primary_deck_name, "Re:Zero")
        self.assertIn(case_res.primary_deck_id, case_col.decks_map)

        unrelated = MediaDeck(deck_id=300, media_type=4, original_title="別の本")
        self.assertEqual(best_matching_deck_index(decks, unrelated, unrelated, "別の本"), 0)

        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            store = ImportedDeckStore(tmp)
            settings = Settings(api_key="ak_test")
            notified: list[int] = []
            unlinked_calls: list[bool] = []
            fake_col = _FakeCol({10: "Core 2k", 20: "Jiten::Death Note", 30: "Anime::Spongebob - Volume 1"}, {}, "Unused")
            fake_mw = types.SimpleNamespace(col=fake_col)
            ctrl = ImporterController(
                mw=fake_mw,
                cover_cache=CoverCache(os.path.join(tmp, "covers")),
                get_settings=lambda: settings,
                save_settings=lambda _s: None,
                get_profile_gen=lambda: 1,
                anki_closing=lambda: False,
                open_settings=lambda: None,
                run_background=lambda fn, ok, fail: None,
                get_profile_name=lambda: "User 1",
                imported_store=store,
                on_deck_imported=lambda link: notified.append(link.jiten_deck_id),
                on_deck_unlinked=lambda: unlinked_calls.append(True),
            )
            ok, msg = ctrl._link_existing_deck(201, 30, "Anime::Spongebob - Volume 1", parent_jiten_deck_id=200)
            self.assertTrue(ok)
            self.assertIn("Added to Jiten Coverage", msg)
            self.assertEqual(notified, [201])
            saved = store.load("User 1")
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0].anki_deck_id, 30)
            self.assertEqual(saved[0].jiten_deck_id, 201)
            self.assertEqual(saved[0].parent_jiten_deck_id, 200)

            # For another Jiten deck (100), Anki deck 30 is already linked and hidden from the picker.
            avail_other, cur_other, had_any = ctrl._list_anki_decks(100)
            self.assertTrue(had_any)
            self.assertIsNone(cur_other)
            self.assertEqual([did for did, _ in avail_other], [10, 20])

            # For the same Jiten deck (201), its current link is returned and kept selectable.
            avail_same, cur_same, _ = ctrl._list_anki_decks(201)
            self.assertIsNotNone(cur_same)
            self.assertEqual(cur_same.anki_deck_id, 30)
            self.assertIn(30, [did for did, _ in avail_same])
            self.assertEqual(ctrl._get_linked_jiten_ids(), {200, 201})

            # Download options persist when remembered, without overwriting destination/sync defaults.
            saved_settings: list[Settings] = []
            ctrl.save_settings = lambda s: saved_settings.append(s)
            opts = DownloadOptions(mode="occurrences", occurrence_threshold=5)
            ctrl._save_download_prefs(opts)
            self.assertEqual(len(saved_settings), 1)
            self.assertEqual(saved_settings[0].importer.download_prefs.mode, "occurrences")
            self.assertEqual(saved_settings[0].importer.download_prefs.occurrence_threshold, 5)
            self.assertFalse(saved_settings[0].importer.use_parent_deck)
            self.assertEqual(saved_settings[0].importer.parent_deck, "")
            self.assertTrue(saved_settings[0].importer.add_to_jiten_sync)

            # Unlinking clears it and makes Anki deck 30 available again.
            ok_un, _msg_un = ctrl._unlink_existing_deck(201)
            self.assertTrue(ok_un)
            self.assertEqual(unlinked_calls, [True])
            self.assertEqual(store.load("User 1"), [])
            avail_after, _, _ = ctrl._list_anki_decks(100)
            self.assertEqual([did for did, _ in avail_after], [30, 10, 20])

    def test_episode_study_decks_use_the_parent_title_and_cover(self) -> None:
        from jiten_suite.importer.ui import best_matching_deck_index

        client = JitenClient("http://localhost:5000", "ak_test")
        base = {"deckType": 0, "mediaType": 1, "title": "Episode 1", "name": "Episode 1", "totalWords": 200}
        payload = [
            {**base, "userStudyDeckId": 1, "deckId": 101, "parentDeckId": 100, "coverName": "nocover.jpg",
             "parentTitle": "葬送のフリーレン", "parentRomajiTitle": "Sousou no Frieren",
             "parentEnglishTitle": "Frieren: Beyond Journey's End", "parentCoverName": "https://cdn.jiten.moe/100/cover.jpg"},
            {**base, "userStudyDeckId": 2, "deckId": 201, "parentDeckId": 200, "parentTitle": "日常"},
            {**base, "userStudyDeckId": 3, "deckId": 301},
        ]

        def ids(title_filter: str = "") -> list[int]:
            response = _FakeResponse(json.dumps(payload).encode("utf-8"))
            with patch("jiten_suite.client._OPENER.open", return_value=response):
                page = client.study_decks(title_filter=title_filter)
            self.decks = page.decks
            return [d.study_deck_id for d in page.decks]

        for text in ("frieren", "フリーレン", "Frieren Episode 1", "frieren - episode 1"):
            self.assertEqual(ids(text), [1], text)
        self.assertEqual(ids("episode 1"), [1, 2, 3])
        frieren, nichijou, plain = self.decks
        self.assertEqual(frieren.cover_name, "https://cdn.jiten.moe/100/cover.jpg")
        self.assertEqual(frieren.parent_deck_id, 100)
        self.assertEqual(frieren.title_for("english"), "Episode 1")
        self.assertEqual(frieren.full_title_for("english"), "Frieren: Beyond Journey's End - Episode 1")
        self.assertEqual(nichijou.full_title_for("english"), "日常 - Episode 1")
        self.assertEqual(plain.full_title_for("english"), "Episode 1")

        # Another show's episode isn't suggested as the match.
        decks = [(1, "Core"), (2, "Jiten::日常 - Episode 1"), (3, "Jiten::Frieren: Beyond Journey's End - Episode 1")]
        self.assertEqual(best_matching_deck_index(decks, frieren, frieren, frieren.full_title_for("english")), 2)

    def test_study_decks_client_and_filter(self) -> None:
        client = JitenClient("http://localhost:5000", "ak_test")
        payload = [
            {
                "userStudyDeckId": 10,
                "deckType": 4,  # MediaGroup (Franchise)
                "groupKind": 1,
                "name": "Frieren Franchise",
                "title": "葬送のフリーレン",
                "romajiTitle": "Sousou no Frieren",
                "englishTitle": "Frieren Franchise",
                "groupCoverNames": ["https://cdn.jiten.moe/1/cover.jpg"],
                "totalWords": 1000,
                "matureCount": 400,
                "masteredCount": 100,
                "youngCount": 50,
            },
            {
                "userStudyDeckId": 11,
                "deckType": 3,  # Smart
                "name": "My Smart Deck",
                "totalWords": 500,
                "matureCount": 100,
                "masteredCount": 0,
                "youngCount": 0,
            },
            {
                "userStudyDeckId": 12,
                "deckType": 5,  # KanjiDynamic (filtered out, not downloadable as vocab .apkg)
                "name": "Kanji Study",
                "totalWords": 200,
            },
        ]
        with patch("jiten_suite.client._OPENER.open", return_value=_FakeResponse(json.dumps(payload).encode("utf-8"))):
            page = client.study_decks()
        self.assertEqual(len(page.decks), 2)
        grp, smart = page.decks
        self.assertEqual(grp.study_deck_id, 10)
        self.assertEqual(grp.media_label, "Franchise")
        labels = [MediaDeck.from_study_deck_api({"deckType": 4, "title": "X", **kind}).media_label
                  for kind in ({"groupKind": 2}, {"groupKind": 3}, {}, {"groupKind": None})]
        self.assertEqual(labels, ["Series", "Series", "Media group", "Media group"])
        self.assertTrue(grp.has_example_sentences)
        self.assertAlmostEqual(grp.coverage, 50.0)
        self.assertAlmostEqual(grp.young_coverage, 5.0)
        self.assertEqual(smart.study_deck_id, 11)
        self.assertEqual(smart.media_label, "Smart deck")
        self.assertFalse(smart.has_example_sentences)

        with patch("jiten_suite.client._OPENER.open", return_value=_FakeResponse(json.dumps(payload).encode("utf-8"))):
            filtered = client.study_decks(title_filter="smart")
        self.assertEqual([d.study_deck_id for d in filtered.decks], [11])

        with patch("jiten_suite.client._OPENER.open", return_value=_FakeResponse(b"321")) as mock_open:
            count = client.study_deck_vocabulary_count(10, {"format": 1})
        self.assertIn("/api/srs/study-decks/10/vocabulary-count", mock_open.call_args[0][0].full_url)
        self.assertEqual(count, 321)

        with patch("jiten_suite.client._OPENER.open", return_value=_FakeResponse(b"PK-study-apkg")) as mock_open:
            raw = client.download_study_deck(10, {"format": 1})
        self.assertIn("/api/srs/study-decks/10/download", mock_open.call_args[0][0].full_url)
        self.assertEqual(raw, b"PK-study-apkg")

        # Combined media-list count & download
        with patch("jiten_suite.client._OPENER.open", return_value=_FakeResponse(b"888")) as mock_open:
            ml_count = client.media_list_vocabulary_count("alice", 2, {"format": 1})
        self.assertIn("/api/user/profile/alice/media-list/2/vocabulary-count", mock_open.call_args[0][0].full_url)
        self.assertEqual(ml_count, 888)

        with patch("jiten_suite.client._OPENER.open", return_value=_FakeResponse(b"PK-list-apkg")) as mock_open:
            ml_raw = client.download_media_list("alice", 2, {"format": 1})
        self.assertIn("/api/user/profile/alice/media-list/2/download", mock_open.call_args[0][0].full_url)
        self.assertEqual(ml_raw, b"PK-list-apkg")

        # Frequency list CSV downloads (global, media type, custom list)
        with patch("jiten_suite.client._OPENER.open", return_value=_FakeResponse(b"Word,Form,Rank\n")) as mock_open:
            csv_raw = client.frequency_list_csv(media_type=1)
        self.assertIn("/api/frequency-list/download?downloadType=csv&mediaType=1", mock_open.call_args[0][0].full_url)
        self.assertTrue(csv_raw.startswith(b"Word,Form,Rank"))

        with patch("jiten_suite.client._OPENER.open", return_value=_FakeResponse(b"Word,Form,Rank\n")) as mock_open:
            custom_csv = client.custom_frequency_list_csv(7)
        self.assertIn("/api/frequency-lists/7/download?format=csv", mock_open.call_args[0][0].full_url)
        self.assertTrue(custom_csv.startswith(b"Word,Form,Rank"))

    def test_min_target_coverage_ignores_non_occurrence_targets_and_me_reads_display_name(self):
        self.assertEqual(min_target_coverage_for(MediaDeck(1, 0, "Smart", coverage=85.0, study_deck_id=11), True), 1.0)
        self.assertEqual(min_target_coverage_for(MediaDeck(-2, 0, "Ongoing", coverage=0.0, media_list_status=2), True), 1.0)
        client = JitenClient("http://localhost:5000", "ak_test")
        me_payload = json.dumps({"id": "u1", "userName": "old_login", "displayName": "new_display"}).encode("utf-8")
        with patch("jiten_suite.client._OPENER.open", return_value=_FakeResponse(me_payload)):
            user = client.me()
        self.assertEqual(user.username, "old_login")
        self.assertEqual(user.display_name, "new_display")

    def test_build_preset_payload_clamps_import_order_for_media_updates(self):
        try:
            from jiten_suite.importer.update_ui import build_preset_payload
        except Exception:
            self.skipTest("aqt.qt not installed")
        from jiten_suite.client import ORDER_IMPORT_ORDER
        from jiten_suite.settings import DEFAULT_ORDER, DownloadPreferences

        prefs = DownloadPreferences(order=ORDER_IMPORT_ORDER)
        payload = build_preset_payload("importer_prefs", authenticated=True, prefs=prefs)
        self.assertEqual(payload["order"], DEFAULT_ORDER)

    def test_word_count_and_expected_new_order_tracking_roundtrip_and_query(self):
        from jiten_suite.imported_decks import ImportedDeckLink
        from jiten_suite.importer.importer import query_new_card_note_order
        from jiten_suite.importer.updater import DeckUpdateResult, merge_link_after_update

        link = ImportedDeckLink(
            anki_deck_id=10,
            jiten_deck_id=42,
            anki_deck_name="Frieren",
            jiten_unique_word_count=3200,
            jiten_word_count=14500,
            imported_note_ids=[1, 2, 3],
            expected_new_order=[2, 1, 3],
        )
        restored = ImportedDeckLink.from_dict(link.to_dict())
        self.assertIsNotNone(restored)
        assert restored is not None
        self.assertEqual(restored.jiten_word_count, 14500)
        self.assertEqual(restored.expected_new_order, [2, 1, 3])

        # merge_link_after_update updates jiten_word_count, drops removed IDs, and appends new IDs.
        updated = merge_link_after_update(
            restored,
            DeckUpdateResult(added_note_ids=[4, 5], removed_note_ids=[1]),
            unique_word_count=3210,
            word_count=14600,
            children_deck_count=2,
            imported_at="2026-12-19T20:00:00Z",
        )
        self.assertEqual(updated.jiten_word_count, 14600)
        self.assertEqual(updated.expected_new_order, [2, 3, 4, 5])

        # Unavailable word_count (0 from fallback stub) preserves prior jiten_word_count.
        preserved = merge_link_after_update(
            updated,
            DeckUpdateResult(),
            unique_word_count=3210,
            word_count=0,
            children_deck_count=2,
            imported_at="2026-12-19T20:05:00Z",
        )
        self.assertEqual(preserved.jiten_word_count, 14600)

        # Legacy link without expected_new_order keeps expected_new_order empty on update.
        legacy = ImportedDeckLink(
            anki_deck_id=10,
            jiten_deck_id=42,
            anki_deck_name="Legacy",
            imported_note_ids=[1, 2],
        )
        legacy_updated = merge_link_after_update(
            legacy,
            DeckUpdateResult(added_note_ids=[3]),
            unique_word_count=100,
            word_count=500,
            children_deck_count=0,
            imported_at="2026-12-19T20:00:00Z",
        )
        self.assertEqual(legacy_updated.jiten_word_count, 500)
        self.assertEqual(legacy_updated.expected_new_order, [])

        # Real Anki Collection: query_new_card_note_order follows due order, keeps suspended New cards, skips reviewed.
        import os
        import tempfile

        try:
            from anki.collection import Collection
        except Exception:
            return
        with tempfile.TemporaryDirectory() as tmp:
            col = Collection(os.path.join(tmp, "col.anki2"))
            try:
                model = col.models.by_name("Basic")
                did = int(col.decks.id("OrderTest"))
                nids: list[int] = []
                cids: list[int] = []
                for idx in range(5):
                    n = col.new_note(model)
                    n["Front"], n["Back"] = f"w{idx}", f"b{idx}"
                    col.add_note(n, did)
                    nids.append(int(n.id))
                    cids.append(int(n.cards()[0].id))
                # Reposition nids[2] before nids[0], suspend New nids[3] at due=4, mark nids[4] reviewed (type=2).
                col.db.execute("update cards set due = 1 where id = ?", cids[2])
                col.db.execute("update cards set due = 5 where id = ?", cids[0])
                col.db.execute("update cards set due = 3 where id = ?", cids[1])
                col.db.execute("update cards set due = 4 where id = ?", cids[3])
                col.sched.suspend_cards([cids[3]])
                col.db.execute("update cards set type = 2, queue = 2, reps = 1 where id = ?", cids[4])
                self.assertEqual(
                    query_new_card_note_order(col, did, nids),
                    [nids[2], nids[1], nids[3], nids[0]],
                )

                # Real apply_deck_update + merge_link_after_update:
                # 1) Untouched deck [A=100, B=101, C=102] gets D, listed last by Jiten -> [A, B, C, D].
                from jiten_suite.importer.updater import IncomingNote, apply_deck_update, plan_deck_update

                did2 = int(col.decks.id("OrderUpdate"))
                base_nids: list[int] = []
                for idx, w in enumerate(("猫", "犬", "鳥")):
                    n = col.new_note(model)
                    n["Front"], n["Back"] = w, f"m{idx}"
                    col.add_note(n, did2)
                    base_nids.append(int(n.id))
                    col.db.execute("update cards set due = ? where nid = ?", 100 + idx, int(n.id))
                link2 = ImportedDeckLink(
                    anki_deck_id=did2,
                    jiten_deck_id=77,
                    anki_deck_name="OrderUpdate",
                    imported_note_ids=list(base_nids),
                    expected_new_order=list(base_nids),
                )
                inc_notes = [
                    IncomingNote("Basic", ["Front", "Back"], {"Front": w, "Back": "m"}, [], w, "", text_key=f"txt:{w}\x1f")
                    for w in ("猫", "犬", "鳥", "魚")
                ]
                plan = plan_deck_update(col, link2, inc_notes)
                res = apply_deck_update(col, plan, remove_unstudied=False)
                self.assertEqual(len(res.added_note_ids), 1)
                d_nid = res.added_note_ids[0]
                self.assertIsNotNone(res.actual_new_order)
                merged_untouched = merge_link_after_update(
                    link2, res, unique_word_count=4, word_count=40, children_deck_count=0, imported_at="2026-12-19T20:10:00Z"
                )
                self.assertEqual(merged_untouched.expected_new_order, res.actual_new_order)
                self.assertEqual(merged_untouched.expected_new_order, base_nids + [d_nid])

                # 2) Suspended New card A keeps its place when new card E is added,
                #    while reviewed card C (type=2) is cleanly dropped.
                a_cid = int(col.db.scalar("select id from cards where nid = ?", base_nids[0]))
                c_cid = int(col.db.scalar("select id from cards where nid = ?", base_nids[2]))
                col.sched.suspend_cards([a_cid])
                col.db.execute("update cards set type = 2, queue = 2, reps = 1 where id = ?", c_cid)
                inc_notes_susp = inc_notes + [
                    IncomingNote("Basic", ["Front", "Back"], {"Front": "山", "Back": "m"}, [], "山", "", text_key="txt:山\x1f")
                ]
                plan_susp = plan_deck_update(col, merged_untouched, inc_notes_susp)
                res_susp = apply_deck_update(col, plan_susp, remove_unstudied=False)
                e_nid = res_susp.added_note_ids[0]
                merged_susp = merge_link_after_update(
                    merged_untouched, res_susp, unique_word_count=5, word_count=50, children_deck_count=0, imported_at="2026-12-19T20:12:00Z"
                )
                self.assertEqual(merged_susp.expected_new_order, [base_nids[0], base_nids[1], d_nid, e_nid])
                self.assertNotIn(base_nids[2], merged_susp.expected_new_order)
                col.sched.unsuspend_cards([a_cid])
                self.assertEqual(
                    query_new_card_note_order(col, did2, merged_susp.expected_new_order),
                    merged_susp.expected_new_order,
                )

                # 3) Manually reordered deck [B, A] gets F -> preserves old expected_new_order (does NOT adopt manual order).
                col.db.execute("update cards set due = 1 where nid = ?", base_nids[1])
                col.db.execute("update cards set due = 2 where nid = ?", base_nids[0])
                inc_notes2 = inc_notes_susp + [
                    IncomingNote("Basic", ["Front", "Back"], {"Front": "花", "Back": "m"}, [], "花", "", text_key="txt:花\x1f")
                ]
                plan2 = plan_deck_update(col, merged_susp, inc_notes2)
                res2 = apply_deck_update(col, plan2, remove_unstudied=False)
                merged_manual = merge_link_after_update(
                    merged_susp, res2, unique_word_count=6, word_count=60, children_deck_count=0, imported_at="2026-12-19T20:15:00Z"
                )
                self.assertEqual(merged_manual.expected_new_order, merged_susp.expected_new_order)
            finally:
                col.close()


if __name__ == "__main__":
    unittest.main()
