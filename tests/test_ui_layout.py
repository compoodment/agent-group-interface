""

import json
import os
from pathlib import Path
import stat
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentchat.ui import composer, desktop, render, text
from tests.test_ui import ScreenCase, seed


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
        old = {key: os.environ.get(key) for key in ("AGENTCHAT_NOTIFY_CMD", "AGENTCHAT_NOTIFY")}
        os.environ["AGENTCHAT_NOTIFY_CMD"] = tool
        os.environ.pop("AGENTCHAT_NOTIFY", None)
        try:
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
    def test_scrolled_hint_with_new_arrivals_is_cut_not_dropped(self):
        screen = self.open(60, cols=30)
        screen.type("\x1b[5~")
        self.assertTrue(screen.until(lambda: "▼" in screen.term.text()))
        screen.chat("say", "--from", "codex", "arrived")
        self.assertTrue(screen.until(lambda: "new" in screen.term.text() and "▼ 1" in screen.term.text()))
        self.assertIn("Esc", next(line for line in screen.term.text().splitlines() if "▼ 1" in line))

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
        screen.chat("status", "--as", "codex", "listening")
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


if __name__ == "__main__":
    unittest.main()
