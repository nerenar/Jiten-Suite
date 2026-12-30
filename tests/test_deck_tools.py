"""Unit tests for Jiten Deck Tools (Suspend Known Cards, Frequency Reorder, Browser Tagging)."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from jiten_suite.anki_helpers import list_selectable_decks
from jiten_suite.client import JitenClient
from jiten_suite.deck_tools.frequency import (
    apply_reposition_plan,
    collect_reposition_candidates,
    parse_frequency_csv,
    plan_reposition,
)
from jiten_suite.deck_tools.suspend import (
    SUSPEND_TAG,
    apply_suspend_plan,
    build_duplicate_new_card_index,
    build_known_state_index,
    classify_known_states,
    collect_new_deck_cards,
    collect_resolved_word_keys,
    connected_jiten_deck_ids,
    count_tagged_suspended,
    extract_strict_duplicate_identity,
    match_known_cards,
    revert_suspend_batch,
    strict_identities_match,
    suspend_duplicate_new_cards_for_review,
    unsuspend_all_tagged,
)
from jiten_suite.settings import DeckSync, DeckToolsSettings, NoteTypeMapping, Settings
from jiten_suite.sync.snapshot import SnapshotStore

try:
    from anki.collection import Collection
except Exception:  # pragma: no cover
    Collection = None

try:
    from jiten_suite.deck_tools.controller import DeckToolsController
except Exception:  # pragma: no cover
    DeckToolsController = None


class DeckToolsSettingsAndClassifyTests(unittest.TestCase):
    def test_settings_roundtrip(self):
        s = Settings(
            api_key="ak_test",
            deck_tools=DeckToolsSettings(
                enabled=False,
                suspend_include_mastered=True,
                suspend_include_mature=False,
                suspend_include_blacklisted=False,
                suspend_include_young=True,
                auto_suspend_duplicates=True,
                auto_suspend_cross_notetype=True,
            ),
        )
        restored = Settings.from_config(s.to_config())
        dt = restored.deck_tools
        self.assertFalse(dt.enabled)
        self.assertTrue(dt.suspend_include_mastered)
        self.assertFalse(dt.suspend_include_mature)
        self.assertFalse(dt.suspend_include_blacklisted)
        self.assertTrue(dt.suspend_include_young)
        self.assertTrue(dt.auto_suspend_duplicates)
        self.assertTrue(dt.auto_suspend_cross_notetype)
        defaults = DeckToolsSettings()
        self.assertFalse(defaults.auto_suspend_duplicates)
        self.assertFalse(defaults.auto_suspend_cross_notetype)

    def test_strict_duplicate_identity_and_homograph_matching(self):
        # Embedded Jiten IDs take precedence and separate homographs cleanly.
        id1, txt1 = extract_strict_duplicate_identity(["Word", "Reading"], ["橋<!-- jiten:100:0 -->", "はし"])
        id2, txt2 = extract_strict_duplicate_identity(["Word", "Reading"], ["橋<!-- jiten:200:0 -->", "はし"])
        id3, txt3 = extract_strict_duplicate_identity(["Word", "Reading"], ["橋<!-- jiten:100:0 -->", "はし"])
        self.assertEqual((id1, txt1), ((100, 0), ("橋", "はし")))
        self.assertFalse(strict_identities_match(id1, txt1, id2, txt2))
        self.assertTrue(strict_identities_match(id1, txt1, id3, txt3))

        # Without IDs, katakana/hiragana reading normalizes cleanly and distinct readings never match.
        n_id1, n_txt1 = extract_strict_duplicate_identity(["Word", "Reading"], ["日本", "ニホン"])
        n_id2, n_txt2 = extract_strict_duplicate_identity(["Word", "Reading"], ["日本", "にほん"])
        n_id3, n_txt3 = extract_strict_duplicate_identity(["Word", "Reading"], ["日本", "にっぽん"])
        self.assertTrue(strict_identities_match(n_id1, n_txt1, n_id2, n_txt2))
        self.assertFalse(strict_identities_match(n_id1, n_txt1, n_id3, n_txt3))

        # Kanji without confirmed kana reading (blank or placeholder like "-") has strict_text=None; kana-only works.
        _, kanji_no_read = extract_strict_duplicate_identity(["Word", "Reading"], ["日本", ""])
        self.assertIsNone(kanji_no_read)
        _, kanji_dash_read = extract_strict_duplicate_identity(["Word", "Reading"], ["日本", "-"])
        self.assertIsNone(kanji_dash_read)
        _, kana_no_read = extract_strict_duplicate_identity(["Word", "Reading"], ["きれい", ""])
        self.assertEqual(kana_no_read, ("きれい", "きれい"))

        # Inline furigana supplies reading even if Reading field is blank.
        mapping = NoteTypeMapping(1, "Custom", "Word", "", 0, "Card 1")
        _, furi_text = extract_strict_duplicate_identity(["Word"], ["食[た]べる"], mapping=mapping)
        self.assertEqual(furi_text, ("食べる", "たべる"))

    def test_classify_known_states_and_index_includes_word_sets_and_redundant(self):
        states = {
            (1, 0): [5],       # Mastered (card or Word Set)
            (2, 0): [5, 6],    # Mastered + Redundant (kana sibling / derivation)
            (3, 0): [4, 2],    # Due + Mature
            (4, 0): [2, 7],    # Mature + Suspended
            (5, 0): [3, 6],    # Blacklisted + Redundant
            (6, 0): [4, 1],    # Due + Young
            (7, 0): [0],       # New
            (8, 0): [4],       # Due without review
            (9, 0): [7],       # Suspended New
        }
        self.assertEqual(classify_known_states([5]), "mastered")
        self.assertEqual(classify_known_states([5, 6]), "mastered")
        self.assertEqual(classify_known_states([4, 2]), "mature")
        self.assertEqual(classify_known_states([2, 7]), "mature")
        self.assertEqual(classify_known_states([3, 6]), "blacklisted")
        self.assertEqual(classify_known_states([4, 1]), "young")
        self.assertEqual(classify_known_states([0]), "")
        self.assertEqual(classify_known_states([4]), "")
        self.assertEqual(classify_known_states([7]), "")

        idx_default = build_known_state_index(
            states,
            include_mastered=True,
            include_mature=True,
            include_blacklisted=True,
            include_young=False,
        )
        self.assertEqual(
            idx_default,
            {
                (1, 0): "mastered",
                (2, 0): "mastered",
                (3, 0): "mature",
                (4, 0): "mature",
                (5, 0): "blacklisted",
            },
        )
        idx_young = build_known_state_index(
            states,
            include_mastered=False,
            include_mature=False,
            include_blacklisted=False,
            include_young=True,
        )
        self.assertEqual(idx_young, {(6, 0): "young"})

    def test_client_lookup_known_states_dedupes_chunks_and_validates(self):
        client = JitenClient("http://localhost:5000", "ak_test")
        requests: list[list[list[int]]] = []

        def fake_request(method, path, *, body=None, **_kwargs):
            self.assertEqual(method, "POST")
            self.assertEqual(path, "/api/reader/lookup-vocabulary")
            words = body["words"]
            requests.append(words)
            return {"result": [[5, 6] if w[0] == 10 else [0] for w in words]}

        with patch.object(client, "_request", side_effect=fake_request):
            res = client.lookup_known_states([(10, 0), (10, 0), (20, 1), (0, 0), (30, 300)])

        self.assertEqual(requests, [[[10, 0], [20, 1]]])
        self.assertEqual(res, {(10, 0): [5, 6], (20, 1): [0]})


@unittest.skipIf(Collection is None, "anki package is not installed")
class SuspendCollectionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.col = Collection(os.path.join(self._tmp.name, "col.anki2"))
        self.addCleanup(self.col.close)
        self.store = SnapshotStore(os.path.join(self._tmp.name, "state.sqlite"))
        self.settings = Settings(api_base="http://localhost:5000", api_key="ak_test", setup_done=True)

        self.did = int(self.col.decks.id("Mining"))
        self.model = self.col.models.by_name("Basic")

    def _add_card(self, front: str, back: str, *, deck_id: int | None = None) -> tuple[int, int]:
        note = self.col.new_note(self.model)
        note["Front"] = front
        note["Back"] = back
        self.col.add_note(note, deck_id or self.did)
        return int(note.cards()[0].id), int(note.id)

    def test_scan_suspend_and_revert_lifecycle(self):
        # 1) New JP card with embedded Jiten ID -> known Mastered -> should suspend
        cid_known, nid_known = self._add_card("猫", "cat <!-- jiten:100:0 -->")
        # 2) New JP card resolved via API -> known Mature -> should suspend
        cid_api, nid_api = self._add_card("犬", "dog")
        # 3) New JP card NOT known on Jiten -> stays New
        cid_unknown, _ = self._add_card("鳥", "bird")
        # 4) Already-reviewed card -> MUST NOT be touched even though known
        cid_reviewed, _ = self._add_card("魚", "fish <!-- jiten:100:0 -->")
        self.col.db.execute("update cards set queue = 2, type = 2 where id = ?", cid_reviewed)
        # 5) Already manually suspended card -> MUST NOT be touched or unsuspended by revert
        cid_manual_susp, _ = self._add_card("馬", "horse <!-- jiten:100:0 -->")
        self.col.sched.suspend_cards([cid_manual_susp])
        # 6) Non-Japanese card -> ignored
        cid_en, _ = self._add_card("hello", "world")

        # Empty built-in Default deck is hidden from list_selectable_decks
        selectable_names = [name for _did, name in list_selectable_decks(self.col)]
        self.assertEqual(selectable_names, ["Mining"])

        scan = collect_new_deck_cards(self.col, self.did, self.settings, self.store)
        self.assertEqual(scan.total_new_cards, 4)
        self.assertEqual(len(scan.candidates), 3)
        self.assertEqual(set(scan.unresolved_by_parse.get(False, [])), {("犬", ""), ("鳥", "")})

        known_index = {(100, 0): "mastered", (200, 0): "mature"}
        newly_resolved = {False: {("犬", ""): (200, 0), ("鳥", ""): (300, 0)}}
        plan = match_known_cards(scan, newly_resolved, known_index)
        self.assertEqual(len(plan.matches), 2)
        self.assertEqual(plan.counts_by_category, {"mastered": 1, "mature": 1})
        self.assertEqual({m.card_id for m in plan.matches}, {cid_known, cid_api})

        # Apply suspend plan with tag
        res = apply_suspend_plan(self.col, self.store, "User 1", plan, add_tag=True)
        self.assertEqual(res.suspended_count, 2)
        self.assertEqual(res.skipped_count, 0)
        self.assertEqual(res.tag_added, SUSPEND_TAG)
        self.assertGreater(res.batch_id, 0)

        # Verify card queues and tags
        self.assertEqual(self.col.get_card(cid_known).queue, -1)
        self.assertEqual(self.col.get_card(cid_api).queue, -1)
        self.assertEqual(self.col.get_card(cid_unknown).queue, 0)
        self.assertEqual(self.col.get_card(cid_reviewed).queue, 2)
        self.assertEqual(self.col.get_card(cid_manual_susp).queue, -1)
        self.assertEqual(self.col.get_card(cid_en).queue, 0)
        self.assertIn(SUSPEND_TAG, self.col.get_note(nid_known).tags)
        self.assertIn(SUSPEND_TAG, self.col.get_note(nid_api).tags)

        # Saved batch appears in SnapshotStore for this profile only
        batches = self.store.list_suspend_batches("User 1")
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0]["card_ids"], sorted([cid_known, cid_api]))
        self.assertEqual(self.store.list_suspend_batches("Other Profile"), [])

        # Revert batch -> restores ONLY our 2 suspended cards, removes tag, leaves manual suspend untouched
        rev = revert_suspend_batch(self.col, self.store, "User 1", res.batch_id)
        self.assertEqual(rev.unsuspended_count, 2)
        self.assertEqual(rev.skipped_count, 0)
        self.assertEqual(self.col.get_card(cid_known).queue, 0)
        self.assertEqual(self.col.get_card(cid_api).queue, 0)
        self.assertEqual(self.col.get_card(cid_manual_susp).queue, -1)
        self.assertNotIn(SUSPEND_TAG, self.col.get_note(nid_known).tags)
        self.assertNotIn(SUSPEND_TAG, self.col.get_note(nid_api).tags)
        self.assertEqual(self.store.list_suspend_batches("User 1"), [])

        # Re-suspend both, manually unsuspend one in Anki (leaving stale tag), then unsuspend_all_tagged!
        res2 = apply_suspend_plan(self.col, self.store, "User 1", plan, add_tag=True)
        self.assertEqual(res2.suspended_count, 2)
        self.col.sched.unsuspend_cards([cid_known])
        # Now 1 suspended card remains, 2 notes carry jiten::suspended (1 stale)
        self.assertEqual(count_tagged_suspended(self.col), (1, 2))
        rev_all = unsuspend_all_tagged(self.col, self.store, "User 1")
        self.assertEqual(rev_all.unsuspended_count, 1)
        self.assertEqual(rev_all.tags_removed, 2)
        self.assertEqual(count_tagged_suspended(self.col), (0, 0))
        self.assertEqual(self.col.get_card(cid_api).queue, 0)
        self.assertEqual(self.col.get_card(cid_manual_susp).queue, -1)
        self.assertEqual(self.store.list_suspend_batches("User 1"), [])

    def test_unsuspend_all_preserves_manually_suspended_sibling_card(self):
        # Create a 2-card note type (Card 1 + Card 2).
        m = self.col.models.new("TwoCard")
        for fname in ("Word", "Reading"):
            self.col.models.add_field(m, self.col.models.new_field(fname))
        t1 = self.col.models.new_template("Recognition")
        t1["qfmt"] = "{{Word}}"
        t1["afmt"] = "{{FrontSide}}<hr>{{Reading}}"
        t2 = self.col.models.new_template("Production")
        t2["qfmt"] = "{{Reading}}"
        t2["afmt"] = "{{FrontSide}}<hr>{{Word}}"
        self.col.models.add_template(m, t1)
        self.col.models.add_template(m, t2)
        self.col.models.add(m)
        m = self.col.models.by_name("TwoCard")

        note = self.col.new_note(m)
        note["Word"] = "猫"
        note["Reading"] = "ねこ"
        self.col.add_note(note, self.did)
        cards = sorted(note.cards(), key=lambda c: c.ord)
        cid_rec, cid_prod = int(cards[0].id), int(cards[1].id)

        # User manually suspends Production (Card 2), while Jiten suspends only Recognition (Card 1).
        self.col.sched.suspend_cards([cid_prod])
        from jiten_suite.deck_tools.suspend import SuspendMatch, SuspendPlan

        plan = SuspendPlan(
            deck_id=self.did,
            deck_name="Japanese",
            total_new_cards=1,
            japanese_new_cards=1,
            unresolved_cards=0,
            matches=[
                SuspendMatch(
                    card_id=cid_rec,
                    note_id=int(note.id),
                    word="猫",
                    reading="ねこ",
                    category="mastered",
                    word_id=1,
                    reading_index=0,
                )
            ],
            counts_by_category={"mastered": 1},
        )
        res = apply_suspend_plan(self.col, self.store, "User 1", plan, add_tag=True)
        self.assertEqual(res.suspended_count, 1)
        self.assertEqual(self.col.get_card(cid_rec).queue, -1)
        self.assertEqual(self.col.get_card(cid_prod).queue, -1)

        # Unsuspend all restores ONLY Recognition (recorded in local batch) and keeps Production suspended.
        rev_all = unsuspend_all_tagged(self.col, self.store, "User 1")
        self.assertEqual(rev_all.unsuspended_count, 1)
        self.assertEqual(self.col.get_card(cid_rec).queue, 0)
        self.assertEqual(self.col.get_card(cid_prod).queue, -1)
        self.assertNotIn(SUSPEND_TAG, self.col.get_note(int(note.id)).tags)

    def test_unsuspend_all_keeps_undo_history_for_hand_untagged_cards(self):
        from jiten_suite.deck_tools.suspend import SuspendMatch, SuspendPlan

        model = self.col.models.by_name("Basic")
        cards: list[tuple[int, int]] = []
        for i in range(3):
            note = self.col.new_note(model)
            note["Front"] = f"語{i}"
            self.col.add_note(note, self.did)
            cards.append((int(note.id), int(note.cards()[0].id)))
        for group in (cards[:2], cards[2:]):
            matches = [
                SuspendMatch(card_id=cid, note_id=nid, word="語", reading="", category="mastered", word_id=1, reading_index=0)
                for nid, cid in group
            ]
            plan = SuspendPlan(
                deck_id=self.did, deck_name="Japanese", total_new_cards=len(group), japanese_new_cards=len(group),
                unresolved_cards=0, matches=matches, counts_by_category={"mastered": len(group)},
            )
            apply_suspend_plan(self.col, self.store, "User 1", plan, add_tag=True)

        # The user removes the tag from one card. Unsuspend all skips it but must still be able to undo it.
        untagged_nid, untagged_cid = cards[0]
        self.col.tags.bulk_remove([untagged_nid], SUSPEND_TAG)
        self.assertEqual(unsuspend_all_tagged(self.col, self.store, "User 1").unsuspended_count, 2)
        self.assertEqual(self.col.get_card(untagged_cid).queue, -1)
        batches = self.store.list_suspend_batches("User 1")
        self.assertEqual([b["card_ids"] for b in batches], [[untagged_cid]])
        revert_suspend_batch(self.col, self.store, "User 1", batches[0]["batch_id"])
        self.assertEqual(self.col.get_card(untagged_cid).queue, 0)
        self.assertEqual(self.store.list_suspend_batches("User 1"), [])

    def test_reposition_new_cards_by_frequency(self):
        csv_bytes = (
            "Word,Form,Rank\n"
            "犬,いぬ,500\n"
            "猫,ねこ,1500\n"
            "食べる,たべる,12000\n"
            "珍しい,めずらしい,25000\n"
        ).encode("utf-8")
        table = parse_frequency_csv(csv_bytes)
        self.assertEqual(table.row_count, 4)
        self.assertEqual(table.lookup("犬", "イヌ"), 500)  # katakana reading normalized
        self.assertEqual(table.lookup("猫"), 1500)

        # Add in reverse frequency order + one unmatched + one reviewed card
        cid_rare, _ = self._add_card("珍しい", "rare")
        cid_unmatched, _ = self._add_card("未知語", "unknown")
        cid_mid, _ = self._add_card("猫", "cat")
        cid_top, _ = self._add_card("犬", "dog")
        cid_rev, _ = self._add_card("食べる", "eat")
        self.col.db.execute("update cards set queue = 2, type = 2, due = 999 where id = ?", cid_rev)

        deck_name, cands = collect_reposition_candidates(self.col, self.did, self.settings)
        self.assertEqual(deck_name, "Mining")
        self.assertEqual(len(cands), 4)

        plan = plan_reposition(self.did, deck_name, "Global", cands, table)
        self.assertEqual(plan.matched_count, 3)
        self.assertEqual(plan.unmatched_count, 1)
        self.assertEqual(
            [item.card_id for item in plan.ordered],
            [cid_top, cid_mid, cid_rare, cid_unmatched],
        )

        res = apply_reposition_plan(self.col, plan)
        self.assertEqual(res.repositioned_count, 4)
        self.assertEqual(self.col.get_card(cid_top).due, 1)
        self.assertEqual(self.col.get_card(cid_mid).due, 2)
        self.assertEqual(self.col.get_card(cid_rare).due, 3)
        self.assertEqual(self.col.get_card(cid_unmatched).due, 4)
        # Reviewed card untouched
        self.assertEqual(self.col.get_card(cid_rev).due, 999)

    def test_katakana_csv_word_matches_hiragana_lookup(self):
        from jiten_suite.deck_tools.frequency import parse_frequency_csv

        table = parse_frequency_csv("Word,Form,Rank\nネコ,ネコ,42\n".encode("utf-8"))
        self.assertEqual(table.lookup("ネコ"), 42)
        self.assertEqual(table.lookup("ねこ"), 42)


@unittest.skipIf(Collection is None or DeckToolsController is None, "anki/aqt not installed")
class DeckToolsControllerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.col = Collection(os.path.join(self._tmp.name, "col.anki2"))
        self.addCleanup(self.col.close)
        self.store = SnapshotStore(os.path.join(self._tmp.name, "state.sqlite"))
        self.settings = Settings(api_base="http://localhost:5000", api_key="ak_test", setup_done=True)
        self.mw = SimpleNamespace(col=self.col, reset=lambda: None)
        self.notices: list[str] = []
        self.ctrl = DeckToolsController(
            mw=self.mw,
            store=self.store,
            get_settings=lambda: self.settings,
            save_settings=lambda s: setattr(self, "settings", s),
            get_profile_name=lambda: "User 1",
            get_profile_gen=lambda: 1,
            anki_closing=lambda: False,
            open_settings=lambda: None,
            notify=lambda msg, _ms: self.notices.append(msg),
            run_background=lambda work, ok, fail: ok(work()),
        )
        self.ctrl.on_profile_open()

    def test_suspend_scan_uses_lookup_known_states_for_word_sets_and_redundant(self):
        did = int(self.col.decks.id("Mining"))
        model = self.col.models.by_name("Basic")
        for front, back in [
            ("猫", "cat <!-- jiten:100:0 -->"),
            ("ねこ", "cat kana <!-- jiten:100:1 -->"),
            ("犬", "dog <!-- jiten:200:0 -->"),
        ]:
            n = self.col.new_note(model)
            n["Front"] = front
            n["Back"] = back
            self.col.add_note(n, did)

        results: list[tuple[bool, object]] = []
        with patch.object(
            JitenClient,
            "lookup_known_states",
            return_value={(100, 0): [5], (100, 1): [5, 6], (200, 0): [0]},
        ) as mock_lookup, patch.object(JitenClient, "cards", side_effect=AssertionError("should not call cards()")):
            self.ctrl._run_scan(
                did,
                True,
                True,   # include_mastered
                True,   # include_mature
                True,   # include_blacklisted
                False,  # include_young
                lambda ok, payload: results.append((ok, payload)),
            )

        self.assertEqual(len(results), 1)
        ok, plan = results[0]
        self.assertTrue(ok)
        mock_lookup.assert_called_once()
        self.assertEqual([(m.word_id, m.reading_index, m.category) for m in plan.matches], [
            (100, 0, "mastered"),
            (100, 1, "mastered"),
        ])

    def test_revert_and_unsuspend_all_preserve_manually_suspended_sibling_card(self):
        did = int(self.col.decks.id("TwoCard"))
        model = self.col.models.by_name("Basic (and reversed card)")
        n = self.col.new_note(model)
        n["Front"] = "猫"
        n["Back"] = "cat <!-- jiten:100:0 -->"
        self.col.add_note(n, did)
        c1, c2 = sorted(n.cards(), key=lambda c: c.ord)

        # Manually suspend Card 2 (production) first.
        self.col.sched.suspend_cards([int(c2.id)])
        scan = collect_new_deck_cards(self.col, did, self.settings, self.store)
        plan = match_known_cards(scan, {}, {(100, 0): "mastered"})
        res = apply_suspend_plan(self.col, self.store, "User 1", plan, add_tag=True)
        self.assertEqual(res.suspended_count, 1)

        # Revert Jiten's batch -> Card 1 unsuspended, jiten::suspended stripped, Card 2 stays manually suspended!
        rev = revert_suspend_batch(self.col, self.store, "User 1", res.batch_id)
        self.assertEqual(rev.unsuspended_count, 1)
        self.assertNotIn(SUSPEND_TAG, self.col.get_note(int(n.id)).tags)
        self.assertEqual(self.col.get_card(int(c1.id)).queue, 0)
        self.assertEqual(self.col.get_card(int(c2.id)).queue, -1)

        # Calling unsuspend_all_tagged afterward MUST leave manually suspended Card 2 suspended.
        all_res = unsuspend_all_tagged(self.col, self.store, "User 1")
        self.assertEqual(all_res.unsuspended_count, 0)
        self.assertEqual(self.col.get_card(int(c2.id)).queue, -1)

    def test_apply_suspend_and_reorder_skip_cards_moved_to_another_deck(self):
        did_a = int(self.col.decks.id("DeckA"))
        did_b = int(self.col.decks.id("DeckB"))
        model = self.col.models.by_name("Basic")
        n = self.col.new_note(model)
        n["Front"] = "猫"
        n["Back"] = "cat <!-- jiten:100:0 -->"
        self.col.add_note(n, did_a)
        cid = int(n.cards()[0].id)

        scan = collect_new_deck_cards(self.col, did_a, self.settings, self.store)
        plan = match_known_cards(scan, {}, {(100, 0): "mastered"})
        _, cands = collect_reposition_candidates(self.col, did_a, self.settings)
        rplan = plan_reposition(did_a, "DeckA", "Global", cands, parse_frequency_csv(b"Word,Form,Rank\n\xe7\x8c\xab,\xe7\x8c\xab,10\n"))

        # Move card to DeckB after previewing.
        self.col.set_deck([cid], did_b)
        sres = apply_suspend_plan(self.col, self.store, "User 1", plan, add_tag=True)
        self.assertEqual(sres.suspended_count, 0)
        self.assertEqual(sres.skipped_count, 1)
        self.assertEqual(self.col.get_card(cid).queue, 0)

        rres = apply_reposition_plan(self.col, rplan)
        self.assertEqual(rres.repositioned_count, 0)
        self.assertEqual(rres.skipped_count, 1)

    def test_unsuspend_all_protects_siblings_without_history_and_tracks_beyond_20_batches(self):
        from jiten_suite.deck_tools.suspend import SuspendMatch, SuspendPlan

        did = int(self.col.decks.id("Japanese"))

        # 1. Missing local history + manually suspended sibling: neither card is blindly unsuspended and tag is kept.
        m = self.col.models.new("TwoCardNoHist")
        for fname in ("Word", "Reading"):
            self.col.models.add_field(m, self.col.models.new_field(fname))
        for tname, q, a in (("Rec", "{{Word}}", "{{Reading}}"), ("Prod", "{{Reading}}", "{{Word}}")):
            t = self.col.models.new_template(tname)
            t["qfmt"], t["afmt"] = q, a
            self.col.models.add_template(m, t)
        self.col.models.add(m)
        m = self.col.models.by_name("TwoCardNoHist")

        note_untracked = self.col.new_note(m)
        note_untracked["Word"] = "猫"
        note_untracked["Reading"] = "ねこ"
        note_untracked.add_tag(SUSPEND_TAG)
        self.col.add_note(note_untracked, did)
        c1, c2 = sorted(note_untracked.cards(), key=lambda c: c.ord)
        self.col.sched.suspend_cards([int(c1.id), int(c2.id)])

        # Preview count and action agree: 0 confirmed cards, 0 safe-to-untag notes, 2 skipped untracked.
        self.assertEqual(count_tagged_suspended(self.col, self.store, "User 1"), (0, 0))
        res_untracked = unsuspend_all_tagged(self.col, self.store, "User 1")
        self.assertEqual(res_untracked.unsuspended_count, 0)
        self.assertEqual(res_untracked.tags_removed, 0)
        self.assertEqual(res_untracked.skipped_count, 2)
        self.assertEqual(self.col.get_card(int(c1.id)).queue, -1)
        self.assertEqual(self.col.get_card(int(c2.id)).queue, -1)
        self.assertIn(SUSPEND_TAG, self.col.get_note(int(note_untracked.id)).tags)

        # 2. 21 separate batches exceed the 20-batch undo cap -> all 21 cards stay tracked and recoverable.
        basic = self.col.models.by_name("Basic")
        batch_cids: list[int] = []
        batch_nids: list[int] = []
        for i in range(21):
            n = self.col.new_note(basic)
            n["Front"] = f"語{i}"
            n["Back"] = f"def{i}"
            self.col.add_note(n, did)
            cid = int(n.cards()[0].id)
            batch_cids.append(cid)
            batch_nids.append(int(n.id))
            plan = SuspendPlan(
                deck_id=did,
                deck_name="Japanese",
                total_new_cards=1,
                japanese_new_cards=1,
                unresolved_cards=0,
                matches=[
                    SuspendMatch(
                        card_id=cid,
                        note_id=int(n.id),
                        word=f"語{i}",
                        reading="",
                        category="mastered",
                        word_id=1000 + i,
                        reading_index=0,
                    )
                ],
                counts_by_category={"mastered": 1},
            )
            apply_suspend_plan(self.col, self.store, "User 1", plan, add_tag=True)
            if i == 19:
                # Simulate pre-upgrade DB: clear suspended_cards right before batch 21 evicts batch 1.
                self.store.clear_tracked_suspended_cards("User 1")

        # Batch list stays capped at 20, while tracked suspended cards keep all 21 (including evicted batch 1).
        self.assertEqual(len(self.store.list_suspend_batches("User 1", limit=50)), 20)
        self.assertEqual(count_tagged_suspended(self.col, self.store, "User 1"), (21, 21))

        # Controller undo restores tracked cards if the user presses Ctrl+Z after Unsuspend all.
        from types import SimpleNamespace
        from jiten_suite.deck_tools.controller import DeckToolsController

        status_refreshes = [0]
        dt_ctrl = DeckToolsController(
            mw=SimpleNamespace(col=self.col, reset=lambda: None),
            store=self.store,
            get_settings=lambda: self.settings,
            save_settings=lambda _s: None,
            get_profile_name=lambda: "User 1",
            get_profile_gen=lambda: 1,
            anki_closing=lambda: False,
            open_settings=lambda: None,
            notify=lambda *_a: None,
            run_background=lambda *_a: None,
            on_status_changed=lambda: status_refreshes.__setitem__(0, status_refreshes[0] + 1),
        )
        rev_all = dt_ctrl._unsuspend_all()
        self.assertEqual(status_refreshes[0], 1)
        self.assertEqual(rev_all.unsuspended_count, 21)
        self.assertEqual(rev_all.tags_removed, 21)
        self.assertEqual(rev_all.skipped_count, 2)  # Untracked sibling note remains untouched!
        for cid in batch_cids:
            self.assertEqual(self.col.get_card(cid).queue, 0)
        for nid in batch_nids:
            self.assertNotIn(SUSPEND_TAG, self.col.get_note(nid).tags)
        self.assertIn(SUSPEND_TAG, self.col.get_note(int(note_untracked.id)).tags)
        # Settings status still explains the 2 untracked tagged cards.
        summary_text, _can_undo, _can_all = dt_ctrl.suspend_status_info()
        self.assertIn("2 tagged cards without local Jiten history", summary_text)

        # Pressing Ctrl+Z in Anki re-suspends the 21 cards AND restores their local Jiten tracking!
        undo_out = self.col.undo()
        dt_ctrl.on_undo(undo_out)
        self.assertEqual(status_refreshes[0], 2)
        self.assertEqual(count_tagged_suspended(self.col, self.store, "User 1"), (21, 21))

        # 3. Suspend -> Ctrl+Z -> manual suspend -> Unsuspend All must NOT unsuspend the manually suspended card.
        n_man = self.col.new_note(basic)
        n_man["Front"] = "犬"
        n_man["Back"] = "dog"
        self.col.add_note(n_man, did)
        cid_man = int(n_man.cards()[0].id)
        plan_man = SuspendPlan(
            deck_id=did,
            deck_name="Japanese",
            total_new_cards=1,
            japanese_new_cards=1,
            unresolved_cards=0,
            matches=[
                SuspendMatch(
                    card_id=cid_man,
                    note_id=int(n_man.id),
                    word="犬",
                    reading="",
                    category="mastered",
                    word_id=2001,
                    reading_index=0,
                )
            ],
            counts_by_category={"mastered": 1},
        )
        dt_ctrl._apply_plan(plan_man, add_tag=True)
        self.assertEqual(self.col.get_card(cid_man).queue, -1)
        # Undo Jiten's suspend (clears tag, batch, and tracked ID), then Redo restores tracking!
        undo_susp = self.col.undo()
        dt_ctrl.on_undo(undo_susp)
        self.assertNotIn(SUSPEND_TAG, self.col.get_note(int(n_man.id)).tags)
        self.assertNotIn(cid_man, self.store.list_tracked_suspended_cards("User 1"))
        redo_susp = self.col.redo()
        dt_ctrl.on_operation_did_execute(redo_susp.changes)
        self.assertEqual(status_refreshes[0], 5)
        self.assertIn(cid_man, self.store.list_tracked_suspended_cards("User 1"))
        # Undo again, then user manually suspends the card -> Unsuspend All must leave it suspended.
        dt_ctrl.on_undo(self.col.undo())
        self.assertNotIn(SUSPEND_TAG, self.col.get_note(int(n_man.id)).tags)
        self.col.sched.suspend_cards([cid_man])
        # Even if cid_man were still tracked in DB without tag, Unsuspend All MUST leave it suspended.
        self.store.add_tracked_suspended_cards("User 1", [cid_man])
        dt_ctrl._unsuspend_all()
        self.assertEqual(self.col.get_card(cid_man).queue, -1)

    def test_suspend_and_card_info_use_linked_field_map_when_sync_is_off(self):
        from types import SimpleNamespace
        from jiten_suite.card_info.controller import CardInfoController

        basic = self.col.models.by_name("Basic")
        mid = int(basic["id"])
        rev_did = int(self.col.decks.id("ReversedCustom"))
        other_did = int(self.col.decks.id("NormalBasic"))

        n_rev = self.col.new_note(basic)
        n_rev["Front"] = "cat"
        n_rev["Back"] = "猫"
        self.col.add_note(n_rev, rev_did)

        n_norm = self.col.new_note(basic)
        n_norm["Front"] = "犬"
        n_norm["Back"] = "dog"
        self.col.add_note(n_norm, other_did)

        no_sync = Settings(sync_enabled=False, decks=[])
        sub_did = int(self.col.decks.id("ReversedCustom::Chapter 1"))
        n_sub = self.col.new_note(basic)
        n_sub["Front"] = "bird"
        n_sub["Back"] = "鳥"
        self.col.add_note(n_sub, sub_did)

        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore

        with tempfile.TemporaryDirectory() as link_tmp:
            imp_store = ImportedDeckStore(link_tmp)
            imp_store.record(
                "User 1",
                ImportedDeckLink(
                    anki_deck_id=rev_did,
                    jiten_deck_id=50,
                    anki_deck_name="ReversedCustom",
                    target_notetype_id=mid,
                    field_map={"Front": "MainDefinition", "Back": "Expression"},
                ),
            )
            deck_maps = imp_store.deck_field_maps("User 1", self.col)

        note_ids = {int(n_rev.id): (202, 0)}

        # Suspend Known extracts 猫 & subdeck 鳥 (not #202/english) for the reversed deck, and 犬 for unrelated Basic.
        scan_rev = collect_new_deck_cards(
            self.col, rev_did, no_sync, self.store, note_word_ids=note_ids, deck_field_maps=deck_maps
        )
        self.assertEqual([(c.word, c.word_id) for c in scan_rev.candidates], [("猫", 202), ("鳥", None)])
        scan_norm = collect_new_deck_cards(
            self.col, other_did, no_sync, self.store, note_word_ids=note_ids, deck_field_maps=deck_maps
        )
        self.assertEqual([c.word for c in scan_norm.candidates], ["犬"])

        # Card Info extracts 猫 (parent) and 鳥 (subdeck) for the reversed deck, and 犬 for unrelated Basic.
        ci = CardInfoController(
            mw=SimpleNamespace(col=self.col),
            store=self.store,
            get_settings=lambda: no_sync,
            get_profile_gen=lambda: 1,
            anki_closing=lambda: False,
            notify=lambda *_a: None,
            run_background=lambda *_a: None,
            get_note_word_ids=lambda: note_ids,
            get_deck_field_maps=lambda: deck_maps,
        )
        emb_rev, word_rev, _r1, _p1, _s1 = ci._extract_from_note(self.col, n_rev, rev_did, no_sync)
        self.assertEqual((emb_rev, word_rev), ((202, 0), "猫"))
        _emb_sub, word_sub, _rs, _ps, _ss = ci._extract_from_note(self.col, n_sub, sub_did, no_sync)
        self.assertEqual(word_sub, "鳥")
        _emb_norm, word_norm, _r2, _p2, _s2 = ci._extract_from_note(self.col, n_norm, other_did, no_sync)
        self.assertEqual(word_norm, "犬")

    def _add_jp_notetype(self, name: str, *, two_templates: bool = False) -> dict:
        mm = self.col.models
        model = mm.new(name)
        mm.add_field(model, mm.new_field("Expression"))
        mm.add_field(model, mm.new_field("Reading"))
        mm.add_field(model, mm.new_field("Meaning"))
        t1 = mm.new_template("Recognition")
        t1["qfmt"] = "{{Expression}}"
        t1["afmt"] = "{{FrontSide}}<hr>{{Reading}} {{Meaning}}"
        mm.add_template(model, t1)
        if two_templates:
            t2 = mm.new_template("Production")
            t2["qfmt"] = "{{Meaning}}"
            t2["afmt"] = "{{FrontSide}}<hr>{{Expression}} {{Reading}}"
            mm.add_template(model, t2)
        mm.add(model)
        return mm.by_name(name)

    def _add_jp_note(self, model: dict, did: int, expr: str, reading: str, meaning: str = "def") -> tuple[int, list[int]]:
        note = self.col.new_note(model)
        note["Expression"] = expr
        note["Reading"] = reading
        note["Meaning"] = meaning
        self.col.add_note(note, did)
        return int(note.id), [int(c.id) for c in note.cards()]

    def test_auto_suspend_duplicates_guardrails_and_matching(self):
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore

        model = self._add_jp_notetype("JitenVocab", two_templates=True)
        d_a = int(self.col.decks.id("Anime A"))
        d_b = int(self.col.decks.id("Anime B"))
        d_study = int(self.col.decks.id("Jiten Study"))
        d_personal = int(self.col.decks.id("Personal Unlinked"))

        # Source card in Anime A (has 2 templates: ord=0 Recognition, ord=1 Production).
        _n_src, src_cids = self._add_jp_note(model, d_a, "猫<!-- jiten:10:0 -->", "ねこ", "cat")
        src_card = self.col.get_card(src_cids[0])
        src_sibling_cid = src_cids[1]

        # Same-deck duplicate in Anime A (must NOT be suspended).
        _, same_deck_cids = self._add_jp_note(model, d_a, "猫<!-- jiten:10:0 -->", "ねこ", "cat2")
        # Valid duplicate in Anime B (ord=0 suspended, ord=1 protected).
        n_dup_b, dup_b_cids = self._add_jp_note(model, d_b, "猫<!-- jiten:10:0 -->", "ねこ", "cat")
        # Valid duplicate in linked Jiten Study Deck with matching ID (ord=0 suspended).
        _, dup_study_cids = self._add_jp_note(model, d_study, "猫<!-- jiten:10:0 -->", "ねこ", "cat")
        # ID-less 猫 in Jiten Study Deck (must NOT be suspended because 10:0 and 999:0 conflict for 猫/ねこ).
        _, idless_ambig_cids = self._add_jp_note(model, d_study, "猫", "ねこ", "cat-idless")
        # Duplicate in unlinked Personal deck (must NOT be suspended).
        _, dup_personal_cids = self._add_jp_note(model, d_personal, "猫<!-- jiten:10:0 -->", "ねこ", "cat")
        # Homograph with different Jiten ID in Anime B (must NOT be suspended).
        _, diff_id_cids = self._add_jp_note(model, d_b, "猫<!-- jiten:999:0 -->", "ねこ", "other")
        # Flagged new card in Anime B (must NOT be suspended).
        _, flagged_cids = self._add_jp_note(model, d_b, "猫<!-- jiten:10:0 -->", "ねこ", "flagged")
        self.col.set_user_flag_for_cards(1, [flagged_cids[0]])
        # Reset-to-new card with revlog history in Anime B (must NOT be suspended).
        _, reset_cids = self._add_jp_note(model, d_b, "猫<!-- jiten:10:0 -->", "ねこ", "reset")
        reset_card = self.col.get_card(reset_cids[0])
        reset_card.start_timer()
        self.col.sched.answerCard(reset_card, 3)
        self.col.sched.forgetCards([reset_cids[0]])
        # Already-learning card in Anime B (must NOT be suspended).
        _, learning_cids = self._add_jp_note(model, d_b, "猫<!-- jiten:10:0 -->", "ねこ", "learning")
        learn_card = self.col.get_card(learning_cids[0])
        learn_card.start_timer()
        self.col.sched.answerCard(learn_card, 3)

        # Kanji with missing reading (must NOT match without IDs).
        _, kanji_src_cids = self._add_jp_note(model, d_a, "橋", "", "bridge")
        _, kanji_dup_cids = self._add_jp_note(model, d_b, "橋", "", "bridge")

        # Kana-only word with blank reading (MUST match).
        _, kana_src_cids = self._add_jp_note(model, d_a, "きれい", "", "pretty")
        _, kana_dup_cids = self._add_jp_note(model, d_b, "きれい", "", "pretty")

        with tempfile.TemporaryDirectory() as link_tmp:
            imp_store = ImportedDeckStore(link_tmp)
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_a, jiten_deck_id=1, anki_deck_name="Anime A"))
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_b, jiten_deck_id=2, anki_deck_name="Anime B"))
            imp_store.record(
                "User 1",
                ImportedDeckLink(anki_deck_id=d_study, jiten_deck_id=0, study_deck_id=77, anki_deck_name="Jiten Study"),
            )
            settings = Settings(
                setup_done=True,
                sync_enabled=False,
                deck_tools=DeckToolsSettings(enabled=True, auto_suspend_duplicates=True),
            )
            connected = connected_jiten_deck_ids(self.col, settings, imp_store, "User 1")
            self.assertEqual(connected, {d_a, d_b, d_study})
            idx = build_duplicate_new_card_index(self.col, connected, settings)

            # Cram filtered deck (resched=False) must NOT suspend duplicates.
            cram_did = int(self.col.decks.new_filtered("Cram"))
            cram_deck = self.col.decks.get(cram_did)
            cram_deck["resched"] = False
            self.col.decks.save(cram_deck)
            cram_card = SimpleNamespace(
                id=src_card.id, nid=src_card.nid, did=cram_did, odid=d_a, ord=0, note=src_card.note
            )
            self.assertEqual(
                suspend_duplicate_new_cards_for_review(
                    self.col, self.store, "User 1", cram_card, settings=settings, index=idx, connected_dids=connected
                ),
                [],
            )

            # Normal review suspends ONLY dup_b_cids[0] and dup_study_cids[0].
            src_card.start_timer()
            self.col.sched.answerCard(src_card, 3)
            suspended = suspend_duplicate_new_cards_for_review(
                self.col, self.store, "User 1", src_card, settings=settings, index=idx, connected_dids=connected
            )
            self.assertEqual(set(suspended), {dup_b_cids[0], dup_study_cids[0]})
            self.assertEqual(self.col.get_card(dup_b_cids[0]).queue, -1)
            self.assertEqual(self.col.get_card(dup_study_cids[0]).queue, -1)
            self.assertIn(SUSPEND_TAG, self.col.get_note(n_dup_b).tags)
            self.assertEqual(self.store.list_suspend_batches("User 1"), [])
            self.assertEqual(self.store.list_tracked_suspended_cards("User 1"), {dup_b_cids[0], dup_study_cids[0]})

            # Protected cards remain untouched.
            for protected_cid in (
                src_sibling_cid,
                same_deck_cids[0],
                dup_b_cids[1],
                dup_personal_cids[0],
                diff_id_cids[0],
                idless_ambig_cids[0],
                flagged_cids[0],
                reset_cids[0],
            ):
                self.assertEqual(self.col.get_card(protected_cid).queue, 0, f"cid {protected_cid} should stay New")
            self.assertNotEqual(self.col.get_card(learning_cids[0]).queue, -1)

            # Kanji without reading skips; kana-only suspends.
            k_src = self.col.get_card(kanji_src_cids[0])
            k_src.start_timer()
            self.col.sched.answerCard(k_src, 3)
            self.assertEqual(
                suspend_duplicate_new_cards_for_review(
                    self.col, self.store, "User 1", k_src, settings=settings, index=idx, connected_dids=connected
                ),
                [],
            )
            self.assertEqual(self.col.get_card(kanji_dup_cids[0]).queue, 0)

            kana_src = self.col.get_card(kana_src_cids[0])
            kana_src.start_timer()
            self.col.sched.answerCard(kana_src, 3)
            self.assertEqual(
                suspend_duplicate_new_cards_for_review(
                    self.col, self.store, "User 1", kana_src, settings=settings, index=idx, connected_dids=connected
                ),
                [kana_dup_cids[0]],
            )

    def test_auto_suspend_cross_notetype_option(self):
        from jiten_suite.deck_tools.suspend import allowed_cross_notetype_ords
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore

        model_a = self._add_jp_notetype("LapisLike", two_templates=False)
        model_b = self._add_jp_notetype("CustomTwoCard", two_templates=True)
        d_a = int(self.col.decks.id("Deck Lapis"))
        d_b = int(self.col.decks.id("Deck Custom"))

        _, src_cids = self._add_jp_note(model_a, d_a, "犬", "いぬ", "dog")
        _, dst_cids = self._add_jp_note(model_b, d_b, "犬", "いぬ", "dog")

        with tempfile.TemporaryDirectory() as link_tmp:
            imp_store = ImportedDeckStore(link_tmp)
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_a, jiten_deck_id=10, anki_deck_name="Deck Lapis"))
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_b, jiten_deck_id=11, anki_deck_name="Deck Custom"))
            settings = Settings(
                setup_done=True,
                sync_enabled=False,
                deck_tools=DeckToolsSettings(enabled=True, auto_suspend_duplicates=True, auto_suspend_cross_notetype=False),
            )
            connected = connected_jiten_deck_ids(self.col, settings, imp_store, "User 1")
            idx = build_duplicate_new_card_index(self.col, connected, settings)
            src_card = self.col.get_card(src_cids[0])
            src_card.start_timer()
            self.col.sched.answerCard(src_card, 3)

            # Cross-notetype OFF: nothing suspended.
            self.assertEqual(
                suspend_duplicate_new_cards_for_review(
                    self.col, self.store, "User 1", src_card,
                    settings=settings, index=idx, connected_dids=connected, cross_notetype=False,
                ),
                [],
            )

            # Cross-notetype ON (no Sync mapping): only ord=0 suspended, ord=1 protected.
            self.assertEqual(
                suspend_duplicate_new_cards_for_review(
                    self.col, self.store, "User 1", src_card,
                    settings=settings, index=idx, connected_dids=connected, cross_notetype=True,
                ),
                [dst_cids[0]],
            )
            self.assertEqual(self.col.get_card(dst_cids[0]).queue, -1)
            self.assertEqual(self.col.get_card(dst_cids[1]).queue, 0)

            # Cross-notetype ON with Sync template_ord=1 configured: ord=1 is matched.
            sync_settings = Settings(
                setup_done=True,
                sync_enabled=True,
                decks=[
                    DeckSync(
                        deck_id=d_b,
                        deck_name="Deck Custom",
                        note_types={
                            int(model_b["id"]): NoteTypeMapping(
                                int(model_b["id"]), "CustomTwoCard", "Expression", "Reading", 1, "Production"
                            )
                        },
                    )
                ],
                deck_tools=DeckToolsSettings(enabled=True, auto_suspend_duplicates=True, auto_suspend_cross_notetype=True),
            )
            cross_ords = allowed_cross_notetype_ords(self.col, sync_settings)
            self.assertEqual(
                suspend_duplicate_new_cards_for_review(
                    self.col, self.store, "User 1", src_card,
                    settings=sync_settings, index=idx, connected_dids=connected,
                    cross_notetype=True, allowed_cross_ords=cross_ords,
                ),
                [dst_cids[1]],
            )

    @unittest.skipIf(DeckToolsController is None, "aqt.qt not installed")
    def test_auto_suspend_review_undo_redo_toast_and_unsuspend_all(self):
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore

        model = self._add_jp_notetype("JitenFlow", two_templates=False)
        d_a = int(self.col.decks.id("Show A"))
        d_b = int(self.col.decks.id("Show B"))

        _, c1_list = self._add_jp_note(model, d_a, "鳥<!-- jiten:55:0 -->", "とり", "bird")
        n2_id, c2_list = self._add_jp_note(model, d_b, "鳥<!-- jiten:55:0 -->", "とり", "bird")
        c1_id, c2_id = c1_list[0], c2_list[0]

        with tempfile.TemporaryDirectory() as link_tmp:
            imp_store = ImportedDeckStore(link_tmp)
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_a, jiten_deck_id=55, anki_deck_name="Show A"))
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_b, jiten_deck_id=56, anki_deck_name="Show B"))

            settings = Settings(
                setup_done=True,
                sync_enabled=False,
                deck_tools=DeckToolsSettings(enabled=True, auto_suspend_duplicates=True),
            )
            toasts: list[str] = []
            status_refreshes = 0
            bg_runs = 0

            def run_with_col(op, ok, _fail):
                nonlocal bg_runs
                bg_runs += 1
                ok(op(self.col))

            def on_status():
                nonlocal status_refreshes
                status_refreshes += 1

            reviewer_stub = object()
            mw = SimpleNamespace(col=self.col, state="review", reviewer=reviewer_stub, reset=lambda: None)
            ctrl = DeckToolsController(
                mw=mw,
                store=self.store,
                get_settings=lambda: settings,
                save_settings=lambda _s: None,
                get_profile_name=lambda: "User 1",
                get_profile_gen=lambda: 1,
                anki_closing=lambda: False,
                open_settings=lambda: None,
                notify=lambda msg, _ms: toasts.append(msg),
                run_background=lambda *_a: None,
                run_with_collection=run_with_col,
                imported_store=imp_store,
                on_status_changed=on_status,
            )

            # Entering review warms the index asynchronously.
            ctrl.on_state_change("review", "deckBrowser")
            self.assertEqual(bg_runs, 1)
            self.assertIsNotNone(ctrl._dup_index)
            self.assertFalse(ctrl._dup_index_dirty)

            # Normal reviewer answer operation does NOT invalidate the warm index.
            ctrl.on_operation_did_execute(SimpleNamespace(card=True, note=False, deck=False, notetype=False), reviewer_stub)
            self.assertFalse(ctrl._dup_index_dirty)

            # Ease 1 (Again) must NOT suspend.
            c1 = self.col.get_card(c1_id)
            self.assertEqual(ctrl.on_reviewer_did_answer_card(c1, 1), [])
            self.assertEqual(self.col.get_card(c2_id).queue, 0)

            # Real Anki answer (Good, ease=3) suspends c2 and merges into Answer Card undo step,
            # without re-reading imported_decks.json from disk once the index is warm.
            c1.start_timer()
            self.col.sched.answerCard(c1, 3)
            c1.load()
            with patch.object(imp_store, "load", side_effect=AssertionError("should not re-read JSON")):
                self.assertEqual(ctrl.on_reviewer_did_answer_card(c1, 3), [c2_id])
            self.assertEqual(self.col.get_card(c2_id).queue, -1)
            self.assertIn(SUSPEND_TAG, self.col.get_note(n2_id).tags)
            self.assertEqual(self.store.list_tracked_suspended_cards("User 1"), {c2_id})
            self.assertEqual(toasts, [])
            self.assertGreaterEqual(status_refreshes, 1)

            # Ctrl+Z (even with localized operation label) undoes BOTH review and auto-suspend.
            undone = self.col.undo()
            localized_out = SimpleNamespace(operation="カードに解答", counter=undone.counter)
            ctrl.on_undo(localized_out)
            self.assertEqual(self.col.get_card(c1_id).queue, 0)
            self.assertEqual(self.col.get_card(c2_id).queue, 0)
            self.assertNotIn(SUSPEND_TAG, self.col.get_note(n2_id).tags)
            self.assertEqual(self.store.list_tracked_suspended_cards("User 1"), set())

            # Ctrl+Shift+Z redoes BOTH review and auto-suspend and restores tracking + session count.
            redone = self.col.redo()
            ctrl.on_operation_did_execute(redone.changes, mw)
            self.assertEqual(self.col.get_card(c2_id).queue, -1)
            self.assertIn(SUSPEND_TAG, self.col.get_note(n2_id).tags)
            self.assertEqual(self.store.list_tracked_suspended_cards("User 1"), {c2_id})

            # Leaving review shows one summary toast and clears the session counter.
            mw.state = "deckBrowser"
            ctrl.on_state_change("deckBrowser", "review")
            self.assertEqual(toasts, ["Jiten: Suspended 1 duplicate new card in other decks."])
            ctrl.on_state_change("overview", "review")
            self.assertEqual(len(toasts), 1)

            # Unsuspend all from Settings restores auto-suspended cards too.
            msg = ctrl.unsuspend_all_from_settings()
            self.assertIn("Restored 1 card", msg)
            self.assertEqual(self.col.get_card(c2_id).queue, 0)
            self.assertEqual(self.store.list_tracked_suspended_cards("User 1"), set())

            # External Browser card mutation marks index dirty.
            ctrl._dup_index = build_duplicate_new_card_index(self.col, {d_a, d_b}, settings)
            ctrl._dup_index_dirty = False
            ctrl.on_operation_did_execute(SimpleNamespace(card=True, note=False, deck=False, notetype=False), object())
            self.assertTrue(ctrl._dup_index_dirty)

    @unittest.skipIf(DeckToolsController is None, "aqt.qt not installed")
    def test_auto_suspend_cram_ambiguous_stale_id_and_manual_suspend_regressions(self):
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore

        model = self._add_jp_notetype("JitenRegress", two_templates=True)
        d_a = int(self.col.decks.id("Deck A"))
        d_b = int(self.col.decks.id("Deck B"))
        d_c = int(self.col.decks.id("Deck C"))

        # 1. Real Anki non-rescheduling cram deck: Good returns card to home deck before did_answer fires.
        _, cram_src_cids = self._add_jp_note(model, d_a, "雨<!-- jiten:300:0 -->", "あめ", "rain")
        _, cram_dup_cids = self._add_jp_note(model, d_b, "雨<!-- jiten:300:0 -->", "あめ", "rain")

        # 2. Ambiguous ID-less いる vs two other decks with conflicting Jiten IDs (100:0 and 200:0).
        _, iru_src_cids = self._add_jp_note(model, d_a, "いる", "", "idless")
        _, iru_b_cids = self._add_jp_note(model, d_b, "いる<!-- jiten:100:0 -->", "いる", "exist")
        _, iru_c_cids = self._add_jp_note(model, d_c, "いる<!-- jiten:200:0 -->", "いる", "need")

        # 2b. Learning source かける (101:0) vs New かける (202:0) + New ID-less かける:
        #     even when source is already Learning (outside New index), 101 vs 202 conflicts -> skip ID-less.
        _, kakeru_src_cids = self._add_jp_note(model, d_a, "かける<!-- jiten:101:0 -->", "かける", "hang")
        _, kakeru_b_cids = self._add_jp_note(model, d_b, "かける<!-- jiten:202:0 -->", "かける", "run")
        _, kakeru_c_cids = self._add_jp_note(model, d_c, "かける", "かける", "idless")
        kakeru_init = self.col.get_card(kakeru_src_cids[0])
        kakeru_init.start_timer()
        self.col.sched.answerCard(kakeru_init, 1)  # put into Learning before index builds

        # 3. Stale Jiten IDs after editing:
        #    (a) stored ID: 猫 (400:0) edited to 犬/いぬ
        #    (b) embedded ID in secondary field (Meaning): 猫 (400:0) edited to 犬/いぬ
        #    (c) reading edited: 開く/あく (401:0) edited to 開く/ひらく (both embedded and stored)
        _, neko_src_cids = self._add_jp_note(model, d_a, "猫<!-- jiten:400:0 -->", "ねこ", "cat")
        edited_stored_nid, edited_stored_cids = self._add_jp_note(model, d_b, "犬", "いぬ", "dog")
        _, edited_emb_cids = self._add_jp_note(model, d_b, "犬", "いぬ", "cat<!-- jiten:400:0 -->")

        _, aku_src_cids = self._add_jp_note(model, d_a, "開く<!-- jiten:401:0 -->", "あく", "open")
        _, hiraku_emb_cids = self._add_jp_note(model, d_b, "開く", "ひらく", "open<!-- jiten:401:0 -->")
        hiraku_stored_nid, hiraku_stored_cids = self._add_jp_note(model, d_b, "開く", "ひらく", "open")

        # 4. 2-template note where Card 1 already has jiten::suspended tag, Card 2 is auto-suspended,
        # undone with Ctrl+Z, then manually suspended -> must NOT be claimed as a redo.
        _, flow_src_cids = self._add_jp_note(model, d_a, "花<!-- jiten:500:0 -->", "はな", "flower")
        flow_dst_nid, flow_dst_cids = self._add_jp_note(model, d_b, "花<!-- jiten:500:0 -->", "はな", "flower")
        dst_note = self.col.get_note(flow_dst_nid)
        dst_note.add_tag(SUSPEND_TAG)
        self.col.update_note(dst_note)

        with tempfile.TemporaryDirectory() as link_tmp:
            imp_store = ImportedDeckStore(link_tmp)
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_a, jiten_deck_id=1, anki_deck_name="Deck A"))
            imp_store.record(
                "User 1",
                ImportedDeckLink(
                    anki_deck_id=d_b,
                    jiten_deck_id=2,
                    anki_deck_name="Deck B",
                    imported_note_word_ids={edited_stored_nid: (400, 0), hiraku_stored_nid: (401, 0)},
                ),
            )
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_c, jiten_deck_id=3, anki_deck_name="Deck C"))

            settings = Settings(
                setup_done=True,
                sync_enabled=False,
                deck_tools=DeckToolsSettings(enabled=True, auto_suspend_duplicates=True),
            )
            mw = SimpleNamespace(col=self.col, state="review", reviewer=object(), reset=lambda: None, isEnabled=lambda: True)
            ctrl = DeckToolsController(
                mw=mw,
                store=self.store,
                get_settings=lambda: settings,
                save_settings=lambda _s: None,
                get_profile_name=lambda: "User 1",
                get_profile_gen=lambda: 1,
                anki_closing=lambda: False,
                open_settings=lambda: None,
                notify=lambda *_a: None,
                run_background=lambda *_a: None,
                imported_store=imp_store,
            )

            # Test 1: Real Anki cram deck (resched=False) via addon hooks: Easy moves card back (odid -> 0).
            # Newer Anki does the same for Good, but 23.10 keeps those cards in the cram deck.
            from jiten_suite import addon as addon_module

            cram_did = int(self.col.decks.new_filtered("Cram Real"))
            fdeck = self.col.decks.get(cram_did)
            fdeck["resched"] = False
            fdeck["terms"] = [[f"cid:{cram_src_cids[0]}", 10, 0]]
            self.col.decks.save(fdeck)
            self.col.sched.rebuild_filtered_deck(cram_did)
            cram_card = self.col.get_card(cram_src_cids[0])
            self.assertEqual(cram_card.did, cram_did)
            self.assertEqual(cram_card.odid, d_a)

            with (
                patch.object(addon_module, "_mw", mw),
                patch.object(addon_module, "_deck_tools", ctrl),
                patch.object(addon_module, "_auto_suspend_active", True),
                patch.object(addon_module, "_uninstalling", False),
                patch.object(addon_module, "load_settings", return_value=settings),
            ):
                addon_module._cram_answer_cids.clear()
                self.assertEqual(addon_module._on_reviewer_will_answer_card((True, 4), None, cram_card), (True, 4))
                cram_card.start_timer()
                self.col.sched.answerCard(cram_card, 4)
                cram_card.load()
                self.assertEqual(cram_card.odid, 0)  # Anki returned card to home deck before did_answer!
                addon_module._on_reviewer_did_answer_card(None, cram_card, 4)
            self.assertEqual(self.col.get_card(cram_dup_cids[0]).queue, 0)

            # Test 2: Ambiguous ID-less いる suspends neither 100:0 nor 200:0.
            iru_src = self.col.get_card(iru_src_cids[0])
            iru_src.start_timer()
            self.col.sched.answerCard(iru_src, 3)
            iru_src.load()
            self.assertEqual(ctrl.on_reviewer_did_answer_card(iru_src, 3), [])
            self.assertEqual(self.col.get_card(iru_b_cids[0]).queue, 0)
            self.assertEqual(self.col.get_card(iru_c_cids[0]).queue, 0)

            # Test 2b: Learning source (101:0) vs New (202:0) + New ID-less -> does NOT suspend ID-less.
            kakeru_src = self.col.get_card(kakeru_src_cids[0])
            kakeru_src.start_timer()
            self.col.sched.answerCard(kakeru_src, 3)
            kakeru_src.load()
            self.assertEqual(ctrl.on_reviewer_did_answer_card(kakeru_src, 3), [])
            self.assertEqual(self.col.get_card(kakeru_b_cids[0]).queue, 0)
            self.assertEqual(self.col.get_card(kakeru_c_cids[0]).queue, 0)

            # Test 3: Edited word or reading rejects stale Jiten IDs (both stored and embedded).
            neko_src = self.col.get_card(neko_src_cids[0])
            neko_src.start_timer()
            self.col.sched.answerCard(neko_src, 3)
            neko_src.load()
            self.assertEqual(ctrl.on_reviewer_did_answer_card(neko_src, 3), [])
            self.assertEqual(self.col.get_card(edited_stored_cids[0]).queue, 0)
            self.assertEqual(self.col.get_card(edited_emb_cids[0]).queue, 0)

            aku_src = self.col.get_card(aku_src_cids[0])
            aku_src.start_timer()
            self.col.sched.answerCard(aku_src, 3)
            aku_src.load()
            self.assertEqual(ctrl.on_reviewer_did_answer_card(aku_src, 3), [])
            self.assertEqual(self.col.get_card(hiraku_emb_cids[0]).queue, 0)
            self.assertEqual(self.col.get_card(hiraku_stored_cids[0]).queue, 0)

            # Test 4: Auto-suspend Card 1 (ord=0), Ctrl+Z undo, then manually suspend it -> NOT claimed as redo.
            flow_src = self.col.get_card(flow_src_cids[0])
            flow_src.start_timer()
            self.col.sched.answerCard(flow_src, 3)
            flow_src.load()
            self.assertEqual(ctrl.on_reviewer_did_answer_card(flow_src, 3), [flow_dst_cids[0]])
            self.assertEqual(self.store.list_tracked_suspended_cards("User 1"), {flow_dst_cids[0]})

            undone = self.col.undo()
            ctrl.on_undo(undone)
            self.assertEqual(self.store.list_tracked_suspended_cards("User 1"), set())

            # Manually suspend the same card (whose note already had jiten::suspended).
            ch = self.col.sched.suspend_cards([flow_dst_cids[0]])
            ctrl.on_operation_did_execute(ch.changes, object())
            self.assertEqual(self.store.list_tracked_suspended_cards("User 1"), set())
            ctrl.unsuspend_all_from_settings()
            self.assertEqual(self.col.get_card(flow_dst_cids[0]).queue, -1)

    @unittest.skipIf(DeckToolsController is None, "aqt.qt not installed")
    def test_auto_suspend_post_sync_catchup_guards_undo_redo_and_closing(self):
        from jiten_suite.deck_tools.suspend import AUTO_SUSPEND_SYNC_UNDO_LABEL
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore

        model = self._add_jp_notetype("JitenSyncDup", two_templates=False)
        d_a = int(self.col.decks.id("Sync Show A"))
        d_b = int(self.col.decks.id("Sync Show B"))
        d_p = int(self.col.decks.id("Sync Personal"))

        # Historical review done BEFORE enabling the feature (must NEVER be caught retroactively).
        _, old_a = self._add_jp_note(model, d_a, "本<!-- jiten:1:0 -->", "ほん", "book")
        _, old_b = self._add_jp_note(model, d_b, "本<!-- jiten:1:0 -->", "ほん", "book")
        c_old = self.col.get_card(old_a[0])
        c_old.start_timer()
        self.col.sched.answerCard(c_old, 3)

        # Cards for synced mobile reviews & desktop-before-sync review.
        _, neko_a = self._add_jp_note(model, d_a, "猫<!-- jiten:10:0 -->", "ねこ", "cat")
        n_neko_b, neko_b = self._add_jp_note(model, d_b, "猫<!-- jiten:10:0 -->", "ねこ", "cat")
        _, neko_p = self._add_jp_note(model, d_p, "猫<!-- jiten:10:0 -->", "ねこ", "cat")

        _, inu_a = self._add_jp_note(model, d_a, "犬<!-- jiten:11:0 -->", "いぬ", "dog")
        _, inu_b = self._add_jp_note(model, d_b, "犬<!-- jiten:11:0 -->", "いぬ", "dog")

        _, tori_a = self._add_jp_note(model, d_a, "鳥<!-- jiten:12:0 -->", "とり", "bird")
        _, tori_b = self._add_jp_note(model, d_b, "鳥<!-- jiten:12:0 -->", "とり", "bird")

        _, sakana_a = self._add_jp_note(model, d_a, "魚<!-- jiten:13:0 -->", "さかな", "fish")
        _, sakana_b = self._add_jp_note(model, d_b, "魚<!-- jiten:13:0 -->", "さかな", "fish")

        _, hana_a = self._add_jp_note(model, d_a, "花<!-- jiten:14:0 -->", "はな", "flower")
        _, hana_b = self._add_jp_note(model, d_b, "花<!-- jiten:14:0 -->", "はな", "flower")

        with tempfile.TemporaryDirectory() as link_tmp:
            imp_store = ImportedDeckStore(link_tmp)
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_a, jiten_deck_id=1, anki_deck_name="Sync Show A"))
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_b, jiten_deck_id=2, anki_deck_name="Sync Show B"))

            prev_settings = Settings(
                setup_done=True,
                sync_enabled=False,
                deck_tools=DeckToolsSettings(enabled=True, auto_suspend_duplicates=False),
            )
            settings = Settings(
                setup_done=True,
                sync_enabled=False,
                deck_tools=DeckToolsSettings(enabled=True, auto_suspend_duplicates=True),
            )
            sync_toasts: list[str] = []
            resets = 0
            closing = [False]

            def do_reset():
                nonlocal resets
                resets += 1

            mw = SimpleNamespace(col=self.col, state="deckBrowser", reviewer=object(), reset=do_reset)
            ctrl = DeckToolsController(
                mw=mw,
                store=self.store,
                get_settings=lambda: settings,
                save_settings=lambda _s: None,
                get_profile_name=lambda: "User 1",
                get_profile_gen=lambda: 1,
                anki_closing=lambda: closing[0],
                open_settings=lambda: None,
                notify=lambda *_a: None,
                notify_after_sync=lambda msg, _ms: sync_toasts.append(msg),
                run_background=lambda *_a: None,
                imported_store=imp_store,
            )

            # Enabling the feature sets cursor >= existing revlog, ignoring historical 本.
            ctrl.on_settings_saved(prev_settings, settings)
            enabled_at = self.store.get_meta("dup_cursor:User 1")["enabled_at_ms"]

            # Desktop review of 花 at enabled_at + 5000ms (user chose to leave 花 in Show B unsuspended).
            self.col.db.execute("update cards set reps = 1, queue = 1, type = 1 where id = ?", hana_a[0])
            self.col.db.execute(
                "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                " values (?, ?, -1, 3, -600, 0, 0, 1000, 0)",
                enabled_at + 5000,
                hana_a[0],
            )

            # Closing sync must be skipped completely.
            closing[0] = True
            ctrl.on_profile_close()
            ctrl.on_anki_sync_will_start()
            self.assertEqual(ctrl.on_anki_sync_finished(), [])
            closing[0] = False

            # Real AnkiWeb sync starts (captures pre_ids including desktop 花 at +5000ms).
            ctrl.on_anki_sync_will_start()

            # Simulate mobile reviews downloaded during sync (even with an earlier timestamp +2000ms < +5000ms!):
            # 1) 猫: Good -> SHOULD suspend Show B's 猫 (and protect Personal's 猫).
            self.col.db.execute("update cards set reps = 1, queue = 1, type = 1 where id = ?", neko_a[0])
            self.col.db.execute(
                "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                " values (?, ?, -1, 3, -600, 0, 0, 1000, 0)",
                enabled_at + 2000,
                neko_a[0],
            )
            # 2) 犬: Again only (ease=1) -> must NOT suspend.
            self.col.db.execute("update cards set reps = 1, queue = 1, type = 1 where id = ?", inu_a[0])
            self.col.db.execute(
                "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                " values (?, ?, -1, 1, -60, 0, 0, 1000, 0)",
                enabled_at + 2100,
                inu_a[0],
            )
            # 3) 鳥: non-rescheduling cram (type=3, factor=0, ease=3) -> must NOT suspend.
            self.col.db.execute("update cards set reps = 1, queue = 1, type = 1 where id = ?", tori_a[0])
            self.col.db.execute(
                "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                " values (?, ?, -1, 3, 0, 0, 0, 1000, 3)",
                enabled_at + 2200,
                tori_a[0],
            )
            # 4) 魚: Good on mobile, then reset/forgot to New (reps=0) before sync -> must NOT suspend.
            self.col.db.execute(
                "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                " values (?, ?, -1, 3, -600, 0, 0, 1000, 0)",
                enabled_at + 2300,
                sakana_a[0],
            )
            # 5) Deleted card ID in revlog -> must be skipped safely without error.
            self.col.db.execute(
                "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                " values (?, ?, -1, 3, -600, 0, 0, 1000, 0)",
                enabled_at + 2400,
                999999999999,
            )

            suspended = ctrl.on_anki_sync_finished()
            self.assertEqual(suspended, [neko_b[0]])
            self.assertEqual(self.col.get_card(neko_b[0]).queue, -1)
            self.assertIn(SUSPEND_TAG, self.col.get_note(n_neko_b).tags)
            self.assertEqual(self.store.list_tracked_suspended_cards("User 1"), {neko_b[0]})
            self.assertEqual(self.store.list_suspend_batches("User 1"), [])
            self.assertEqual(resets, 1)
            self.assertEqual(
                sync_toasts,
                ["Jiten: Suspended 1 duplicate new card in other decks after sync."],
            )

            # Protected cards remain untouched.
            for cid in (old_b[0], neko_p[0], inu_b[0], tori_b[0], sakana_b[0], hana_b[0]):
                self.assertEqual(self.col.get_card(cid).queue, 0, f"cid {cid} should stay New")

            # Ctrl+Z undoes the post-sync batch and clears tracking.
            undone = self.col.undo()
            self.assertEqual(undone.operation, AUTO_SUSPEND_SYNC_UNDO_LABEL)
            ctrl.on_undo(undone)
            self.assertEqual(self.col.get_card(neko_b[0]).queue, 0)
            self.assertNotIn(SUSPEND_TAG, self.col.get_note(n_neko_b).tags)
            self.assertEqual(self.store.list_tracked_suspended_cards("User 1"), set())

            # A subsequent sync does NOT re-suspend the card the user just undid!
            ctrl.on_anki_sync_will_start()
            self.assertEqual(ctrl.on_anki_sync_finished(), [])
            self.assertEqual(self.col.get_card(neko_b[0]).queue, 0)

            # Ctrl+Shift+Z redoes the post-sync batch and restores tracking.
            redone = self.col.redo()
            ctrl.on_operation_did_execute(redone.changes, mw)
            self.assertEqual(self.col.get_card(neko_b[0]).queue, -1)
            self.assertEqual(self.store.list_tracked_suspended_cards("User 1"), {neko_b[0]})

    @unittest.skipIf(DeckToolsController is None, "aqt.qt not installed")
    def test_auto_suspend_post_sync_closing_reset_and_batch_ambiguity(self):
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore

        model = self._add_jp_notetype("JitenSyncEdge", two_templates=False)
        d_a = int(self.col.decks.id("Edge A"))
        d_b = int(self.col.decks.id("Edge B"))
        d_c = int(self.col.decks.id("Edge C"))

        # 1. Card reviewed on phone and downloaded during Desktop closing sync -> deferred until reopen.
        _, close_a = self._add_jp_note(model, d_a, "山<!-- jiten:601:0 -->", "やま", "mountain")
        _, close_b = self._add_jp_note(model, d_b, "山<!-- jiten:601:0 -->", "やま", "mountain")

        # 2. Card reviewed on phone, then reset to New while keeping reps > 0 (type == 0, reps == 3).
        _, reset_a = self._add_jp_note(model, d_a, "川<!-- jiten:602:0 -->", "かわ", "river")
        _, reset_b = self._add_jp_note(model, d_b, "川<!-- jiten:602:0 -->", "かわ", "river")

        # 3. Batch sync brings in TWO incoming reviews of いる with conflicting IDs (701:0 & 702:0)
        #    while Deck C has an ID-less New いる -> must NOT suspend Deck C's ID-less いる.
        _, iru_a = self._add_jp_note(model, d_a, "いる<!-- jiten:701:0 -->", "いる", "exist")
        _, iru_b = self._add_jp_note(model, d_b, "いる<!-- jiten:702:0 -->", "いる", "need")
        _, iru_c = self._add_jp_note(model, d_c, "いる", "いる", "idless")

        with tempfile.TemporaryDirectory() as link_tmp:
            imp_store = ImportedDeckStore(link_tmp)
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_a, jiten_deck_id=61, anki_deck_name="Edge A"))
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_b, jiten_deck_id=62, anki_deck_name="Edge B"))
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_c, jiten_deck_id=63, anki_deck_name="Edge C"))

            settings = Settings(
                setup_done=True,
                sync_enabled=False,
                deck_tools=DeckToolsSettings(enabled=True, auto_suspend_duplicates=True),
            )
            closing = [False]
            scheduled: list = []
            sync_toasts: list[str] = []
            mw = SimpleNamespace(col=self.col, state="deckBrowser", reviewer=object(), reset=lambda: None)
            ctrl = DeckToolsController(
                mw=mw,
                store=self.store,
                get_settings=lambda: settings,
                save_settings=lambda _s: None,
                get_profile_name=lambda: "User 1",
                get_profile_gen=lambda: 1,
                anki_closing=lambda: closing[0],
                open_settings=lambda: None,
                notify=lambda *_a: None,
                notify_after_sync=lambda msg, _ms: sync_toasts.append(msg),
                schedule=lambda _ms, fn: scheduled.append(fn),
                run_background=lambda *_a: None,
                imported_store=imp_store,
            )

            ctrl.on_profile_open()
            enabled_at = self.store.get_meta("dup_cursor:User 1")["enabled_at_ms"]

            # Closing sync: profile_will_close captures pre_ids, closing sync downloads 山, NO mutation during close.
            ctrl.on_profile_close()
            closing[0] = True
            ctrl.on_anki_sync_will_start()
            self.col.db.execute("update cards set reps = 1, queue = 1, type = 1 where id = ?", close_a[0])
            self.col.db.execute(
                "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                " values (?, ?, -1, 3, -600, 0, 0, 1000, 0)",
                enabled_at + 1000,
                close_a[0],
            )
            self.assertEqual(ctrl.on_anki_sync_finished(), [])
            self.assertEqual(self.col.get_card(close_b[0]).queue, 0)
            self.assertEqual(self.store.get_meta("dup_cursor:User 1").get("pending_cids"), [close_a[0]])

            # Next session opens -> scheduled catch-up suspends 山 in Edge B cleanly.
            closing[0] = False
            ctrl.on_profile_open()
            self.assertEqual(len(scheduled), 1)
            scheduled.pop()()
            self.assertEqual(self.col.get_card(close_b[0]).queue, -1)
            self.assertNotIn("pending_cids", self.store.get_meta("dup_cursor:User 1"))
            self.assertEqual(
                sync_toasts[-1],
                "Jiten: Suspended 1 duplicate new card in other decks after sync.",
            )

            # Normal sync: test reset card keeping reps=3 (type=0) AND conflicting batch homographs (701 vs 702).
            ctrl.on_anki_sync_will_start()
            # Reset card: type=0, queue=0, reps=3
            self.col.db.execute("update cards set reps = 3, queue = 0, type = 0 where id = ?", reset_a[0])
            self.col.db.execute(
                "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                " values (?, ?, -1, 3, -600, 0, 0, 1000, 0)",
                enabled_at + 2000,
                reset_a[0],
            )
            # Two conflicting いる reviews arriving together (both Learning, outside New index)
            for idx_i, cid in enumerate((iru_a[0], iru_b[0])):
                self.col.db.execute("update cards set reps = 1, queue = 1, type = 1 where id = ?", cid)
                self.col.db.execute(
                    "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                    " values (?, ?, -1, 3, -600, 0, 0, 1000, 0)",
                    enabled_at + 2100 + idx_i,
                    cid,
                )
            self.assertEqual(ctrl.on_anki_sync_finished(), [])
            self.assertEqual(self.col.get_card(reset_b[0]).queue, 0)
            self.assertEqual(self.col.get_card(iru_c[0]).queue, 0)

    @unittest.skipIf(DeckToolsController is None, "aqt.qt not installed")
    def test_auto_suspend_skips_card_manually_unsuspended_in_browser(self):
        from jiten_suite.deck_tools.suspend import unsuspend_all_tagged
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore
        from jiten_suite.settings import DeckToolsSettings, Settings

        model = self._add_jp_notetype("JitenManualUnsuspend", two_templates=False)
        did_a = int(self.col.decks.id("Manual A"))
        did_b = int(self.col.decks.id("Manual B"))
        _, a_cids = self._add_jp_note(model, did_a, "はし", "はし", "bridge")
        _, b_cids = self._add_jp_note(model, did_b, "はし", "はし", "chopsticks")
        a_cid, b_cid = a_cids[0], b_cids[0]

        with tempfile.TemporaryDirectory() as tmp:
            imp_store = ImportedDeckStore(tmp)
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=did_a, jiten_deck_id=301, anki_deck_name="Manual A"))
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=did_b, jiten_deck_id=302, anki_deck_name="Manual B"))
            settings = Settings(
                setup_done=True,
                deck_tools=DeckToolsSettings(enabled=True, auto_suspend_duplicates=True),
            )
            mw = SimpleNamespace(col=self.col, state="review", reviewer=object())
            ctrl = DeckToolsController(
                mw=mw,
                store=self.store,
                get_settings=lambda: settings,
                save_settings=lambda _s: None,
                get_profile_name=lambda: "User 1",
                get_profile_gen=lambda: 1,
                anki_closing=lambda: False,
                open_settings=lambda: None,
                notify=lambda _m, _p=0: None,
                run_background=lambda fn, ok, fail: ok(fn()),
                imported_store=imp_store,
            )

            # 1) First review auto-suspends Deck B's はし.
            self.col.decks.select(did_a)
            card_a = self.col.get_card(a_cid)
            card_a.start_timer()
            self.col.sched.answerCard(card_a, 3)
            self.assertEqual(ctrl.on_reviewer_did_answer_card(self.col.get_card(a_cid), 3), [b_cid])
            self.assertEqual(self.col.get_card(b_cid).queue, -1)

            # 2) User manually unsuspends Deck B's はし in Browser -> subsequent review MUST NOT re-suspend it.
            self.col.sched.unsuspend_cards([b_cid])
            ctrl.invalidate_duplicate_index()
            self.assertEqual(self.col.get_card(b_cid).queue, 0)
            self.assertEqual(ctrl.on_reviewer_did_answer_card(self.col.get_card(a_cid), 3), [])
            self.assertEqual(self.col.get_card(b_cid).queue, 0)

            # 3) Clicking Unsuspend all clears tracked history, so auto-suspend can act normally again.
            unsuspend_all_tagged(self.col, self.store, "User 1")
            ctrl.invalidate_duplicate_index()
            self.assertEqual(ctrl.on_reviewer_did_answer_card(self.col.get_card(a_cid), 3), [b_cid])
            self.assertEqual(self.col.get_card(b_cid).queue, -1)

    @unittest.skipIf(DeckToolsController is None, "aqt.qt not installed")
    def test_duplicate_index_inputs_loads_links_once(self):
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore
        from jiten_suite.settings import DeckToolsSettings, Settings

        did_a = int(self.col.decks.id("Once A"))
        with tempfile.TemporaryDirectory() as tmp:
            imp_store = ImportedDeckStore(tmp)
            imp_store.record(
                "User 1",
                ImportedDeckLink(
                    anki_deck_id=did_a,
                    jiten_deck_id=801,
                    anki_deck_name="Once A",
                    imported_note_word_ids={123: (99, 0)},
                    target_notetype_id=55,
                    field_map={"Front": "Expression"},
                ),
            )
            cold_store = ImportedDeckStore(tmp)
            settings = Settings(
                setup_done=True,
                deck_tools=DeckToolsSettings(enabled=True, auto_suspend_duplicates=True),
            )
            mw = SimpleNamespace(col=self.col, state="deckBrowser", reset=lambda: None)
            ctrl = DeckToolsController(
                mw=mw,
                store=self.store,
                get_settings=lambda: settings,
                save_settings=lambda _s: None,
                get_profile_name=lambda: "User 1",
                get_profile_gen=lambda: 1,
                anki_closing=lambda: False,
                open_settings=lambda: None,
                notify=lambda _m, _p=0: None,
                run_background=lambda *_a: None,
                imported_store=cold_store,
            )
            live_calls = 0
            real_live = cold_store.live_links

            def counting_live(*args, **kwargs):
                nonlocal live_calls
                live_calls += 1
                return real_live(*args, **kwargs)

            with patch.object(cold_store, "live_links", side_effect=counting_live):
                dids, note_ids, field_maps = ctrl._load_duplicate_index_inputs(self.col, settings, "User 1")
            self.assertEqual(live_calls, 1)
            self.assertIn(did_a, dids)
            self.assertEqual(note_ids, {123: (99, 0)})
            self.assertEqual(field_maps, {(did_a, 55): {"Front": "Expression"}})

    @unittest.skipIf(DeckToolsController is None, "aqt.qt not installed")
    def test_auto_suspend_post_sync_async_background_index_pre_filter_and_retry(self):
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore
        from jiten_suite.settings import DeckToolsSettings, Settings

        model = self._add_jp_notetype("JitenAsyncSync", two_templates=False)
        d_a = int(self.col.decks.id("Async A"))
        d_b = int(self.col.decks.id("Async B"))
        d_unrelated = int(self.col.decks.id("Async Unrelated"))

        _, neko_a = self._add_jp_note(model, d_a, "猫<!-- jiten:901:0 -->", "ねこ", "cat")
        _, neko_b = self._add_jp_note(model, d_b, "猫<!-- jiten:901:0 -->", "ねこ", "cat")
        _, inu_a = self._add_jp_note(model, d_a, "犬<!-- jiten:902:0 -->", "いぬ", "dog")
        _, inu_b = self._add_jp_note(model, d_b, "犬<!-- jiten:902:0 -->", "いぬ", "dog")
        _, un_c = self._add_jp_note(model, d_unrelated, "魚<!-- jiten:903:0 -->", "さかな", "fish")

        with tempfile.TemporaryDirectory() as tmp:
            imp_store = ImportedDeckStore(tmp)
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_a, jiten_deck_id=9010, anki_deck_name="Async A"))
            imp_store.record("User 1", ImportedDeckLink(anki_deck_id=d_b, jiten_deck_id=9011, anki_deck_name="Async B"))

            settings = Settings(
                setup_done=True,
                sync_enabled=False,
                deck_tools=DeckToolsSettings(enabled=True, auto_suspend_duplicates=True),
            )
            queued_ops: list[tuple[Any, Any, Any]] = []
            closing = [False]
            mw = SimpleNamespace(col=self.col, state="deckBrowser", reset=lambda: None)
            ctrl = DeckToolsController(
                mw=mw,
                store=self.store,
                get_settings=lambda: settings,
                save_settings=lambda _s: None,
                get_profile_name=lambda: "User 1",
                get_profile_gen=lambda: 1,
                anki_closing=lambda: closing[0],
                open_settings=lambda: None,
                notify=lambda _m, _p=0: None,
                run_background=lambda *_a: None,
                run_with_collection=lambda op, ok, fail: queued_ops.append((op, ok, fail)),
                imported_store=imp_store,
            )
            ctrl.on_profile_open()
            enabled_at = self.store.get_meta("dup_cursor:User 1")["enabled_at_ms"]

            # 1) Incoming review in an UNCONNECTED deck skips the background index build completely.
            ctrl.on_anki_sync_will_start()
            self.col.db.execute("update cards set reps = 1, queue = 1, type = 1 where id = ?", un_c[0])
            self.col.db.execute(
                "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                " values (?, ?, -1, 3, -600, 0, 0, 1000, 0)",
                enabled_at + 1000,
                un_c[0],
            )
            ctrl.on_anki_sync_finished()
            self.assertEqual(len(queued_ops), 0)
            self.assertEqual(ctrl._get_pending_sync_cids("User 1"), [])

            # 2) Connected incoming review schedules background QueryOp without blocking or mutating synchronously.
            ctrl.on_anki_sync_will_start()
            self.col.db.execute("update cards set reps = 1, queue = 1, type = 1 where id = ?", neko_a[0])
            self.col.db.execute(
                "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                " values (?, ?, -1, 3, -600, 0, 0, 1000, 0)",
                enabled_at + 2000,
                neko_a[0],
            )
            ctrl.on_anki_sync_finished()
            self.assertEqual(len(queued_ops), 1)
            self.assertEqual(self.col.get_card(neko_b[0]).queue, 0)
            self.assertEqual(ctrl._get_pending_sync_cids("User 1"), [neko_a[0]])

            # 3) If the background op fails, pending_cids stays preserved for retry.
            _op0, _ok0, fail0 = queued_ops.pop(0)
            fail0(RuntimeError("temporary failure"))
            self.assertEqual(ctrl._get_pending_sync_cids("User 1"), [neko_a[0]])
            self.assertEqual(self.col.get_card(neko_b[0]).queue, 0)

            # 4) Retry via drain_pending_sync_catchup; while in flight, a second sync queues a rerun for inu_a.
            ctrl.drain_pending_sync_catchup()
            self.assertEqual(len(queued_ops), 1)

            ctrl.on_anki_sync_will_start()
            self.col.db.execute("update cards set reps = 1, queue = 1, type = 1 where id = ?", inu_a[0])
            self.col.db.execute(
                "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                " values (?, ?, -1, 3, -600, 0, 0, 1000, 0)",
                enabled_at + 3000,
                inu_a[0],
            )
            ctrl.on_anki_sync_finished()
            # Still only 1 in-flight op; rerun is deferred until the first finishes.
            self.assertEqual(len(queued_ops), 1)
            self.assertEqual(sorted(ctrl._get_pending_sync_cids("User 1")), sorted([neko_a[0], inu_a[0]]))

            # Completing op 1 suspends neko_b and automatically queues op 2 for inu_a.
            op1, ok1, _fail1 = queued_ops.pop(0)
            ok1(op1(self.col))
            self.assertEqual(self.col.get_card(neko_b[0]).queue, -1)
            self.assertEqual(self.col.get_card(inu_b[0]).queue, 0)
            self.assertEqual(len(queued_ops), 1)
            self.assertEqual(ctrl._get_pending_sync_cids("User 1"), [inu_a[0]])

            # Completing op 2 suspends inu_b, warms _dup_index, and clears pending_cids.
            op2, ok2, _fail2 = queued_ops.pop(0)
            ok2(op2(self.col))
            self.assertEqual(self.col.get_card(inu_b[0]).queue, -1)
            self.assertEqual(ctrl._get_pending_sync_cids("User 1"), [])
            self.assertIsNotNone(ctrl._dup_index)
            self.assertFalse(ctrl._dup_index_dirty)

    def _deferred_dup_controller(self, link_dir: str, *, state: str = "deckBrowser"):
        """Two linked decks sharing one word, with background work held in `ops` until a test runs it."""
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore

        model = self._add_jp_notetype("JitenDeferred", two_templates=False)
        d_a = int(self.col.decks.id("Deferred A"))
        d_b = int(self.col.decks.id("Deferred B"))
        _, src = self._add_jp_note(model, d_a, "猫<!-- jiten:950:0 -->", "ねこ", "cat")
        _, dup = self._add_jp_note(model, d_b, "猫<!-- jiten:950:0 -->", "ねこ", "cat")
        links = ImportedDeckStore(link_dir)
        links.record("User 1", ImportedDeckLink(anki_deck_id=d_a, jiten_deck_id=1, anki_deck_name="Deferred A"))
        links.record("User 1", ImportedDeckLink(anki_deck_id=d_b, jiten_deck_id=2, anki_deck_name="Deferred B"))
        env = SimpleNamespace(
            settings=Settings(
                setup_done=True,
                sync_enabled=False,
                deck_tools=DeckToolsSettings(enabled=True, auto_suspend_duplicates=True),
            ),
            links=links, ops=[], gen=1, d_a=d_a, d_b=d_b, src=src[0], dup=dup[0],
        )
        env.mw = SimpleNamespace(col=self.col, state=state, reviewer=object(), reset=lambda: None)
        env.ctrl = DeckToolsController(
            mw=env.mw,
            store=self.store,
            get_settings=lambda: env.settings,
            save_settings=lambda _s: None,
            get_profile_name=lambda: "User 1",
            get_profile_gen=lambda: env.gen,
            anki_closing=lambda: False,
            open_settings=lambda: None,
            notify=lambda *_a: None,
            run_background=lambda *_a: None,
            run_with_collection=lambda op, ok, fail: env.ops.append((op, ok, fail)),
            imported_store=links,
        )
        return env

    def _start_deferred_catchup(self, env):
        card = self.col.get_card(env.src)
        card.start_timer()
        self.col.sched.answerCard(card, 3)
        env.ctrl._dispatch_sync_duplicate_catchup(self.col, env.settings, "User 1", [env.src], clear_pending=False)
        op, ok, _fail = env.ops.pop()
        return ok, op(self.col)

    @unittest.skipIf(DeckToolsController is None, "aqt.qt not installed")
    def test_sync_catchup_discards_index_when_deck_unlinked_meanwhile(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._deferred_dup_controller(tmp)
            ok, index = self._start_deferred_catchup(env)
            env.links.remove_for_anki_deck("User 1", env.d_b)
            env.ctrl.invalidate_duplicate_index()
            ok(index)
            self.assertEqual(self.col.get_card(env.dup).queue, 0)
            self.assertEqual(len(env.ops), 1)
            op, ok2, _fail = env.ops.pop()
            ok2(op(self.col))
            self.assertEqual(self.col.get_card(env.dup).queue, 0)
            self.assertEqual(env.ops, [])
            self.assertEqual(env.ctrl._get_pending_sync_cids("User 1"), [])

    @unittest.skipIf(DeckToolsController is None, "aqt.qt not installed")
    def test_sync_catchup_skips_reviews_cleared_by_toggling_the_option(self):
        from copy import deepcopy

        with tempfile.TemporaryDirectory() as tmp:
            env = self._deferred_dup_controller(tmp)
            ok, index = self._start_deferred_catchup(env)
            enabled = env.settings
            disabled = deepcopy(enabled)
            disabled.deck_tools.auto_suspend_duplicates = False
            # Off and on again while the check runs: settings match again, but older reviews no longer count.
            for previous, current in ((enabled, disabled), (disabled, enabled)):
                env.settings = current
                env.ctrl.on_settings_saved(previous, current)
            ok(index)
            self.assertEqual(self.col.get_card(env.dup).queue, 0)
            self.assertEqual(env.ctrl._get_pending_sync_cids("User 1"), [])
            self.assertEqual(env.ops, [])

    @unittest.skipIf(DeckToolsController is None, "aqt.qt not installed")
    def test_sync_catchup_applies_once_after_ankis_own_refresh(self):
        everything = SimpleNamespace(card=True, note=True, deck=True, notetype=True)
        with tempfile.TemporaryDirectory() as tmp:
            env = self._deferred_dup_controller(tmp)
            ok, index = self._start_deferred_catchup(env)
            # Anki calls mw.reset() right after sync_did_finish. That must not force a second rebuild,
            # but the index may be outdated by then, so it isn't kept.
            env.ctrl.on_operation_did_execute(everything, None)
            ok(index)
            self.assertEqual(self.col.get_card(env.dup).queue, -1)
            self.assertEqual(env.ops, [])
            self.assertIsNone(env.ctrl._dup_index)

    @unittest.skipIf(DeckToolsController is None, "aqt.qt not installed")
    def test_duplicate_index_can_warm_again_after_profile_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._deferred_dup_controller(tmp)
            env.ctrl._warm_duplicate_index_async()
            op, old_ok, _fail = env.ops.pop()
            index = op(self.col)
            env.gen += 1
            env.ctrl.on_profile_close()
            env.gen += 1
            env.ctrl.on_profile_open()
            env.ctrl._warm_duplicate_index_async()
            self.assertEqual(len(env.ops), 1)
            # The old profile's late callback must not clear the new profile's flag or set its index.
            old_ok(index)
            self.assertTrue(env.ctrl._dup_index_building)
            self.assertIsNone(env.ctrl._dup_index)

    @unittest.skipIf(DeckToolsController is None, "aqt.qt not installed")
    def test_duplicate_index_rewarms_in_background_after_mid_review_change(self):
        buried = SimpleNamespace(card=True, note=False, deck=False, notetype=False)
        with tempfile.TemporaryDirectory() as tmp:
            env = self._deferred_dup_controller(tmp, state="review")
            env.ctrl.on_state_change("review", "deckBrowser")
            op, ok, _fail = env.ops.pop()
            ok(op(self.col))
            self.assertIsNotNone(env.ctrl._dup_index)

            env.ctrl.on_operation_did_execute(buried, None)
            self.assertEqual(len(env.ops), 1)
            op, ok, _fail = env.ops.pop()
            index = op(self.col)
            # Another change while building makes that result outdated, so it rebuilds once more.
            env.ctrl.on_operation_did_execute(buried, None)
            self.assertEqual(env.ops, [])
            ok(index)
            self.assertIsNone(env.ctrl._dup_index)
            self.assertEqual(len(env.ops), 1)
            op, ok, _fail = env.ops.pop()
            ok(op(self.col))
            self.assertIsNotNone(env.ctrl._dup_index)

            # Outside review nothing is rebuilt until it's needed.
            env.mw.state = "deckBrowser"
            env.ctrl.on_operation_did_execute(buried, None)
            self.assertEqual(env.ops, [])

    @unittest.skipIf(DeckToolsController is None, "aqt.qt not installed")
    def test_suspend_known_and_reorder_scans_run_in_background_and_drop_stale(self):
        from jiten_suite.settings import DeckToolsSettings, Settings

        model = self._add_jp_notetype("JitenBgScan", two_templates=False)
        did = int(self.col.decks.id("BgScanDeck"))
        self._add_jp_note(model, did, "猫<!-- jiten:101:0 -->", "ねこ", "cat")

        settings = Settings(
            api_key="test-key",
            setup_done=True,
            deck_tools=DeckToolsSettings(enabled=True),
        )
        col_ops: list[tuple[Any, Any, Any]] = []
        net_ops: list[tuple[Any, Any, Any]] = []
        mw = SimpleNamespace(col=self.col, state="deckBrowser", reset=lambda: None)
        ctrl = DeckToolsController(
            mw=mw,
            store=self.store,
            get_settings=lambda: settings,
            save_settings=lambda _s: None,
            get_profile_name=lambda: "User 1",
            get_profile_gen=lambda: 1,
            anki_closing=lambda: False,
            open_settings=lambda: None,
            notify=lambda _m, _p=0: None,
            run_background=lambda work, ok, fail: net_ops.append((work, ok, fail)),
            run_with_collection=lambda op, ok, fail: col_ops.append((op, ok, fail)),
        )

        # 1) Suspend Known scan runs local collection scan inside run_with_collection.
        scan_results: list[tuple[bool, Any]] = []
        ctrl._run_scan(did, True, True, True, False, False, lambda ok, payload: scan_results.append((ok, payload)))
        self.assertEqual(len(col_ops), 1)
        self.assertEqual(len(net_ops), 0)

        # Starting a second scan supersedes the first; completing the stale first scan must not kick off network work.
        ctrl._run_scan(did, True, True, True, False, False, lambda ok, payload: scan_results.append((ok, payload)))
        self.assertEqual(len(col_ops), 2)
        stale_op, stale_ok, _ = col_ops.pop(0)
        stale_ok(stale_op(self.col))
        self.assertEqual(len(net_ops), 0)
        self.assertEqual(scan_results, [])

        # Completing the active scan queues the Jiten network step.
        live_op, live_ok, _ = col_ops.pop(0)
        live_ok(live_op(self.col))
        self.assertEqual(len(net_ops), 1)

        # 2) Reorder preview also runs local collection scan inside run_with_collection and drops stale scans.
        net_ops.clear()
        reorder_results: list[tuple[bool, Any]] = []
        ctrl._run_reorder_preview(did, True, "global", "Global", lambda ok, p: reorder_results.append((ok, p)))
        ctrl._run_reorder_preview(did, True, "global", "Global", lambda ok, p: reorder_results.append((ok, p)))
        self.assertEqual(len(col_ops), 2)
        self.assertEqual(len(net_ops), 0)

        stale_r_op, stale_r_ok, _ = col_ops.pop(0)
        stale_r_ok(stale_r_op(self.col))
        self.assertEqual(len(net_ops), 0)

        live_r_op, live_r_ok, _ = col_ops.pop(0)
        live_r_ok(live_r_op(self.col))
        self.assertEqual(len(net_ops), 1)


if __name__ == "__main__":
    unittest.main()
