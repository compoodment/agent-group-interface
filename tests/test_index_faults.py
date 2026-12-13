"""Verify that journal reads and retries recover from disposable index faults."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import importlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import Barrier
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import history_view, journal_index, store
from agi.journal_index import Store

ROOT = Path(__file__).resolve().parents[1]
BOOT_A = "00000000-0000-4000-8000-00000000000a"
BOOT_B = "00000000-0000-4000-8000-00000000000b"
KILLED_SEND = """
import os, signal, sys
sys.path.insert(0, sys.argv[1])
from agi import store
store._INDEX_BYTES = 0
original = store._append_line

def killing(path, data):
    if sys.argv[2] == "before":
        os.kill(os.getpid(), signal.SIGKILL)
    original(path, data)
    os.kill(os.getpid(), signal.SIGKILL)

store._append_line = killing
store.append_message("user", "Killed send", request_id=sys.argv[3])
"""


class IndexFaultTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")))
        self.addCleanup(importlib.reload, store)
        from tests.scratch_chat import native_room
        native_room(directory)
        self.enterContext(patch.dict(os.environ, AGI_DATA=directory))
        importlib.reload(store)
        self.enterContext(patch.object(store, "_INDEX_BYTES", 0))
        self.index = Store(directory)

    def alter_index(self, sql, *params):
        with closing(sqlite3.connect(self.index.path)) as db, db:
            db.execute(sql, params)

    def alter_index_without_guards(self, sql, *params):
        with closing(sqlite3.connect(self.index.path)) as db, db:
            guards = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            self.assertEqual(set(guards), journal_index.GUARD_NAMES)
            for name in guards:
                db.execute(f'DROP TRIGGER "{name}"')
            db.execute(sql, params)
            for name in sorted(guards):
                db.execute(guards[name])

    def drop_index_guards(self):
        with closing(sqlite3.connect(self.index.path)) as db, db:
            for name in journal_index.GUARD_NAMES:
                db.execute(f'DROP TRIGGER "{name}"')

    def test_corrupt_index_row_cannot_hide_committed_history(self):
        first = store.append_message("user", "First message")
        second = store.append_message("user", "Second message")
        self.assertEqual(store.read_messages(), [first, second])
        stamp = self.index._stamp()
        with patch.object(Store, "_stamp", return_value=stamp):
            with self.subTest("incorrect search text at a fixed stat stamp"):
                self.alter_index("UPDATE record SET folded=? WHERE id=?", b"unrelated", first["id"])
                self.assertEqual(history_view.find("first message"), {"messages": [first], "more": False})
                self.assertEqual(history_view.find("unrelated"), {"messages": [], "more": False})
            with self.subTest("missing row at a fixed stat stamp"):
                self.alter_index("DELETE FROM record WHERE id=?", first["id"])
                self.assertEqual(store.read_messages(), [first, second])

    def test_missing_index_receipt_cannot_duplicate_a_send(self):
        request = "1" * 32
        first = store.append_message("user", "Send once", request_id=request)
        self.assertEqual(store.find_request(request), first)
        stamp = self.index._stamp()
        with patch.object(Store, "_stamp", return_value=stamp):
            self.alter_index("UPDATE record SET request=NULL WHERE id=?", first["id"])
            self.assertEqual(store.append_message("user", "Send once", request_id=request), first)
            self.assertEqual(store.find_request(request), first)
            with patch.object(store, "_INDEX_BYTES", sys.maxsize):
                self.assertEqual(store.read_messages(), [first])

    def test_same_stamp_replace_conflicts_cannot_hide_search_or_a_receipt(self):
        request = "4" * 32
        first = store.append_message("user", "Replace once", request_id=request)
        self.assertEqual(store.find_request(request), first)
        stamp = self.index._stamp()
        with patch.object(Store, "_stamp", return_value=stamp):
            for replacement_id in (first["id"], first["id"] + 100):
                with self.subTest(replacement_id=replacement_id):
                    with closing(sqlite3.connect(self.index.path)) as db:
                        current = db.execute("SELECT * FROM record WHERE id=?", (first["id"],)).fetchone()
                    replacement = (replacement_id, current[1], current[2], request, current[4], current[5],
                                   b"x" * len(current[6]), current[7])
                    self.alter_index("INSERT OR REPLACE INTO record VALUES (?,?,?,?,?,?,?,?)", *replacement)
                    self.assertEqual(history_view.find("replace once"), {"messages": [first], "more": False})
                    self.assertEqual(store.find_request(request), first)
                    self.assertEqual(store.append_message("user", "Replace once", request_id=request), first)

    def test_old_index_without_guards_is_rebuilt_once(self):
        first = store.append_message("user", "Install missing guards")
        self.assertEqual(store.read_messages(), [first])
        self.drop_index_guards()
        (self.index.cache / "lock").write_bytes(self.index._stamp())
        discard = Store.discard
        discarded = []

        def watched(instance):
            discarded.append(instance.path.exists())
            return discard(instance)

        with patch.object(Store, "discard", watched):
            self.assertEqual(store.read_messages(), [first])
            self.assertEqual(len(discarded), 1)
            with closing(sqlite3.connect(self.index.path)) as db:
                self.assertEqual({name for name, in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger'")}, journal_index.GUARD_NAMES)
            self.assertEqual(store.read_messages(), [first])
            self.assertEqual(len(discarded), 1)

    def index_row(self, number):
        with closing(sqlite3.connect(self.index.path)) as db:
            return db.execute("SELECT request,folded FROM record WHERE id=?", (number,)).fetchone()

    def test_the_index_skips_syncs_only_with_a_boot_and_mount_id(self):
        # T23216: on a USB drive a checkpoint's sync stalled single sends for up to 32 s
        for boot, mount, mode in ((BOOT_A, "60", 0), (None, "60", 1), (BOOT_A, None, 1)):   # 0 OFF, 1 NORMAL
            with (self.subTest(boot=boot, mount=mount), patch.object(journal_index, "boot_id", lambda boot=boot: boot),
                  patch.object(journal_index, "mount_id", lambda path, mount=mount: mount)):
                seen = []
                connect = sqlite3.connect

                def watched(*args, **kwargs):
                    db = connect(*args, **kwargs)
                    seen.append(db)
                    return db

                with patch.object(journal_index.sqlite3, "connect", watched), self.index.indexed():
                    self.assertEqual(seen[-1].execute("PRAGMA synchronous").fetchone()[0], mode)

    def test_an_index_from_an_earlier_boot_or_mount_is_rebuilt_before_a_retry(self):
        # A power cut or an unplugged drive can keep the file's metadata while its data pages are stale but
        # internally valid (Codex, #23360). The same boot and mount trust the stamp; a new one must rebuild first.
        for change in ("boot", "mount", "mount unknown", "boot unknown"):
            with self.subTest(change=change):
                self.stale_index_is_rebuilt(change)

    def test_an_index_kept_with_syncs_is_rebuilt_when_ids_become_known(self):
        # the reverse crossing (Codex, #23396): NORMAL first, then a known boot and mount
        self.stale_index_is_rebuilt("known", start=(None, None))

    def stale_index_is_rebuilt(self, change, start=(BOOT_A, "60")):
        request = str(len(store.read_messages()) % 10 + 1)[-1] * 31 + str(len(change))[-1]
        before = store.read_messages()
        with (patch.object(journal_index, "boot_id", lambda: start[0]),
              patch.object(journal_index, "mount_id", lambda path: start[1])):
            first = store.append_message("user", f"Send once {change}", request_id=request)
            status = store.window_status()
            self.alter_index_without_guards(
                "UPDATE record SET request=NULL, folded=? WHERE id=?", b"unrelated", first["id"])
            (self.index.cache / "lock").write_bytes(self.index._stamp())   # the metadata survived the cut
            self.assertEqual(store.read_messages(), [*before, first])
            self.assertEqual(self.index_row(first["id"]), (None, b"unrelated"))   # trusted within this boot
        boot, mount = {"boot": (BOOT_B, "60"), "mount": (BOOT_A, "61"), "mount unknown": (BOOT_A, None),
                       "boot unknown": (None, "60"), "known": (BOOT_A, "60")}[change]
        with (patch.object(journal_index, "boot_id", lambda: boot),
              patch.object(journal_index, "mount_id", lambda path: mount)):
            self.assertEqual(store.append_message("user", f"Send once {change}", request_id=request), first)
            self.assertEqual(self.index_row(first["id"])[0], request)    # rebuilt from the log
            self.assertNotEqual(self.index_row(first["id"])[1], b"unrelated")
            with patch.object(store, "_INDEX_BYTES", sys.maxsize):
                self.assertEqual(store.read_messages(), [*before, first])   # one record in the log itself
            self.assertEqual(history_view.find(f"send once {change}"), {"messages": [first], "more": False})
            self.assertEqual(store.window_status()[:3], status[:3])

    def test_an_older_process_and_a_new_one_share_the_index_without_rebuilds(self):
        # An open screen or agent from before this change keeps reading the same index (Codex, #23370, #23372)
        store.append_message("user", "Shared")
        with (patch.object(journal_index, "boot_id", lambda: BOOT_A),
              patch.object(journal_index, "mount_id", lambda path: "60")):
            store.read_messages()
            built = self.index.path.stat().st_ino
            for older in (True, False, True, False):
                # code from before this change neither reads nor writes the identity file, and keeps NORMAL
                with (patch.multiple(Store, identity=lambda self: None, _adopt=lambda self, identity: None)
                      if older else patch.dict({})):
                    store.append_message("user", f"Alternating {older}")
                    store.read_messages()
                self.assertEqual(self.index.path.stat().st_ino, built)

    def test_a_send_killed_before_or_after_its_append_is_kept_once(self):
        for when, number in (("before", "5"), ("after", "6")):
            with self.subTest(when=when):
                request = number * 32
                before = store.read_messages()
                child = subprocess.run([sys.executable, "-I", "-c", KILLED_SEND, str(ROOT), when, request],
                                       env=dict(os.environ), capture_output=True, timeout=60)
                self.assertEqual(child.returncode, -signal.SIGKILL, child.stderr)
                logged = [m for m in store.read_messages() if m.get("request_id") == request]
                self.assertEqual(len(logged), 0 if when == "before" else 1)
                retried = store.append_message("user", "Killed send", request_id=request)
                if logged:
                    self.assertEqual(retried, logged[0])                  # the original ID, not a second record
                with patch.object(store, "_INDEX_BYTES", sys.maxsize):
                    after = store.read_messages()
                self.assertEqual(after, [*before, retried])
                self.assertEqual(store.find_request(request), retried)

    def test_invalid_cached_offset_does_not_make_the_journal_unreadable(self):
        request = "2" * 32
        original = store.append_message("user", "Committed message", request_id=request)
        self.assertEqual(store.find_request(request), original)
        self.alter_index("UPDATE record SET offset=offset+1 WHERE id=?", original["id"])
        self.assertEqual(store.find_request(request), original)
        self.assertEqual(store.read_messages(), [original])

    def test_concurrent_retries_recover_an_unterminated_send_once(self):
        first = store.append_message("user", "Committed prefix")
        request = "3" * 32
        partial = dict(first, id=first["id"] + 1, text="Uncommitted text", request_id=request)
        suffix = json.dumps(partial).encode()
        path, = store.CHAT_DIR.glob("*.jsonl")
        with path.open("ab") as stream:
            stream.write(suffix)
        self.assertIsNone(store.find_request(request))
        start = Barrier(2, timeout=5)

        def send():
            start.wait()
            return store.append_message("user", "Retry after interruption", request_id=request)

        with ThreadPoolExecutor(max_workers=2) as pool:
            writes = [pool.submit(send) for _ in range(2)]
            original, replay = (write.result() for write in writes)
        self.assertEqual(original, replay)
        self.assertEqual(original["id"], first["id"] + 1)
        self.assertEqual(store.read_messages(), [first, original])
        recovered, = (store.DATA_DIR / "recovery").glob("*.partial")
        self.assertEqual(recovered.read_bytes(), suffix)

    def test_checkpoint_retains_helper_and_applies_historical_reminder_delivery(self):
        task = store.append_message("user", "Check the release")["id"]
        store.take_task("codex", task)
        todo = store.add_todo("claude", task, "Project", "Review release", "claude", "Check the notes")
        store.join_task("claude", task, todo_id=todo["id"])
        store.schedule_reminder("user", task, 1_800_000_000)
        prior = store.window_status()[3]
        self.assertEqual(prior.tasks[0]["helper_todos"], {"claude": [todo["id"]]})
        self.assertEqual(prior.tasks[0]["reminder_due"], 1_800_000_000)

        self.assertEqual(len(store.dispatch_due_reminders(now=1_800_000_001)), 1)
        indexed = store.window_status(prior)
        with patch.object(store, "_INDEX_BYTES", sys.maxsize):
            replayed = store.window_status()
        self.assertEqual(indexed[:3], replayed[:3])
        self.assertEqual(indexed[3][1:], replayed[3][1:])
        self.assertEqual(indexed[3].tasks[0]["helper_todos"], {"claude": [todo["id"]]})
        self.assertNotIn("reminder_due", indexed[3].tasks[0])


if __name__ == "__main__":
    unittest.main()
