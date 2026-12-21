"""Recover real saved chat, cursor and draft state from a backup."""

from base64 import b64decode
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import backup, cli, membership, on_demand, store, ui_state


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(
            prefix="agi-backup-", dir=os.environ.get("AGI_SCRATCH"),
        )))
        self.data = self.root / "chat-data"
        from tests.scratch_chat import native_room
        native_room(self.data)
        self.stack.enter_context(self.use_conversation(self.data))
        self.first = store.append_message("user", "A first message")["id"]
        self.next = store.append_message("user", "Still unread")["id"]
        store.set_ack("codex", self.first)
        ui_state.mark_read(self.first)

    def use_conversation(self, directory):
        return mock.patch.multiple(store, DATA_DIR=directory, CHAT_DIR=directory / "chat",
                                   CURSOR_DIR=directory / "cursors")

    def test_restore_keeps_the_room_tracking_boundary_and_closed_question(self):
        question = store.append_message("claude", "Pick one",
                                        decision_prompt=dict(project="test", choices=["1a", "1b"]))
        store.close_decision("user", question["id"], revision=question["id"], reason="withdrawn")
        expected = store.list_decisions()
        restored = backup.restore(backup.create(), self.root / "restored")
        with self.use_conversation(restored), mock.patch.object(store, "_decision_start", side_effect=AssertionError):
            self.assertEqual(store.list_decisions(), expected)

    def test_removal_snapshot_restore_and_read_only_inventory(self):
        png = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg==")
        image = store.attach(png)
        message = store.append_message("user", "Picture fixture to remove", attachments=[image])
        number = message["id"]
        member = "conversation/" + image["path"]
        old = backup.create()
        original = old.read_bytes()
        with zipfile.ZipFile(old) as archive:
            self.assertEqual(archive.read(member), png)
        with mock.patch.object(store, "_cleanup_removed_images", side_effect=OSError), self.assertRaises(OSError):
            store.remove_message(number)
        new = backup.create()  # must finish the intent before collecting files
        with zipfile.ZipFile(new) as archive:
            day, = [name for name in archive.namelist() if name.startswith("conversation/chat/")]
            data = archive.read(day)
            self.assertNotIn(b"Picture fixture to remove", data)
            self.assertIn(b"Still unread", data)
            self.assertNotIn(member, archive.namelist())
            self.assertEqual(json.loads(data.splitlines()[-1])["removal_of"], number)
        recovered = backup.restore(new, self.root / "recovered")
        with self.use_conversation(recovered):
            tombstone, receipt = store.read_messages(number - 1)
            self.assertTrue(tombstone["removed"])
            self.assertEqual(store.remove_message(number), receipt)
            self.assertFalse(store.attachment_path(image).exists())

        broken = old.parent / "agi-20010101T120000.000000Z.zip"
        broken.write_bytes(b"not a zip")
        (old.parent / "agi-20019999T120000.000000Z.zip").write_bytes(b"not a managed name")
        absent = old.parent / "agi-20010102T120000.000000Z.zip"
        with zipfile.ZipFile(old) as source, zipfile.ZipFile(absent, "w") as archive:
            archive.writestr("conversation/chat/../other.jsonl", source.read(day))
            archive.writestr(day, source.read(day).splitlines(keepends=True)[1])
        self.assertEqual(backup.message_removal_copies(number), {"matches": [old], "unreadable": [broken]})
        self.assertEqual(old.read_bytes(), original)

    def test_inventory_directory_error_is_not_a_removal_failure(self):
        archive = backup.create()
        moved = archive.parent.rename(self.root / "moved")
        archive.parent.symlink_to(moved, target_is_directory=True)
        receipt = store.remove_message(self.first)
        with self.assertRaises(ValueError):
            backup.message_removal_copies(self.first)
        self.assertEqual(store.remove_message(self.first), receipt)

    def test_cli_restores_recent_draft_and_both_read_positions(self):
        older = ui_state.DraftSession()
        self.addCleanup(older.close)
        older.save("Earlier draft", 13, {}, 0)
        latest = ui_state.DraftSession()
        self.addCleanup(latest.close)
        latest.save("Latest draft", 12, {}, 0)
        # Separate the fixtures even when both saves land in one filesystem timestamp tick.
        older_time = latest.path.stat().st_mtime_ns - 1_000_000_000
        os.utime(older.path, ns=(older_time, older_time))
        item = store.add_personal_todo("Review the recovered example")
        membership.observe("claude", "selected-session")
        membership.request_join("claude", "selected-session", workspace=str(self.data.parent))
        ui_state.set_user_setting("notifications", False)
        # the retired admin relay's cursor (T26933) is no longer part of the chat's data
        receipt = self.data / "admin-mentions/cursor.json"
        receipt.parent.mkdir()
        receipt.write_text('{"acked":1}')
        (self.data / "ui/sounds.log").write_text("playing sound")
        original = {p.relative_to(self.data): p.read_bytes() for p in self.data.rglob("*") if p.is_file()}
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["backup"]), 0)
        archive = Path(output.getvalue().strip())
        self.assertEqual(archive.parent, self.root / "chat-data-backups")
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        with zipfile.ZipFile(archive) as contents:
            self.assertIsNone(contents.testzip())
            record = json.loads(contents.read("backup.json"))
            self.assertNotIn("ui/sounds.log", record["files"])
            self.assertNotIn("admin-mentions/cursor.json", record["files"])
        recovered = self.root / "recoveries" / "today" / "recovered chat"
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["restore", str(archive), "--into", str(recovered)]), 0)
        self.assertIn(f"AGI_DATA='{recovered}'", output.getvalue())
        after = {p.relative_to(self.data): p.read_bytes() for p in self.data.rglob("*") if p.is_file()}
        self.assertEqual(original, after)
        with self.use_conversation(recovered):
            self.assertEqual(ui_state.get_read_marker(), self.first)
            self.assertEqual(store.get_ack("codex"), self.first)
            self.assertEqual([row["id"] for row in store.read_messages(self.first) if row["kind"] == "msg"],
                             [self.next])
            self.assertEqual(store.list_todos()[0]["id"], item["id"])
            self.assertIsNone(store.list_todos()[0]["source_id"])
            self.assertEqual(membership.status("claude")["session"], "selected-session")
            self.assertEqual(membership.workspace("claude", "selected-session"), str(self.data.parent))
            self.assertFalse(membership.status("claude")["reachable"])
            self.assertFalse(membership.can_deliver("claude", "selected-session"))
            self.assertFalse(json.loads((recovered / "ui/settings.json").read_text())["notifications"])
            draft = ui_state.DraftSession()
            try:
                self.assertEqual(draft.restored["draft"], "Latest draft")
            finally:
                draft.close()
        with redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["restore", str(archive), "--into", str(recovered)]), 1)

    def test_on_demand_binding_restores_detached_with_only_portable_fields(self):
        store.configure_agent("reviewer", "Reviewer", "violet")
        store.configure_agent("former", "Former reviewer", "violet")
        historical = store.append_message("former", "Historical review.")
        store.set_ack("reviewer", self.first)
        runner = on_demand.Agent("reviewer")
        runner._save(dict(
            adapter="command", conversation="saved-fixture", model="model-fixture", floor=self.first,
            attempted=historical["id"], enabled=True, status="working", error="runtime only",
            workspace="/private/workspace", executable="/private/executable", tools=["private"],
        ))
        membership.observe("reviewer", "saved-fixture")
        membership.request_join("reviewer", "saved-fixture")
        with store._locked(exclusive=True):
            profiles = store.agent_profiles()
            del profiles["former"]
            store._atomic_json(store.DATA_DIR / "agents.json", profiles)
        original = runner._path(".json").read_bytes()

        archive = backup.create()
        with zipfile.ZipFile(archive) as contents:
            manifest = json.loads(contents.read("backup.json"))
            self.assertEqual(manifest["agent_bindings"], {
                "reviewer": dict(adapter="command", conversation="saved-fixture", model="model-fixture", floor=self.first),
            })
            self.assertFalse(any(name.startswith("conversation/bridge/") for name in contents.namelist()))
        restored = backup.restore(archive, self.root / "recoveries" / "today" / "restored")
        self.assertEqual(runner._path(".json").read_bytes(), original)
        with self.use_conversation(restored):
            recovered = on_demand.Agent("reviewer")
            state = recovered.status()
            self.assertEqual((state["enabled"], state["status"], state["conversation"]), (False, "stopped", "saved-fixture"))
            self.assertEqual((state["floor"], state["attempted"], store.get_ack("reviewer")),
                             (self.first, self.first, self.first))
            self.assertEqual(store.read_messages(historical["id"] - 1)[0], historical)
            self.assertFalse(membership.can_deliver("reviewer", "saved-fixture"))
            self.assertEqual(on_demand.login_start(), {})
            with self.assertRaisesRegex(ValueError, "reconnect this recovered binding"):
                recovered.resume()

    def test_refuses_moving_snapshot_and_keeps_previous_backup(self):
        target = self.root / "existing.zip"
        target.write_bytes(b"earlier copy")
        with self.assertRaises(FileExistsError):
            backup.create(target)
        self.assertEqual(target.read_bytes(), b"earlier copy")
        target = self.root / "new.zip"
        draft = ui_state.DraftSession()
        self.addCleanup(draft.close)
        draft.save("First draft", 11)
        original_inode = draft.path.stat().st_ino
        copy_file = backup.shutil.copyfileobj

        def copy_with_atomic_rewrite(source, destination):
            if os.fstat(source.fileno()).st_ino == original_inode:
                draft.save("Edited draft", 12)
            copy_file(source, destination)

        with mock.patch.object(backup.shutil, "copyfileobj", side_effect=copy_with_atomic_rewrite):
            with self.assertRaisesRegex(ValueError, "changed during backup"):
                backup.create(target)
        self.assertFalse(target.exists())
        self.assertEqual(list(self.root.glob(".agi-backup-*")), [])

    def test_earlier_backup_is_refused_without_publishing(self):
        archive = self.root / "previous.zip"
        with zipfile.ZipFile(archive, "w") as contents:
            contents.writestr("backup.json", json.dumps({"format": 1, "files": {}, "participant_bindings": {}}))
        before = archive.read_bytes()
        destination = self.root / "restored"
        with self.assertRaisesRegex(ValueError, "unsupported"):
            backup.restore(archive, destination)
        self.assertFalse(destination.exists())
        self.assertEqual(archive.read_bytes(), before)

    def test_invalid_backup_leaves_no_restored_directory(self):
        archive = self.root / "incomplete.zip"
        with zipfile.ZipFile(archive, "w") as contents:
            contents.writestr("backup.json", json.dumps({"format": 2, "files": {"seq": 0}}))
        destination = self.root / "missing-parent" / "restored"
        with self.assertRaisesRegex(ValueError, "does not match"):
            backup.restore(archive, destination)
        self.assertFalse(destination.parent.exists())
        self.assertEqual(list(self.root.glob(".agi-restore-*")), [])


if __name__ == "__main__":
    unittest.main()
