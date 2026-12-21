import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from jiten_suite.sync.snapshot import SnapshotStore, changed_cards, content_hash, profile_key, signature


class SignatureTests(unittest.TestCase):
    def test_every_part_changes_the_signature(self):
        base = signature(3, 999, "a", "fp", "c")
        self.assertNotEqual(base, signature(4, 999, "a", "fp", "c"))   # an older review synced in
        self.assertNotEqual(base, signature(3, 1000, "a", "fp", "c"))
        self.assertNotEqual(base, signature(3, 999, "s", "fp", "c"))
        self.assertNotEqual(base, signature(3, 999, "a", "fp2", "c"))
        self.assertNotEqual(base, signature(3, 999, "a", "fp", "c2"))

    def test_no_reviews(self):
        self.assertEqual(signature(0, None, "n", "x", "y"), "0:0:n:x:y")

    def test_content_hash(self):
        self.assertEqual(content_hash("猫", "ねこ"), content_hash("猫", "ねこ"))
        self.assertNotEqual(content_hash("猫", "ねこ"), content_hash("子猫", "ねこ"))
        self.assertNotEqual(content_hash("猫", "ねこ"), content_hash("猫", "びょう"))
        # The separator keeps "ab"+"c" and "a"+"bc" apart.
        self.assertNotEqual(content_hash("ab", "c"), content_hash("a", "bc"))
        # Embedded ID leaves non-embedded hashes unchanged and distinguishes different IDs.
        self.assertEqual(content_hash("猫", "ねこ"), content_hash("猫", "ねこ", None))
        self.assertNotEqual(content_hash("猫", "ねこ"), content_hash("猫", "ねこ", (100, 0)))
        self.assertNotEqual(content_hash("猫", "ねこ", (100, 0)), content_hash("猫", "ねこ", (100, 1)))


class ChangedCardsTests(unittest.TestCase):
    def test_new_and_changed_cards(self):
        current = {1: "a", 2: "b", 3: "c"}
        previous = {1: "a", 2: "old", 9: "gone"}
        self.assertEqual(changed_cards(current, previous), [2, 3])

    def test_nothing_changed(self):
        self.assertEqual(changed_cards({1: "a"}, {1: "a"}), [])


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = SnapshotStore(os.path.join(self.dir.name, "nested", "state.sqlite"))

    def tearDown(self):
        self.dir.cleanup()

    def test_record_load_update(self):
        self.store.record("p", {1: "a", 2: "b"})
        self.store.record("p", {2: "c"})
        self.assertEqual(self.store.load("p"), {1: "a", 2: "c"})

    def test_profiles_are_separate(self):
        self.store.record(profile_key("User 1", "https://api.jiten.moe", "u1"), {1: "a"})
        self.assertEqual(self.store.load(profile_key("User 1", "https://api.jiten.moe", "u2")), {})
        self.assertEqual(self.store.load(profile_key("User 1", "http://localhost:5000", "u1")), {})

    def test_forget_and_clear(self):
        self.store.record("p", {1: "a", 2: "b", 3: "c"})
        self.store.forget("p", [2])
        self.assertEqual(self.store.load("p"), {1: "a", 3: "c"})
        self.store.clear("p")
        self.assertEqual(self.store.load("p"), {})

    def test_meta(self):
        self.assertEqual(self.store.get_meta("p"), {})
        self.store.set_meta("p", {"ok": True, "words": ["猫"]})
        self.store.set_meta("p", {"ok": False})
        self.assertEqual(self.store.get_meta("p"), {"ok": False})

    def test_set_suspend_batch_cards_trims_or_deletes(self):
        self.store.add_suspend_batch("p", 1.0, 1, "Deck", "tag", [1, 2, 3])
        batch_id = self.store.list_suspend_batches("p")[0]["batch_id"]
        self.store.set_suspend_batch_cards("p", batch_id, [2])
        self.assertEqual(self.store.list_suspend_batches("p")[0]["card_ids"], [2])
        self.store.set_suspend_batch_cards("p", batch_id, [])
        self.assertEqual(self.store.list_suspend_batches("p"), [])


class CorruptStateFileTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "state.sqlite")

    def tearDown(self):
        self.dir.cleanup()

    def _damage(self, data: bytes) -> None:
        with open(self.path, "wb") as handle:
            handle.write(data)

    def test_healthy_file_is_kept(self):
        SnapshotStore(self.path).record("p", {1: "a"})
        store = SnapshotStore(self.path)
        self.assertEqual(store.recovered_backup, "")
        self.assertEqual(store.load("p"), {1: "a"})

    def test_damaged_file_is_set_aside_and_replaced(self):
        SnapshotStore(self.path).record("p", {i: "a" * 50 for i in range(2000)})
        with open(self.path, "rb") as handle:
            truncated = handle.read()[:5000]
        backups = set()
        for data in (b"not a database" * 100, truncated):
            self._damage(data)
            self._journal = self.path + "-journal"
            with open(self._journal, "wb") as handle:
                handle.write(b"old journal")
            store = SnapshotStore(self.path)
            with open(store.recovered_backup, "rb") as handle:
                self.assertEqual(handle.read(), data)
            self.assertFalse(os.path.exists(self._journal))
            self.assertEqual(store.load("p"), {})
            store.record("p", {1: "b"})
            self.assertEqual(SnapshotStore(self.path).load("p"), {1: "b"})
            backups.add(store.recovered_backup)
        self.assertEqual(len(backups), 2)

    def test_locked_file_is_never_replaced(self):
        SnapshotStore(self.path).record("p", {1: "a"})
        error = sqlite3.OperationalError("database is locked")
        with patch.object(SnapshotStore, "_create_tables", side_effect=error):
            with self.assertRaises(sqlite3.OperationalError):
                SnapshotStore(self.path)
        self.assertEqual(os.listdir(self.dir.name), ["state.sqlite"])
        self.assertEqual(SnapshotStore(self.path).load("p"), {1: "a"})


if __name__ == "__main__":
    unittest.main()
