#!/usr/bin/env python3
"""End-to-end two-client Anki sync test against Anki's built-in local sync server (anki.syncserver).

Exercises the packaged dist/jiten_suite-*.ankiaddon inside REAL headless Anki Desktop GUI
while a second throwaway "Phone" Anki client answers cards and syncs over localhost:
  1. Initial upload from Desktop -> Phone downloads identical collection.
  2. Phone reviews 猫 (Good), 犬 (Again), 魚 (Good, unrelated deck) and syncs.
  3. Desktop GUI runs real Anki Sync (mw.onSync()) -> Jiten Suite suspends Deck B's 猫,
     leaves Deck B's 犬 and unrelated Deck C's 魚 untouched, fires toast + Undo label.
  4. Desktop GUI tests mw.undo() and mw.redo() on the post-sync suspension.
  5. Desktop syncs again -> Phone syncs -> Phone receives the suspension + tag.
  6. Phone reviews 鳥 (Good) and syncs -> Desktop closes with real Anki closing sync ->
     verifies Desktop does NOT mutate collection during closing sync and saves pending_cids.
  7. Desktop reopens -> drains pending_cids -> suspends Deck B's 鳥 -> syncs back to Phone.

Usage:
    python3 tools/anki_sync_gui_test.py
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DRIVER = r'''
import json, os, traceback
from importlib import import_module
from aqt import gui_hooks, mw

OUT = os.environ["JITEN_SYNC_TEST_OUT"]
CFG = json.loads(os.environ["JITEN_SYNC_TEST_CFG"])
PHASE = os.environ["JITEN_SYNC_TEST_PHASE"]
PHONE_SIGNAL = os.environ["JITEN_SYNC_TEST_SIGNAL"]

results = {"steps": [], "errors": [], "toasts": [], "done": False}

def save():
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

def check(name, cond, detail=""):
    results["steps"].append([name, bool(cond), str(detail)])
    save()

def run(fn):
    def wrapped():
        try:
            fn()
        except Exception:
            results["errors"].append(traceback.format_exc())
            save()
            mw.progress.single_shot(200, mw.close, False)
    return wrapped

def later(ms, fn):
    mw.progress.single_shot(ms, run(fn), False)

addon = import_module("jiten_suite.addon")
orig_tip = addon._tip
def capture_tip(text, period):
    results["toasts"].append(text)
    save()
    return orig_tip(text, period)
addon._tip = capture_tip

def _wait_for_phone(tag, on_ready, tries=80):
    path = PHONE_SIGNAL + "." + tag + ".done"
    if os.path.exists(path):
        on_ready()
        return
    if tries <= 0:
        raise RuntimeError(f"timed out waiting for phone step {tag}")
    later(150, lambda: _wait_for_phone(tag, on_ready, tries - 1))

def _trigger_phone(tag, on_ready):
    with open(PHONE_SIGNAL + "." + tag + ".go", "w", encoding="utf-8") as f:
        f.write("go")
    _wait_for_phone(tag, on_ready)

def _sync_once(on_done):
    endpoint = os.environ["SYNC_ENDPOINT"]
    if not (mw.pm.sync_endpoint() or "").startswith("http://127.0.0.1:"):
        mw.pm.set_custom_sync_url(endpoint)
        mw.pm.set_current_sync_url(endpoint)
    if not (mw.pm.sync_endpoint() or "").startswith("http://127.0.0.1:"):
        raise RuntimeError(f"Refusing to sync against non-local endpoint: {mw.pm.sync_endpoint()!r}")
    fired = [False]
    def on_finish():
        if fired[0]:
            return
        fired[0] = True
        try:
            gui_hooks.sync_did_finish.remove(on_finish)
        except Exception:
            pass
        later(250, on_done)
    gui_hooks.sync_did_finish.append(on_finish)
    mw.onSync()

def phase_main():
    check("deck tools controller active", addon._deck_tools is not None)
    b_neko = CFG["b_neko"]
    b_inu = CFG["b_inu"]
    b_tori = CFG["b_tori"]
    c_sakana = CFG["c_sakana"]
    check("initial Deck B 猫 is active New", mw.col.get_card(b_neko).queue == 0)

    def after_phone_1():
        def after_desktop_sync_1():
            q_neko = mw.col.get_card(b_neko).queue
            tags_neko = list(mw.col.get_card(b_neko).note().tags)
            q_inu = mw.col.get_card(b_inu).queue
            q_sakana = mw.col.get_card(c_sakana).queue
            undo_text = mw.col.undo_status().undo
            check("Deck B 猫 suspended after real Anki sync", q_neko == -1, f"queue={q_neko}")
            check("Deck B 猫 tagged jiten::suspended", "jiten::suspended" in tags_neko, str(tags_neko))
            check("Deck B 犬 (Phone pressed Again) left active", q_inu == 0, f"queue={q_inu}")
            check("Unrelated Deck C 魚 left active", q_sakana == 0, f"queue={q_sakana}")
            check("Undo label is Jiten: Suspend duplicate new cards", undo_text == "Jiten: Suspend duplicate new cards", repr(undo_text))

            # Wait briefly past Anki sync toast grace period so toast arrives
            def check_toast_and_undo():
                has_toast = any("Suspended 1 duplicate new card in other decks after sync." in t for t in results["toasts"])
                check("post-sync suspension toast shown", has_toast, str(results["toasts"]))

                mw.undo()
                def after_undo():
                    q_after_undo = mw.col.get_card(b_neko).queue
                    tags_after_undo = list(mw.col.get_card(b_neko).note().tags)
                    tracked_after_undo = addon._store.list_tracked_suspended_cards("Test")
                    check("Undo restores Deck B 猫 to New", q_after_undo == 0, f"queue={q_after_undo}")
                    check("Undo removes jiten::suspended tag", "jiten::suspended" not in tags_after_undo, str(tags_after_undo))
                    check("Undo removes Deck B 猫 from tracked store", b_neko not in tracked_after_undo, str(tracked_after_undo))

                    mw.redo()
                    def after_redo():
                        q_after_redo = mw.col.get_card(b_neko).queue
                        tracked_after_redo = addon._store.list_tracked_suspended_cards("Test")
                        check("Redo re-suspends Deck B 猫", q_after_redo == -1, f"queue={q_after_redo}")
                        check("Redo re-tracks Deck B 猫 in store", b_neko in tracked_after_redo, str(tracked_after_redo))

                        def after_desktop_sync_2():
                            def after_phone_2():
                                def after_phone_3():
                                    mw.pm.profile["autoSync"] = True
                                    results["done"] = True
                                    save()
                                    later(150, mw.close)
                                _trigger_phone("phone_review_tori", after_phone_3)
                            _trigger_phone("phone_verify_neko", after_phone_2)
                        _sync_once(after_desktop_sync_2)
                    later(400, after_redo)
                later(400, after_undo)
            later(2400, check_toast_and_undo)
        _sync_once(after_desktop_sync_1)
    _trigger_phone("phone_review_batch1", after_phone_1)

def phase_reopen():
    b_tori = CFG["b_tori"]
    def verify_drained():
        q_tori = mw.col.get_card(b_tori).queue
        tags_tori = list(mw.col.get_card(b_tori).note().tags)
        pending = addon._store.get_meta("dup_cursor:Test").get("pending_cids")
        check("Reopen catch-up suspended Deck B 鳥 from closing sync", q_tori == -1, f"queue={q_tori}")
        check("Deck B 鳥 tagged jiten::suspended", "jiten::suspended" in tags_tori, str(tags_tori))
        check("pending_cids cleared after reopen drain", not pending, str(pending))

        def after_final_sync():
            def after_phone_verify_tori():
                results["done"] = True
                save()
                later(150, mw.close)
            _trigger_phone("phone_verify_tori", after_phone_verify_tori)
        _sync_once(after_final_sync)
    later(3500, verify_drained)

def on_profile_open():
    if PHASE == "main":
        later(1000, phase_main)
    else:
        later(500, phase_reopen)

gui_hooks.profile_did_open.append(on_profile_open)
'''


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_for_port(port: int, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"anki.syncserver failed to open port {port}")


def phone_answer(col, cid: int, rating: int) -> None:
    """Answers card cid using Anki V3 scheduler with a CardAnswer rating enum (AGAIN=0, HARD=1, GOOD=2, EASY=3)."""
    card = col.get_card(cid)
    col.decks.select(card.did)
    q = col.sched.get_queued_cards(fetch_limit=20)
    match = None
    for qc in q.cards:
        if int(qc.card.id) == cid:
            match = qc
            break
    if match is None:
        raise RuntimeError(f"Phone could not queue card {cid}")
    c = col.get_card(cid)
    c.start_timer()
    ans = col.sched.build_answer(card=c, states=match.states, rating=rating)
    col.sched.answer_card(ans)


def main() -> int:
    packages = sorted(glob.glob(os.path.join(ROOT, "dist", "jiten_suite-*.ankiaddon")))
    if not packages:
        sys.exit("Build package first: python3 tools/build_ankiaddon.py")
    package = packages[-1]

    work = tempfile.mkdtemp(prefix="jiten-anki-sync-e2e-")
    sync_dir = os.path.join(work, "syncserver")
    desktop_base = os.path.join(work, "desktop_base")
    phone_dir = os.path.join(work, "phone")
    private_tmp = os.path.join(work, "tmp")
    xdg_data = os.path.join(work, "share")
    for d in (sync_dir, desktop_base, phone_dir, private_tmp, xdg_data):
        os.makedirs(d, exist_ok=True)

    port = free_port()
    endpoint = f"http://127.0.0.1:{port}/"
    print(f"Workdir: {work}")
    print(f"Package: {os.path.basename(package)}")
    print(f"Local Anki sync server: {endpoint}")

    srv_env = dict(
        os.environ,
        SYNC_BASE=sync_dir,
        SYNC_HOST="127.0.0.1",
        SYNC_PORT=str(port),
        SYNC_USER1="testuser:testpass",
        RUST_LOG="anki=warn",
    )
    srv = subprocess.Popen(
        [sys.executable, "-m", "anki.syncserver"],
        env=srv_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        wait_for_port(port)

        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        os.environ["XDG_DATA_HOME"] = xdg_data
        from aqt.qt import QAction, QApplication
        from aqt.addons import AddonManager
        from aqt.profiles import ProfileManager
        from anki.collection import Collection
        from anki import scheduler_pb2

        AGAIN = scheduler_pb2.CardAnswer.AGAIN
        GOOD = scheduler_pb2.CardAnswer.GOOD

        _app = QApplication.instance() or QApplication([])
        pm = ProfileManager(ProfileManager.get_created_base_folder(desktop_base))
        pm.setupMeta()
        pm.meta["defaultLang"] = "en_US"
        pm.create("Test")
        pm.openProfile("Test")

        mgr = AddonManager(types.SimpleNamespace(pm=pm, form=types.SimpleNamespace(actionAdd_ons=QAction())))
        res_install = mgr.install(package)
        if type(res_install).__name__ != "InstallOk":
            raise RuntimeError(f"Anki refused package: {res_install}")
        addon_dir = os.path.join(pm.addonFolder(), "jiten_suite")

        driver_dir = os.path.join(pm.addonFolder(), "zz_sync_driver")
        os.makedirs(driver_dir, exist_ok=True)
        with open(os.path.join(driver_dir, "__init__.py"), "w", encoding="utf-8") as f:
            f.write(DRIVER)

        col = Collection(pm.collectionPath())
        model = col.models.new("JitenTestJP")
        for fname in ("Expression", "ExpressionReading", "MainDefinition", "MiscInfo"):
            col.models.add_field(model, col.models.new_field(fname))
        tmpl = col.models.new_template("Card 1")
        tmpl["qfmt"] = "{{Expression}}"
        tmpl["afmt"] = "{{FrontSide}}<hr>{{ExpressionReading}}<br>{{MainDefinition}}"
        col.models.add_template(model, tmpl)
        col.models.add(model)

        did_a = int(col.decks.id("Deck A"))
        did_b = int(col.decks.id("Deck B"))
        did_c = int(col.decks.id("Deck C"))

        def add_card(did: int, expr: str, reading: str, defn: str, wid: int) -> int:
            n = col.new_note(model)
            n["Expression"] = expr
            n["ExpressionReading"] = reading
            n["MainDefinition"] = defn
            n["MiscInfo"] = f"<!-- jiten:{wid}:0 -->"
            col.add_note(n, did)
            return int(n.cards()[0].id)

        a_neko = add_card(did_a, "猫", "ねこ", "cat", 101)
        b_neko = add_card(did_b, "猫", "ねこ", "cat", 101)
        a_inu = add_card(did_a, "犬", "いぬ", "dog", 102)
        b_inu = add_card(did_b, "犬", "いぬ", "dog", 102)
        a_sakana = add_card(did_a, "魚", "さかな", "fish", 104)
        c_sakana = add_card(did_c, "魚", "さかな", "fish", 104)
        a_tori = add_card(did_a, "鳥", "とり", "bird", 103)
        b_tori = add_card(did_b, "鳥", "とり", "bird", 103)

        auth = col.sync_login("testuser", "testpass", endpoint)
        auth.endpoint = endpoint
        col.full_upload_or_download(auth=auth, server_usn=None, upload=True)
        col.close()

        pm.set_custom_sync_url(endpoint)
        pm.set_sync_key(auth.hkey)
        pm.set_sync_username("testuser")
        pm.profile["syncMedia"] = False
        pm.profile["autoSync"] = False
        pm.save()

        meta_path = os.path.join(addon_dir, "meta.json")
        meta = {
            "config": {
                "profiles": {
                    "Test": {
                        "setup_done": True,
                        "sync_enabled": False,
                        "coverage": {"enabled": False},
                        "importer": {"enabled": True, "enable_deck_updates": False},
                        "card_info": {"enabled": False},
                        "deck_tools": {
                            "enabled": True,
                            "auto_suspend_duplicates": True,
                            "auto_suspend_cross_notetype": False,
                        },
                    }
                }
            }
        }
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f)

        user_files = os.path.join(addon_dir, "user_files")
        os.makedirs(user_files, exist_ok=True)
        sys.path.insert(0, ROOT)
        from jiten_suite.imported_decks import ImportedDeckLink, ImportedDeckStore

        imp_store = ImportedDeckStore(user_files)
        imp_store.record("Test", ImportedDeckLink(anki_deck_id=did_a, jiten_deck_id=1001, anki_deck_name="Deck A"))
        imp_store.record("Test", ImportedDeckLink(anki_deck_id=did_b, jiten_deck_id=1002, anki_deck_name="Deck B"))

        phone_col_path = os.path.join(phone_dir, "collection.anki2")
        phone_col = Collection(phone_col_path)
        phone_auth = phone_col.sync_login("testuser", "testpass", endpoint)
        phone_auth.endpoint = endpoint
        phone_col.full_upload_or_download(auth=phone_auth, server_usn=None, upload=False)
        assert phone_col.get_card(b_neko).queue == 0
        phone_col.close()

        anki_bin = shutil.which("anki") or "/usr/bin/anki"
        cfg = {
            "a_neko": a_neko, "b_neko": b_neko,
            "a_inu": a_inu, "b_inu": b_inu,
            "a_tori": a_tori, "b_tori": b_tori,
            "a_sakana": a_sakana, "c_sakana": c_sakana,
        }
        signal_base = os.path.join(work, "sig")
        phone_checks: list[tuple[str, bool, str]] = []

        def run_desktop_phase(phase: str, phone_handlers: dict) -> tuple[int, str, dict]:
            out_path = os.path.join(work, f"{phase}.json")
            env = dict(
                os.environ,
                TMPDIR=private_tmp,
                QT_QPA_PLATFORM="offscreen",
                XDG_DATA_HOME=xdg_data,
                SYNC_ENDPOINT=endpoint,
                JITEN_SYNC_TEST_OUT=out_path,
                JITEN_SYNC_TEST_CFG=json.dumps(cfg),
                JITEN_SYNC_TEST_PHASE=phase,
                JITEN_SYNC_TEST_SIGNAL=signal_base,
            )
            proc = subprocess.Popen(
                [sys.executable, anki_bin, "-b", desktop_base, "-p", "Test"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            handled: set[str] = set()
            deadline = time.time() + 120
            while proc.poll() is None and time.time() < deadline:
                for tag, fn in phone_handlers.items():
                    go_file = f"{signal_base}.{tag}.go"
                    if tag not in handled and os.path.exists(go_file):
                        handled.add(tag)
                        fn()
                        with open(f"{signal_base}.{tag}.done", "w", encoding="utf-8") as f:
                            f.write("done")
                time.sleep(0.05)
            output, _ = proc.communicate(timeout=30)
            res = json.load(open(out_path, encoding="utf-8")) if os.path.exists(out_path) else {"steps": [], "errors": ["no results"]}
            return proc.returncode, output, res

        def phone_review_batch1():
            time.sleep(0.15)
            pc = Collection(phone_col_path)
            try:
                pc.sync_collection(phone_auth, sync_media=False)
                phone_answer(pc, a_neko, GOOD)    # Good -> should suspend b_neko
                phone_answer(pc, a_inu, AGAIN)    # Again -> must NOT suspend b_inu
                phone_answer(pc, a_sakana, GOOD)  # Good -> must NOT suspend unrelated c_sakana
                pc.sync_collection(phone_auth, sync_media=False)
            finally:
                pc.close()

        def phone_verify_neko():
            pc = Collection(phone_col_path)
            try:
                pc.sync_collection(phone_auth, sync_media=False)
                c = pc.get_card(b_neko)
                tags = list(c.note().tags)
                phone_checks.append(("Phone received Deck B 猫 suspension after 2nd Desktop sync", c.queue == -1, f"queue={c.queue}"))
                phone_checks.append(("Phone received jiten::suspended tag on Deck B 猫", "jiten::suspended" in tags, str(tags)))
            finally:
                pc.close()

        def phone_review_tori():
            time.sleep(0.15)
            pc = Collection(phone_col_path)
            try:
                phone_answer(pc, a_tori, GOOD)  # Good -> downloaded during Desktop closing sync
                pc.sync_collection(phone_auth, sync_media=False)
            finally:
                pc.close()

        code1, out1, res1 = run_desktop_phase(
            "main",
            {
                "phone_review_batch1": phone_review_batch1,
                "phone_verify_neko": phone_verify_neko,
                "phone_review_tori": phone_review_tori,
            },
        )

        db_conn = sqlite3.connect(os.path.join(desktop_base, "Test", "collection.anki2"))
        q_tori_after_close = db_conn.execute("select queue from cards where id = ?", (b_tori,)).fetchone()[0]
        db_conn.close()
        st_conn = sqlite3.connect(os.path.join(user_files, "sync_state.sqlite"))
        raw_cursor = st_conn.execute("select data from meta where profile = ?", ("dup_cursor:Test",)).fetchone()
        st_conn.close()
        pending_after_close = json.loads(raw_cursor[0]).get("pending_cids") if raw_cursor else None
        phone_checks.append((
            "Closing sync skipped mutating Deck B 鳥 (stays queue=0)",
            q_tori_after_close == 0,
            f"queue={q_tori_after_close}",
        ))
        phone_checks.append((
            "Closing sync persisted pending_cids for 鳥",
            pending_after_close == [a_tori],
            f"pending={pending_after_close}",
        ))

        def phone_verify_tori():
            pc = Collection(phone_col_path)
            try:
                pc.sync_collection(phone_auth, sync_media=False)
                c = pc.get_card(b_tori)
                tags = list(c.note().tags)
                phone_checks.append(("Phone received Deck B 鳥 suspension after Desktop reopen + sync", c.queue == -1, f"queue={c.queue}"))
                phone_checks.append(("Phone received jiten::suspended tag on Deck B 鳥", "jiten::suspended" in tags, str(tags)))
            finally:
                pc.close()

        code2, out2, res2 = run_desktop_phase("reopen", {"phone_verify_tori": phone_verify_tori})

        all_ok = True
        for label, code, out_txt, res in (
            ("Phase 1 (live sync + undo/redo + closing sync)", code1, out1, res1),
            ("Phase 2 (reopen catch-up + sync back to phone)", code2, out2, res2),
        ):
            print(f"\n=== {label} (exit={code}) ===")
            for name, passed, detail in res["steps"]:
                print(f"  {'PASS' if passed else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not passed else ""))
                all_ok &= passed
            for err in res["errors"]:
                print(f"  ERROR  {err.strip()}")
                all_ok = False
            if not res.get("done"):
                print("  FAIL  driver did not finish")
                all_ok = False
            if code != 0:
                print(f"  FAIL  nonzero exit code {code}")
                all_ok = False
            tbs = [ln for ln in out_txt.splitlines() if "Traceback" in ln]
            if tbs:
                print(f"  FAIL  tracebacks in Anki stdout/stderr: {tbs[:3]}")
                all_ok = False

        print("\n=== Phone & On-Disk Closing-Sync Checks ===")
        for name, passed, detail in phone_checks:
            print(f"  {'PASS' if passed else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not passed else ""))
            all_ok &= passed

        print("\n" + ("ALL PASSED!" if all_ok else "SOME CHECKS FAILED!"))
        return 0 if all_ok else 1
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
