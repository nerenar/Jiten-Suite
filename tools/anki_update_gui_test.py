#!/usr/bin/env python3
"""Deck update windows inside REAL headless Anki, against a LOCAL Jiten.

Links three decks in a throwaway profile, installs the packaged dist/jiten_suite-*.ankiaddon, then:
  updates  Opens "Update from Jiten" and "Update All" and presses their buttons. Checks that words are
           added, the next 50 new cards stay put, and undo/redo restore both the cards and the links.
  auto     Lets the automatic update run on the main screen, then undoes it.
  damaged  Starts with an unreadable sync_state.sqlite and linked-deck file. Checks both are backed up.

The local Jiten only needs one deck: a small localhost proxy serves it as three. Refuses to run against
anything but localhost.

Usage:
    python3 tools/build_ankiaddon.py
    python3 tools/anki_update_gui_test.py [--upgrade-from dist/jiten_suite-1.0.2.ankiaddon]

--upgrade-from links the decks and starts Anki once with that older package, then upgrades it.
JITEN_API sets the local Jiten address (default http://localhost:5000).
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_IDS = (1, 2, 3)
WORDS_PER_DECK = 400
OLD_COUNT, NEW_COUNT = 4000, 5000  # Each deck's word count when linked and now, plus its deck ID.
PHASE_TIMEOUT = 120

DRIVER = r'''
import json, os, time, traceback
from importlib import import_module
from aqt import gui_hooks, mw

OUT = os.environ["JITEN_UPDATE_TEST_OUT"]
PHASE = os.environ["JITEN_UPDATE_TEST_PHASE"]
NEW_COUNT = int(os.environ["JITEN_UPDATE_TEST_NEW_COUNT"])
IDS = (1, 2, 3)
results = {"steps": [], "errors": [], "toasts": [], "done": False}
addon = import_module("jiten_suite.addon")


def save():
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)


def check(name, cond, detail=""):
    results["steps"].append([name, bool(cond), str(detail)[:600]])
    save()


def later(ms, fn):
    def wrapped():
        try:
            fn()
        except Exception:
            results["errors"].append(traceback.format_exc())
            save()
            mw.progress.single_shot(200, mw.close, False)
    mw.progress.single_shot(ms, wrapped, False)


def wait_for(what, cond, then, seconds=40):
    end = time.time() + seconds

    def poll():
        if cond():
            then()
        elif time.time() > end:
            raise RuntimeError(f"timed out waiting for {what}; messages: {results['toasts']}")
        else:
            later(80, poll)
    poll()


def finish():
    results["done"] = True
    save()
    later(200, mw.close)


def capture(fn):
    def wrapped(text, *args):
        results["toasts"].append(text)
        save()
        return fn(text, *args)
    return wrapped


addon._tip = capture(addon._tip)


def updater():
    return addon._importer._updater


def busy():
    return updater().host.is_operation_inflight()


def links():
    return {link.jiten_deck_id: link for link in addon._importer.imported_store.load("Test")}


def cards():
    """{deck: (new notes in study order, total cards)}"""
    return {
        jid: (
            mw.col.db.list("select nid from cards where did=? and type=0 order by due, id", link.anki_deck_id),
            mw.col.db.scalar("select count() from cards where did=?", link.anki_deck_id),
        )
        for jid, link in links().items()
    }


def grew(before, after, jid):
    return after[jid][1] > before[jid][1]


def front_kept(before, after, jid):
    return after[jid][0][:50] == before[jid][0][:50]


def jiten_decks():
    MediaDeck = import_module("jiten_suite.client").MediaDeck
    return {
        i: MediaDeck(deck_id=i, media_type=1, original_title=f"Show {i}", unique_word_count=NEW_COUNT + i, word_count=9)
        for i in IDS
    }


def undo_redo(label, before, after, then):
    """before/after are (cards, links)."""
    def undone():
        check(f"{label}: one undo restores the cards", cards() == before[0])
        check(f"{label}: one undo restores the deck links", links() == before[1])
        mw.redo()
        wait_for("redo", lambda: cards() == after[0] and links() == after[1], redone)

    def redone():
        check(f"{label}: redo brings back the cards and links", True)
        later(400, then)

    mw.undo()
    wait_for("undo", lambda: links() != after[1], lambda: later(300, undone))


def phase_updates():
    before = (cards(), links())
    check("linked decks are there", set(before[1]) == set(IDS) and all(x.has_saved_options for x in before[1].values()))
    addon._importer.open_update_dialog(jiten_deck_id=1, jiten_deck=jiten_decks()[1])
    dialog = updater().update_dialog
    check("Update: window opens", dialog is not None)

    def ready():
        expected = len(dialog._plan.to_add)
        check("Update: window finds new words", expected > 0)
        dialog.apply_btn.click()
        wait_for("the update", lambda: dialog._closed and not busy(), lambda: later(500, lambda: applied(expected)))

    def applied(expected):
        after = (cards(), links())
        old, new = before[0], after[0]
        check("Update: every new word is added", new[1][1] == old[1][1] + expected, f"{old[1][1]} -> {new[1][1]}")
        check("Update: next 50 new cards stay put", front_kept(old, new, 1))
        in_front = new[1][0][:len(old[1][0])]
        if before[1][1].expected_new_order:
            check("Update: new words follow Jiten's order", in_front != old[1][0])
        else:  # Imported before 1.0.2, so the add-on can't tell whether the user reordered the deck.
            check("Update: deck without a saved order keeps its order, new words go last", in_front == old[1][0])
        check("Update: other decks are untouched", new[2] == old[2] and new[3] == old[3])
        check("Update: link saves the new count", after[1][1].jiten_unique_word_count == NEW_COUNT + 1)
        undo_redo("Update", before, after, update_all)

    wait_for("the update check", lambda: dialog._plan is not None and not dialog._busy, ready)


def update_all():
    before, decks = (cards(), links()), jiten_decks()
    addon._importer.open_update_all_dialog([(2, decks[2]), (3, decks[3])])
    dialog = updater().update_dialog
    check("Update All: window opens", type(dialog).__name__ == "UpdateAllDecksDialog", type(dialog).__name__)

    def ready():
        check("Update All: both decks are listed", len(dialog._selected_entries()) == 2, dialog.status_label.text())
        dialog.apply_btn.click()
        wait_for("Update All", lambda: dialog._closed and not busy(), lambda: later(500, applied))

    def applied():
        after = (cards(), links())
        check("Update All: both decks get words", all(grew(before[0], after[0], i) for i in (2, 3)))
        check("Update All: next 50 new cards stay put", all(front_kept(before[0], after[0], i) for i in (2, 3)))
        check("Update All: message is shown", any("Updated 2 decks" in t for t in results["toasts"]), results["toasts"])
        undo_redo("Update All", before, after, finish)

    wait_for("the Update All check", lambda: not dialog._busy and dialog._plans_by_deck, ready)


def phase_auto():
    before = (cards(), links())

    def updated():
        return all(links()[i].jiten_unique_word_count == NEW_COUNT + i for i in IDS) and not busy()

    def applied():
        after = (cards(), links())
        check("Automatic: all three decks get words", all(grew(before[0], after[0], i) for i in IDS))
        check("Automatic: next 50 new cards stay put", all(front_kept(before[0], after[0], i) for i in IDS))
        check("Automatic: message is shown", any("Updated 3 Jiten decks" in t for t in results["toasts"]),
              results["toasts"])
        mw.undo()
        wait_for("undo", lambda: links() != after[1], lambda: later(300, undone))

    def undone():
        now = (cards(), links())
        # Each deck is its own undo step here, so one undo takes back the last deck only.
        back = [i for i in IDS if now[0][i] == before[0][i] and now[1][i] == before[1][i]]
        check("Automatic: one undo restores one deck and its link", len(back) == 1, back)
        mw.reset()

        def settled():
            check("Automatic: the undone update isn't applied again", (cards(), links()) == now)
            finish()
        later(4000, settled)

    wait_for("the automatic update", updated, lambda: later(800, applied), 60)


def phase_damaged():
    files = os.listdir(os.path.join(os.path.dirname(addon.__file__), "user_files"))
    for name, start in (("sync history", "sync_state.sqlite.corrupt"), ("linked decks", "imported_decks_")):
        kept = any(f.startswith(start) and ".corrupt" in f for f in files)
        check(f"Damaged {name}: a backup is kept", kept, files)
    check("Damaged files: the user is told about both", len(results["toasts"]) == 2, results["toasts"])
    addon._store.set_meta("probe", {"x": 1})
    check("Damaged files: new sync history works", addon._store.get_meta("probe") == {"x": 1})
    check("Damaged files: cards are untouched", mw.col.card_count() == int(os.environ["JITEN_UPDATE_TEST_CARDS"]))
    finish()


def phase_old():
    check("older version opens with its linked decks", set(links()) == set(IDS))
    finish()


def start():
    if PHASE != "old":
        host = updater().host
        host.notify = capture(host.notify)
    {"updates": phase_updates, "auto": phase_auto, "damaged": phase_damaged, "old": phase_old}[PHASE]()


DELAYS = {"auto": 300, "damaged": 3500}
gui_hooks.profile_did_open.append(lambda: later(DELAYS.get(PHASE, 1500), start))
'''


class JitenProxy:
    """Serves one local Jiten deck as decks 1-3, each with NEW_COUNT + its ID words."""

    def __init__(self, upstream: str):
        self.upstream = upstream
        self.downloads: dict[tuple[str, bytes], bytes] = {}
        self.lock = threading.Lock()
        status, body, _ = self.request("GET", "/api/media-deck/get-media-decks?limit=1")
        items = json.loads(body).get("data") if status == 200 else None
        if not items:
            sys.exit(f"No decks on {upstream}: is the local Jiten running with a deck in it?")
        self.deck = items[0]
        if int(self.deck.get("uniqueWordCount") or 0) < len(DECK_IDS) * WORDS_PER_DECK:
            sys.exit("The local Jiten's first deck is too small for this test.")
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                pass

            def do_GET(self) -> None:
                self.reply(*proxy.answer("GET", self.path, None, {}))

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                keep = ("content-type", "content-encoding", "accept")
                self.reply(*proxy.answer("POST", self.path, body,
                                         {k: v for k, v in self.headers.items() if k.lower() in keep}))

            def reply(self, status: int, body: bytes, content_type: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def request(self, method: str, path: str, body: bytes | None = None,
                headers: dict | None = None) -> tuple[int, bytes, str]:
        req = urllib.request.Request(self.upstream + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.read(), r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as err:
            return err.code, err.read(), err.headers.get("Content-Type", "")
        except urllib.error.URLError as err:
            sys.exit(f"Can't reach the local Jiten at {self.upstream}: {err.reason}")

    def renamed(self, deck: dict, deck_id: int) -> dict:
        return dict(deck, deckId=deck_id, uniqueWordCount=NEW_COUNT + deck_id, originalTitle=f"Show {deck_id}")

    def answer(self, method: str, path: str, body: bytes | None, headers: dict) -> tuple[int, bytes, str]:
        url = urlsplit(path)
        wanted = parse_qs(url.query).get("deckIds")
        if wanted and url.path.endswith("/get-media-decks"):
            decks = [self.renamed(self.deck, int(i)) for i in wanted[0].split(",") if int(i) in DECK_IDS]
            page = {"data": decks, "totalItems": len(decks), "pageSize": 50, "currentOffset": 0}
            return 200, json.dumps(page).encode(), "application/json"
        match = re.search(r"/media-deck/([123])/(\w+)", path)
        if match is None:
            return self.request(method, path, body, headers)
        real = path.replace(match[0], f"/media-deck/{self.deck['deckId']}/{match[2]}")
        if match[2] == "download":
            return self.download(real, body or b"", headers)
        status, data, content_type = self.request(method, real, body, headers)
        if status == 200 and match[2] == "detail":
            detail = json.loads(data)
            holder = detail["data"] if "data" in detail else detail
            holder["mainDeck"] = self.renamed(holder["mainDeck"], int(match[1]))
            data = json.dumps(detail).encode()
        return status, data, content_type

    def download(self, path: str, body: bytes, headers: dict) -> tuple[int, bytes, str]:
        """Fetches each download once, waiting out Jiten's download limit."""
        with self.lock:
            key = (path, body)
            for _ in range(10):
                if key in self.downloads:
                    break
                status, data, content_type = self.request("POST", path, body, headers)
                if status == 200:
                    self.downloads[key] = data
                elif status == 429:
                    time.sleep(8)
                else:
                    return status, data, content_type
            else:
                return 429, b"{}", "application/json"
            return 200, self.downloads[key], "application/octet-stream"


def addon_manager(base: str):
    from aqt.addons import AddonManager
    from aqt.profiles import ProfileManager
    from aqt.qt import QAction

    pm = ProfileManager(ProfileManager.get_created_base_folder(base))
    pm.setupMeta()
    return pm, AddonManager(types.SimpleNamespace(pm=pm, form=types.SimpleNamespace(actionAdd_ons=QAction())))


def install(manager, package: str) -> None:
    result = manager.install(package)
    if type(result).__name__ != "InstallOk":
        raise RuntimeError(f"Anki refused {os.path.basename(package)}: {result}")


def write_config(base: str, api_base: str, *, auto: bool) -> None:
    path = os.path.join(base, "addons21", "jiten_suite", "meta.json")
    with open(path, encoding="utf-8") as f:
        meta = json.load(f)
    meta["config"] = {"profiles": {"Test": {
        "setup_done": True, "api_base": api_base, "sync_enabled": False,
        "coverage": {"enabled": False}, "card_info": {"enabled": False},
        "importer": {"enabled": True, "enable_deck_updates": True, "auto_update_linked_decks": auto},
        "deck_tools": {"enabled": True, "auto_suspend_duplicates": False},
    }}}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(meta, f)


def prepare(work: str, package: str, proxy: JitenProxy) -> tuple[str, int]:
    """Creates a profile with three linked decks that Jiten has since added words to."""
    from anki.collection import Collection
    from jiten_suite.client import (DOWNLOAD_TYPE_TOP_DECK_FREQ, ORDER_DECK_FREQ, DownloadOptions, JitenClient,
                                    build_download_payload)
    from jiten_suite.importer import importer
    from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore

    base = os.path.join(work, "base")
    pm, manager = addon_manager(base)
    pm.meta["defaultLang"] = "en_US"
    pm.create("Test")
    pm.openProfile("Test")
    pm.profile["autoSync"] = False
    pm.save()
    install(manager, package)
    write_config(base, proxy.url, auto=False)
    user_files = os.path.join(pm.addonFolder(), "jiten_suite", "user_files")
    os.makedirs(user_files, exist_ok=True)
    store = ImportedDeckStore(user_files)
    client = JitenClient(proxy.url, timeout=100)
    col = Collection(pm.collectionPath())
    for i in DECK_IDS:
        # Without kana words the deck is smaller, like an older version of it.
        old, new = (build_download_payload(DownloadOptions(
            manual_type=DOWNLOAD_TYPE_TOP_DECK_FREQ, order=ORDER_DECK_FREQ, exclude_kana=exclude,
            min_frequency=(i - 1) * WORDS_PER_DECK, max_frequency=i * WORDS_PER_DECK), authenticated=False)
            for exclude in (True, False))
        client.download_deck(i, new)  # Cached here so the update windows never hit the download limit.
        path = os.path.join(work, f"deck{i}.apkg")
        with open(path, "wb") as f:
            f.write(client.download_deck(i, old))
        res = importer.import_apkg_into_collection(col, path, target_deck_name=f"Show {i}")
        did = res.primary_deck_id
        link = dict(
            anki_deck_id=did, jiten_deck_id=i, anki_deck_name=f"Show {i}", download_payload=new,
            jiten_unique_word_count=OLD_COUNT + i, imported_note_ids=res.added_note_ids,
            imported_word_keys=res.added_word_keys, imported_note_hashes=res.added_note_hashes,
            imported_note_word_ids=getattr(res, "added_note_word_ids", None))
        # Before 1.0.2 links had no saved order, and before 1.0.1 no word IDs.
        if hasattr(importer, "query_new_card_note_order"):
            link["expected_new_order"] = importer.query_new_card_note_order(col, did, res.added_note_ids)
        known = ImportedDeckLink.__dataclass_fields__
        store.record("Test", ImportedDeckLink(**{key: value for key, value in link.items() if key in known}))
        for nid in res.added_note_ids[:3]:
            card = col.get_card(col.db.scalar("select id from cards where nid=?", nid))
            card.start_timer()
            col.sched.answerCard(card, 3)
    count = col.card_count()
    col.close()
    driver = os.path.join(pm.addonFolder(), "zz_update_driver")
    os.makedirs(driver)
    with open(os.path.join(driver, "__init__.py"), "w", encoding="utf-8") as f:
        f.write(DRIVER)
    return base, count


def damage(base: str) -> None:
    user_files = os.path.join(base, "addons21", "jiten_suite", "user_files")
    with open(os.path.join(user_files, "sync_state.sqlite"), "wb") as f:
        f.write(b"not a database " * 600)
    for extra in glob.glob(os.path.join(user_files, "sync_state.sqlite-*")):
        os.remove(extra)
    path = glob.glob(os.path.join(user_files, "imported_decks_*.json"))[0]
    with open(path, encoding="utf-8") as f:
        text = f.read()
    with open(path, "w", encoding="utf-8") as f:
        f.write(text[:len(text) // 2])


def start_anki(base: str, phase: str, card_count: int) -> tuple[str, subprocess.Popen]:
    out = os.path.join(base, f"results-{phase}.json")
    private_tmp = os.path.join(base, f"tmp-{phase}")
    os.makedirs(private_tmp)
    env = dict(os.environ, TMPDIR=private_tmp, QT_QPA_PLATFORM="offscreen", JITEN_UPDATE_TEST_OUT=out,
               JITEN_UPDATE_TEST_PHASE=phase, JITEN_UPDATE_TEST_NEW_COUNT=str(NEW_COUNT),
               JITEN_UPDATE_TEST_CARDS=str(card_count))
    anki = shutil.which("anki") or "/usr/bin/anki"
    with open(out + ".log", "w", encoding="utf-8") as log:
        return out, subprocess.Popen([sys.executable, anki, "-b", base, "-p", "Test"], env=env,
                                     stdout=log, stderr=subprocess.STDOUT)


def report(phase: str, out: str, proc: subprocess.Popen) -> bool:
    try:
        code: int | str = proc.wait(PHASE_TIMEOUT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        code = "timed out"
    results = {"steps": [], "errors": ["no results"], "done": False}
    if os.path.exists(out):
        with open(out, encoding="utf-8") as f:
            results = json.load(f)
    print(f"\n=== {phase} (Anki exit code {code}) ===")
    ok = True
    for name, passed, detail in results["steps"]:
        print(f"  {'PASS' if passed else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not passed else ""))
        ok &= passed
    for error in results["errors"]:
        print(f"  ERROR  {error.strip()}")
        ok = False
    with open(out + ".log", encoding="utf-8", errors="replace") as f:
        # Anki's own tracebacks don't count, such as from its update prompt closing with the window.
        ours = any("addons21" in block and "jiten_suite" in block
                   for block in re.findall(r"^Traceback.*?\n(?=\S)", f.read() + "\n.", re.M | re.S))
    for name, passed in (("driver finished", results["done"]), ("Anki shut down cleanly", code == 0),
                         ("no add-on tracebacks from Anki", not ours)):
        print(f"  {'PASS' if passed else 'FAIL'}  {name}" + (f"  (see {out}.log)" if not passed else ""))
        ok &= passed
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--upgrade-from", metavar="PACKAGE", help="older .ankiaddon to upgrade from")
    args = parser.parse_args()
    upstream = os.environ.get("JITEN_API", "http://localhost:5000").rstrip("/")
    if urlsplit(upstream).hostname not in ("localhost", "127.0.0.1"):
        sys.exit(f"Refusing to run against {upstream}: this test only runs against a local Jiten.")
    packages = sorted(glob.glob(os.path.join(ROOT, "dist", "jiten_suite-*.ankiaddon")))
    if not packages:
        sys.exit("Build the package first: python3 tools/build_ankiaddon.py")
    package = packages[-1]
    old = os.path.abspath(args.upgrade_from) if args.upgrade_from else None
    print(f"Package: {os.path.basename(package)}" + (f", upgrading from {os.path.basename(old)}" if old else ""))

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    work = tempfile.mkdtemp(prefix="jiten-anki-update-gui-")
    # Prepare the decks with the code from the package itself, not the working tree.
    with zipfile.ZipFile(old or package) as z:
        z.extractall(os.path.join(work, "code", "jiten_suite"))
    sys.path.insert(0, os.path.join(work, "code"))
    from aqt.qt import QApplication
    _app = QApplication.instance() or QApplication([])  # Keep a reference, or Qt objects crash.

    proxy = JitenProxy(upstream)
    running: list[tuple[str, str, subprocess.Popen]] = []
    ok = True
    try:
        base, card_count = prepare(work, old or package, proxy)
        if old:
            ok &= report(f"old version, {os.path.basename(old)}", *start_anki(base, "old", card_count))
        for phase in ("updates", "auto", "damaged"):
            copy = os.path.join(work, phase)
            shutil.copytree(base, copy)
            if old:
                install(addon_manager(copy)[1], package)
            write_config(copy, proxy.url, auto=phase == "auto")
            if phase == "damaged":
                damage(copy)
            running.append((phase, *start_anki(copy, phase, card_count)))
        for item in running:
            ok &= report(*item)
    finally:
        for _phase, _out, proc in running:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        proxy.server.shutdown()
        if ok:
            shutil.rmtree(work, ignore_errors=True)
    print("\n" + ("ALL PASSED" if ok else f"SOME CHECKS FAILED (files kept in {work})"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
