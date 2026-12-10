""

import json
import re
import os
from pathlib import Path
import stat
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agi.ui import composer, desktop, render, text
from tests.test_ui import ScreenCase, Terminal, admin_ack, seed, woke



sys.path.insert(0, str(Path(__file__).resolve().parent))
from scratch_chat import setUpModule, tearDownModule

def flat(rows):
    return ["".join(part for part, _ in row) for row in rows]


class WrapIndentTests(unittest.TestCase):
    def test_leading_indent_of_a_line_is_kept(self):
        rows = text.wrap([("  ", 0)], "  ", [("  • nested", 0), ("\n", 0), ("    deeper", 0)], 40)
        self.assertEqual(flat(rows), ["    • nested", "      deeper"])

    def test_indent_is_kept_after_the_first_segment_and_in_a_user_row(self):
        rows = text.wrap([("❯ ", 0)], "  ", [("   a", 0)], 40)
        self.assertEqual(flat(rows), ["❯    a"])

    def test_whitespace_at_a_wrap_point_is_still_dropped(self):
        rows = text.wrap([("  ", 0)], "  ", [("aaaa bbbb cccc", 0)], 11)
        self.assertEqual(flat(rows), ["  aaaa bbbb", "  cccc"])


class WidthTests(unittest.TestCase):
    def test_skin_tone_modifier_adds_no_cells(self):
        self.assertEqual(text.text_width("👍"), 2)
        self.assertEqual(text.text_width("👍🏽"), 2)
        self.assertEqual(text.text_width("a👍🏽b"), 4)


class HintTests(unittest.TestCase):
    def test_hint_picks_the_longest_that_fits_and_cuts_the_last_resort(self):
        pick = render.Renderer._hint
        self.assertEqual(pick(30, " History view · Esc returns to latest ", " History · Esc "), " History · Esc ")
        self.assertEqual(pick(60, " History view · Esc returns to latest ", " History · Esc "),
                         " History view · Esc returns to latest ")
        self.assertEqual(text.text_width(pick(10, " long long long ", " also quite long ")), 10)

    def test_share_keeps_every_part_visible(self):
        parts = [("✻ claude working · 12s · a very long presence note indeed", 1), ("○ codex away", 2)]
        out = render.Renderer._share(parts, 40)
        self.assertEqual(out[1][0], "○ codex away")
        self.assertTrue(out[0][0].endswith("…"))
        self.assertLessEqual(sum(text.text_width(t) for t, _ in out) + 3, 40)
        self.assertEqual(render.Renderer._share(parts[1:], 40), parts[1:])


class NotifyTests(ScreenCase):
    def test_title_and_body_follow_a_double_dash(self):
        record = os.path.join(self.folder.name, "argv.json")
        tool = os.path.join(self.folder.name, "fake-notify")
        with open(tool, "w") as script:
            script.write(f"#!/usr/bin/env python3\nimport json, sys\njson.dump(sys.argv[1:], open({record!r}, 'w'))\n")
        os.chmod(tool, os.stat(tool).st_mode | stat.S_IXUSR)
        old = {key: os.environ.get(key) for key in ("AGI_NOTIFY_CMD", "AGI_NOTIFY")}
        os.environ["AGI_NOTIFY_CMD"] = tool
        os.environ.pop("AGI_NOTIFY", None)
        from unittest import mock
        try:
            with mock.patch.object(desktop.store, "DATA_DIR", Path(self.data)):
                shown = desktop.Desktop()
            shown._someone_focused = lambda: False
            self.assertTrue(shown.notify("claude", "-rf looks like an option"))
            for _ in range(100):
                if os.path.exists(record) and os.path.getsize(record):
                    break
                time.sleep(0.05)
            with open(record) as done:
                argv = json.load(done)
        finally:
            if shown.notifier:
                shown.notifier.close()
            for key, value in old.items():
                os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
        self.assertEqual(argv[-3:], ["--", "claude", "-rf looks like an option"])


class NarrowScreenTests(ScreenCase):
    def test_scroll_hint_has_its_own_row_and_stays_still_while_scrolling(self):
        screen = self.open(200)
        wheel_up = "\x1b[<64;10;5M"
        screen.type(wheel_up)
        self.assertTrue(screen.until(lambda: "Esc" in screen.term.text()))
        lines = screen.term.text().splitlines()
        row = next(n for n, line in enumerate(lines) if "Esc" in line)
        self.assertEqual(lines[row].split("▼")[0].split("│")[-1].strip(), "")
        start = len(screen.raw)
        screen.type(wheel_up)
        screen.pump(0.4)
        replay = Terminal(len(screen.term.grid), len(screen.term.grid[0]))
        replay.feed(screen.raw[:start].decode(errors="replace"))
        hint = replay.text().splitlines()[row]
        for ch in screen.raw[start:].decode(errors="replace"):
            replay.feed(ch)
            self.assertEqual(replay.text().splitlines()[row], hint, "the hint row changed mid-scroll (flicker)")

    def test_the_rail_stays_still_while_the_chat_scrolls(self):



        screen = self.open(200, rows=24, cols=100)
        self.assertTrue(screen.until(lambda: "agents" in screen.term.text().casefold() and "checking" not in screen.term.text()))
        screen.pump(0.5)
        for keys in ("\x1b[<64;60;5M", "abc", "\n", "x" * 80, "\x15\x15/", "\x1b?"):
            start = len(screen.raw)
            screen.type(keys)
            screen.pump(0.4)
            replay = Terminal(len(screen.term.grid), len(screen.term.grid[0]))
            replay.feed(screen.raw[:start].decode(errors="replace"))

            rail = [line[:render.RAIL_WIDTH + 1].rstrip() for line in replay.text().splitlines()]
            for ch in screen.raw[start:].decode(errors="replace"):
                replay.feed(ch)
                now = [line[:render.RAIL_WIDTH + 1].rstrip() for line in replay.text().splitlines()]
                self.assertEqual(now, rail, f"the rail moved after {keys!r} (flicker)")

    def test_a_fast_flick_keeps_every_wheel_step(self):


        screen = self.open(400, rows=24, cols=60)
        self.assertTrue(screen.until(lambda: "#400" in screen.term.text()))
        screen.type("\x1b[<64;30;5M" * 40)
        self.assertTrue(screen.until(lambda: "Esc" in screen.term.text()))
        screen.pump(0.5)
        shown = [int(n) for n in re.findall(r"#(\d+) (?:\d+ \w{3} )?\d\d:\d\d", screen.term.text())]
        self.assertLess(max(shown), 400 - 15, shown)

    def test_scrolled_hint_with_new_arrivals_is_cut_not_dropped(self):
        screen = self.open(60, cols=30)
        screen.type("\x1b[5~")
        self.assertTrue(screen.until(lambda: "▼" in screen.term.text()))
        screen.chat("say", "--from", "codex", "arrived")
        self.assertTrue(screen.until(lambda: "new" in screen.term.text() and "▼ 1" in screen.term.text()))
        self.assertIn("Esc", next(line for line in screen.term.text().splitlines() if "▼ 1" in line))

    def test_the_new_count_goes_down_as_new_messages_scroll_into_view(self):

        screen = self.open(60, rows=24, cols=80)
        self.assertTrue(screen.until(lambda: "#60" in screen.term.text()))
        for _ in range(3):
            screen.type("\x1b[5~")
        self.assertTrue(screen.until(lambda: "▼" in screen.term.text()))
        for n in range(3):
            screen.chat("say", "--from", "codex", f"arrival {n}")
        self.assertTrue(screen.until(lambda: "▼ 3 new" in screen.term.text()))
        def count():
            match = re.search(r"▼ (\d+) new", screen.term.text())
            return int(match.group(1)) if match else 0
        seen = []
        for _ in range(12):
            screen.type("\x1b[<65;30;5M")
            screen.pump(0.15)
            seen.append(count())
            if "arrival 2" in screen.term.text():
                break
        self.assertIn("arrival 0", screen.term.text())
        self.assertEqual(seen, sorted(seen, reverse=True), seen)
        self.assertTrue(any(0 < value < 3 for value in seen), seen)
        self.assertTrue(screen.until(lambda: "new" not in next(
            (line for line in screen.term.text().splitlines() if "▼" in line), "")))

    def test_the_shortcuts_hint_shows_once_at_any_width(self):

        for cols, where in ((100, -1), (34, None)):
            screen = self.open(0, rows=20, cols=cols)
            self.assertTrue(screen.until(lambda: "Message clau" in screen.term.text()))
            screen.pump(0.3)
            lines = screen.term.text().splitlines()
            self.assertEqual(sum("? for shortcuts" in line for line in lines), 1, (cols, lines))
            if where is not None:
                self.assertIn("? for shortcuts", lines[where])
            screen.quit()

    def test_history_hint_is_cut_not_dropped(self):
        seed(self.data, 1200)
        log = next((Path(self.data) / "chat").glob("*.jsonl"))
        lines = log.read_text().splitlines()
        record = json.loads(lines[4])
        record["text"] = "ancient needle here"
        lines[4] = json.dumps(record)
        log.write_text("\n".join(lines) + "\n")
        screen = self.open(cols=30)
        screen.type("/find ancient needle\r")
        self.assertTrue(screen.until(lambda: "History" in screen.term.text()))
        self.assertIn("Esc", next(line for line in screen.term.text().splitlines() if "History" in line))

    def test_both_agents_stay_on_the_activity_row(self):
        screen = self.open(5, cols=40)
        screen.chat("status", "--as", "claude", "working", "--note", "on something with a very long presence note")
        screen.chat("status", "--as", "codex", "idle")
        def both():
            lines = screen.term.text().splitlines()
            box = max((n for n, line in enumerate(lines) if line.startswith("❯")), default=None)
            return box is not None and box >= 2 and "claude" in lines[box - 2] and "codex" in lines[box - 2]
        self.assertTrue(screen.until(both))


class ShortScreenTests(ScreenCase):
    def test_menu_selection_and_activity_stay_visible_on_8_rows(self):
        screen = self.open(5, rows=8)
        names = list(composer.COMMAND_HELP)
        screen.type("/")
        self.assertTrue(screen.until(lambda: names[0] in screen.term.text()))
        for _ in range(4):
            screen.type("\x1b[B")
        self.assertTrue(screen.until(lambda: names[4] in screen.term.text()))
        lines = screen.term.text().splitlines()
        self.assertEqual(len(lines), 8)
        self.assertTrue(any("claude" in line or "checking" in line for line in lines))
        top = lines[0].strip()
        self.assertTrue(top and top not in "abcde" and set(top) != {"─"}, f"a transcript row remains: {top!r}")

    def test_five_row_composer_leaves_a_transcript_row(self):
        screen = self.open(5, rows=8)
        for word in "abcd":
            screen.type(word + "\n")
        screen.type("e")
        self.assertTrue(screen.until(lambda: "  e" in screen.term.text().splitlines()[-3]))
        lines = screen.term.text().splitlines()
        self.assertEqual(len(lines), 8)
        top = lines[0].strip()
        self.assertTrue(top and top not in "abcde" and set(top) != {"─"}, f"a transcript row remains: {top!r}")


class TranscriptTests(ScreenCase):
    ""

    def scene(self):
        screen = self.open(0, rows=30, cols=78)
        request = screen.chat("say", "--from", "user", "@claude please look")
        screen.chat("say", "--from", "claude", "first thought")
        screen.chat("say", "--from", "claude", "second thought")
        screen.chat("say", "--from", "codex", "--kind", "claim", "agi/store.py")
        screen.chat("take", "--as", "claude", str(request["id"]))
        screen.chat("say", "--from", "codex", "↪ #2 agreed with that")
        self.assertTrue(screen.until(lambda: "agreed with that" in screen.term.text()))
        return screen

    def click(self, screen, y, x):
        screen.type(f"\x1b[<0;{x + 1};{y + 1}M\x1b[<0;{x + 1};{y + 1}m")

    def test_a_click_over_an_open_box_never_reaches_the_message_behind_it(self):

        screen = self.scene()
        lines = screen.term.text().splitlines()
        y = next(at for at, line in enumerate(lines) if "second thought" in line)
        stamp = lines[y].rstrip()
        x = len(stamp) - 3
        screen.type("/settings\r")
        self.assertTrue(screen.until(lambda: "Settings" in screen.term.text()))
        top = next(at for at, line in enumerate(screen.term.text().splitlines()) if "╔" in line)
        self.assertGreaterEqual(y, top, "the box should cover that message")
        self.click(screen, y, x)
        screen.pump(0.8)
        self.assertNotIn("❯ /reply", screen.term.text())
        self.assertIn("╔", screen.term.text())
        screen.type("\x1b")
        if "Settings" not in screen.term.text():
            screen.type("/settings\r")
        self.assertTrue(screen.until(lambda: "Settings" in screen.term.text()))
        self.click(screen, 0, 40)
        self.assertTrue(screen.until(lambda: "╔" not in screen.term.text()))
        self.assertNotIn("❯ /reply", screen.term.text())

    def test_activity_rows_and_breaks(self):
        lines = self.scene().term.text().splitlines()
        self.assertIn("⚑ codex claimed agi/store.py", "\n".join(lines))
        self.assertIn("└  claude is on it", "\n".join(lines))
        second = next(n for n, line in enumerate(lines) if "second thought" in line)
        self.assertEqual(lines[second - 1].strip(), "")
        first = next(n for n, line in enumerate(lines) if line.startswith("● claude"))
        self.assertEqual(lines[first - 1].strip(), "")

    def test_coloured_words_in_your_messages_keep_the_band_behind_them(self):
        screen = self.open(0, rows=20, cols=78)
        screen.chat("say", "--from", "user", "ping @claude and `zxqcode` here")
        self.assertTrue(screen.until(lambda: "ping @claude" in screen.term.text()))
        screen.pump(0.5)
        import re
        for word in (b"@claude", b"zxqcode"):
            before = screen.raw[:screen.raw.rindex(word)]
            sgr = re.findall(rb"\x1b\[([0-9;]*)m", before)[-1]
            self.assertIn(b"48;5;236", sgr, word)

    def test_clicking_a_task_on_the_rail_jumps_to_its_request(self):
        self.prefill([("user", "@claude the zebra request"), ("claude", "claim", "task:1")]
                     + [("user", f"filler {n}") for n in range(30)])
        screen = self.open(0, rows=30, cols=100)
        request = {"id": 1}
        self.assertTrue(screen.until(lambda: "filler 29" in screen.term.text() and "the zebra request" in
                                     "".join(line[:render.RAIL_WIDTH] for line in screen.term.text().splitlines())))
        lines = screen.term.text().splitlines()
        row = next(n for n, line in enumerate(lines) if line.startswith(f"#{request['id']} claude"))
        self.click(screen, row, 2)
        self.assertTrue(screen.until(lambda: any("❯ @claude the zebra request" in line
                                                 for line in screen.term.text().splitlines())))

    def test_clicking_an_id_starts_a_reply_and_a_quote_jumps(self):
        screen = self.scene()
        lines = screen.term.text().splitlines()
        row = next(n for n, line in enumerate(lines) if "#6 " in line)
        self.click(screen, row, len(lines[row]) - 2)
        self.assertTrue(screen.until(lambda: "❯ /reply #6" in screen.term.text()))
        screen.chat("custom", "60", "1", "5")
        for n in range(25):
            screen.chat("say", "--from", "user", f"filler {n}")
        self.assertTrue(screen.until(lambda: "filler 24" in screen.term.text()))
        self.assertNotIn("first thought", screen.term.text())
        for _ in range(8):
            if screen.until(lambda: "↪ #2 claude" in screen.term.text(), 1):
                break
            screen.type("\x1b[5~")
        self.assertIn("↪ #2 claude", screen.term.text())
        lines = screen.term.text().splitlines()
        row = next(n for n, line in enumerate(lines) if "↪ #2 claude" in line)
        self.click(screen, row, 4)
        self.assertTrue(screen.until(lambda: "first thought" in screen.term.text()
                                     and "#2 · Tab goes back" in screen.term.text()))

    def test_any_message_number_jumps_and_tab_comes_back(self):


        first = 1
        self.prefill([("claude", "the zebra decision")] + [("user", f"filler {n}") for n in range(25)]
                     + [("codex", f"as we said in #{first}, keep it")])
        screen = self.open(0, rows=20, cols=70)
        self.assertTrue(screen.until(lambda: "keep it" in screen.term.text()))
        self.assertNotIn("zebra", screen.term.text())
        lines = screen.term.text().splitlines()
        row = next(n for n, line in enumerate(lines) if f"#{first}," in line)
        self.click(screen, row, lines[row].index(f"#{first},") + 1)
        self.assertTrue(screen.until(lambda: "the zebra decision" in screen.term.text()))
        screen.type("half typed")
        screen.type("\t")
        self.assertTrue(screen.until(lambda: "keep it" in screen.term.text() and "Back where you were"
                                     in screen.term.text()))
        self.assertNotIn("zebra", screen.term.text())
        self.assertIn("❯ half typed", screen.term.text())

    def prefill(self, records):
        ""
        folder = Path(self.data) / "chat"
        folder.mkdir(parents=True)
        day = time.strftime("%Y-%m-%d")
        with (folder / f"{day}.jsonl").open("w") as log:
            for number, record in enumerate(records, 1):
                sender, kind, said = record if len(record) == 3 else (record[0], "msg", record[1])
                log.write(json.dumps({"id": number, "ts": f"{day}T09:{number // 60:02d}:{number % 60:02d}+01:00",
                                      "sender": sender, "kind": kind, "text": said}) + "\n")
        (Path(self.data) / "seq").write_text(f"{len(records)}\n")

    def test_admin_posts_like_an_agent(self):

        self.prefill([("user", "@admin how did the Mini restart go?"), ("admin", "back on the new kernel, all checked"),
                      ("admin", "and backups are on"), ("claude", "thanks")])
        screen = self.open(0, rows=24, cols=70)
        self.assertTrue(screen.until(lambda: "backups are on" in screen.term.text()))
        lines = screen.term.text().splitlines()
        self.assertTrue(any(line.startswith("● admin") for line in lines), lines)
        self.assertEqual(sum(line.startswith("● admin") for line in lines), 1)
        self.assertFalse(any("· back on the new kernel" in line for line in lines))

    def test_a_reply_to_admin_reaches_admin_and_carries_its_mark(self):

        self.prefill([("user", "@admin all good there?"), ("admin", "yes, the restart went fine")])
        screen = self.open(0, rows=20, cols=70)
        self.assertTrue(screen.until(lambda: "restart went fine" in screen.term.text()))
        lines = screen.term.text().splitlines()
        row = next(n for n, line in enumerate(lines) if line.startswith("● admin"))
        self.click(screen, row, len(lines[row]) - 2)
        self.assertTrue(screen.until(lambda: "❯ /reply #2" in screen.term.text()))
        self.assertFalse(any("@admin" in line for line in screen.term.text().splitlines()[-4:]))
        screen.type("thanks!\r")
        self.assertTrue(screen.until(lambda: any(m["text"] == "↪ #2 thanks!" for m in screen.messages())))
        sent = next(m for m in screen.messages() if m["text"] == "↪ #2 thanks!")
        self.assertEqual(sent.get("reply_to"), 2)
        admin_ack(self.data, sent["id"])
        self.assertTrue(screen.until(lambda: "✓" in (TranscriptTests.row_of(screen, sent["id"]) or "")))

    @staticmethod
    def row_of(screen, message_id):
        return next((line for line in screen.term.text().splitlines() if re.search(rf"#{message_id} \d\d:\d\d$", line)), None)

    def test_tasks_moves_the_keyboard_into_the_rail(self):

        self.prefill([("user", "@claude the zebra request"), ("claude", "claim", "task:1"),
                      ("user", "@codex the yak request"), ("codex", "claim", "task:3")]
                     + [("user", f"filler {n}") for n in range(30)])
        screen = self.open(0, rows=30, cols=100)
        self.assertTrue(screen.until(lambda: "filler 29" in screen.term.text() and "yak request" in screen.term.text()))
        screen.type("/tasks\r")
        self.assertTrue(screen.until(lambda: "Enter opens it" in screen.term.text()))
        screen.type("\x1b[B")
        screen.type("\r")
        self.assertTrue(screen.until(lambda: any("❯ @claude the zebra request" in line
                                                 for line in screen.term.text().splitlines())))
        screen.type("\x1b")
        self.assertTrue(screen.until(lambda: "Enter opens it" not in screen.term.text()))
        screen.type("hello")
        self.assertTrue(screen.until(lambda: "❯ hello" in screen.term.text()))

    def test_an_open_tasks_list_keeps_its_row_through_a_resize(self):

        self.prefill([("user", "@claude the zebra request"), ("claude", "claim", "task:1"),
                      ("user", "@codex the yak request"), ("codex", "claim", "task:3")])
        screen = self.open(0, rows=30, cols=50)
        self.assertTrue(screen.until(lambda: "yak request" in screen.term.text()))
        screen.type("/tasks\r")
        self.assertTrue(screen.until(lambda: "Working · 2" in screen.term.text()))
        screen.type("\x1b[B")
        screen.pump(0.3)
        screen.resize(30, 108)
        screen.pump(0.5)
        screen.resize(30, 50)
        screen.pump(0.5)
        self.assertIn("Working · 2", screen.term.text())
        screen.type("\r")
        self.assertTrue(screen.until(lambda: "── #" in screen.term.text() or "Asked" in screen.term.text()))
        self.assertIn("the yak request", screen.term.text())

    def test_the_todo_list_counts_items_left_and_opening_one_lists_them(self):


        self.prefill([("user", "@claude the caps"), ("user", "@claude more caps"), ("user", "@claude later")])
        screen = self.open(0, rows=24, cols=60)
        screen.pump(1)
        title = "Remove or raise every artificial limit that blocks making art for everyone"
        added = screen.chat("todo", "add", "--as", "claude", "--owner", "claude", "--source", "1", "--project", "AGI",
                            "--name", title[:24], "--title", title, "--next-action", "go", "--next-actor", "claude",
                            *[arg for text in ("12 effects per object", "24 Record frames", "1,000 artboards",
                                               "PDF 256 pages", "256 Paint strokes")
                              for arg in ("--item", text)])
        other = screen.chat("todo", "add", "--as", "claude", "--owner", "claude", "--source", "1", "--project", "AGI",
                            "--name", "Receiving", "--title", "Receives a moved item", "--next-action", "go",
                            "--next-actor", "claude")
        item = lambda number: f"T{added['id']}.{number}"
        screen.chat("todo", "item", "done", "--as", "claude", item(1), "--result", "7a84c6e1")
        screen.chat("todo", "item", "done", "--as", "claude", item(2), "--result", "#15896")
        screen.chat("todo", "item", "move", "--as", "claude", item(4), "--to", str(other["id"]))
        screen.chat("todo", "item", "supersede", "--as", "claude", item(5), "--by", "3")
        screen.type("/todo\r")
        self.assertTrue(screen.until(lambda: "1/5 left" in screen.term.text()), screen.term.text())
        listing = screen.term.text()
        self.assertIn("1/5 left", listing)
        self.assertNotIn("Receiving", next(line for line in listing.splitlines() if "left" in line))
        row = next(line for line in listing.splitlines() if "left" in line)
        self.assertTrue(row.rstrip(" ║").endswith("1/5 left"), row)
        screen.type("\r")
        self.assertTrue(screen.until(lambda: "Items · 1/5 left" in screen.term.text()), screen.term.text())
        opened = screen.term.text()
        for line in ("✓ 12 effects per object", "✓ 24 Record frames", "☐ 1,000 artboards", "→ PDF 256 pages",
                     "⤳ 256 Paint strokes"):
            self.assertIn(line, opened)
        self.assertLess(opened.index("12 effects"), opened.index("1,000 artboards"))
        self.assertIn("7a84c6e1", opened)
        self.assertIn(f"moved to T{other['id']}", opened)
        self.assertIn("superseded #3", opened)
        screen.type("\x1b")
        self.assertTrue(screen.until(lambda: "Items ·" not in screen.term.text() and "1/5 left" in screen.term.text()))
        screen.resize(24, 40)
        screen.pump(0.5)
        narrow = screen.term.text()
        self.assertIn("1/5 left", narrow)
        self.assertIn("…", next(line for line in narrow.splitlines() if "left" in line))

    def test_a_question_survives_a_resize_a_stray_release_and_a_paste(self):

        screen = self.open(0, rows=20, cols=70)
        screen.pump(1)
        added = lambda: any("To-do added" in m["text"] for m in screen.messages())
        screen.type("/todo add buy milk\r")
        self.assertTrue(screen.until(lambda: "Add it" in screen.term.text()))
        screen.resize(20, 100)
        screen.pump(0.5)
        self.assertIn("Add it", screen.term.text())
        lines = screen.term.text().splitlines()
        y = next(at for at, line in enumerate(lines) if "Add it" in line)
        x = lines[y].index("Add it")
        screen.type("\x1b[<0;5;2M")
        screen.type(f"\x1b[<0;{x + 1};{y + 1}m")
        screen.pump(0.4)
        self.assertNotIn("Add it", screen.term.text())
        self.assertFalse(added())
        screen.type("/todo add buy milk\r")
        self.assertTrue(screen.until(lambda: "Add it" in screen.term.text()))
        screen.type("\x1b[200~pasted words\x1b[201~")
        screen.pump(0.4)
        self.assertFalse(added())
        screen.type("\x15")
        screen.type("\x1b")
        screen.pump(0.4)
        self.assertFalse(added())

    def test_a_long_question_is_read_to_its_end_before_enter_does_it(self):

        screen = self.open(0, rows=8, cols=30)
        screen.pump(1)
        added = lambda: any("To-do added" in m["text"] for m in screen.messages())
        screen.type("/todo add first marker for a long title that needs several lines to read\r")
        self.assertTrue(screen.until(lambda: "Add it" in screen.term.text()))
        screen.type("\r")
        screen.pump(0.5)
        self.assertFalse(added())
        self.assertIn("read it all first", screen.term.text())
        seen, frames = False, []
        for _ in range(12):
            screen.type("\x1b[B")
            screen.pump(0.2)
            frames.append(screen.term.text())
            seen = seen or "for you?" in frames[-1]
        self.assertGreater(len(set(frames)), 1, "↓ must move the question")
        self.assertTrue(seen, frames[-1])
        self.assertFalse(added())
        screen.type("\r")
        self.assertTrue(screen.until(added))

    def test_enter_on_a_decision_goes_to_it_and_esc_from_a_task_returns_to_its_row(self):

        self.prefill([("user", "@claude the zebra request"), ("claude", "claim", "task:1"),
                      ("user", "@codex the yak request"), ("codex", "claim", "task:3")])
        screen = self.open(0, rows=30, cols=60)
        self.assertTrue(screen.until(lambda: "yak request" in screen.term.text()))
        screen.chat("decision", "ask", "--as", "claude", "--project", "AGI", "--choice", "1a", "--choice", "1b",
                    "Which zebra? 1a stripes, 1b spots")
        screen.pump(1)
        screen.type("/decisions\r")
        self.assertTrue(screen.until(lambda: "Decisions" in screen.term.text()))
        screen.type("\r")
        self.assertTrue(screen.until(lambda: "Tab goes back" in screen.term.text()))
        screen.type("\x1b")
        screen.type("/decisions\r")
        self.assertTrue(screen.until(lambda: "Decisions" in screen.term.text()))
        lines = screen.term.text().splitlines()
        y = next(at for at, line in enumerate(lines) if "AGI ·" in line and "║" in line)
        screen.type(f"\x1b[<0;10;{y + 1}M\x1b[<0;10;{y + 1}m")
        self.assertTrue(screen.until(lambda: "Tab goes back" in screen.term.text()))
        screen.type("\x1b")
        screen.type("/tasks\r")
        self.assertTrue(screen.until(lambda: "Working · 2" in screen.term.text()))
        screen.type("\x1b[B")
        screen.type("\r")
        self.assertTrue(screen.until(lambda: "Asked" in screen.term.text()))
        screen.type("\x1b")
        self.assertTrue(screen.until(lambda: "Working · 2" in screen.term.text()))
        screen.type("\r")
        self.assertTrue(screen.until(lambda: "Asked" in screen.term.text()))
        self.assertIn("the yak request", screen.term.text())

    def test_sending_keeps_your_place(self):

        self.prefill([("claude", "an older zebra thought")] + [("user", f"filler {n}") for n in range(25)])
        screen = self.open(0, rows=20, cols=70)
        self.assertTrue(screen.until(lambda: "filler 24" in screen.term.text()))
        for _ in range(10):
            if screen.until(lambda: "zebra" in screen.term.text(), 0.5):
                break
            screen.type("\x1b[5~")
        self.assertIn("zebra", screen.term.text())
        screen.type("my answer\r")
        self.assertTrue(screen.until(lambda: any(m["text"] == "my answer" for m in screen.messages())))

        self.assertTrue(screen.until(lambda: "❯ my answer" not in screen.term.text()))
        self.assertIn("zebra", screen.term.text())


class LinkTests(ScreenCase):
    ""

    def test_a_link_shows_its_words_and_a_click_opens_it(self):
        import os, stat, tempfile
        root = tempfile.mkdtemp(dir=os.path.dirname(self.data))
        report, opened = os.path.join(root, "audit.md"), os.path.join(root, "opened")
        with open(report, "w") as file:
            file.write("# audit\n")
        opener = os.path.join(root, "opener")
        with open(opener, "w") as file:
            file.write(f"#!/bin/sh\necho \"$1\" >> {opened}\n")
        os.chmod(opener, stat.S_IRWXU)
        screen = self.open(0, rows=20, cols=60, AGI_OPEN=opener, AGI_LINK_ROOT=root)
        screen.chat("say", "--from", "codex", f"See the [Audit and measurements]({report}) and [a script]({opener}).")
        self.assertTrue(screen.until(lambda: "Audit and measurements ↗" in screen.term.text()))
        self.assertNotIn(report, screen.term.text())
        lines = screen.term.text().splitlines()
        row = next(n for n, line in enumerate(lines) if "measurements" in line)
        self.click(screen, row, lines[row].index("measurements") + 2)
        self.assertTrue(screen.until(lambda: os.path.exists(opened)))
        with open(opened) as file:
            self.assertEqual(file.read().split(), [report])
        second = os.path.join(root, "second.md")
        with open(second, "w") as file:
            file.write("# second\n")
        screen.chat("say", "--from", "codex", f"`[Audit]({report})` then [Audit]({report}) then [Audit]({second})")

        self.assertTrue(screen.until(lambda: len(re.findall(r"Audit\s+↗", screen.term.text())) == 2))
        lines = screen.term.text().splitlines()
        row = [n for n, line in enumerate(lines) if re.search(r"(?<!\[)\bAudit\b(?!\])", line)][-1]
        self.click(screen, row, lines[row].rindex("Audit") + 1)
        self.assertTrue(screen.until(lambda: Path(opened).read_text().split() == [report, second]))
        screen.chat("say", "--from", "codex", "the [page](https://example.com/a/very/long/path/4) itself")
        self.assertTrue(screen.until(lambda: "page ↗" in screen.term.text()))
        lines = screen.term.text().splitlines()
        row = next(n for n, line in enumerate(lines) if "page ↗" in line)
        self.click(screen, row, lines[row].index("page ↗") + 1)
        self.assertTrue(screen.until(lambda: "Opening example.com" in screen.term.text()))
        lines = screen.term.text().splitlines()
        row = next(n for n, line in enumerate(lines) if "script ↗" in line)
        self.click(screen, row, lines[row].index("script ↗") + 1)
        self.assertTrue(screen.until(lambda: "Not opened" in screen.term.text()))
        with open(opened) as file:
            self.assertEqual(file.read().split(), [report, second, "https://example.com/a/very/long/path/4"])

    click = TranscriptTests.click


class LinkOpenerTests(unittest.TestCase):
    ""

    def test_a_web_page_under_wsl_opens_in_windows_and_the_rest_with_xdg_open(self):
        from unittest import mock
        from agi.ui import composer
        page, report = "https://example.com/a", "/home/example/report.md"
        with mock.patch.dict(os.environ, {"WSL_DISTRO_NAME": "Debian"}, clear=False):
            os.environ.pop("AGI_OPEN", None)
            with mock.patch("shutil.which", return_value="/usr/bin/wslview"):
                self.assertEqual(composer.link_command(page), ["explorer.exe", page], "never through wslview's shells")
            fancy = "https://example.com/a?b=1&c=two%20words#part"
            self.assertEqual(composer.link_command(fancy), ["explorer.exe", fancy], "a query and fragment as one argument")
            self.assertEqual(composer.link_command(report), ["xdg-open", report], "a file isn't Windows'")
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(composer, "on_wsl", return_value=False):
            os.environ.pop("AGI_OPEN", None)
            self.assertEqual(composer.link_command(page), ["xdg-open", page])

    def test_two_background_results_before_one_ui_turn_are_both_taken(self):

        import threading
        from agi.ui import composer
        box = composer.Composer.__new__(composer.Composer)
        box.background = None
        got, done = [], threading.Event()
        count = [0]

        def finished(name):
            def then(result):
                got.append((name, result))
            return then

        def work(value):
            def run():
                count[0] += 1
                return value
            return run

        composer.Composer.in_background(box, work("opened"), finished("link"))
        composer.Composer.in_background(box, work("saved"), finished("backup"))
        for _ in range(200):
            if box.background and len(box.background) == 2:
                break
            time.sleep(0.01)
        self.assertTrue(composer.Composer.take_background(box))
        self.assertEqual(sorted(got), [("backup", "saved"), ("link", "opened")])
        self.assertFalse(composer.Composer.take_background(box), "nothing twice")

    def test_an_opener_that_fails_at_once_says_not_opened(self):
        import tempfile, stat
        from unittest import mock
        from agi.ui import composer
        root = tempfile.mkdtemp()
        failing = os.path.join(root, "opener")
        with open(failing, "w") as file:
            file.write("#!/bin/sh\nexit 3\n")
        os.chmod(failing, stat.S_IRWXU)
        said, later = [], []
        fake = mock.Mock(note=lambda words, *rest, **more: said.append(words),
                         in_background=lambda work, then: later.append((work, then)))
        with mock.patch.dict(os.environ, {"AGI_OPEN": failing}), \
             mock.patch("agi.ui.render.safe_target", return_value=("https://example.com/", None)):
            started = time.monotonic()
            composer.Composer.open_link(fake, "https://example.com/")
            self.assertLess(time.monotonic() - started, 0.3, "the click doesn't wait for the opener")
        self.assertEqual(said, ["Opening example.com"])
        work, then = later[0]
        then(work())
        self.assertEqual(said, ["Opening example.com", "Not opened: opener couldn't open it"])


class TodoColourTests(unittest.TestCase):
    ""

    GREEN, AMBER, DIM, BASE, REVERSE = 100, 200, 300, 0, 1 << 30
    WIDE = "中文示例 😀"

    class Win:
        def __init__(self):
            self.calls = []

        def getmaxyx(self):
            return 30, 80

        def addstr(self, y, x, text, attr=0):
            self.calls.append((y, x, text, attr))

    def setUp(self):
        import curses
        from unittest import mock
        from agi import store
        for name, value in (("A_REVERSE", self.REVERSE), ("A_DIM", self.DIM)):
            patcher = mock.patch.object(curses, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(store, "item_history", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def item(number, state, text=None, **more):
        return dict(id=f"T1.{number}", text=text or f"Point {number}", link=1, state=state, **more)

    def screen(self, todos, width=80):
        from datetime import datetime
        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": self.DIM, "menu_on": self.REVERSE, "rule": 6,
                       "key": 7, "panel": 0, "ok": self.GREEN, "warn": self.AMBER}
        screen.win, screen.left, screen.pick, screen.notes_first, screen.notes = self.Win(), 0, None, 0, []
        screen.todo_scroll, screen.todo_said, screen.todo_filter = 0, None, None
        screen.messages, screen.confirming, screen.panel_state, screen.writer = [], None, None, None
        screen.by_id, screen.todo_lines, screen.board_kind = {}, {}, "todo"
        screen.request_status = lambda: None
        made = datetime.now().astimezone().isoformat()
        screen.todo_list = screen.todo_all = [
            dict({"id": number, "source_id": 5, "project": "AGI", "title": name, "name": name, "owner": "codex",
                  "next_action": "go", "next_actor": "codex", "due_at": None, "reference": None, "result": None,
                  "created_at": made, "updated_at": made, "revision": 1, "items": items}, **more)
            for number, name, items, more in todos]
        return screen

    def draw(self, screen, want=14, body=24, width=80):
        ""
        from agi.ui import panel_style
        screen.win.calls.clear()
        screen.panel = panel_style.shape(screen.todo_view(width, want), todo=True, command="/todo")
        screen.panel_lead = 1
        screen._draw_box(body, width)
        return screen.win.calls

    @staticmethod
    def cells(calls):
        ""
        from agi.ui.text import cell_width
        shown = {}
        for y, x, text, attr in calls:
            for ch in text:
                shown[(y, x)] = (ch, attr)
                if cell_width(ch) == 2:
                    shown[(y, x + 1)] = ("", attr)
                x += cell_width(ch)
        return shown

    def where(self, calls, needle):
        ""
        from agi.ui.text import cell_width
        shown = self.cells(calls)
        for y in sorted({y for y, _ in shown}, reverse=True):
            line = "".join(ch for (yy, _), (ch, _) in sorted(shown.items()) if yy == y)
            at = line.find(needle)
            if at >= 0:
                cell = sum(cell_width(ch) for ch in line[:at])
                return y, cell, cell + sum(cell_width(ch) for ch in needle)
        self.fail(f"{needle!r} was not drawn")

    def attrs(self, calls, needle):
        y, start, end = self.where(calls, needle)
        shown = self.cells(calls)
        return [shown[(y, cell)][1] for cell in range(start, end)]

    def test_the_count_is_amber_while_items_are_left_dim_at_none_and_absent_without_items(self):
        some = [self.item(1, "done", result="7a84c6e1"), self.item(2, "open"), self.item(3, "moved", moved_to="T9.1")]
        none = [self.item(1, "done", result="x"), self.item(2, "superseded", superseded_by=7, superseded_to=None)]
        screen = self.screen([(1, "Some left", some, {}), (2, "None left", none, {}), (3, "No items", [], {})])
        screen.todo_open = None
        screen.todo_focus = 1
        calls = self.draw(screen)
        self.assertEqual(self.attrs(calls, "1/3 left"), [self.AMBER | self.REVERSE] * 8)
        self.assertEqual(self.attrs(calls, "0/2 left"), [self.DIM] * 8)
        self.assertFalse([1 for _, _, text, _ in calls if "No items" in text and "left" in text])
        y, start, end = self.where(calls, "1/3 left")
        self.assertEqual((end - start, self.cells(calls)[(y, start - 1)][0]), (8, " "))

    def test_ticks_are_green_and_references_dim_on_the_exact_cells_with_wide_characters(self):

        items = [self.item(1, "done", f"{self.WIDE} first", result="#123 👍"),
                 self.item(2, "done", "plain", result="7a84c6e1"),
                 self.item(3, "moved", f"{self.WIDE} moved", moved_to="T9.1"),
                 self.item(4, "open", self.WIDE),
                 self.item(5, "superseded", "最后", superseded_by=7, superseded_to=None)]
        screen = self.screen([(1, "Wide", items, {})])
        screen.todo_open = screen.todo_focus = 1
        calls = self.draw(screen)
        self.assertEqual(self.attrs(calls, "#123 👍"), [self.DIM] * 7)
        self.assertEqual(self.attrs(calls, "7a84c6e1"), [self.DIM] * 8)
        self.assertEqual(self.attrs(calls, "moved to T9"), [self.DIM] * 11)
        self.assertEqual(self.attrs(calls, "superseded #7"), [self.DIM] * 13)
        for text in (f"{self.WIDE} first", "plain", f"{self.WIDE} moved", "最后"):
            self.assertEqual(set(self.attrs(calls, text)), {self.BASE}, text)
        ticks = [self.cells(calls)[(y, start)] for y, start, _ in (self.where(calls, "✓ " + t) for t in ("中", "plain"))]
        self.assertEqual([attr for _, attr in ticks], [self.GREEN, self.GREEN])
        self.assertEqual({self.attrs(calls, "☐")[0], self.attrs(calls, "→")[0]}, {self.BASE})

    def test_a_long_result_is_dim_over_its_cells_in_the_box_and_in_the_short_compact_box(self):

        long = "On private main da5db76a after the full Mini gate passed 1,969 tests 中文结果 😀 and 8 were ignored"
        items = [self.item(1, "done", "Point", result=long), self.item(2, "open")]
        for body, want in ((24, 14), (6, 5)):
            screen = self.screen([(1, "Long", items, {})])
            screen.todo_open = screen.todo_focus = 1
            seen = []
            for scroll in range(0, 12):
                screen.todo_scroll = scroll
                calls = self.draw(screen, want=want, body=body, width=40)
                seen += [text for text in ("On private main", "中文结果", "ignored")
                         if any(text in t for _, _, t, _ in calls)]
                for text in ("On private main", "中文结果", "ignored"):
                    if any(text in t for _, _, t, _ in calls):
                        self.assertEqual(set(self.attrs(calls, text)), {self.DIM}, (body, scroll, text))
            self.assertEqual({"On private main", "中文结果", "ignored"}, set(seen), body)

    def test_clicking_a_rows_name_or_count_opens_that_to_do_also_after_scrolling_and_a_filter(self):

        names = ["Alpha", "Bravo", "Charlie", "Delta zeta", "Echo zeta", "Foxtrot zeta"]
        screen = self.screen([(number, name, [self.item(1, "open")], {}) for number, name in enumerate(names, 1)])

        def click(name, on_count, **view):
            screen.todo_open = None
            calls = self.draw(screen, **view)
            y, start, _ = self.where(calls, name)
            x = self.where(calls, "1/1 left")[1] + 2 if on_count else start + 1
            self.assertEqual(self.where(calls, name)[0], y)
            self.assertTrue(screen.clicked(y, x))
            return screen.todo_open

        screen.todo_focus = 1
        self.assertEqual(click("Bravo", False), 2)
        self.assertEqual(click("Charlie", True), 3)

        screen.todo_focus = 6
        calls = self.draw(screen, want=5)
        self.assertFalse([1 for _, _, text, _ in calls if "Alpha" in text])
        self.assertEqual(click("Foxtrot zeta", False, want=5), 6)
        self.assertEqual(click("Echo zeta", True, want=5), 5)

        screen.todo_filter, screen.todo_focus = "zeta", 4
        self.assertEqual(click("Delta zeta", False), 4)
        self.assertEqual(click("Echo zeta", True), 5)
        self.assertEqual(click("Foxtrot zeta", False), 6)

        calls = self.draw(screen)
        y, start, _ = self.where(calls, "Items · 1/1 left")
        screen.todo_open, screen.todo_focus = 6, 6
        calls = self.draw(screen)
        self.assertTrue(screen.clicked(self.where(calls, "Items · 1/1 left")[0], 4))
        self.assertEqual(screen.todo_open, 6)


class ActivityTests(unittest.TestCase):
    def test_the_task_in_hand_is_the_newest_with_older_ones_counted(self):
        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.attr = {"claude": 1, "codex": 2, "dim": 3}
        screen.presence = {"claude": {"state": "working", "since": time.time(), "reachable": True},
                           "codex": {"state": "idle", "reachable": True}}
        screen.claims = {"task:715": "claude", "task:1139": "claude", "task:1059": "claude", "task:1090": "codex",
                         "docs/backlog.md": "claude"}
        claude, codex = (text for text, _ in screen.activity(80))
        self.assertTrue(claude.startswith("✻ claude working · #1139 +2"), claude)
        self.assertEqual(codex, "○ codex waiting · #1090")

    def test_each_status_word_says_what_is_true(self):

        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.attr = {"claude": 1, "codex": 2, "dim": 3}
        screen.claims = {"task:7": "codex"}
        screen.presence = {"claude": {"state": "idle", "reachable": True},
                           "codex": {"state": "unknown", "reachable": False}}
        claude, codex = (text for text, _ in screen.activity(80))
        self.assertEqual(claude, "○ claude idle")
        self.assertEqual(codex, "○ codex away · #7")


class RailTests(unittest.TestCase):
    ""

    class Win:
        def __init__(self):
            self.cells = {}

        def getmaxyx(self):
            return 40, 100

        def addstr(self, y, x, text, attr=0):
            self.cells[y] = self.cells.get(y, "").ljust(x)[:x] + text

    def rail(self, tasks, height, todos=None):
        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.attr = {"claude": 1, "codex": 2, "dim": 3, "rule": 4, "user": 5}
        screen.presence, screen.claims, screen.acks, screen.gate_snapshot = {}, {}, {}, None
        screen.task_list, screen.todo_list = tasks, todos
        screen.win = self.Win()
        screen.draw_rail(height)
        rows = [screen.win.cells.get(y, "")[:render.RAIL_WIDTH].rstrip() for y in range(height)]
        heading = lambda row: row.split()[0].lower() if row.split() and row.split()[0] in ("AGENTS", "TASKS", "TO-DO", "GATES") \
            else row
        return [heading(row) for row in rows]

    @staticmethod
    def task(number, state="claimed", owner="claude", text="@claude @codex: fix the export dialog"):
        return {"id": number, "state": state, "owner": owner, "text": text, "event_ts": "2026-11-20T12:00:00+01:00"}

    def test_newest_first_without_the_names_in_front(self):
        rows = self.rail([self.task(9, owner="codex"), self.task(5), self.task(3, "done")], 20)
        start = rows.index("tasks") + 1
        self.assertEqual([row.split(" ")[0] for row in rows[start:start + 6:2]], ["#9", "#5", "#3"])
        self.assertEqual(rows[start + 1], "  fix the export dialog")

    def test_a_full_rail_says_how_many_more(self):
        rows = self.rail([self.task(n) for n in range(20, 10, -1)], 12)
        self.assertIn("#20 claude", rows[rows.index("tasks") + 1])
        self.assertTrue(any(row.startswith("+") and row.endswith(" more") for row in rows), rows)

    def test_todo_shows_what_you_can_do_now_then_the_rest(self):

        todo = lambda actor: {"next_actor": actor}
        rows = self.rail([self.task(5)], 20, [todo("user"), todo("claude"), todo(None)])
        self.assertEqual(rows[rows.index("needs you 1") + 1], "ready 1 · waiting 1")
        self.assertEqual(rows[rows.index("needs you 1") - 1], "to-do")
        rows = self.rail([self.task(5)], 20, [todo("codex")])
        self.assertFalse(any(row.startswith("needs you") for row in rows), rows)
        self.assertIn("ready 1", rows)
        self.assertFalse(any(row.startswith(("ready", "to-do")) for row in self.rail([self.task(5)], 20, [])))

    def test_a_task_shows_its_helpers(self):

        task = self.task(9, owner="claude")
        task["helpers"] = ["codex"]
        rows = self.rail([task], 20)
        self.assertTrue(rows[rows.index("tasks") + 1].startswith("#9 claude +codex "), rows)

    def test_nothing_in_hand_says_so(self):
        self.assertIn("none in hand", self.rail([], 12))

    def test_a_clicked_task_opens_all_its_words_and_jumps_to_it(self):

        from agi import ui
        long = "@claude fix the export dialog so it remembers the folder, the format and the size across restarts"
        screen = ui.Screen.__new__(ui.Screen)
        screen.attr = {"claude": 1, "codex": 2, "dim": 3, "rule": 4, "menu_on": 5}
        screen.presence, screen.claims, screen.acks, screen.gate_snapshot = {}, {}, {}, None
        screen.task_list, screen.win, screen.rail_shown = [self.task(9, text=long), self.task(5)], self.Win(), True
        screen.todo_list = None
        jumped = []
        screen.go_to = jumped.append
        screen.draw_rail(30)
        row = next(y for y, text in screen.win.cells.items() if text.startswith("#9 "))
        self.assertTrue(screen.clicked(row + 1, 4))
        self.assertEqual(jumped, [9])
        screen.win = self.Win()
        screen.draw_rail(30)
        rail = [screen.win.cells.get(y, "")[:render.RAIL_WIDTH].strip() for y in range(30)]
        start = rail.index(next(text for text in rail if text.startswith("#9 "))) + 1
        words = " ".join(rail[start:rail.index(next(text for text in rail if text.startswith("#5 ")))])
        self.assertEqual(" ".join(words.split()), long.removeprefix("@claude "))
        screen.highlight, screen.help, screen.view, screen.scroll, screen.draft, screen.images = None, False, None, 0, "", []
        screen.menu, screen.esc_at = lambda: [], 0
        screen.escape()
        self.assertIsNone(screen.rail_open)


class FormattingTests(unittest.TestCase):
    ""

    def spans(self, text):
        import curses
        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.highlight = None
        screen.attr = {"code": 1 << 20, "dim": 1 << 21, "me": 1 << 22, "claude_mention": 1 << 23, "codex_mention": 1 << 24}
        self.curses = curses
        return [(t, a) for t, a in screen._spans(text) if t != "\n"]

    def test_inline_styles(self):
        c = self.spans("a *it* _also_ ~~gone~~ snake_case_name 2*3*4 [docs](https://x.org/a) https://y.org")
        styled = {t: a for t, a in c}
        self.assertTrue(styled["it"] & render.ITALIC and styled["also"] & render.ITALIC)
        self.assertTrue(styled["gone"] & self.curses.A_DIM)
        self.assertTrue(styled["docs"] & self.curses.A_UNDERLINE)
        self.assertIn(" ↗ x.org", styled)
        self.assertTrue(styled["https://y.org"] & self.curses.A_UNDERLINE)
        plain = "".join(t for t, _ in c)
        self.assertIn("snake_case_name 2*3*4", plain)

    def test_a_skills_line_is_grey_and_other_lines_are_not(self):

        spans = dict(self.spans("Done, merged.\nSkills: test-runs, release-readiness"))
        self.assertEqual(spans["Done, merged."], 0)
        self.assertEqual(spans["Skills: test-runs, release-readiness"], 1 << 21)
        self.assertEqual(dict(self.spans("Skills are fun"))["Skills are fun"], 0)

        self.assertEqual(dict(self.spans("Done.\nskills: test-runs"))["skills: test-runs"], 1 << 21)

    def test_wrapped_rows_keep_list_and_quote_hangs_and_leave_code_plain(self):

        self.spans("")
        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.highlight = None
        screen.attr = {"code": 0, "dim": 0, "me": 0}
        hangs = []
        spans = screen._spans("- one two three four\n  - five six seven\n12. eight nine ten\n> ab cd ef gh ij\n"
                              "```\nalpha beta gamma\n```", hangs=hangs)
        rows = [row.rstrip() for row in flat(text.wrap([("  ", 0)], "  ", spans, 16, hangs=hangs))]
        self.assertEqual(rows, ["  • one two", "    three four", "    • five six", "      seven",
                                "  12. eight nine", "      ten", "  ▎ ab cd ef gh", "  ▎ ij", "", "  alpha beta",
                                "  gamma", ""])

    def test_a_hang_never_pushes_a_row_past_its_width(self):

        import random
        rng = random.Random(7)
        atoms = ["a", "bb", "dddd", "日本", "👍🏽", " ", "\n", "x" * 30]
        for _ in range(3000):
            width = rng.randint(4, 40)
            spans = [("".join(rng.choice(atoms) for _ in range(rng.randint(1, 12))), 0)]
            hangs = [[(" " * rng.randint(0, 30), 0)] if rng.random() < .7 else [("│ ", 0)] for _ in range(20)]
            for row in flat(text.wrap([("  ", 0)], "  ", spans, width, hangs=hangs)):
                self.assertLessEqual(text.text_width(row), max(width, 4), (width, spans))

    def test_line_styles(self):
        c = self.spans("> quoted words\n3. third\n- [ ] todo\n- [x] done\n---\n# Title")
        texts = [t for t, _ in c]
        self.assertEqual(texts[:2], ["▎ ", "quoted words"])
        self.assertTrue(c[1][1] & render.ITALIC)
        for marker in ("3. ", "☐ ", "☑ ", "─" * 12):
            self.assertIn(marker, texts)
        self.assertTrue(dict(c)["Title"] & self.curses.A_UNDERLINE)

    def test_long_unmatched_runs_stay_fast(self):
        for text_ in ("[" * 16000, "*a" * 8000, " _a" * 6000, "~~a" * 6000):
            started = time.monotonic()
            self.spans(text_)
            self.assertLess(time.monotonic() - started, 0.5, text_[:4])

    def test_agent_mentions_have_their_own_colours(self):
        c = dict(self.spans("ping @claude and @codex, cc @user"))
        self.assertEqual((c["@claude"], c["@codex"], c["@user"]), (1 << 23, 1 << 24, 1 << 22))


class ReadMarkLayoutTests(ScreenCase):
    ""

    def thread(self, cols, long_text):
        screen = self.open(0, rows=40, cols=cols)
        screen.chat("say", "--from", "user", "@claude @codex @admin " + long_text)
        screen.chat("say", "--from", "codex", "@claude and @codex done")
        woke(self.data, "claude", 2, first=1)
        woke(self.data, "codex", 1)
        screen.chat("ack", "--as", "claude", "2")
        admin_ack(self.data, 1)
        self.assertTrue(screen.until(lambda: "✓ #2" in screen.term.text()))
        self.assertTrue(screen.until(lambda: "✓ ○ ✓ #1" in screen.term.text()))
        return screen

    def test_marks_fit_forty_and_thirty_columns(self):
        for cols in (40, 30):
            with self.subTest(cols=cols):
                self.tearDown()
                self.setUp()
                screen = self.thread(cols, "a very long request with café and 日本語 words that wrap " * 3)
                lines = screen.term.text().splitlines()
                first = next(line for line in lines if line.startswith("❯ @claude"))
                self.assertTrue(first.endswith("✓ ○ ✓ #1 " + first[-5:]), first)
                self.assertLessEqual(text.text_width(first), cols)
                shared = next(line for line in lines if "✓ #2" in line)
                self.assertTrue(shared.startswith("● codex"), shared)
                self.assertTrue(all(text.text_width(line) <= cols for line in lines))


if __name__ == "__main__":
    unittest.main()
