"""Each chat folder says which data format it's in, and AGI checks that before reading or writing it. A new folder is marked, an unmarked alpha.5 folder is checked and
marked, and a folder in a newer or unknown format is left byte for byte as it is, with a message saying why."""

import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
from test_store import SCRATCH, StoreFixture  # noqa: E402

from agi import backup, room_format, store  # noqa: E402


def snapshot(folder):
    return {path.relative_to(folder).as_posix(): path.read_bytes()
            for path in sorted(Path(folder).rglob("*")) if path.is_file() and path.suffix != ".lock"}


class RoomFormatTests(StoreFixture):
    def marker(self):
        return json.loads((Path(self.directory.name) / room_format.MARKER).read_text())

    def test_a_chat_is_marked_with_the_current_format_by_its_first_message(self):
        store.append_message("user", "hello")
        self.assertEqual(self.marker()["format"], room_format.FORMAT)

    def test_an_unmarked_alpha5_chat_is_checked_then_marked_with_its_messages_untouched(self):
        store.append_message("user", "written before markers existed")
        folder = Path(self.directory.name)
        (folder / room_format.MARKER).unlink()
        room_format._checked = None
        before = snapshot(folder)
        self.assertEqual([m["text"] for m in store.read_messages()][-1:], ["written before markers existed"])
        after = snapshot(folder)
        self.assertEqual(after.pop(room_format.MARKER) and after, before)

    def test_a_newer_format_is_refused_with_its_version_and_nothing_changes(self):
        store.append_message("user", "hello")
        folder = Path(self.directory.name)
        (folder / room_format.MARKER).write_text(json.dumps({"format": room_format.FORMAT + 1,
                                                             "written_by": "0.3.0"}))
        before = snapshot(folder)
        for attempt in (lambda: store.append_message("user", "from an older AGI"), store.read_messages):
            with self.assertRaisesRegex(room_format.RoomFormatError, r"newer format, 2 \(saved by AGI 0\.3\.0\)\. "
                                                                     "Update AGI"):
                attempt()
        self.assertEqual(snapshot(folder), before)

    def unmarked(self):
        folder = Path(self.directory.name)
        (folder / room_format.MARKER).unlink(missing_ok=True)
        room_format._checked = None
        return folder

    def test_an_alpha5_counter_behind_the_journal_or_a_torn_last_line_is_still_alpha5(self):
        # the store writes seq after the durable append and recovers an unfinished last line itself
        store.append_message("user", "one")
        store.append_message("user", "two")
        folder = self.unmarked()
        (folder / "seq").write_text("1\n")
        day = sorted((folder / "chat").glob("*.jsonl"))[-1]
        with day.open("ab") as log:
            log.write(b'{"id": 3, "sender": "us')
        room_format.check(folder)
        self.assertEqual(self.marker()["format"], room_format.FORMAT)
        (folder / room_format.MARKER).unlink()
        (folder / "seq").unlink()
        room_format._checked = None
        room_format.check(folder)

    def test_a_first_open_never_replaces_a_marker_another_process_published(self):
        # two first opens: the loser's publication must not overwrite the winner, even a newer one
        folder = self.unmarked()
        newer = json.dumps({"format": room_format.FORMAT + 1}).encode()
        (folder / room_format.MARKER).write_bytes(newer)
        room_format._publish(folder)
        self.assertEqual((folder / room_format.MARKER).read_bytes(), newer)
        self.assertEqual([p.name for p in folder.glob(f".{room_format.MARKER}.*")], [])

    def test_an_unmarked_folder_that_isnt_alpha5_is_refused_untouched(self):
        folder = Path(self.directory.name)
        (folder / room_format.MARKER).unlink(missing_ok=True)
        (folder / "seq").write_text("not a number\n")
        room_format._checked = None
        before = snapshot(folder)
        with self.assertRaisesRegex(room_format.RoomFormatError, "isn't in a format AGI knows"):
            store.append_message("user", "hello")
        self.assertEqual(snapshot(folder), before)
        (folder / "seq").write_text("  \n")             # empty: the store's int("") would fail its first write
        before = snapshot(folder)
        with self.assertRaisesRegex(room_format.RoomFormatError, "isn't in a format AGI knows"):
            room_format.check(folder)
        self.assertEqual(snapshot(folder), before)


class RestoreTests(unittest.TestCase):
    def test_a_backup_of_a_newer_format_is_refused_before_anything_is_restored(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as folder:
            archive = Path(folder) / "newer.zip"
            marker = json.dumps({"format": room_format.FORMAT + 1}).encode()
            with zipfile.ZipFile(archive, "w") as out:
                out.writestr("backup.json", json.dumps({"format": 2, "files": {"format.json": 1_800_000_000}}))
                out.writestr("conversation/format.json", marker)
            destination = Path(folder) / "restored"
            with self.assertRaisesRegex(ValueError, "newer format"):
                backup.restore(archive, destination)
            self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
