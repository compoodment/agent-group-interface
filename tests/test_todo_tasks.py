"""/todo and /tasks (agi/ui/todo_panel.py, agi/ui/tasks_panel.py): the board, its add, done and next flow, checks that
follow a request, and the lines under a request. Moved out of test_ui.py with the code they check (T24731)."""
import collections
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
SCRATCH = os.environ.get("AGI_SCRATCH") or tempfile.gettempdir()
import test_ui                  # its in-process screen (test_ui.ChipTests.screen), shared by the screen tests
from scratch_chat import native_room, setUpModule, tearDownModule  # noqa: F401  (a disposable chat, never the live one)


class OwnTodoTests(unittest.TestCase):
    """/todo add (#6054): when it's due is read from the end, shown for a yes/no, never guessed."""

    def test_the_forms_it_reads(self):
        import sys
        sys.path.insert(0, str(ROOT))
        from datetime import datetime, timezone
        from agi.ui import when
        now = datetime(2026, 11, 22, 15, 0, tzinfo=timezone.utc)          # a Sunday afternoon
        cases = {
            "check the release 30m": ("check the release", datetime(2026, 11, 22, 15, 30, tzinfo=timezone.utc)),
            "call back in 2h": ("call back", datetime(2026, 11, 22, 17, 0, tzinfo=timezone.utc)),
            "check the release tomorrow 9:00": ("check the release", datetime(2026, 11, 23, 9, 0, tzinfo=timezone.utc)),
            "review at 9:00": ("review", datetime(2026, 11, 23, 9, 0, tzinfo=timezone.utc)),   # passed: tomorrow
            "review 17:30": ("review", datetime(2026, 11, 22, 17, 30, tzinfo=timezone.utc)),
            "ship it fri 17:00": ("ship it", datetime(2026, 11, 27, 17, 0, tzinfo=timezone.utc)),
            "ship it sunday 9": ("ship it", datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)),  # today passed
            "taxes 2026-12-01": ("taxes", datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)),
            "read the docs": ("read the docs", None),
            "sunset 9": ("sunset 9", None),                              # not a day: no time, nothing guessed
        }
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(when.parse(text, now, zone=timezone.utc), expected)
        for bad in ("lunch 25:00", "trip 2026-13-40", "tomorrow 9:00", "check 999999999999999d"):
            with self.subTest(bad), self.assertRaises(ValueError):   # refused with guidance, never a crash
                when.parse(bad, now, zone=timezone.utc)

    def test_a_time_that_has_passed_is_refused_and_the_example_date_is_ahead(self):
        # #22917, T22907.1: past dates were saved as overdue at once, and the hint's date (2026-11-25) went stale
        import sys
        sys.path.insert(0, str(ROOT))
        from datetime import datetime, timezone
        from agi.ui import when
        now = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)
        for passed in ("taxes 2026-11-25", "taxes 2026-12-12 9:00", "standup today 9:00"):
            with self.subTest(passed), self.assertRaisesRegex(ValueError, "already passed"):
                when.parse(passed, now, zone=timezone.utc)
        self.assertEqual(when.parse("taxes 2026-12-12 16:00", now, zone=timezone.utc)[1],
                         datetime(2026, 12, 12, 16, 0, tzinfo=timezone.utc))
        self.assertEqual(when.example(now), "2026-12-19")
        with self.assertRaisesRegex(ValueError, "2026-12-19"):
            when.parse("trip 2026-13-40", now, zone=timezone.utc)

    def test_a_date_across_the_clock_change_keeps_its_own_offset(self):
        # Codex (#6086): typed in November, an April 9:00 must be stored as 9:00 summer time, not 10:00
        import sys
        sys.path.insert(0, str(ROOT))
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from agi.ui import when
        amsterdam = ZoneInfo("Europe/Amsterdam")
        november = datetime(2026, 11, 22, 15, 0, tzinfo=amsterdam)
        _, due = when.parse("Check the report 2027-04-01 9:00", november, zone=amsterdam)
        self.assertEqual(datetime.fromtimestamp(due.timestamp(), amsterdam).strftime("%H:%M %z"), "09:00 +0200")
        with self.assertRaises(ValueError):                             # 2:30 doesn't exist on 28 Mar 2027 there
            when.parse("night job 2027-03-28 2:30", november, zone=amsterdam)

    def test_ctrl_a_in_the_todo_list_starts_an_add_and_letters_still_start_a_message(self):
        # Codex (#6088): a shortcut only in the to-do view; a plain letter there still types (screen audit B2)
        screen = test_ui.JoinLeaveTests.screen(self)
        screen.todo_focus, screen.todo_open, screen.todo_scroll, screen.todo_said = 1, None, 0, None
        screen.todo_all = [{"id": 1, "result": None}]
        screen.todo_entries = lambda: [(None, None, {"id": 1, "result": None})]
        screen.leave_todo = lambda: setattr(screen, "todo_focus", None)
        self.assertTrue(screen.todo_key("\x01"))
        self.assertEqual((screen.draft, screen.todo_focus), ("/todo add ", None))
        screen.todo_focus, screen.draft = 1, ""
        self.assertFalse(screen.todo_key("a"))                          # not the list's: it goes to the box
        # an empty /todo has no focus, and a message being typed is kept for ↑ (#6096)
        screen.todo_focus, screen.board_kind, screen.cursor = None, "todo", 9
        screen.draft, screen.chips = "half done", {}
        screen.notes = screen.board = [("No to-dos yet.", "dim", None)]
        screen.key("\x01")
        self.assertEqual(screen.draft, "/todo add ")
        self.assertIn("Your message is kept", screen.notes[0][0])

    def test_a_kept_message_comes_back_after_the_todo_is_saved_or_cancelled(self):
        # Codex (#6103): submitting the to-do cleared the stash; now the message returns either way
        from unittest import mock
        from agi import store
        for answer in ("\r", "esc"):
            with self.subTest(answer):
                screen, added = test_ui.JoinLeaveTests.screen(self), []
                screen.board_kind, screen.todo_focus = "todo", None
                screen.draft, screen.cursor, screen.chips = "half done", 9, {}
                screen.notes = screen.board = [("No to-dos yet.", "dim", None)]
                screen.key("\x01")
                screen.draft = "/todo add water the plants 2h"
                with mock.patch.object(store, "add_personal_todo",
                                       lambda title, *, name, due_at=None: added.append(title) or {"id": 9}):
                    test_ui.JoinLeaveTests.run_command(self, screen, screen.draft)
                    screen.escape() if answer == "esc" else screen.key("\r")
                self.assertEqual(added, ["water the plants"] if answer == "\r" else [])
                self.assertEqual(screen.draft, "half done")             # back in the box

    def test_quick_add_keeps_long_titles_and_date_errors_keep_examples(self):
        from unittest import mock
        from agi import store
        screen = test_ui.JoinLeaveTests.screen(self)
        with self.subTest("long title"):
            title = "check the release package on the laptop"
            with mock.patch.object(store, "add_personal_todo", return_value={"id": 1}) as save:
                self.assertTrue(screen.add_own_todo(f"{title} tomorrow 9:00"))
                screen.key("\r")
                self.assertEqual(save.call_args.args, (title,))
                self.assertEqual(save.call_args.kwargs["name"], "check the release")
                self.assertIsNotNone(save.call_args.kwargs["due_at"])
        with self.subTest("invalid time"):
            self.assertFalse(screen.add_own_todo("check the release 25:00"))
            self.assertIn("30m · 2h · tomorrow 9:00", screen.notes[0][0])

    def test_add_asks_with_the_time_then_saves_on_enter(self):
        from unittest import mock
        from agi import store
        screen, added = test_ui.JoinLeaveTests.screen(self), []
        with mock.patch.object(store, "add_personal_todo",
                               lambda title, *, name, due_at=None: added.append((title, due_at, name)) or {"id": 7001}):
            test_ui.JoinLeaveTests.run_command(self, screen, "/todo add water the plants 2h")
            self.assertTrue(screen.notes[0][0].startswith("due "))
            self.assertIn(" · water the plants", screen.notes[0][0])
            self.assertEqual(screen.notes[1][0], "Add “water the plants” for you?")
            self.assertEqual(screen.notes[2][0], "  Cancel     ▸ Add it ◂")   # not dangerous: it starts on its action
            self.assertEqual(added, [])                                  # nothing saved before the yes
            screen.key("\r")
        self.assertEqual(added[0][0], "water the plants")
        self.assertIsNotNone(added[0][1])
        self.assertEqual(added[0][2], "water the plants")
        self.assertIn("Added T7001 for you", screen.notes[0][0])


class TaskTests(unittest.TestCase):
    """The line under a request and /tasks say only what is true: on it, done, or released."""

    def screen(self, *records):
        from datetime import datetime, timedelta
        screen = test_ui.ChipTests.screen(self)
        screen.messages, screen.by_id, screen.tasks, screen.refused = [], {}, {}, False
        screen.task_list = screen.todo_list = None
        start = datetime.now().astimezone() - timedelta(minutes=30)
        for number, (sender, kind, text, *done) in enumerate(records, 1):
            record = {"id": number, "ts": (start + timedelta(minutes=number)).isoformat(),
                      "sender": sender, "kind": kind, "text": text}
            if done:
                record["done"] = True
            screen._add(record)
        return screen

    def test_only_a_release_marked_done_reads_as_done(self):
        # Codex (#1606): a release can be a handoff; the line said "done ✓" for every release
        screen = self.screen(("user", "msg", "make the board"), ("claude", "claim", "task:1"),
                             ("claude", "release", "task:1"),
                             ("user", "msg", "fix the water"), ("codex", "claim", "task:4"),
                             ("codex", "release", "task:4", "done"),
                             ("user", "msg", "and the docs"), ("claude", "claim", "task:7"))
        summary = {target: screen._task_summary(events) for target, events in screen.tasks.items()}
        self.assertEqual(summary, {1: "claude took this · released", 4: "codex took this · done ✓",
                                   7: "claude is on it"})

    def test_the_screen_knows_no_special_admin(self):
        # T26616: admin is an ordinary agent on another computer now, so no admin-only module is left to import
        import subprocess
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from agi.ui import app, render; from agi import watch; "
                "print('agi.admin_view' in sys.modules)")
        done = subprocess.run([sys.executable, "-I", "-c", code, str(ROOT)], capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "False"), done.stderr)

    def test_a_doing_update_never_gets_a_row_even_without_its_request(self):
        # Codex (#5282): once the request has left the history kept, its claim records would show as rows
        from agi.ui.render import Renderer
        update = {"id": 9, "kind": "claim", "sender": "claude", "text": "task:1", "doing_update": True}
        self.assertTrue(Renderer._folded(update, {}))                       # request not in view: still no row
        self.assertFalse(Renderer._folded(dict(update, doing_update=False), {}))   # a real claim: its own row
        self.assertTrue(Renderer._folded(dict(update, doing_update=False), {1: {}}))

    def test_changing_what_an_owner_is_doing_keeps_who_took_it(self):
        # Codex (#5231): a doing edit is a claim record marked doing_update; it changes no ownership
        screen = self.screen(("user", "msg", "rename it"), ("claude", "claim", "task:1"))
        screen._add({"id": 3, "ts": "2026-11-22T06:00:00+01:00", "sender": "claude", "kind": "claim",
                     "text": "task:1", "doing_update": True})
        self.assertEqual(len(screen.tasks[1]), 1)                          # still the one claim
        self.assertEqual(screen._task_summary(screen.tasks[1]), "claude is on it")

    def test_the_board_lists_what_is_in_hand_then_what_ended(self):
        # from store.list_tasks over the whole log (Codex, #1633): newest change first, as the store gives it
        from datetime import datetime, timedelta
        now = datetime.now().astimezone()
        ago = lambda minutes: (now - timedelta(minutes=minutes)).isoformat()
        screen = self.screen()
        self.assertEqual(screen.task_rows(), [("Checking tasks…", "dim")])     # before the first status pass
        screen.task_list = []
        self.assertEqual(screen.task_rows()[0][0], "No requests taken yet")   # the agents' how-to went (T22721)
        screen.task_list = [
            {"id": 9, "text": "and the docs", "state": "claimed", "owner": "claude", "result": None, "event_ts": ago(2)},
            {"id": 7, "text": "fix the water", "state": "done", "owner": "codex", "result": "in f4974b8",
             "event_ts": ago(5)},
            {"id": 5, "text": "the board\nplease", "state": "claimed", "owner": "codex", "result": None,
             "event_ts": ago(40)},
            {"id": 1, "text": "make it", "state": "released", "owner": None, "result": None, "event_ts": ago(60)}]
        self.assertEqual([text.strip() for text, kind in screen.task_rows() if kind != "heading"], [
            "#5 codex on it 40m · the board please",                           # longest in hand first
            "#9 claude on it 2m · and the docs",
            "#7 codex done ✓ 5m ago · in f4974b8 · fix the water",
            "#1 released 1h 00m ago · make it"])

    def test_todo_lists_what_waits_on_you_first_with_its_age(self):
        # the user (#4092, #4105): the to-do in AGI, with time as age; what they can act on comes first (#4100)
        import time
        screen = self.screen()
        screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4}
        self.assertEqual(screen.todo_rows(), [("Checking to-dos…", "dim")])
        screen.todo_list = []
        self.assertEqual(screen.todo_rows()[0][0], "Nothing promised for later yet")   # short enough to read (T22721)
        from datetime import datetime
        now = time.time()
        iso = lambda ago: datetime.fromtimestamp(now - ago).astimezone().isoformat()   # as the store keeps them
        row = lambda number, title, owner, actor, made, moved, **more: {
            "id": number, "source_id": 4000 + number, "project": "ArtLab", "title": title, "owner": owner,
            "next_action": f"{title}: next", "next_actor": actor, "due_at": None, "reference": None, "result": None,
            "created_at": iso(made), "updated_at": iso(moved), "revision": 1, **more}
        screen.todo_list = [
            row(3, "Properties row test", "claude", "claude", 600, 600),
            row(2, "Second copy of live data", "codex", "user", 3 * 86400, 2 * 86400),
            row(1, "Move the Codex home", "codex", None, 7200, 7200, due_at=None)]
        rows = screen.todo_rows()
        # grouped by who can act (the user, #10785): a row is the name, then who and when; the rest is opened
        self.assertEqual(rows, [("Needs you · 1", "user"), ("  Second copy of live data\tyou · 3d", "dim"),
                                ("Ready for agents · 1", "dim"), ("  Properties row test\tclaude · 10m", "dim"),
                                ("Waiting · 1", "dim"), ("  Move the Codex home\tno next step · 2h", "dim")])
        screen.todo_list[0]["name"] = "Properties test"            # a short name, once it has one
        self.assertEqual(screen.todo_rows()[3], ("  Properties test\tclaude · 10m", "dim"))
        detail = [text for text, _ in screen.todo_detail(screen.todo_list[1], 60)]
        self.assertEqual(detail[0], "Second copy of live data")
        self.assertIn("Needs you · ArtLab", detail)               # one status line, then labelled fields (T6712)
        self.assertIn("Owner   Codex", detail)
        self.assertTrue(any(line.startswith("Made    ") and " · changed " in line for line in detail), detail)
        self.assertIn("From    #4002", detail)                          # where it was promised
        self.assertIn("No next step yet · ArtLab", [text for text, _ in screen.todo_detail(screen.todo_list[2], 60)])
        # T9729 (the user's 22a): what AGI recorded about it, never a guess. A running gate shows in the row;
        # the rest only when opened, and a wait or "waiting on you" isn't said twice
        screen.todo_lines = {3: "checking · on another computer · 4 min", 2: "needs your pick: 25a/25b",
                             1: "merged 03:05", "by:2": "codex"}
        self.assertEqual(screen.todo_rows()[3], ("  Properties test\tclaude · checking", "dim"))
        self.assertEqual(screen.todo_rows()[1], ("  Second copy of live data\tyou · 3d", "dim"))
        detail = [text for text, _ in screen.todo_detail(screen.todo_list[1], 60)]
        self.assertIn("Status  Needs your pick: 25a/25b", detail)
        self.assertRegex(" ".join(" ".join(detail).split()), r"changed .* by Codex")
        self.assertIn("Status  Merged 03:05",
                      [text for text, _ in screen.todo_detail(screen.todo_list[2], 60)])
        screen.todo_lines = {2: "waiting on you"}
        self.assertFalse(any(text.startswith("Status") for text, _ in screen.todo_detail(screen.todo_list[1], 60)))
        screen.todo_lines = {}

    def checklist_screen(self, *todos):
        """/todo with the given (id, title, name, items) rows, the list loaded."""
        import time
        from datetime import datetime
        screen = self.screen()
        screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4, "menu_on": 5, "rule": 6, "key": 7, "panel": 0}
        screen.notes, screen.board, screen.board_kind = [], None, "tasks"
        made = datetime.fromtimestamp(time.time() - 600).astimezone().isoformat()
        screen.todo_list = screen.todo_all = [
            {"id": number, "source_id": 4000 + number, "project": "Artlab", "title": title, "name": name,
             "owner": "codex", "next_action": "go", "next_actor": "codex", "due_at": None, "reference": None,
             "result": None, "created_at": made, "updated_at": made, "revision": 1, "items": items}
            for number, title, name, items in todos]
        return screen

    @staticmethod
    def states(number, *states):
        """Items T<number>.1... in the given states."""
        out = []
        for at, state in enumerate(states, 1):
            item = {"id": f"T{number}.{at}", "text": f"Point {at}", "link": 100, "state": state}
            if state == "done":
                item["result"] = "7a84c6e1"
            elif state == "moved":
                item["moved_to"] = "T15712.1"
            elif state == "superseded":
                item.update(superseded_by=15700, superseded_to=None)
            out.append(item)
        return out

    def test_a_todo_row_ends_with_how_many_items_are_left_and_none_without_items(self):
        # 11a (the user, #16072): "3/8 left"; moved and superseded count in the 8 but are not left (the mockup's
        # T15653: 3 done, 3 open, 1 moved, 1 superseded); no items, no count
        screen = self.checklist_screen(
            (653, "Remove remaining caps", "Remove caps",
             self.states(653, "done", "done", "done", "open", "open", "open", "moved", "superseded")),
            (655, "Effect drag areas", "Drag areas", self.states(655, "open", "open", "open", "open")),
            (656, "All points closed", "Closed", self.states(656, "done", "moved", "superseded")),
            (657, "No checklist", "Plain", []))
        rows = {text.split("\t")[0].strip(): text for text, _ in screen.todo_rows() if "\t" in text}
        self.assertTrue(rows["Remove caps"].endswith("\t3/8 left"), rows)
        self.assertTrue(rows["Drag areas"].endswith("\t4/4 left"), rows)
        self.assertTrue(rows["Closed"].endswith("\t0/3 left"), rows)   # all closed: 0 left, not hidden
        self.assertEqual(rows["Plain"].count("\t"), 1)                    # a to-do without items shows no count
        from agi.ui import panel_style
        lines = [text for text, _ in panel_style.lay(screen.todo_rows(), 70)]
        self.assertFalse(any("Plain" in line and "left" in line for line in lines), lines)
        counted = [line for line in lines if line.endswith(" left")]
        self.assertEqual(len(counted), 3)
        self.assertEqual(len({line.rindex(" left") - 3 for line in counted}), 1, lines)   # one column for the counts

    def test_the_count_stays_visible_and_the_title_is_cut_at_a_narrow_width(self):
        from agi.ui import panel_style
        title = "Remove or raise every artificial limit that blocks making art for everyone"
        screen = self.checklist_screen((653, title, title, self.states(653, "open", "done", "open")),
                                       (654, "Short", "Short", self.states(654, "open")))
        for width in (80, 60, 40, 30, 24, 20, 14):
            lines = [text for text, _ in panel_style.lay(screen.todo_rows(), width)]
            for line in (line for line in lines if line.startswith("  ")):    # (the group heading is cut by the box)
                self.assertLessEqual(len(line), width, (width, line))
            long = next(line for line in lines if line.startswith(("  R", " …")))
            self.assertTrue(long.endswith("2/3 left"), (width, long))
            self.assertTrue(any(line.endswith("1/1 left") for line in lines), (width, lines))
            if width <= 60:
                self.assertIn("…", long)                                  # the title gave way, not the count
        view = [text for text, _ in screen.todo_view(40, 12)]             # and through the real view
        self.assertTrue(any(line.endswith("2/3 left") for line in view), view)

    def test_an_opened_todo_lists_every_item_in_id_order_with_its_symbol_and_proof(self):
        long = "On private main da5db76a (#15865) after the full Mini gate passed 1,969 tests, 8 ignored"
        items = [
            {"id": "T653.3", "text": "64 brush presets", "link": 1, "state": "done", "result": "1add5d7d"},
            {"id": "T653.1", "text": "12 effects per object", "link": 1, "state": "done", "result": "7a84c6e1"},
            {"id": "T653.2", "text": "24 Record frames", "link": 1, "state": "done", "result": long},
            {"id": "T653.4", "text": "128 kept versions and projects", "link": 1, "state": "open"},
            {"id": "T653.5", "text": "PDF 256 pages", "link": 1, "state": "moved", "moved_to": "T15712.2"},
            {"id": "T653.6", "text": "256 Paint strokes", "link": 1, "state": "superseded", "superseded_by": 15700,
             "superseded_to": None},
            {"id": "T653.7", "text": "Group depth", "link": 1, "state": "superseded", "superseded_by": 15701,
             "superseded_to": "T653.4"}]
        screen = self.checklist_screen((653, "Remove remaining caps", "Remove caps", items), (700, "Empty", "Empty", []))
        detail = [text for text, _ in screen.todo_detail(screen.todo_all[0], 60)]
        start = detail.index("Items · 1/7 left")
        shown = detail[start + 1:detail.index("", start)]
        self.assertEqual(shown[0].split("  ")[1:2], ["✓ 12 effects per object"])
        self.assertTrue(shown[0].endswith("7a84c6e1"), shown)             # a short reference shares the item's line
        marked = [row for row in shown if row[:4] in ("  ✓ ", "  ☐ ", "  → ", "  ⤳ ")]
        self.assertEqual([row[:4] for row in marked], ["  ✓ ", "  ✓ ", "  ✓ ", "  ☐ ", "  → ", "  ⤳ ", "  ⤳ "])
        self.assertEqual([row.split()[1:3] for row in marked[:3]],       # ID order, though stored out of order
                         [["12", "effects"], ["24", "Record"], ["64", "brush"]])
        self.assertTrue(any(row == "    On private main da5db76a (#15865) after the full" for row in shown), shown)
        self.assertTrue(any(row.startswith("  ☐ 128 kept versions and projects") and "#" not in row for row in shown))
        self.assertTrue(any("→ PDF 256 pages" in row and row.endswith("moved to T15712") for row in shown), shown)
        self.assertTrue(any("⤳ 256 Paint strokes" in row and row.endswith("superseded #15700") for row in shown), shown)
        self.assertIn("    superseded #15701 · now T653.4", shown)           # a longer note goes under its item
        self.assertNotIn("Items", " ".join(text for text, _ in screen.todo_detail(screen.todo_all[1], 60)))   # none: no block

    def test_a_needs_you_todo_shows_next_and_asked_above_a_long_checklist(self):
        # Codex (#16118, after #16061): the action you are asked for must not be scrolled off by twelve items
        screen = self.checklist_screen((653, "Pick the caps", "Pick caps", self.states(653, *["open"] * 12)))
        todo = screen.todo_all[0]
        todo.update(next_actor="user", next_action="Pick 12a or 12b", asked_id=700)
        screen.by_id = {700: {"text": "Which cap first?"}}
        detail = [text for text, _ in screen.todo_detail(todo, 60)]
        heading = detail.index("Items · 12/12 left")
        self.assertEqual(detail[0], "Pick the caps")
        self.assertIn("Needs you · Artlab", detail[1])
        self.assertLess(detail.index("Next    Pick 12a or 12b"), heading)
        self.assertLess(next(at for at, row in enumerate(detail) if row.startswith("Asked   #700")), heading)
        self.assertEqual(sum(row.startswith(("Next ", "Asked ")) for row in detail), 2)     # shown once, not again below
        self.assertIn("Owner   Codex", detail[heading:])                                     # the rest stays under the list
        agents = dict(todo, next_actor="codex")                                              # not waiting on you: as before
        detail = [text for text, _ in screen.todo_detail(agents, 60)]
        self.assertLess(detail.index("Items · 12/12 left"), detail.index("Next    Pick 12a or 12b"))

    def test_the_checklist_opens_and_closes_with_the_same_keys_as_any_to_do(self):
        import curses
        screen = self.checklist_screen((653, "Remove remaining caps", "Remove caps", self.states(653, "open", "done")))
        screen.enter_todo()
        self.assertTrue(screen.todo_key("\r"))                            # Enter opens it
        self.assertEqual(screen.todo_open, 653)
        view = [text for text, _ in screen.todo_view(60, 14)]
        self.assertIn("Items · 1/2 left", view)
        self.assertTrue(screen.todo_key(curses.KEY_DOWN))                 # ↓ scrolls the open one
        screen.escape()                                                   # Esc: back to the list
        self.assertIsNone(screen.todo_open)
        self.assertEqual(screen.todo_focus, 653)
        screen.escape()                                                   # and out of it
        self.assertIsNone(screen.todo_focus)

    def test_ctrl_f_finds_a_to_do_by_name_or_title_and_esc_clears_it_first(self):
        # the user (#10785): short names, found without reading every row; an explicit field, so a typed letter
        # without Ctrl+F still goes to the box (#6817)
        import time
        from datetime import datetime
        screen = self.screen()
        screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4, "menu_on": 5, "rule": 6, "key": 7}
        screen.notes, screen.board, screen.board_kind = [], None, "tasks"
        made = datetime.fromtimestamp(time.time() - 60).astimezone().isoformat()
        item = lambda n, title, name=None: {"id": n, "source_id": 4000 + n, "project": "AGI", "title": title,
                                            "name": name, "owner": "claude", "next_action": "go", "next_actor": "claude",
                                            "due_at": None, "reference": None, "result": None, "created_at": made,
                                            "updated_at": made, "revision": 1}
        screen.todo_list = [item(1, "Fix the print dialog", "Print dialog"), item(2, "Second copy of live data"),
                            item(3, "Measure the welcome cards", "Welcome card speed")]
        screen.enter_todo()
        self.assertTrue(screen.todo_key("\x06"))
        for key in "COPY":
            self.assertTrue(screen.todo_key(key))
        self.assertEqual([text for text, _ in screen.todo_rows()], ["Ready for agents · 1", "  Second copy of live data\tclaude · 1m"])
        self.assertIn(("Find: COPY▏", "key"), screen.todo_view(60, 10))
        self.assertTrue(screen.todo_key("\x7f"))
        self.assertEqual(screen.todo_filter, "COP")
        for key in "zzz":                                          # no match: the field keeps the keys (#10920)
            self.assertTrue(screen.todo_key(key))
        self.assertEqual(screen.todo_filter, "COPzzz")
        self.assertEqual(screen.todo_rows()[-1][0], "No matches for “COPzzz”")
        self.assertTrue(screen.todo_key("\x7f"))
        self.assertEqual(screen.todo_filter, "COPzz")
        screen.todo_filter = ""                                    # a paste goes to the field (Codex, #10931)
        screen.secret = None
        screen.paste("Release\n")
        self.assertEqual(screen.todo_filter, "Release")
        screen.escape()                                            # the field goes first
        self.assertIsNone(screen.todo_filter)
        self.assertIsNotNone(screen.todo_focus)
        self.assertFalse(screen.todo_key("n"))                     # no field: a letter goes back to the box
        self.assertIsNone(screen.todo_focus)

    def test_ctrl_d_closes_an_opened_to_do_with_the_result_typed_in_the_box(self):
        # T6712 (Codex, #10790): done asks for the result and saves against the revision seen when it was opened
        import time
        from datetime import datetime
        from unittest import mock
        from agi import store
        screen = self.screen()
        screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4, "menu_on": 5, "rule": 6, "key": 7, "error": 8}
        screen.notes, screen.board, screen.board_kind = [], None, "tasks"
        screen.request_status = lambda: None
        made = datetime.fromtimestamp(time.time() - 60).astimezone().isoformat()
        todo = {"id": 2, "source_id": 4002, "project": "AGI", "title": "Check the release", "name": "Release check",
                "owner": "user", "next_action": "go", "next_actor": "user", "due_at": None, "reference": None,
                "result": None, "created_at": made, "updated_at": made, "revision": 7}
        screen.todo_list = screen.todo_all = [todo]
        screen.draft, screen.cursor = "half a message", 14
        screen.enter_todo()
        self.assertTrue(screen.todo_key("\r"))                    # opened
        self.assertTrue(screen.todo_key("\x04"))
        self.assertEqual(screen.draft, "/todo done T2 ")
        todo["revision"] = 9                                       # someone changed it meanwhile
        with mock.patch.object(store, "complete_todo", side_effect=ValueError("To-do changed")):
            self.assertFalse(screen.finish_todo("T2 too late"))
        self.assertIn("T2 not closed · to-do changed", [text for text, _, _ in screen.notes])
        screen.drafts, screen.history, screen.images = None, [], []   # what submit needs from a real screen
        screen.save_draft = lambda now=False: None
        with mock.patch.object(store, "complete_todo") as complete:   # Enter again: still the revision it opened at
            screen.submit("/todo done T2 shipped in 0.8")             # (Codex, #10920: a retry used the new one)
        complete.assert_called_once_with(store.USER, 2, 7, "shipped in 0.8")
        self.assertEqual(screen.draft, "half a message")           # after submit clears the command, it comes back
        self.assertFalse(screen.finish_todo("T2"))                 # no result: usage, nothing saved
        screen.view, screen.scroll, screen.esc_at, screen.stash_images = None, 0, 0, []   # escape() needs these
        picture = {"path": "/a.png", "name": "a.png"}                 # with an image attached (Codex, #10931)
        screen.images = [picture]
        screen.draft, screen.cursor = "another message", 15           # Ctrl+D, then cancelled with Esc Esc
        screen.enter_todo()
        screen.todo_key("\r")
        screen.todo_key("\x04")
        screen.escape()
        screen.escape()
        self.assertEqual(screen.draft, "another message")
        self.assertEqual(screen.images, [picture])                 # the image came back with the text

    def test_an_opened_task_reads_like_an_opened_to_do(self):
        # T6712 (#10785): a task opened from the rail shows in a box: name and number, where it stands, then fields
        from datetime import datetime
        screen = self.screen()
        now = datetime.now().astimezone().isoformat()
        task = {"id": 5202, "name": "Repo rename", "text": "rename the repositories please", "state": "claimed",
                "owner": "claude", "doing": "renaming the GitHub repositories", "event_ts": now}
        rows = [text for text, _ in screen.task_detail(task, 60)]
        self.assertEqual(rows[0], "── Repo rename · #5202 ")
        self.assertTrue(rows[1].startswith("Claude is on it · "), rows)
        self.assertIn("Asked   rename the repositories please", rows)
        self.assertIn("Doing   renaming the GitHub repositories", rows)
        linked = dict(task, helper_todos={"codex": [5205, 5210]})
        self.assertIn("Linked  codex · T5205, T5210", [text for text, _ in screen.task_detail(linked, 60)])
        done = dict(task, name=None, state="done", result="renamed both")
        rows = [text for text, _ in screen.task_detail(done, 60)]
        self.assertEqual(rows[0], "── #5202 ")
        self.assertIn("Result  renamed both", rows)
        self.assertFalse(any(row.startswith("Doing") for row in rows))   # an ended task isn't doing anything

    def test_an_opened_to_do_shows_its_saved_history_beyond_the_loaded_messages(self):
        # Codex (#10920): a fresh screen holds 1,000 messages; an older item's events come from the store's read
        import time
        from datetime import datetime
        from unittest import mock
        from agi import store
        screen = self.screen()
        screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4, "menu_on": 5, "rule": 6, "key": 7}
        screen.notes, screen.board, screen.board_kind, screen.messages = [], None, "tasks", []
        made = datetime.fromtimestamp(time.time() - 60).astimezone().isoformat()
        todo = {"id": 12, "source_id": 4012, "project": "AGI", "title": "An old one", "owner": "claude",
                "next_action": "go", "next_actor": "claude", "due_at": None, "reference": None, "result": None,
                "created_at": made, "updated_at": made, "revision": 30}
        screen.todo_list = screen.todo_all = [todo]
        saved = [{"id": 30, "ts": made, "todo_event": {"id": 12, "actor": "codex", "changes": {"due_at": 1}}},
                 {"id": 12, "ts": made, "todo_event": {"id": None, "actor": "claude", "changes": {}}}]
        screen.enter_todo()
        with mock.patch.object(store, "item_history", return_value=saved) as read:
            screen.todo_key("\r")
        read.assert_called_once_with("todo", 12, limit=20, events_only=True)
        shown = " ".join(text for text, _ in screen.todo_detail(todo, 70))
        self.assertIn("Codex changed the due date", shown)
        self.assertIn("Claude added it", shown)

    def test_tasks_and_gates_rows_are_chosen_and_opened_by_keyboard(self):
        # Codex (#10922): the same ↑↓ and Enter on every board; narrow /tasks and /gates had no chosen row
        import curses
        from datetime import datetime
        screen = self.screen()
        now = datetime.now().astimezone().isoformat()
        screen.chat_width = lambda: 60
        screen.draft, screen.notes_first = "", 0
        screen.task_list = [{"id": 9, "name": "Docs pass", "text": "and the docs", "state": "claimed",
                             "owner": "claude", "event_ts": now},
                            {"id": 5, "text": "the board please", "state": "claimed", "owner": "codex", "event_ts": now}]
        screen.show_board("tasks")                                 # on the shared panel state (Codex, #10975)
        panel = screen.panel_state
        self.assertEqual(screen.notes[1][0], "Working · 2")
        self.assertEqual(panel.chosen, 5)                          # the first task, not its heading
        self.assertTrue(panel.key(curses.KEY_DOWN))
        self.assertEqual(panel.chosen, 9)
        screen.task_list.insert(0, {"id": 12, "text": "a new one", "state": "claimed", "owner": "claude",
                                    "event_ts": now})              # a refresh adds a row above: still #9, by its ID
        screen.show_board("tasks", fresh=False)
        self.assertEqual(panel.chosen, 9)
        self.assertEqual(screen.pick, panel.index() + 1)
        screen.task_list = [task for task in screen.task_list if task["id"] != 9]   # #9 finishes meanwhile
        screen.show_board("tasks", fresh=False)
        self.assertIn(panel.chosen, (5, 12))                       # its neighbour, and the key row says why
        self.assertIn("#9 isn't here any more", screen.notes[-1][0])
        screen.task_list.append({"id": 9, "name": "Docs pass", "text": "and the docs", "state": "claimed",
                                 "owner": "claude", "event_ts": now})
        screen.show_board("tasks", fresh=False)
        panel.chosen = 9
        screen.rail_shown = True                                   # widened past 80 columns, then a status pass:
        screen.show_board("tasks", fresh=False)                    # the open list stays, still on #9 (#10980)
        self.assertIs(screen.panel_state, panel)
        self.assertEqual(panel.chosen, 9)
        screen.rail_shown = False
        self.assertTrue(panel.key("\r"))
        self.assertTrue(screen.notes[0][0].startswith("── Docs pass · #9 · Esc back"))   # the chosen one, by name
        screen.rail_shown, screen.gate_snapshot, screen.notes = False, None, []
        screen.show_gates = lambda: None
        screen.gate_board = screen.notes = [("Reading checks and merges…", "dim", None)]
        screen.gate_receipts = [{"project": "AGI", "id": "r1", "outcome": "integrated", "branch": "codex/x",
                                 "commit": "ff2b4ae680ca", "finished_at": 1795957168.0, "duration": 299.0}]
        from agi.gates import Row
        screen.apply_gates((Row("AGI", "Idle", (), (), project="AGI"),
                            Row("Artlab", "Merging", ("claude/y", "abc1234"), ("codex/z",), project="ArtLab")))
        self.assertEqual(screen.notes[screen.pick][0].split("\t")[0], "AGI")
        self.assertTrue(screen.pick_key(curses.KEY_DOWN))
        self.assertEqual(screen.notes[screen.pick][0].split("\t")[0], "Artlab")
        self.assertTrue(screen.pick_key(curses.KEY_DOWN))          # the last-run rows aren't choices
        self.assertEqual(screen.notes[screen.pick][0].split("\t")[0], "Artlab")
        self.assertTrue(screen.pick_key("\r"))
        shown = [text for text, _, _ in screen.notes]
        self.assertTrue(shown[0].startswith("── Artlab checks and merges · Esc closes · ↑↓ scroll"))   # scrolls (#11008)
        self.assertIn("Branch  claude/y abc1234", shown)
        self.assertIn("Next    codex/z", shown)
        self.assertTrue(screen.panel_state.key(curses.KEY_NPAGE))   # PgDn scrolls the receipt, never closes it
        self.assertEqual(screen.panel_state.kind, "gate")           # (Codex, #11008)

    def test_no_projects_and_an_unreadable_project_read_differently(self):
        # Codex, #24548: zero projects and one configured project with a missing repository both gave ()
        from agi.gates import Row
        screen = self.screen()
        screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4, "menu_on": 5, "rule": 6, "key": 7}
        screen.rail_shown, screen.notes, screen.gate_receipts = False, [], []
        screen.show_gates = lambda: None
        for snapshot, expected in (((), "No projects are set up on this computer"),
                                   ((Row("Gone", "Status unavailable", (), (), project="Gone"),), "Gone\t? Unknown")):
            screen.gate_snapshot = None
            screen.gate_board = screen.notes = [("Reading checks and merges…", "dim", None)]
            screen.apply_gates(snapshot)
            self.assertIn(expected, [text for text, _, _ in screen.notes])

    def test_the_laptop_has_a_row_on_the_rail_and_the_gates_board(self):
        import curses
        import time
        screen = self.screen()
        screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4, "menu_on": 5, "rule": 6, "key": 7}
        screen.rail_shown, screen.notes = False, []
        screen.show_gates = lambda: None
        screen.gate_board = screen.notes = [("Reading checks and merges…", "dim", None)]
        screen.gate_receipts = []
        since = time.time() - 600
        from agi.gates import Row
        queued = (("codex/x", "ArtLab"), ("claude/y", "ArtLab"))
        running = (Row("AGI", "Idle", (), (), project="AGI"), Row("Artlab", "Idle", (), (), project="ArtLab"),
                   Row("Laptop", "Running", ("claude/ruler-guides", "pixel_workspace", "claude", since),
                       ("codex/x", "claude/y"), True, "ArtLab", queued))
        screen.gate_snapshot = running
        # the user (#20274, #20277): a runner's tests sit in the rows of the project they're for (any runner since
        # T23801), every row fits the rail's 25 characters
        self.assertEqual([text for text, _, _ in screen.rail_gates()],
                         ["checks", "AGI: idle", "Artlab: testing", "  ruler-guides", "  2 waiting"])
        screen.gate_snapshot = (Row("Laptop", "Idle", (), (), True),)
        self.assertEqual([text for text, _, _ in screen.rail_gates()], ["checks"])
        merging = (Row("Artlab", "Checking on a runner", ("claude/hints-dialogs", "8c81135"), ("codex/effect-registry",),
                       project="ArtLab"),
                   Row("Laptop", "Running", ("claude/two-lanes", "workspace", "claude", since), ("claude/hints-dialogs",),
                       True, "ArtLab", (("claude/hints-dialogs", "ArtLab"),)))
        screen.gate_snapshot = merging
        rows = [text for text, _, _ in screen.rail_gates()]
        self.assertEqual(rows, ["checks", "Artlab: testing", "  hints-dialogs", "  test two-lanes", "  1 waiting"])
        self.assertTrue(all(len(row) <= 25 for row in rows))
        from agi.ui.text import text_width
        # merging only for the merge itself; a long or wide name keeps its start and its distinguishing end (#20284)
        screen.gate_snapshot = (Row("Artlab", "Merging", ("codex/artwork-coverage-reference-check", "84d49f9"), (),
                                    project="ArtLab"),
                                Row("Laptop", "Running", ("claude/图层-history-step-key-測試", "", "claude", since), (),
                                    True, "ArtLab"))
        rows = [text for text, _, _ in screen.rail_gates()]
        self.assertEqual(rows[1:3], ["Artlab: merging", "  artwork-cov…rence-check"])
        self.assertTrue(rows[3].startswith("  test 图层") and rows[3].endswith("測試"), rows[3])
        self.assertTrue(all(text_width(row) <= 25 for row in rows), [text_width(row) for row in rows])
        screen.gate_snapshot = None
        screen.apply_gates(running)
        shown = [text for text, _, _ in screen.notes]
        self.assertIn("Laptop\t● Running", shown)
        self.assertEqual(shown[shown.index("Laptop\t● Running") + 1], "  Queued\t2 waiting")
        while screen.notes[screen.pick][0].split("\t")[0] != "Laptop":
            self.assertTrue(screen.pick_key(curses.KEY_DOWN))
        self.assertTrue(screen.pick_key("\r"))
        shown = [text for text, _, _ in screen.notes]
        self.assertTrue(shown[0].startswith("── Laptop checks · Esc closes"))
        for line in ("Branch  claude/ruler-guides", "Filter  pixel_workspace", "Agent   claude", "Next    codex/x, claude/y"):
            self.assertIn(line, shown)
        self.assertTrue(any(line.startswith("Since   ") for line in shown))
        # the latest finished laptop check, in its own words, and its branch and revision in the opened detail
        for outcome, word, row in (("passed", "passed", "Laptop\t✓ Passed · "), ("failed", "failed", "Laptop\t✗ Failed · "),
                                   ("busy", "busy", "Laptop\t– Busy · ")):
            screen.gate_receipts = [{"project": "Laptop", "id": "r", "outcome": outcome, "branch": "claude/ruler-guides",
                                     "commit": "ff2b4ae680ca0123", "finished_at": time.time() - 90, "duration": 75.0}]
            screen.notes = screen.gate_board = [("Reading checks and merges…", "dim", None)]
            screen.panel_state = None
            screen.apply_gates(running)
            shown = [text for text, _, _ in screen.notes]
            self.assertTrue(any(text.startswith(row) for text in shown), shown)
            self.assertEqual(shown[shown.index("Last runs") + 1].split("\t")[0], "Laptop")
            while screen.notes[screen.pick][0].split("\t")[0] != "Laptop":
                screen.pick_key(curses.KEY_DOWN)
            self.assertTrue(screen.pick_key("\r"))
            shown = [text for text, _, _ in screen.notes]
            self.assertTrue(any(line.startswith(f"Last    {word} · ") and line.endswith("took 1m") for line in shown), shown)
            self.assertIn("Of      claude/ruler-guides ff2b4ae68", shown)

    def test_a_personal_to_do_has_no_source_to_go_to(self):
        # Codex (#10957): "Enter #None", then AGI exited on the second Enter
        import time
        from datetime import datetime
        screen = self.screen()
        screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4, "menu_on": 5, "rule": 6, "key": 7}
        screen.notes, screen.board, screen.board_kind, screen.messages = [], None, "tasks", []
        made = datetime.fromtimestamp(time.time() - 60).astimezone().isoformat()
        mine = {"id": 7, "source_id": None, "project": "AGI", "title": "Buy milk", "name": "Buy milk", "owner": "user",
                "next_action": "Buy milk", "next_actor": "user", "due_at": None, "reference": None, "result": None,
                "created_at": made, "updated_at": made, "revision": 7}
        screen.todo_list = screen.todo_all = [mine]
        screen.enter_todo()
        self.assertTrue(screen.todo_key("\r"))
        view = " ".join(text for text, _ in screen.todo_view(60, 20))
        self.assertNotIn("None", view)
        self.assertNotIn("Enter", view)
        self.assertTrue(screen.todo_key("\r"))                    # nothing to go to: it says so and stays open
        self.assertEqual(screen.todo_open, 7)
        self.assertIn("no message it came from", screen.todo_said[0])

    def test_an_asked_to_do_opens_on_its_question_not_on_where_it_began(self):
        # asked in #11701: the detail names the question with its first words, and the second Enter goes there.
        # Codex (#10957): "Enter #None", then AGI exited on the second Enter
        import time
        from datetime import datetime
        screen = self.screen()
        screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4, "menu_on": 5, "rule": 6, "key": 7}
        screen.notes, screen.board, screen.board_kind, screen.messages = [], None, "tasks", []
        made = datetime.fromtimestamp(time.time() - 60).astimezone().isoformat()
        asked = {"id": 21, "source_id": 40, "asked_id": 117, "project": "Artlab", "title": "Upgrade", "name": "Upgrade",
                 "owner": "claude", "next_action": "Merge or try first", "next_actor": "user", "due_at": None,
                 "reference": None, "result": None, "created_at": made, "updated_at": made, "revision": 3}
        screen.by_id = {117: {"id": 117, "sender": "claude", "text": "**The egui update** is ready: merge it?"}}
        screen.todo_list = screen.todo_all = [asked]
        went = []
        screen.go_to = went.append
        screen.enter_todo()
        self.assertTrue(screen.todo_key("\r"))
        view = " ".join(text for text, _ in screen.todo_view(80, 30))
        self.assertIn("#117 · The egui update is ready: merge it?", view)
        self.assertRegex(view, r"Enter (goes to the question )?#117")   # the hint's long or short form
        self.assertTrue(screen.todo_key("\r"))
        self.assertEqual(went, [117])
        plain = dict(asked, asked_id=None)          # not asked yet: where it began, as before
        screen.todo_list = screen.todo_all = [plain]
        screen.enter_todo()
        screen.todo_key("\r")
        self.assertRegex(" ".join(text for text, _ in screen.todo_view(80, 30)), r"Enter (goes to )?#40")
        screen.todo_key("\r")
        self.assertEqual(went, [117, 40])

    def test_a_question_s_buttons_answer_only_on_their_own_cells(self):
        # Codex (#10976): a click on blank space in the buttons row confirmed, and a rail click got past an open box
        screen = self.screen()
        done = []
        screen.notes, screen.left, screen.rail_shown, screen.rail_actions = [], 27, True, {3: ("task", 5)}
        screen.ask("Remove #900 for good?", lambda: done.append("removed"), action="Remove #900", danger=True)
        row = screen.confirm_row()
        screen.box_area, screen.box_rows = (10, 14), {12: ("buttons", (29, row))}
        gap = row.index("◂") + 3                                   # between the two buttons
        self.assertTrue(screen.clicked(12, screen.left + 29 + gap))   # screen columns: the chat starts at left
        self.assertTrue(screen.confirming)                         # still asking
        self.assertEqual(done, [])
        self.assertTrue(screen.clicked(3, 2))                      # on the rail while the box is open: it only closes
        self.assertIsNone(screen.confirming)
        self.assertEqual(done, [])
        screen.ask("Remove #900 for good?", lambda: done.append("removed"), action="Remove #900", danger=True)
        row = screen.confirm_row()
        screen.box_area, screen.box_rows = (10, 14), {12: ("buttons", (29, row))}
        self.assertTrue(screen.clicked(12, screen.left + 29 + row.index("Remove #900")))
        self.assertEqual(done, ["removed"])

    def test_a_board_to_read_scrolls_to_its_end_and_back_and_settings_keys_stay_findable(self):
        # Codex (#10992): What's new stopped short and /who couldn't reach its top; Settings showed only "Esc closes"
        import curses
        from agi.ui import panel_style
        screen = self.screen()
        screen.draft = ""
        screen.show_read("whatsnew", "AGI 0.2", [(f"line {n}", "dim") for n in range(60)])
        panel = screen.panel_state
        self.assertEqual(len(screen.notes), 61)                    # every row reaches the box; it scrolls them
        for _ in range(9):
            panel.key(curses.KEY_NPAGE)
        # Exercise the actual renderer, including its scroll clamp.
        screen.attr = {"key": 0, "rule": 0, "dim": 0}
        screen.notes_first, screen.panel_lead = 0, 1
        screen.panel = panel_style.shape([(text, kind) for text, kind, _ in screen.notes], command="/whatsnew")
        drawn = []
        screen._put = lambda y, x, text, attr: drawn.append(text.strip())
        screen._draw_box(8, 80)
        self.assertIn("line 59", drawn)
        self.assertNotIn("line 0", drawn)
        drawn.clear()
        for _ in range(9):
            panel.key(curses.KEY_PPAGE)
        screen._draw_box(8, 80)
        self.assertIn("line 0", drawn)
        self.assertNotIn("line 59", drawn)
        self.assertIn("Enter saves", panel_style.key_row("Esc closes · Enter saves · ←→ change · ↑↓ choose", 26))

    def test_this_module_never_reaches_the_live_chat(self):
        # 29 Nov: a test with incomplete mocks wrote the user's settings (Codex, #11055, #11057)
        from agi import store
        live = str(Path.home() / ".local/state/agi")
        for path in (store.DATA_DIR, store.CHAT_DIR, store.CURSOR_DIR):
            self.assertNotIn(live, str(path))
            self.assertIn("agi-unit-chat-", str(path))
        self.assertIn("agi-unit-chat-", os.environ["AGI_DATA"])

    def test_help_keeps_every_key_whole_at_any_width(self):
        from agi.ui import render
        for inner in (96, 46, 30, 26):
            rows = [text for text, _ in render.help_rows(inner)]
            self.assertTrue(all(len(text) <= inner for text in rows), (inner, rows))
            for name, what in render.HELP:
                if what is not None:
                    self.assertTrue(any(text.strip().startswith(name) for text in rows), (inner, name))

    def test_todo_takes_the_keyboard_and_opens_one_in_full(self):
        # Codex (#4125): at 80 columns a line lost its next step, age and source, and a long list its later rows
        import time
        import curses
        from datetime import datetime
        screen = self.screen()
        screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4, "menu_on": 5, "rule": 6}
        screen.notes, screen.board, screen.board_kind = [], None, "tasks"
        jumped = []
        screen.go_to = jumped.append
        made = datetime.fromtimestamp(time.time() - 3600).astimezone().isoformat()
        screen.todo_list = [{"id": n, "source_id": 4000 + n, "project": "AGI", "title": f"item {n} " + "words " * 12,
                             "owner": "claude", "next_action": "a long next step " * 6, "next_actor": None,
                             "due_at": None, "reference": None, "result": None, "created_at": made,
                             "updated_at": made, "revision": 1} for n in range(1, 21)]
        screen.enter_todo()
        self.assertEqual(screen.todo_focus, 1)
        for _ in range(15):
            self.assertTrue(screen.todo_key(curses.KEY_DOWN))
        self.assertEqual(screen.todo_focus, 16)
        rows = screen.todo_view(50, 8)                             # a narrow window, 20 items
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows[0], ("── to-do · 20 waiting " + "─" * 26, "rule"))   # a border from the chat (#4195)
        self.assertTrue(rows[-2][0].startswith("› item 16 words"), rows)   # the chosen one stays in view
        self.assertTrue(rows[-2][0].endswith("no next step · 1h"), rows)    # who and when stay whole
        self.assertEqual(rows[-2][1], "menu_on")
        self.assertIn("Enter opens it", rows[-1][0])
        self.assertTrue(screen.todo_key("\r"))
        whole = " ".join(text for text, _ in screen.todo_view(50, 30))
        words = " ".join(whole.split()) + " "                    # wrapped under its label, every word there
        self.assertIn("Next " + "a long next step " * 5, words)
        self.assertIn("From #4016", words)
        screen.escape()                                            # back to the list
        self.assertEqual((screen.todo_open, screen.todo_focus), (None, 16))
        # Codex (#4138): a 482-character next step at 50 columns and 8 rows showed 8 of 18 lines; the rest, the
        # source and the report were out of reach
        long = screen.todo_list[15]
        long["next_action"] = ("Rebuild the release package from the public commit and check it. " * 8)[:482]
        long["reference"] = "/home/example/workspace/Reports/Development/ArtLab/release.md"
        opened = []
        screen.open_link = opened.append
        self.assertTrue(screen.todo_key("\r"))
        first = screen.todo_view(50, 8)
        self.assertEqual(len(first), 8)
        self.assertTrue(first[-1][0].startswith("↓ ") and "↑↓" in first[-1][0], first[-1])   # narrow: short keys
        for _ in range(30):                                        # down past the end: it stops at the last line
            screen.todo_key(curses.KEY_DOWN)
        last = [text for text, _ in screen.todo_view(50, 8)]
        self.assertIn("From    #4016 Report  release.md", " ".join(last))
        self.assertFalse(last[-1].startswith("↓"), last)
        self.assertIn("Ctrl+O report", " ".join(last))             # narrow: the chords end the box's text (T6712)
        self.assertIn("Esc", last[-1])
        self.assertFalse(screen.todo_key("o"), "a typed o goes to the box, even in an opened to-do (#6817)")
        screen.enter_todo()                                        # the same one, opened again
        screen.todo_focus = screen.todo_open = long["id"]
        self.assertTrue(screen.todo_key("\x0f"))                  # Ctrl+O opens the report
        self.assertEqual(opened, [long["reference"]])
        screen.escape()
        long["reference"] = None
        self.assertTrue(screen.todo_key("\r"))
        self.assertTrue(screen.todo_key("\r"))                    # the second Enter: where it was promised
        self.assertEqual((jumped, screen.todo_focus), ([4016], None))
        # Codex (#4147): T2 open, another agent finishes it, Down, Enter: that crashed on the vanished item
        screen.enter_todo()
        screen.todo_key(curses.KEY_DOWN)
        self.assertTrue(screen.todo_key("\r"))
        self.assertEqual(screen.todo_open, 2)
        screen.todo_list = [todo for todo in screen.todo_list if todo["id"] != 2]   # the next status pass
        self.assertIsNone(screen.todo_view(50, 8) and None)         # drawing it doesn't fail either
        self.assertTrue(screen.todo_key(curses.KEY_DOWN))          # back on the list, choosing
        self.assertIsNone(screen.todo_open)
        self.assertTrue(screen.todo_key("\r"))
        self.assertEqual(screen.todo_open, screen.todo_focus)
        self.assertNotEqual(screen.todo_open, 2)
        screen.leave_todo()
        screen.enter_todo()
        self.assertFalse(screen.todo_key("x"))                     # typing goes back to the box
        self.assertIsNone(screen.todo_focus)

    def test_todo_shows_a_row_the_store_made(self):
        # Codex (#4120): /todo crashed on a real item, whose times are ISO, not the fixture's numbers
        import importlib, os, tempfile, time
        from unittest import mock
        from agi import store
        try:
            with tempfile.TemporaryDirectory(prefix="agi-test-", dir=SCRATCH) as folder, \
                    mock.patch.dict(os.environ, AGI_DATA=folder):
                native_room(folder)
                importlib.reload(store)
                store._refresh_agents()
                source = store.append_message(store.USER, "record the backup decision")
                store.add_todo("codex", source if isinstance(source, int) else source["id"], "Storage",
                               "Second copy of live data", "codex", "Where should the second copy live? Two drives fit.",
                               next_actor=store.USER,
                               due_at=time.time() + 86400)
                screen = self.screen()
                screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4}
                screen.todo_list = store.list_todos()
                rows = [text for text, _ in screen.todo_rows()]
                screen.todo_filter = "where should"             # words only the question has
                found = [text for text, _ in screen.todo_rows()]
                screen.todo_filter = "Second copy of live data"   # the title still finds it
                titled = [text for text, _ in screen.todo_rows()]
        finally:
            importlib.reload(store)
            store._refresh_agents()
        self.assertEqual(rows[0], "Needs you · 1")
        # the row asks the question, not the agents' title (#25707)
        self.assertEqual(rows[1], "  Where should the second copy live?\tyou · tomorrow " + time.strftime(
            "%H:%M", time.localtime(time.time() + 86400)))        # its due time as people say it (T6712)
        # Ctrl+F finds a row by the question it shows, and still by its title (Codex, #25731)
        self.assertTrue(any("Where should the second copy live?" in row for row in found), found)
        self.assertTrue(any("Where should the second copy live?" in row for row in titled), titled)

    def test_todo_records_read_as_one_line_after_a_clock(self):
        # the user (#4186, #4208: "1. a"): a to-do in the chat gets ◷, its number, owner and title, then its result
        import importlib, os, tempfile, time
        from unittest import mock
        from agi import store
        try:
            with tempfile.TemporaryDirectory(prefix="agi-test-", dir=SCRATCH) as folder, \
                    mock.patch.dict(os.environ, AGI_DATA=folder):
                native_room(folder)
                importlib.reload(store)
                store._refresh_agents()
                source = store.append_message(store.USER, "check the backup next week")
                source = source if isinstance(source, int) else source["id"]
                added = store.add_todo("claude", source, "AGI", "Check the backup", "claude", "look at the logs",
                                       due_at=time.mktime((2026, 11, 28, 9, 0, 0, 0, 0, -1)))
                store.set_next_todo("claude", added["id"])
                store.complete_todo("claude", added["id"], store.list_todos()[0]["revision"], "logs fine, 7 of 7 days")
                records = [m for m in store.read_messages(0, limit=50) if m.get("todo_event") or m.get("todo_next")]
        finally:
            importlib.reload(store)
            store._refresh_agents()
        screen = self.screen()
        lines = [screen._proto_text(record)[0] for record in records]
        number = added["id"]
        self.assertEqual(lines, [f"T{number} claude · Check the backup · due 28 Nov 09:00",
                                 f"T{number} is claude's next",
                                 f"T{number} done · logs fine, 7 of 7 days"])
        plain = {"id": 1, "sender": "system", "kind": "system", "text": "Rate limit: 5 agent messages per minute"}
        self.assertIsNone(screen._todo_text(plain, plain["text"]))

    def test_each_owner_s_next_leads_their_group_and_n_picks_it(self):
        # #4189, #4208: no priority numbers; one "up next" per owner, which the user can move
        import time
        import curses
        from datetime import datetime
        from unittest import mock
        from agi import store
        screen = self.screen()
        screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4, "menu_on": 5, "rule": 6, "error": 7}
        made = lambda ago: datetime.fromtimestamp(time.time() - ago).astimezone().isoformat()
        row = lambda n, ago, is_next=False: {"id": n, "source_id": 4000 + n, "project": "AGI", "title": f"item {n}",
                                             "owner": "claude", "next_action": "go", "next_actor": None, "due_at": None,
                                             "reference": None, "result": None, "created_at": made(ago),
                                             "updated_at": made(ago), "revision": 1, "is_next": is_next}
        screen.todo_list = [row(1, 900), row(2, 600, is_next=True), row(3, 300)]
        rows = screen.todo_rows()
        self.assertEqual(rows[1][0], "  item 2\tno next step · next · 10m")   # first, though not oldest
        self.assertEqual(rows[1][1], "claude")
        self.assertIn("No next step yet · AGI · up next", [text for text, _ in screen.todo_detail(screen.todo_list[1], 60)])
        screen.notes, screen.board, screen.board_kind = [], None, "tasks"
        screen.request_status = lambda: None
        screen.enter_todo()
        screen.todo_key(curses.KEY_DOWN)                           # T1, after the next one
        with mock.patch.object(store, "set_next_todo") as typed:
            # screen audit B2: in the list, "n" is the start of a message ("nice, thanks"), not a command
            self.assertFalse(screen.todo_key("n"))
        typed.assert_not_called()
        screen.enter_todo()
        screen.todo_key(curses.KEY_DOWN)
        self.assertTrue(screen.todo_key("\r"))                    # opened: a typed n still goes to the box (#6817)
        with mock.patch.object(store, "set_next_todo") as typed:
            self.assertFalse(screen.todo_key("n"))
        typed.assert_not_called()
        screen.enter_todo()
        screen.todo_key(curses.KEY_DOWN)
        self.assertTrue(screen.todo_key("\r"))                    # Ctrl+N makes it next
        with mock.patch.object(store, "set_next_todo", return_value={"id": 1, "owner": "codex"}) as picked:
            self.assertTrue(screen.todo_key("\x0e"))              # no writer thread: written at once
        picked.assert_called_once_with(store.USER, 1)
        self.assertEqual(screen.todo_view(80, 10)[-1], ("T1 is codex's next", "dim"))   # the saved row's owner
        jobs = []                                                  # Codex (#4239): off the keyboard's thread
        screen.writer = mock.Mock(submit=lambda *job: jobs.append(job))
        self.assertTrue(screen.todo_key("\x0e"))
        self.assertEqual(jobs, [("todo-next", store.set_next_todo, store.USER, 1)])
        self.assertEqual(screen.todo_view(80, 10)[-1], ("Marking T1 next…", "dim"))
        screen.next_todo_result(None, ValueError("Only the owner or the user can change the next to-do"))
        self.assertEqual(screen.todo_view(80, 10)[-1][1], "error")
        screen.next_todo_result({"id": 1, "owner": "claude"}, None)
        self.assertEqual(screen.todo_view(80, 10)[-1], ("T1 is claude's next", "dim"))

    def test_a_t_number_in_a_message_opens_that_to_do_even_when_done(self):
        import time
        from datetime import datetime
        screen = self.screen()
        screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4, "menu_on": 5, "rule": 6, "error": 7,
                       "code": 8, "me": 9, "found": 10}
        screen.highlight, screen.notes, screen.board, screen.board_kind = None, [], None, "tasks"
        out = []
        screen._inline("T4157 is next, see #4156 and AT4 or T42x", 0, out)
        targets = [(text, getattr(attr, "target", None)) for text, attr in out]
        self.assertIn(("T4157", ("todo", 4157)), targets)
        self.assertIn(("#4156", ("message", 4156)), targets)
        self.assertEqual("".join(text for text, _ in out), "T4157 is next, see #4156 and AT4 or T42x")
        self.assertFalse(any(text in ("T4", "T42") for text, _ in targets))    # inside words: not links
        made = datetime.fromtimestamp(time.time() - 600).astimezone().isoformat()
        item = lambda n, result: {"id": n, "source_id": 4000 + n, "project": "AGI", "title": f"item {n}",
                                  "owner": "claude", "next_action": "go", "next_actor": None, "due_at": None,
                                  "reference": None, "result": result, "created_at": made, "updated_at": made,
                                  "revision": 1, "is_next": False}
        screen.todo_all = [item(1, None), item(2, "shipped in db4ee48")]
        screen.todo_list = [screen.todo_all[0]]
        jumped = []
        screen.go_to = jumped.append
        screen.open_todo(2)                                        # done: still opens, with its result
        self.assertEqual(screen.todo_open, 2)
        shown = [text for text, _ in screen.todo_view(80, 12)]
        self.assertIn("Done    shipped in db4ee48", shown)
        self.assertTrue(screen.todo_key("\r"))                    # Enter: where it was promised
        self.assertEqual(jumped, [4002])
        # Codex (#4280): a long result was cut at 50 columns; it wraps with the other fields
        screen.todo_all[1]["result"] = "shipped in db4ee48 after the Mini gate, reviewed twice, with the store and the screen together"
        screen.open_todo(2)
        result = " ".join(text.strip() for text, _ in screen.todo_view(50, 20))
        self.assertIn("with the store and the screen together", result)
        # and the T number on a ◷ line opens it, as in a message
        segments = screen._refs("T4157 claude · First daily review · see #4156", 4)
        self.assertEqual([(text, getattr(attr, "target", None)) for text, attr in segments],
                         [("T4157", ("todo", 4157)), (" claude · First daily review · see ", None), ("#4156", ("message", 4156))])
        self.assertEqual(screen._refs("Rate limit", 4), [("Rate limit", 4)])
        screen.leave_todo()
        screen.open_todo(99)                                        # not a to-do: said, nothing opened
        self.assertIsNone(screen.todo_open)
        self.assertIn("T99 isn't a to-do here", screen.notes[-1][0])

    def test_an_answer_inside_a_message_names_whose_message_it_answers(self):
        # the user (#4304): "↪ #4294" further down a message showed only the number
        screen = self.screen()
        screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4, "me": 5, "code": 6, "found": 7}
        screen.highlight = None
        screen.by_id = {4294: {"id": 4294, "sender": "user", "kind": "msg", "text": "a question"},
                        4296: {"id": 4296, "sender": "codex", "kind": "msg", "text": "a note"}}
        out = []
        screen._inline("1. done ↪ #4294 Yes, it is. ↪ #4296 Agreed. See #4296 and ↪ #9999", 0, out)
        text = "".join(piece for piece, _ in out)
        self.assertEqual(text, "1. done ↪ #4294 you Yes, it is. ↪ #4296 codex Agreed. See #4296 and ↪ #9999")
        self.assertEqual(next(attr for piece, attr in out if piece == " you"), 5)    # the user's own colour

    def test_a_send_in_flight_moves_nothing_and_the_jump_hint_is_a_button(self):
        # the user (#4357): "sending…" was a note that pushed the chat up a row; the jump hint sat at the
        # right and couldn't be clicked
        screen = self.screen()
        screen.notes, screen.sending = [], {"text": "draft"}
        self.assertEqual(screen.notes, [])                         # no row added: the chat stays where it was
        screen.rail_shown, screen.left, screen.rows_top, screen.shown_rows = False, 0, 0, []
        screen.view, screen.scroll, screen.unseen = None, 12, {7: "codex", 8: "codex", 9: "codex"}
        screen.menu_closed, screen.draft = False, "/"               # Codex (#4373): with the / menu open
        screen.hint_spot = (20, 30, 52)                            # " ▼ 3 new · Esc to jump " in the middle
        self.assertFalse(screen.clicked(20, 10))                   # beside it: nothing
        self.assertTrue(screen.clicked(20, 40))
        self.assertEqual((screen.scroll, screen.unseen), (0, {}))   # at the latest in one click, menu or not

    def test_a_released_request_says_what_it_waits_on_and_its_numbers_open(self):
        # T4254 (the user, #4323; Codex, #4287): "no owner" hid a named handoff and a deferral to to-dos
        from datetime import datetime
        screen = self.screen()                                     # sets up the import path first (#4406)
        from agi.ui.text import waiting_for
        now = datetime.now().astimezone().isoformat()
        self.assertEqual(waiting_for({"handoff_to": "codex"}), "→ codex")
        self.assertEqual(waiting_for({"deferred_todos": [4171, 4159]}), "waits T4171 T4159")
        self.assertEqual(waiting_for({}), "no owner")
        screen.task_list = [{"id": 3211, "text": "the docs", "state": "released", "owner": None, "event_ts": now,
                             "note": "Waiting for T4326", "deferred_todos": [4326]},
                            {"id": 3990, "text": "rust folder", "state": "released", "owner": None, "event_ts": now,
                             "handoff_to": "codex"}]
        rows = [text.strip() for text, kind in screen.task_rows() if kind != "heading"]
        self.assertIn("#3211 waits T4326 · the docs", rows)        # said once, not "waits T4326 · Waiting for T4326"
        self.assertIn("#3990 → codex · rust folder", rows)
        screen.task_list[0]["note"] = "Waiting for the combined gate before picking this up"   # a real note stays
        self.assertIn("#3211 waits T4326 · Waiting for the combined gate before picking this up · the docs",
                      [text.strip() for text, kind in screen.task_rows() if kind != "heading"])
        opened, jumped = [], []
        screen.open_todo, screen.go_to = opened.append, jumped.append
        screen.rail_shown, screen.left, screen.rows_top, screen.shown_rows = False, 0, 0, []
        screen.note_spots = [(30, 2, 7, "message", 3211), (30, 14, 19, "todo", 4326)]   # as the notes drew them
        self.assertTrue(screen.clicked(30, 15))
        self.assertTrue(screen.clicked(30, 3))
        self.assertEqual((opened, jumped), ([4326], [3211]))
        # a number cut short at a narrow width isn't a link: "T41…" mustn't open T41 (#4406)
        self.assertEqual(screen.note_links("see T4326 and T41…", 2), [(6, 11, "todo", 4326)])
        self.assertEqual(screen.note_links("#9 waits T41… · the docs", 2), [(2, 4, "message", 9)])   # mid-row too
        self.assertEqual(screen.note_links("#3211 waits T4326", 2), [(2, 7, "message", 3211), (14, 19, "todo", 4326)])

    def test_a_task_names_its_helpers_after_its_driver(self):
        # the user (#4145, #4168): one driver, helpers shown; Codex's store gives `helpers` (#4183)
        from datetime import datetime
        screen = self.screen()
        now = datetime.now().astimezone().isoformat()
        screen.task_list = [
            {"id": 7, "text": "the to-do", "state": "claimed", "owner": "claude", "helpers": ["claude", "codex"],
             "event_ts": now},
            {"id": 3, "text": "the icon", "state": "done", "owner": "codex", "helpers": ["claude"], "result": "ok",
             "event_ts": now}]
        rows = [text.strip() for text, kind in screen.task_rows() if kind != "heading"]
        self.assertTrue(rows[0].startswith("#7 claude +codex on it"), rows)   # the driver once, then the others
        self.assertTrue(rows[1].startswith("#3 codex done ✓"), rows)          # an ended one: just who closed it

    def test_a_claim_held_over_a_day_says_so_in_the_owners_colour(self):
        # T4253 (#4240): a forgotten claim is visible to everyone, in words on the rail and in /tasks; the header
        # keeps its owner's colour (the user's colour read as the user's own task, #23593)
        import collections
        from datetime import datetime, timedelta
        screen = self.screen()
        screen.attr = collections.defaultdict(int, {"user": 11, "name:claude": 22, "name:codex": 33, "dim": 44,
                                                    "error": 55, "menu_on": 66})
        fresh = datetime.now().astimezone().isoformat()
        old = (datetime.now().astimezone() - timedelta(hours=26)).isoformat()
        screen.task_list = [{"id": 9, "text": "today's", "state": "claimed", "owner": "codex", "event_ts": fresh},
                            {"id": 4, "text": "forgotten", "state": "claimed", "owner": "claude", "event_ts": old}]
        screen.rail_sorted = (None, [])
        colours = {task["id"]: attr for task, _, attr in screen.rail_tasks()}
        self.assertEqual(colours, {9: 33, 4: 22})
        screen.rail_focus = screen.rail_open = None
        forgotten = screen.rail_task(screen.task_list[1], "claude", 22)
        self.assertIn(("  held over a day", 55), [(text.rstrip(), attr) for text, attr, _ in forgotten])
        self.assertNotIn("held over a day", " ".join(text for text, _, _ in screen.rail_task(screen.task_list[0], "codex", 33)))
        rows = [text.strip() for text, kind in screen.task_rows() if kind != "heading"]
        self.assertIn("· over a day", next(row for row in rows if row.startswith("#4 ")))
        self.assertNotIn("over a day", next(row for row in rows if row.startswith("#9 ")))

    def test_a_claim_shows_what_its_owner_is_doing_now(self):
        # the user (#5215-#5218): a claim says who, and now also what's under way, so nobody starts the same
        # outside change twice (Codex's store gives `doing` on an active claim, #5226)
        from datetime import datetime
        screen = self.screen()
        now = datetime.now().astimezone().isoformat()
        doing = "renaming the GitHub repositories"
        screen.task_list = [
            {"id": 5202, "text": "rename it", "state": "claimed", "owner": "claude", "doing": doing, "event_ts": now},
            {"id": 7, "text": "the docs", "state": "claimed", "owner": "codex", "event_ts": now},
            {"id": 3, "text": "the icon", "state": "done", "owner": "codex", "doing": "stale", "event_ts": now}]
        rows = [text.strip() for text, kind in screen.task_rows() if kind != "heading"]
        self.assertIn(f"#5202 claude on it", rows[-2])
        self.assertIn(f"· ▸ {doing} · rename it", rows[-2])
        self.assertNotIn("▸", rows[-1] + rows[-3])          # no doing: nothing extra; an ended claim: never shown
        screen.attr = collections.defaultdict(int)
        screen.rail_open = screen.rail_focus = None
        header, line, words = screen.rail_task(screen.task_list[0], "claude", 0)
        self.assertEqual((line[0], words[0]), (f"  ▸ {doing}", "  rename it"))
        self.assertEqual(len(screen.rail_task(screen.task_list[1], "codex", 0)), 2)   # header and words only
        screen.rail_open = 5202                                                         # opened: all of it, wrapped
        opened = [text for text, _, _ in screen.rail_task(screen.task_list[0], "claude", 0)]
        self.assertTrue(opened[1].startswith("  ▸ renaming"), opened)
        self.assertIn("repositories", " ".join(opened))
        screen.rail_open = None                                    # named (T6712, #10785): the name, then who and since
        screen.task_list[0]["name"] = "Repo rename"
        named = [text for text, _, _ in screen.rail_task(screen.task_list[0], "claude", 0)]
        self.assertEqual(named[0], "Repo rename")
        self.assertTrue(named[1].startswith("  #5202 claude"), named)
        self.assertEqual(len(named), 2)                            # what it's doing shows once opened

    def test_a_request_marked_until_done_says_so(self):
        # T10315 (the user, #10312, #10324): a request an agent keeps working until its project's to-dos are done
        from datetime import datetime
        screen = self.screen()
        now = datetime.now().astimezone().isoformat()
        screen.task_list = [{"id": 10217, "text": "do all AGI todos", "state": "claimed", "owner": "claude",
                             "until_done": "AGI", "event_ts": now},
                            {"id": 7, "text": "the docs", "state": "claimed", "owner": "codex", "event_ts": now}]
        rows = [text.strip() for text, kind in screen.task_rows() if kind != "heading"]
        marked = [row for row in rows if row.startswith("#10217 ")]
        self.assertIn("· until all AGI to-dos are done ·", marked[0])
        self.assertNotIn("until", next(row for row in rows if row.startswith("#7 ")))
        screen.attr = collections.defaultdict(int)
        screen.rail_open = screen.rail_focus = 10217
        opened = [text for text, _, _ in screen.rail_task(screen.task_list[0], "claude", 0)]
        self.assertEqual(" ".join(row.strip() for row in opened[1:3]), "until all AGI to-dos are done")
        screen.rail_open = None
        self.assertEqual(len(screen.rail_task(screen.task_list[0], "claude", 0)), 2)   # closed: as before
        screen.task_list[0]["until_done"] = "Art\nlab \x1b[31m  site"                      # one line, nothing raw
        rows = [text.strip() for text, kind in screen.task_rows() if kind != "heading"]
        marked = next(row for row in rows if row.startswith("#10217 "))
        self.assertIn("until all Art lab ", marked)
        self.assertNotIn("\x1b", marked); self.assertNotIn("\n", marked); self.assertNotIn("  site", marked)

    def test_handoff_keeps_its_next_step_above_recent_completions(self):
        from datetime import datetime
        screen = self.screen()
        now = datetime.now().astimezone().isoformat()
        screen.task_list = [
            {"id": number, "text": "Finished", "owner": "codex", "state": "done", "event_ts": now}
            for number in range(9, 5, -1)
        ] + [{"id": 1, "text": "Check the release", "owner": None, "state": "released", "event_ts": now,
              "note": "Run Win11\n and check the hash"}]
        rows = [text.strip() for text, kind in screen.task_rows() if kind != "heading"]
        self.assertEqual(rows[0], "#1 handoff · Run Win11 and check the hash · Check the release")
        self.assertEqual(len(rows), 4)



class TimeCheckProjectTests(unittest.TestCase):
    """T24745 (Ollama, #24727): a "/todo #N 30m" check used to be filed under "AGI" on any machine. Checked through
    the real save and list, not the helper alone (Codex, #24765)."""

    def listed_project(self, setting):
        import json
        from unittest import mock
        from agi import projects, store
        from agi.ui.todo_panel import _add_check
        with mock.patch.dict(os.environ, AGI_PROJECTS=json.dumps(setting) if setting else ""):
            projects._load.cache_clear()
            try:
                request = store.append_message("user", "Please fix the thing")
                store.take_task("codex", request["id"], doing="fixing")
                _add_check(request["id"], None, time.time() + 1800, None, None)
                return next(item["project"] for item in store.list_todos() if item["source_id"] == request["id"])
            finally:
                projects._load.cache_clear()

    def project(self, ident, label):
        return {"id": ident, "label": label, "repo": f"/x/{ident.lower()}"}

    def test_no_project_or_several_file_it_under_a_neutral_heading(self):
        self.assertEqual(self.listed_project(None), "Requests")
        two = {"projects": [self.project("Site", "Site"), self.project("App", "App")]}
        self.assertEqual(self.listed_project(two), "Requests")

    def test_the_only_project_is_named_even_with_a_label_too_long_to_store(self):
        self.assertEqual(self.listed_project({"projects": [self.project("Site", "Site")]}), "Site")
        long = "L" * 81                         # projects accepts it; a to-do's project holds 80 characters
        self.assertEqual(self.listed_project({"projects": [self.project("Site", long)]}), long)

    def test_the_heading_never_reads_as_a_configured_project(self):
        # Codex, #24765: a project with ID "Requests" and label "Help desk" took the timed checks
        taken = {"projects": [self.project("Site", "Site"), self.project("Requests", "Help desk")]}
        self.assertEqual(self.listed_project(taken), "Request checks")
        all_taken = {"projects": [self.project("Requests", "a"), self.project("Request_checks", "Request checks"),
                                  self.project("Checks", "Checks on requests")]}
        self.assertEqual(self.listed_project(all_taken), "Requests 2")


class TodoHoldDisplayTests(unittest.TestCase):
    """T29505: held to-dos show under Waiting as 'on hold' with their Hold reason in /todo detail,
    enriched only on WindowBoard so CLI/agent views stay untouched."""

    def _screen_with_todos(self, todos):
        screen = test_ui.JoinLeaveTests.screen(self)
        screen.attr = collections.defaultdict(int)
        screen.guard = {"mode": "normal"}
        screen.claims = {}
        screen.presence = {}
        screen.task_list = []
        screen.acks = {}
        screen.wakes = {}
        screen.last_id = 0
        screen.picker = None
        screen.panel_state = None
        screen.todo_all = todos
        screen.todo_list = [todo for todo in todos if todo["result"] is None]
        screen.todo_lines = {}
        screen.questions = []
        screen.by_id = {}
        screen.set_guard = lambda guard: setattr(screen, "guard", guard)
        screen.update_marks = lambda: None
        screen.check_picker = lambda: None
        screen.refresh_who = lambda: False
        return screen

    def _apply_board(self, screen, board):
        result = ({"mode": "normal"}, {}, {}, 0, board.tasks, board.todos, {}, {}, [])
        return screen.apply_status(result)

    def test_overlapping_holds_release_one_then_both_and_refresh_open_panel(self):
        from agi import store
        source = store.append_message("user", "Hold display test")
        ready = store.add_todo("claude", source["id"], "AGI", "Held agent item", "claude",
                               "Do the work", next_actor="claude", name="held-agent")
        store.set_next_todo("claude", ready["id"])
        unassigned = store.add_todo("claude", source["id"], "AGI", "Held no-next item", "claude",
                                    "Decide later", next_actor=None, name="held-none")
        blocked = store.add_todo("claude", source["id"], "AGI", "Held with wait", "claude",
                                 "Wait then run", next_actor="claude", wait_for=f"todo:{ready['id']}",
                                 name="held-wait")
        needs_user = store.add_todo("claude", source["id"], "AGI", "Held user ask", "claude",
                                    "Pick 1a or 1b?", next_actor="user", name="held-user")
        ready_rev = ready["revision"]

        _, _, _, board0 = store.window_status()
        screen = self._screen_with_todos(board0.todos)
        screen.enter_todo()
        screen.todo_focus = ready["id"]
        before_rows = [text for text, _ in screen.todo_rows()]
        self.assertTrue(any(row.startswith("  held-agent\tclaude · next") for row in before_rows), before_rows)

        # Overlapping lane + --all holds: WindowBoard carries both reasons, CLI list_todos() stays untouched.
        lane_hold = store.pause_todos("Waiting on Pavilion", lane="pavilion", todo_ids=[ready["id"]])
        all_hold = store.pause_todos("Evening freeze", everything=True)
        cli_ready = next(item for item in store.list_todos() if item["id"] == ready["id"])
        self.assertNotIn("held", cli_ready)
        self.assertNotIn("hold_reasons", cli_ready)
        self.assertEqual(cli_ready["revision"], ready_rev)

        _, _, _, board1 = store.window_status(board0)
        changed = self._apply_board(screen, board1)
        self.assertTrue(changed)
        self.assertEqual(screen.todo_focus, ready["id"])

        rows = [text for text, _ in screen.todo_rows()]
        # Needs you stays in group 0 with its question accessible.
        needs_idx = next(i for i, r in enumerate(rows) if r.startswith("Needs you · "))
        waiting_idx = next(i for i, r in enumerate(rows) if r.startswith("Waiting · "))
        self.assertFalse(any(r.startswith("Ready for agents · ") for r in rows), rows)
        user_idx = next(i for i, r in enumerate(rows) if "Pick 1a or 1b?" in r)
        self.assertGreater(user_idx, needs_idx)
        self.assertLess(user_idx, waiting_idx)

        # Held agent item keeps · next and moves under Waiting with 'on hold'; unassigned & wait_for also say 'on hold'.
        ready_row = next(r for r in rows if r.startswith("  held-agent\t"))
        self.assertIn("\ton hold · next · ", ready_row)
        self.assertTrue(any(r.startswith("  held-none\ton hold · ") for r in rows), rows)
        self.assertTrue(any(r.startswith("  held-wait\ton hold · ") for r in rows), rows)

        # Running gate status is preserved in the row even while held.
        screen.todo_lines = {ready["id"]: "checking · here · 2 min"}
        self.assertIn("on hold · next · checking",
                      next(text for text, _ in screen.todo_rows() if text.startswith("  held-agent\t")))

        # Detail views explain the hold separately (both reasons, no stale Ready label, prerequisite preserved).
        by_id = {item["id"]: item for item in board1.todos}
        ready_detail = "\n".join(text for text, _ in screen.todo_detail(by_id[ready["id"]], 72))
        self.assertIn("On hold · AGI · up next", ready_detail)
        self.assertNotIn("Ready for", ready_detail)
        self.assertIn("Hold", ready_detail)
        self.assertIn("Waiting on Pavilion", ready_detail)
        self.assertIn("Evening freeze", ready_detail)

        blocked_detail = "\n".join(text for text, _ in screen.todo_detail(by_id[blocked["id"]], 72))
        self.assertIn(f"Waiting for T{ready['id']} to finish · on hold", blocked_detail)
        self.assertIn("Evening freeze", blocked_detail)

        user_detail = "\n".join(text for text, _ in screen.todo_detail(by_id[needs_user["id"]], 72))
        self.assertIn("Needs you · on hold", user_detail)
        self.assertIn("Evening freeze", user_detail)

        # Releasing one hold keeps it held under the remaining reason.
        store.resume_todos(lane_hold["id"])
        _, _, _, board2 = store.window_status(board1)
        self.assertTrue(self._apply_board(screen, board2))
        by_id2 = {item["id"]: item for item in board2.todos}
        self.assertTrue(by_id2[ready["id"]].get("held"))
        self.assertEqual(by_id2[ready["id"]]["hold_reasons"], ["Evening freeze"])

        # Releasing the second hold returns ready to Ready for agents with next preserved.
        store.resume_todos(all_hold["id"])
        _, _, _, board3 = store.window_status(board2)
        self.assertTrue(self._apply_board(screen, board3))
        self.assertEqual(screen.todo_focus, ready["id"])
        after_rows = [text for text, _ in screen.todo_rows()]
        self.assertTrue(any(r.startswith("Ready for agents · ") for r in after_rows), after_rows)
        self.assertTrue(any(r.startswith("  held-agent\tclaude · next") for r in after_rows), after_rows)

    def test_ctrl_f_matches_visible_metadata_per_field_and_normalizes_query(self):
        # T29660 (Codex #29653, Claude #29657): search project, owner, next_actor, T<id>, on hold,
        # prerequisite, you, no next step, and #question_id per field without cross-field false matches.
        from datetime import datetime
        made = datetime.fromtimestamp(time.time() - 60).astimezone().isoformat()
        todos = [
            {"id": 4172, "source_id": 4000, "project": "Artlab", "title": "Windows preview check",
             "name": "Windows preview", "owner": "claude", "next_action": "Decide later", "next_actor": None,
             "due_at": None, "reference": None, "result": None, "created_at": made, "updated_at": made,
             "revision": 1, "is_next": False},
            {"id": 21345, "source_id": 21300, "project": "Artlab", "title": "Live paint",
             "name": "live-paint", "owner": "claude", "next_action": "Ship it", "next_actor": "codex",
             "wait_for": "todo:4172", "held": True, "hold_reasons": ["Unique secret hold reason"],
             "due_at": None, "reference": None, "result": None, "created_at": made, "updated_at": made,
             "revision": 1, "is_next": True},
            {"id": 29000, "source_id": 28990, "project": "AGI", "title": "User decision",
             "name": "pick-colour", "owner": "gemini", "next_action": "Pick 1a or 1b?", "next_actor": "user",
             "due_at": None, "reference": None, "result": None, "created_at": made, "updated_at": made,
             "revision": 1, "is_next": False},
        ]
        screen = self._screen_with_todos(todos)
        screen.questions = [{"question_id": 29147, "project": "AGI", "asker": "codex",
                             "missing": ["1a"], "ts": made}]
        screen.enter_todo()

        def ids_for(query):
            screen.todo_filter = query
            return [todo["id"] for _, _, todo in screen.todo_entries() if todo]

        self.assertEqual(ids_for("T4172"), [21345, 4172])          # T4172 itself + prerequisite of 21345 (is_next first)
        self.assertEqual(ids_for("#29147"), [-29147])              # marked question by #id
        self.assertEqual(ids_for("-29147"), [])                    # negative internal id never exposed
        self.assertEqual(ids_for("on hold"), [21345])
        self.assertEqual(ids_for("on T4172 to finish"), [21345])   # held row still found by prerequisite
        self.assertEqual(ids_for("claude "), [21345, 4172])        # trailing space normalized
        self.assertEqual(ids_for("codex"), [-29147, 21345])        # distinct next_actor + question asker
        self.assertEqual(ids_for("you"), [29000])                  # visible "you" on Needs-you row
        self.assertEqual(ids_for("no next step"), [4172])          # visible "no next step"
        self.assertEqual(ids_for("Unique secret hold"), [])        # free-text hold_reasons excluded
        self.assertEqual(ids_for("Artlab claude"), [])             # cross-field phrase must not match
        self.assertEqual(ids_for(" "), [29000, -29147, 21345, 4172])  # lone space shows whole list

        screen.todo_filter = "zzz-none"
        self.assertEqual(screen.todo_rows(), [("No matches for “zzz-none”", "dim")])

        # Clearing the filter restores the full list without changing is_next.
        screen.todo_filter = None
        restored = [todo for _, _, todo in screen.todo_entries() if todo]
        self.assertEqual([t["id"] for t in restored], [29000, -29147, 21345, 4172])
        self.assertTrue(next(t for t in restored if t["id"] == 21345)["is_next"])

    def test_opened_task_detail_enter_jumps_esc_backs_and_draft_hides_enter_hint(self):
        # T29769 (Codex #29762, Claude #29766): detail-wide Enter jumps to #N after scrolling (both \r and
        # KEY_ENTER), Esc returns to /tasks on the same row vs closes standalone, and a non-empty draft hides
        # the Enter hint without losing the draft.
        import curses
        from datetime import datetime
        from unittest import mock

        now = datetime.now().astimezone().isoformat()
        long_text = " ".join(f"word{i}" for i in range(60))
        tasks = [
            {"id": 101, "text": long_text, "name": "First task", "state": "claimed", "owner": "claude",
             "doing": "checking", "event_ts": now},
            {"id": 202, "text": "Second request", "name": "Second task", "state": "done", "owner": "codex",
             "result": "shipped", "event_ts": now},
        ]

        def make_screen():
            s = test_ui.JoinLeaveTests.screen(self)
            s.attr = collections.defaultdict(int)
            s.task_list = list(tasks)
            s.rail_shown = False
            s.rail_focus = None
            s.panel_state = None
            s.panel_back = None
            s.task_detail_notes = None
            s.draft = ""
            s.cursor = 0
            s.chat_width = lambda: 52
            return s

        # 1. Both Enter keys (\r and KEY_ENTER) jump after scrolling and leave no stale focus
        for enter_key in ("\r", curses.KEY_ENTER):
            with self.subTest(enter=enter_key):
                s = make_screen()
                jumped = []
                s.go_to = lambda target: (jumped.append(target), s.note(f"Jumped to #{target}"))
                s.show_board("tasks")
                s.rail_focus = 101
                self.assertIn("Enter opens", s.panel_state.key_row())
                s.open_task(101)
                self.assertIn("Esc back", s.panel_state.key_row())
                self.assertIn("Enter jumps to #101", s.panel_state.key_row())
                s.key(curses.KEY_DOWN)
                self.assertGreater(s.panel_state.offset, 0)
                s.key(enter_key)
                self.assertEqual(jumped, [101])
                self.assertIsNone(s.panel_state)
                self.assertIsNone(s.panel_back)
                self.assertIsNone(s.rail_focus)
                self.assertIn("Jumped to #101", s.notes[0][0])
                # Typing afterward goes straight into the draft
                s.key("h")
                self.assertEqual(s.draft, "h")

        # 1b. Submitting /tasks in a narrow window clears draft and immediately renders "Enter opens" in notes[0][0]
        s_cmd = make_screen()
        s_cmd.draft, s_cmd.cursor = "/tasks", 6
        test_ui.JoinLeaveTests.run_command(self, s_cmd, "/tasks")
        self.assertEqual(s_cmd.draft, "")
        self.assertIn("Enter opens", s_cmd.notes[0][0])

        # 2. Unloaded request runs real go_to() (opens history view for a message outside screen.by_id)
        from agi import store
        old_msg = store.append_message("user", "Older unloaded request")
        s = test_ui.SelectionTests.screen(self, width=60)
        s.row_owners, s.jumped_from, s.nav = [], [], 0
        s.body_height, s.hint_shown, s.pinned, s.unfolded = 18, False, None, set()
        s.rail_focus = s.panel_state = s.panel_back = s.task_detail_notes = None
        s.read_store = lambda fn, cb: cb(fn())
        s.task_list = [{"id": old_msg["id"], "text": old_msg["text"], "name": "Old task",
                        "state": "done", "owner": "codex", "result": "done", "event_ts": now}]
        s.open_task(old_msg["id"])
        self.assertIn("Esc closes", s.notes[0][0])
        self.assertIn(f"Enter jumps to #{old_msg['id']}", s.notes[0][0])
        s.key("\r")
        self.assertIsNone(s.panel_state)
        self.assertIsNotNone(s.view)
        self.assertEqual(s.pinned, (old_msg["id"], None))
        self.assertIn(f"#{old_msg['id']} · Tab goes back", s.notes[0][0])

        # 3. Esc from /tasks preserves selected row; Esc standalone closes cleanly
        s = make_screen()
        s.show_board("tasks")
        s.panel_state.chosen = 202
        s.open_task(202)
        self.assertIn("Esc back", s.panel_state.key_row())
        s.key(curses.KEY_DOWN)
        s.escape()
        self.assertIsNotNone(s.panel_state)
        self.assertEqual(s.panel_state.kind, "tasks")
        self.assertEqual(s.panel_state.chosen, 202)
        s.escape()
        self.assertEqual(s.notes, [])

        # Standalone open_task shows Esc closes and Esc closes cleanly
        s2 = make_screen()
        s2.open_task(202)
        self.assertIn("Esc closes", s2.panel_state.key_row())
        s2.escape()
        self.assertEqual(s2.notes, [])

        # 4. With a draft in the box, opening detail or /tasks hides the Enter hint and keeps the draft
        s = make_screen()
        s.draft, s.cursor = "half typed", 10
        s.show_board("tasks")
        self.assertNotIn("Enter opens", s.panel_state.key_row())
        s.open_task(101)
        self.assertNotIn("Enter jumps to #101", s.panel_state.key_row())
        self.assertEqual(s.draft, "half typed")

    def test_open_todo_loads_history_beyond_window_and_skips_unknown_or_unloaded(self):
        import os
        import queue
        from unittest import mock
        from agi import store
        from agi.ui.screen import Screen

        class DummyWin:
            def getmaxyx(self):
                return (40, 100)

        class QueuedWriter:
            def __init__(self):
                self.jobs = []
                self.done = queue.Queue()

            def submit(self, kind, fn, *args, **kwargs):
                self.jobs.append((kind, fn, args, kwargs))

            def run_next(self):
                kind, fn, args, kwargs = self.jobs.pop(0)
                try:
                    self.done.put((kind, fn(*args, **kwargs), None))
                except Exception as error:
                    self.done.put((kind, None, error))

        a = store.AGENTS[0]
        src = store.append_message(a, "Seed for history test")
        item = store.add_todo(a, src["id"], "AGI", "Old item", a, "Step 0")
        for idx in range(1005):
            store.append_message(store.USER, f"pad {idx}")

        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            s = Screen(DummyWin())
        s.background_reads = False
        s.refresh_data(initial=True)
        s.writer = QueuedWriter()

        # todo_all=None and unknown ID must not submit a todo-history read
        s.todo_all = None
        s.open_todo(item["id"])
        self.assertEqual(s.writer.jobs, [])
        s.todo_all = store.list_todos(include_done=True)
        s.todo_list = store.list_todos()
        s.open_todo(999999)
        self.assertEqual(s.writer.jobs, [])

        # Clicked T-link submits todo-history after setting todo_open and loads History beyond 1,000 messages
        s.open_todo(item["id"])
        self.assertEqual(s.todo_open, item["id"])
        self.assertEqual([kind for kind, *_ in s.writer.jobs], ["todo-history"])
        s.writer.run_next()
        s.apply_writes()
        rows = [line for line, _ in s.todo_detail(item, 80)]
        self.assertIn("History", rows)
        self.assertTrue(any("added it" in line for line in rows))

    def test_open_todo_folds_live_arrivals_dedups_and_survives_window_eviction(self):
        import os
        import queue
        from unittest import mock
        from agi import store
        from agi.ui.screen import Screen

        class DummyWin:
            def getmaxyx(self):
                return (40, 100)

        class QueuedWriter:
            def __init__(self):
                self.jobs = []
                self.done = queue.Queue()

            def submit(self, kind, fn, *args, **kwargs):
                self.jobs.append((kind, fn, args, kwargs))

        a = store.AGENTS[0]
        src = store.append_message(a, "Seed for live history test")
        item = store.add_todo(a, src["id"], "AGI", "Live item", a, "Step 0")
        for idx in range(1005):
            store.append_message(store.USER, f"pad {idx}")

        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            s = Screen(DummyWin())
        s.background_reads = False
        s.refresh_data(initial=True)
        s.todo_all = store.list_todos(include_done=True)
        s.todo_list = store.list_todos()
        s.writer = QueuedWriter()

        # Open item -> initial read queued before the live update
        s.open_todo(item["id"])
        token1 = s.todo_history_token
        pre_update_snapshot = store.item_history("todo", item["id"], limit=20, events_only=True)

        # Live update arrives while initial read is pending, followed by 1,001 unrelated messages
        updated = store.update_todo(a, item["id"], item["revision"], next_action="Step 1")
        s.refresh_data()
        for idx in range(1001):
            store.append_message(store.USER, f"later {idx}")
        s.refresh_data()
        self.assertNotIn(updated["revision"], s.by_id)

        # Deliver the earlier snapshot -> both old creation and live update appear in descending order
        s.writer.done.put(("todo-history", (token1, item["id"], pre_update_snapshot), None))
        s.apply_writes()
        rows = [line for line, _ in s.todo_detail(updated, 80)]
        hist = [line for line in rows if "changed the next step" in line or "added it" in line]
        self.assertEqual(len(hist), 2)
        self.assertIn("changed the next step", hist[0])
        self.assertIn("added it", hist[1])

        # Duplicate dedup: update present in both live fold and saved read must appear once
        updated2 = store.update_todo(a, item["id"], updated["revision"], next_action="Step 2")
        s.refresh_data()
        full_snapshot = store.item_history("todo", item["id"], limit=20, events_only=True)
        s.writer.done.put(("todo-history", (token1, item["id"], full_snapshot), None))
        s.apply_writes()
        saved_ids = [rec["id"] for rec in s.todo_history[1]]
        self.assertEqual(saved_ids.count(updated2["revision"]), 1)
        self.assertEqual(saved_ids, sorted(saved_ids, reverse=True))

    def test_todo_history_stale_token_and_failed_read_bounded(self):
        import os
        import queue
        from unittest import mock
        from agi import store
        from agi.ui.screen import Screen

        class DummyWin:
            def getmaxyx(self):
                return (40, 100)

        class QueuedWriter:
            def __init__(self):
                self.jobs = []
                self.done = queue.Queue()

            def submit(self, kind, fn, *args, **kwargs):
                self.jobs.append((kind, fn, args, kwargs))

        a = store.AGENTS[0]
        src = store.append_message(a, "Seed for race test")
        item = store.add_todo(a, src["id"], "AGI", "Race item", a, "Step 0")
        other = store.add_todo(a, src["id"], "AGI", "Second item", a, "Other 0")

        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            s = Screen(DummyWin())
        s.background_reads = False
        s.refresh_data(initial=True)
        s.todo_all = store.list_todos(include_done=True)
        s.todo_list = store.list_todos()
        s.writer = QueuedWriter()

        # 1. Open A, leave, deliver A's late result -> ignored, cache stays None
        s.open_todo(item["id"])
        token_leave = s.todo_history_token
        snap_a = store.item_history("todo", item["id"], limit=20, events_only=True)
        s.leave_todo()
        self.assertIsNone(s.todo_history)
        s.writer.done.put(("todo-history", (token_leave, item["id"], snap_a), None))
        s.apply_writes()
        self.assertIsNone(s.todo_history)

        # 2. Open A, leave via Esc, reopen A, deliver first result -> ignored; second -> accepted
        s.open_todo(item["id"])
        token_first = s.todo_history_token
        s.escape()
        self.assertIsNone(s.todo_open)
        self.assertIsNone(s.todo_history)
        s.open_todo(item["id"])
        token_second = s.todo_history_token
        self.assertGreater(token_second, token_first)
        stale_marker = [{"id": 9999999, "ts": src["ts"], "sender": "system",
                         "todo_event": {"id": item["id"], "actor": a, "changes": {"title": "Stale"}}}]
        s.writer.done.put(("todo-history", (token_first, item["id"], stale_marker), None))
        s.apply_writes()
        self.assertNotIn(9999999, [r["id"] for r in s.todo_history[1]])
        s.writer.done.put(("todo-history", (token_second, item["id"], snap_a), None))
        s.apply_writes()
        self.assertIn(item["id"], [r["id"] for r in s.todo_history[1]])

        # 3. Failed initial read followed by 21 matching arrivals and 1,001 unrelated messages -> bounded at 20
        s.open_todo(other["id"])
        s.writer.done.put(("todo-history", None, OSError("disk busy")))
        s.apply_writes()
        rev = other["revision"]
        last_ids = []
        for idx in range(1, 22):
            other = store.update_todo(a, other["id"], rev, next_action=f"Step {idx}")
            rev = other["revision"]
            last_ids.append(rev)
        s.refresh_data()
        for idx in range(1001):
            store.append_message(store.USER, f"noise {idx}")
        s.refresh_data()
        self.assertEqual(s.todo_history[0], other["id"])
        self.assertEqual(len(s.todo_history[1]), 20)
        self.assertEqual([r["id"] for r in s.todo_history[1]], list(reversed(last_ids[-20:])))
        rows = [line for line, _ in s.todo_detail(other, 80)]
        self.assertIn("History", rows)


if __name__ == "__main__":
    unittest.main()
