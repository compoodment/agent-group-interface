"""Retiring an agent (T22848.1; Codex, #24814): its work moves on, its name stays, nothing new reaches it."""

import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from agi import membership, retire, store


class RetireTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        data = Path(stack.enter_context(tempfile.TemporaryDirectory(
            prefix="agi-retire-", dir=os.environ.get("AGI_SCRATCH"))))
        from tests.scratch_chat import native_room
        native_room(data)
        stack.enter_context(mock.patch.multiple(
            store, DATA_DIR=data, CHAT_DIR=data / "chat", CURSOR_DIR=data / "cursors"))
        store.configure_agent("helper", "Helper", "green")
        self.data = data

    def busy_helper(self):
        """A task it holds, a file claim, a to-do it owns but waits on codex for, one it acts next on, and a task
        handed to it that it hasn't taken."""
        asked = store.append_message("user", "@helper please check the thing")
        store.take_task("helper", asked["id"])
        store.append_message("helper", "docs/notes.md", kind="claim")
        owned = store.add_todo("helper", asked["id"], "AGI", "Owned", "helper", "codex reviews",
                               next_actor="codex", wait_for=None)
        acting = store.add_todo("codex", asked["id"], "AGI", "Acting", "codex", "helper does it", next_actor="helper")
        handed = store.append_message("user", "@codex take this one")
        store.take_task("codex", handed["id"])
        store.release_task("codex", handed["id"], handoff_to="helper", note="yours", result="started",
                           check="none yet", skills="none, because it only started")
        return asked["id"], owned["id"], acting["id"], handed["id"]

    def notices(self):
        return [m["text"] for m in store.read_messages(0) if m["sender"] == "system" and "retired" in m["text"]]

    def test_busy_without_a_destination_is_refused_and_lists_the_work(self):
        asked, owned, acting, handed = self.busy_helper()
        with self.assertRaisesRegex(ValueError, "--to") as caught:
            retire.retire("helper")
        for piece in (f"#{asked}", f"T{owned}", f"T{acting}", f"#{handed}", "docs/notes.md"):
            self.assertIn(piece, str(caught.exception))
        self.assertNotIn("helper", store.RETIRED)
        self.assertFalse((self.data / "retiring" / "helper.json").exists())

    def test_self_or_retired_destination_is_refused(self):
        self.busy_helper()
        with self.assertRaisesRegex(ValueError, "another agent"):
            retire.retire("helper", "helper")
        store.configure_agent("old", "Old", "red")
        retire.retire("old")
        with self.assertRaisesRegex(ValueError, "retired"):
            retire.retire("helper", "old")

    def test_retiring_moves_everything_keeps_the_name_and_blocks_new_work(self):
        asked, owned, acting, handed = self.busy_helper()
        result = retire.retire("helper", "codex")
        self.assertEqual(result["tasks"], [asked])
        claims = store.active_claims()
        self.assertNotIn("helper", claims.values())
        todos = {item["id"]: item for item in store.list_todos()}
        self.assertEqual((todos[owned]["owner"], todos[owned]["next_actor"]), ("codex", "codex"))
        self.assertEqual((todos[acting]["owner"], todos[acting]["next_actor"]), ("codex", "codex"))
        store.take_task("codex", asked)                         # handed on to codex
        store.take_task("claude", handed)                       # addressed to a retired agent: open to the others
        self.assertEqual(len(self.notices()), 1)
        self.assertIn("its work goes to codex", self.notices()[0])
        profile = store.agent_profiles()["helper"]
        self.assertEqual((profile["label"], profile.get("retired")), ("Helper", True))
        self.assertFalse((self.data / "retiring" / "helper.json").exists())
        for attempt in (lambda: store.append_message("helper", "I'm back"),
                        lambda: store.add_todo("codex", asked, "AGI", "New", "helper", "x"),
                        lambda: store.add_todo("codex", asked, "AGI", "New", "codex", "x", next_actor="helper"),
                        lambda: store.configure_agent("helper", "Helper 2", "green")):
            with self.assertRaisesRegex(ValueError, "retired"):
                attempt()

    def test_a_retired_session_cant_join_bind_resume_or_be_delivered_to(self):
        session = "11111111-1111-4111-8111-111111111111"
        store.configure_agent("second", "Second", "cyan", provider="claude")
        retire.retire("second")
        for attempt in (lambda: membership.bind("second", session),
                        lambda: membership.request_join("second", session),
                        lambda: membership.resume("second", session)):
            with self.assertRaisesRegex(ValueError, "retired"):
                attempt()
        self.assertFalse(membership.can_deliver("second", session))

    def test_a_crash_after_the_first_move_finishes_on_retry_without_repeats(self):
        asked, owned, acting, handed = self.busy_helper()
        real = store.update_todo
        calls = []

        def dies_after_one(*args, **kwargs):
            if calls:
                raise OSError("power cut")
            calls.append(args)
            return real(*args, **kwargs)
        with mock.patch.object(store, "update_todo", dies_after_one):
            with self.assertRaises(OSError):
                retire.retire("helper", "codex")
        self.assertIn("helper", store.RETIRED)                 # nothing new reaches it meanwhile
        self.assertTrue((self.data / "retiring" / "helper.json").exists())
        with self.assertRaisesRegex(ValueError, "--to codex"):
            retire.retire("helper", "claude")                   # the same destination only
        retire.retire("helper")                                 # finishes with the recorded destination
        todos = {item["id"]: item for item in store.list_todos()}
        self.assertEqual(todos[acting]["next_actor"], "codex")
        self.assertEqual(len(self.notices()), 1)
        self.assertIn(f"T{acting}", self.notices()[0])          # named although it moved on the retry
        retire.retire("helper")                                 # once more: nothing repeats
        self.assertEqual(len(self.notices()), 1)

    def racing(self, before):
        """Run `before` once, just before the next store lock is taken: a write that loses the race to it."""
        real, fired = store._locked, []

        def locked(*args, **kwargs):
            if not fired:
                fired.append(1)
                before()
            return real(*args, **kwargs)
        return mock.patch.object(store, "_locked", locked)

    def test_a_claim_or_assignment_racing_the_retirement_is_refused(self):
        # Codex, #24842: both succeeded when the retired check ran before the lock
        asked = store.append_message("user", "check")
        with self.racing(lambda: retire.retire("helper")):
            with self.assertRaisesRegex(ValueError, "retired"):
                store.append_message("helper", "late.md", kind="claim")
        store.configure_agent("other", "Other", "red")
        with self.racing(lambda: retire.retire("other")):
            with self.assertRaisesRegex(ValueError, "retired"):
                store.add_todo("codex", asked["id"], "AGI", "Late", "other", "verify")
        self.assertNotIn("helper", store.active_claims().values())

    def test_work_claimed_just_before_the_locked_start_still_moves(self):
        # Codex, #24842: a file claimed between the work list and the mark stayed with the retired agent
        real = store.begin_retirement

        def claim_first(*args):
            store.append_message("helper", "between.md", kind="claim")
            return real(*args)
        with mock.patch.object(store, "begin_retirement", claim_first):
            retire.retire("helper", "codex")
        self.assertNotIn("helper", store.active_claims().values())

    def test_a_crash_between_the_intent_and_the_mark_finishes_with_a_destination_given_later(self):
        # Codex, #24842: work that arrived before the mark made the retry fail, and --to was refused
        real, calls = store._atomic_json, []

        def dies_on_the_mark(path, value):
            if path.name == "agents.json" and not calls:
                calls.append(1)
                raise OSError("killed")
            return real(path, value)
        with mock.patch.object(store, "_atomic_json", dies_on_the_mark):
            with self.assertRaises(OSError):
                retire.retire("helper")                          # no work yet: no destination recorded
        self.assertNotIn("helper", store.RETIRED)
        asked = store.append_message("user", "check")
        late = store.add_todo("helper", asked["id"], "AGI", "Late", "helper", "verify")
        with self.assertRaisesRegex(ValueError, "--to"):
            retire.retire("helper")
        retire.retire("helper", "codex")
        self.assertEqual({item["id"]: item["owner"] for item in store.list_todos()}[late["id"]], "codex")
        self.assertEqual(len(self.notices()), 1)

    def test_a_second_run_that_finds_it_finished_creates_nothing(self):
        # Codex, #24849: the finished check ran outside the lock; a parallel run then made a new intent and notice
        self.busy_helper()
        real = store.begin_retirement

        def finished_meanwhile(*args):
            with mock.patch.object(store, "begin_retirement", real):
                retire.retire("helper", "codex")                    # the other run, all the way through
            return real(*args)
        with mock.patch.object(store, "begin_retirement", finished_meanwhile):
            result = retire.retire("helper", "codex")
        self.assertTrue(result.get("already"))
        self.assertFalse((self.data / "retiring" / "helper.json").exists())
        self.assertEqual(len(self.notices()), 1)

    def test_a_pending_destination_cant_be_retired_until_the_transfer_finishes(self):
        # Codex, #24849: helper -> second stopped halfway, then second -> codex left helper's to-do stranded
        asked, owned, acting, handed = self.busy_helper()
        store.configure_agent("second", "Second", "cyan")
        with mock.patch.object(store, "update_todo", side_effect=OSError("killed")):
            with self.assertRaises(OSError):
                retire.retire("helper", "second")
        with self.assertRaisesRegex(ValueError, "taking over helper"):
            retire.retire("second", "codex")
        self.assertNotIn("second", store.RETIRED)
        retire.retire("helper")
        retire.retire("second", "codex")
        owners = {item["id"]: (item["owner"], item["next_actor"]) for item in store.list_todos()}
        self.assertEqual(owners[acting], ("codex", "codex"))

    def test_losing_a_file_release_to_a_parallel_run_is_not_an_error(self):
        # Codex, #24852: the losing command reported "No active claim"
        self.busy_helper()
        real = store.append_message

        def other_run_first(sender, text, kind="msg", **kwargs):
            if kind == "release":
                real(sender, text, kind="release")            # the parallel run wins the release
            return real(sender, text, kind=kind, **kwargs)
        with mock.patch.object(store, "append_message", other_run_first):
            result = retire.retire("helper", "codex")
        self.assertEqual(result["files"], [])
        self.assertNotIn("helper", store.active_claims().values())
        self.assertEqual(len(self.notices()), 1)

    def test_a_crash_right_after_the_retired_mark_finishes_on_retry(self):
        asked, *_ = self.busy_helper()
        with mock.patch.object(store, "release_task", side_effect=OSError("killed")):
            with self.assertRaises(OSError):
                retire.retire("helper", "codex")
        with self.assertRaisesRegex(ValueError, "retired"):
            store.add_todo("codex", asked, "AGI", "New", "helper", "x")
        retire.retire("helper")
        self.assertNotIn("helper", store.active_claims().values())
        self.assertEqual(len(self.notices()), 1)

    def test_a_retired_agent_with_no_messages_keeps_its_name_in_lookups_and_backups(self):
        store.configure_agent("quiet", "Quiet One", "magenta")
        retire.retire("quiet")
        self.assertIn("quiet", store.AGENTS)
        self.assertEqual(store.agent_profiles()["quiet"]["label"], "Quiet One")
        from agi import agent_registry
        saved = json.loads((self.data / "agents.json").read_text())
        self.assertEqual(agent_registry.validate(saved)["quiet"]["retired"], True)   # a backup restores it
        from agi.ui import agents as ui_agents
        self.assertEqual(ui_agents.label("quiet"), "Quiet One")

    def test_an_agent_named_in_a_schedule_is_refused_until_the_setting_is_updated(self):
        import agi.schedules as schedules

        # the room runs a job whose turns name the agent, in the launcher's setting
        setting = [{"name": "Check", "every": 60, "turns": ["helper", "codex"],
                    "job": "check a change", "only_if_new": False}]
        with mock.patch.dict(os.environ, AGI_SCHEDULES=json.dumps(setting)):
            with self.assertRaisesRegex(ValueError, r"scheduled job Check.*AGI_SCHEDULES"):
                retire.retire("helper", to="codex")
        # nothing was marked or recorded: the agent can still be retired once the setting changes
        self.assertFalse(json.loads((self.data / "agents.json").read_text())["helper"].get("retired"))
        self.assertFalse((self.data / "retiring" / "helper.json").exists())

        # a schedule that doesn't name the agent doesn't block retirement
        with mock.patch.dict(os.environ, AGI_SCHEDULES=json.dumps(
                [{"name": "Check", "every": 60, "turns": ["codex"], "job": "check a change",
                  "only_if_new": False}])):
            result = retire.retire("helper", to="codex")
        self.assertFalse(result.get("already"))

    def test_a_retry_with_a_saved_intent_rechecks_the_schedules(self):
        # Claude, #25089: the setting may change between runs, so a retry with a saved intent rechecks too
        self.busy_helper()
        real_release = store.release_task

        def crash_after_the_intent(*args, **kwargs):
            raise RuntimeError("interrupted right after the mark")   # the intent and mark are already saved

        with mock.patch.object(store, "release_task", crash_after_the_intent):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                retire.retire("helper", to="codex")             # intent saved, mark set, nothing moved
        setting = [{"name": "Check", "every": 60, "turns": ["helper"], "job": "check a change",
                    "only_if_new": False}]
        with mock.patch.dict(os.environ, AGI_SCHEDULES=json.dumps(setting)):
            with self.assertRaisesRegex(ValueError, r"scheduled job Check.*AGI_SCHEDULES"):
                retire.retire("helper")                          # the retry rechecks the current setting
        result = retire.retire("helper", to="codex")             # setting clear: it finishes
        self.assertFalse(result.get("already"))
        self.assertEqual(len(self.notices()), 1)


if __name__ == "__main__":
    unittest.main()
