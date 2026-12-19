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
    build_known_state_index,
    classify_known_states,
    collect_new_deck_cards,
    collect_resolved_word_keys,
    count_tagged_suspended,
    match_known_cards,
    revert_suspend_batch,
    unsuspend_all_tagged,
)
from jiten_suite.settings import DeckToolsSettings, Settings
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
            ),
        )
        restored = Settings.from_config(s.to_config())
        dt = restored.deck_tools
        self.assertFalse(dt.enabled)
        self.assertTrue(dt.suspend_include_mastered)
        self.assertFalse(dt.suspend_include_mature)
        self.assertFalse(dt.suspend_include_blacklisted)
        self.assertTrue(dt.suspend_include_young)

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


if __name__ == "__main__":
    unittest.main()
