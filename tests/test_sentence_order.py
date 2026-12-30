"""Unit tests for ordering New cards by unknown words in their own sentence."""

import math
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from jiten_suite.client import JitenClient, JitenError
from jiten_suite.deck_tools.sentence_order import (
    SentenceCheckStopped,
    SentenceProgress,
    SentenceWords,
    collect_sentence_cards,
    find_unknown_words,
    list_note_fields,
    order_sentences,
    sentence_from_field,
)
from jiten_suite.settings import Settings
from jiten_suite.sync.snapshot import SnapshotStore

try:
    from anki.collection import Collection
    from jiten_suite.deck_tools.controller import DeckToolsController
except Exception:  # pragma: no cover
    Collection = DeckToolsController = None


def _sentence(**unknown):
    return SentenceWords(parsed=True, unknown={(int(k[1:]), 0): rank for k, rank in unknown.items()})


class SentenceOrderTests(unittest.TestCase):
    def _order(self, sentences):
        return [(p.index, p.unknown_count) for p in order_sentences(sentences)]

    def test_fewest_unknown_first_and_unparsed_last(self):
        items = [_sentence(w1=5, w2=6), SentenceWords(), _sentence(w3=9), _sentence()]
        self.assertEqual(self._order(items), [(3, 0), (2, 1), (0, 2), (1, None)])

    def test_ties_use_common_words_then_current_order(self):
        items = [_sentence(w1=900), _sentence(w2=20), _sentence(w3=0), _sentence(w4=900)]
        self.assertEqual([i for i, _ in self._order(items)], [1, 0, 3, 2])  # Unranked words come last.

    def test_sentences_without_unknown_words_go_by_their_rarest_word(self):
        def word(word_id, rank, state, types=("noun",)):
            return {"wordId": word_id, "readingIndex": 0, "partsOfSpeech": list(types), "knownState": [state],
                    "frequencyRank": rank, "spelling": str(word_id)}

        vocab = [word(1, 900, 2), word(2, 20, 2), word(3, 0, 2), word(4, 300, 0), word(5, 99_999, 2, ["particle"])]
        sentences = {"猫": [3], "犬": [1, 2], "鳥": [2, 5], "魚": [2, 4], "牛": [4], "馬": [5]}
        client = SimpleNamespace(parse_sentences=lambda batch: {"vocabulary": vocab, "tokens": [
            [{"wordId": w, "readingIndex": 0} for w in sentences[text]] for text in batch]})
        found = find_unknown_words(client, sentences)
        names = list(sentences)
        places = order_sentences([found[name] for name in names])
        # 魚 needs word 4 (rank 300). 牛 then has nothing unknown left.
        self.assertEqual([(names[p.index], p.unknown_count) for p in places],
                         [("馬", 0), ("鳥", 0), ("犬", 0), ("猫", 0), ("魚", 1), ("牛", 0)])

    def test_words_from_earlier_cards_count_as_known(self):
        items = [_sentence(w1=10, w2=20), _sentence(w1=10), _sentence(w3=500)]
        self.assertEqual(self._order(items), [(1, 1), (0, 1), (2, 1)])

    def test_forms_count_separately_but_kanji_covers_kana(self):
        def sentence(**forms):
            forms = {(7, int(k[1:])): text for k, text in forms.items()}
            return SentenceWords(parsed=True, unknown=dict.fromkeys(forms, 1), spellings=forms)

        kanji, kana = sentence(r0="食べる"), sentence(r1="たべる")
        self.assertEqual(self._order([sentence(r0="食べる", r1="たべる")]), [(0, 2)])
        self.assertEqual(self._order([kanji, kana]), [(0, 1), (1, 0)])
        self.assertEqual(self._order([kana, kanji]), [(0, 1), (1, 1)])

    def test_every_card_appears_once(self):
        items = [_sentence(**{f"w{(i * j) % 40 + 1}": i for j in range(1, i % 6 + 1)}) for i in range(300)]
        self.assertEqual(sorted(i for i, _ in self._order(items)), list(range(300)))

    def test_names_particles_and_known_words_do_not_count(self):
        def word(word_id, types, state=0):
            return {"wordId": word_id, "readingIndex": 0, "partsOfSpeech": types, "knownState": [state],
                    "frequencyRank": word_id, "spelling": str(word_id)}

        vocab = [word(1, ["noun"]), word(2, ["particle", "noun"]), word(5_000_001, ["place name"]),
                 word(3, ["noun"], 6), word(8_000_001, ["noun"]), word(4, ["noun"], 7)]
        client = SimpleNamespace(parse_sentences=lambda batch: {
            "vocabulary": vocab, "tokens": [[{"wordId": w["wordId"], "readingIndex": 0} for w in vocab] for _ in batch]})
        found = find_unknown_words(client, ["猫", "", "abc", "猫"])
        self.assertEqual(list(found), ["猫"])
        self.assertEqual(set(found["猫"].unknown), {(1, 0), (8_000_001, 0), (4, 0)})  # Suspended words are still unknown.

    def test_sentence_cleanup(self):
        for raw, expected in (
            ("<b>猫</b>が<br>好き[sound:a.mp3]", "猫が 好き"),
            (" 猫[ねこ]が 塀[へい]を 越[こ]えた。", "猫が塀を越えた。"),
            ("<ruby>猫<rt>ねこ</rt></ruby>がいる&nbsp;", "猫がいる"),
            ("彼は<span style='color:red'>学</span>校に行く<!-- jiten:1:0 -->", "彼は学校に行く"),
            ("{{c1::学校::場所}}に行く", "学校に行く"),
            ("{{c1::<b>{{c2::学校::場所}}</b>に::hint}}{{c3::行く}}", "学校に行く"),
            ("{{c1:: 学校[がっこう]}}に 行[い]く", "学校に行く"),
            ("[笑] Tシャツ が 好き", "Tシャツ が 好き"),
            ("猫[1] が 好き", "猫 が 好き"),
            ("猫[ネコ]が 好[す]き", "猫が好き"),
            (None, ""),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(sentence_from_field(raw), expected)

    def test_waits_for_the_parser_limit_and_stops_when_unwanted(self):
        replies = [JitenError("rate_limited", "slow down", 429, 2), {"vocabulary": [], "tokens": [[]]}]

        def parse(_batch):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        client = SimpleNamespace(parse_sentences=parse)
        with patch("jiten_suite.deck_tools.sentence_order.time.sleep") as sleep:
            self.assertEqual(list(find_unknown_words(client, ["猫"])), ["猫"])
            self.assertEqual(sleep.call_count, 2)

            replies[:] = [JitenError("rate_limited", "slow down", 429, 60)]
            answers = iter([False, False, True])
            with self.assertRaises(SentenceCheckStopped):
                find_unknown_words(client, ["猫"], stopped=lambda: next(answers))

            replies[:] = [JitenError("rate_limited", "come back tomorrow", 429, 5000)]
            with self.assertRaises(JitenError):
                find_unknown_words(client, ["猫"])

    def test_progress_predicts_the_wait_for_the_parser_limit(self):
        now, left, window = [1000.0], [200_000], [1000.0]
        progress, estimates, waits = SentenceProgress(), [], []

        def parse(batch):  # Jiten's own rule: 200,000 characters, then nothing until a minute after the first request.
            if now[0] - window[0] >= 60:
                left[0], window[0] = 200_000, now[0]
            estimates.append((now[0], progress.seconds_left()))
            size = sum(map(len, batch))
            if size > left[0]:
                raise JitenError("rate_limited", "slow down", 429, math.ceil(window[0] + 60 - now[0]))
            left[0] -= size
            now[0] += 0.5
            return {"vocabulary": [], "tokens": [[] for _ in batch]}

        def sleep(seconds):
            waits.append(progress.wait_left())
            now[0] += seconds

        sentences = [f"{i:05d}" + "猫" * 20 for i in range(20_000)]
        with patch("jiten_suite.deck_tools.sentence_order.time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)):
            find_unknown_words(SimpleNamespace(parse_sentences=parse), sentences, progress=progress)
        self.assertEqual((progress.checked, progress.total, progress.chars_left), (20_000, 20_000, 0))
        self.assertEqual(estimates[0][1], 120)
        self.assertEqual(waits[0], 55)
        last_wait_over = window[0]
        for at, estimate in estimates:
            self.assertAlmostEqual(estimate, max(0, last_wait_over - at), delta=1)

        small = SentenceProgress()
        client = SimpleNamespace(parse_sentences=lambda batch: {"vocabulary": [], "tokens": [[] for _ in batch]})
        find_unknown_words(client, ["猫"], progress=small)
        self.assertEqual((small.seconds_left(), small.wait_left()), (0, 0))


@unittest.skipIf(Collection is None, "anki/aqt not installed")
class SentenceReorderTests(unittest.TestCase):
    """Reorders a real collection against a fake parser: each kanji is a word, and 人 and 日 are known."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.col = Collection(os.path.join(self._tmp.name, "col.anki2"))
        self.addCleanup(self.col.close)
        self.did = int(self.col.decks.id("Mining"))
        self.settings = Settings(api_base="http://localhost:5000", api_key="ak_test", setup_done=True)
        self.requests = []
        self.ctrl = DeckToolsController(
            mw=SimpleNamespace(col=self.col, reset=lambda: None),
            store=None,
            get_settings=lambda: self.settings,
            save_settings=lambda _s: None,
            get_profile_name=lambda: "User 1",
            get_profile_gen=lambda: 1,
            anki_closing=lambda: False,
            open_settings=lambda: None,
            notify=lambda *_a: None,
            run_background=self._run,
        )

    @staticmethod
    def _run(work, ok, fail):
        try:
            result = work()
        except Exception as error:
            return fail(error)
        ok(result)

    def _note_type(self, name, fields, templates=1):
        model = self.col.models.new(name)
        for field in fields:
            self.col.models.add_field(model, self.col.models.new_field(field))
        for i in range(templates):
            template = self.col.models.new_template(f"Card {i + 1}")
            template["qfmt"] = f"{i} {{{{{fields[0]}}}}}"
            self.col.models.add_template(model, template)
        self.col.models.add(model)
        return self.col.models.by_name(name)

    def _add(self, model, *values):
        note = self.col.new_note(model)
        note.fields = list(values)
        self.col.add_note(note, self.did)
        return [card.id for card in note.cards()]

    def _parse(self, batch):
        self.requests.append(batch)
        kanji = sorted({c for text in batch for c in text if "一" <= c <= "鿿"})
        return {
            "vocabulary": [{"wordId": ord(c), "readingIndex": 0, "spelling": c, "partsOfSpeech": ["noun"],
                            "knownState": [2 if c in "人日" else 0], "frequencyRank": ord(c)} for c in kanji],
            "tokens": [[{"wordId": ord(c), "readingIndex": 0} for c in text if c in kanji] for text in batch],
        }

    def _preview(self, field="Sentence"):
        out = []
        with patch.object(JitenClient, "parse_sentences", lambda _c, batch: self._parse(batch)):
            self.ctrl._run_reorder_preview(self.did, True, f"sentence:{field}", "", lambda ok, plan: out.append((ok, plan)))
        self.assertEqual(len(out), 1)
        return out[0]

    def _order(self):
        return self.col.db.list("select id from cards where type = 0 order by due, id")

    def test_preview_apply_and_undo(self):
        model = self._note_type("Mined", ["Word", "Sentence"], templates=2)
        hard = self._add(model, "a", "猫と犬と鳥")
        none = self._add(model, "b", "")
        easy = self._add(model, "c", "人の日")
        one = self._add(model, "d", "<b>猫</b>の日[sound:x.mp3]")
        before = self._order()

        ok, plan = self._preview()
        self.assertTrue(ok, plan)
        self.assertEqual([item.card_id for item in plan.ordered], easy + one + hard + none)
        self.assertEqual([item.detail for item in plan.ordered[::2]],
                         ["i+0", "i+1: 猫", "i+2: 犬、鳥", "empty field"])
        self.assertEqual(plan.summary, "As you reach each card: i+0: 2 · i+1: 2 · i+2 or more: 2 · Not sorted: 2 (empty field)")
        self.assertEqual(self._order(), before)  # A preview changes nothing.

        self.assertEqual(self.ctrl._apply_reorder_plan(plan).repositioned_count, 8)
        self.assertEqual(self._order(), easy + one + hard + none)
        self.col.undo()
        self.assertEqual(self._order(), before)

    def test_cards_that_cannot_be_sorted_say_why(self):
        model = self._note_type("Mined", ["Key", "Word", "Sentence"])
        other = self._note_type("Other", ["Word", "Example"])
        cards = [
            self._add(model, "1", "飛蝗", "ばった。"),
            self._add(model, "2", "<b>空欄</b>", '<img src="a.jpg">[sound:a.mp3]'),
            self._add(model, "3", "apple", ""),
            self._add(model, "4", "林檎", "I ate 100."),
            self._add(model, "5", "長文", "猫" * 1001),
            self._add(other, "別", "猫がいる"),
        ]
        easy = self._add(model, "6", "人", "人")
        ok, plan = self._preview()
        self.assertTrue(ok, plan)
        self.assertEqual([item.card_id for item in plan.ordered], easy + sum(cards, []))
        self.assertEqual([(item.word[:12], item.detail) for item in plan.ordered], [
            ("人", "i+0"),
            ("ばった。", "no words found by Jiten"),
            ("空欄", "empty field"),
            ("3", "empty field"),
            ("I ate 100.", "no Japanese"),
            ("猫" * 12, "too long"),
            ("別", 'no "Sentence" field'),
        ])
        self.assertTrue(plan.summary.endswith(
            "i+2 or more: 0 · Not sorted: 6 (2 empty field, 1 no words found by Jiten, 1 no Japanese, 1 too long, "
            '1 no "Sentence" field)'), plan.summary)
        self.assertEqual(plan.unmatched_reasons, {
            "empty field": 2, "no words found by Jiten": 1, "no Japanese": 1, "too long": 1, 'no "Sentence" field': 1})
        self.assertEqual(sorted(self.requests[0]), ["ばった。", "人"])  # Labels and unusable text are never sent.

    def test_preview_explains_a_start_without_i_plus_one_sentences(self):
        model = self._note_type("Mined", ["Word", "Sentence"])
        self._add(model, "a", "猫と犬と鳥")
        self._add(model, "b", "猫と犬")
        _ok, plan = self._preview()
        self.assertEqual([item.detail for item in plan.ordered], ["i+2: 猫、犬", "i+1: 鳥"])
        self.assertIn("\nNo i+1 sentences yet", plan.summary)

        self._add(model, "c", "猫")
        _ok, plan = self._preview()
        self.assertNotIn("No i+1 sentences yet", plan.summary)

    def test_changing_the_options_stops_sending_sentences(self):
        model = self._note_type("Mined", ["Word", "Sentence"])
        for text in ("猫", "犬", "鳥"):
            self._add(model, text, text)

        def parse(_client, batch):
            self.ctrl._cancel_reorder_preview()
            return self._parse(batch)

        out = []
        with patch.object(JitenClient, "parse_sentences", parse), \
                patch("jiten_suite.deck_tools.sentence_order.PARSE_BATCH_CHARS", 1):
            self.ctrl._run_reorder_preview(self.did, True, "sentence:Sentence", "", lambda *args: out.append(args))
        self.assertEqual(self.requests, [["猫"]])
        self.assertEqual(out, [])

    def test_changing_the_account_stops_sending_sentences(self):
        model = self._note_type("Mined", ["Word", "Sentence"])
        for text in ("猫", "犬", "鳥"):
            self._add(model, text, text)
        old = self.settings
        for change in ("another sound setting", "another key"):
            with self.subTest(change):
                self.requests.clear()
                new = Settings(api_base=old.api_base, setup_done=True, api_key="ak_other" if "key" in change else old.api_key)
                self.ctrl._dialog = Mock()
                self.ctrl._reorder_dialog = Mock(account_changed=Mock(side_effect=self.ctrl._cancel_reorder_preview))

                def parse(_client, batch):
                    if not self.requests:
                        self.ctrl.on_settings_saved(old, new)
                    return self._parse(batch)

                out = []
                with patch.object(JitenClient, "parse_sentences", parse), \
                        patch("jiten_suite.deck_tools.sentence_order.PARSE_BATCH_CHARS", 1):
                    self.ctrl._run_reorder_preview(self.did, True, "sentence:Sentence", "", lambda *args: out.append(args))
                stopped = change == "another key"
                self.assertEqual(len(self.requests), 1 if stopped else 3)
                self.assertEqual(len(out), 0 if stopped else 1)
                self.assertEqual(self.ctrl._dialog._invalidate_plan.called, stopped)
        self.ctrl._dialog = self.ctrl._reorder_dialog = None

    def test_custom_lists_from_the_old_account_are_dropped(self):
        old, new = self.settings, Settings(api_base=self.settings.api_base, api_key="ak_other", setup_done=True)
        out = []

        def fetch(_client):
            self.settings = new  # The account changes while the lists load.
            return ["old list"]

        with patch.object(JitenClient, "custom_frequency_lists", fetch):
            self.ctrl._fetch_custom_lists(lambda *args: out.append(args))
        self.assertEqual(out, [])
        self.assertIsNone(self.ctrl._custom_lists_cache)
        self.settings = old

    def test_sentence_field_is_saved_per_deck_and_profile(self):
        path = os.path.join(self._tmp.name, "state.sqlite")
        self.assertEqual(self.ctrl._saved_sentence_field(1), "")  # No store.
        self.ctrl.store = SnapshotStore(path)
        self.ctrl._save_sentence_field(1, "Sentence")
        self.ctrl._save_sentence_field(2, "Back")
        self.ctrl._save_sentence_field(2, "")
        self.ctrl.store = SnapshotStore(path)  # After a restart.
        self.assertEqual(self.ctrl._saved_sentence_field(1), "Sentence")
        self.assertEqual(self.ctrl._saved_sentence_field(2), "")
        self.ctrl.get_profile_name = lambda: "User 2"
        self.assertEqual(self.ctrl._saved_sentence_field(1), "")

    def test_sort_order_is_saved_per_profile(self):
        path = os.path.join(self._tmp.name, "state.sqlite")
        self.assertEqual(self.ctrl._saved_reorder_order(), {})  # No store.
        self.ctrl.store = SnapshotStore(path)
        self.ctrl._save_reorder_order("sort", "sentence")
        self.ctrl._save_reorder_order("source", "media:1")
        self.ctrl.store = SnapshotStore(path)  # After a restart.
        self.assertEqual(self.ctrl._saved_reorder_order(), {"sort": "sentence", "source": "media:1"})
        self.ctrl.get_profile_name = lambda: "User 2"
        self.assertEqual(self.ctrl._saved_reorder_order(), {})

    def test_preselects_the_sentence_field_only_when_it_is_certain(self):
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore

        self.ctrl.store = SnapshotStore(os.path.join(self._tmp.name, "state.sqlite"))
        self.ctrl.imported_store = ImportedDeckStore(self._tmp.name)
        jiten = self._note_type("Lapis (Jiten)", ["Expression", "Sentence"])
        mine = self._note_type("Mine", ["Word", "Sentence", "Example"])

        def add(deck_name, model, *values):
            self.did = int(self.col.decks.id(deck_name))
            self._add(model, *values)
            return self.did

        self.assertEqual(self.ctrl._sentence_field(self.did), "")  # No cards.
        imported = add("Imported", jiten, "a", "猫")
        self.assertEqual(self.ctrl._sentence_field(imported), "Sentence")

        # A field that's only called Sentence isn't certain, and neither is a link without a mapping.
        mapped = add("Mapped", mine, "b", "犬", "鳥")
        self.assertEqual(self.ctrl._sentence_field(mapped), "")
        self.ctrl.imported_store.record("User 1", ImportedDeckLink(mapped, 7, "Mapped"))
        self.assertEqual(self.ctrl._sentence_field(mapped), "")

        def link(field_map):
            self.ctrl.imported_store.record("User 1", ImportedDeckLink(
                mapped, 7, "Mapped", target_notetype_id=mine["id"], field_map=field_map))

        link({"Word": "Expression"})
        self.assertEqual(self.ctrl._sentence_field(mapped), "")
        link({"Word": "Expression", "Example": "Sentence"})
        self.assertEqual(self.ctrl._sentence_field(mapped), "Example")
        add("Mapped::Sub", mine, "c", "魚", "花")
        self.assertEqual(self.ctrl._sentence_field(mapped), "Example")

        # Mixed decks keep asking.
        add("Imported::Mine", mine, "d", "山", "川")
        self.assertEqual(self.ctrl._sentence_field(imported), "")

        # The user's own choice comes first.
        self.ctrl._save_sentence_field(mapped, "Word")
        self.assertEqual(self.ctrl._sentence_field(mapped), "Word")

    def test_only_new_cards_are_read(self):
        model = self._note_type("Mined", ["Word", "Sentence"])
        (studied,) = self._add(model, "a", "猫")
        self._add(model, "b", "犬")
        self.col.db.execute("update cards set type = 2, queue = 2, due = 9 where id = ?", studied)
        ok, plan = self._preview()
        self.assertTrue(ok, plan)
        self.assertEqual(self.requests, [["犬"]])
        self.assertNotIn(studied, [item.card_id for item in plan.ordered])

    def test_uses_only_the_chosen_field(self):
        self._add(self._note_type("A", ["Expression", "Example Sentence"]), "語", "猫")
        self._add(self._note_type("B", ["Front", "文"]), "語", "犬")
        self.assertEqual(sorted(list_note_fields(self.col, self.did)), sorted(["Expression", "Example Sentence", "Front", "文"]))
        self.assertEqual([c.sentence for c in collect_sentence_cards(self.col, self.did, "Example Sentence")[1]], ["猫", ""])
        self.assertEqual([c.sentence for c in collect_sentence_cards(self.col, self.did, "文")[1]], ["", "犬"])

    def test_needs_an_api_key_and_reports_errors(self):
        self._add(self._note_type("Mined", ["Word", "Sentence"]), "a", "猫")
        self.settings = Settings(api_base="http://localhost:5000", setup_done=True)
        self.assertEqual(self._preview(), (False, "Add a Jiten API key in Settings to sort by unknown words."))
        self.assertEqual(self.requests, [])
        self.settings = Settings(api_base="http://localhost:5000", api_key="ak_test", setup_done=True)
        with patch.object(self, "_parse", side_effect=JitenError("network", "Couldn't reach Jiten: offline")):
            self.assertEqual(self._preview(), (False, "Couldn't reach Jiten: offline"))


if __name__ == "__main__":
    unittest.main()
