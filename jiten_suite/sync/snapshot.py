"""SQLite store for sync snapshots, word-resolution cache, and suspend-batch history."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing


def content_hash(
    word_value: str,
    reading_value: str,
    embedded_id: tuple[int, int] | None = None,
) -> str:
    raw = f"{word_value}\x1f{reading_value}"
    if embedded_id is not None:
        raw = f"{raw}\x1f{embedded_id[0]}:{embedded_id[1]}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def signature(rated_count: int, newest_review_id: int | None, queue_class: str, mapping_fp: str,
              content: str) -> str:
    return f"{rated_count or 0}:{newest_review_id or 0}:{queue_class}:{mapping_fp}:{content}"


def changed_cards(current: dict[int, str], previous: dict[int, str]) -> list[int]:
    return sorted(cid for cid, sig in current.items() if previous.get(cid) != sig)


class SnapshotStore:
    def __init__(self, path: str):
        self.path = path
        self.recovered_backup = ""  # Backup path if an unreadable state DB was replaced on startup.
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        try:
            self._create_tables()
        except sqlite3.OperationalError:
            raise  # locked, disk full or no permission: the file itself may be fine
        except sqlite3.DatabaseError as error:
            self.recovered_backup = self._set_aside_corrupt_file()
            print(f"Jiten Suite: sync state was unreadable ({error}). Moved it to {self.recovered_backup}")
            self._create_tables()

    def _set_aside_corrupt_file(self) -> str:
        backup = f"{self.path}.corrupt"
        if os.path.exists(backup):
            backup = f"{backup}.{time.time_ns()}"
        os.replace(self.path, backup)
        # A leftover journal would otherwise be applied to the new file.
        for suffix in ("-journal", "-wal", "-shm"):
            if os.path.exists(self.path + suffix):
                os.replace(self.path + suffix, backup + suffix)
        return backup

    def _create_tables(self) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "create table if not exists sent ("
                " profile text not null, card_id integer not null, sig text not null,"
                " primary key (profile, card_id))"
            )
            db.execute("create table if not exists meta (profile text primary key, data text not null)")
            db.execute(
                "create table if not exists resolved ("
                " base text not null, parse integer not null, word text not null, reading text not null,"
                " word_id integer not null, reading_index integer not null, at real not null,"
                " primary key (base, parse, word, reading))"
            )
            db.execute(
                "create table if not exists owners ("
                " profile text not null, word_id integer not null, reading_index integer not null,"
                " card_id integer not null, primary key (profile, word_id, reading_index))"
            )
            db.execute(
                "create table if not exists suspend_batches ("
                " batch_id integer primary key autoincrement,"
                " profile text not null,"
                " created_at real not null,"
                " deck_id integer not null,"
                " deck_name text not null,"
                " tag_added text not null,"
                " card_ids text not null)"
            )
            db.execute(
                "create table if not exists suspended_cards ("
                " profile text not null,"
                " card_id integer not null,"
                " primary key (profile, card_id))"
            )
            # Backfill pre-upgrade suspend_batches into suspended_cards so evicting older batches never drops IDs.
            existing_batches = db.execute("select profile, card_ids from suspend_batches").fetchall()
            backfill_rows: list[tuple[str, int]] = []
            for prof, raw_ids in existing_batches:
                try:
                    for cid in json.loads(raw_ids):
                        if int(cid) > 0:
                            backfill_rows.append((str(prof), int(cid)))
                except (TypeError, ValueError):
                    continue
            if backfill_rows:
                db.executemany(
                    "insert or ignore into suspended_cards (profile, card_id) values (?, ?)",
                    backfill_rows,
                )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def load(self, profile: str) -> dict[int, str]:
        with closing(self._connect()) as db:
            rows = db.execute("select card_id, sig from sent where profile = ?", (profile,)).fetchall()
        return {int(cid): sig for cid, sig in rows}

    def record(self, profile: str, sigs: dict[int, str]) -> None:
        if not sigs:
            return
        with closing(self._connect()) as db, db:
            db.executemany(
                "insert into sent (profile, card_id, sig) values (?, ?, ?)"
                " on conflict (profile, card_id) do update set sig = excluded.sig",
                [(profile, cid, sig) for cid, sig in sigs.items()],
            )

    def forget(self, profile: str, card_ids: list[int]) -> None:
        if not card_ids:
            return
        with closing(self._connect()) as db, db:
            db.executemany("delete from sent where profile = ? and card_id = ?",
                           [(profile, cid) for cid in card_ids])

    def clear(self, profile: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("delete from sent where profile = ?", (profile,))

    def get_resolved(self, base: str, parse: bool, now: float, max_age_matched: float,
                     max_age_unmatched: float) -> dict[tuple[str, str], tuple[int, int] | None]:
        with closing(self._connect()) as db:
            rows = db.execute("select word, reading, word_id, reading_index, at from resolved"
                              " where base = ? and parse = ?", (base, int(parse))).fetchall()
        result: dict[tuple[str, str], tuple[int, int] | None] = {}
        for word, reading, word_id, reading_index, at in rows:
            if word_id < 0:
                if now - at <= max_age_unmatched:
                    result[(word, reading)] = None
            elif now - at <= max_age_matched:
                result[(word, reading)] = (word_id, reading_index)
        return result

    def get_resolved_one(
        self,
        base: str,
        parse: bool,
        word: str,
        reading: str,
        now: float,
        max_age_matched: float,
    ) -> tuple[int, int] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "select word_id, reading_index, at from resolved"
                " where base = ? and parse = ? and word = ? and reading = ?",
                (base, int(parse), word, reading),
            ).fetchone()
        if not row:
            return None
        word_id, reading_index, at = row
        if word_id >= 0 and now - at <= max_age_matched:
            return (word_id, reading_index)
        return None

    def put_resolved(self, base: str, parse: bool, results: dict[tuple[str, str], tuple[int, int] | None],
                     now: float) -> None:
        if not results:
            return
        rows = [(base, int(parse), w, r, key[0] if key else -1, key[1] if key else -1, now)
                for (w, r), key in results.items()]
        with closing(self._connect()) as db, db:
            db.executemany(
                "insert into resolved (base, parse, word, reading, word_id, reading_index, at)"
                " values (?, ?, ?, ?, ?, ?, ?) on conflict (base, parse, word, reading) do update set"
                " word_id = excluded.word_id, reading_index = excluded.reading_index, at = excluded.at", rows)

    def load_owners(self, profile: str) -> dict[tuple[int, int], int]:
        with closing(self._connect()) as db:
            rows = db.execute("select word_id, reading_index, card_id from owners where profile = ?",
                              (profile,)).fetchall()
        return {(w, r): c for w, r, c in rows}

    def save_owners(self, profile: str, owners: dict[tuple[int, int], int]) -> None:
        with closing(self._connect()) as db, db:
            db.executemany(
                "insert into owners (profile, word_id, reading_index, card_id) values (?, ?, ?, ?)"
                " on conflict (profile, word_id, reading_index) do update set card_id = excluded.card_id",
                [(profile, w, r, c) for (w, r), c in owners.items()])

    def get_meta(self, profile: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute("select data from meta where profile = ?", (profile,)).fetchone()
        return json.loads(row[0]) if row else {}

    def set_meta(self, profile: str, data: dict) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "insert into meta (profile, data) values (?, ?)"
                " on conflict (profile) do update set data = excluded.data",
                (profile, json.dumps(data, ensure_ascii=False)),
            )

    def add_suspend_batch(
        self,
        profile: str,
        created_at: float,
        deck_id: int,
        deck_name: str,
        tag_added: str,
        card_ids: list[int],
        *,
        keep: int = 20,
    ) -> int:
        clean_ids = sorted({int(c) for c in card_ids if int(c) > 0})
        with closing(self._connect()) as db, db:
            cur = db.execute(
                "insert into suspend_batches (profile, created_at, deck_id, deck_name, tag_added, card_ids)"
                " values (?, ?, ?, ?, ?, ?)",
                (profile, float(created_at), int(deck_id), str(deck_name), str(tag_added), json.dumps(clean_ids)),
            )
            batch_id = int(cur.lastrowid or 0)
            if clean_ids:
                db.executemany(
                    "insert or ignore into suspended_cards (profile, card_id) values (?, ?)",
                    [(profile, cid) for cid in clean_ids],
                )
            old_rows = db.execute(
                "select batch_id, card_ids from suspend_batches where profile = ? order by batch_id desc limit -1 offset ?",
                (profile, max(1, int(keep))),
            ).fetchall()
            if old_rows:
                evicted_ids: list[tuple[str, int]] = []
                for _bid, raw_ids in old_rows:
                    try:
                        for cid in json.loads(raw_ids):
                            if int(cid) > 0:
                                evicted_ids.append((profile, int(cid)))
                    except (TypeError, ValueError):
                        continue
                if evicted_ids:
                    db.executemany(
                        "insert or ignore into suspended_cards (profile, card_id) values (?, ?)",
                        evicted_ids,
                    )
                db.executemany("delete from suspend_batches where batch_id = ?", [(r[0],) for r in old_rows])
        return batch_id

    @staticmethod
    def _parse_suspend_batch_row(row: tuple) -> dict:
        batch_id, created_at, deck_id, deck_name, tag_added, raw_ids = row
        try:
            cids = [int(x) for x in json.loads(raw_ids) if int(x) > 0]
        except (TypeError, ValueError):
            cids = []
        return {
            "batch_id": int(batch_id),
            "created_at": float(created_at),
            "deck_id": int(deck_id),
            "deck_name": str(deck_name),
            "tag_added": str(tag_added),
            "card_ids": cids,
        }

    def list_suspend_batches(self, profile: str, *, limit: int = 10) -> list[dict]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "select batch_id, created_at, deck_id, deck_name, tag_added, card_ids"
                " from suspend_batches where profile = ? order by batch_id desc limit ?",
                (profile, max(1, int(limit))),
            ).fetchall()
        return [self._parse_suspend_batch_row(row) for row in rows]

    def get_suspend_batch(self, profile: str, batch_id: int) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "select batch_id, created_at, deck_id, deck_name, tag_added, card_ids"
                " from suspend_batches where profile = ? and batch_id = ?",
                (profile, int(batch_id)),
            ).fetchone()
        return self._parse_suspend_batch_row(row) if row else None

    def delete_suspend_batch(self, profile: str, batch_id: int) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "delete from suspend_batches where profile = ? and batch_id = ?",
                (profile, int(batch_id)),
            )

    def set_suspend_batch_cards(self, profile: str, batch_id: int, card_ids: list[int]) -> None:
        """Replaces a batch's cards, deleting the batch when none are left."""
        if not card_ids:
            self.delete_suspend_batch(profile, batch_id)
            return
        with closing(self._connect()) as db, db:
            db.execute(
                "update suspend_batches set card_ids = ? where profile = ? and batch_id = ?",
                (json.dumps(sorted({int(c) for c in card_ids})), profile, int(batch_id)),
            )

    def list_tracked_suspended_cards(self, profile: str) -> set[int]:
        """Returns all card IDs recorded as suspended by Jiten (independent of the 20-batch cap)."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "select card_id from suspended_cards where profile = ?",
                (profile,),
            ).fetchall()
            tracked = {int(r[0]) for r in rows if int(r[0]) > 0}
            batch_rows = db.execute(
                "select card_ids from suspend_batches where profile = ?",
                (profile,),
            ).fetchall()
        for (raw_ids,) in batch_rows:
            try:
                for cid in json.loads(raw_ids):
                    if int(cid) > 0:
                        tracked.add(int(cid))
            except (TypeError, ValueError):
                continue
        return tracked

    def add_tracked_suspended_cards(self, profile: str, card_ids: list[int]) -> None:
        clean_ids = sorted({int(c) for c in card_ids if int(c) > 0})
        if not clean_ids:
            return
        with closing(self._connect()) as db, db:
            db.executemany(
                "insert or ignore into suspended_cards (profile, card_id) values (?, ?)",
                [(profile, cid) for cid in clean_ids],
            )

    def remove_tracked_suspended_cards(self, profile: str, card_ids: list[int]) -> None:
        clean_ids = sorted({int(c) for c in card_ids if int(c) > 0})
        if not clean_ids:
            return
        with closing(self._connect()) as db, db:
            db.executemany(
                "delete from suspended_cards where profile = ? and card_id = ?",
                [(profile, cid) for cid in clean_ids],
            )

    def clear_tracked_suspended_cards(self, profile: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("delete from suspended_cards where profile = ?", (profile,))


def profile_key(profile_name: str, base_url: str, jiten_user_id: str) -> str:
    """Keep sync history separate for each Anki profile, Jiten server and account."""
    return f"{profile_name}|{base_url}|{jiten_user_id}"
