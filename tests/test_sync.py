"""End-to-end push tests against a real, throwaway Anki collection and a fake Jiten client.

Skipped automatically when the `anki` package isn't importable.
"""

import os
import tempfile
import time
import unittest

try:
    from anki.collection import Collection
except Exception:  # pragma: no cover - depends on the machine
    Collection = None

from jiten_suite.sync import mapping
from jiten_suite.client import JitenError, JitenUser
from jiten_suite.settings import DeckSync, NoteTypeMapping, Settings
from jiten_suite.sync.snapshot import SnapshotStore
from jiten_suite.sync import sync as sync_module
from jiten_suite.sync.sync import SyncRunner, split_by_size


class InlineExecutor:
    """Runs each step immediately, the way QueryOp would but without threads."""

    def __init__(self, col):
        self.col = col

    def run(self, fn, on_success, on_failure, *, with_collection, label):
        try:
            value = fn(self.col) if with_collection else fn()
        except Exception as error:
            on_failure(error)
            return
        on_success(value)


class FakeJiten:
    def __init__(self):
        self.requests = []
        self.fail_next_import = None  # a JitenError to raise once
        self.fail_next_resolve = None
        self.resolve_calls = []
        self.same_word = {}  # (word, reading) -> (word, reading) it shares a Jiten word with
        self.ids = {}
        self.jiten_cards = []  # what GET /vocabulary/cards returns
        self.cards_calls = 0

    def cards(self):
        self.cards_calls += 1
        return list(self.jiten_cards)

    def resolve_words(self, pairs, parse_words):
        if self.fail_next_resolve is not None:
            error, self.fail_next_resolve = self.fail_next_resolve, None
            raise error
        self.resolve_calls.append(list(pairs))
        out = {}
        for pair in pairs:
            if pair[0].startswith("未知"):
                out[pair] = None
                continue
            canonical = self.same_word.get(pair, pair)
            out[pair] = self.ids.setdefault(canonical, (1_000_000 + len(self.ids), 0))
        return out

    def __call__(self, base_url, api_key):
        return self

    me_calls = 0

    def me(self):
        self.me_calls += 1
        return JitenUser(id="user-1", username="tester")

    def import_cards(self, entries, parse_words, *, batch_id=None, deck_name=None):
        if self.fail_next_import is not None:
            error, self.fail_next_import = self.fail_next_import, None
            raise error
        self.requests.append({"entries": entries, "parse_words": parse_words,
                              "batch_id": batch_id, "deck_name": deck_name})
        words = [e["Card"]["Word"] for e in entries]
        return {"imported": len(words), "updated": 0, "skipped": 0, "reviewLogs": 0,
                "skippedWords": [w for w in words if w.startswith("未知")], "skippedWordsReadingMismatch": []}

    def sent_words(self, request_index=-1):
        return sorted(e["Card"]["Word"] for e in self.requests[request_index]["entries"])

    def all_sent_words(self):
        return sorted(e["Card"]["Word"] for r in self.requests for e in r["entries"])


@unittest.skipIf(Collection is None, "anki package not available")
class SyncTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.col = Collection(os.path.join(self.dir.name, "collection.anki2"))
        self.model = self.col.models.by_name("Basic (and reversed card)")
        self.mining = self.col.decks.id("Mining")
        self.sub = self.col.decks.id("Mining::Sub")
        self.other = self.col.decks.id("Other")
        self.now_ms = int(time.time() * 1000)
        self.revlog_seq = 0  # keeps revlog ids unique when two reviews share a timestamp

        self.settings = Settings(api_key="ak_test", decks=[DeckSync(
            deck_id=self.mining, deck_name="Mining",
            note_types={self.model["id"]: NoteTypeMapping(
                mid=self.model["id"], name=self.model["name"], word_field="Front", reading_field="Back",
                template_ord=0, template_name="Card 1")},
        )])
        self.jiten = FakeJiten()
        self.store = SnapshotStore(os.path.join(self.dir.name, "state.sqlite"))
        self.results = []
        self.runner = SyncRunner(
            executor=InlineExecutor(self.col), store=self.store,
            get_settings=lambda: self.settings, get_profile_name=lambda: "User 1",
            on_finished=self.results.append, client_factory=self.jiten,
        )

    def tearDown(self):
        self.col.close()
        self.dir.cleanup()

    def add_note(self, front, back, deck):
        note = self.col.new_note(self.model)
        note["Front"], note["Back"] = front, back
        self.col.add_note(note, deck)
        return note

    def card_of(self, note, ord_=0):
        return next(c for c in note.cards() if c.ord == ord_)

    def make_review(self, card_id, due_in_days=10, reviews_ago_days=(30, 10)):
        """Turns a card into a review card with real review history."""
        today = self.col.sched.today
        mod = int(time.time()) + len(self.col.db.list("select id from revlog"))  # always moves forward
        self.col.db.execute(
            "update cards set type=2, queue=2, due=?, ivl=20, factor=2500, reps=?, mod=? where id=?",
            today + due_in_days, len(reviews_ago_days), mod, card_id)
        for days in reviews_ago_days:
            self.add_revlog(card_id, self.now_ms - days * 86_400_000)

    def add_revlog(self, card_id, at_ms, ease=3, rtype=1):
        self.revlog_seq += 1
        self.col.db.execute(
            "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
            " values (?, ?, -1, ?, 20, 10, 2500, 5000, ?)", at_ms + self.revlog_seq, card_id, ease, rtype)

    def touch(self, card_id):
        self.col.db.execute("update cards set mod = mod + 1 where id = ?", card_id)

    def push(self, full=False):
        self.assertTrue(self.runner.start(full=full))
        return self.results[-1]

    def test_first_push_sends_configured_reviewed_cards_only(self):
        cat = self.add_note("猫", "ねこ", self.mining)
        dog = self.add_note("犬", "いぬ", self.sub)          # subdeck counts
        bird = self.add_note("鳥", "とり", self.other)      # other deck doesn't
        fish = self.add_note("魚", "さかな", self.mining)   # stays new
        cow = self.add_note("牛", "うし", self.mining)      # suspended
        for note in (cat, dog, bird, cow):
            self.make_review(self.card_of(note).id)
        reversed_cat = self.card_of(cat, 1)
        self.make_review(reversed_cat.id)                   # not the mapped template
        self.col.db.execute("update cards set queue=-1 where id=?", self.card_of(cow).id)

        result = self.push()

        self.assertTrue(result.ok, result.error)
        self.assertEqual(self.jiten.all_sent_words(), ["犬", "猫"])
        self.assertEqual(result.cards_sent, 2)
        self.assertEqual(result.not_sent["new"], 1)
        self.assertEqual(result.not_sent["suspended"], 1)
        self.assertEqual(result.username, "tester")
        self.assertFalse(self.jiten.requests[0]["parse_words"])

    def test_payload_has_real_due_reading_and_history(self):
        cat = self.add_note("食[た]べる", "食[た]べる", self.mining)
        card_id = self.card_of(cat).id
        self.make_review(card_id, due_in_days=12, reviews_ago_days=(40, 15))
        self.add_revlog(card_id, self.now_ms - 5 * 86_400_000, ease=0, rtype=4)  # manual reschedule

        self.push()

        entry = self.jiten.requests[0]["entries"][0]
        self.assertEqual(entry["Card"]["Word"], "食べる")
        self.assertEqual(entry["Card"]["Reading"], "たべる")
        self.assertEqual(entry["Card"]["State"], 2)
        day_start = mapping.day_start_from_cutoff(self.col.sched.day_cutoff)
        expected_due = mapping._safe_iso(mapping.due_epoch(
            mapping.CardRow(card_id, 0, 0, 0, 2, 2, self.col.sched.today + 12, 0, 0, 20, 2500, 0, 2, 0),
            self.col.sched.today, day_start))
        self.assertEqual(entry["Card"]["Due"], expected_due)
        self.assertEqual(len(entry["ReviewLogs"]), 2)  # the manual entry is dropped
        newest_rated_id = self.col.db.scalar("select max(id) from revlog where cid = ? and ease > 0", card_id)
        self.assertEqual(entry["Card"]["LastReview"], mapping._safe_iso(newest_rated_id // 1000))

    def test_fsrs_memory_state_is_sent_when_present(self):
        from anki.cards import FSRSMemoryState

        cat = self.add_note("猫", "ねこ", self.mining)
        card_id = self.card_of(cat).id
        self.make_review(card_id)
        card = self.col.get_card(card_id)
        card.memory_state = FSRSMemoryState(stability=33.5, difficulty=4.25)
        self.col.update_card(card)

        self.push()

        sent = self.jiten.requests[0]["entries"][0]["Card"]
        self.assertAlmostEqual(sent["Stability"], 33.5, places=3)
        self.assertAlmostEqual(sent["Difficulty"], 4.25, places=3)

    def test_second_push_sends_nothing_when_unchanged(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.push()
        result = self.push()
        self.assertTrue(result.ok)
        self.assertEqual(len(self.jiten.requests), 1)
        self.assertEqual(result.cards_sent, 0)

    def test_only_changed_cards_are_sent(self):
        cat = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        dog = self.card_of(self.add_note("犬", "いぬ", self.mining)).id
        self.make_review(cat)
        self.make_review(dog)
        self.push()

        self.add_revlog(dog, self.now_ms)
        self.touch(dog)
        self.push()

        self.assertEqual(self.jiten.sent_words(), ["犬"])

    def test_phone_review_older_than_last_push_is_still_sent(self):
        # Desktop reviews and pushes, then a sync brings in an older phone review.
        cat = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        dog = self.card_of(self.add_note("犬", "いぬ", self.mining)).id
        self.make_review(cat, reviews_ago_days=(3,))
        self.make_review(dog, reviews_ago_days=(1,))
        self.push()

        # Anki keeps the desktop's newer card, so the card itself is unchanged: only a log row arrives,
        # and it isn't the card's newest one either.
        self.add_revlog(cat, self.now_ms - 4 * 86_400_000)
        self.push()

        self.assertEqual(self.jiten.sent_words(), ["猫"])
        self.assertEqual(len(self.jiten.requests[-1]["entries"][0]["ReviewLogs"]), 2)

    def test_failed_chunk_is_resent_next_time(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.jiten.fail_next_import = JitenError("network", "offline")

        failed = self.push()
        self.assertFalse(failed.ok)
        self.assertEqual(failed.error_kind, "network")
        self.assertEqual(self.jiten.requests, [])

        retried = self.push()
        self.assertTrue(retried.ok)
        self.assertEqual(self.jiten.sent_words(), ["猫"])

    def test_suspend_and_unsuspend_are_noticed(self):
        cat = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        self.make_review(cat)
        self.push()

        self.col.db.execute("update cards set queue=-1 where id=?", cat)
        suspended = self.push()
        self.assertEqual(suspended.not_sent["suspended"], 1)
        self.assertEqual(len(self.jiten.requests), 1)

        self.col.db.execute("update cards set queue=2 where id=?", cat)
        self.push()
        self.assertEqual(len(self.jiten.requests), 2)
        self.assertEqual(self.jiten.sent_words(), ["猫"])

    def test_new_card_is_sent_once_studied(self):
        cat = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        self.push()
        self.assertEqual(self.jiten.requests, [])
        self.make_review(cat)
        self.push()
        self.assertEqual(self.jiten.sent_words(), ["猫"])

    def test_editing_the_word_field_resends(self):
        note = self.add_note("猫", "ねこ", self.mining)
        self.make_review(self.card_of(note).id)
        self.push()

        note["Front"] = "子猫"
        self.col.update_note(note)
        self.push()

        self.assertEqual(self.jiten.sent_words(), ["子猫"])

    def test_editing_an_unmapped_field_does_not_resend(self):
        self.settings.decks[0].note_types[self.model["id"]].reading_field = ""
        note = self.add_note("猫", "a cat", self.mining)
        self.make_review(self.card_of(note).id)
        self.push()

        note["Back"] = "a small cat"
        self.col.update_note(note)
        self.push()

        self.assertEqual(len(self.jiten.requests), 1)

    def test_changing_the_mapping_resends(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.push()
        next(iter(self.settings.decks[0].note_types.values())).parse_words = True
        self.push()
        self.assertEqual(len(self.jiten.requests), 2)
        self.assertTrue(self.jiten.requests[1]["parse_words"])

    def test_per_note_type_parse_words_splits_requests(self):
        base = next(iter(self.settings.decks[0].note_types.values()))
        parsed_mapping = NoteTypeMapping(
            mid=base.mid, name=base.name, word_field=base.word_field, reading_field=base.reading_field,
            template_ord=base.template_ord, template_name=base.template_name, parse_words=True,
        )
        self.settings.decks.append(
            DeckSync(deck_id=self.other, deck_name="Other", note_types={base.mid: parsed_mapping})
        )
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.make_review(self.card_of(self.add_note("食べた", "たべた", self.other)).id)
        self.push()
        self.assertEqual(len(self.jiten.requests), 2)
        by_parse = {req["parse_words"]: [(e["Card"]["Word"], e["Card"].get("Reading", "")) for e in req["entries"]]
                    for req in self.jiten.requests}
        self.assertEqual(by_parse, {False: [("猫", "ねこ")], True: [("食べた", "")]})

    def test_full_resync_sends_everything_again(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.make_review(self.card_of(self.add_note("犬", "いぬ", self.mining)).id)
        self.push()
        self.push(full=True)
        self.assertEqual(self.jiten.sent_words(), ["犬", "猫"])

    def test_identical_words_send_one_note(self):
        older = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        newer = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        self.make_review(older, reviews_ago_days=(20,))
        self.make_review(newer, reviews_ago_days=(2,))

        result = self.push()

        self.assertEqual(len(self.jiten.requests[0]["entries"]), 1)
        self.assertEqual(result.shared_cards, 1)
        self.assertEqual(result.not_sent["shares a Jiten word"], 1)
        # Tie on review count goes to the older card, and both count as handled.
        sent = self.jiten.requests[0]["entries"][0]["Card"]["LastReview"]
        self.assertEqual(sent, mapping._safe_iso(self.col.db.scalar("select max(id) from revlog where cid=?", older) // 1000))
        self.push()
        self.assertEqual(len(self.jiten.requests), 1)

    def two_readings(self):
        """九 taught twice, as きゅう and く, both landing on one Jiten word."""
        self.jiten.same_word[("九", "く")] = ("九", "きゅう")
        kyuu = self.card_of(self.add_note("九", "きゅう", self.mining)).id
        ku = self.card_of(self.add_note("九", "く", self.mining)).id
        self.make_review(kyuu, reviews_ago_days=(30, 20))
        self.make_review(ku, reviews_ago_days=(25, 15, 5))
        return kyuu, ku

    def test_two_readings_send_the_note_with_more_reviews(self):
        kyuu, ku = self.two_readings()
        result = self.push()
        self.assertEqual([e["Card"]["Reading"] for e in self.jiten.requests[0]["entries"]], ["く"])
        self.assertEqual(result.shared_cards, 1)

    def test_choice_is_sticky_even_when_the_other_note_gets_reviewed_more(self):
        kyuu, ku = self.two_readings()
        self.push()
        for days in (1, 0.5, 0.1):
            self.add_revlog(kyuu, self.now_ms - int(days * 86_400_000))
        self.touch(kyuu)
        result = self.push()
        self.assertEqual(len(self.jiten.requests), 1)  # きゅう is still only the shared note
        self.assertEqual(result.not_sent["shares a Jiten word"], 1)
        self.add_revlog(ku, self.now_ms)
        self.touch(ku)
        self.push()
        self.assertEqual([e["Card"]["Reading"] for e in self.jiten.requests[-1]["entries"]], ["く"])

    def test_other_note_takes_over_when_the_chosen_one_is_suspended(self):
        kyuu, ku = self.two_readings()
        self.push()
        self.col.db.execute("update cards set queue=-1 where id=?", ku)
        self.push()
        self.assertEqual([e["Card"]["Reading"] for e in self.jiten.requests[-1]["entries"]], ["きゅう"])

    def test_same_word_in_two_configured_decks_sends_one_note(self):
        other_mapping = self.settings.decks[0].note_types
        self.settings.decks.append(DeckSync(deck_id=self.other, deck_name="Other", note_types=dict(other_mapping)))
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id, reviews_ago_days=(9, 3))
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.other)).id, reviews_ago_days=(4,))
        result = self.push()
        self.assertEqual(len(self.jiten.requests[0]["entries"]), 1)
        self.assertEqual(result.shared_cards, 1)

    def test_most_reviewed_note_wins_across_decks_regardless_of_order(self):
        mapping_copy = dict(self.settings.decks[0].note_types)
        self.settings.decks.append(DeckSync(deck_id=self.other, deck_name="Other", note_types=mapping_copy))
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id, reviews_ago_days=(4,))
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.other)).id, reviews_ago_days=(30, 20, 10, 2))
        self.push()
        self.assertEqual(len(self.jiten.requests[0]["entries"][0]["ReviewLogs"]), 4)  # Other has more reviews
        # Reordering decks keeps the same sticky owner and doesn't resend.
        self.settings.decks.reverse()
        self.push()
        self.assertEqual(len(self.jiten.requests), 1)

    def test_resolved_words_are_cached(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.push()
        self.assertEqual(len(self.jiten.resolve_calls), 1)
        self.push()
        self.assertEqual(len(self.jiten.resolve_calls), 1)  # nothing new to match
        self.make_review(self.card_of(self.add_note("犬", "いぬ", self.mining)).id)
        self.push()
        self.assertEqual(self.jiten.resolve_calls[-1], [("犬", "いぬ")])

    def test_full_resync_matches_words_again_but_keeps_the_choice(self):
        kyuu, ku = self.two_readings()
        self.push()
        self.add_revlog(kyuu, self.now_ms)  # きゅう now has more reviews than く
        self.add_revlog(kyuu, self.now_ms - 3600_000)
        self.touch(kyuu)
        self.push(full=True)
        self.assertEqual(sorted(self.jiten.resolve_calls[-1]), [("九", "きゅう"), ("九", "く")])
        self.assertEqual([e["Card"]["Reading"] for e in self.jiten.requests[-1]["entries"]], ["く"])

    def test_failed_matching_sends_and_records_nothing(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.jiten.fail_next_resolve = JitenError("network", "offline")
        failed = self.push()
        self.assertFalse(failed.ok)
        self.assertEqual(self.jiten.requests, [])
        self.push()
        self.assertEqual(self.jiten.sent_words(), ["猫"])

    def test_unmatched_words_are_reported(self):
        self.make_review(self.card_of(self.add_note("未知語", "", self.mining)).id)
        result = self.push()
        self.assertEqual(result.unmatched_words, ["未知語"])
        self.assertEqual(self.store.get_meta("User 1")["unmatched_words"], ["未知語"])

    def test_missing_key_and_no_decks_fail_without_requests(self):
        self.settings.api_key = ""
        self.assertEqual(self.push().error_kind, "auth")
        self.settings.api_key = "ak_test"
        self.settings.decks = []
        self.assertEqual(self.push().error_kind, "config")
        self.assertEqual(self.jiten.requests, [])

    def test_deleted_deck_is_reported(self):
        self.settings.decks.append(DeckSync(deck_id=999_999, deck_name="Gone", note_types={}))
        result = self.push()
        self.assertTrue(result.ok)
        self.assertEqual(result.missing_decks, ["Gone"])

    def test_prune_missing_decks_removes_deleted_decks_only(self):
        from jiten_suite.sync.collect import prune_missing_decks

        live_count = len(self.settings.decks)
        self.settings.decks.append(DeckSync(deck_id=999_999, deck_name="Gone", note_types={}))
        self.assertEqual(prune_missing_decks(None, self.settings), [])
        self.assertEqual(len(self.settings.decks), live_count + 1)

        removed = prune_missing_decks(self.col, self.settings)
        self.assertEqual(removed, ["Gone"])
        self.assertEqual(len(self.settings.decks), live_count)
        self.assertEqual(prune_missing_decks(self.col, self.settings), [])

    def test_automatic_push_shows_no_progress_window(self):
        labels = []
        original = self.runner.executor.run

        def spy(fn, on_success, on_failure, *, with_collection, label):
            labels.append(label)
            original(fn, on_success, on_failure, with_collection=with_collection, label=label)

        self.runner.executor.run = spy
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.runner.start(automatic=True)
        self.assertTrue(labels)
        self.assertEqual(set(labels), {None})
        self.assertTrue(self.results[-1].automatic)

    def test_stops_between_chunks_when_anki_closes(self):
        from jiten_suite.sync import sync as sync_module

        for word in ("猫", "犬", "鳥"):
            self.make_review(self.card_of(self.add_note(word, "x", self.mining)).id)
        original_size, sync_module.CHUNK_SIZE = sync_module.CHUNK_SIZE, 1
        try:
            calls = {"n": 0}

            # Anki starts closing once the first request is out.
            self.runner.should_continue = lambda: len(self.jiten.requests) < 1
            stopped = self.push()
            self.assertFalse(stopped.ok)
            self.assertEqual(stopped.error_kind, "stopped")
            self.assertEqual(len(self.jiten.requests), 1)

            self.runner.should_continue = lambda: True
            self.push()  # the rest goes out next time, nothing twice
            self.assertEqual(len(self.jiten.all_sent_words()), 3)
        finally:
            sync_module.CHUNK_SIZE = original_size

    def test_retry_after_is_passed_through(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.jiten.fail_next_import = JitenError("rate_limited", "slow down", status=429, retry_after=90)
        result = self.push()
        self.assertEqual((result.error_kind, result.retry_after), ("rate_limited", 90))

    def test_sync_with_nothing_to_send_makes_no_request(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.push()
        calls = (self.jiten.me_calls, len(self.jiten.resolve_calls), len(self.jiten.requests))
        for _ in range(5):
            self.push()
        self.assertEqual((self.jiten.me_calls, len(self.jiten.resolve_calls), len(self.jiten.requests)), calls)
        self.assertEqual(self.jiten.me_calls, 1)

    def test_account_is_checked_again_for_a_new_key_or_after_a_rejection(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.push()
        self.settings.api_key = "ak_other"
        self.push()
        self.assertEqual(self.jiten.me_calls, 2)
        self.make_review(self.card_of(self.add_note("犬", "いぬ", self.mining)).id)
        self.jiten.fail_next_import = JitenError("auth", "revoked", status=401)
        self.assertEqual(self.push().error_kind, "auth")
        self.push()
        self.assertEqual(self.jiten.me_calls, 3)

    def test_large_chunks_are_split_and_each_request_counts_on_its_own(self):
        for word in ("猫", "犬", "鳥", "魚"):
            self.make_review(self.card_of(self.add_note(word, "x", self.mining)).id, reviews_ago_days=(9, 6, 3))
        original = sync_module.MAX_REQUEST_BYTES
        sync_module.MAX_REQUEST_BYTES = 1  # one entry per request
        try:
            calls = {"n": 0}
            real_import = self.jiten.import_cards

            def flaky(entries, parse_words, **kwargs):
                calls["n"] += 1
                if calls["n"] == 3:
                    raise JitenError("network", "dropped")
                return real_import(entries, parse_words, **kwargs)

            self.jiten.import_cards = flaky
            failed = self.push()
            self.assertFalse(failed.ok)
            self.assertEqual(failed.cards_sent, 2)  # the two requests before the failure count
            self.jiten.import_cards = real_import
            self.push()  # only the failed request and the ones after it go again
            self.assertEqual(sorted(self.jiten.all_sent_words()), sorted(["猫", "犬", "鳥", "魚"]))
            self.assertTrue(all(len(r["entries"]) == 1 for r in self.jiten.requests))
        finally:
            sync_module.MAX_REQUEST_BYTES = original

    def mapping(self):
        return self.settings.decks[0].note_types[self.model["id"]]

    def test_renamed_word_field_is_reported_and_held(self):
        cat = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        self.make_review(cat)
        self.push()
        self.mapping().word_ord = 0
        model = self.col.models.get(self.model["id"])
        self.col.models.rename_field(model, model["flds"][0], "Expression")
        self.col.models.save(model)
        self.add_revlog(cat, self.now_ms)
        result = self.push()
        self.assertTrue(result.ok)
        self.assertEqual(result.cards_sent, 0)
        self.assertEqual(len(result.config_problems), 1)
        self.assertIn('word field "Front" was renamed or removed', result.config_problems[0])
        self.assertIn('now called "Expression"', result.config_problems[0])
        self.assertIn("aren't syncing", result.summary())
        held_sig = self.store.load(self.runner_key())
        self.assertIn(cat, held_sig)  # not forgotten while held
        # Picking the field again sends the card, with the review that was held back.
        self.mapping().word_field = "Expression"
        fixed = self.push()
        self.assertEqual(fixed.config_problems, [])
        self.assertEqual(fixed.cards_sent, 1)
        self.assertEqual(len(self.jiten.requests[-1]["entries"][0]["ReviewLogs"]), 3)

    def test_removed_reading_field_is_reported(self):
        model = self.col.models.get(self.model["id"])
        self.col.models.add_field(model, self.col.models.new_field("Kana"))
        self.col.models.save(model)
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.mapping().reading_field = "Kana"
        model = self.col.models.get(self.model["id"])
        self.col.models.remove_field(model, model["flds"][2])
        self.col.models.save(model)
        result = self.push()
        self.assertEqual(result.cards_sent, 0)
        self.assertIn('reading field "Kana" was renamed or removed', result.config_problems[0])

    def test_deleted_card_type_is_reported(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.mapping().template_ord = 5
        self.mapping().template_name = "Old card"
        result = self.push()
        self.assertEqual(result.cards_sent, 0)
        self.assertIn('card type "Old card" was removed', result.config_problems[0])

    def test_deleted_note_type_is_reported(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.settings.decks[0].note_types[999] = type(self.mapping())(
            mid=999, name="Gone", word_field="W", reading_field="", template_ord=0, template_name="Card 1")
        result = self.push()
        self.assertTrue(result.ok)
        self.assertEqual(result.cards_sent, 1)  # the working note type still syncs
        self.assertIn('note type "Gone" no longer exists', result.config_problems[0])

    def runner_key(self):
        from jiten_suite.sync.snapshot import profile_key
        return profile_key("User 1", self.settings.base_url, "user-1")

    def confirming(self, answer=True):
        self.asked = []

        def confirm(p, proceed, cancel):
            self.asked.append(p)
            (proceed if answer else cancel)()

        self.runner.confirm = confirm

    def test_automatic_first_sync_waits_for_the_user(self):
        self.two_readings()
        self.confirming()
        self.assertTrue(self.runner.start(automatic=True))
        result = self.results[-1]
        self.assertEqual(result.error_kind, "confirm")
        self.assertEqual(self.jiten.requests, [])
        self.assertEqual(self.jiten.resolve_calls, [])
        self.assertEqual(self.asked, [])
        self.assertEqual(self.store.load(self.runner_key()), {})
        self.assertEqual(self.store.load_owners(self.runner_key()), {})

    def test_manual_first_sync_shows_the_preview_then_sends(self):
        cat = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        dog = self.card_of(self.add_note("犬", "いぬ", self.mining)).id
        self.make_review(cat)
        self.make_review(dog)
        self.jiten.resolve_words([("猫", "ねこ"), ("犬", "いぬ")], False)
        key = self.jiten.ids[("犬", "いぬ")]
        self.jiten.jiten_cards = [{"wordId": key[0], "readingIndex": key[1], "state": 5, "wordText": "犬",
                                   "lastReview": "2020-01-01T00:00:00Z"}]
        self.confirming()
        result = self.push()
        self.assertTrue(result.ok, result.error)
        p = self.asked[0]
        self.assertEqual((p.cards_to_send, p.new_on_jiten, p.anki_schedule, p.jiten_cards), (2, 1, 1, 1))
        self.assertEqual(p.special, {"Mastered": ["犬"]})
        self.assertEqual(self.jiten.all_sent_words(), ["犬", "猫"])
        # Confirmed once: later syncs, automatic ones too, just run.
        self.add_revlog(cat, self.now_ms)
        self.assertTrue(self.runner.start(automatic=True))
        self.assertTrue(self.results[-1].ok)
        self.assertEqual(len(self.asked), 1)

    def test_cancelling_sends_and_records_nothing(self):
        self.two_readings()
        self.confirming(answer=False)
        result = self.push()
        self.assertEqual(result.error_kind, "cancelled")
        self.assertEqual(self.jiten.requests, [])
        self.assertEqual(self.store.load(self.runner_key()), {})
        self.assertEqual(self.store.load_owners(self.runner_key()), {})
        self.confirming()
        confirmed = self.push()
        self.assertEqual(confirmed.cards_sent, 1)  # asked again, and sent
        self.assertEqual(confirmed.not_sent["shares a Jiten word"], 1)

    def test_new_deck_or_changed_field_asks_again(self):
        self.two_readings()
        self.confirming()
        self.push()
        self.make_review(self.card_of(self.add_note("鳥", "とり", self.other)).id)
        self.settings.decks.append(DeckSync(deck_id=self.other, deck_name="Other", note_types={
            self.model["id"]: NoteTypeMapping(mid=self.model["id"], name=self.model["name"], word_field="Front",
                                              reading_field="Back", template_ord=0, template_name="Card 1")}))
        self.push()
        self.assertEqual(len(self.asked), 2)
        self.assertEqual(self.asked[-1].cards_to_send, 1)
        self.assertEqual(self.asked[-1].decks, ["Other"])
        self.assertEqual(self.asked[-1].shared, 0)
        self.settings.decks[0].note_types[self.model["id"]].reading_field = ""
        self.push()
        self.assertEqual(len(self.asked), 3)

    def test_preview_falls_back_to_card_mod_without_revlog(self):
        cat = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        self.make_review(cat, reviews_ago_days=())  # studied card with no revlog rows, only mod
        self.jiten.resolve_words([("猫", "ねこ")], False)
        key = self.jiten.ids[("猫", "ねこ")]
        self.jiten.jiten_cards = [{"wordId": key[0], "readingIndex": key[1], "state": 5, "wordText": "猫",
                                   "lastReview": "2020-01-01T00:00:00Z"}]
        self.confirming()
        self.push()
        p = self.asked[0]
        self.assertEqual((p.anki_schedule, p.jiten_schedule), (1, 0))
        self.assertEqual(p.special, {"Mastered": ["猫"]})

    def test_resolve_batches_checkpoint_and_stop_between_batches(self):
        for word in ("猫", "犬", "鳥", "魚", "牛"):
            self.make_review(self.card_of(self.add_note(word, "x", self.mining)).id)
        original = sync_module.RESOLVE_BATCH
        sync_module.RESOLVE_BATCH = 2
        try:
            self.runner.should_continue = lambda: len(self.jiten.resolve_calls) < 1
            stopped = self.push()
            self.assertEqual(stopped.error_kind, "stopped")
            self.assertEqual(len(self.jiten.resolve_calls), 1)
            self.assertEqual(len(self.jiten.resolve_calls[0]), 2)
            # The first batch was already cached, so resuming only resolves the remaining 3 words.
            self.runner.should_continue = lambda: True
            resumed = self.push()
            self.assertTrue(resumed.ok, resumed.error)
            self.assertEqual([len(c) for c in self.jiten.resolve_calls[1:]], [2, 1])
            self.assertEqual(resumed.cards_sent, 5)
        finally:
            sync_module.RESOLVE_BATCH = original

    def test_nothing_to_send_needs_no_preview(self):
        self.add_note("猫", "ねこ", self.mining)  # new, never studied
        self.confirming()
        self.assertTrue(self.push().ok)
        self.assertEqual(self.asked, [])
        self.assertEqual(self.jiten.cards_calls, 0)

    def test_cram_answers_are_not_reviews(self):
        cat = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        self.make_review(cat, reviews_ago_days=(5,))
        self.push()
        # Answered in a filtered deck with rescheduling off: logged as filtered with factor 0.
        self.col.db.execute("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                            " values (?, ?, -1, 3, 0, 0, 0, 3000, 3)", self.now_ms, cat)
        result = self.push()
        self.assertEqual(result.cards_sent, 0)  # nothing Jiten uses changed
        self.push(full=True)
        entry = self.jiten.requests[-1]["entries"][0]
        self.assertEqual(len(entry["ReviewLogs"]), 1)
        # The last review is still the real one from five days ago.
        self.assertEqual(entry["Card"]["LastReview"], entry["ReviewLogs"][0]["ReviewDateTime"])

    def test_filtered_reviews_with_rescheduling_still_count(self):
        cat = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        self.make_review(cat, reviews_ago_days=(5,))
        self.push()
        self.add_revlog(cat, self.now_ms, rtype=3)  # filtered, but with an ease factor: a real review
        self.push()
        self.assertEqual(len(self.jiten.requests[-1]["entries"][0]["ReviewLogs"]), 2)

    def test_changes_without_a_review_do_not_resend(self):
        cat = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        self.make_review(cat)
        self.push()
        self.touch(cat)                                                    # flag, move, edit...
        self.col.db.execute("update cards set queue=-2 where id=?", cat)   # buried
        self.add_revlog(cat, self.now_ms, ease=0, rtype=4)                 # manual reschedule
        self.assertEqual(self.push().cards_sent, 0)

    def test_unsuspending_sends_again(self):
        cat = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        self.make_review(cat)
        self.col.db.execute("update cards set queue=-1 where id=?", cat)
        self.assertEqual(self.push().cards_sent, 0)
        self.col.db.execute("update cards set queue=2 where id=?", cat)
        self.assertEqual(self.push().cards_sent, 1)

    def test_card_without_answers_uses_its_newest_log_entry_not_its_mod_time(self):
        cat = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        self.make_review(cat, reviews_ago_days=())
        self.add_revlog(cat, self.now_ms - 7 * 86_400_000, ease=0, rtype=4)  # imported with a set due date
        self.push()
        last = self.jiten.requests[-1]["entries"][0]["Card"]["LastReview"]
        expected = mapping._safe_iso((self.now_ms - 7 * 86_400_000 + self.revlog_seq) / 1000)
        self.assertEqual(last, expected)

    def test_refused_request_is_skipped_and_the_rest_still_go_out(self):
        for word in ("猫", "犬", "鳥"):
            self.make_review(self.card_of(self.add_note(word, "x", self.mining)).id)
        original = sync_module.MAX_REQUEST_BYTES
        sync_module.MAX_REQUEST_BYTES = 1  # one card per request
        try:
            self.jiten.fail_next_import = JitenError("bad_request", "nope", status=400)
            result = self.push()
            self.assertFalse(result.ok)
            self.assertEqual(result.error_kind, "bad_request")
            self.assertEqual(result.cards_sent, 2)
            self.push()  # only the refused card goes again
            self.assertEqual(len(self.jiten.requests[-1]["entries"]), 1)
            self.assertEqual(sorted(self.jiten.all_sent_words()), sorted(["猫", "犬", "鳥"]))
        finally:
            sync_module.MAX_REQUEST_BYTES = original

    def test_repeated_refusals_stop_the_push(self):
        for word in ("猫", "犬", "鳥", "魚", "牛"):
            self.make_review(self.card_of(self.add_note(word, "x", self.mining)).id)
        original = sync_module.MAX_REQUEST_BYTES
        sync_module.MAX_REQUEST_BYTES = 1

        def refuse(entries, parse_words, **_kwargs):
            raise JitenError("bad_request", "nope", status=400)

        self.jiten.import_cards = refuse
        try:
            result = self.push()
            self.assertFalse(result.ok)
            self.assertEqual(result.cards_sent, 0)
            self.assertFalse(self.runner.running)
        finally:
            sync_module.MAX_REQUEST_BYTES = original

    def test_other_refusals_stop_at_once(self):
        for word in ("猫", "犬"):
            self.make_review(self.card_of(self.add_note(word, "x", self.mining)).id)
        calls = []

        def gone(entries, parse_words, **_kwargs):
            calls.append(1)
            raise JitenError("bad_request", "not found", status=404)

        self.jiten.import_cards = gone
        sync_module.MAX_REQUEST_BYTES, original = 1, sync_module.MAX_REQUEST_BYTES
        try:
            self.assertFalse(self.push().ok)
            self.assertEqual(len(calls), 1)
        finally:
            sync_module.MAX_REQUEST_BYTES = original

    def test_unexpected_error_in_a_step_fails_cleanly(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        original = sync_module.dedupe.plan
        sync_module.dedupe.plan = lambda *a, **k: (_ for _ in ()).throw(KeyError("boom"))
        try:
            result = self.push()
        finally:
            sync_module.dedupe.plan = original
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "internal")
        self.assertFalse(self.runner.running)
        self.assertTrue(self.push().ok)  # the next push works

    def test_error_in_the_finished_callback_does_not_wedge_the_runner(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)

        def broken(_result):
            raise RuntimeError("dialog gone")

        self.runner.on_finished = broken
        self.assertTrue(self.runner.start())
        self.assertFalse(self.runner.running)
        self.assertTrue(self.runner.start())

    def test_another_server_is_another_account(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        self.push()
        self.settings.api_base = "http://localhost:5000"
        self.assertEqual(self.push().cards_sent, 1)  # nothing assumed already sent there
        self.assertEqual(self.jiten.me_calls, 2)     # and the key is checked against that server

    def test_split_by_size(self):
        entries = [{"Card": {"Word": "x" * 100}, "ReviewLogs": []} for _ in range(10)]
        batches = split_by_size(entries, limit=300)
        self.assertEqual(sum(len(b) for b in batches), 10)
        self.assertTrue(all(b for b in batches))
        self.assertGreater(len(batches), 1)
        self.assertEqual(split_by_size([], limit=300), [])

    def test_only_one_push_at_a_time(self):
        self.runner.running = True
        self.assertFalse(self.runner.start())

    def test_multi_batch_push_shares_batch_id_and_sends_deck_name(self):
        for word in ("猫", "犬", "鳥"):
            self.make_review(self.card_of(self.add_note(word, "x", self.mining)).id)
        original = sync_module.MAX_REQUEST_BYTES
        sync_module.MAX_REQUEST_BYTES = 1
        try:
            self.assertTrue(self.push().ok)
            batch_ids = {r["batch_id"] for r in self.jiten.requests}
            self.assertEqual(len(self.jiten.requests), 3)
            self.assertEqual(len(batch_ids), 1)
            first_batch = next(iter(batch_ids))
            self.assertTrue(first_batch)
            self.assertEqual({r["deck_name"] for r in self.jiten.requests}, {"Mining"})

            self.assertTrue(self.push(full=True).ok)
            self.assertNotEqual(self.jiten.requests[-1]["batch_id"], first_batch)
        finally:
            sync_module.MAX_REQUEST_BYTES = original

    def test_unmapped_studied_note_types_are_reported(self):
        basic = self.col.models.by_name("Basic")
        studied_note = self.col.new_note(basic)
        studied_note["Front"], studied_note["Back"] = "猫", "ねこ"
        self.col.add_note(studied_note, self.mining)
        self.make_review(studied_note.cards()[0].id)

        # Unstudied (new) cards of an unmapped note type aren't flagged.
        cloze = self.col.models.by_name("Cloze")
        new_note = self.col.new_note(cloze)
        new_note["Text"] = "{{c1::犬}}"
        self.col.add_note(new_note, self.mining)

        result = self.push()
        self.assertTrue(result.ok)
        self.assertEqual(result.unmapped_note_types, ["Mining → Basic (1 studied card)"])
        self.assertEqual(self.store.get_meta("User 1")["unmapped_note_types"],
                         ["Mining → Basic (1 studied card)"])

    def test_cancelled_and_confirm_summaries_do_not_say_failed(self):
        from collections import Counter
        from jiten_suite.sync.sync import PushResult
        self.assertEqual(PushResult(ok=False, error="Sync cancelled.", error_kind="cancelled").summary(),
                         "Jiten: Sync cancelled.")
        self.assertNotIn("failed", PushResult(ok=False, error="Waiting...", error_kind="confirm").summary())
        self.assertIn("failed", PushResult(ok=False, error="boom", error_kind="network").summary())
        self.assertEqual(PushResult(ok=True, cards_sent=0, not_sent=Counter({"new": 3})).summary(),
                         "Jiten: Already up to date.")
        self.assertEqual(
            PushResult(ok=True, cards_sent=600, imported=100, updated=0,
                       unmatched_words=["あ", "い"], unmatched_total=520).summary(),
            "Sent 600 cards to Jiten (100 new, 0 updated), 520 words not found (see Tools → Jiten → Settings…).",
        )

    def test_failed_full_resync_does_not_wipe_existing_snapshot(self):
        self.make_review(self.card_of(self.add_note("食べる", "たべる", self.mining)).id)
        first = self.push()
        self.assertTrue(first.ok)
        self.assertEqual(first.cards_sent, 1)

        # If a full resync fails during resolve_words (e.g. offline), the saved snapshot stays intact.
        self.jiten.fail_next_resolve = JitenError("network", "offline")
        failed = self.push(full=True)
        self.assertFalse(failed.ok)

        # Next normal incremental sync sees nothing changed instead of re-sending everything.
        followup = self.push()
        self.assertTrue(followup.ok)
        self.assertEqual(followup.cards_sent, 0)

    def test_overlapping_parent_and_subdeck_with_different_note_types_no_false_unmapped(self):
        subdeck = self.col.decks.id("Mining::Extra")
        basic = self.col.models.by_name("Basic")
        self.settings.decks.append(DeckSync(
            deck_id=subdeck,
            deck_name="Mining::Extra",
            note_types={basic["id"]: NoteTypeMapping(
                mid=basic["id"], name="Basic", word_field="Front", reading_field="Back",
                template_ord=0, template_name="Card 1",
            )},
        ))
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        sub_note = self.col.new_note(basic)
        sub_note["Front"], sub_note["Back"] = "犬", "いぬ"
        self.col.add_note(sub_note, subdeck)
        self.make_review(sub_note.cards()[0].id)

        result = self.push()
        self.assertTrue(result.ok)
        self.assertEqual(self.jiten.all_sent_words(), ["犬", "猫"])
        self.assertEqual(result.unmapped_note_types, [])

    def test_unmapped_note_type_notice_warns_once_per_deck_and_type(self):
        from jiten_suite.sync.sync import (
            consume_new_unmapped_note_types,
            format_unmapped_note_types_notice,
        )

        # First time warns for Mining → Basic.
        fresh = consume_new_unmapped_note_types(self.store, "User 1", ["Mining → Basic (1 studied card)"])
        self.assertEqual(fresh, ["Mining → Basic (1 studied card)"])
        msg = format_unmapped_note_types_notice(fresh)
        self.assertIn("Note type not synced: Mining → Basic (1 studied card).", msg)
        self.assertIn("Decks to sync", msg)

        # Count growth (1 -> 2) does not warn again for the same deck + note type.
        self.assertEqual(
            consume_new_unmapped_note_types(self.store, "User 1", ["Mining → Basic (2 studied cards)"]),
            [],
        )

        # A different deck + note type warns once, and another profile is tracked independently.
        self.assertEqual(
            consume_new_unmapped_note_types(
                self.store,
                "User 1",
                ["Mining → Basic (2 studied cards)", "Core → Kanji (1 studied card)"],
            ),
            ["Core → Kanji (1 studied card)"],
        )
        self.assertEqual(
            consume_new_unmapped_note_types(self.store, "User 2", ["Mining → Basic (1 studied card)"]),
            ["Mining → Basic (1 studied card)"],
        )

    def test_empty_new_deck_does_not_auto_confirm_before_first_studied_card(self):
        cid = self.card_of(self.add_note("猫", "ねこ", self.mining)).id  # new card, not studied yet
        self.confirming()
        self.assertTrue(self.push().ok)
        self.assertEqual(self.asked, [])

        # Once a card is studied, preview MUST still be shown instead of silently auto-syncing.
        self.make_review(cid)
        self.assertTrue(self.runner.start(automatic=True))
        auto_result = self.results[-1]
        self.assertFalse(auto_result.ok)
        self.assertEqual(auto_result.error_kind, "confirm")
        self.assertTrue(self.push().ok)
        self.assertEqual(len(self.asked), 1)

    def test_session_token_change_stops_push_on_profile_switch(self):
        self.make_review(self.card_of(self.add_note("猫", "ねこ", self.mining)).id)
        gen = [1]
        self.runner.get_session_token = lambda: gen[0]
        orig_resolve = self.jiten.resolve_words

        def switch_during_resolve(pairs, parse_words):
            gen[0] = 2  # simulates profile switch while network request was in flight
            return orig_resolve(pairs, parse_words)

        self.jiten.resolve_words = switch_during_resolve
        result = self.push()
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "stopped")
        self.assertEqual(self.jiten.requests, [])

    def test_card_suspended_between_scan_and_build_chunk_is_not_recorded_as_active(self):
        cid = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        self.make_review(cid)
        orig_resolve = self.jiten.resolve_words

        def suspend_during_resolve(pairs, parse_words):
            self.col.db.execute("update cards set queue = -1 where id = ?", cid)
            return orig_resolve(pairs, parse_words)

        self.jiten.resolve_words = suspend_during_resolve
        first = self.push()
        self.assertTrue(first.ok)
        self.assertEqual(first.cards_sent, 0)
        self.assertNotIn(cid, self.store.load(self.runner_key()))

        # Unsuspending restores the original active signature, so the next sync must still send it.
        self.jiten.resolve_words = orig_resolve
        self.col.db.execute("update cards set queue = 2 where id = ?", cid)
        second = self.push()
        self.assertTrue(second.ok)
        self.assertEqual(second.cards_sent, 1)

    def test_adding_unstudied_deck_b_does_not_block_deck_a_or_preconfirm_deck_b(self):
        # Confirm and sync Deck A (self.mining).
        cat_cid = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        self.make_review(cat_cid)
        self.confirming()
        self.assertTrue(self.push().ok)
        self.assertEqual(len(self.asked), 1)

        # Add Deck B (self.other) with only a New (unstudied) card.
        dog_cid = self.card_of(self.add_note("犬", "いぬ", self.other)).id
        self.settings.decks.append(DeckSync(deck_id=self.other, deck_name="Other", note_types={
            self.model["id"]: NoteTypeMapping(mid=self.model["id"], name=self.model["name"], word_field="Front",
                                              reading_field="Back", template_ord=0, template_name="Recognition"),
        }))

        # Reviewing Deck A must STILL auto-sync cleanly without being blocked by unstudied Deck B.
        self.add_revlog(cat_cid, self.now_ms + 5000, ease=3, rtype=1)
        self.assertTrue(self.runner.start(automatic=True))
        self.assertTrue(self.results[-1].ok)
        self.assertEqual(self.results[-1].cards_sent, 1)

        # Later, once Deck B gets a studied card, Deck B MUST still require preview confirmation!
        self.make_review(dog_cid)
        self.assertTrue(self.runner.start(automatic=True))
        self.assertEqual(self.results[-1].error_kind, "confirm")
        self.assertTrue(self.push().ok)
        self.assertEqual(len(self.asked), 2)

    def test_new_deck_with_only_duplicates_does_not_block_automatic_sync(self):
        cat_a = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        dog_a = self.card_of(self.add_note("犬", "いぬ", self.mining)).id
        for cid in (cat_a, dog_a):
            self.make_review(cid)
        self.confirming()
        self.assertTrue(self.push().ok)

        cat_b = self.card_of(self.add_note("猫", "ねこ", self.other)).id
        dog_b = self.card_of(self.add_note("犬", "いぬ", self.other)).id
        bird_b = self.card_of(self.add_note("鳥", "とり", self.other)).id
        self.make_review(cat_b, reviews_ago_days=(5,))
        self.settings.decks.append(DeckSync(deck_id=self.other, deck_name="Other", note_types={
            self.model["id"]: NoteTypeMapping(mid=self.model["id"], name=self.model["name"], word_field="Front",
                                              reading_field="Back", template_ord=0, template_name="Recognition"),
        }))

        def automatic():
            self.runner.start(automatic=True)
            return self.results[-1]

        self.assertTrue(automatic().ok)
        # Reviewing a duplicate again, or studying another one for the first time, doesn't block it either.
        self.add_revlog(cat_b, self.now_ms + 1000)
        self.add_revlog(cat_a, self.now_ms + 1500)
        result = automatic()
        self.assertTrue(result.ok)
        self.assertEqual(result.cards_sent, 1)
        self.make_review(dog_b, reviews_ago_days=(5,))
        self.assertTrue(automatic().ok)
        self.assertEqual(len(self.asked), 1)

        # A word of its own still needs a preview, and isn't sent to Jiten for matching before that.
        self.make_review(bird_b)
        self.assertEqual(automatic().error_kind, "confirm")
        self.assertNotIn("鳥", [word for call in self.jiten.resolve_calls for word, _ in call])
        self.assertTrue(self.push().ok)
        self.assertEqual(len(self.asked), 2)

    def test_cancelling_preview_preserves_previous_last_sync_meta(self):
        cat_cid = self.card_of(self.add_note("猫", "ねこ", self.mining)).id
        self.make_review(cat_cid)
        self.confirming(answer=True)
        first = self.push()
        self.assertTrue(first.ok)
        prev_meta = self.store.get_meta("User 1")
        self.assertTrue(prev_meta["ok"])
        self.assertEqual(prev_meta["cards_sent"], 1)

        # Add a second deck and cancel its preview. Last Sync must stay at the previous real sync.
        dog_cid = self.card_of(self.add_note("犬", "いぬ", self.other)).id
        self.make_review(dog_cid)
        self.settings.decks.append(DeckSync(deck_id=self.other, deck_name="Other", note_types={
            self.model["id"]: NoteTypeMapping(mid=self.model["id"], name=self.model["name"], word_field="Front",
                                              reading_field="Back", template_ord=0, template_name="Recognition"),
        }))
        self.confirming(answer=False)
        cancelled = self.push()
        self.assertEqual(cancelled.error_kind, "cancelled")
        self.assertEqual(self.store.get_meta("User 1"), prev_meta)

    def test_embedded_jiten_ids_skip_resolve_preserve_homographs_and_send_ids(self):
        c1 = self.card_of(self.add_note("はし", "はし<!-- jiten:1001:1 -->", self.mining)).id
        c2 = self.card_of(self.add_note("はし", "はし<!-- jiten:1002:2 -->", self.mining)).id
        self.make_review(c1)
        self.make_review(c2)

        self.confirming(answer=True)
        result = self.push()
        self.assertTrue(result.ok)
        self.assertEqual(self.jiten.resolve_calls, [])
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.asked[0].cards_to_send, 2)
        self.assertEqual(self.asked[0].unmatched, 0)
        self.assertEqual(result.cards_sent, 2)

        sent_cards = [entry["Card"] for req in self.jiten.requests for entry in req["entries"]]
        by_id = {(c["WordId"], c["ReadingIndex"]): c for c in sent_cards}
        self.assertEqual(set(by_id.keys()), {(1001, 1), (1002, 2)})
        self.assertEqual(by_id[(1001, 1)]["Word"], "はし")
        self.assertEqual(by_id[(1002, 2)]["Word"], "はし")
        self.assertEqual(self.store.load_owners(self.runner_key()), {(1001, 1): c1, (1002, 2): c2})

        # A non-embedded duplicate resolving to (1001, 1) hits resolve_words and folds under c1's ownership.
        c3 = self.card_of(self.add_note("はし", "はし", self.mining)).id
        self.make_review(c3)
        self.jiten.ids[("はし", "はし")] = (1001, 1)
        second = self.push()
        self.assertTrue(second.ok)
        self.assertEqual(self.jiten.resolve_calls, [[("はし", "はし")]])
        self.assertEqual(second.cards_sent, 0)
        self.assertEqual(second.shared_cards, 1)
        self.assertEqual(self.store.load_owners(self.runner_key())[(1001, 1)], c1)

    def test_preview_newest_reviews_matches_same_second_shift(self):
        from jiten_suite.sync import collect, mapping

        card = self.card_of(self.add_note("猫", "ねこ", self.mining))
        cid = int(card.id)
        # Two rated reviews in the exact same epoch second (1_700_000_000.100 and .500).
        self.col.db.execute(
            "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
            " values (?, ?, -1, 1, 0, 0, 2500, 1000, 0), (?, ?, -1, 3, 1, 0, 2500, 1000, 0)",
            1_700_000_000_100,
            cid,
            1_700_000_000_500,
            cid,
        )
        preview_ts = collect.newest_reviews(self.col, [cid])[cid]
        expected_ts = mapping.review_times(
            [
                mapping.RevlogRow(id=1_700_000_000_100, ease=1, time=1000, type=0),
                mapping.RevlogRow(id=1_700_000_000_500, ease=3, time=1000, type=0),
            ]
        )[-1]
        self.assertEqual(preview_ts, expected_ts)
        self.assertEqual(preview_ts, 1_700_000_001.0)

    def test_running_sync_stops_between_batches_if_disabled_or_key_removed(self):
        for word in ("猫", "犬", "鳥"):
            self.make_review(self.card_of(self.add_note(word, "x", self.mining)).id)
        original = sync_module.MAX_REQUEST_BYTES
        sync_module.MAX_REQUEST_BYTES = 1
        real_import = self.jiten.import_cards

        def import_and_disable(entries, parse_words, **kwargs):
            res = real_import(entries, parse_words, **kwargs)
            self.settings.sync_enabled = False
            self.settings.api_key = ""
            return res

        self.jiten.import_cards = import_and_disable
        try:
            result = self.push()
            self.assertFalse(result.ok)
            self.assertEqual(result.error_kind, "stopped")
            self.assertEqual(len(self.jiten.requests), 1)
            self.assertEqual(result.cards_sent, 1)
        finally:
            sync_module.MAX_REQUEST_BYTES = original

    def test_sync_skips_card_moved_or_edited_after_preview(self):
        note = self.add_note("猫", "ねこ", self.mining)
        cid = self.card_of(note).id
        self.make_review(cid)

        def confirm_and_mutate(_preview, on_proceed, _on_cancel):
            live = self.col.get_note(note.id)
            live["Front"] = "犬"
            self.col.update_note(live)
            self.col.set_deck([cid], self.other)
            on_proceed()

        self.runner.confirm = confirm_and_mutate
        result = self.push()
        self.assertTrue(result.ok)
        self.assertEqual(result.cards_sent, 0)
        self.assertEqual(self.jiten.requests, [])

    def test_toolbar_sync_highlight_helpers(self):
        from jiten_suite import addon

        self.assertIn(
            'class="hitem normal-sync"',
            addon._add_normal_sync_class('<a class=hitem id="jiten_sync">Jiten Sync</a>'),
        )
        self.assertIn(
            'class="hitem normal-sync"',
            addon._add_normal_sync_class('<a class="hitem" id="jiten_sync">Jiten Sync</a>'),
        )

        orig_dirty = addon._sync_dirty
        orig_runner = addon._runner
        try:
            addon._sync_dirty = False
            addon._runner = None
            self.assertFalse(addon._jiten_sync_pending(self.settings))
            addon._sync_dirty = True
            self.assertTrue(addon._jiten_sync_pending(self.settings))
            # Disabled sync never highlights even when dirty.
            disabled = Settings(api_key=self.settings.api_key, decks=self.settings.decks, sync_enabled=False)
            self.assertFalse(addon._jiten_sync_pending(disabled))
        finally:
            addon._sync_dirty = orig_dirty
            addon._runner = orig_runner

    def test_sync_dirty_gen_preserves_pending_highlight_when_answered_mid_sync(self):
        from jiten_suite import addon
        from jiten_suite.sync.sync import PushResult

        orig_dirty = addon._sync_dirty
        orig_gen = addon._sync_dirty_gen
        orig_auto = addon._auto
        orig_mw = addon._mw
        orig_runner = addon._runner
        try:
            addon._auto = None
            addon._runner = None
            addon._mw = type("_Mw", (), {"pm": type("_Pm", (), {"name": "Main"})(), "col": None, "toolbar": None})()
            addon._sync_dirty = True
            addon._sync_dirty_gen = 5

            # Older sync scanned at gen=5; user answers another card mid-upload -> gen becomes 6.
            addon._sync_dirty_gen = 6
            addon._on_finished(PushResult(ok=True, automatic=True, profile_name="Main", scan_dirty_gen=5))
            self.assertTrue(addon._sync_dirty)

            # Next sync scans at gen=6 and finishes -> clears _sync_dirty.
            addon._on_finished(PushResult(ok=True, automatic=True, profile_name="Main", scan_dirty_gen=6))
            self.assertFalse(addon._sync_dirty)
        finally:
            addon._sync_dirty = orig_dirty
            addon._sync_dirty_gen = orig_gen
            addon._auto = orig_auto
            addon._mw = orig_mw
            addon._runner = orig_runner

    def test_auto_sync_toast_waits_for_anki_sync_toast_grace_window(self):
        import time as _time
        from unittest.mock import patch
        from jiten_suite import addon

        orig_last = addon._last_anki_sync_finished
        orig_gen = addon._profile_gen
        shown: list[tuple[str, int]] = []
        scheduled: list[tuple[int, object]] = []
        try:
            addon._profile_gen = 3
            addon._last_anki_sync_finished = 100.0
            with (
                patch.object(addon.time, "monotonic", return_value=100.3),
                patch.object(addon, "_tip", side_effect=lambda t, p: shown.append((t, p))),
                patch.object(addon, "_schedule", side_effect=lambda ms, fn: scheduled.append((ms, fn))),
            ):
                addon._tip_after_anki_sync("Sent 2 cards to Jiten.", 5000)
                self.assertEqual(shown, [])
                self.assertEqual(len(scheduled), 1)
                self.assertGreaterEqual(scheduled[0][0], 1600)
                self.assertLessEqual(scheduled[0][0], 1800)
                # Fires when timer elapses on same profile.
                scheduled[0][1]()
                self.assertEqual(shown, [("Sent 2 cards to Jiten.", 5000)])

            # After the grace window passes, toast shows immediately without scheduling.
            shown.clear()
            scheduled.clear()
            with (
                patch.object(addon.time, "monotonic", return_value=103.0),
                patch.object(addon, "_tip", side_effect=lambda t, p: shown.append((t, p))),
                patch.object(addon, "_schedule", side_effect=lambda ms, fn: scheduled.append((ms, fn))),
            ):
                addon._tip_after_anki_sync("Sent 2 cards to Jiten.", 5000)
                self.assertEqual(scheduled, [])
                self.assertEqual(shown, [("Sent 2 cards to Jiten.", 5000)])
        finally:
            addon._last_anki_sync_finished = orig_last
            addon._profile_gen = orig_gen

    def test_undoing_deck_deletion_restores_its_sync_setup(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from jiten_suite import addon

        keep = int(self.col.decks.id("Undo Keep"))
        gone = int(self.col.decks.id("Undo Gone"))
        original = [DeckSync(deck_id=gone, deck_name="Undo Gone"), DeckSync(deck_id=keep, deck_name="Undo Keep")]
        current = [Settings(decks=list(original))]

        def save(settings, *, clear_backoff=True):
            current[0] = settings

        mw = SimpleNamespace(col=self.col, isEnabled=lambda: True)
        with (
            patch.object(addon, "_mw", mw),
            patch.object(addon, "_uninstalling", False),
            patch.object(addon, "_importer", None),
            patch.object(addon, "_deck_tools", None),
            patch.object(addon, "_pruned_sync_decks", []),
            patch.object(addon, "load_settings", side_effect=lambda: Settings(decks=list(current[0].decks))),
            patch.object(addon, "save_settings", side_effect=save),
        ):
            self.col.decks.remove([gone])
            self.assertEqual(addon._prune_missing_sync_decks(), ["Undo Gone"])
            self.assertEqual([d.deck_id for d in current[0].decks], [keep])
            # An unrelated undo changes nothing.
            addon._on_undo(SimpleNamespace())
            self.assertEqual([d.deck_id for d in current[0].decks], [keep])

            addon._on_undo(self.col.undo())
            self.assertEqual(current[0].decks, original)
            self.assertEqual(addon._pruned_sync_decks, [])

            # A setup the user made in the meantime wins over the remembered one.
            self.col.decks.remove([gone])
            addon._prune_missing_sync_decks()
            newer = DeckSync(deck_id=gone, deck_name="Set up again")
            current[0] = Settings(decks=[newer])
            addon._on_undo(self.col.undo())
            self.assertEqual(current[0].decks, [newer])

    def test_one_failing_module_does_not_stop_the_others(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        from jiten_suite import addon

        broken = MagicMock()
        for name in ("on_state_change", "on_undo", "on_operation_did_execute", "on_anki_sync_finished", "on_deck_imported"):
            getattr(broken, name).side_effect = RuntimeError("broken module")
        tools = MagicMock()
        mw = SimpleNamespace(col=self.col, isEnabled=lambda: True)
        with (
            patch.object(addon, "_mw", mw),
            patch.object(addon, "_uninstalling", False),
            patch.object(addon, "_auto", None),
            patch.object(addon, "_card_info", None),
            patch.object(addon, "_coverage", broken),
            patch.object(addon, "_importer", broken),
            patch.object(addon, "_deck_tools", tools),
            patch.object(addon, "_last_anki_sync_finished", 0.0),
            patch.object(addon.traceback, "print_exc") as logged,
        ):
            addon._on_state_change("review", "overview")
            addon._on_undo(None)
            addon._on_operation_did_execute(None, None)
            addon._on_anki_sync_finished()
            addon._on_deck_imported(None)
        self.assertEqual(logged.call_count, 6)
        tools.on_state_change.assert_called_once()
        tools.on_undo.assert_called_once()
        tools.on_operation_did_execute.assert_called_once()
        tools.on_anki_sync_finished.assert_called_once()
        tools.invalidate_duplicate_index.assert_called_once()


if __name__ == "__main__":
    unittest.main()
