"""Chat screen tests: run the real bin/agi in a pseudo-terminal and read back what it drew.

Owner: Claude. Stdlib only. Every test uses its own throwaway data folder, never the live chat.
Run: python3 -I tests/test_ui.py
"""

import codecs
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import signal
import statistics
import struct
import subprocess
import sys
import collections
import tempfile
import termios
import time
import unicodedata
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))   # once, for every test: run under -I and split into shards, a test that imported agi
                                # only worked after another had put this here (ChipTests, #5054)
LAUNCHER = str(ROOT / "bin" / "agi")
SCRATCH = os.environ.get("AGI_SCRATCH") or tempfile.gettempdir()



sys.path.insert(0, str(Path(__file__).resolve().parent))   # the scratch chat helper, beside these tests
from scratch_chat import native_room, setUpModule, tearDownModule  # noqa: E402,F401  (no test touches the live chat)

def _cells(ch):
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


class Terminal:
    """Just enough of xterm to turn ncurses output back into text."""

    def __init__(self, rows, cols):
        self.resize(rows, cols)
        self.cur, self.saved, self.buf, self.last = (0, 0), (0, 0), "", " "

    def resize(self, rows, cols):
        self.rows, self.cols = rows, cols
        self.grid = [[" "] * cols for _ in range(rows)]
        self.top, self.bottom = 0, rows - 1
        clamp = lambda pos: (min(pos[0], rows - 1), min(pos[1], cols - 1))
        self.cur, self.saved = clamp(getattr(self, "cur", (0, 0))), clamp(getattr(self, "saved", (0, 0)))

    def text(self):
        return "\n".join("".join(row).rstrip() for row in self.grid)

    def _put(self, ch):
        row, col = self.cur
        row, col = min(row, self.rows - 1), min(col, self.cols - 1)
        width = _cells(ch)
        if not width:
            return
        self.grid[row][col] = ch
        if width == 2 and col + 1 < self.cols:
            self.grid[row][col + 1] = ""
        self.last, self.cur = ch, (row, min(col + width, self.cols))

    def _scroll(self, up=True):
        if up:
            del self.grid[self.top]
            self.grid.insert(self.bottom, [" "] * self.cols)
        else:
            del self.grid[self.bottom]
            self.grid.insert(self.top, [" "] * self.cols)

    def feed(self, data):
        data = self.buf + data
        i = 0
        while i < len(data):
            ch = data[i]
            if ch == "\x1b":
                match = re.match(r"\x1b\[([?>=]?)([\d;]*)([@-~])", data[i:])
                if match:
                    if not match.group(1):
                        self._csi(match.group(2), match.group(3))
                    i += match.end()
                    continue
                match = re.match(r"\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b[()]\w|\x1b[=>78DEMc]", data[i:])
                if match:
                    code = match.group(0)
                    if code == "\x1b7":
                        self.saved = self.cur
                    elif code == "\x1b8":
                        self.cur = self.saved
                    elif code == "\x1bM":
                        if self.cur[0] == self.top:
                            self._scroll(False)
                        else:
                            self.cur = (self.cur[0] - 1, self.cur[1])
                    i += match.end()
                    continue
                if i + 1 >= len(data) or len(data) - i < 16:
                    break                   # an incomplete sequence: wait for more
                i += 2
                continue
            if ch == "\r":
                self.cur = (self.cur[0], 0)
            elif ch == "\n":
                if self.cur[0] == self.bottom:
                    self._scroll()
                else:
                    self.cur = (self.cur[0] + 1, self.cur[1])
            elif ch == "\b":
                self.cur = (self.cur[0], max(0, self.cur[1] - 1))
            elif ch not in "\x07\x0e\x0f":
                self._put(ch)
            i += 1
        self.buf = data[i:]

    def _csi(self, args, final):
        self._csi_raw(args, final)
        # A real terminal clamps cursor moves to the screen, e.g. output drawn just before a resize.
        self.cur = (max(0, min(self.cur[0], self.rows - 1)), max(0, min(self.cur[1], self.cols)))

    def _csi_raw(self, args, final):
        values = [int(x) if x else 0 for x in args.split(";")] if args else []
        n = values[0] if values and values[0] else 1
        row, col = self.cur
        blank = [" "] * self.cols
        if final in "Hf":
            self.cur = ((values[0] or 1) - 1 if values else 0, (values[1] or 1) - 1 if len(values) > 1 else 0)
        elif final == "A":
            self.cur = (max(0, row - n), col)
        elif final == "B":
            self.cur = (min(self.rows - 1, row + n), col)
        elif final == "C":
            self.cur = (row, min(self.cols - 1, col + n))
        elif final == "D":
            self.cur = (row, max(0, col - n))
        elif final == "G":
            self.cur = (row, n - 1)
        elif final == "d":
            self.cur = (n - 1, col)
        elif final == "J":
            mode = values[0] if values else 0
            if mode == 0:
                self.grid[row][col:] = blank[col:]
                lines = range(row + 1, self.rows)
            else:
                lines = range(0, row) if mode == 1 else range(self.rows)
            for y in lines:
                self.grid[y] = list(blank)
        elif final == "K":
            mode = values[0] if values else 0
            if mode == 0:
                self.grid[row][col:] = blank[col:]
            elif mode == 1:
                self.grid[row][:col + 1] = blank[:col + 1]
            else:
                self.grid[row] = list(blank)
        elif final == "X":
            self.grid[row][col:col + n] = blank[:min(n, self.cols - col)]
        elif final == "b":
            for _ in range(n):
                self._put(self.last)
        elif final == "r":
            # clamped to the screen, as a terminal does: a frame drawn for the size before a resize can name more rows
            self.top = min((values[0] or 1) - 1 if values else 0, self.rows - 1)
            self.bottom = min((values[1] or self.rows) - 1 if len(values) > 1 else self.rows - 1, self.rows - 1)
            self.cur = (0, 0)
        elif final in "LM":
            for _ in range(n):
                if final == "L":
                    del self.grid[self.bottom]
                    self.grid.insert(row, list(blank))
                else:
                    del self.grid[row]
                    self.grid.insert(self.bottom, list(blank))
        elif final in "ST":
            for _ in range(n):
                self._scroll(final == "S")


class ChatScreen:
    """bin/agi running in a pty with its own data folder."""

    def __init__(self, data, rows=24, cols=80, background=None, typed_first=b"", **env):
        self.data = data
        # never a real sound or a new-version line from a test: a test that checks one asks for it
        self.env = dict(os.environ, AGI_DATA=data, TERM="xterm-256color", **{"AGI_SOUND_CMD": "agi-test-no-sound", "AGI_RELEASE_NOTICE": "0", "AGI_SETUP_NOTICE": "0", "AGI_GATES": "0", **env})
        if background is None:              # the test pty can't answer the colour query: don't wait for it
            self.env.setdefault("AGI_THEME", "dark")
        else:
            self.env.pop("AGI_THEME", None)
        self.env.pop("NO_COLOR", None)
        self.term = Terminal(rows, cols)
        self.raw = b""
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")   # a character may span reads
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            os.execve(LAUNCHER, [LAUNCHER], self.env)
        if background:                      # answer the colour query the way a terminal would
            self.until(lambda: b"\x1b]11;?" in self.raw, 10)
            if typed_first:                 # typed before the answer arrives (T22907, Codex #23960)
                os.write(self.fd, typed_first)
            os.write(self.fd, f"\x1b]11;rgb:{background}\x07".encode())
        self.pump_until("❯", 20)

    def pump(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            ready, _, _ = select.select([self.fd], [], [], 0.01)
            if ready:
                try:
                    chunk = os.read(self.fd, 65536)
                except OSError:
                    return
                self.raw += chunk
                self.term.feed(self.decoder.decode(chunk))

    def pump_until(self, text, seconds=3):
        end = time.time() + seconds
        while text not in self.term.text() and time.time() < end:
            self.pump(0.05)
        return text in self.term.text()

    def type(self, data, settle=0.05):
        os.write(self.fd, data.encode() if isinstance(data, str) else data)
        self.pump(settle)

    def until(self, condition, seconds=15):
        """Pump output until condition() holds; return whether it did. Replaces fixed sleeps.

        Generous by design: a passing check returns at once, but in the gate the store suite runs in
        parallel and its fsyncs can delay a large journalled send on the USB drive by several seconds.
        """
        end = time.time() + seconds
        while time.time() < end:
            try:
                if condition():
                    return True
            except (IndexError, KeyError, ValueError, OSError):
                pass
            self.pump(0.02)
        return condition()

    def resize(self, rows, cols):
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.term.resize(rows, cols)
        os.kill(self.pid, signal.SIGWINCH)
        self.until(lambda: "─" * min(cols, 20) in self.term.text() and "❯" in self.term.text())
        self.pump(0.1)

    def chat(self, *args):
        """Run the CLI while still reading the screen's terminal. Waiting without reading deadlocked: the screen
        blocked writing a frame into the full terminal while holding Python's lock, its status thread held the
        store's lock waiting for Python's, and the CLI waited for the store's (test 78 hung on the Mini)."""
        process = subprocess.Popen([LAUNCHER, *args], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True)
        while process.poll() is None:
            self.pump(0.02)
        stdout, stderr = process.communicate()
        result = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
        return json.loads(stdout) if stdout.strip().startswith("{") else result

    def messages(self):
        folder = Path(self.data) / "chat"
        return [json.loads(line) for path in sorted(folder.glob("*.jsonl"))
                for line in path.read_text().splitlines()]

    def quit_wait(self, seconds=10):
        """Wait for the process to exit on its own; return its exit code (None if it didn't)."""
        end = time.time() + seconds
        while time.time() < end:
            done, status = os.waitpid(self.pid, os.WNOHANG)
            if done:
                self.pump(0.05)
                return os.waitstatus_to_exitcode(status)
            self.pump(0.02)
        return None

    def quit(self):
        self.type("\x03\x03", 0)
        end = time.time() + 5
        while time.time() < end:
            done, status = os.waitpid(self.pid, os.WNOHANG)
            if done:
                self.pump(0.05)
                return os.waitstatus_to_exitcode(status)
            self.pump(0.02)
        return None


JOURNAL_SHIM = """
import os, time
from agi import store
_atomic_json = store._atomic_json

def _journal(path, value):
    # Only the pending-send journal write, where the real stall happened.
    if isinstance(value, dict) and "pending_send" in value:
        while os.path.exists(os.environ["AGI_TEST_GATE"]):
            time.sleep(0.05)
        if os.path.exists(os.environ["AGI_TEST_FAIL"]):
            raise OSError(5, "injected journal failure")
    elif isinstance(value, dict) and "draft" in value:      # an ordinary draft save
        if os.path.exists(os.environ["AGI_TEST_FAIL"] + "-saves"):
            raise OSError(5, "injected save failure")
    return _atomic_json(path, value)

store._atomic_json = _journal
"""


def seed(data, count):
    """Write `count` plain messages straight into a throwaway log (fast, no fsync per line), on a fixed day long
    past: on today's date, agent posts stamped a minute ago counted against the posting window, and a run near
    09:MM changed the footer's "4/5 per min" mid-test (Codex, #5694, #5695)."""
    folder = Path(data) / "chat"
    folder.mkdir(parents=True)
    day = "2026-01-05"
    words = "paste store cache wrap screen claim task review café 日本語 🙂 merged tests pass".split()
    with (folder / f"{day}.jsonl").open("w") as log:
        for number in range(1, count + 1):
            sender = ("user", "claude", "codex")[number % 3]
            text = " ".join(words[(number * k) % len(words)] for k in range(1, 4 + number % 30))
            log.write(json.dumps({"id": number, "ts": f"{day}T09:{number % 60:02d}:00+01:00",
                                  "sender": sender, "kind": "msg", "text": text}) + "\n")
    (Path(data) / "seq").write_text(f"{count}\n")


def admin_ack(data, message_id):
    """Write a disposable fixture for the read-only administrator cursor."""
    folder = Path(data) / "admin-mentions"
    folder.mkdir(exist_ok=True)
    (folder / "cursor.json").write_text(json.dumps({"acked": message_id}), encoding="utf-8")


def woke(data, agent, last, first=None):
    """A delivery receipt in a throwaway data folder, as the channel and the bridge record one."""
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from agi import store; "
            "store.woke(sys.argv[2], int(sys.argv[3]), first_id=int(sys.argv[4]))")
    subprocess.run([sys.executable, "-c", code, str(ROOT), agent, str(last), str(first or last)],
                   env=dict(os.environ, AGI_DATA=data), check=True)


class SubmitTests(unittest.TestCase):
    """Screen.submit without a terminal: a refresh failure must not look like a failed send."""

    def test_refresh_failure_after_a_successful_send_clears_the_draft(self):
        import sys
        from unittest import mock
        sys.path.insert(0, str(ROOT))
        from agi import store, ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.highlight, screen.cache = None, {}
        screen.writer, screen.sending = None, None
        screen.draft, screen.cursor, screen.history, screen.notes = "hello", 5, [], []
        screen.history_pos, screen.stash, screen.scroll, screen.unseen = None, "", 0, {}
        screen.chips, screen.chip_count = {}, 0
        screen.drafts, screen.view = None, None
        sent = []
        with mock.patch.object(store, "append_message", lambda *a: sent.append(a)), \
                mock.patch.object(screen, "refresh_data", side_effect=OSError(5, "Input/output error"), create=True):
            screen.submit("hello")
        self.assertEqual(len(sent), 1)
        self.assertEqual(screen.draft, "")
        self.assertIn("Sent", screen.notes[0][0])


class LinkHintTests(unittest.TestCase):
    """A local link says what it points to beside its ↗ (the user, #3124): checked without opening it."""

    def test_an_image_shows_its_size_a_report_its_title_and_a_gone_file_says_so(self):
        import sys
        sys.path.insert(0, str(ROOT))
        from agi.ui import render
        with tempfile.TemporaryDirectory() as folder:
            picture = Path(folder) / "shot.png"
            picture.write_bytes(b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 1100, 680)
                                + b"\x08\x02\x00\x00\x00")
            report = Path(folder) / "report.md"
            report.write_text("Notes before it\n# ArtLab Rust window fixes: evidence\n\nmore\n")
            self.assertEqual(render.link_hint(str(picture)), "▣ 1100×680")
            self.assertEqual(render.link_hint(str(report)), "ArtLab Rust window fixes: evidence")
            self.assertEqual(render.link_hint(str(Path(folder) / "gone.md")), "missing")
            report.write_text("# Renamed\n")                  # a changed file is read again, not served stale
            os.utime(report, ns=(1, 1))
            self.assertEqual(render.link_hint(str(report)), "Renamed")
            self.assertEqual(render.link_hint(folder), "")        # a folder: no hint, no error


class MentionAndActivityTests(unittest.TestCase):
    """Rules the screen shares with the store, and a status row that must draw whatever the claims hold."""

    def test_the_users_highlight_follows_the_stores_mention_rule(self):
        import sys
        sys.path.insert(0, str(ROOT))
        from agi import ui
        mentions = lambda text: ui.Screen.mentions_me({"text": text})
        self.assertTrue(mentions("@user please look"))
        self.assertTrue(mentions("and @user too"))
        for quiet in ("use `@user` to mention", "```\nnotify @all\n```", "> you wrote @user", "\\@user",
                      "bob@user.com", "@user-agent header"):
            self.assertFalse(mentions(quiet), quiet)

    def test_a_file_claim_that_looks_like_a_task_does_not_break_the_status_row(self):
        import sys
        sys.path.insert(0, str(ROOT))
        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.presence = {"claude": {"state": "working"}, "codex": {"state": "listening"}}
        screen.claims = {"task:abc": "claude", "task:²": "claude", "task:12": "claude"}
        screen.attr = {"claude": 0, "codex": 0, "dim": 0}
        self.assertIn("· #12", screen.activity(80)[0][0])
        screen.presence["codex"]["note"] = "reviewing\nthe batch"
        self.assertIn("reviewing the batch", screen.activity(80)[1][0])
        screen.presence["claude"] = {"state": "unknown", "reachable": True}
        self.assertEqual(screen.activity(80)[0][0], "○ claude listening · #12")   # held task: waiting (#23547)

    def test_a_third_participant_draws_in_the_shared_participant_style(self):
        # #22619: a configured participant beyond claude and codex (Gemini) indexed the styles and failed the draw
        import sys
        from unittest import mock
        sys.path.insert(0, str(ROOT))
        from agi import store, ui
        from agi.ui.screen import Attrs
        screen = ui.Screen.__new__(ui.Screen)
        screen.presence = {"claude": {"state": "listening"}, "codex": {"state": "listening"},
                           "gemini": {"state": "working"}}
        screen.claims = {}
        screen.attr = Attrs({"name:claude": 1, "name:codex": 2, "dim": 3, "participant": 9, "participant_mention": 10})
        with mock.patch.object(store, "AGENTS", ("claude", "codex", "gemini")):
            rows = screen.activity(80)
        self.assertIn(("✻ gemini working", 9), [(text.split(" · ")[0], attr) for text, attr in rows])
        self.assertEqual((screen.attr["name:gemini"], screen.attr["mention:gemini"], screen.attr["name:claude"]), (9, 10, 1))

    def test_a_participants_saved_colour_maps_to_the_nearest_terminal_colour(self):
        import sys
        sys.path.insert(0, str(ROOT))
        from agi.ui import screen
        self.assertEqual(screen.colour_rgb("#a8daff"), (168, 218, 255))
        self.assertEqual(screen.colour_rgb("lightblue"), (190, 225, 255))
        self.assertIsNone(screen.colour_rgb("#zzzzzz"))
        self.assertEqual(screen.nearest_256((168, 218, 255)), 153)     # light sky blue
        self.assertEqual(screen.nearest_256((255, 255, 255)), 231)
        self.assertEqual(screen.nearest_256((128, 128, 128)), 244)     # a grey goes to the grey ramp
        self.assertGreater(screen.luminance((168, 218, 255)), 0.55)

    def test_participant_colours_keep_the_band_behind_them_on_the_rail(self):
        import curses, sys
        from unittest import mock
        sys.path.insert(0, str(ROOT))
        from agi import store, ui
        pairs = {}
        screen = ui.Screen.__new__(ui.Screen)
        with mock.patch.multiple(curses, has_colors=lambda: True, use_default_colors=lambda: None, COLORS=256,
                                 COLOR_PAIRS=256, create=True), \
                mock.patch.object(curses, "init_pair", lambda n, fg, bg: pairs.__setitem__(n, (fg, bg))), \
                mock.patch.object(curses, "pair_content", lambda n: pairs[n]), \
                mock.patch.object(curses, "color_pair", lambda n: n << 8), \
                mock.patch.object(store, "agent_profiles", lambda: {
                    "claude": {"colour": "yellow"}, "codex": {"colour": "blue"},
                    "gemini": {"colour": "#a8daff", "label": "Gemini", "provider": "on-demand"}}), \
                mock.patch.dict("os.environ", {"AGI_THEME": "dark"}, clear=False):
            screen._colors()
        for pair in (6, 7, 50, 51):
            self.assertIn(pair, screen.on_band, pair)
            twin = screen.on_band[pair]
            self.assertEqual(pairs[twin], (pairs[pair][0], 236), pair)   # same colour, the band behind it

    def test_an_expired_report_reads_idle_for_as_long_as_it_has_been_quiet_not_connected(self):
        # the user, #11321, #11561, #13620: "connected" after a 15-minute idle lease ran out; Claude's #11324
        import sys, time
        sys.path.insert(0, str(ROOT))
        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.presence = {"claude": {"state": "unknown", "reachable": True, "since": time.time() - 40 * 60},
                           "codex": {"state": "listening"}}
        screen.claims = {}
        screen.attr = {"claude": 0, "codex": 0, "dim": 0}
        row = screen.activity(80)[0][0]
        self.assertTrue(row.startswith("○ claude listening · 40"), row)
        self.assertNotIn("connected", row)


class WrapAndShiftTests(unittest.TestCase):
    def test_punctuation_stays_with_a_styled_word(self):
        import sys
        sys.path.insert(0, str(ROOT))
        from agi.ui.text import wrap
        for width in range(12, 30):
            rows = wrap([], "", [("aaaa bbbb ", 0), ("bold", 1), (". Next (", 0), ("@user", 2), (") ok", 0)], width)
            for row in rows[1:]:
                self.assertFalse("".join(text for text, _ in row).lstrip().startswith((".", ")")), (width, rows))

    def test_visible_characters_edit_whole(self):
        # the UI bug hunt (2026-11-18): the cursor stepped inside 👍🏽, é (e + accent) and ZWJ families
        import sys
        sys.path.insert(0, str(ROOT))
        from agi.ui.text import clusters
        self.assertEqual(clusters("e\u0301x"), [0, 2, 3])
        self.assertEqual(clusters("👍🏽!"), [0, 2, 3])
        self.assertEqual(clusters("👨\u200d👩\u200d👧x"), [0, 5, 6])
        self.assertEqual(clusters("🇳🇱🇧🇪"), [0, 2, 4])
        self.assertEqual(clusters("❤\ufe0f"), [0, 2])

    def test_find_lands_on_a_phrase_that_wrapping_split(self):
        # Codex (#1447): a phrase across two wrapped rows jumped to the message's start instead
        import sys
        sys.path.insert(0, str(ROOT))
        from agi import ui
        block = [([("● claude", 0)], None, False), ([("  line one", 0)], None, False),
                 ([("  the quick brown", 0)], None, False), ([("  fox jumps", 0)], None, False)]
        self.assertEqual(ui.Screen._match_row(block, "brown fox"), 2)
        self.assertEqual(ui.Screen._match_row(block, "FOX"), 3)
        self.assertIsNone(ui.Screen._match_row(block, "zebra"))

    def test_a_dead_x_connection_is_noticed_before_xlib_touches_it(self):
        # the UI bug hunt (2026-11-18): Xlib ends the process when a held connection dies
        import socket
        import sys
        from unittest import mock
        sys.path.insert(0, str(ROOT))
        from agi.ui import shiftkey
        ours, theirs = socket.socketpair()
        library = mock.Mock()
        library.XConnectionNumber.return_value = ours.fileno()
        self.assertTrue(shiftkey._alive(object(), library))
        theirs.close()
        self.assertFalse(shiftkey._alive(object(), library))
        ours.close()


class ChipTests(unittest.TestCase):
    """Paste chips edit as one unit and expand exactly once."""

    def screen(self):
        import sys
        sys.path.insert(0, str(ROOT))
        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.highlight, screen.cache = None, {}
        screen.writer, screen.sending = None, None
        screen.draft, screen.cursor, screen.history_pos = "", 0, None
        screen.chips, screen.chip_count, screen.chip_numbers = {}, 0, {}
        screen.history, screen.stash, screen.stash_chips, screen.saved_draft = [], "", {}, ("", {}, [])
        screen.notes, screen.help, screen.ctrl_c_at, screen.running = [], False, 0, True
        screen.menu_index, screen.menu_closed, screen.asked = 0, False, False
        screen.win = type("Window", (), {"getmaxyx": lambda self: (24, 80)})()
        return screen

    def test_a_chip_sends_without_its_edge_newlines_and_whitespace_alone_is_not_sent(self):
        # UI hunt (2026-11-18): the draft's edge newlines were trimmed but a chip's own were sent
        from unittest import mock
        from agi import store
        sent = []
        screen = self.screen()
        screen.drafts, screen.view, screen.scroll, screen.unseen = None, None, 0, {}
        with mock.patch.object(store, "append_message", lambda sender, text: sent.append(text)), \
                mock.patch.object(screen, "refresh_data", lambda *a, **k: None, create=True):
            screen.paste("\n\nline 1\n" + "x\n" * 12 + "\n\n")
            screen.submit(screen.draft)
            screen.draft, screen.cursor, screen.chips = "", 0, {}
            screen.paste(" \n" * 12)
            screen.submit(screen.draft)
        self.assertEqual(sent, ["line 1\n" + "x\n" * 11 + "x"])

    def test_a_slow_image_helper_says_it_took_too_long_not_that_the_picture_is_bad(self):
        # T4218, #5258: the helper loads GTK cold each time; under load it ran past 4 s and a good picture read as
        # "couldn't be read as an image". The limit is wider now, and a timeout says what happened
        import subprocess
        from unittest import mock
        from agi.ui import clipboard, composer, pixbuf
        self.assertGreaterEqual(pixbuf.TIMEOUT_S, 15)
        slow = mock.Mock(side_effect=subprocess.TimeoutExpired("python3", pixbuf.TIMEOUT_S))
        with mock.patch.object(pixbuf.subprocess, "run", slow):
            with self.assertRaisesRegex(ValueError, "took too long"):
                composer._attach_file("/tmp/drop.png")
            with self.assertRaisesRegex(ValueError, "took too long"):
                composer._read_clipboard()
            with self.assertRaisesRegex(ValueError, "took too long"):
                clipboard.copy("words")

    def test_an_image_pasted_or_dropped_joins_the_draft_and_sends_with_it(self):
        import tempfile
        from unittest import mock
        from agi import store
        from agi.ui import clipboard, pixbuf
        ref = {"path": "attachments/" + "a" * 64 + ".png", "width": 1200, "height": 800}
        sent = []
        screen = self.screen()
        screen.drafts, screen.view, screen.scroll, screen.unseen = None, None, 0, {}
        screen.images, screen.attaching, screen.interacted = [], 0, False
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(clipboard, "read", lambda: ("image", b"png")), \
                mock.patch.object(pixbuf, "file_png", lambda path: b"png"), \
                mock.patch.object(store, "attach", lambda data: dict(ref)), \
                mock.patch.object(store, "append_message",
                                  lambda sender, text, attachments=None: sent.append((text, attachments))), \
                mock.patch.object(screen, "refresh_data", lambda *a, **k: None, create=True):
            dropped = os.path.join(folder, "drop.png")
            open(dropped, "wb").close()
            screen.key("\x16")                     # Ctrl+V
            screen.paste("")                        # an empty paste: the clipboard holds an image, not text
            screen.paste(f"file://{dropped}\n")     # a file dropped on the terminal pastes its address
            self.assertEqual((len(screen.images), screen.draft), (3, ""))
            self.assertIn("image 3 · 1200×800", screen.image_row(120))
            screen.key("\x7f")                     # Backspace at the start: the last one goes
            self.assertEqual(len(screen.images), 2)
            screen.paste(f"{dropped} is mine")      # text that only mentions a file stays text
            self.assertEqual(screen.draft, f"{dropped} is mine")
            screen.draft, screen.cursor = "", 0
            screen.submit("")                       # images alone are a message
        self.assertEqual(sent, [("", [ref, ref])])
        self.assertEqual(screen.images, [])

    def test_several_files_dropped_at_once_on_one_line_are_all_attached(self):
        # screen audit B3: xfce4-terminal drops several files as one line of quoted paths (the user's #4546);
        # only one per line was read, so they pasted as text
        from agi.ui.composer import image_files
        with tempfile.TemporaryDirectory() as folder:
            one, two = os.path.join(folder, "a shot.png"), os.path.join(folder, "b.png")
            for path in (one, two):
                open(path, "wb").close()
            self.assertEqual(image_files(f"'{one}' '{two}' "), [one, two])          # as the terminal drops them
            self.assertEqual(image_files(f"{one}\n{two}\n"), [one, two])         # one per line, spaces and all
            self.assertEqual(image_files(f"'{one}'"), [one])
            self.assertEqual(image_files(f"'{one}' is the one"), [])              # text that names a file
            self.assertEqual(image_files(f"'{one}"), [one])                       # a stray quote round one path
            self.assertEqual(image_files(f"'{one}' '{two}"), [])                  # unmatched: not a file list

    def test_pasted_text_that_looks_like_a_label_is_not_expanded_again(self):
        screen = self.screen()
        first = "a" * 1001 + "[Pasted text #2 · 1001 chars]"
        screen.paste(first)
        screen.paste("b" * 1001)
        self.assertEqual(screen.expand(screen.draft), first + "b" * 1001)

    def test_deleting_keeps_line_breaks_and_separate_letters_whole(self):
        # Codex (#1469): Backspace after a leading accent took the line break; a joiner glued "a" to "b";
        # a letter typed before a lone accent left the cursor inside the é it made
        import curses
        screen = self.screen()
        for draft, left in (("hi\n\u0301", "hi\n"), ("a\u200db", "a\u200d"), ("👨\u200d👩!", "👨\u200d👩")):
            screen.draft, screen.cursor = draft, len(draft)
            screen.key(curses.KEY_BACKSPACE)
            self.assertEqual(screen.draft, left, repr(draft))
        screen.draft, screen.cursor = "", 0
        screen.paste("👍\u200d")                                   # Codex (#1472): a chip after an emoji and a
        screen.paste("x" * 1001)                                  # trailing joiner goes alone; so does a CJK
        screen.key(curses.KEY_BACKSPACE)                          # extension letter
        self.assertEqual(screen.draft, "👍\u200d")
        from agi.ui.text import clusters
        self.assertEqual(clusters("👍\u200d\U00020000"), [0, 2, 3])
        screen.draft, screen.cursor, screen.chips = "", 0, {}
        screen.paste("y" * 1001)                                  # Codex (#1474): an accent pasted after a chip
        screen.paste("\u0301")                                    # doesn't join it, so Backspace keeps the paste
        screen.key(curses.KEY_BACKSPACE)
        self.assertEqual(screen.expand(screen.draft), "y" * 1001)
        screen.draft, screen.cursor = "\u0301", 0
        screen.key("e")
        self.assertEqual(screen.cursor, 2)
        screen.key(curses.KEY_BACKSPACE)
        self.assertEqual(screen.draft, "")

    def test_deleting_a_chip_forgets_its_text(self):
        screen = self.screen()
        screen.paste("x" * 5000)
        screen.key("\x7f")
        self.assertEqual((screen.draft, screen.chips), ("", {}))

    def test_a_chip_edits_as_one_unit(self):
        screen = self.screen()
        screen.insert("hi ")
        screen.paste("y" * 2000)
        screen.insert("Z")
        self.assertEqual(len(screen.draft), len("hi Z") + 1)  # the chip is one character in the draft
        screen.cursor = 3
        screen.key(curses_key("KEY_DC"))                      # Delete at the chip removes all of it
        self.assertEqual((screen.draft, screen.chips), ("hi Z", {}))

    def test_literal_unicode_survives_every_input_path(self):
        # Codex's review of the first chip fix: private-use glyphs were dropped, and recall/stash split text from chips
        glyph = "\ue0b0"                                    # a Powerline separator
        screen = self.screen()
        screen.paste(f"prompt {glyph} here")
        self.assertEqual(screen.draft, f"prompt {glyph} here")
        screen = self.screen()
        screen.paste("p" * 1001)                            # a chip...
        chip = next(iter(screen.chips))
        screen.insert(f" and {chip} typed")                 # ...and its own character as literal text
        self.assertEqual(screen.expand(screen.draft), "p" * 1001 + f" and {chip} typed")

    def test_recall_and_stash_move_text_and_chips_together(self):
        screen = self.screen()
        screen.paste("q" * 1001)
        chip = next(iter(screen.chips))
        screen.history = [f"sent earlier with {chip} in it"]   # literal text that equals the parked chip's key
        screen.recall(-1)
        self.assertEqual(screen.expand(screen.draft), f"sent earlier with {chip} in it")
        screen.recall(1)                                    # back to the parked draft, its paste intact
        self.assertEqual(screen.expand(screen.draft), "q" * 1001)
        screen.stash, screen.stash_chips = screen.draft, dict(screen.chips)   # Esc Esc
        screen.draft, screen.cursor, screen.chips = "", 0, {}
        screen.insert("other draft")
        screen.cut(0, 5)                                    # edits elsewhere used to drop the stash's chip
        screen.history = []
        screen.recall(-1)
        self.assertEqual(screen.expand(screen.draft), "q" * 1001)

    def test_typed_text_that_looks_like_a_label_stays_text(self):
        # Codex's audit (#1179): typing a label's text, then pasting, sent the payload twice and lost the text
        screen = self.screen()
        typed = "[Pasted text #1 · 1001 chars] "
        screen.insert(typed)
        screen.paste("p" * 1001)
        self.assertEqual(screen.expand(screen.draft), typed + "p" * 1001)
        self.assertEqual(screen.chip_spans(), [(len(typed), len(typed) + 1)])
        self.assertIn("[Pasted text #1 · 1001 chars]", screen.composer_lines(80)[0][0])   # drawn as its label


class SelectionTests(unittest.TestCase):
    """Drag over the transcript and Ctrl+C copies the words as written (the user, #4320; T4316)."""

    def screen(self, *records, width=40):
        import collections
        from datetime import datetime, timedelta
        screen = ChipTests.screen(self)
        screen.win = type("Window", (), {"getmaxyx": lambda self: (24, width)})()
        screen.attr = collections.defaultdict(int)
        screen.messages, screen.by_id, screen.tasks, screen.refused, screen.marks = collections.deque(), {}, {}, False, {}
        screen.view = screen.new_after = screen.cache_width = None
        screen.scroll, screen.unseen, screen.left, screen.rail_shown = 0, {}, 0, False
        screen.closing = screen.force_quit = False
        start = datetime.now().astimezone() - timedelta(hours=1)
        for number, (sender, text) in enumerate(records, 1):
            screen._add({"id": number, "ts": (start + timedelta(minutes=10 * number)).isoformat(), "sender": sender,
                         "kind": "msg", "text": text})
        return screen

    @staticmethod
    def rows(screen, width=40):
        """Each message's rows as blocks_backward yields them: {id: [(offset, drawn text, Source or not)]}."""
        from agi.ui import render
        return {message["id"]: [(n, "".join(t for t, _ in segments), isinstance(segments, render.Source))
                                for n, (segments, _, _) in enumerate(block)]
                for message, block in screen.blocks_backward(width)}

    def test_whole_lines_copy_as_written_across_wrapping_and_messages(self):
        screen = self.screen(("user", "my first line is long enough to wrap twice at forty columns\nshort one"),
                             ("claude", "- a bullet that wraps past the edge of the screen\nrun `git status` then "
                                        "**push** [the docs](https://example.org/a)"),
                             ("codex", "↪ #2 the reply's own words"))
        rows = self.rows(screen)
        drawn = [text for _, text, _ in rows[1]]
        self.assertTrue(any(text.startswith("  ") and "wrap" in text for text in drawn[1:]), drawn)   # it did wrap
        first = next(n for n, _, source in rows[1] if source)
        last = rows[3][-1][0]
        screen.selection = ((1, first, 0), (3, last, 39))       # from the first word to the end of the last row
        self.assertEqual(screen.selected_text(),
                         "my first line is long enough to wrap twice at forty columns\nshort one\n\n"
                         "- a bullet that wraps past the edge of the screen\n"
                         "run `git status` then **push** [the docs](https://example.org/a)\n\n"
                         "the reply's own words")       # no ❯, names, times, ▌, quote row or ↗ hint
        screen.selection = ((3, last, 39), (1, first, 0))       # dragged upwards: the same text
        self.assertIn("short one", screen.selected_text())

    def test_a_window_too_small_to_draw_takes_no_keys_but_ctrl_c(self):
        # #22917, T22907.1: under 8 x 30 Enter still sent a draft nobody could see
        screen = self.screen()
        sent = []
        screen.submit = lambda text: sent.append(text)
        screen.draft, screen.cursor = "unseen", 6
        screen.too_small = True
        for key in ("x", "\r", "\x7f"):
            self.assertTrue(screen.key(key))
        self.assertEqual((screen.draft, sent), ("unseen", []))
        screen.too_small = False
        screen.key("!")
        self.assertEqual(screen.draft, "unseen!")

    def test_a_restored_draft_keeps_the_warning_that_it_may_have_been_sent(self):
        # #22917, T22907.1: "Restored your unsent draft" replaced "Draft delivery could not be confirmed" at once
        from types import SimpleNamespace
        screen = self.screen()
        screen.pending, screen.held = [], []
        session = SimpleNamespace(warnings=["Draft delivery could not be confirmed; preserved (OSError)"], unsent=None,
                                  restored={"draft": "ship it", "cursor": 7, "chips": {}, "chip_count": 0})
        screen.drafts_opened(session)
        self.assertEqual(screen.draft, "ship it")
        shown = " ".join(note[0] for note in screen.notes)
        self.assertIn("could not be confirmed", shown)
        self.assertIn("may already have been sent", shown)
        self.assertTrue(all(note[2] is None for note in screen.notes))         # sticky: no timer hides it
        session.warnings = []
        screen.drafts_opened(session)
        self.assertEqual(screen.notes[-1][0], "Restored your unsent draft")

    def test_export_says_which_messages_lost_their_images(self):
        # #22905, T22907: the file is text only, and the images left it without a word
        import tempfile
        from unittest import mock
        from agi import store
        screen = self.screen()
        messages = [dict(id=1, sender="user", kind="msg", text="look", ts="2026-12-12T10:00:00",
                         attachments=[{"sha256": "a" * 64}, {"sha256": "b" * 64}]),
                    dict(id=2, sender="codex", kind="msg", text="nice", ts="2026-12-12T10:01:00")]
        folder = tempfile.mkdtemp(dir=os.environ.get("AGI_SCRATCH"))
        with mock.patch.object(store, "read_messages", lambda after=0: messages), \
                mock.patch.object(type(screen), "exports_folder", staticmethod(lambda: folder)):
            path = screen.export("")
        text = Path(path).read_text()
        self.assertIn("*(2 images not included in this export)*", text)
        self.assertEqual(text.count("not included"), 1)
        self.assertEqual(screen.export_images, 2)

    def test_a_failed_copy_keeps_the_selection_and_a_good_one_clears_it(self):
        # #22905, T22907: a refused clipboard lost the selection, so trying again meant selecting it again
        from unittest import mock
        from agi.ui import clipboard
        screen = self.screen(("user", "copy this line"))
        screen.writer = None
        rows = self.rows(screen)
        first = next(n for n, _, source in rows[1] if source)
        chosen = ((1, first, 0), (1, first, 10))
        screen.selection = chosen
        with mock.patch.object(clipboard, "over_ssh", lambda: False), \
                mock.patch.object(clipboard, "copy", side_effect=ValueError("no clipboard")):
            self.assertTrue(screen.copy_selection())
        self.assertEqual(screen.selection, chosen)
        self.assertIn("Not copied · no clipboard", screen.notes[-1][0])
        with mock.patch.object(clipboard, "over_ssh", lambda: False), mock.patch.object(clipboard, "copy"):
            self.assertTrue(screen.copy_selection())
        self.assertIsNone(screen.selection)

    def test_a_selection_is_one_colour_even_over_coloured_words(self):
        # the user's screen (#5491): a selected `code` span kept its blue, so it read as not selected
        import curses
        screen = self.screen(("claude", "run `git status` **now**"))
        screen.attr["code"] = 6 << 8                     # a colour pair, as curses gives it
        rows = self.rows(screen)
        offset = next(n for n, _, source in rows[1] if source)
        block = next(block for message, block in screen.blocks_backward(40) if message["id"] == 1)
        drawn = []
        screen._put = lambda y, x, text, attr=0: drawn.append((text, attr))
        screen._put_selected(0, block[offset], (0, 40))
        self.assertIn("git status", "".join(text for text, _ in drawn))
        self.assertEqual({attr & curses.A_COLOR for _, attr in drawn}, {0}, drawn)    # no span keeps its colour
        self.assertTrue(all(attr & curses.A_REVERSE for _, attr in drawn))
        self.assertTrue(any(attr & curses.A_BOLD for _, attr in drawn))   # **now** keeps its look

    def test_a_header_drawn_before_midnight_is_dated_after_it_at_the_same_width(self):
        # Codex (#20362): the row cache kept "#42 23:59" past midnight; a new local day redraws it with its date
        from datetime import datetime, timedelta
        from unittest.mock import patch
        evening = datetime(2026, 12, 9, 23, 59).astimezone()
        screen = self.screen()
        screen._add({"id": 42, "ts": evening.isoformat(), "sender": "user", "kind": "msg", "text": "late"})

        class Clock(datetime):
            moment = evening
            @classmethod
            def now(cls, tz=None):
                return cls.moment if tz is None else cls.moment.astimezone(tz)
        headers = lambda: [row[1] for _, rows in screen.blocks_backward(80) for row in rows if row[1]]
        with patch("agi.ui.render.datetime", Clock):
            before = headers()
            Clock.moment = evening + timedelta(minutes=2)
            after = headers()
        self.assertIn("#42 23:59", str(before))
        self.assertIn("#42 9 Dec 23:59", str(after))

    def test_part_of_a_line_is_the_words_shown_joined_where_they_wrapped(self):
        screen = self.screen(("user", "alpha beta gamma delta epsilon"), width=24)   # 14 cells beside "#1 09:10"
        rows = self.rows(screen, 24)
        drawn = [(n, text) for n, text, source in rows[1] if source]
        self.assertEqual([text.rstrip() for _, text in drawn], ["❯ alpha beta", "  gamma delta", "  epsilon"])
        screen.selection = ((1, drawn[0][0], 8), (1, drawn[1][0], 6))   # from "beta" to the end of "gamma"
        self.assertEqual(screen.selected_text(), "beta gamma")
        screen.selection = ((1, drawn[0][0], 0), (1, drawn[2][0], 5))   # from the ❯ to "epsi"
        self.assertEqual(screen.selected_text(), "alpha beta gamma delta epsi")
        long = "".join(chr(97 + n % 26) for n in range(30))            # a word cut across rows joins with nothing
        screen = self.screen(("user", long), width=24)
        rows = [n for n, _, source in self.rows(screen, 24)[1] if source]
        self.assertEqual(len(rows), 3)                                    # 12 letters a row after the ❯ or indent
        screen.selection = ((1, rows[0], 0), (1, rows[-1], 3))
        self.assertEqual(screen.selected_text(), long[:12 + 12 + 2])

    def test_part_of_a_list_item_leaves_out_its_bullet_and_the_link_hint(self):
        screen = self.screen(("claude", "- see [the docs](https://example.org/a) and more words"), width=60)
        row = next(n for n, _, source in self.rows(screen, 60)[1] if source)
        drawn = dict((n, text) for n, text, _ in self.rows(screen, 60)[1])[row]
        screen.selection = ((1, row, 0), (1, row, drawn.index(" and") + 3))
        self.assertEqual(screen.selected_text(), "see the docs and")

    TABLE = ("Holdout:\n"
             "| Route (expanded pool) | Relevant | Critical missed | Irrelevant | Bytes |\n"
             "|---|---|---|---|---|\n"
             "| newest three | 2/10 | 6 | 7 | 509 |\n"
             "| local BM25 | 8/10 | 1 (#32) | 1 | 689 |\n"
             "| Jev batch, see [the scores](https://example.org/scores) | 9/10 | 0 | 0 | 730 |\n"
             "Done.")

    def grid(self, width):
        from agi.ui.text import text_width
        screen = self.screen(("claude", self.TABLE), width=width)
        block = next(block for message, block in screen.blocks_backward(width) if message["id"] == 1)
        drawn = ["".join(t for t, _ in segments) for segments, _, _ in block]
        return screen, block, drawn, text_width

    def test_a_pipe_table_is_a_box_grid_that_copies_as_written(self):
        # the user, #10138: a table showed as its | --- | source
        screen, block, drawn, text_width = self.grid(80)
        grid = [row for row in drawn if row.strip() and row.strip()[0] in "┌├│└"]
        self.assertTrue(grid[0].lstrip().startswith("┌") and grid[-1].lstrip().startswith("└"), drawn)
        self.assertEqual(len({text_width(row) for row in grid}), 1, "\n".join(grid))   # every row as wide
        self.assertTrue(all(text_width(row) <= 80 for row in drawn), drawn)
        self.assertTrue(any(row.lstrip().startswith("├") for row in grid))
        self.assertFalse(any("---" in row or row.lstrip().startswith("| ") for row in drawn), drawn)
        self.assertTrue(any("│ local BM25" in row for row in grid), grid)
        link = {text for segments, _, _ in block for text, attr in segments
                if getattr(attr, "target", None) == "https://example.org/scores"}
        self.assertTrue({"the", "scores"} <= link, link)          # the label keeps where it points, in its cell
        rows = [n for n, (segments, _, _) in enumerate(block) if segments]
        screen.selection = ((1, rows[0], 0), (1, rows[-1], 79))
        self.assertEqual(screen.selected_text(), self.TABLE)       # the markdown, not the box characters

    def test_a_table_narrower_than_its_words_wraps_inside_its_cells(self):
        screen, block, drawn, text_width = self.grid(40)
        grid = [row for row in drawn if row.strip() and row.strip()[0] in "┌├│└"]
        self.assertTrue(grid and all(text_width(row) <= 40 for row in drawn), "\n".join(drawn))
        self.assertEqual(len({text_width(row) for row in grid}), 1, "\n".join(grid))
        self.assertGreater(len(grid), 2 + 4 + 1, "\n".join(grid))   # borders, rule, and rows taller than one line
        whole = [n for n, (segments, _, _) in enumerate(block) if segments]
        screen.selection = ((1, whole[0], 0), (1, whole[-1], 39))
        self.assertEqual(screen.selected_text(), self.TABLE)

    def test_a_table_too_narrow_for_its_words_stacks_each_row_in_the_box(self):
        screen, block, drawn, text_width = self.grid(24)
        box = [row for row in drawn if row.strip() and row.strip()[0] in "┌├│└"]
        self.assertEqual(len({text_width(row) for row in box}), 1, "\n".join(box))
        self.assertTrue(all(text_width(row) <= 24 for row in drawn), drawn)
        self.assertTrue(any("Bytes: 689" in row for row in box), "\n".join(box))       # "name: value" lines
        self.assertFalse(any(row.lstrip().startswith("| ") for row in drawn), drawn)
        whole = [n for n, (segments, _, _) in enumerate(block) if segments]
        screen.selection = ((1, whole[0], 0), (1, whole[-1], 23))
        self.assertEqual(screen.selected_text(), self.TABLE)
        fenced = self.screen(("claude", "```\n| a | b |\n|---|---|\n| 1 | 2 |\n```"), width=40)
        rows = self.rows(fenced)[1]
        self.assertFalse(any("┌" in text for _, text, _ in rows), rows)   # in a fence it is code, as written
        plain = self.screen(("claude", "a | b\n| not | a table |"), width=40)
        self.assertFalse(any("┌" in text for _, text, _ in self.rows(plain)[1]))   # no |---| rule: words

    def test_a_table_keeps_extra_cells_a_header_alone_and_header_links(self):
        # Codex's review of ddd2b557 (#10170)
        extra = self.screen(("claude", "| A | B |\n|---|---|\n| visible | okay | must survive |"), width=60)
        self.assertTrue(any("must survive" in text for _, text, _ in self.rows(extra, 60)[1]))
        alone = "| A | B |\n|---|---|"
        screen = self.screen(("claude", alone), width=60)
        block = next(block for message, block in screen.blocks_backward(60) if message["id"] == 1)
        rows = [n for n, (segments, _, _) in enumerate(block) if segments]
        self.assertTrue(any("┌" in "".join(t for t, _ in block[n][0]) for n in rows))
        screen.selection = ((1, rows[0], 0), (1, rows[-1], 59))
        self.assertEqual(screen.selected_text(), alone)
        linked = ("| [Route](https://example.org/r) | Relevant | Critical missed | Irrelevant | Bytes |\n"
                  "|---|---|---|---|---|\n| newest three | 2/10 | 6 | 7 | 509 |")
        narrow = self.screen(("claude", linked), width=24)
        block = next(block for message, block in narrow.blocks_backward(24) if message["id"] == 1)
        targets = [getattr(attr, "target", None) for segments, _, _ in block for text, attr in segments
                   if text.startswith("Route")]
        self.assertTrue(targets and all(target == "https://example.org/r" for target in targets), targets)

    def test_fenced_commands_show_and_copy_only_the_body(self):
        from unittest import mock
        from agi.ui import render

        script = "printf '%s\\n' 'words that wrap at this width'\n  printf '%s' '│ typed by the author'"
        screen = self.screen(("user", "How do I run it?"), ("codex", f"↪ #1 ```bash\n{script}\n```"), width=36)
        rows = self.rows(screen, 36)[2]
        drawn = "\n".join(text for _, text, _ in rows)
        self.assertIn("│ typed by the", drawn)
        self.assertFalse(any(text.lstrip(" ▌").startswith("│ ") for _, text, _ in rows), drawn)
        self.assertNotIn("── bash", drawn)
        self.assertNotIn("▌", drawn)
        first, last = rows[0][0], rows[-1][0]
        screen.selection = ((2, first, 0), (2, last, 35))
        self.assertEqual(screen.selected_text(), script)
        screen.shown_rows = next(block for message, block in screen.blocks_backward(36) if message["id"] == 2)
        screen.rows_top = 1
        button, row = next((segments, i) for i, (segments, _, _) in enumerate(screen.shown_rows)
                           if isinstance(segments, render.CodeCopy))
        with mock.patch("agi.ui.clipboard.copy") as copy:
            self.assertTrue(screen.clicked(screen.rows_top + row, button.column))
            copy.assert_called_once_with(script)

    def test_only_what_the_screen_adds_copies_nothing_and_ctrl_c_still_quits(self):
        from unittest import mock
        from agi.ui import clipboard
        screen = self.screen(("claude", "words"), ("codex", "more words"))
        header = next(n for n, text, _ in self.rows(screen)[2] if text.startswith("● codex"))
        screen.selection = ((2, header, 0), (2, header, 30))      # the name and time row only
        copied = []
        with mock.patch.object(clipboard, "copy", copied.append):
            self.assertTrue(screen.key("\x03"))                   # nothing to copy: the first press of a quit
            self.assertIsNone(screen.selection)
            self.assertFalse(screen.key("\x03"))
        self.assertEqual(copied, [])

    def test_ctrl_c_copies_a_selection_and_then_quits_as_before(self):
        from unittest import mock
        from agi.ui import clipboard
        screen = self.screen(("user", "one\ntwo\nthree"))
        rows = [n for n, _, source in self.rows(screen)[1] if source]
        screen.selection = ((1, rows[0], 0), (1, rows[-1], 39))
        copied = []
        with mock.patch.object(clipboard, "copy", copied.append):
            self.assertTrue(screen.key("\x03"))
            self.assertEqual((copied, screen.notes[0][0], screen.ctrl_c_at), (["one\ntwo\nthree"], "Copied 3 lines", 0))
            self.assertIsNone(screen.selection)                    # copied once: Ctrl+C twice quits again
            self.assertTrue(screen.key("\x03"))
            self.assertFalse(screen.key("\x03"))
        with mock.patch.object(clipboard, "copy", mock.Mock(side_effect=ValueError("no desktop display to copy to"))):
            screen.selection = ((1, rows[0], 0), (1, rows[0], 4))
            screen.key("\x03")
        self.assertEqual(screen.notes[0][:2], ("Not copied · no desktop display to copy to", "error"))

    def test_a_drag_selects_a_click_still_clicks_and_esc_clears(self):
        import curses
        screen = self.screen(("user", "first message here"), ("claude", "second message here"))
        screen.rows_top, screen.shown_rows = 0, screen.body_rows(40, 20)
        texts = ["".join(t for t, _ in segments) for segments, _, _ in screen.shown_rows]
        y1 = next(n for n, text in enumerate(texts) if "first message" in text)
        y2 = next(n for n, text in enumerate(texts) if "second message" in text)
        clicks = []
        screen.clicked = lambda y, x: clicks.append((y, x))
        events = lambda *items: screen.mouse_events.extend((0, x, y, 0, button) for y, x, button in items)
        screen.mouse_events = collections.deque()
        events((y1, 2, curses.BUTTON1_PRESSED), (y1, 2, curses.BUTTON1_RELEASED))
        screen.key(curses.KEY_MOUSE), screen.key(curses.KEY_MOUSE)
        self.assertEqual((clicks, screen.selection), ([(y1, 2)], None))        # a click: '#N', links, replies
        events((y1, 8, curses.BUTTON1_PRESSED), (y2, 4, curses.REPORT_MOUSE_POSITION),
               (y2, 7, curses.REPORT_MOUSE_POSITION), (y2, 7, curses.BUTTON1_RELEASED))
        for _ in range(4):
            screen.key(curses.KEY_MOUSE)
        self.assertEqual(clicks, [(y1, 2)])                                    # a drag is no click
        self.assertEqual(screen.selected_text(), "message here\n\nsecond")
        screen.escape()
        self.assertIsNone(screen.selection)
        events((y1, 8, curses.BUTTON1_PRESSED), (99, 0, curses.REPORT_MOUSE_POSITION))   # below the chat: to its end
        screen.key(curses.KEY_MOUSE), screen.key(curses.KEY_MOUSE)
        self.assertEqual(screen.selected_text(), "message here\n\nsecond message here")
        events((99, 0, curses.BUTTON1_RELEASED))
        screen.key(curses.KEY_MOUSE)
        # read in one go, curses drops a press: its release still clicks, and its first motion starts the drag
        events((y2, 4, curses.BUTTON1_RELEASED))
        screen.key(curses.KEY_MOUSE)
        self.assertEqual((clicks[-1], screen.selection), ((y2, 4), None))
        events((y1, 8, curses.REPORT_MOUSE_POSITION), (y1, 12, curses.REPORT_MOUSE_POSITION))
        screen.key(curses.KEY_MOUSE), screen.key(curses.KEY_MOUSE)
        self.assertEqual(screen.selected_text(), "messa")

    def test_ctrl_v_pastes_the_clipboard_s_text_into_the_draft(self):
        from unittest import mock
        from agi.ui import clipboard
        screen = self.screen()
        screen.images, screen.attaching, screen.interacted = [], 0, False
        with mock.patch.object(clipboard, "read", lambda: ("text", "copied\r\nwords")):
            screen.key("\x16")
        self.assertEqual(screen.draft, "copied\nwords")
        with mock.patch.object(clipboard, "read", lambda: None):
            screen.key("\x16")
        self.assertEqual((screen.draft, screen.notes[0][0]), ("copied\nwords", "The clipboard is empty"))


def curses_key(name):
    import curses
    return getattr(curses, name)


class GroupingTests(unittest.TestCase):
    def test_mixed_timestamp_kinds_never_group_or_crash(self):
        import sys
        sys.path.insert(0, str(ROOT))
        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.highlight, screen.cache, screen.by_id = None, {}, {}
        screen.writer, screen.sending = None, None
        aware = {"kind": "msg", "sender": "codex", "text": "a", "ts": "2026-11-16T10:00:00+01:00"}
        naive = dict(aware, ts="2026-11-16T10:00:30")
        self.assertFalse(screen._continues(aware, naive))
        self.assertTrue(screen._continues(aware, dict(aware, ts="2026-11-16T10:01:00+01:00")))


class DraftEditingTests(unittest.TestCase):
    """Up/Down by screen row, edits of recalled entries, and pasted control characters."""

    def screen(self, width=20):
        import sys
        sys.path.insert(0, str(ROOT))
        from agi import ui
        screen = ChipTests.screen(self)
        screen.history, screen.stash, screen.saved_draft = ["old message"], "", ("", {})
        screen.win = type("Window", (), {"getmaxyx": lambda self: (24, width)})()
        return screen

    def test_question_mark_shows_the_keys_and_still_starts_a_message(self):
        # UI hunt (2026-11-18): ? on an empty draft only toggled the keys, so no message could start with ?
        screen = self.screen()
        screen.key("?")
        self.assertEqual((screen.draft, screen.help), ("?", True))
        for ch in "why":
            screen.key(ch)
        self.assertEqual((screen.draft, screen.help), ("?why", False))
        for close in ("esc", "\r"):                    # only looking: closing the keys takes the ? too
            screen.draft, screen.cursor = "", 0
            screen.key("?")
            screen.escape() if close == "esc" else screen.key(close)
            self.assertEqual((screen.draft, screen.help, screen.running), ("", False, True), close)

    def test_the_cursor_after_a_full_row_starts_the_next_one(self):
        # UI hunt (2026-11-18): it sat on the row's last character, as if that were being replaced
        screen = self.screen()                       # 18 cells a row
        screen.draft, screen.cursor = "a" * 18, 18
        rows, cursor = screen.composer_lines(20)
        self.assertEqual((rows, cursor), (["a" * 18, ""], (1, 0)))
        screen.cursor = 17
        self.assertEqual(screen.composer_lines(20), (["a" * 18], (0, 17)))   # elsewhere: no extra row

    def test_up_and_down_move_through_a_wrapped_line_then_to_its_ends(self):
        screen = self.screen()                       # 18 cells a row: 40 characters wrap onto three rows
        screen.draft, screen.cursor = "a" * 40, 40
        screen.vertical(-1)
        self.assertEqual((screen.draft, screen.cursor), ("a" * 40, 22))
        screen.vertical(-1)
        self.assertEqual(screen.cursor, 4)
        screen.vertical(1)
        self.assertEqual(screen.cursor, 22)
        screen.vertical(-1)
        screen.vertical(-1)                           # past the top row: the start of the draft, not the history
        self.assertEqual((screen.draft, screen.cursor), ("a" * 40, 0))
        screen.vertical(-1)
        self.assertEqual((screen.draft, screen.cursor), ("a" * 40, 0))
        screen.cursor = 30
        screen.vertical(1)                            # past the bottom row: the very end
        self.assertEqual((screen.draft, screen.cursor), ("a" * 40, 40))
        screen = self.screen(width=1)                 # a terminal shrunk to one column: Up crashed the screen
        for draft in ("", "abc", "日本"):              # (playtest, #1941)
            for step in (-1, 1, -1):
                screen.draft, screen.cursor, screen.history_pos = draft, len(draft), None
                screen.vertical(step)
                self.assertTrue(0 <= screen.cursor <= len(screen.draft), (draft, step, screen.cursor))

    def test_up_on_an_empty_draft_recalls_and_down_walks_back(self):
        screen = self.screen()
        screen.vertical(-1)
        self.assertEqual(screen.draft, "old message")
        screen.vertical(-1)                           # recalled from an empty box: Up keeps walking back
        self.assertEqual(screen.draft, "old message")
        screen.vertical(1)
        self.assertEqual(screen.draft, "")

    def test_shift_up_and_down_walk_the_history_with_text_in_the_box(self):
        import curses
        screen = self.screen(width=80)
        screen.draft, screen.cursor = "half typed", 4
        screen.key(curses.KEY_SR)
        self.assertEqual((screen.draft, screen.cursor), ("old message", 11))
        screen.key(curses.KEY_SF)
        self.assertEqual((screen.draft, screen.cursor), ("half typed", 10))   # the draft comes back untouched

    def test_an_edited_recalled_entry_is_not_discarded_by_up(self):
        screen = self.screen(width=80)
        screen.history.append("newer")
        screen.vertical(-1)
        self.assertEqual(screen.draft, "newer")
        screen.cut(len(screen.draft) - 1, len(screen.draft))   # Backspace
        screen.cursor = len(screen.draft)
        screen.recall(-1)                             # browsing again starts afresh from this edit
        screen.recall(1)
        self.assertEqual(screen.draft, "newe")

    def typed(self, draft, cursor=None):
        screen = self.screen(width=80)
        screen.draft, screen.cursor = draft, len(draft) if cursor is None else cursor
        return screen

    def test_a_new_line_continues_a_numbered_list(self):
        for text, expected in (("4. four", "4. four\n5. "), ("9) nine", "9) nine\n10) "), ("  2. x", "  2. x\n  3. "),
                               ("hi\n7. x", "hi\n7. x\n8. ")):
            for press in (lambda s: s.key("\n"), lambda s: s.alt_keys()["\r"]()):    # Ctrl+J, Alt+Enter
                screen = self.typed(text)
                press(screen)
                self.assertEqual((screen.draft, screen.cursor), (expected, len(expected)), text)

    def test_a_new_line_continues_a_bullet_list_and_keeps_the_bullet(self):
        for bullet in ("-", "*", "\u2022"):
            screen = self.typed(f"  {bullet} item")
            screen.newline()
            self.assertEqual(screen.draft, f"  {bullet} item\n  {bullet} ")

    def test_a_lone_first_number_starts_a_list(self):
        for text, expected in (("1.", "1.\n2. "), ("1. ", "1. \n2. "), ("notes\n1)", "notes\n1)\n2) ")):   # #1113
            screen = self.typed(text)
            screen.newline()
            self.assertEqual((screen.draft, screen.cursor), (expected, len(expected)), text)

    def test_a_new_line_on_an_empty_item_ends_the_list(self):
        for text, expected in (("4. a\n5. ", "4. a\n"), ("- a\n  - ", "- a\n")):
            screen = self.typed(text)
            screen.newline()
            self.assertEqual((screen.draft, screen.cursor), (expected, len(expected)))

    def test_a_new_line_after_an_answer_starts_the_next_number(self):
        # the user, #6353: "1a", Shift+Enter, then the letter for 2
        for text, expected in (("1a", "1a\n2"), ("1b but bluer", "1b but bluer\n2"), ("1a\n2c", "1a\n2c\n3"),
                               ("notes\n1A.", "notes\n1A.\n2"), ("  1a", "  1a\n  2")):
            for press in (lambda s: s.key("\n"), lambda s: s.alt_keys()["\r"](), lambda s: s.newline()):
                screen = self.typed(text)
                press(screen)
                self.assertEqual((screen.draft, screen.cursor), (expected, len(expected)), text)
        screen = self.typed("1a")
        for keys in ("\n", "b", "\n", "c", "\n"):
            screen.newline() if keys == "\n" else screen.insert(keys)
        self.assertEqual(screen.draft, "1a\n2b\n3c\n4")
        for text, expected in (("1a\n2b", "1a\n2b\n3"), ("2b\n1a", "2b\n1a\n2"), ("notes\n1a\n2b\n3c", "notes\n1a\n2b\n3c\n4"),
                               ("1a\n2b\n1c\n2a", "1a\n2b\n1c\n2a\n3"),           # a second run (#6371)
                               ("4a", "4a\n5"), ("4a\n5b", "4a\n5b\n6"), ("/reply #9\n4a", "/reply #9\n4a\n5"),
                               ("4a\n5b with a note", "4a\n5b with a note\n6"),    # open questions from 4 (#6557)
                               ("1a\n3b", "1a\n3b\n4"), ("1a\nnotes\n2b", "1a\nnotes\n2b\n3"),   # a bare answer starts one
                               ("3d printing\n4a\n5b with a note", "3d printing\n4a\n5b with a note\n6"),   # #6566
                               ("3d printing\n4a\n5b", "3d printing\n4a\n5b\n6")):
            screen = self.typed(text)
            screen.newline()
            self.assertEqual(screen.draft, expected, text)

    def test_a_new_line_on_a_lone_next_number_ends_the_answers(self):
        screen = self.typed("1a\n2b\n3")
        screen.newline()
        self.assertEqual((screen.draft, screen.cursor), ("1a\n2b\n", 6))
        screen = self.typed("3d printing\n4a\n5b\n6")                       # the prose above isn't its start (#6566)
        screen.newline()
        self.assertEqual(screen.draft, "3d printing\n4a\n5b\n")

    def test_words_that_start_with_a_number_and_a_letter_are_not_answers(self):
        for text in ("3d printing", "1am", "1st", "12ab", "see 1a", "notes\n4d printing", "1a\nnotes\n3d printing",
                     "2b\n4d printing"):          # words after the answer need the run above them
            screen = self.typed(text)
            screen.newline()
            self.assertEqual(screen.draft, text + "\n", text)
        screen = self.typed("1a", cursor=1)                          # not at the end of the line
        screen.newline()
        self.assertEqual(screen.draft, "1\na")

    def test_a_new_line_elsewhere_is_plain(self):
        for text, cursor in (("4.5 apples", None), ("-5 degrees", None), ("*bold*", None), ("4. four", 1)):
            screen = self.typed(text, cursor)
            at = screen.cursor
            screen.newline()
            self.assertEqual(screen.draft, text[:at] + "\n" + text[at:], text)

    def test_pasted_lists_are_not_renumbered_and_enter_is_unchanged(self):
        screen = self.typed("4. four")
        screen.paste("\n5. five\n")
        self.assertEqual(screen.draft, "4. four\n5. five\n")
        screen = self.typed("4. four")
        screen.insert("\n")
        self.assertEqual(screen.draft, "4. four\n")

    def test_the_shift_enter_report_continues_the_list(self):
        screen = self.typed("4. four")
        screen.pasting = None
        screen.pending = ["\x1b", "[", "1", "3", ";", "2", "u"]
        screen.interacted = False
        screen.handle_pending()
        self.assertEqual(screen.draft, "4. four\n5. ")

    def test_find_asks_the_store_for_older_messages_only(self):
        from unittest import mock
        from agi import store
        screen = self.screen(width=80)
        screen.messages, screen.view, screen.found = [{"id": 900, "kind": "msg", "text": "recent"}], None, None
        asked = []
        with mock.patch.object(store, "search_messages", lambda *a, **k: asked.append((a, k)) or []), \
                mock.patch.object(screen, "set_highlight", create=True):
            screen.find("needle")
        self.assertEqual(asked, [(("needle",), {"limit": 1, "before_id": 900, "kind": "msg"})])
        self.assertIn("No older message", screen.notes[-1][0])

    def test_pasted_tabs_become_spaces_and_control_codes_go(self):
        screen = self.screen(width=80)
        screen.paste("a\tb\x07c\x1bd\ne")
        self.assertEqual(screen.draft, "a    bcd\ne")


class WhoTests(unittest.TestCase):
    """/who: a row per agent with how fast it was woken for and handled messages."""

    def screen(self, timings, mode=None, state="idle", todos=None):
        screen = ChipTests.screen(self)
        screen.presence, screen.messages, screen.claims = {"claude": {"state": state}}, [], {}
        screen.guard = {"mode": mode, "blocked": mode in ("paused", "wait")}
        screen.todo_list = todos
        return screen

    def patched(self, timings):
        from unittest import mock
        from agi import store
        return (mock.patch.object(store, "get_ack", lambda agent: 0),
                mock.patch.object(store, "wake_timing", lambda agent: timings.get(agent, {}), create=True))

    def rows(self, timings, mode=None, state="idle", todos=None, everything=False):
        """/who's list: one line per agent (T22848, 1a in #24262)."""
        from agi import store
        screen = self.screen(timings, mode, state, todos)
        first, second = self.patched(timings)
        with first, second:
            rows = screen.who()
        if everything:
            return rows
        return {agent: next(row for row in rows if row[0].startswith(f"● {agent.capitalize()}\t")) for agent in store.AGENTS}

    def drawer(self, agent, timings=None, mode=None, state="idle", todos=None):
        """One agent's settings, opened from its line."""
        screen = self.screen(timings or {}, mode, state, todos)
        first, second = self.patched(timings or {})
        with first, second:
            return [(row.text, row.kind) for row in screen.agent_rows(agent)]

    @staticmethod
    def todo(number, owner, title, is_next):
        return {"id": number, "owner": owner, "title": title, "is_next": is_next, "result": None}

    def test_one_line_per_agent_in_the_settled_words(self):
        # the user's 1a (#24262) with the glossary (#24292): state, then the model where AGI knows it (a client
        # chooses its own, said in its settings, so the line fits beside the side panel)
        rows = self.rows({})
        self.assertEqual(rows["claude"], ("● Claude\tlistening", "dim"))
        self.assertEqual(rows["codex"], ("● Codex\tnot joined", "dim"))   # never seen, no contact
        everything = self.rows({}, everything=True)
        self.assertEqual(len(everything), 3)                                  # two agents and you, nothing else
        self.assertTrue(everything[-1][0].startswith("● You\tcolour "))

    def test_each_agent_shows_its_explicit_next_or_that_none_is_set(self):
        # T9036 (#9101-#9102): the idle nudge wakes an agent only for its explicit Next; its settings show which
        todos = [self.todo(41, "claude", "Older one", False), self.todo(42, "claude", "Build the\n  thing", True),
                 self.todo(43, "codex", "Codex's own, not picked", False)]
        self.assertIn(("next: T42 Build the thing", "dim"), self.drawer("claude", todos=todos))
        self.assertIn(("no next set", "dim"), self.drawer("codex", todos=todos))

    def test_someone_elses_next_is_not_an_agents_own(self):
        todos = [self.todo(7, "codex", "Codex's pick", True)]
        self.assertIn(("no next set", "dim"), self.drawer("claude", todos=todos))
        self.assertIn(("next: T7 Codex's pick", "dim"), self.drawer("codex", todos=todos))

    def test_no_next_row_before_the_to_dos_have_loaded(self):
        rows = self.drawer("claude", todos=None)
        self.assertFalse([text for text, _ in rows if "next" in text], rows)      # unknown is not "none set"

    def test_each_agent_gets_its_last_and_slowest_times_in_its_settings(self):
        timings = {"claude": {"last": {"id": 1604, "wake_s": 2, "ack_s": 40},
                              "recent": [{"id": 1600, "wake_s": 1, "ack_s": 180}, {"id": 1604, "ack_s": 40}]}}
        self.assertEqual(self.drawer("claude", timings)[:2],
                         [("listening · 0 unread · spoke not yet", "dim"),
                          ("#1604 queued 2s, handled 40s · slowest of 2 3m", "dim")])
        self.assertEqual(self.rows(timings)["claude"], ("● Claude\tlistening", "dim"))   # not on the line

    def test_a_connection_problem_and_a_missed_wake_are_separate_signals(self):
        # Codex, #24513: a failed connection test made a handled #14 read "a wake was missed" and a queued #15 red
        from unittest import mock
        from agi import store
        from agi.ui import composer
        screen = self.screen({})
        screen.presence = {}
        cases = ((dict(last=dict(id=14, ack_s=4)), "● Test\tchecking…"),
                 (dict(oldest_unacked=dict(id=15, age=900, queued=True)), "● Test\tchecking…"),
                 (dict(oldest_unacked=dict(id=16, age=900, queued=False)), "● Test\tchecking… · #16 unhandled"))
        with mock.patch.object(store, "AGENTS", ("example",)), \
                mock.patch.object(composer.participants, "label", return_value="Test"):
            for timing, text in cases:
                facts = {"example": {"connection": ("delivery test failed", "error"), "timing": timing, "model": None,
                                     "access_brief": None, "acked": 0, "switches": {}}}
                with mock.patch.object(type(screen), "who_facts", lambda self, facts=facts: facts):
                    row = screen.who_rows()[0]
                self.assertEqual((row.text, row.kind), (text, "error"), timing)   # red for the connection only

    def test_secrets_show_by_name_only_and_only_when_granted(self):
        # T24527 (Codex, #24503): configured names, read-only; a bad grants file says so; none, no row
        from unittest import mock
        from agi import secret_run
        for found, shown in ((["github", "npm"], ("Secrets\tgithub, npm", "dim")), ([], None),
                             (ValueError("bad"), ("Secrets\tcan't read the grants file", "dim"))):
            effect = {"side_effect": found} if isinstance(found, Exception) else {"return_value": found}
            with mock.patch.object(secret_run, "configured_names", **effect):
                rows = [row for row in self.drawer("claude") if row[0].startswith("Secrets")]
            self.assertEqual(rows, [shown] if shown else [])

    def test_the_settings_rows_use_the_settled_words(self):
        texts = [text.split("\t")[0] for text, _ in self.drawer("claude")]
        for label in ("Notify on", "Messages", "Model", "Colour"):
            self.assertIn(label, texts)
        for old in ("Delivery", "Your messages"):
            self.assertNotIn(old, texts)

    def test_a_missed_wake_is_red_only_when_a_wake_was_due(self):
        missed = {"claude": {"oldest_unacked": {"id": 1610, "age": 360, "queued": False},
                             "last": {"id": 1604, "ack_s": 40}}}
        self.assertEqual(self.rows(missed)["claude"],
                         ("● Claude\tlistening · #1610 unhandled", "error"))
        self.assertIn(("your #1610 unhandled 6m, not queued", "error"), self.drawer("claude", missed))   # the detail
        self.assertEqual(self.rows(missed, mode="paused")["claude"][1], "dim")   # no wakes while paused
        self.assertEqual(self.rows(missed, state="working")["claude"][1], "dim")  # a turn holds wakes on purpose
        missed["claude"]["oldest_unacked"]["queued"] = True          # queued: it's busy, not lost
        self.assertEqual(self.rows(missed)["claude"][1], "dim")
        self.assertIn("6m, queued", self.drawer("claude", missed)[1][0])
        for age in (30, None):                                        # too recent, or the clock went backwards
            missed["claude"]["oldest_unacked"]["age"] = age
            self.assertIn("#1604 handled 40s", self.drawer("claude", missed)[1][0])


class JoinLeaveTests(unittest.TestCase):
    """/join, /leave and /unclaim (#5982, #6005, #6007): one command each, a yes/no where it moves or takes something."""

    def screen(self):
        screen = ChipTests.screen(self)
        screen.confirming = None
        screen.request_status = lambda: None
        screen.drafts, screen.view, screen.scroll, screen.unseen = None, None, 0, {}
        screen.selection = screen.todo_open = screen.todo_focus = screen.rail_focus = None
        return screen

    def run_command(self, screen, text):
        from unittest import mock
        with mock.patch.object(screen, "refresh_data", lambda *a, **k: None, create=True):
            screen.submit(text)

    def test_leave_and_join_call_the_membership_and_say_what_happened(self):
        from unittest import mock
        from agi import membership
        screen = self.screen()
        calls = []
        live = {"session": "s1", "joined": True, "reachable": True, "pending": None, "pending_reachable": False}
        with mock.patch.object(membership, "status", lambda agent: live), \
                mock.patch.object(membership, "leave", lambda agent: calls.append(("leave", agent))), \
                mock.patch.object(membership, "resume", lambda agent, session=None: calls.append(("resume", agent))):
            self.run_command(screen, "/leave claude")
            self.assertIn("Claude left · its claims stay", screen.notes[0][0])
            self.run_command(screen, "/join claude")
            self.assertIn("Claude joined", screen.notes[0][0])
        self.assertEqual(calls, [("leave", "claude"), ("resume", "claude")])

    def test_join_and_leave_route_to_the_configured_participant(self):
        from unittest import mock
        from agi import on_demand, store

        screen = self.screen()
        participant = mock.Mock()
        profiles = dict(store.agent_profiles(), reviewer=dict(provider="on-demand", label="Reviewer", colour="cyan"))
        with (mock.patch.object(store, "AGENTS", tuple(profiles)),
              mock.patch.object(store, "agent_profiles", return_value=profiles),
              mock.patch.object(on_demand, "Participant", return_value=participant) as profile):
            self.assertIn("/join reviewer", [item.draft for item in screen._argument_menu("/join", "rev")])
            self.run_command(screen, "/join reviewer")
            self.run_command(screen, "/leave reviewer")
        self.assertEqual(profile.call_args_list, [mock.call("reviewer"), mock.call("reviewer")])
        participant.resume.assert_called_once_with()
        participant.stop.assert_called_once_with()

    def test_join_without_a_live_session_says_how_to_start_one(self):
        from unittest import mock
        from agi import membership
        screen = self.screen()
        gone = {"session": "s1", "joined": False, "reachable": False, "pending": None, "pending_reachable": False}
        with mock.patch.object(membership, "status", lambda agent: gone), \
                mock.patch.object(membership, "resume", side_effect=AssertionError("must not resume")):
            self.run_command(screen, "/join claude")
        self.assertIn("No live Claude session", screen.notes[0][0])
        self.assertIn("--dangerously-load-development-channels server:agi", screen.notes[0][0])

    def test_a_waiting_session_moves_only_on_its_button_and_enter_alone_declines(self):
        from unittest import mock
        from agi import membership
        waiting = {"session": "s1", "joined": True, "reachable": True, "pending": "s2", "pending_reachable": True}
        # dangerous, so it starts on Cancel (T6712, #10950): Enter alone declines; Tab to "Move Claude", then Enter
        for key, expected in (("tab", ("resume", "s2")), ("\r", ("decline", "s2")), ("esc", ("decline", "s2"))):
            with self.subTest(key):
                screen, calls = self.screen(), []
                with mock.patch.object(membership, "status", lambda agent: waiting), \
                        mock.patch.object(membership, "resume",
                                          lambda agent, session=None: calls.append(("resume", session))), \
                        mock.patch.object(membership, "decline",
                                          lambda agent, session: calls.append(("decline", session))):
                    self.run_command(screen, "/join claude")
                    self.assertIn("move Claude there?", screen.notes[0][0])
                    self.assertEqual(screen.notes[1][0], "▸ Cancel ◂     Move Claude  ")
                    self.assertEqual(calls, [])                         # nothing moves before the answer
                    if key == "tab":
                        screen.key("\t")
                        self.assertIn("▸ Move Claude ◂", screen.notes[1][0])
                    screen.escape() if key == "esc" else screen.key("\r")
                self.assertEqual(calls, [expected])
                self.assertIsNone(screen.confirming)

    def test_unclaim_shows_the_exact_claim_and_releases_only_that_one(self):
        from unittest import mock
        from agi import store
        screen, released = self.screen(), []
        claim = {"claim_id": 812, "owner": "codex", "doing": "running the gate", "since": "now"}
        with mock.patch.object(store, "task_claim", lambda number: claim if number == 800 else None), \
                mock.patch.object(store, "release_task_claim", lambda number, claim_id: released.append((number, claim_id))):
            self.run_command(screen, "/unclaim #800")
            self.assertIn("Take #800 from codex (doing: running the gate)?", screen.notes[0][0])
            screen.key("\r")                                       # it starts on Cancel: Enter alone takes nothing
            self.assertEqual(released, [])
            self.run_command(screen, "/unclaim #800")
            screen.key("\t")                                       # to "Take #800", then Enter
            screen.key("\r")
            self.assertEqual(released, [(800, 812)])
            self.assertIn("#800 released from codex", screen.notes[0][0])
            self.run_command(screen, "/unclaim #801")
            self.assertIn("Nobody holds #801", screen.notes[0][0])
            self.run_command(screen, "/unclaim #800")
            screen.key("h")                                         # typing instead: the question goes
            screen.draft, screen.cursor = "", 0
            screen.key("\r")
            self.assertEqual(released, [(800, 812)])                # no second release

    def test_a_question_does_nothing_when_its_target_changed_while_it_was_open(self):
        # Codex (#10969): never act on a different item than the one asked about
        from unittest import mock
        from agi import store
        screen, released = self.screen(), []
        claim = {"owner": "codex", "doing": "running the gate", "id": 812}
        holder = {"now": claim}
        with mock.patch.object(store, "task_claim", lambda number: holder["now"]), \
                mock.patch.object(store, "release_task_claim", lambda number, claim_id: released.append(number)):
            self.run_command(screen, "/unclaim #800")
            holder["now"] = dict(claim, id=999, owner="claude")     # someone else claimed it meanwhile
            screen.key("\t")
            screen.key("\r")
        self.assertEqual(released, [])
        self.assertIn("changed while you were asked", screen.notes[0][0])

    def test_late_copy_check_does_not_replace_a_new_panel_or_reopen_a_closed_one(self):
        from unittest import mock
        from agi import store
        screen = self.screen()
        with mock.patch.object(store, "remove_message"), mock.patch.object(screen, "in_background") as job:
            screen.remove_now(10)
            screen.notes = []
            job.call_args.args[1]([])
            self.assertEqual(screen.notes, [])
            screen.remove_now(11)
            screen.show_read("other", "Other command", [("Keep reading", "dim")])
            job.call_args.args[1]([])
            self.assertEqual(screen.panel_state.kind, "other")
            self.assertEqual(screen.notes[1][0], "Keep reading")

    def test_remove_asks_with_the_message_then_removes_it_and_says_what_it_covered(self):
        # the user's 27c (#10606), T6551: removal for good, asked first; older backups named, never changed
        from unittest import mock
        from agi import backup, store
        screen, removed = self.screen(), []
        message = {"id": 900, "sender": "user", "kind": "msg", "text": "my password is hunter2", "attachments": []}
        notice = {"id": 950, "sender": "system", "kind": "system", "text": "Message #900 removed.", "removal_of": 900}
        with mock.patch.object(store, "read_messages", lambda after, limit: [message] if after == 899 else []), \
                mock.patch.object(store, "remove_message", lambda number: removed.append(number) or notice), \
                mock.patch.object(backup, "message_removal_copies",
                                  lambda number: {"matches": ["/x/agi-backup-2026-11-25.zip"], "unreadable": []}):
            self.run_command(screen, "/remove #900")
            self.assertIn("Remove #900 for good? user: my password is hunter2", screen.notes[0][0])
            self.assertEqual(removed, [])                            # nothing before the answer
            self.assertIn(("▸ Cancel ◂     Remove #900  ", "buttons"), [note[:2] for note in screen.notes], screen.notes)   # Cancel first (T6712)
            screen.key("\t")
            screen.key("\r")
            self.assertEqual(removed, [900])
            self.assertIn("Checking older backups…", screen.notes[1][0])
            import time
            for _ in range(100):                                     # the archive check runs off the keyboard
                if screen.take_background():
                    break
                time.sleep(0.01)
            rows = [note[0] for note in screen.notes]
            self.assertTrue(rows[1].startswith("Removed #900"))
            self.assertIn("agents' own logs", rows[-1])
            self.assertIn("Still in older backups: agi-backup-2026-11-25.zip · left as they are", rows)
            message.update(removed=True, text="(removed)")
            with mock.patch.object(screen, "in_background", lambda work, then: then(work())):
                self.run_command(screen, "/remove #900")
                self.assertEqual(removed, [900])
                self.assertFalse(screen.confirming)
                self.assertEqual([note[0] for note in screen.notes], rows)
            self.run_command(screen, "/remove #901")
            self.assertIn("#901 isn't a message", screen.notes[0][0])
        message.pop("removed")
        def incomplete(number):
            raise OSError("Message removal cleanup incomplete; retry recovery.")
        with mock.patch.object(store, "read_messages", lambda after, limit: [message] if after == 899 else []), \
                mock.patch.object(store, "remove_message", incomplete):
            self.run_command(screen, "/remove #900")
            screen.key("\t")
            screen.key("\r")
            self.assertIn("#900 removal didn't finish", screen.notes[0][0])        # not "not removed" (#10642)
            self.run_command(screen, "/remove #900")
            screen.escape()
            self.assertEqual(removed, [900])                         # Esc keeps it

    def test_a_removal_receipt_takes_the_words_off_an_open_screen(self):
        # T6551 (Codex, #10616): screens already showing the message drop its text, its reply previews and history
        from unittest import mock
        from agi import store
        import collections
        screen = self.screen()
        screen.messages, screen.by_id, screen.tasks, screen.refused = collections.deque(), {}, {}, False
        original = {"id": 900, "ts": "2026-11-29T05:00:00+01:00", "sender": "user", "kind": "msg",
                    "text": "my password is hunter2"}
        reply = {"id": 901, "ts": "2026-11-29T05:00:01+01:00", "sender": "claude", "kind": "msg",
                 "text": "↪ #900 don't post that", "reply_to": 900}
        screen._add(original)
        screen._add(reply)
        screen.cache[900], screen.cache[901] = "old block", "old block"
        self.assertIn("my password is hunter2", screen.history)
        tombstone = dict(original, text="(removed)", removed=True)
        receipt = {"id": 902, "ts": "2026-11-29T05:00:02+01:00", "sender": "system", "kind": "system",
                   "text": "Message #900 removed.", "removal_of": 900}
        with mock.patch.object(store, "read_messages", lambda after, limit: [tombstone] if after == 899 else []):
            screen._add(receipt)
        self.assertEqual(screen.by_id[900]["text"], "(removed)")
        self.assertNotIn("hunter2", " ".join(m["text"] for m in screen.messages))
        self.assertNotIn(900, screen.cache)
        self.assertNotIn(901, screen.cache)                           # its preview redraws
        self.assertNotIn("my password is hunter2", screen.history)

    def test_a_removal_reaches_a_jump_view_a_find_list_and_a_recalled_draft(self):
        # Codex, #10642: copies outside the chat's own list
        from unittest import mock
        from agi import store
        import collections
        screen = self.screen()
        screen.messages, screen.by_id, screen.tasks, screen.refused = collections.deque(), {}, {}, False
        old = {"id": 50, "ts": "2026-11-20T05:00:00+01:00", "sender": "user", "kind": "msg", "text": "secret words"}
        legacy = {"id": 51, "ts": "2026-11-20T05:00:01+01:00", "sender": "codex", "kind": "msg",
                  "text": "↪ #0050 noted"}                            # an old reply with only its prefix, zero-padded
        screen.view = [dict(old), dict(legacy)]                       # a jump's history view
        screen.jumped_from = [([dict(old)], None)]                    # and one Tab goes back to
        screen.cache[51] = "old block"
        screen.notes = [("#50 user 05:00 · secret words", "dim", None)]   # a /find list
        screen.history, screen.history_pos, screen.draft = ["secret words"], 0, "secret words"
        tombstone = dict(old, text="(removed)", removed=True)
        receipt = {"id": 99, "ts": "2026-11-29T05:00:02+01:00", "sender": "system", "kind": "system",
                   "text": "Message #50 removed.", "removal_of": 50}
        with mock.patch.object(store, "read_messages", lambda after, limit: [tombstone] if after == 49 else []):
            screen._add(receipt)
        self.assertEqual(screen.view[0]["text"], "(removed)")
        self.assertEqual(screen.jumped_from[0][0][0]["text"], "(removed)")
        self.assertNotIn(51, screen.cache)
        self.assertEqual(screen.notes[0][0], "#50 (removed)")
        self.assertEqual((screen.history, screen.draft), ([], ""))

    def test_a_removed_post_that_left_the_window_leaves_the_input_history(self):
        # Codex, #10649: the window keeps 1,000 messages; Up could still bring an older post back
        from unittest import mock
        from agi import store
        import collections
        screen = self.screen()
        screen.messages, screen.by_id, screen.tasks, screen.refused = collections.deque(), {}, {}, False
        screen._add({"id": 7, "ts": "2026-11-20T05:00:00+01:00", "sender": "user", "kind": "msg", "text": "old secret"})
        screen.messages.clear()
        screen.by_id.clear()                                          # evicted from the window
        receipt = {"id": 99, "ts": "2026-11-29T05:00:02+01:00", "sender": "system", "kind": "system",
                   "text": "Message #7 removed.", "removal_of": 7}
        with mock.patch.object(store, "read_messages", lambda after, limit: []):
            screen._add(receipt)
        self.assertNotIn("old secret", screen.history)

    def test_a_paste_goes_into_the_secret_field_not_the_draft(self):
        from unittest import mock
        from agi.ui import secrets
        screen, kept = self.screen(), []
        with mock.patch.object(secrets, "store", lambda name, value: kept.append((name, value))):
            self.run_command(screen, "/secret github")
            screen.paste("pa55word\n")                               # a trailing newline doesn't save it
            self.assertEqual((screen.draft, screen.secret["value"]), ("", "pa55word"))
            screen.pasted(("text", "more"), None)                     # a clipboard read finishing late
            self.assertEqual(screen.draft, "")
            screen.key("\r")
        self.assertEqual(kept, [("github", "pa55wordmore")])

    def test_the_masked_field_closes_on_esc_or_ctrl_c_and_eats_its_mouse_packets(self):
        # Codex's Fable-assisted audit (T11065): Esc and Ctrl+C left the field open; a wheel there acted later
        import collections
        import curses
        from unittest import mock
        from agi.ui import secrets
        screen, kept = self.screen(), []
        screen.mouse_events = collections.deque()
        with mock.patch.object(secrets, "store", lambda name, value: kept.append((name, value))):
            for close in (lambda: screen.escape(), lambda: screen.key("\x03")):
                self.run_command(screen, "/secret github")
                screen.key("a")
                close()
                self.assertIsNone(screen.secret)
            self.run_command(screen, "/secret github")
            screen.mouse_events.append((0, 1, 1, 0, curses.BUTTON4_PRESSED))   # a wheel while the field is open
            screen.key(curses.KEY_MOUSE)
            self.assertEqual(len(screen.mouse_events), 0)          # taken with its key, not left to act later
            screen.escape()
        self.assertEqual(kept, [])

    def test_a_recalled_slash_command_doesnt_open_its_menu(self):
        # the user (#11059): Up recalled /who, then Up and Down worked the command menu instead of the history
        screen = self.screen()
        screen.history = ["hello there", "/who"]
        screen.draft, screen.history_pos = "/who", 1
        self.assertEqual(screen.menu(), [])
        screen.history_pos = None                                   # typed fresh, the menu opens as before
        self.assertTrue(screen.menu())

    def test_ctrl_delete_removes_the_next_word_and_plain_delete_one_character(self):
        import curses
        from agi.ui.keys import DELETE_WORD
        screen = self.screen()
        screen.draft, screen.cursor = "foo bar baz", 4
        screen.key(DELETE_WORD)
        self.assertEqual((screen.draft, screen.cursor), ("foo  baz", 4))
        screen.key(DELETE_WORD)                                   # spaces first, then the word after them
        self.assertEqual((screen.draft, screen.cursor), ("foo ", 4))
        screen.draft, screen.cursor = "foo bar", 4
        screen.key(curses.KEY_DC)
        self.assertEqual(screen.draft, "foo ar")

    def test_secret_goes_to_the_keyring_never_to_the_draft_history_or_screen(self):
        # the user's 27c (#10606), T6551: a password typed into AGI goes straight to the keyring
        from unittest import mock
        from agi.ui import secrets
        screen, kept = self.screen(), []
        with mock.patch.object(secrets, "store", lambda name, value: kept.append((name, value))):
            self.run_command(screen, "/secret github")
            for ch in "hunter2x":
                screen.key(ch)
            screen.key("\x7f")                                      # Backspace
            rows, _ = screen.composer_lines(60)
            self.assertEqual(rows, ["secret github: •••••••"])       # dots only
            self.assertEqual(screen.draft, "")
            screen.key("\r")
            self.assertEqual(kept, [("github", "hunter2")])
            self.assertIsNone(screen.secret)
            self.assertIn("Saved github to your login keyring", screen.notes[0][0])
            self.assertFalse(any("hunter2" in text for text in screen.history))
            self.run_command(screen, "/secret other")
            screen.key("a")
            screen.key("\x1b")                                      # Esc: nothing kept
            self.assertEqual(kept, [("github", "hunter2")])
            self.assertIsNone(screen.secret)
            self.run_command(screen, "/secret bad name")
            self.assertIn("Usage: /secret NAME", screen.notes[0][0])

    def test_secrets_lists_names_only_replaces_on_enter_and_removes_after_asking(self):
        # T23745, the user's #23739: a safer way to see and manage saved secrets, values never shown
        import curses
        from unittest import mock
        from agi.ui import secrets
        saved, read = {"github": "hunter2", "ollama": "sk-1234"}, []
        screen = self.screen()
        with mock.patch.object(secrets, "names", lambda: sorted(saved)), \
                mock.patch.object(secrets, "store", lambda name, value: saved.__setitem__(name, value)), \
                mock.patch.object(secrets, "forget", lambda name: saved.pop(name)):
            self.run_command(screen, "/secrets")
            text = " ".join(note[0] for note in screen.notes)
            self.assertIn("github", text)
            self.assertIn("ollama", text)
            self.assertNotIn("hunter2", text)
            self.assertNotIn("sk-1234", text)
            self.assertEqual(screen.panel_state.chosen, ("secret", "github"))
            screen.key(curses.KEY_DOWN)
            self.assertEqual(screen.panel_state.chosen, ("secret", "ollama"))
            screen.key("\r")                                       # Enter: the masked field for its new value
            self.assertEqual(screen.secret, {"name": "ollama", "value": ""})
            for ch in "sk-5678":
                screen.key(ch)
            screen.key("\r")
            self.assertEqual(saved["ollama"], "sk-5678")
            self.run_command(screen, "/secrets")
            screen.key(curses.KEY_DC)                               # Delete asks first, Cancel focused
            self.assertTrue(screen.confirming)
            self.assertIn("Remove github", " ".join(note[0] for note in screen.notes))
            screen.key("\r")                                       # Enter on Cancel: kept
            self.assertIn("github", saved)
            self.assertEqual(screen.panel_state.kind, "secrets")
            screen.key(curses.KEY_DC)
            screen.answer(True)
            self.assertNotIn("github", saved)
            self.assertEqual(screen.panel_state.kind, "secrets")
            self.assertIn("Removed github", screen.panel_state.note)
            saved.clear()
            self.run_command(screen, "/secrets")
            self.assertIn("No saved secrets yet", " ".join(note[0] for note in screen.notes))
            # Codex, #23930: names AGI never saves, put there by another program, are listed but never acted on
            saved.update({"example --forget": "x", "two words": "y"})
            self.run_command(screen, "/secrets")
            self.assertIn("not a name AGI saves", " ".join(note[0] for note in screen.notes))
            self.assertIsNone(screen.panel_state.chosen)
            for key in ("\r", curses.KEY_DC):
                screen.key(key)
                self.assertIsNone(screen.secret)
                self.assertFalse(screen.confirming)
            self.assertEqual(sorted(saved), ["example --forget", "two words"])
            screen.secret_replace(("secret", "two words"))
            screen.secret_forget(("secret", "example --forget"))
            self.assertIsNone(screen.secret)
            self.assertEqual(sorted(saved), ["example --forget", "two words"])

    def test_the_sidebar_says_left_apart_from_away_and_shows_a_waiting_session(self):
        import sys
        sys.path.insert(0, str(ROOT))
        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.claims, screen.attr = {}, {"claude": 0, "codex": 0, "dim": 0}
        member = {"session": "s1", "joined": False, "pending": None, "pending_reachable": False}
        screen.presence = {"claude": {"state": "idle", "reachable": True, "member": member}, "codex": {}}
        self.assertEqual(screen.activity(80)[0][0], "○ claude not joined · /join claude")
        self.assertEqual(screen.activity(80)[1][0], "○ codex not joined")
        member.update(joined=True, pending="s2", pending_reachable=True, reachable=True)
        self.assertEqual(screen.activity(80)[0][0], "○ claude listening · another session wants to join: /join claude")
        member.update(reachable=False, pending=None)                    # joined, connection gone (#6130)
        screen.presence["claude"]["reachable"] = False
        self.assertEqual(screen.activity(80)[0][0], "○ claude joined · no contact yet · /who")   # joined, never in touch: not "not joined"

    def test_one_state_word_for_live_sessions_and_runner_participants(self):
        # Gemini and OpenCode showed "away" in the row and "unknown" in /who while listening (#23502, #23522):
        # both read participant_state, and a runner participant's state comes from its runner, not a session lease
        import sys
        sys.path.insert(0, str(ROOT))
        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.claims, screen.attr = {}, {"claude": 0, "codex": 0, "dim": 0, "error": 0}
        joined = {"session": "s1", "joined": True, "reachable": True, "delivery_paused": False}
        listening = {"enabled": True, "status": "listening", "error": "", "alive": True}
        cases = [
            ("a clean participant after its first turn", {"state": "unknown", "reachable": False,
                                                          "member": joined, "runner": listening}, "idle"),
            ("its own turn", {"state": "working", "member": joined, "runner": listening}, "working"),
            ("a stopped runner with a still-fresh contact", {"state": "unknown", "member": joined,
                                                              "runner": dict(listening, alive=False)}, "stopped"),
            ("switched off", {"member": joined, "runner": dict(listening, enabled=False)}, "stopped"),
            ("a failed wake", {"member": joined, "runner": dict(listening, status="error")}, "error"),
            ("paused delivery", {"member": dict(joined, delivery_paused=True), "runner": listening}, "paused"),
            ("left by choice", {"member": dict(joined, joined=False), "runner": listening}, "left"),
            ("lock unreadable, contact fresh", {"member": joined, "runner": dict(listening, alive=None)}, "idle"),
            ("lock unreadable, contact stale", {"member": dict(joined, reachable=False),
                                                "runner": dict(listening, alive=None)}, "away"),
            ("a live session between turns", {"state": "idle", "reachable": True, "member": joined}, "idle"),
            ("a live session whose lease ran out", {"state": "unknown", "reachable": True, "member": joined}, "idle"),
            ("a live session, connection gone", {"state": "unknown", "reachable": False,
                                                 "member": dict(joined, reachable=False)}, "connection stopped"),
            ("never seen", {}, "away"),
        ]
        for name, info, word in cases:
            with self.subTest(name):
                screen.presence = {"gemini": info}
                self.assertEqual(screen.participant_state("gemini"), word)
        screen.presence = {"claude": {"state": "unknown", "reachable": False, "member": joined, "runner": listening},
                           "codex": {"member": joined, "runner": dict(listening, alive=False)}}
        self.assertEqual([part[0] for part in screen.activity(80)], ["○ claude listening", "○ codex not running · /who"])
        # Codex's edges (#23538): one "waiting" for both surfaces, and a confirmed stop or departure wins over a
        # working lease that hasn't run out
        screen.claims = {"task:3": "claude"}
        screen.presence = {"claude": {"member": joined, "runner": listening}, "codex": {}}
        self.assertEqual(screen.participant_state("claude"), "waiting")
        self.assertEqual(screen.activity(80)[0][0], "○ claude listening · #3")
        screen.claims = {"task:3": "claude", "task:\u00b2": "codex"}     # an expired native lease, and a file claim
        screen.presence = {"claude": {"state": "unknown", "reachable": True, "member": joined},   # named "task:²"
                           "codex": {"member": joined, "runner": listening}}
        self.assertEqual([screen.participant_state(agent) for agent in ("claude", "codex")], ["waiting", "idle"])
        self.assertEqual([part[0] for part in screen.activity(80)], ["○ claude listening · #3", "○ codex listening"])
        screen.claims = {}
        for name, info, word in [
                ("a dead runner's old working lease", {"state": "working", "member": joined,
                                                       "runner": dict(listening, alive=False)}, "stopped"),
                ("left by choice during a lease", {"state": "working", "member": dict(joined, joined=False),
                                                   "runner": listening}, "left"),
                ("a live session left during a lease", {"state": "working", "member": dict(joined, joined=False)},
                 "left")]:
            with self.subTest(name):
                screen.presence = {"gemini": info}
                self.assertEqual(screen.participant_state("gemini"), word)


class QuestionCountTests(unittest.TestCase):
    """T23638: marked questions that wait on the user count once, beside the user's to-dos, in /todo, the rail and
    the line left on quit, from the store's decision records (Codex, #23720, #23727)."""

    def record(self, number, choices=("1a", "1b"), selections=None, review=None, tracked=True, closure=None):
        return {"question_id": number, "project": "AGI", "choices": list(choices), "selections": selections or {},
                "review_answer_id": review, "tracked": tracked, "asker": "claude", "revision": number + 1,
                "closure": closure}

    def screen(self, questions, todos=()):
        import sys
        sys.path.insert(0, str(ROOT))
        from agi import ui
        from agi.ui import app
        screen = ui.Screen.__new__(ui.Screen)
        screen.questions = app.open_questions(questions)
        screen.todo_all = list(todos)
        screen.todo_list = [todo for todo in todos if todo.get("result") is None]
        screen.attr = {"user": 7, "dim": 0}
        return screen

    def test_only_tracked_open_unclosed_questions_count(self):
        records = [
            self.record(10),                                                         # nothing answered: counts
            self.record(11, ("1a", "1b", "2a", "2b"), {"1": {"letter": "a"}}),      # 2 still open: counts
            self.record(12, selections={"1": {"letter": "b"}}),                     # answered: no
            self.record(13, selections={"1": {"letter": "a"}}, review=14),          # an unclear reply: counts
            self.record(15, tracked=False),                                         # before tracking: no
            self.record(16, closure={"actor": "user", "reason": "withdrawn", "reference_id": None, "id": 17}),
        ]
        screen = self.screen(records)
        self.assertEqual([q["question_id"] for q in screen.open_questions()], [10, 11, 13])
        self.assertEqual([q["missing"] for q in screen.open_questions()], [["1"], ["2"], []])
        self.assertEqual(screen.needs_you(), 3)

    def test_a_to_do_asked_by_a_question_stands_for_it(self):
        # counted once, as the to-do; back with an agent or closed, it leaves the user's count (Codex, #23720)
        todo = {"id": 50, "title": "Pick a quit screen", "next_actor": "user", "owner": "claude", "asked_id": 10,
                "result": None, "created_at": "2026-12-12T08:00:00+01:00"}
        self.assertEqual(self.screen([self.record(10)], [todo]).needs_you(), 1)
        self.assertEqual(self.screen([self.record(10)], [dict(todo, next_actor="claude")]).needs_you(), 0)
        self.assertEqual(self.screen([self.record(10)], [dict(todo, result="done")]).needs_you(), 0)

    def test_the_rail_and_todo_show_questions_and_ctrl_d_closes_one(self):
        from unittest import mock
        from agi import store
        screen = self.screen([self.record(10)])
        screen.attr = collections.defaultdict(int, {"user": 7, "dim": 0})
        self.assertIn("needs you 1", [row[0] for row in screen.rail_todo()])
        screen.todo_filter, screen.todo_lines, screen.todo_open, screen.todo_focus = None, {}, None, None
        entries = screen.todo_entries()
        self.assertEqual(entries[0][0], "Needs you · 1")
        self.assertTrue(entries[1][0].startswith("  #10 AGI · 1 to answer\tasked by claude"), entries)
        screen.todo_focus, screen.background_reads = -10, False
        with mock.patch.object(store, "close_decision", create=True) as close:
            self.assertTrue(screen.todo_key("\x04"))
        close.assert_called_once_with(store.USER, 10, revision=11, reason="withdrawn")
        self.assertEqual(screen.needs_you(), 0)
        screen.questions = screen.questions or []
        with mock.patch.object(screen, "go_to") as go, mock.patch.object(screen, "leave_todo"):
            screen.questions = self.screen([self.record(10)]).questions
            screen.todo_focus = -10
            self.assertTrue(screen.todo_key("\r"))
        go.assert_called_once_with(10)

class CatchUpAndFindTests(unittest.TestCase):
    """/catchup and /find's list (#6052, #6054): records only, links to open, and nothing marked read."""

    def screen(self):
        screen = JoinLeaveTests.screen(self)
        screen.new_after, screen.marked, screen.found = 100, 100, None
        return screen

    def test_catchup_lists_what_waits_for_you_then_the_rest_and_counts_other_unread(self):
        from unittest import mock
        from agi import history_view
        screen = self.screen()
        view = {"waiting": [{"kind": "decision", "id": 120, "text": "**1a** or 1b?"},
                            {"kind": "todo", "id": 115, "text": "Check the release"}],
                "finished": [{"kind": "task", "id": 110, "text": "Site merged"}],
                "active": [], "other_unread": 41}
        asked = []
        with mock.patch.object(history_view, "catch_up", lambda after: asked.append(after) or view):
            JoinLeaveTests.run_command(self, screen, "/catchup")
        rows = [row[0] for row in screen.notes]
        self.assertEqual(asked, [100])                                  # from your read marker
        self.assertEqual(rows[1], "Waiting for you (2)")
        self.assertIn("  #120 · 1a or 1b?", rows)                       # markup stripped, a link to open
        self.assertIn("  T115 · Check the release", rows)
        self.assertIn("Finished (1)", rows)
        self.assertNotIn("In hand (0)", rows)                           # empty groups aren't shown
        self.assertEqual(rows[-1], "41 other unread messages stay unread below the new line.")
        self.assertEqual(screen.marked, 100)                            # reading it marks nothing read
        self.assertEqual(rows[screen.pick], "  #120 · 1a or 1b?")         # the first link is chosen at once
        opened = []
        screen.open_todo, screen.go_to = (lambda n: opened.append(("todo", n))), (lambda n: opened.append(("msg", n)))
        screen.interacted = False
        screen.key(curses_key("KEY_DOWN"))
        screen.key("\r")
        self.assertEqual(opened, [("todo", 115)])                       # ↓ then Enter opens T115
        self.assertFalse(screen.interacted)                             # the list's keys aren't reading (#6096)

    def test_find_from_a_sender_lists_without_jumping(self):
        from unittest import mock
        from agi import history_view
        screen = self.screen()
        hits = {"messages": [{"id": 90, "sender": "codex", "ts": "2026-11-22T11:25:00+01:00", "text": "the needle"}],
                "more": False}
        with mock.patch.object(history_view, "find", lambda query, before=None, limit=8: hits), \
                mock.patch.object(screen, "find", side_effect=AssertionError("no jump with from:"), create=True):
            JoinLeaveTests.run_command(self, screen, "/find needle from:codex")
        self.assertIn("#90 codex 11:25 · the needle", [row[0] for row in screen.notes])
        # #6103: the from: list saves your place, so Tab after opening a hit comes back here
        self.assertEqual(screen.jumped_from[-1], (None, None))
        screen.go_to = lambda number: screen.jumped_from.append(("hit", number))
        screen.key("\r")
        self.assertEqual(screen.jumped_from[-1], (None, None))

    def test_the_place_is_the_one_before_the_command_menu_took_a_row(self):
        # Codex's split-keystroke run (#6116): top #24 before typing, #25 once the / menu opened, #25 after Tab
        screen = self.screen()
        screen.view, screen.scroll, screen.row_owners, screen.draft = None, 6, [24, 24, 25], ""
        screen.key("/")                                                 # the command starts here
        screen.row_owners = [25, 25, 26]                                # the menu took a row of the chat
        screen.keep_place()
        self.assertEqual(screen.jumped_from[-1], (None, 24))
        self.assertIsNone(screen.command_place)                         # used once

    def test_tab_back_to_the_latest_is_not_reading(self):
        # Codex (#6103): Tab from a catch-up hit back to the live bottom moved the read marker
        screen = self.screen()
        screen.jumped_from, screen.view, screen.interacted = [(None, None)], None, True
        screen.jump_to = lambda *a: False
        screen.go_back()
        self.assertFalse(screen.interacted)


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
        screen = JoinLeaveTests.screen(self)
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
                screen, added = JoinLeaveTests.screen(self), []
                screen.board_kind, screen.todo_focus = "todo", None
                screen.draft, screen.cursor, screen.chips = "half done", 9, {}
                screen.notes = screen.board = [("No to-dos yet.", "dim", None)]
                screen.key("\x01")
                screen.draft = "/todo add water the plants 2h"
                with mock.patch.object(store, "add_personal_todo",
                                       lambda title, *, name, due_at=None: added.append(title) or {"id": 9}):
                    JoinLeaveTests.run_command(self, screen, screen.draft)
                    screen.escape() if answer == "esc" else screen.key("\r")
                self.assertEqual(added, ["water the plants"] if answer == "\r" else [])
                self.assertEqual(screen.draft, "half done")             # back in the box

    def test_quick_add_keeps_long_titles_and_date_errors_keep_examples(self):
        from unittest import mock
        from agi import store
        screen = JoinLeaveTests.screen(self)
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
        screen, added = JoinLeaveTests.screen(self), []
        with mock.patch.object(store, "add_personal_todo",
                               lambda title, *, name, due_at=None: added.append((title, due_at, name)) or {"id": 7001}):
            JoinLeaveTests.run_command(self, screen, "/todo add water the plants 2h")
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


class UpdateAndBackupTests(unittest.TestCase):
    """/update and /backup (#6039, #6041): checked off the keyboard, asked before anything changes, the restart
    only after the screen closes cleanly."""

    def screen(self):
        screen = JoinLeaveTests.screen(self)
        # the thread's work done at once, its result left for the main loop to take, as in the app
        screen.in_background = lambda work, then: setattr(screen, "background",
                                                          (screen.background or []) + [(then, self.attempt(work))])
        return screen

    def settle(self, screen):
        while screen.take_background():
            pass

    @staticmethod
    def attempt(work):
        try:
            return work()
        except Exception as error:
            return error

    def test_an_update_shows_whats_new_asks_installs_then_asks_to_restart(self):
        from types import SimpleNamespace
        from unittest import mock
        from agi import installation
        screen, applied = self.screen(), []
        offer = SimpleNamespace(version="0.1.0-alpha.5")
        with mock.patch.object(installation, "check_update", lambda: offer), \
                mock.patch.object(installation, "update_notes", lambda release: "- Join and leave\n- /catchup"), \
                mock.patch.object(installation, "apply_update",
                                  lambda release: applied.append(release.version) or "/home/x/.local/bin/agi"):
            JoinLeaveTests.run_command(self, screen, "/update")
            self.settle(screen)
            rows = [row[0] for row in screen.notes]
            self.assertEqual(rows[0], "AGI 0.1.0-alpha.5 is out · what's new:")
            self.assertIn("  - Join and leave", rows)
            self.assertIn("Install AGI 0.1.0-alpha.5?", rows[-2])
            self.assertEqual(applied, [])                               # nothing before the yes
            screen.key("\r")
            screen.draft = "Written while installing"
            screen.cursor = len(screen.draft)
            self.settle(screen)
            self.assertEqual(applied, ["0.1.0-alpha.5"])
            self.assertIn("Restart now?", screen.notes[-2][0])
            self.assertTrue(screen.running)
            self.assertFalse(screen.key("\r"))
        self.assertEqual((screen.restart_with, screen.running), ("/home/x/.local/bin/agi", False))
        self.assertEqual(screen.draft, "Written while installing")

    def test_no_update_and_a_failed_check_say_so(self):
        from unittest import mock
        from agi import installation
        screen = self.screen()
        with mock.patch.object(installation, "check_update", lambda: None):
            JoinLeaveTests.run_command(self, screen, "/update")
            self.settle(screen)
        self.assertIn("is the newest release", screen.notes[0][0])
        with mock.patch.object(installation, "check_update", side_effect=ValueError("GitHub unreachable")):
            JoinLeaveTests.run_command(self, screen, "/update")
            self.settle(screen)
        self.assertIn("Couldn't check for an update: GitHub unreachable", screen.notes[0][0])

    def test_backup_says_where_the_zip_went(self):
        from unittest import mock
        from agi import backup
        screen = self.screen()
        with mock.patch.object(backup, "create", lambda: "/home/x/.local/state/agi-backups/agi-20261122.zip"):
            JoinLeaveTests.run_command(self, screen, "/backup")
            self.settle(screen)
        self.assertIn("Backup saved · agi-20261122.zip · in", screen.notes[0][0])


class NotifyAndImageSupportTests(unittest.TestCase):
    """A notification says why it rang (#6057-#6059); a missing GTK for Python is told once, not as "not an image"."""

    def screen(self, *records):
        screen = SelectionTests.screen(self, *records)
        screen.notify_on = True
        screen.notified = []
        screen.desktop = type("Desktop", (), {"notify": lambda me, title, body, message:
                                              screen.notified.append((title, body, message["id"]))})()
        return screen

    def test_a_reply_and_a_mention_have_different_titles(self):
        screen = self.screen(("user", "question"), ("codex", "elsewhere"), ("codex", "answer"), ("codex", "hey @user"))
        screen.messages[2]["reply_to"] = 1
        screen.messages[1]["reply_to"] = 2          # a reply to an agent's message is neither
        screen.desktop_notify([screen.by_id[3]])
        screen.desktop_notify([screen.by_id[4]])
        screen.desktop_notify([screen.by_id[3], screen.by_id[4]])
        self.assertEqual([title for title, _, _ in screen.notified],
                         ["codex replied to you", "codex mentioned you", "codex mentioned you (+1 more)"])
        self.assertEqual(screen.why_addressed(screen.by_id[3]), "answers your message")
        self.assertIsNone(screen.why_addressed(screen.by_id[2]))

    def helper_exit(self, hide):
        import subprocess
        import sys
        code = ("import sys; sys.modules.update(dict.fromkeys(%r)); sys.argv=['x','file','/nonexistent']; "
                "import runpy; runpy.run_module('agi.ui.pixbuf', run_name='__main__')" % hide)
        return subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True).returncode

    def test_the_helper_exits_with_its_own_code_only_when_gi_is_missing(self):
        from agi.ui import pixbuf
        self.assertEqual(self.helper_exit(["gi"]), pixbuf.NO_GTK)
        self.assertEqual(self.helper_exit([]), 0 if self.has_gi() else pixbuf.NO_GTK)   # gi there: no image is not NO_GTK

    @staticmethod
    def has_gi():
        try:
            import gi
            gi.require_version("GdkPixbuf", "2.0")
            return True
        except (ImportError, ValueError):
            return False

    def test_load_gtk_and_the_callers_raise_image_support_missing(self):
        import subprocess
        from unittest import mock
        from agi.ui import clipboard, pixbuf
        with mock.patch.dict("sys.modules", {"gi": None}):
            with self.assertRaises(pixbuf.ImageSupportMissing):
                pixbuf.load_gtk(("Gdk", "3.0"))
        done = lambda code: subprocess.CompletedProcess([], code, b"", b"")
        with mock.patch.object(subprocess, "run", lambda *a, **k: done(pixbuf.NO_GTK)):
            with self.assertRaises(pixbuf.ImageSupportMissing):
                pixbuf.file_png("x.png")
            with self.assertRaises(pixbuf.ImageSupportMissing):
                clipboard.read()
        with mock.patch.object(subprocess, "run", lambda *a, **k: done(1)):
            self.assertIsNone(pixbuf.file_png("x.png"))
            self.assertIsNone(clipboard.read())

    def test_the_note_appears_once_and_not_for_other_failures(self):
        import queue
        from agi.ui import pixbuf
        screen = SelectionTests.screen(self)
        screen.writer = type("Writer", (), {"done": queue.Queue()})()
        screen.attaching = 2
        screen.writer.done.put(("attach", None, ValueError("a.png couldn't be read as an image")))
        screen.apply_writes()
        self.assertEqual([note[0] for note in screen.notes], ["Not attached · a.png couldn't be read as an image"])
        screen.writer.done.put(("clipboard", None, None))
        screen.apply_writes()
        self.assertEqual([note[0] for note in screen.notes][-1], "The clipboard is empty")
        # Codex (#6145): Ctrl+V gets the clipboard note (any clipboard, text too), a dropped picture the picture note,
        # each once per run
        shown = []
        for kind in ("clipboard", "attach", "clipboard", "attach"):
            screen.notes.clear()
            screen.writer.done.put((kind, None, pixbuf.ImageSupportMissing()))
            screen.apply_writes()
            shown += [note[0] for note in screen.notes]
        self.assertEqual(shown, [pixbuf.CLIPBOARD_NOTE, pixbuf.MISSING_NOTE])
        self.assertEqual(screen.attaching, 0)


class SettingsTests(unittest.TestCase):
    """/settings (#6043): what's set now, ↑↓ and Enter change it at once, the chat folder shown, the commands kept."""

    # Enter saves the preferences, posting and start at login are their own questions, Esc never drops silently
    def settings_screen(self, saved, state, entry=None):
        from unittest import mock
        from agi import startup, ui_state
        from agi.ui import sound
        screen = JoinLeaveTests.screen(self)
        screen.mouse, screen.guard = True, {"mode": "normal"}
        screen.set_mouse = lambda on: setattr(screen, "mouse", on)

        def remember(changes, expected):     # the store's compare-and-write, in memory
            moved = {name: saved[name] for name in changes if saved[name] != expected.get(name)}
            if moved:
                raise ui_state.SettingsChanged(moved)
            saved.update(changes)
            return dict(saved)

        def sound_if(expected, value):
            if state["sound"] != expected:
                raise ValueError(f"changed elsewhere to {state['sound']}")
            state["sound"] = value
        entry = entry if entry is not None else {"enabled": False}
        patches = [mock.patch.object(ui_state, "user_settings", lambda: dict(saved)),
                   mock.patch.object(ui_state, "set_user_settings", remember),
                   mock.patch.object(sound, "mode", lambda: state["sound"]),
                   mock.patch.object(sound, "set_mode_if", sound_if),
                   mock.patch.object(startup, "status", lambda: dict(entry))]
        return screen, patches

    def test_arrows_stage_a_setting_and_enter_saves_them_all(self):
        import contextlib
        saved = {"notifications": True, "mouse": True, "keep_agents_working": True, "idle_reminder": True}
        state = {"sound": "away"}
        screen, patches = self.settings_screen(saved, state)
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            JoinLeaveTests.run_command(self, screen, "/settings")
            panel = screen.panel_state
            self.assertEqual(panel.chosen, "sound")
            self.assertIn("Sound when you're mentioned\taway", [row[0] for row in screen.notes])
            screen.key(curses_key("KEY_RIGHT"))
            self.assertIn("Sound when you're mentioned\taway → always", [row[0] for row in screen.notes])
            self.assertEqual(state["sound"], "away")                     # staged, nothing written
            screen.key(curses_key("KEY_DOWN"))
            screen.key(curses_key("KEY_DOWN"))
            self.assertEqual(panel.chosen, "mouse")
            screen.key(curses_key("KEY_LEFT"))
            self.assertEqual(saved["mouse"], True)
            self.assertIn("Enter saves 2 changes", screen.notes[0][0])
            screen.key(curses_key("KEY_UP"))
            screen.key(curses_key("KEY_RIGHT"))                          # notifications staged off...
            saved["notifications"] = False                               # ...and turned off elsewhere meanwhile
            screen.show_settings(panel.chosen)
            self.assertNotIn("notifications", screen.settings_pending)   # nothing stale is kept
            screen.key("\r")
            self.assertEqual((state["sound"], saved["mouse"], screen.mouse), ("always", False, False))
            self.assertIn("Saved 2 changes", screen.notes[-1][0])
            self.assertEqual(panel.chosen, "notifications")              # still on its row

    def test_theme_and_side_panel_are_settings_that_apply_when_saved(self):
        # T22721 (Codex, #22722): your palette and the side panel, saved with the other preferences
        import contextlib
        from unittest import mock
        saved = {"notifications": True, "mouse": True, "keep_agents_working": True, "idle_reminder": True,
                 "theme": "auto", "side_panel": "auto"}
        screen, patches = self.settings_screen(saved, {"sound": "away"})
        drawn = []
        screen._colors = lambda look=None: drawn.append(os.environ.get("AGI_THEME"))
        with contextlib.ExitStack() as stack, mock.patch.dict(os.environ, {"AGI_DETECTED_THEME": "dark",
                                                                           "AGI_THEME": "dark"}):
            os.environ.pop("NO_COLOR", None)
            for patch in patches:
                stack.enter_context(patch)
            JoinLeaveTests.run_command(self, screen, "/settings")
            text = " ".join(note[0] for note in screen.notes)
            self.assertIn("auto (dark here)", text)
            self.assertIn("Side panel\twhen there's room", text)
            screen.panel_state.chosen = "theme"
            screen.key(curses_key("KEY_RIGHT"))                          # auto → dark background
            screen.key(curses_key("KEY_RIGHT"))                          # → light background, staged
            screen.panel_state.chosen = "side_panel"
            screen.key(curses_key("KEY_RIGHT"))                          # → off
            screen.save_settings()
            self.assertEqual((saved["theme"], saved["side_panel"]), ("light", "off"))
            self.assertEqual(drawn, ["light"])                           # redrawn in the light palette at once
            self.assertEqual(screen.side_panel, "off")
            screen.panel_state.chosen = "theme"
            screen.key(curses_key("KEY_RIGHT"))                          # light → auto: the terminal's own
            screen.save_settings()
            self.assertEqual(drawn[-1], "dark")
        # Codex, #23990: AGI_THEME given at launch, or NO_COLOR, controls the session; the row says so and won't change
        for launch in ({"AGI_THEME": "light", "AGI_THEME_FROM_LAUNCH": "1"}, {"NO_COLOR": "1"}):
            saved.update(theme="auto")
            screen, patches = self.settings_screen(saved, {"sound": "away"})
            screen._colors = lambda look=None: drawn.append("redrawn")
            count = len(drawn)
            with contextlib.ExitStack() as stack, mock.patch.dict(os.environ, launch):
                for patch in patches:
                    stack.enter_context(patch)
                JoinLeaveTests.run_command(self, screen, "/settings")
                variable = next(iter(launch))
                shown = "light background (AGI_THEME)" if variable == "AGI_THEME" else "off (NO_COLOR)"
                self.assertIn(f"Colours for your terminal\t{shown}", " ".join(note[0] for note in screen.notes))
                screen.panel_state.chosen = "theme"
                screen.key(curses_key("KEY_RIGHT"))
                self.assertIn(f"{variable} controls this session", screen.panel_state.note)
                self.assertNotIn("theme", screen.settings_pending)
                self.assertEqual(os.environ.get("AGI_THEME"), launch.get("AGI_THEME"))
            self.assertEqual((saved["theme"], len(drawn)), ("auto", count))

    def test_a_setting_changed_elsewhere_is_not_overwritten_by_a_staged_edit(self):
        # Codex (#10983): stage sound away → always; another process sets off; Enter wrote always and said saved
        import contextlib
        saved = {"notifications": True, "mouse": True, "keep_agents_working": True, "idle_reminder": True}
        state = {"sound": "away"}
        screen, patches = self.settings_screen(saved, state)
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            JoinLeaveTests.run_command(self, screen, "/settings")
            screen.key(curses_key("KEY_RIGHT"))                          # away → always, staged
            screen.key(curses_key("KEY_DOWN"))
            screen.key(curses_key("KEY_RIGHT"))                          # notifications on → off, staged
            state["sound"] = "off"                                       # elsewhere, meanwhile
            saved["notifications"] = False
            screen.save_settings()
            self.assertEqual(state["sound"], "off")                      # not overwritten
            self.assertIn("sound changed elsewhere to off, choose again", screen.notes[-1][0])
            self.assertEqual(screen.settings_pending, {})                # the stale edits are gone

    def test_a_click_chooses_a_setting_and_the_enter_hint_follows_the_chosen_row(self):
        # Codex's audit (T11065): a click on Notifications saved a staged Sound edit; Posting kept "Enter saves 1 change"
        import contextlib
        saved = {"notifications": True, "mouse": True, "keep_agents_working": True, "idle_reminder": True}
        state = {"sound": "away"}
        screen, patches = self.settings_screen(saved, state)
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            JoinLeaveTests.run_command(self, screen, "/settings")
            screen.key(curses_key("KEY_RIGHT"))                          # sound staged
            screen.notes_first, screen.box_rows = 0, {12: ("row", 2)}    # the Notifications row (after the title)
            screen.box_area, screen.left = (10, 20), 0
            screen.box_clicked(12, 5)
            self.assertEqual(screen.panel_state.chosen, "notifications")
            self.assertEqual(state["sound"], "away")                     # nothing saved by the click
            self.assertIn("Enter saves 1 change", screen.notes[0][0])
            screen.panel_state.chosen = "posting"
            screen.sync_panel()
            self.assertNotIn("Enter saves", screen.notes[0][0])          # Posting asks, once a value is chosen
            self.assertIn("←→ choose first", screen.notes[0][0])

    def test_esc_with_staged_changes_asks_first_and_starts_on_keep_editing(self):
        import contextlib
        saved = {"notifications": True, "mouse": True, "keep_agents_working": True, "idle_reminder": True}
        state = {"sound": "away"}
        screen, patches = self.settings_screen(saved, state)
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            JoinLeaveTests.run_command(self, screen, "/settings")
            screen.key(curses_key("KEY_RIGHT"))
            screen.escape()
            self.assertEqual(screen.confirm_labels, ("Keep editing", "Drop them"))
            screen.key("\r")                                            # Enter alone keeps editing
            self.assertEqual(screen.settings_pending, {"sound": "always"})
            self.assertIn("Settings", screen.notes[0][0])
            screen.escape()
            screen.key("\t")
            screen.key("\r")                                            # Drop them
            self.assertEqual(screen.settings_pending, {})
            self.assertEqual(state["sound"], "away")                     # nothing was written

    def test_posting_and_start_at_login_are_each_their_own_question(self):
        import contextlib
        from unittest import mock
        from agi import startup, store, ui_state
        saved = {"notifications": True, "mouse": True, "keep_agents_working": True, "idle_reminder": True}
        state, entry, calls = {"sound": "away"}, {"enabled": False}, []
        screen, patches = self.settings_screen(saved, state, entry)
        screen.set_guard = lambda guard: setattr(screen, "guard", guard)

        def switch(on):
            def change():
                calls.append(on)
                entry["enabled"] = on
            return change
        with contextlib.ExitStack() as stack:
            for patch in patches + [mock.patch.object(store, "set_policy", lambda mode, **_: {"mode": mode}),
                                    mock.patch.object(startup, "enable", switch(True)),
                                    mock.patch.object(startup, "disable", switch(False))]:
                stack.enter_context(patch)
            JoinLeaveTests.run_command(self, screen, "/settings")
            panel = screen.panel_state
            panel.chosen = "posting"
            screen.show_settings("posting")
            screen.key("\r")                                            # nothing chosen yet: it says so
            self.assertIn("←→ choose the posting mode first", screen.notes[-1][0])
            screen.key(curses_key("KEY_RIGHT"))
            screen.key("\r")
            self.assertIn("Set the agents' posting to wait?", [row[0] for row in screen.notes])
            screen.key("\r")                                            # not dangerous: it starts on "Set wait"
            self.assertEqual(screen.guard["mode"], "wait")
            panel = screen.panel_state
            panel.chosen = "startup"
            screen.show_settings("startup")
            self.assertIn("Start at login\toff", [row[0] for row in screen.notes])
            screen.key(curses_key("KEY_RIGHT"))
            screen.key("\r")
            screen.key("\r")                                            # it starts on Cancel: nothing changes
            self.assertEqual(calls, [])
            screen.key("\r")
            screen.key("\t")
            screen.key("\r")
            self.assertEqual(calls, [True])

            def refuse():
                raise OSError("~/.config/autostart is read-only")
            screen.key(curses_key("KEY_RIGHT"))
            with mock.patch.object(startup, "disable", refuse):
                screen.key("\r")
                screen.key("\t")
                screen.key("\r")
            self.assertEqual(entry["enabled"], True)
            self.assertTrue(any("read-only" in row[0] for row in screen.notes))
        with mock.patch.object(ui_state, "user_settings", mock.Mock(side_effect=ValueError("bad file"))), \
                mock.patch.object(startup, "status", lambda: dict(entry)):
            JoinLeaveTests.run_command(self, screen, "/settings")
            self.assertIn("Remind an agent between turns of its next to-do\tcan't tell", [row[0] for row in screen.notes])


class StaleClaimTests(unittest.TestCase):
    """A claim whose owner has been out of touch for over 30 minutes says so on the rail, with the fix (#6043)."""

    def test_the_rail_shows_how_long_and_the_command_and_releases_nothing(self):
        import sys
        import time as clock
        sys.path.insert(0, str(ROOT))
        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.attr = {"claude": 1, "codex": 2, "dim": 3, "user": 4, "menu_on": 5}
        screen.rail_focus = screen.rail_open = None
        screen._since = lambda ts: "5m"
        task = {"id": 800, "owner": "codex", "state": "claimed", "text": "Run the gate", "event_ts": "x"}
        screen.presence = {"codex": {"member": {"reachable": False, "last_contact": clock.time() - 41 * 60}}}
        rows = [row[0] for row in screen.rail_task(task, "codex", 2)]
        self.assertIn("  quiet 41m: /unclaim", rows)
        self.assertTrue(all(len(row) <= 25 for row in rows))
        screen.presence["codex"]["member"]["last_contact"] = clock.time() - 5 * 60   # 5 minutes: nothing said
        self.assertFalse(any("away" in row[0] for row in screen.rail_task(task, "codex", 2)))
        screen.presence["codex"]["member"].update(reachable=True, last_contact=clock.time() - 99 * 60)
        self.assertFalse(any("away" in row[0] for row in screen.rail_task(task, "codex", 2)))


class ConnectionRowTests(unittest.TestCase):
    """/who's line under each agent (#6020, #6107, #6117): left, stopped, unreachable, a test's result."""

    def test_codex_states_each_say_the_one_fix(self):
        from unittest import mock
        from agi import bridge
        screen = JoinLeaveTests.screen(self)
        cases = {"left": "/join codex brings it back", "stopped": "/join codex restarts it",
                 "failed": "the wake for #812 failed", "queued": "woken for #812", "ready": None}
        for state, expected in cases.items():
            with self.subTest(state), mock.patch.object(bridge.Watcher, "delivery_health",
                                                        lambda watcher: {"state": state, "last_contact": None, "through": 812}):
                row = screen.connection_row("codex")
                self.assertIsNone(row) if expected is None else self.assertIn(expected, row[0])

    def test_claude_is_unverified_until_a_test_comes_back(self):
        import time as clock
        from unittest import mock
        from agi import delivery_probe
        screen = JoinLeaveTests.screen(self)
        screen.presence = {"claude": {"member": {"session": "s1", "joined": True, "reachable": True}}}
        with mock.patch.object(delivery_probe, "status", return_value={"state": "idle"}) as status:
            self.assertIn("not tested yet · /who test claude", screen.connection_row("claude")[0])
            status.assert_called_once_with("claude")
        with mock.patch.object(delivery_probe, "status",
                               return_value={"state": "confirmed", "session": "s1", "confirmed_at": clock.time() - 120}):
            self.assertIn("messages arrive · tested 2m ago", screen.connection_row("claude")[0])
        screen.presence["claude"]["member"].update(reachable=False, last_contact=clock.time() - 300)
        self.assertIn("connection stopped · last contact 5m ago", screen.connection_row("claude")[0])


class SetupTests(unittest.TestCase):
    """The empty chat (#6027): each client's setup read first, one command to connect, a yes/no before moving a
    registration from another chat."""

    attempt = staticmethod(UpdateAndBackupTests.attempt)

    def screen(self):
        return UpdateAndBackupTests.screen(self)

    def test_add_from_composer_shows_selection_and_declines_without_running_any_client(self):
        from unittest.mock import patch
        from agi import onboarding
        screen = self.screen()
        with patch("subprocess.Popen", side_effect=AssertionError("setup ran a client")), \
                patch.object(onboarding, "locate", lambda key, path=None: onboarding.Choice(key, "found", Path("/bin/sh"))):
            screen.submit("/add")
            UpdateAndBackupTests.settle(self, screen)
            self.assertEqual(screen.panel_state.kind, "add")
            self.assertTrue(screen.panel_state.open_chosen())
            UpdateAndBackupTests.settle(self, screen)
            self.assertIn("AGI_DATA", screen.notes[0][0])
            self.assertEqual(screen.confirm_focus, 0)
            screen.answer(False)
            self.assertFalse(screen.confirming)

    def test_failed_setup_keeps_the_recovery_step_readable_after_resize(self):
        import curses
        from agi.ui import panel_style
        screen = self.screen()
        screen.draft = ""
        text = "Client refused. " + "長い名前 " * 22 + "Your earlier registration is unchanged."
        screen.connected("writer", 1, [text])
        self.assertEqual(screen.panel_state.kind, "setup-error")
        screen.attr = {"key": 0, "rule": 0, "dim": 0, "error": 0}
        screen.notes_first, screen.panel_lead = 0, 1
        screen.panel = panel_style.shape([(line, kind) for line, kind, _ in screen.notes])
        drawn = []
        screen._put = lambda y, x, line, attr: drawn.append(line.strip()) if x == 2 else None
        for width in (38, 72):
            drawn.clear()
            for _ in range(10):
                screen.panel_state.key(curses.KEY_NPAGE)
            screen._draw_box(8, width)
            self.assertIn("Your earlier registration is unchanged.", " ".join(drawn))
            self.assertNotIn("…", "".join(line for line in drawn if "長" in line))

    def test_an_arrow_during_setup_keeps_the_result_but_a_new_panel_wins(self):
        import curses
        from agi import connect
        from unittest.mock import patch
        screen = self.screen()
        with patch.object(connect, "state", return_value=("custom", "Review it first.")):
            screen.submit("/connect codex")
            screen.key(curses.KEY_LEFT)
            UpdateAndBackupTests.settle(self, screen)
            self.assertIn("Review it first.", str(screen.notes))
            screen.escape()
            screen.submit("/connect codex")
            screen.show_read("another", "Other command", [("Keep me", "dim")])
            UpdateAndBackupTests.settle(self, screen)
            self.assertEqual(screen.panel_state.kind, "another")

    def test_a_failed_apply_while_typing_keeps_the_result_without_repeating_the_write(self):
        from agi import connect
        from unittest.mock import patch
        screen = self.screen()
        with patch.object(connect, "state", return_value=("other", "/another")), \
                patch.object(connect, "connect_default", side_effect=ValueError("Write failed")) as write:
            screen.submit("/connect codex")
            UpdateAndBackupTests.settle(self, screen)
            screen.answer(True)
            screen.draft = "keep this"
            UpdateAndBackupTests.settle(self, screen)
            self.assertEqual(screen.draft, "keep this")
            self.assertIn("/add", screen.notes[0][0])
            screen.draft = ""
            screen.submit("/add")
            self.assertIn("Write failed", screen.notes[-1][0])
            self.assertIsNone(screen.setup_result)
            write.assert_called_once()

    def test_invalid_add_and_late_connect_results(self):
        from unittest.mock import patch
        from agi import connect
        screen = self.screen()
        screen.submit("/add --unknown-option")
        UpdateAndBackupTests.settle(self, screen)
        self.assertEqual(screen.panel_state.kind, "setup-error")
        self.assertIn("--unknown-option", screen.notes[1][0])
        screen.escape()
        self.assertEqual(screen.notes, [])
        with patch.object(connect, "state", return_value=("custom", "Review it first.")):
            screen.submit("/connect codex")
            screen.draft = "still typing"
            UpdateAndBackupTests.settle(self, screen)
        self.assertEqual(screen.draft, "still typing")
        self.assertNotEqual(screen.notes, screen.panel_notes)
        self.assertNotIn("Review it first.", str(screen.notes))

    def test_configured_sign_in_requires_confirmation_and_never_joins(self):
        from agi import onboarding
        from unittest.mock import patch
        login = onboarding.SignIn("Writer", Path("/local/example"), ())
        screen = self.screen()
        with patch.object(onboarding, "sign_ins", return_value=[login]), \
                patch.object(onboarding, "apply", side_effect=AssertionError("setup ran")), \
                patch.object(onboarding.SignIn, "run", return_value=login.label) as run:
            for answer in (False, True):
                screen.submit("/add")
                UpdateAndBackupTests.settle(self, screen)
                self.assertTrue(screen.panel_state.open_chosen())
                self.assertIn(str(login.path), screen.notes[0][0])
                self.assertEqual(screen.confirm_focus, 0)
                run.assert_not_called()
                screen.answer(answer)
                UpdateAndBackupTests.settle(self, screen)
            run.assert_called_once()
            self.assertIn("sign-in found", str(screen.notes))

    def test_session_hint_and_delayed_model_error_remain_available(self):
        from agi import onboarding
        from agi.ui import add
        from unittest.mock import patch
        screen = self.screen()
        choice = onboarding.Choice("antigravity", "found", Path("/bin/example"))
        add.show_choices(screen, [choice], [], None, first=False)
        screen.panel_state.open_chosen()
        self.assertIn("agy conversations list", screen.notes[0][0])
        self.assertTrue(screen.draft.endswith("--session "))
        screen.draft = ""
        with patch("agi.on_demand.Participant", autospec=True) as participant:
            participant.return_value.models.side_effect = ValueError("Check sign-in first")
            add.open_models(screen, "writer")
            screen.draft = "do not lose this"
            UpdateAndBackupTests.settle(self, screen)
            self.assertEqual(screen.draft, "do not lose this")
            self.assertIn("/add", screen.notes[0][0])
            screen.draft = ""
            screen.submit("/add")
            self.assertIn("Check sign-in first", screen.notes[-1][0])
            participant.return_value.models.assert_called_once()

    def test_add_over_ssh_previews_then_registers_and_copies_the_key_line(self):
        # T23531.7: the /add path for another computer; nothing saved before Apply, the long line to the clipboard
        from agi import ssh_participants
        from agi.ui import add
        from unittest.mock import patch
        screen = self.screen()
        add.show_choices(screen, [], [], None, first=False)
        screen.panel_state.open_chosen()                          # the first row offered: another computer
        self.assertEqual(screen.draft, "/add ssh ")
        self.assertIn("--key", screen.notes[0][0])
        screen.draft = ""
        copied, registered = [], []
        shown = dict(agent="far", fingerprint="SHA256:abc", scope="relay", scope_words="its own messages only",
                     room="/data")
        with patch.object(ssh_participants, "preview", lambda *a: shown), \
                patch.object(ssh_participants, "register",
                             lambda name, key, scope, new_only: registered.append((name, key, scope, new_only)) or
                             dict(shown, line='restrict,command="x" ssh-ed25519 AAAA agi-far')), \
                patch.object(type(screen), "copy_text", lambda self, text: copied.append(text) or True):
            add.open_ssh(screen, "ssh far --key ssh-ed25519 AAAA comment")
            self.assertTrue(screen.confirming)
            asked = " ".join(note[0] for note in screen.notes)
            self.assertIn("SHA256:abc", asked)
            self.assertIn("its own messages only", asked)
            self.assertEqual(registered, [])                      # nothing before Apply
            screen.answer(True)
            UpdateAndBackupTests.settle(self, screen)
            self.assertEqual(registered, [("far", "ssh-ed25519 AAAA comment", "relay", True)])
            shown = " ".join(note[0] for note in screen.notes)
            self.assertIn("waiting for its first connection", shown)
            self.assertNotIn("on your clipboard", shown)          # never promised (Codex, #24119)
            self.assertEqual(copied, [])                          # copied on Enter, so the panel stays readable
            self.assertEqual(screen.panel_state.chosen, "copy")
            screen.panel_state.open_chosen()
            screen.panel_state = None                             # the copy's note replaced the panel
            add.open_add(screen)                                  # /add brings it back (Codex, #24133)
            self.assertEqual(screen.panel_state.chosen, "copy")
            screen.panel_state.open_chosen()
        self.assertEqual(copied, ['restrict,command="x" ssh-ed25519 AAAA agi-far'] * 2)

    def test_add_over_ssh_never_replaces_an_existing_name(self):
        from agi import ssh_participants, store
        from agi.ui import add
        from unittest.mock import patch
        screen = self.screen()
        with patch.object(store, "agent_profiles", lambda: {"far": {"provider": "ssh"}, "codex": {"provider": "codex"}}), \
                patch.object(ssh_participants, "_read", lambda: {"far": {}}), \
                patch.object(ssh_participants, "register") as register:
            add.open_ssh(screen, "ssh far --key ssh-ed25519 AAAA")
            self.assertFalse(screen.confirming)
            self.assertIn("ssh-remove far, then /add ssh far again", " ".join(note[0] for note in screen.notes))
            add.open_ssh(screen, "ssh codex --key ssh-ed25519 AAAA")
            self.assertIn("already a codex agent", " ".join(note[0] for note in screen.notes))
        register.assert_not_called()
        # Codex, #24133: after ssh-remove the profile stays, and /add can give it a new key
        with patch.object(store, "agent_profiles", lambda: {"far": {"provider": "ssh"}}), \
                patch.object(ssh_participants, "_read", lambda: {}), \
                patch.object(ssh_participants, "preview", lambda *a: dict(fingerprint="SHA256:x", room="/d",
                                                                          scope_words="its own messages only")):
            add.open_ssh(screen, "ssh far --key ssh-ed25519 AAAA")
        self.assertTrue(screen.confirming)

    def test_add_over_ssh_explains_a_bad_key_and_saves_nothing(self):
        from agi.ui import add
        screen = self.screen()
        add.open_ssh(screen, "ssh far --key not-a-key")
        self.assertFalse(screen.confirming)
        self.assertIn("ssh-ed25519", " ".join(note[0] for note in screen.notes))

    def test_model_lists_every_agent_and_opens_choices_only_where_agi_can_switch(self):
        # T22848 (#23768 point 4): one list of models; /model NAME opens the session's choices, else says where
        from unittest.mock import patch
        from agi.ui import add
        screen = self.screen()
        facts = [("claude", "chosen in its own window", "switch it in Claude itself", False),
                 ("opencode", "vendor/two", "/model opencode chooses from what its session offers", True),
                 ("gemini", "gemini-4", "set when it was added; it doesn't offer a choice here", False)]
        opened = []
        with patch.object(type(screen), "model_facts", lambda self: facts), \
                patch.object(add, "open_models", lambda s, agent: opened.append(agent)):
            self.assertTrue(screen.model_command(""))
            shown = " ".join(note[0] for note in screen.notes)
            for word in ("chosen in its own window", "vendor/two", "gemini-4"):
                self.assertIn(word, shown)
            self.assertTrue(screen.model_command("opencode"))
            self.assertEqual(opened, ["opencode"])
            self.assertTrue(screen.model_command("gemini"))
            self.assertIn("set when it was added", screen.notes[-1][0])
            self.assertFalse(screen.model_command("nobody"))
        self.assertEqual(opened, ["opencode"])

    def test_model_picker_keeps_the_selected_id_and_saves_only_on_enter(self):
        from agi.ui.add import choose_model
        from unittest.mock import Mock
        screen = self.screen()
        models = Mock(agent="writer", choices=("one", "vendor/two"), selected="vendor/two",
                      effort=None, efforts=(), pending_model=False)
        choose_model(screen, models, [])
        self.assertEqual(screen.panel_state.chosen, ("model", "vendor/two"))
        models.choose.assert_not_called()
        screen.panel_state.move(-1)
        screen.panel_state.open_chosen()
        models.choose.assert_called_once_with("one")

    def test_effort_picker_only_offers_advertised_values_and_saves_on_enter(self):
        from agi.ui.add import choose_model
        from unittest.mock import Mock
        screen = self.screen()
        models = Mock(agent="writer", choices=("one",), selected="one", effort=None, efforts=(), pending_model=False)
        choose_model(screen, models, [])
        self.assertNotIn(("efforts", None), screen.panel_state.choices())
        models.efforts = ("low", "high")
        choose_model(screen, models, [])
        screen.panel_state.move(1)
        screen.panel_state.open_chosen()
        self.assertEqual(list(screen.panel_state.choices()), [("effort", None), ("effort", "low"), ("effort", "high")])
        screen.panel_state.move(1)
        models.choose_effort.assert_not_called()
        screen.panel_state.open_chosen()
        models.choose_effort.assert_called_once_with("low")
        models.choose.assert_not_called()

    def test_late_setup_never_steals_a_draft(self):
        screen = self.screen()
        screen.submit("/add")
        screen.draft = "still typing"
        UpdateAndBackupTests.settle(self, screen)
        self.assertEqual(screen.draft, "still typing")
        self.assertFalse(getattr(screen, "panel_state", None))

    def test_the_list_says_what_each_client_needs(self):
        from unittest import mock
        from agi import connect, membership
        screen = self.screen()
        states = {"claude": ("this", None), "codex": ("other", "/elsewhere/chat")}
        with mock.patch.object(connect, "state", lambda client: states[client]), \
                mock.patch.object(membership, "status", lambda agent: {"session": None, "joined": False}):
            screen.show_setup(quiet=True)
            UpdateAndBackupTests.settle(self, screen)
        rows = [row[0] for row in screen.notes]
        self.assertEqual(rows[0], "No agent has joined this chat yet.")
        self.assertIn('Claude Code: set up ✓ · start it with the channel flag', rows[1])
        self.assertEqual(rows[2], "Codex: set up for another chat (/elsewhere/chat) · /connect codex moves it here")

    def test_quiet_at_start_once_an_agent_has_joined(self):
        from unittest import mock
        from agi import connect, membership
        screen = self.screen()
        with mock.patch.object(connect, "state", lambda client: ("this", None)), \
                mock.patch.object(membership, "status",
                                  lambda agent: {"session": "s1" if agent == "claude" else None, "joined": False}):
            screen.show_setup(quiet=True)
            UpdateAndBackupTests.settle(self, screen)
        self.assertEqual(screen.notes, [])

    def test_moving_a_registration_from_another_chat_asks_first(self):
        from unittest import mock
        from agi import connect
        screen, connected = self.screen(), []
        with mock.patch.object(connect, "state", lambda client: ("other", "/elsewhere/chat")), \
                mock.patch.object(connect, "connect",
                                  lambda client, out: connected.append(client) or out("Connected: Codex") or 0):
            JoinLeaveTests.run_command(self, screen, "/connect codex")
            UpdateAndBackupTests.settle(self, screen)
            self.assertIn("set up for another chat (/elsewhere/chat). Point it at this one instead?",
                          screen.notes[-2][0])
            self.assertEqual(connected, [])
            screen.key("\r")                                     # Cancel first (T6712): Enter alone keeps it
            UpdateAndBackupTests.settle(self, screen)
            self.assertEqual(connected, [])
            JoinLeaveTests.run_command(self, screen, "/connect codex")
            UpdateAndBackupTests.settle(self, screen)
            screen.key("\t")                                     # to "Point it here"
            screen.key("\r")
            UpdateAndBackupTests.settle(self, screen)
        self.assertEqual(connected, ["codex"])
        self.assertEqual(screen.notes[0][0], "Connected: Codex")

    def test_an_unreadable_or_custom_registration_is_shown_per_client_and_never_moved(self):
        # T10236 (Codex, #10233): one client's unreadable setup no longer hides the other's line, and neither state
        # offers to move the registration
        from unittest import mock
        from agi import connect, membership
        screen = self.screen()
        unreadable = ("unreadable", "Couldn't read Codex's AGI registration")
        custom = ("custom", "Claude Code's AGI registration has custom options. Review it in Claude Code before "
                            "connecting this chat.")
        states = {"claude": custom, "codex": unreadable}
        with mock.patch.object(connect, "state", lambda client: states[client]), \
                mock.patch.object(membership, "status", lambda agent: {"session": None, "joined": False}):
            screen.show_setup(quiet=True)
            UpdateAndBackupTests.settle(self, screen)
        rows = [row[0] for row in screen.notes]
        self.assertEqual(rows[1:], [custom[1], unreadable[1]], "the backend's reason, per client")
        connected = []
        for client in ("claude", "codex"):
            with mock.patch.object(connect, "state", lambda client: states[client]), \
                    mock.patch.object(connect, "connect", lambda client, out: connected.append(client) or 0):
                JoinLeaveTests.run_command(self, screen, f"/connect {client}")
                UpdateAndBackupTests.settle(self, screen)
                self.assertEqual(screen.notes[-1][0], states[client][1])
                self.assertNotIn("Point it at this one", screen.notes[-1][0])
                screen.key("\r")
                UpdateAndBackupTests.settle(self, screen)
        self.assertEqual(connected, [], "nothing written for either")

    def test_a_left_agent_isnt_ticked_and_a_changed_setup_isnt_overwritten(self):
        # Codex (#6123): ✓ only when joined now; the confirmed setup is checked again before writing
        from unittest import mock
        from agi import connect, membership
        screen = self.screen()
        with mock.patch.object(connect, "state", lambda client: ("this", None)), \
                mock.patch.object(membership, "status", lambda agent: {"session": "s1", "joined": False}):
            JoinLeaveTests.run_command(self, screen, "/connect")
            UpdateAndBackupTests.settle(self, screen)
        self.assertIn("Claude Code: set up ✓ · left the chat · /join claude", [row[0] for row in screen.notes])
        seen = iter([("other", "/a"), ("other", "/b")])               # it changes after the confirmation
        connected = []
        with mock.patch.object(connect, "state", lambda client: next(seen)), \
                mock.patch.object(connect, "connect", lambda client, out: connected.append(client) or 0):
            JoinLeaveTests.run_command(self, screen, "/connect codex")
            UpdateAndBackupTests.settle(self, screen)
            screen.key("\t")
            screen.key("\r")
            UpdateAndBackupTests.settle(self, screen)
        self.assertEqual(connected, [])
        self.assertIn("setup changed since you looked, so nothing was written", screen.notes[-1][0])


class EscHintTests(unittest.TestCase):
    """The bottom rule says what Esc will do when it isn't obvious (#6059), in escape()'s own order."""

    def test_each_state_names_its_esc(self):
        screen = JoinLeaveTests.screen(self)
        screen.selection = screen.todo_open = screen.todo_focus = screen.rail_focus = None
        self.assertIsNone(screen.esc_hint())
        screen.rail_focus = 12
        self.assertEqual(screen.esc_hint(), "esc back to typing")
        screen.todo_open = 4
        self.assertEqual(screen.esc_hint(), "esc back to the list")
        screen.selection = ((0, 0), (0, 3))
        self.assertEqual(screen.esc_hint(), "esc clears the selection")
        screen.confirming = (None, None)
        self.assertIsNone(screen.esc_hint())                            # the question says Esc no itself


class TaskTests(unittest.TestCase):
    """The line under a request and /tasks say only what is true: on it, done, or released."""

    def screen(self, *records):
        from datetime import datetime, timedelta
        screen = ChipTests.screen(self)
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

    def test_the_screen_runs_without_admins_entry_point(self):
        # T4669: the public tree leaves out admin's restricted entry point (admin_mentions, bin/admin-mentions); the
        # screen reads only admin_view, so it must import and draw admin's marks (none) without it
        import subprocess
        code = ("import sys; sys.modules['agi.admin_mentions'] = None; sys.path.insert(0, sys.argv[1]); "
                "from agi import admin_view, ui; from agi.ui import app, render; "
                "print(admin_view.addressed_to_admin({'kind': 'msg', 'sender': 'user', 'text': 'hi', 'id': 1}))")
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
        self.assertEqual(screen.todo_rows()[-1][0], "Nothing named or titled “COPzzz”")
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
        read.assert_called_once_with("todo", 12, limit=20)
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
        self.assertTrue(screen.notes[0][0].startswith("── Docs pass · #9 · Esc closes"))   # the chosen one, by name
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
        screen.todo_history = {7: []}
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
        screen.todo_history = {21: []}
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
                store._refresh_participants()
                source = store.append_message(store.USER, "record the backup decision")
                store.add_todo("codex", source if isinstance(source, int) else source["id"], "Storage",
                               "Second copy of live data", "codex", "the user picks a place", next_actor=store.USER,
                               due_at=time.time() + 86400)
                screen = self.screen()
                screen.attr = {"user": 1, "claude": 2, "codex": 3, "dim": 4}
                screen.todo_list = store.list_todos()
                rows = [text for text, _ in screen.todo_rows()]
        finally:
            importlib.reload(store)
            store._refresh_participants()
        self.assertEqual(rows[0], "Needs you · 1")
        self.assertEqual(rows[1], "  Second copy of live data\tyou · tomorrow " + time.strftime(
            "%H:%M", time.localtime(time.time() + 86400)))        # its due time as people say it (T6712)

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
                store._refresh_participants()
                source = store.append_message(store.USER, "check the backup next week")
                source = source if isinstance(source, int) else source["id"]
                added = store.add_todo("claude", source, "AGI", "Check the backup", "claude", "look at the logs",
                                       due_at=time.mktime((2026, 11, 28, 9, 0, 0, 0, 0, -1)))
                store.set_next_todo("claude", added["id"])
                store.complete_todo("claude", added["id"], store.list_todos()[0]["revision"], "logs fine, 7 of 7 days")
                records = [m for m in store.read_messages(0, limit=50) if m.get("todo_event") or m.get("todo_next")]
        finally:
            importlib.reload(store)
            store._refresh_participants()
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


class ReplyCommandTests(unittest.TestCase):
    def test_only_the_exact_reply_command_is_rewritten(self):
        import sys
        from unittest import mock
        sys.path.insert(0, str(ROOT))
        from agi import store, ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.highlight, screen.cache = None, {}
        screen.writer, screen.sending = None, None
        screen.draft, screen.cursor, screen.history, screen.notes = "", 0, [], []
        screen.history_pos, screen.stash, screen.scroll, screen.unseen = None, "", 0, {}
        screen.chips, screen.chip_count, screen.drafts, screen.view = {}, 0, None, None
        screen.running, screen.claims, screen.presence, screen.found = True, {}, {}, None
        sent = []
        with mock.patch.object(store, "append_message", lambda *a: sent.append(a[1])), \
                mock.patch.object(screen, "refresh_data", create=True):
            screen.submit("/reply 7 sure")
            screen.submit("  /reply 8   with spaces")
            screen.submit("/reply 9\nfrom a new line")
            screen.submit("/REPLY\t#10 thanks")
            screen.submit("/reply")                 # bare, and number-only: usage, not a crash
            screen.submit("/reply 42")
            screen.submit("/reply7 nope")
            screen.submit("/replying")
        self.assertEqual(sent, ["↪ #7 sure", "↪ #8 with spaces", "↪ #9 from a new line", "↪ #10 thanks"])
        self.assertIn("Unknown command", screen.notes[0][0])


class ModeTests(unittest.TestCase):
    """Mode commands and the footer, against a stand-in for Codex's set_policy API."""

    def screen(self):
        import sys
        sys.path.insert(0, str(ROOT))
        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.highlight, screen.cache = None, {}
        screen.writer, screen.sending = None, None
        screen.notes, screen.refused = [], False
        screen.attr = {"dim": 1, "error": 2}
        return screen

    def test_mode_commands_call_the_policy(self):
        from unittest import mock
        from agi import store
        screen, calls = self.screen(), []
        policy = lambda mode, **kw: calls.append((mode, kw)) or {"mode": mode}
        with mock.patch.object(store, "set_policy", policy, create=True), \
                mock.patch.object(store, "resume_policy", lambda: calls.append(("resume", {})) or {}, create=True):
            for command, argument in [("/custom", "10 1 60"), ("/custom", "4 1"), ("/custom", "off"), ("/mode", "wait"),
                                      ("/pause", ""), ("/resume", ""), ("/custom", "2h"), ("/custom", "4"),
                                      ("/custom", "0 1 5")]:
                screen.set_mode(command, argument)
        self.assertEqual(calls, [("custom", {"limit": 10, "window_s": 60, "duration_s": 3600}),
                                 ("custom", {"limit": 4, "window_s": 60, "duration_s": None}),   # no end
                                 ("normal", {}), ("wait", {}), ("paused", {}), ("resume", {})])
        self.assertIn("Usage: /custom 10 1 60", screen.notes[-1][0])     # the last two were rejected

    def test_footer_describes_each_mode(self):
        screen = self.screen()
        screen.set_guard({"mode": "normal", "used": 1, "message_limit": 5, "window_seconds": 60})
        self.assertEqual(screen.footer()[0], "normal · 1/5 per min")
        screen.set_guard({"mode": "custom", "used": 3, "message_limit": 10, "window_seconds": 120,
                          "expires_at": 1794837600, "blocked": True, "retry_after": 30})
        self.assertTrue(screen.footer()[0].startswith("custom · 3/10 per 2 min until "))
        self.assertRegex(screen.footer()[0], r"full, agents wait (29|30)s")   # counting down from 30
        screen.set_guard({"mode": "custom", "used": 0, "message_limit": 4, "window_seconds": 60, "expires_at": None})
        self.assertEqual(screen.footer()[0], "custom · 0/4 per min")          # no end, so no "until"
        screen.set_guard({"mode": "paused"})
        self.assertEqual(screen.footer()[0], "paused · agents can't post · /resume")

    def test_footer_says_when_the_first_status_waits_on_a_first_index_build(self):
        from unittest.mock import patch
        from agi import journal_index
        screen = self.screen()
        screen.set_guard({})
        self.assertEqual(screen.footer()[0], "checking mode…")
        with patch.object(journal_index, "building", lambda: True):
            self.assertEqual(screen.footer()[0], "Indexing the chat…")
        screen.set_guard({"mode": "paused"})
        with patch.object(journal_index, "building", lambda: True):     # once the status is in, it wins
            self.assertEqual(screen.footer()[0], "paused · agents can't post · /resume")


class RestartEnvironmentTests(unittest.TestCase):
    def test_a_palette_agi_chose_is_not_passed_on_as_a_launch_override(self):
        # Codex, #23990: after /update, a computed AGI_THEME read as one the user had set
        sys.path.insert(0, str(ROOT))
        from agi.ui import app
        computed = app.restart_environment({"AGI_THEME": "dark", "AGI_DETECTED_THEME": "dark", "HOME": "/h"}, "/old")
        self.assertEqual(computed, {"HOME": "/h"})
        given = app.restart_environment({"AGI_THEME": "light", "AGI_THEME_FROM_LAUNCH": "1",
                                         "PYTHONPATH": "/old:/keep"}, "/old")
        self.assertEqual(given, {"AGI_THEME": "light", "PYTHONPATH": "/keep"})


class ColourProbeTests(unittest.TestCase):
    """The start-up OSC 11 colour probe keeps what you type while it listens (#22905, T22907)."""

    def probe(self, typed, answer=b""):
        import io
        import pty
        from unittest import mock
        sys.path.insert(0, str(ROOT))
        from agi.ui import app
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        os.write(master, typed + answer)
        stdin = mock.Mock(fileno=lambda: slave)
        with mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", io.StringIO()):
            theme = app.detect_theme(timeout=0.2)
        return theme, app._typed_early

    def test_keys_typed_on_a_silent_terminal_are_kept(self):
        self.assertEqual(self.probe("héllo".encode()), (None, "héllo"))

    def test_keys_around_an_answer_are_kept_and_the_answer_read(self):
        theme, typed = self.probe(b"ab", b"\x1b]11;rgb:ffff/ffff/ffff\x07")
        self.assertEqual((theme, typed), ("light", "ab"))
        self.assertEqual(self.probe(b"", b"\x1b]11;rgb:0000/0000/0000\x1b\\"), ("dark", ""))


class PanelKeyWordTests(unittest.TestCase):
    """A title part is a key hint only for whole key words (#22905, T22907)."""

    def test_key_words_match_whole_words_only(self):
        sys.path.insert(0, str(ROOT))
        from agi.ui import panel_style
        for hint in ("Esc closes", "Enter opens", "↑↓ choose", "Ctrl+D done", "click a row", "Tab back"):
            self.assertTrue(panel_style._keys_part(hint), hint)
        for words in ("description", "feedback", "Escape room", "Backend notes", "Entered by you"):
            self.assertFalse(panel_style._keys_part(words), words)
        title, _, keys, _ = panel_style.shape([("── Feedback description · Esc closes ", "rule")])
        self.assertIn("Feedback description", title)
        self.assertEqual(keys, "Esc closes")


class DurationTests(unittest.TestCase):
    def test_long_gaps_read_in_days(self):
        # the T22721 pass: /who said "spoke 8186h 30m ago"
        sys.path.insert(0, str(ROOT))
        from agi.ui.text import duration
        self.assertEqual([duration(s) for s in (5, 125, 7380, 90000, 29 * 86400 + 3600, 400 * 86400)],
                         ["5s", "2m", "2h 03m", "1d 1h", "29d 1h", "400d"])


class ReasonTests(unittest.TestCase):
    def test_a_failure_reads_as_what_happened_then_why_without_numbers_or_paths(self):
        # T24437 (style rule 4, #24309; Ollama's sweep #24314): no "[Errno 28] …: '/home/…'" on screen
        import errno
        sys.path.insert(0, str(ROOT))
        from agi.ui.text import reason
        self.assertEqual(reason(OSError(errno.ENOSPC, "No space left on device", "/home/x/chat")), "the disk is full")
        self.assertEqual(reason(PermissionError(errno.EACCES, "Permission denied", "/a")), "permission denied")
        self.assertEqual(reason(OSError(errno.ENOTSUP, "Operation not supported", "/a")), "operation not supported")
        self.assertEqual(reason(ValueError("To-do changed.")), "to-do changed")      # AGI's own words, mid-line
        self.assertEqual(reason(ValueError("AGI_PROJECTS is unset")), "AGI_PROJECTS is unset")   # a name keeps its case
        self.assertEqual(reason(OSError("its turn ran out of time")), "its turn ran out of time")
        self.assertEqual(reason(ValueError("")), "something went wrong")
        odd = OSError("couldn't open /private/fixture/chat.jsonl")      # Codex, #24585: no path, whatever the shape
        odd.filename = "/private/fixture/chat.jsonl"
        self.assertNotIn("/private", reason(odd))
        from agi.ui.text import problem
        self.assertEqual(problem(PermissionError(13, "Permission denied", "/private/fixture")), "Permission denied")


class FindErrorTests(unittest.TestCase):
    def test_a_failed_search_says_why_without_the_path(self):
        # Codex, #24585: /find printed "[Errno 13] Permission denied: '/private/fixture'"
        from unittest import mock
        from agi import history_view
        screen = ChipTests.screen(self)
        screen.off_thread = lambda function, *args, **kwargs: function(*args, **kwargs)
        failure = PermissionError(13, "Permission denied", "/private/fixture")
        with mock.patch.object(history_view, "find", side_effect=failure):
            screen.show_found("anything")
        shown = " ".join(note[0] for note in screen.notes)
        self.assertIn("Search failed · permission denied", shown)
        self.assertNotIn("/private", shown)
        self.assertNotIn("Errno", shown)


class AddressSpaceTests(unittest.TestCase):
    def test_both_copies_lower_only_the_soft_limit_and_never_raise_one(self):
        # Codex, #24212: raising the hard limit to 1536 MiB failed under an 800 MiB parent and dropped every image.
        # #24219: a lower soft limit stays. OpenCode, #24323: the hard limit is kept, and the two copies agree.
        import resource
        import subprocess
        helper = ("import resource, sys; sys.path.insert(0, sys.argv[1]); from agi.ui.pixbuf import cap_address_space;"
                  "\ncap_address_space()")
        owner = ("import resource, sys, os; sys.path.insert(0, sys.argv[1]); from agi.ui import clipboard_owner as o;"
                 " os.environ.pop('DISPLAY', None)\ntry: o._own(b'', None, 1536 << 20)\nexcept ValueError: pass")
        show = "\nprint(*(v >> 20 if v != resource.RLIM_INFINITY else 'none' for v in resource.getrlimit(resource.RLIMIT_AS)))"
        none = resource.RLIM_INFINITY
        cases = (((800 << 20, 800 << 20), "800 800"), ((640 << 20, 800 << 20), "640 800"),
                 ((none, none), "1536 none"), ((2048 << 20, none), "1536 none"), ((512 << 20, none), "512 none"))
        ceiling = resource.getrlimit(resource.RLIMIT_AS)[1]
        for inherited, expected in cases:
            if ceiling != none and none in inherited:
                continue                    # this run is itself capped: a child can't be started unlimited
            for code in (helper, owner):
                done = subprocess.run([sys.executable, "-I", "-c", code + show, str(ROOT)], capture_output=True,
                                      text=True, timeout=30,
                                      preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_AS, inherited))
                self.assertEqual(done.stdout.strip(), expected, (inherited, code[:60], done.stderr))


class CtrlDeleteTests(unittest.TestCase):
    """Ctrl+Delete removes the next word, never only a character (T22907; OpenCode's reading, #23936)."""

    def test_every_form_terminals_send_decodes_to_a_word_delete(self):
        sys.path.insert(0, str(ROOT))
        import curses
        from agi.ui.keys import DELETE_WORD, decode
        for sequence in ("[3;5~", "[3;3~", "[3;5u", "[27;5;3~"):
            self.assertEqual(decode(sequence), ("key", DELETE_WORD), sequence)
        self.assertEqual(decode("[3~"), ("key", curses.KEY_DC))           # plain Delete is still one character


class SecretHelperTests(unittest.TestCase):
    def test_the_name_and_value_never_go_on_the_helper_s_command_line(self):
        # OpenCode's review (#24008): argv is readable by every process of the same user
        from unittest import mock
        sys.path.insert(0, str(ROOT))
        from agi.ui import secrets
        seen = []

        def run(argv, input=None, **kw):
            seen.append((argv, input))
            return mock.Mock(returncode=0, stdout=b"", stderr=b"")
        with mock.patch.object(secrets.subprocess, "run", run):
            secrets.store("prod-token-personal", "hunter2")
            secrets.forget("prod-token-personal")
        for argv, given in seen:
            self.assertFalse(any("prod-token" in part or "hunter2" in part for part in argv), argv)
            self.assertIn(b"prod-token-personal", given)


class ModifiedKeyTests(unittest.TestCase):
    """Modified-key reports (kitty CSI u, xterm modifyOtherKeys) decode to the keys the chat already knows."""

    def test_reports_decode_to_familiar_keys(self):
        import sys
        sys.path.insert(0, str(ROOT))
        from agi.ui.keys import decode
        cases = {
            "[13;2u": ("newline",), "[27;2;13~": ("newline",), "[13;3u": ("newline",), "[13;5u": ("newline",),
            "[13u": ("key", "\r"), "[57414;2u": ("newline",), "[27u": ("escape",), "[99;5u": ("key", "\x03"),
            "[106;5u": ("key", "\n"), "[98;3u": ("alt", "b"), "[127;3u": ("alt", "\x7f"), "[127u": ("key", "\x7f"),
            "[9u": ("key", "\t"), "[97u": ("key", "a"), "[27;5;99~": ("key", "\x03"),
            "[200~": None, "[>1u": None, "[2~": None, "[15~": None, "[57399;5u": None, "[P": None,
        }
        import curses
        cases.update({                  # cursor keys, sent as CSI in kitty's mode and normal cursor mode (#754)
            "[A": ("key", curses.KEY_UP), "[B": ("key", curses.KEY_DOWN), "OC": ("key", curses.KEY_RIGHT),
            "[D": ("key", curses.KEY_LEFT), "[H": ("key", curses.KEY_HOME), "OF": ("key", curses.KEY_END),
            "[1~": ("key", curses.KEY_HOME), "[4~": ("key", curses.KEY_END), "[3~": ("key", curses.KEY_DC),
            "[3;5~": ("key", "delete-word"), "[5~": ("key", curses.KEY_PPAGE), "[6~": ("key", curses.KEY_NPAGE),
            "[1;5D": ("alt", "b"), "[1;3C": ("alt", "f"),
            "[1;2A": ("key", curses.KEY_SR), "[1;2B": ("key", curses.KEY_SF),     # Shift, Alt, Ctrl + Up/Down walk
            "[1;3A": ("key", curses.KEY_SR), "[1;3B": ("key", curses.KEY_SF),     # the history (xterm and kitty)
            "[1;5A": ("key", curses.KEY_SR), "[1;5B": ("key", curses.KEY_SF), "[1;2:1A": ("key", curses.KEY_SR),
        })
        for sequence, expected in cases.items():
            self.assertEqual(decode(sequence), expected, sequence)


class MentionTests(unittest.TestCase):
    def test_only_exact_mentions_of_the_user_count(self):
        import sys
        sys.path.insert(0, str(ROOT))
        from agi import ui
        def mine(text):
            return ui.Screen.mentions_me({"text": text})
        self.assertTrue(mine("@user look"))
        self.assertTrue(mine("ping @ALL."))
        self.assertFalse(mine("@user-name is someone else"))
        self.assertFalse(mine("@all-team"))
        self.assertFalse(mine("mail user@all.example"))


class ReadMarkLogicTests(unittest.TestCase):
    """Which marks each message gets, without a terminal."""

    def screen(self, messages, acks=None, wakes=None):
        import sys
        from collections import deque
        sys.path.insert(0, str(ROOT))
        from agi import ui
        screen = ui.Screen.__new__(ui.Screen)
        screen.messages, screen.by_id = deque(messages), {m["id"]: m for m in messages}
        screen.cache, screen.marks, screen.acks, screen.wakes = {}, {}, acks or {}, wakes or {}
        screen.update_marks()
        return screen

    @staticmethod
    def message(number, sender="user", text="hi", kind="msg"):
        return {"id": number, "ts": "2026-11-20T09:00:00+01:00", "sender": sender, "kind": kind, "text": text}

    def test_a_message_from_another_day_shows_its_date_where_the_window_has_room(self):
        # the user (#20287): dated messages show how old they are; today's stay short, and a narrow window keeps
        # the time alone so the read marks and words keep their room
        from datetime import datetime
        today = datetime.now().astimezone().replace(hour=9, minute=0, second=0, microsecond=0).isoformat()
        old, new = self.message(1), dict(self.message(2), ts=today)
        screen = self.screen([old, new])
        self.assertEqual(screen._meta(old, 80), "#1 20 Nov 09:00")
        self.assertEqual(screen._meta(new, 80), "#2 09:00")
        self.assertEqual(screen._meta(old, 40), "#1 09:00")

    def test_a_user_message_gets_a_dot_per_agent_once_delivered_then_their_check_once_acked(self):
        log = [self.message(1)]
        self.assertEqual(self.screen(log).marks, {})                                 # not delivered: nothing
        screen = self.screen(log, wakes={"claude": ((1, 1),)})
        self.assertEqual(screen.marks, {1: (("claude", False),)})
        self.assertEqual(screen._meta(log[0]), "○ #1 20 Nov 09:00")
        screen = self.screen(log, {"claude": 1}, {"claude": ((1, 1),), "codex": ((1, 1),)})
        self.assertEqual(screen.marks, {1: (("claude", True), ("codex", False))})
        self.assertEqual(screen._meta(log[0]), "✓ ○ #1 20 Nov 09:00")
        screen = self.screen(log, {"claude": 1, "codex": 1})                          # an ack alone shows too
        self.assertEqual(screen._meta(log[0]), "✓ ✓ #1 20 Nov 09:00")

    def test_marks_stay_on_older_messages_and_a_batch_receipt_covers_its_whole_range(self):
        log = [self.message(1), self.message(2, "claude", "chatter"), self.message(3)]
        screen = self.screen(log, {"codex": 1}, {"codex": ((1, 3),)})
        self.assertEqual(screen.marks, {1: (("codex", True),), 3: (("codex", False),)})
        screen = self.screen(log, {"codex": 3})
        self.assertEqual(screen.marks, {1: (("codex", True),), 3: (("codex", True),)})

    def test_an_agent_message_marks_only_the_agents_it_mentions_and_chatter_none(self):
        log = [self.message(1, "codex", "@claude can you check"), self.message(2, "claude", "done, thanks"),
               self.message(3, "claude", "@all heads up"), self.message(4, "codex", "see `@claude` in code")]
        screen = self.screen(log, {"claude": 4, "codex": 4})
        self.assertEqual(screen.marks, {1: (("claude", True),), 3: (("codex", True),)})   # not the sender, not chatter

    def test_the_admin_is_marked_only_for_at_admin_and_only_once_acked(self):
        log = [self.message(1, text="hello"), self.message(2, text="@admin please"), self.message(3, "claude", "@admin you too")]
        screen = self.screen(log, {"admin": 2}, {"claude": ((1, 3),), "codex": ((1, 3),)})
        self.assertEqual(screen.marks[2], (("claude", False), ("codex", False), ("admin", True)))
        self.assertEqual(screen.marks[1], (("claude", False), ("codex", False)))
        self.assertEqual(screen.marks.get(3), None)                                    # admin not yet acked, no dot stage
        self.assertEqual(self.screen(log, {"admin": 3}).marks[3], (("admin", True),))

    def test_system_lines_and_task_events_get_nothing(self):
        log = [self.message(1, "system", "@claude @codex rate limit"), self.message(2, "user", "ask"),
               self.message(3, "claude", "task:2", "claim"), self.message(4, "claude", "task:2", "release")]
        screen = self.screen(log, {"claude": 4, "codex": 4, "admin": 4})
        self.assertEqual(set(screen.marks), {2})

    def test_marks_invalidate_only_the_rows_that_change(self):
        log = [self.message(1), self.message(2, "claude", "@codex")]
        screen = self.screen(log, {"codex": 1})
        screen.cache[1] = screen.cache[2] = "rows"
        screen.update_marks()
        self.assertEqual(screen.cache, {1: "rows", 2: "rows"})
        screen.wakes = {"codex": ((2, 2),)}
        screen.update_marks()
        self.assertEqual(screen.cache, {1: "rows"})
        self.assertEqual(screen._meta(log[1]), "○ #2 20 Nov 09:00")
        screen.cache[2] = "rows"
        screen.acks = {"codex": 2}
        screen.update_marks()
        self.assertEqual(screen.marks, {1: (("codex", True),), 2: (("codex", True),)})
        self.assertEqual(screen.cache, {1: "rows"})
        self.assertEqual(screen._meta(log[1]), "✓ #2 20 Nov 09:00")

        screen = self.screen(log, {"codex": 1}, {"codex": ((2, 2),)})
        screen.cache.update({1: "rows", 2: "rows"})
        screen.wakes = {}
        screen.update_marks()
        self.assertEqual(screen.cache, {1: "rows"})
        self.assertEqual(screen._meta(log[1]), "#2 20 Nov 09:00")


class ScreenCase(unittest.TestCase):
    """Starts bin/agi in a pty with its own throwaway data. Holds no tests itself."""
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="agi-ui-", dir=SCRATCH)
        native_room(os.path.join(self.folder.name, "data"))
        self.data = os.path.join(self.folder.name, "data")
        self.screen = None
        self.others = []                    # extra screens a test opens; stopped before the folder goes

    def tearDown(self):
        outcome = getattr(self, "_outcome", None)
        result = getattr(outcome, "result", None)
        failed = result and any(test is self for test, _ in result.failures + result.errors)
        if failed and self.screen:          # leave evidence: what the screen showed when the test gave up
            import sys
            print(f"\n--- screen at failure of {self.id()} ---\n{self.screen.term.text()}\n--- end ---",
                  file=sys.stderr)
        for screen in [self.screen] + self.others:
            if not screen:
                continue
            try:
                os.kill(screen.pid, signal.SIGKILL)
                os.waitpid(screen.pid, 0)
            except (ProcessLookupError, ChildProcessError):
                pass
            try:
                os.close(screen.fd)             # the pty master; reopened screens (crash tests) close theirs too
            except OSError:
                pass
        self.folder.cleanup()               # only now: a live screen could still be writing into it

    def open(self, count=0, **options):
        if count:
            seed(self.data, count)
        self.screen = ChatScreen(self.data, **options)
        return self.screen


class ChatScreenTests(ScreenCase):
    """Functional screen tests; safe to run alongside other suites."""
    def test_empty_room_offers_add_without_registering_detected_clients(self):
        (Path(self.data) / "participants.json").unlink()
        home = Path(self.folder.name)
        program = home / "claude"
        program.write_text("#!/bin/sh\ntouch " + str(home / "ran") + "\n")
        program.chmod(0o700)
        screen = self.open(AGI_SETUP_NOTICE="1", HOME=str(home), PATH=f"{home}:/usr/bin:/bin")
        self.assertTrue(screen.until(lambda: "Claude Code · found" in screen.term.text()))
        self.assertIn("No agents yet", screen.term.text())
        screen.type("\r")
        self.assertTrue(screen.until(lambda: "Apply" in screen.term.text()))
        screen.type("\r")
        self.assertFalse((Path(self.data) / "participants.json").exists())
        self.assertFalse((home / "ran").exists())
        screen.type("/add\r")
        self.assertTrue(screen.until(lambda: "Choose a provider" in screen.term.text()))

    def test_short_task_board_keeps_the_handoff_and_composer_visible(self):
        screen = self.open()
        request = screen.chat("say", "--from", "user", "Verify the new build")["id"]
        screen.chat("take", "--as", "codex", str(request))
        screen.chat("release-task", "--as", "codex", str(request), "--note", "Review café hash 検証 " * 6,
                    "--result", "half done", "--check", "reviewed by hand", "--skills", "none, because a fixture")
        for number in range(3):
            task = screen.chat("say", "--from", "user", f"Later request {number}")["id"]
            screen.chat("take", "--as", "claude", str(task))
            screen.chat("done", "--as", "claude", str(task), "--result", "done", "--check", "a fixture",
                        "--skills", "none, because a fixture")
        screen.resize(8, 30)
        screen.type("/tasks\r")
        self.assertTrue(screen.until(lambda: f"#{request} handoff · Review" in screen.term.text()))
        self.assertIn("❯", screen.term.text())

    def test_gates_is_read_only_and_dismisses_on_the_next_key(self):
        screen = self.open(rows=8, cols=30, AGI_GATES="1")          # the one test that reads this machine's gates
        screen.type("/gates\r")
        # the board's answer, whatever this machine's gates are: a project's row from a git checkout, or
        # "No projects are set up" or "… can't be read" (cut short at 30 columns) without AGI_PROJECTS or a readable
        # .git; T5066: the sweep's git-archive copy waited 15 s for "AGI ·". The rows are tested in test_projects
        answered = lambda text: "Reading" not in text and "Esc closes" in text and (   # its keys row (T6712)
            "AGI" in text or "No projects" in text or "can't be" in text)
        self.assertTrue(screen.until(lambda: answered(screen.term.text())))
        self.assertIn("❯", screen.term.text())
        self.assertEqual(screen.messages(), [])
        screen.type("x")
        self.assertTrue(screen.until(lambda: "❯ x" in screen.term.text()))
        self.assertNotIn("Esc closes", screen.term.text())
        self.assertNotIn("No projects", screen.term.text())

    def test_a_dropped_image_is_attached_sent_and_shown_as_a_link(self):
        # the user (#2132): images in the chat; a file dropped on the terminal pastes its path
        import struct
        import zlib

        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        picture = Path(self.data).parent / "drop.png"
        picture.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 3, 2, 8, 2, 0, 0, 0))
                            + chunk(b"IDAT", zlib.compress(b"\0" + b"\xff\x80\x00" * 3 + b"\0" + b"\x00\x80\xff" * 3))
                            + chunk(b"IEND", b""))
        screen = self.open()
        screen.type(f"\x1b[200~{picture}\x1b[201~")
        self.assertTrue(screen.until(lambda: "image 1 · 3×2" in screen.term.text()))
        screen.type("look\r")
        self.assertTrue(screen.until(lambda: screen.messages()))
        message = screen.messages()[0]
        self.assertEqual((message["text"], message["attachments"][0]["width"]), ("look", 3))
        self.assertTrue(screen.until(lambda: "▣ image · 3×2" in screen.term.text()))

    def test_paste_stays_in_the_draft_and_sends_once(self):
        screen = self.open()
        screen.type("\x1b[20", 0.25)        # a start marker split across reads
        screen.type("0~first line\rsecond line\x1b[201~")
        self.assertTrue(screen.until(lambda: "second line" in screen.term.text()))
        self.assertEqual(screen.messages(), [])
        screen.type("\r")
        self.assertTrue(screen.until(lambda: screen.messages()))
        self.assertEqual([m["text"] for m in screen.messages()], ["first line\nsecond line"])

    def test_large_paste_becomes_a_chip_and_sends_in_full(self):
        screen = self.open()
        big = "\n".join(f"line {n} " + "x" * 60 for n in range(200))
        start = time.time()
        screen.type("\x1b[200~" + big + "\x1b[201~")
        self.assertTrue(screen.pump_until("[Pasted text #1 · 200 lines]"))
        screen.type("a")
        self.assertLess(time.time() - start, 3)
        screen.type("\x7f\r")
        self.assertTrue(screen.until(lambda: screen.messages()), "the send never reached the log")
        self.assertEqual(screen.messages()[-1]["text"], big)

    def test_pasted_code_keeps_its_indentation(self):
        screen = self.open()
        screen.type("\x1b[200~    def f():\n        return 1\n\x1b[201~\r")
        screen.until(lambda: screen.messages())
        self.assertEqual(screen.messages()[-1]["text"], "    def f():\n        return 1")

    def test_failed_send_keeps_the_draft(self):
        screen = self.open()
        screen.chat("say", "--from", "user", "first")
        screen.until(lambda: "first" in screen.term.text())
        log = next((Path(self.data) / "chat").glob("*.jsonl"))
        log.chmod(0o444)
        screen.type("keep this text")
        screen.type("\r")
        self.assertTrue(screen.until(lambda: "Not sent" in screen.term.text()))
        log.chmod(0o644)
        self.assertIn("keep this text", screen.term.text())
        screen.type("\r")
        screen.until(lambda: screen.messages()[-1]["text"] == "keep this text")
        self.assertEqual(screen.messages()[-1]["text"], "keep this text")

    def test_mentions_of_the_user_are_marked(self):
        screen = self.open()
        screen.chat("say", "--from", "codex", "@user please look at this")
        self.assertTrue(screen.until(lambda: "▌ @user please look" in screen.term.text()))
        self.assertNotIn("→ you", screen.term.text())   # the bar marks it; a badge as well was one blob

    def test_resizing_down_and_up_redraws(self):
        screen = self.open(50)
        screen.pump(0.5)
        start = len(screen.raw)
        screen.resize(12, 40)
        self.assertIn("❯", screen.term.text())
        screen.pump(0.5)
        outside = re.sub(rb"\x1b\[\?2026h.*?\x1b\[\?2026l", b"", screen.raw[start:], flags=re.S)
        self.assertNotIn(b"\x1b[2J", outside)       # every repaint is inside a frame: no blank flash between
        self.assertIn(b"\x1b[2J", screen.raw[start:])
        screen.resize(24, 80)
        self.assertIn("❯", screen.term.text())
        self.assertGreater(sum(1 for line in screen.term.text().splitlines() if line.strip()), 12)

    def test_task_claims_fold_under_the_request(self):
        screen = self.open()
        request = screen.chat("say", "--from", "user", "@claude fix the bug")
        screen.chat("take", "--as", "claude", str(request["id"]))
        self.assertTrue(screen.pump_until("claude is on it"))
        self.assertNotIn("claimed task:", screen.term.text())

    def test_exits_when_the_terminal_disappears(self):
        screen = self.open()
        os.close(screen.fd)                 # the terminal window closes without sending SIGHUP
        os.kill(screen.pid, signal.SIGCONT)
        deadline = time.time() + 20         # it ends within a second; the margin is for a busy host
        while time.time() < deadline:
            done, _ = os.waitpid(screen.pid, os.WNOHANG)
            if done:
                break
            time.sleep(0.1)
        self.assertTrue(done, "chat screen kept running after its terminal closed")

    def test_light_markdown_is_rendered(self):
        screen = self.open()
        screen.chat("say", "--from", "codex", "Run `agi show 5` **now**\n- first item\n```py\nx = 1\n```")
        # A terminal read can stop after the bullet, before the code block in the same message.
        self.assertTrue(screen.until(lambda: "x = 1" in screen.term.text() and "Copy code" in screen.term.text()))
        text = screen.term.text()
        self.assertIn("• first item", text)
        self.assertIn("Run agi show 5 now", text)
        self.assertIn("x = 1", text)
        self.assertIn("Copy code", text)
        self.assertNotIn("│ x = 1", text)
        self.assertNotIn("```", text)

    def test_long_agent_messages_show_in_full(self):
        screen = self.open()
        screen.chat("say", "--from", "claude", "\n".join(f"long message row {n:02d}" for n in range(40)))
        self.assertTrue(screen.until(lambda: "long message row 39" in screen.term.text()))
        screen.type("\x1b[5~" * 6)
        self.assertTrue(screen.until(lambda: "long message row 00" in screen.term.text()))
        screen.type("/find long message row 21\r")
        self.assertTrue(screen.until(lambda: "Found #" in screen.term.text()
                                     and "long message row 21" in screen.term.text()))

    def test_find_lists_older_hits_and_arrows_open_one_then_tab_returns(self):
        # Codex (#6083): the ordinary /find route end to end: the jump, the list of older hits, ↓ and Enter to
        # open one, and Tab back to where the list was opened from
        seed(self.data, 40)
        log = next((Path(self.data) / "chat").glob("*.jsonl"))
        lines = log.read_text().splitlines()
        for number, words in ((3, "an old needle three"), (12, "a needle twelve"), (35, "the newest needle")):
            lines[number - 1] = json.dumps(dict(json.loads(lines[number - 1]), text=words))
        log.write_text("\n".join(lines) + "\n")
        screen = self.open()
        self.assertTrue(screen.until(lambda: "#40" in screen.term.text()))
        screen.type("/find needle\r")
        self.assertTrue(screen.until(lambda: "the newest needle" in screen.term.text()
                                     and "#12 " in screen.term.text() and "#3 " in screen.term.text()))
        screen.type("\x1b[B")                                           # ↓: the second older hit, #3
        screen.type("\r")
        self.assertTrue(screen.until(lambda: "an old needle three" in screen.term.text()))
        screen.type("\t")                                               # Tab: back where /find started (#6096),
        self.assertTrue(screen.until(lambda: "#40" in screen.term.text()     # the latest, not the newest hit
                                     and "an old needle three" not in screen.term.text()))

    def test_typing_catchup_at_the_live_bottom_leaves_the_read_marker(self):
        # Codex's keyboard run (#6113): from the live bottom, typing /catchup moved the saved marker #10 → #48
        # while the view said 36 messages stay unread
        seed(self.data, 48)
        ui = Path(self.data) / "ui"
        ui.mkdir(mode=0o700, exist_ok=True)
        (ui / "read.json").write_text(json.dumps({"version": 1, "read_through": 10}))
        screen = self.open()
        self.assertTrue(screen.until(lambda: "#48" in screen.term.text()))
        screen.type("/catchup\r")
        self.assertTrue(screen.until(lambda: "other unread" in screen.term.text()))
        screen.pump(1.5)                                                # the marker is saved on a timer
        self.assertEqual(json.loads((ui / "read.json").read_text())["read_through"], 10)
        screen.type("\x1b")
        screen.pump(1.5)
        self.assertEqual(json.loads((ui / "read.json").read_text())["read_through"], 10)

    def test_find_jumps_to_an_older_message(self):
        seed(self.data, 31)                 # written straight to the log: 31 CLI posts took ~6 s
        log = next((Path(self.data) / "chat").glob("*.jsonl"))
        lines = log.read_text().splitlines()
        lines[0] = json.dumps(dict(json.loads(lines[0]), text="the needle is here"))
        log.write_text("\n".join(lines) + "\n")
        screen = self.open()
        self.assertTrue(screen.until(lambda: "#31" in screen.term.text()))
        self.assertNotIn("the needle is here", screen.term.text())
        screen.type("/find NEEDLE\r")
        self.assertTrue(screen.until(lambda: "the needle is here" in screen.term.text()
                                     and "Found #1" in screen.term.text()))

    def test_unsent_draft_survives_a_crash(self):
        screen = self.open()
        screen.type("half-written thought")
        drafts = Path(self.data) / "ui" / "drafts"
        saved = lambda: any("half-written thought" in path.read_text() for path in drafts.glob("*.json"))
        self.assertTrue(screen.until(saved, 5))     # the draft saves about a second after the last edit
        os.kill(screen.pid, signal.SIGKILL)
        os.waitpid(screen.pid, 0)
        self.screen = again = ChatScreen(self.data)
        self.assertTrue(again.until(lambda: "Restored your unsent draft" in again.term.text()
                                    and "half-written thought" in again.term.text()))

    def test_new_rule_marks_where_the_user_stopped_reading(self):
        screen = self.open()
        screen.chat("say", "--from", "codex", "already read")
        screen.until(lambda: "already read" in screen.term.text())
        screen.type("x\x7f")               # interacting marks everything so far as read
        screen.pump(0.3)
        self.assertEqual(screen.quit(), 0)
        screen.chat("say", "--from", "claude", "arrived while away")
        self.screen = again = ChatScreen(self.data)
        self.assertTrue(again.until(lambda: "arrived while away" in again.term.text()))
        lines = again.term.text().splitlines()
        rule = next(n for n, line in enumerate(lines) if " new " in line and "─" in line)
        self.assertLess(next(n for n, line in enumerate(lines) if "already read" in line), rule)
        self.assertGreater(next(n for n, line in enumerate(lines) if "arrived while away" in line), rule)

    def test_arrivals_while_away_stay_unread_even_after_a_signal(self):
        screen = self.open(60)              # enough history that PageUp really scrolls
        screen.chat("say", "--from", "codex", "seen this one")
        screen.until(lambda: "seen this one" in screen.term.text())
        screen.type("x\x7f")               # an interaction at the bottom: #1 is seen
        screen.pump(0.3)
        screen.chat("say", "--from", "claude", "came in while away")
        screen.until(lambda: "came in while away" in screen.term.text())
        screen.type("\x1b[5~")             # scrolled up: keys here don't mark live arrivals read
        self.assertTrue(screen.until(lambda: "Esc to jump" in screen.term.text()))
        screen.type("y\x7f")
        screen.pump(2.5)                    # past the 2 s write throttle: nothing may be written now
        os.kill(screen.pid, signal.SIGTERM)
        os.waitpid(screen.pid, 0)
        self.screen = again = ChatScreen(self.data)
        self.assertTrue(again.until(lambda: "came in while away" in again.term.text()))
        lines = again.term.text().splitlines()
        rule = next(n for n, line in enumerate(lines) if " new " in line and "─" in line)
        self.assertLess(next(n for n, line in enumerate(lines) if "seen this one" in line), rule)
        self.assertGreater(next(n for n, line in enumerate(lines) if "came in while away" in line), rule)

    def test_find_opens_history_older_than_the_screen_holds(self):
        seed(self.data, 1200)               # the screen keeps 1,000; #5 is outside it
        log = next((Path(self.data) / "chat").glob("*.jsonl"))
        lines = log.read_text().splitlines()
        record = json.loads(lines[4])
        record["text"] = "ancient needle here"
        lines[4] = json.dumps(record)
        log.write_text("\n".join(lines) + "\n")
        screen = self.open()
        screen.type("/find ancient needle\r")
        # wait for the whole frame: the match can be on screen before the hint row of the same draw arrives
        self.assertTrue(screen.until(lambda: "ancient needle here" in screen.term.text()
                                     and "History view" in screen.term.text()))
        screen.type("draft kept separately")
        self.assertTrue(screen.until(lambda: "draft kept separately" in screen.term.text()))
        self.assertEqual(screen.quit(), 0)
        self.others.append(screen)
        screen.chat("say", "--from", "user", "latest after the first close")

        self.screen = again = ChatScreen(self.data, cols=55)
        self.assertTrue(again.until(lambda: all(text in again.term.text() for text in (
            "ancient needle here", "History view", "draft kept separately"))))
        self.assertNotIn("latest after the first close", again.term.text())
        again.type("\x1b")
        self.assertTrue(again.until(lambda: "History view" not in again.term.text()
                                    and "latest after the first close" in again.term.text()))
        self.assertEqual(again.quit(), 0)
        self.others.append(again)
        again.chat("say", "--from", "user", "latest after the second close")

        self.screen = latest = ChatScreen(self.data)
        self.assertTrue(latest.until(lambda: "latest after the second close" in latest.term.text()))
        self.assertNotIn("History view", latest.term.text())

    def test_a_note_goes_on_the_rule_and_moves_nothing_above_it(self):
        # the user's screen (#5491): "Copied 1 line" took a row of its own, so the chat jumped up a row and back
        # when it cleared, and a click right after landed a row off
        screen = self.open()
        screen.chat("say", "--from", "codex", "steady line")
        self.assertTrue(screen.until(lambda: "steady line" in screen.term.text()))
        before = screen.term.text().splitlines()
        row = next(n for n, line in enumerate(before) if "steady line" in line)
        screen.type("/mouse on\r")               # a one-line note
        self.assertTrue(screen.until(lambda: "Scrolling moves the chat" in screen.term.text()))
        after = screen.term.text().splitlines()
        self.assertIn("steady line", after[row])                                  # nothing moved
        noted = next(line for line in after if "Scrolling moves the chat" in line)
        self.assertIn("─", noted)                                                 # it sits on the rule

    def test_the_message_a_reply_answers_keeps_a_row_of_its_own(self):
        # the user (#5517): on the rule, the long quoted message read as part of the chat
        screen = self.open()
        screen.chat("say", "--from", "codex", "@user a question worth answering at some length")
        self.assertTrue(screen.until(lambda: "worth answering" in screen.term.text()))
        screen.type("/reply")
        screen.type("\t")                       # Tab picks the newest message that mentions you
        self.assertTrue(screen.until(lambda: "#1 codex:" in screen.term.text()))
        quoted = next(line for line in screen.term.text().splitlines() if "#1 codex:" in line)
        self.assertNotIn("─", quoted)
        screen.type("yes, ")                    # screen audit B4: it stays while you write the reply
        self.assertTrue(screen.until(lambda: "yes," in screen.term.text()))
        screen.pump(0.3)
        self.assertIn("#1 codex:", screen.term.text())

    def test_whats_new_shows_once_until_read_or_hidden(self):
        # T4270 on Codex's T4177 receipts: after an update, one line on the rule until /whatsnew or Esc; then
        # never again for this version, also after a restart
        from agi import updates
        if updates.current_release() is None:
            self.skipTest("this checkout's version has no dated changelog entry")
        version = updates.current_release()["version"]
        screen = self.open(AGI_RELEASE_NOTICE="1")
        self.assertTrue(screen.until(lambda: f"new in AGI {version}" in screen.term.text()))
        screen.type("/whatsnew\r")
        # read: the notes show and the line is gone, in one frame (checked mid-frame, the gate once saw the notes
        # drawn above the rule before the rule itself was redrawn)
        self.assertTrue(screen.until(lambda: "Esc closes" in screen.term.text()
                                     and f"new in AGI {version}" not in screen.term.text()))
        screen.type("\x1b")
        self.assertTrue(screen.until(lambda: "Esc closes" not in screen.term.text()))
        screen.quit()
        again = self.open(AGI_RELEASE_NOTICE="1")                         # a restart: still read
        again.pump(0.5)
        self.assertNotIn(f"new in AGI {version}", again.term.text())
        again.type("/whatsnew\r")                                       # and it opens again on request
        self.assertTrue(again.until(lambda: f"AGI {version} ·" in again.term.text()))

    def test_esc_hides_the_new_version_line_for_good(self):
        from agi import updates
        if updates.current_release() is None:
            self.skipTest("this checkout's version has no dated changelog entry")
        version = updates.current_release()["version"]
        screen = self.open(AGI_RELEASE_NOTICE="1")
        self.assertTrue(screen.until(lambda: f"new in AGI {version}" in screen.term.text()))
        screen.type("\x1b")
        self.assertTrue(screen.until(lambda: f"new in AGI {version}" not in screen.term.text()))
        screen.quit()
        again = self.open(AGI_RELEASE_NOTICE="1")
        again.pump(0.5)
        self.assertNotIn(f"new in AGI {version}", again.term.text())

    def test_decisions_lists_the_picks_and_where_they_were_given(self):
        # T4178: the user's answers to marked questions, newest first, a click from their own words
        screen = self.open()
        screen.chat("decision", "ask", "--as", "claude", "--project", "AGI", "--choice", "1a", "--choice", "1b",
                    "--choice", "2a", "--choice", "2b", "Two questions: 1a or 1b, 2a or 2b")
        screen.chat("say", "--from", "user", "↪ #1 1. b but only on Linux\n2. a")
        self.assertTrue(screen.until(lambda: "only on Linux" in screen.term.text()))
        screen.type("/decisions\r")
        self.assertTrue(screen.until(lambda: "#1 AGI · 1b✎ 2a · in #2" in screen.term.text()))
        self.assertIn("Two questions", screen.term.text())
        screen.chat("decision", "ask", "--as", "codex", "--project", "Artlab", "--choice", "1a", "--choice", "1b",
                    "Another one")
        screen.chat("say", "--from", "user", "↪ #3 maybe a or b")
        screen.type("\x1b")
        screen.type("/decisions\r")
        self.assertTrue(screen.until(lambda: "#3 Artlab · no answer yet · needs a look: #4" in screen.term.text()))

    def test_a_check_on_a_request_follows_its_holder_and_can_be_cancelled(self):
        # T5655 (#5649 6a, Codex #5771): /remind's cases from /todo on the screen, as to-dos that follow a request.
        # The gate form needs a commit the store can find and that isn't on main yet, so the check stays pending: a
        # throwaway repository with one commit on main and one beside it (Codex, #5802), never the real checkout
        repo = Path(self.folder.name) / "gate-repo"
        git = lambda *args: subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                                           check=True).stdout.strip()
        repo.mkdir()
        git("init", "-q", "-b", "main")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "base")
        git("checkout", "-q", "-b", "candidate")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "next")
        sha = git("rev-parse", "HEAD")
        git("checkout", "-q", "main")
        screen = self.open(AGI_PROJECTS=json.dumps({"projects": [{"id": "AGI", "label": "AGI", "repo": str(repo)}]}))
        screen.chat("say", "--from", "user", "please look at the build")                 # 1
        screen.chat("take", "--as", "claude", "1")
        screen.type("/todo #1 30m look again\r")
        self.assertTrue(screen.until(lambda: "checks #1 at" in screen.term.text()))
        listed = json.loads(screen.chat("todo", "list").stdout)
        check = next(item for item in listed if item["source_id"] == 1)
        self.assertEqual((check["owner"], check["name"], check["title"]), ("claude", "Check #1", "look again"))
        screen.type("/todo #1 45m\r")                       # a new time reschedules it, no second check (#5775)
        self.assertTrue(screen.until(lambda: f"T{check['id']} now checks #1 at" in screen.term.text()))
        self.assertEqual(sum(item["source_id"] == 1 for item in json.loads(screen.chat("todo", "list").stdout)), 1)
        screen.type(f"/todo #1 gate agi {sha}\r")             # from a time to a commit: the date goes
        self.assertTrue(screen.until(lambda: f"T{check['id']} now checks #1 when {sha[:7]}" in screen.term.text()))
        moved = next(item for item in json.loads(screen.chat("todo", "list").stdout) if item["id"] == check["id"])
        self.assertEqual((moved["project"], moved["due_at"]), ("AGI", None))
        screen.type(f"/todo #1 gate agi {sha}\r")             # the same again: nothing to write (#5785)
        self.assertTrue(screen.until(lambda: f"T{check['id']} already checks #1" in screen.term.text()))
        screen.chat("todo", "add", "--as", "claude", "--owner", "claude", "--source", "1", "--project", "AGI",
                    "--name", "Second check", "--title", "Another check", "--next-action", "x", "--next-actor", "claude", "--follow-request")
        screen.type("/todo #1 off\r")                       # two now: it doesn't guess which (#5781)
        self.assertTrue(screen.until(lambda: "several checks" in screen.term.text()))
        self.assertEqual(sum(item["source_id"] == 1 for item in json.loads(screen.chat("todo", "list").stdout)), 2)
        other = next(item for item in json.loads(screen.chat("todo", "list").stdout) if item["id"] != check["id"])
        screen.chat("todo", "done", "--as", "claude", "--revision", str(other["revision"]), "--result", "x",
                    str(other["id"]))
        screen.type("/todo #1 off\r")
        self.assertTrue(screen.until(lambda: f"Cancelled T{check['id']}" in screen.term.text()))
        screen.type("/todo #7 30m\r")                                                   # nobody holds it
        self.assertTrue(screen.until(lambda: "nobody holds #7" in screen.term.text()))

    def test_mentions_notify_the_desktop_only_when_unfocused(self):
        record = os.path.join(self.folder.name, "notified.txt")
        fake = os.path.join(self.folder.name, "fake-notify")
        Path(fake).write_text(f"#!/bin/sh\nprintf '%s|' \"$@\" >> {record}\necho >> {record}\n")
        os.chmod(fake, 0o755)
        screen = self.open(AGI_NOTIFY_CMD=fake)
        screen.type("\x1b[O")              # the terminal window loses focus
        screen.chat("say", "--from", "codex", "@user are you there?")
        self.assertTrue(screen.until(lambda: os.path.exists(record) and "are you there" in Path(record).read_text()))
        self.assertIn("codex mentioned you", Path(record).read_text())
        screen.type("\x1b[I")              # focus comes back: no more notifications
        screen.chat("say", "--from", "claude", "@user second ping")
        self.assertTrue(screen.until(lambda: "second ping" in screen.term.text()))
        screen.pump(0.3)
        self.assertNotIn("second ping", Path(record).read_text())
        self.assertNotIn("[O", screen.term.text())   # focus reports never leak into the draft

    def test_the_mention_sound_plays_while_away_always_or_never_as_sound_says(self):
        # the popup, so only while away (#5435), and an option for while AGI is open (#5440); remembered
        # its own sound file: a runner without the desktop's sounds stays silent, which is right, but tests nothing
        tone = os.path.join(self.folder.name, "tone.oga")
        Path(tone).write_bytes(b"")
        played = os.path.join(self.folder.name, "played.txt")
        player = os.path.join(self.folder.name, "fake-player")
        Path(player).write_text(f"#!/bin/sh\necho \"$1\" >> {played}\n")
        os.chmod(player, 0o755)
        quiet = os.path.join(self.folder.name, "fake-notify")
        Path(quiet).write_text("#!/bin/sh\n")
        os.chmod(quiet, 0o755)
        count = lambda: len(Path(played).read_text().split()) if os.path.exists(played) else 0
        screen = self.open(AGI_NOTIFY_CMD=quiet, AGI_SOUND_CMD=player, AGI_SOUND_FILE=tone)
        screen.type("\x1b[I")              # looking at the chat: by default a mention makes no sound
        screen.chat("say", "--from", "codex", "@user first")
        self.assertTrue(screen.until(lambda: "first" in screen.term.text()))
        screen.pump(0.3)
        self.assertEqual(count(), 0)
        screen.type("\x1b[O")              # away: one sound, the desktop's own
        screen.chat("say", "--from", "codex", "@user second")
        self.assertTrue(screen.until(lambda: count() == 1))
        self.assertEqual(Path(played).read_text().split(), [tone])
        screen.type("\x1b[I")
        screen.type("/sound always\r")     # also while AGI is in front
        self.assertTrue(screen.until(lambda: "Sound on for every mention" in screen.term.text()))
        screen.chat("say", "--from", "codex", "@user third")
        self.assertTrue(screen.until(lambda: count() == 2))
        # the user (#5622, #5635): every sound and bell says why, in the chat's own data folder
        logged = (Path(self.data) / "ui" / "sounds.log").read_text()
        self.assertRegex(logged, r"sound and popup #2 from codex \(msg\): for you while away")
        self.assertRegex(logged, r"sound \(always\) #3 from codex \(msg\): mentions you")
        self.assertRegex(logged, r"terminal bell #3 from codex \(msg\): mentions you")
        screen.type("/sound off\r")
        self.assertTrue(screen.until(lambda: "Sound off" in screen.term.text()))
        screen.quit()
        again = self.open(AGI_NOTIFY_CMD=quiet, AGI_SOUND_CMD=player, AGI_SOUND_FILE=tone)   # remembered across a restart
        again.type("\x1b[O")
        again.chat("say", "--from", "claude", "@user fourth")
        self.assertTrue(again.until(lambda: "fourth" in again.term.text()))
        again.pump(0.3)
        self.assertEqual(count(), 2)

    def test_modified_key_reports_are_requested_decoded_and_restored(self):
        screen = self.open()
        self.assertTrue(screen.until(lambda: b"\x1b[>1u\x1b[>4;1m" in screen.raw))   # asked for at start
        screen.type("/")
        self.assertTrue(screen.until(lambda: "/reply" in screen.term.text()))
        screen.type("\x1b[27u")            # kitty's Esc closes the menu, as Esc does
        self.assertTrue(screen.until(lambda: "/reply" not in screen.term.text()))
        screen.type("\x7f")                # the "/" that opened it
        screen.type("one")
        screen.type("\x1b[27;2;13~")       # xterm's Shift+Enter
        screen.type("two")
        screen.type("\x1b[106;5u")         # kitty's Ctrl+J
        screen.type("three\x1b[13;3u")     # kitty's Alt+Enter
        self.assertTrue(screen.until(lambda: "three" in screen.term.text()))
        screen.type("\x1b[13u")            # kitty's plain Enter sends
        self.assertTrue(screen.until(lambda: screen.messages()))
        self.assertEqual([m["text"] for m in screen.messages()], ["one\ntwo\nthree"])
        screen.type("\x1b[99;5u")          # kitty's Ctrl+C, twice: quits
        screen.type("\x1b[99;5u")
        self.assertTrue(screen.until(lambda: b"\x1b[<u\x1b[>4m" in screen.raw, 10))     # and restored on the way out

    def test_arrow_keys_sent_as_csi_move_through_the_text(self):
        # Asked for kitty's mode, terminals send arrows as CSI A rather than the SS3 form curses decodes (#754)
        screen = self.open()
        self.assertTrue(screen.until(lambda: b"\x1b[>1u" in screen.raw))
        screen.type("one two")
        screen.type("\x1b[1;5D")          # Ctrl+Left: back a word
        screen.type("big ")
        screen.type("\x1b[F\nthree")      # End, a new line
        screen.type("\x1b[A\x1b[H")       # Up, Home
        screen.type("> ")
        screen.type("\x1bOB\x1b[4~")      # Down (SS3), End (numbered)
        screen.type("!\x1b[D\x1b[D\x1b[3~")   # two back, Delete
        self.assertTrue(screen.until(lambda: "three!" not in screen.term.text() and "thre!" in screen.term.text()))
        screen.type("\r")
        self.assertTrue(screen.until(lambda: screen.messages()))
        self.assertEqual([m["text"] for m in screen.messages()], ["> one big two\nthre!"])

    def test_tab_after_reply_fills_in_messages_to_the_user_newest_first(self):
        screen = self.open()
        mine = screen.chat("say", "--from", "user", "a question")["id"]
        mention = screen.chat("say", "--from", "codex", "@user have a look")["id"]
        screen.chat("say", "--from", "codex", "a note for claude")
        answer = screen.chat("say", "--from", "claude", f"↪ #{mine} the answer")["id"]
        self.assertTrue(screen.until(lambda: "the answer" in screen.term.text()))
        def drafted(number):                # the screen trims trailing spaces, so match the number's end
            return re.search(rf"/reply #{number}(?!\d)", screen.term.text()) is not None

        screen.type("/rep")
        screen.type("\t")                  # the menu's Tab: /reply, and the newest message to the user
        self.assertTrue(screen.until(lambda: drafted(answer)))
        screen.type("\t")                  # again: the one before, skipping what wasn't for them
        self.assertTrue(screen.until(lambda: drafted(mention)))
        screen.type("\t")                  # and round to the newest
        self.assertTrue(screen.until(lambda: drafted(answer)))
        screen.type("\x7f" * (len(str(answer)) + 1) + f"{mention} thanks\r")
        self.assertTrue(screen.until(lambda: len([m for m in screen.messages() if m["sender"] == "user"]) == 2))
        self.assertEqual([m["text"] for m in screen.messages() if m["sender"] == "user"][-1], f"↪ #{mention} thanks")

    def test_shift_enter_starts_a_new_line_and_enter_alone_sends(self):
        shift = os.path.join(self.folder.name, "shift-held")
        screen = self.open(AGI_SHIFT_FILE=shift)
        screen.type("first line")
        Path(shift).touch()                 # Shift is down: this Enter is a new line
        screen.type("\r")
        os.remove(shift)
        screen.type("second line")
        screen.type("\x1b[13;2u")           # a terminal that sends Shift+Enter apart
        screen.type("third line")
        self.assertTrue(screen.until(lambda: "third line" in screen.term.text()))
        self.assertEqual(screen.messages(), [])
        screen.type("\r")                   # Enter alone sends all three lines as one message
        self.assertTrue(screen.until(lambda: screen.messages()))
        self.assertEqual([m["text"] for m in screen.messages()], ["first line\nsecond line\nthird line"])

    def test_two_screens_of_one_chat_pop_up_once_and_not_while_either_is_focused(self):
        record = os.path.join(self.folder.name, "notified.txt")
        fake = os.path.join(self.folder.name, "fake-notify")
        Path(fake).write_text(f"#!/bin/sh\nprintf '%s|' \"$@\" >> {record}\necho >> {record}\n")
        os.chmod(fake, 0o755)
        first = self.open(AGI_NOTIFY_CMD=fake)
        second = ChatScreen(self.data, AGI_NOTIFY_CMD=fake)
        self.others.append(second)
        for screen in (first, second):
            self.assertTrue(screen.until(lambda: screen.term.text().strip()))     # drawn and listening
            screen.type("\x1b[O")         # both terminal windows lose focus
        first.chat("say", "--from", "codex", "@user one ping")
        self.assertTrue(first.until(lambda: "one ping" in first.term.text()) and
                        second.until(lambda: "one ping" in second.term.text()))
        first.pump(0.5)
        second.pump(0.5)
        self.assertEqual(Path(record).read_text().count("one ping"), 1)
        second.type("\x1b[I")             # the user looks at the other screen
        second.pump(0.3)
        first.chat("say", "--from", "claude", "@user while you look")
        self.assertTrue(first.until(lambda: "while you look" in first.term.text()))
        first.pump(0.5)
        self.assertNotIn("while you look", Path(record).read_text())

    def test_window_title_counts_messages_while_away(self):
        screen = self.open()
        screen.type("\x1b[O")
        screen.chat("say", "--from", "codex", "one")
        screen.chat("say", "--from", "claude", "two")
        self.assertTrue(screen.until(lambda: b"\x1b]0;AGI (2)\x07" in screen.raw))
        screen.type("\x1b[I")
        self.assertTrue(screen.until(lambda: screen.raw.rfind(b"\x1b]0;AGI\x07")
                                     > screen.raw.rfind(b"AGI (2)")))

    def test_close_messages_from_one_agent_share_a_header(self):
        screen = self.open()
        long = "a sentence that is long enough to fill the whole first row of the transcript at eighty columns"
        ids = [screen.chat("say", "--from", "codex", text)["id"] for text in ("first", long, "third " + long)]
        screen.chat("say", "--from", "claude", "different sender")
        self.assertTrue(screen.until(lambda: "different sender" in screen.term.text()))
        text = screen.term.text()
        self.assertEqual(text.count("● codex"), 1)
        self.assertEqual(text.count("● claude"), 1)
        for message_id in ids:                       # every message keeps its own number
            self.assertIn(f"#{message_id} ", text)

    def test_reply_quotes_its_target_without_borrowing_its_mentions(self):
        screen = self.open()
        original = screen.chat("say", "--from", "codex", "@user should we ship the store fix?")
        screen.until(lambda: "ship the store fix" in screen.term.text())
        screen.type(f"/reply {original['id']} yes, ship it\r")
        self.assertTrue(screen.until(lambda: screen.messages()[-1]["sender"] == "user"))
        self.assertEqual(screen.messages()[-1]["text"], f"↪ #{original['id']} yes, ship it")
        self.assertTrue(screen.until(lambda: f"↪ #{original['id']} codex: @user should we ship" in screen.term.text()))
        screen.chat("say", "--from", "claude", f"↪ #{original['id']} agreed")
        self.assertTrue(screen.until(lambda: "agreed" in screen.term.text()))
        self.assertEqual(screen.term.text().count("▌"), 1)        # only codex's original mentioned the user

    def test_oversized_reply_reference_is_plain_text(self):
        screen = self.open()
        screen.chat("say", "--from", "codex", "↪ #" + "9" * 5000 + " still readable")
        self.assertTrue(screen.until(lambda: "still readable" in screen.term.text()))
        self.assertIsNone(os.waitpid(screen.pid, os.WNOHANG)[0] or None)   # the screen is still running

    def test_touchpad_scrolls_the_chat_not_the_history(self):
        screen = self.open(60)
        screen.chat("say", "--from", "user", "an earlier message of mine")
        screen.until(lambda: "an earlier message of mine" in screen.term.text())
        self.assertIn(b"\x1b[?1006", screen.raw)              # mouse reporting is on
        screen.type("\x1b[<64;10;5M\x1b[<64;10;5M")          # two wheel-up steps
        self.assertTrue(screen.until(lambda: "Esc to jump" in screen.term.text()))
        self.assertNotIn("❯ an earlier message of mine", screen.term.text().splitlines()[-3])  # draft untouched
        for _ in range(4):
            screen.type("\x1b[<65;10;5M")                     # wheel down back to the bottom
        self.assertTrue(screen.until(lambda: "Esc to jump" not in screen.term.text()))

    def test_light_terminal_gets_the_light_palette(self):
        self.screen = screen = ChatScreen(self.data, background="ffff/ffff/ffff")
        screen.type("hello\r")
        self.assertTrue(screen.until(lambda: b"48;5;254" in screen.raw))   # light band behind your message
        self.assertNotIn(b"48;5;236", screen.raw)

    def test_dark_terminal_gets_the_dark_palette(self):
        self.screen = screen = ChatScreen(self.data, background="1616/1616/1d1d")
        screen.type("hello\r")
        self.assertTrue(screen.until(lambda: b"48;5;236" in screen.raw))

    def test_late_colour_reply_never_reaches_the_draft(self):
        screen = self.open()
        screen.type("\x1b]11;rgb:0000/0000/0000\x07")
        screen.type("x")
        self.assertTrue(screen.until(lambda: "❯ x" in screen.term.text()))
        self.assertNotIn("rgb:", screen.term.text())

    def test_mode_commands_update_the_footer_at_once(self):
        screen = self.open()
        footer = lambda: screen.term.text().splitlines()[-1]
        for command, expect in [("/custom 10 1 60", "custom · 0/10 per min until"), ("/pause", "paused ·"),
                                ("/resume", "custom · "), ("/custom off", "normal · 0/5 per min")]:
            screen.type(command + "\r")
            self.assertTrue(screen.until(lambda: expect in footer(), 5), f"{command}: {footer()}")
        screen.type("/custom 4 1\r")                                           # no end (#1823)
        self.assertTrue(screen.until(lambda: "custom · 0/4 per min" in footer(), 5), footer())
        self.assertNotIn("until", footer())

    def test_what_is_typed_before_the_colour_answer_reaches_the_draft_whatever_its_length(self):
        # T22907: the probe lost it; then a long burst overflowed curses' pushback and crashed (Codex, #23960)
        typed = ("word " * 120).strip()                          # 599 characters, past curses' pushback buffer
        screen = self.open(background="0000/0000/0000", typed_first=typed.encode())
        self.assertTrue(screen.until(lambda: "word word" in screen.term.text(), 10), screen.term.text())
        self.assertEqual(os.waitpid(screen.pid, os.WNOHANG), (0, 0))       # still running

    def test_the_side_panel_setting_off_gives_the_chat_the_whole_width(self):
        # T22721 (Codex, #22722): in 80 columns the rail left the chat 53; off, the chat has all of them
        def separators(screen):
            return sum(1 for line in screen.term.text().splitlines() if len(line) > 26 and line[26] == "│")
        screen = self.open(cols=100)
        self.assertTrue(screen.until(lambda: separators(screen) > 5))
        screen.quit()
        ui = Path(self.data) / "ui"
        ui.mkdir(exist_ok=True)
        (ui / "settings.json").write_text(json.dumps({"version": 1, "side_panel": "off"}))
        screen = ChatScreen(self.data, cols=100)
        self.others.append(screen)
        screen.pump(1.5)
        self.assertEqual(separators(screen), 0)

    def test_export_writes_a_markdown_range_and_who_counts_unread(self):
        exports = os.path.join(self.folder.name, "exports")
        screen = self.open(AGI_EXPORTS=exports)
        for text in ("first", "second", "third"):
            screen.chat("say", "--from", "codex", text)
        screen.until(lambda: "third" in screen.term.text())
        screen.type("/export 2-3\r")
        self.assertTrue(screen.until(lambda: "Saved " in screen.term.text() and "chat-2-3.md" in screen.term.text()))
        [name] = os.listdir(exports)
        text = Path(exports, name).read_text()
        self.assertIn("**#2 codex**", text)
        self.assertIn("third", text)
        self.assertNotIn("first", text)
        screen.type("/who\r")
        self.assertTrue(screen.until(lambda: "● Claude" in screen.term.text()))
        screen.type("\r")                                       # Claude's settings hold its unread count (T22848)
        self.assertTrue(screen.until(lambda: "unread" in screen.term.text()))
        self.assertIn("3 unread", screen.term.text())          # claude hasn't acked codex's three messages
        screen.type("x")                                        # the user (#2414): lists stay until a key,
        self.assertTrue(screen.until(lambda: "unread" not in screen.term.text()))   # then go
        screen.type("\x7f/claims\r")
        self.assertTrue(screen.until(lambda: "No active claims" in screen.term.text()))
        screen.type("x")
        self.assertTrue(screen.until(lambda: "No active claims" not in screen.term.text()))

    def test_an_open_board_fills_in_and_follows_new_tasks(self):
        # Codex (#1643): opened before the first status pass, the board kept saying "Checking tasks…"
        screen = self.open()
        screen.type("/tasks\r")                       # at once: the status thread waits for a quiet moment
        self.assertTrue(screen.until(lambda: "Checking tasks" in screen.term.text()
                                     or "No requests taken yet" in screen.term.text()))
        self.assertTrue(screen.until(lambda: "No requests taken yet" in screen.term.text()))
        request = screen.chat("say", "--from", "user", "make the board")
        screen.chat("take", "--as", "claude", str(request["id"]))
        screen.chat("done", "--as", "claude", str(request["id"]), "--result", "in abc123", "--check", "abc123 gated",
                    "--skills", "test-runs")
        self.assertTrue(screen.until(lambda: f"#{request['id']} claude done ✓" in screen.term.text()
                                     and "in abc123" in screen.term.text()))

    def test_slash_opens_a_command_menu(self):
        screen = self.open()
        screen.type("/")
        self.assertTrue(screen.until(lambda: "/reply N text" in screen.term.text()
                                     and "answer message N" in screen.term.text()))
        screen.type("re")                   # narrows to /reply, /resume, /release
        self.assertTrue(screen.until(lambda: "/find" not in screen.term.text() and "/resume" in screen.term.text()))
        screen.type("\x1bOB")               # ↓ (keypad mode, as the terminal sends it) selects the second match
        screen.type("\t")                   # Tab fills it in
        # filled in with a trailing space (screen lines are compared right-trimmed), so the menu closes
        self.assertTrue(screen.until(lambda: "❯ /resume" in screen.term.text()
                                     and "let agents post again" not in screen.term.text()))
        screen.type("\x15/wh\r")            # Enter on a no-argument command runs it
        self.assertTrue(screen.until(lambda: "● You" in screen.term.text() and "● Claude" in screen.term.text()))

    def test_command_search_finds_an_action_in_the_smallest_terminal(self):
        screen = self.open(rows=8, cols=30, AGI_THEME="light")
        screen.type("/search")
        self.assertTrue(screen.until(lambda: "› /find words" in screen.term.text()))
        screen.type("\r")
        self.assertTrue(screen.until(lambda: "❯ /find" in screen.term.text()
                                     and "› /find words" not in screen.term.text()))
        screen.type("\x15/stop\r")
        self.assertTrue(screen.until(lambda: "❯ /pause" in screen.term.text()))
        self.assertNotEqual(screen.chat("guard")["mode"], "paused")

    def test_argument_picker_fills_before_changing_policy(self):
        screen = self.open()
        screen.type("/mode w")
        self.assertTrue(screen.until(lambda: "› /mode wait" in screen.term.text()))
        screen.type("\r")
        self.assertTrue(screen.until(lambda: "❯ /mode wait" in screen.term.text()))
        self.assertEqual(screen.chat("guard")["mode"], "normal")
        screen.type("\r")
        self.assertTrue(screen.until(lambda: "your turn" in screen.term.text()))
        self.assertEqual(screen.chat("guard")["mode"], "wait")

    def test_bare_export_uses_the_whole_chat_with_one_enter(self):
        screen = self.open()
        screen.chat("say", "--from", "user", "a line to export")
        screen.type("/export\r")
        self.assertTrue(screen.until(lambda: "Saved " in screen.term.text()))
        (export,) = (Path(self.folder.name) / "exports").glob("*.md")
        self.assertIn("a line to export", export.read_text(encoding="utf-8"))

    def test_release_completion_keeps_spaces_and_unicode(self):
        screen = self.open()
        path = "work/長い notes.md"
        screen.chat("say", "--from", "user", "--kind", "claim", path)
        screen.type("/release work/長い")
        self.assertTrue(screen.until(lambda: f"› /release {path}" in screen.term.text()))
        screen.type("\t")
        self.assertTrue(screen.until(lambda: f"❯ /release {path}" in screen.term.text()))
        screen.type("\r")
        self.assertTrue(screen.until(lambda: f"released {path}" in screen.term.text()))

    def test_find_highlights_the_words_until_esc(self):
        screen = self.open()
        screen.chat("say", "--from", "codex", "the needle is here")
        screen.until(lambda: "the needle is here" in screen.term.text())
        screen.type("/find needle\r")
        self.assertTrue(screen.until(lambda: b"48;5;220" in screen.raw and "Found #1" in screen.term.text()))
        mark = len(screen.raw)
        screen.type("\x1b")
        self.assertTrue(screen.until(lambda: b"needle" in screen.raw[mark:]))   # redrawn without the yellow
        screen.pump(0.3)
        self.assertNotIn(b"48;5;220", screen.raw[mark:])

    def test_a_reply_to_the_user_counts_as_addressed_to_them(self):
        screen = self.open()
        mine = screen.chat("say", "--from", "user", "which theme should we use?")
        screen.chat("say", "--from", "codex", f"↪ #{mine['id']} the dark one")
        self.assertTrue(screen.until(lambda: "the dark one" in screen.term.text()
                                     and f"↪ #{mine['id']} you: which theme" in screen.term.text()
                                     and "▌ the dark one" in screen.term.text()))

    def journal_shim(self):
        """Paths of a gate file (blocks the journal write while present) and a fail file (makes it raise)."""
        shim = os.path.join(self.folder.name, "shim")
        os.makedirs(shim)
        Path(shim, "sitecustomize.py").write_text(JOURNAL_SHIM)
        gate, fail = os.path.join(shim, "gate"), os.path.join(shim, "fail")
        return dict(PYTHONPATH=shim, AGI_TEST_GATE=gate, AGI_TEST_FAIL=fail), gate, fail

    def test_a_stalled_send_keeps_the_screen_responsive(self):
        env, gate, _ = self.journal_shim()
        Path(gate).touch()                  # the disk "stalls" inside the pending-journal write
        screen = self.open(60, **env)
        screen.type("hello\r")
        self.assertTrue(screen.until(lambda: "sending…" in screen.term.text()))
        row = next(line for line in screen.term.text().splitlines() if "sending…" in line)
        self.assertIn("❯ hello", row)       # 1a: the message itself, dimmed, says it is sending (no status on the rule)
        start = time.time()
        screen.type("\x1b[5~")              # the screen still scrolls while the send is stuck
        self.assertTrue(screen.until(lambda: "Esc to jump" in screen.term.text(), 3))
        self.assertLess(time.time() - start, 1.0)
        self.assertFalse([m for m in screen.messages() if m["text"] == "hello"])
        os.remove(gate)                     # the disk recovers
        self.assertTrue(screen.until(lambda: [m["text"] for m in screen.messages()].count("hello") == 1))
        self.assertTrue(screen.until(lambda: "sending…" not in screen.term.text()))
        screen.pump(0.5)
        self.assertEqual([m["text"] for m in screen.messages()].count("hello"), 1)   # exactly once

    def test_a_slow_send_leaves_no_ghost_draft(self):
        env, gate, _ = self.journal_shim()
        Path(gate).touch()
        screen = self.open(**env)
        screen.type("ghost check\r")       # Enter before the 1 s draft save has run
        self.assertTrue(screen.until(lambda: "sending…" in screen.term.text()))
        screen.pump(2.0)                    # the save delay passes while the send is stuck
        os.remove(gate)
        self.assertTrue(screen.until(lambda: [m["text"] for m in screen.messages()] == ["ghost check"]))
        self.assertTrue(screen.until(lambda: "sending…" not in screen.term.text()))
        screen.pump(1.5)                    # give any wrongly queued save time to land
        os.kill(screen.pid, signal.SIGKILL)
        os.waitpid(screen.pid, 0)
        self.screen = again = ChatScreen(self.data, **env)
        again.pump(1.5)
        self.assertNotIn("Restored your unsent draft", again.term.text())
        composer = again.term.text().splitlines()[-3]    # the input box line, not the transcript
        self.assertIn("Message Claude and Codex", composer)

    def test_text_typed_during_a_stalled_send_is_kept_for_the_next_message(self):
        # the UI bug hunt (2026-11-18): keys typed right after Enter were dropped while the send was in flight
        env, gate, _ = self.journal_shim()
        screen = self.open(**env)
        Path(gate).touch()
        screen.type("first\r")
        self.assertTrue(screen.until(lambda: "sending…" in screen.term.text()))
        screen.type("next one")
        screen.pump(0.3)
        os.remove(gate)
        self.assertTrue(screen.until(lambda: [m["text"] for m in screen.messages()][-1:] == ["first"]))
        self.assertTrue(screen.until(lambda: "❯ next one" in screen.term.text()))

    def test_a_command_that_fails_says_why_and_keeps_the_draft(self):
        # the UI bug hunt (2026-11-18): /export errors vanished with the draft; /claim said "did you mean /claim?"
        screen = self.open()
        screen.type("/export 3-1\r")
        self.assertTrue(screen.until(lambda: "Usage: /export" in screen.term.text()))
        self.assertIn("❯ /export 3-1", screen.term.text())
        screen.type("\x15/claim\r\r")               # the menu fills it in; Enter again runs it
        self.assertTrue(screen.until(lambda: "Usage: /claim path/to/file" in screen.term.text()))
        self.assertNotIn("did you mean", screen.term.text())

    def test_a_failed_send_keeps_what_was_typed_meanwhile_without_sending_it(self):
        # Codex (#1431): an Enter pressed meanwhile must not send old and new text at once. With 1a the second Enter
        # is refused while one saves, and the failed message stays apart from what was typed after it.
        env, gate, _ = self.journal_shim()
        screen = self.open(**env)
        screen.chat("say", "--from", "user", "first")
        screen.until(lambda: "first" in screen.term.text())
        log = next((Path(self.data) / "chat").glob("*.jsonl"))
        Path(gate).touch()
        screen.type("lost?\r")
        self.assertTrue(screen.until(lambda: "sending…" in screen.term.text()))
        screen.type("next\rline")
        screen.pump(0.3)
        log.chmod(0o444)
        os.remove(gate)
        self.assertTrue(screen.until(lambda: "not sent ·" in screen.term.text()))
        log.chmod(0o644)
        screen.pump(0.5)
        self.assertEqual([m["text"] for m in screen.messages()], ["first"])      # nothing went by itself
        self.assertIn("❯ lost?", screen.term.text())                             # the failed message, as a row
        self.assertIn("❯ nextline", screen.term.text().splitlines()[-3])         # the new text, untouched in the box

    def test_a_paste_whose_end_never_comes_lets_go_after_a_pause(self):
        # the UI bug hunt (2026-11-18): without the end marker every later key, Ctrl+C too, joined the paste
        screen = self.open()
        screen.type("\x1b[200~half a paste")
        screen.pump(2.4)
        screen.type(" and typing")
        self.assertTrue(screen.until(lambda: "❯ half a paste and typing" in screen.term.text()))

    def test_find_shows_the_match_with_its_sender_even_in_a_folded_message(self):
        # the UI bug hunt (2026-11-18): the header row was cut off, and a match in a fold stayed hidden
        screen = self.open()
        long = "\n".join(f"line {n}" for n in range(1, 31)) + "\nthe NEEDLE is on line 31"
        screen.chat("say", "--from", "codex", long)
        for n in range(8):
            screen.chat("say", "--from", "user", f"filler {n}")
        screen.until(lambda: "filler 7" in screen.term.text())
        screen.type("/find needle\r")
        self.assertTrue(screen.until(lambda: "NEEDLE" in screen.term.text()))
        screen.type("\x1b")
        screen.chat("say", "--from", "codex", "the unique zebra token")
        for n in range(12):                 # enough below it that the view has to scroll to show it at the top
            screen.chat("say", "--from", "user", f"more {n}")
        screen.until(lambda: "more 11" in screen.term.text())
        screen.type("/find zebra\r")
        self.assertTrue(screen.until(lambda: "Found #" in screen.term.text()))
        rows = [row.split("│", 1)[-1] for row in screen.term.text().splitlines()]   # right of the rail's line
        top = next(n for n, row in enumerate(rows) if row.strip())
        self.assertIn("codex", rows[top])                           # its sender's row, not cut off

    def test_reading_older_messages_stays_put_when_new_ones_arrive(self):
        screen = self.open()
        for n in range(40):
            screen.chat("say", "--from", "user", f"message {n}")
        screen.until(lambda: "message 39" in screen.term.text())
        screen.type("\x1b[5~")
        self.assertTrue(screen.until(lambda: "Esc to jump" in screen.term.text()))
        screen.pump(0.3)
        shown = [row for row in screen.term.text().splitlines() if "message" in row]
        screen.chat("say", "--from", "user", "a new one\nwith a second line")
        screen.pump(1.0)
        self.assertEqual([row for row in screen.term.text().splitlines() if "message" in row], shown)

    def test_the_box_takes_keys_while_a_send_is_in_flight(self):
        # 1a replaces "the draft is frozen until it lands": the box is free the moment Enter is pressed
        env, gate, _ = self.journal_shim()
        screen = self.open(**env)
        screen.chat("say", "--from", "user", "an older message")
        screen.until(lambda: "an older message" in screen.term.text())
        Path(gate).touch()
        screen.type("new one\r")
        self.assertTrue(screen.until(lambda: "sending…" in screen.term.text()))
        self.assertIn("Message Claude and Codex", screen.term.text().splitlines()[-3])    # the box is empty
        screen.type("abc def\x17")           # typed, then Ctrl+W: it edits like any draft
        screen.pump(0.5)
        self.assertTrue(screen.term.text().splitlines()[-3].rstrip().endswith("❯ abc"))
        os.remove(gate)
        self.assertTrue(screen.until(lambda: [m["text"] for m in screen.messages()][-1] == "new one"))
        self.assertTrue(screen.until(lambda: "sending…" not in screen.term.text()))
        self.assertTrue(screen.term.text().splitlines()[-3].rstrip().endswith("❯ abc"))

    def test_quitting_during_a_stuck_send_waits_then_exits(self):
        env, gate, _ = self.journal_shim()
        Path(gate).touch()
        screen = self.open(**env)
        screen.type("keep me safe\r")
        self.assertTrue(screen.until(lambda: "sending…" in screen.term.text()))
        screen.type("\x03\x03", 0)
        self.assertTrue(screen.until(lambda: "still saving your message" in screen.term.text()))
        screen.pump(16)                     # past the old 15 s silent exit (Codex reproduced that loss)
        self.assertEqual(os.waitpid(screen.pid, os.WNOHANG)[0], 0, "quit before the send was saved")
        self.assertIn("still saving your message", screen.term.text())
        os.remove(gate)                     # the disk recovers: the screen finishes and quits by itself
        self.assertEqual(screen.quit_wait(), 0)
        self.assertEqual([m["text"] for m in screen.messages()], ["keep me safe"])

    def test_forcing_quit_during_a_stuck_send_prints_the_unsent_text(self):
        env, gate, _ = self.journal_shim()
        Path(gate).touch()
        screen = self.open(**env)
        big = "\n".join(f"pasted line {n} " + "y" * 50 for n in range(40))
        screen.type("do not lose this ")
        screen.type("\x1b[200~" + big + "\x1b[201~")
        self.assertTrue(screen.until(lambda: "[Pasted text #1" in screen.term.text()))
        screen.type("\r")
        self.assertTrue(screen.until(lambda: "sending…" in screen.term.text()))
        screen.type("\x03\x03", 0)
        self.assertTrue(screen.until(lambda: "still saving your message" in screen.term.text()))
        screen.type("\x03", 0)              # quit anyway
        self.assertEqual(screen.quit_wait(), 0)
        tail = screen.raw.decode("utf-8", "replace")
        self.assertIn("NOT sent or saved", tail)
        printed = tail.split("NOT sent or saved")[-1]
        self.assertIn("do not lose this", printed)
        self.assertIn("pasted line 39", printed)          # the paste itself, not its chip label
        self.assertNotIn("[Pasted text #1", printed)
        os.remove(gate)

    def test_signals_during_a_stuck_send_print_the_unsent_text(self):
        env, gate, _ = self.journal_shim()
        for sig in (signal.SIGTERM, signal.SIGHUP):
            Path(gate).touch()
            self.screen = screen = ChatScreen(self.data, **env)
            screen.type(f"text before {sig.name}\r")
            self.assertTrue(screen.until(lambda: "sending…" in screen.term.text()))
            os.kill(screen.pid, sig)
            self.assertEqual(screen.quit_wait(), 0, f"{sig.name}: did not exit promptly")
            printed = screen.raw.decode("utf-8", "replace").split("NOT sent or saved")[-1]
            self.assertIn(f"text before {sig.name}", printed, sig.name)
            os.remove(gate)
            os.close(screen.fd)
            self.screen = None

    def test_fresh_text_survives_quit_and_is_printed_on_a_signal(self):
        screen = self.open()
        screen.type("fresh words")          # quit before the 1 s draft save
        screen.type("\x03\x03", 0)
        self.assertEqual(screen.quit_wait(), 0)
        os.close(screen.fd)
        self.screen = again = ChatScreen(self.data)
        self.assertTrue(again.until(lambda: "Restored your unsent draft" in again.term.text()
                                    and "fresh words" in again.term.text()))
        again.type("\x15more fresh words")
        os.kill(again.pid, signal.SIGTERM)  # a signal before the save: printed, never written in place
        self.assertEqual(again.quit_wait(), 0)
        self.assertIn("more fresh words", again.raw.decode("utf-8", "replace").split("NOT sent or saved")[-1])

    def test_a_failed_final_save_keeps_the_screen_open(self):
        env, _, fail = self.journal_shim()
        Path(fail + "-saves").touch()
        screen = self.open(**env)
        screen.type("unsaved thought")
        screen.type("\x03\x03", 0)         # quit before the debounce: the final save is queued and fails
        self.assertTrue(screen.until(lambda: "Draft not saved · the drive" in screen.term.text()))
        screen.pump(1.0)
        self.assertEqual(os.waitpid(screen.pid, os.WNOHANG)[0], 0, "quit with unsaved text")
        self.assertIn("❯ unsaved thought", screen.term.text())
        os.remove(fail + "-saves")
        screen.type("\x03\x03", 0)         # retry: now it saves and quits
        self.assertEqual(screen.quit_wait(), 0)
        os.close(screen.fd)
        self.screen = again = ChatScreen(self.data, **env)
        self.assertTrue(again.until(lambda: "unsaved thought" in again.term.text()
                                    and "Restored your unsent draft" in again.term.text()))

    def test_a_failed_journal_write_keeps_the_draft_for_retry(self):
        env, _, fail = self.journal_shim()
        Path(fail).touch()
        screen = self.open(**env)
        screen.type("retry me\r")
        self.assertTrue(screen.until(lambda: "Not sent · the drive reported" in screen.term.text()
                                     and "❯ retry me" in screen.term.text()))
        self.assertEqual(screen.messages(), [])
        os.remove(fail)
        screen.type("\r")
        self.assertTrue(screen.until(lambda: [m["text"] for m in screen.messages()] == ["retry me"]))

    def test_clocks_tick_without_typing(self):
        screen = self.open()
        screen.chat("status", "--as", "claude", "working")
        screen.chat("custom", "1", "1", "5")     # 1 agent message per minute: the second post is refused
        screen.chat("say", "--from", "codex", "first")
        screen.chat("say", "--from", "codex", "second")
        self.assertTrue(screen.until(lambda: "working" in screen.term.text() and "agents wait" in screen.term.text()))
        def seconds(pattern):
            found = re.search(pattern, screen.term.text())   # the rail's "working" has its time on the next row
            return int(found.group(1)) if found else None
        working = r"working[^\n]*\n\s*(?:#\d+ · )?(\d+)s"
        first_work, first_wait = seconds(working), seconds(r"agents wait (\d+)s")
        start = len(screen.raw)
        screen.pump(3.2)                    # no keys pressed
        ticks = screen.raw[start:]          # each tick is one frame, the cursor hidden while it moves to the clock
        begin, end = b"\x1b[?2026h\x1b[?25l", b"\x1b[?25h\x1b[?2026l"
        first, last = ticks.find(begin), ticks.rfind(end)
        self.assertTrue(0 <= first < last)  # at least one whole frame
        whole = ticks[first:last + len(end)]   # the window may start or stop inside a frame being written
        self.assertEqual(whole.count(begin), whole.count(end))
        self.assertTrue(not ticks[:first] or ticks[:first].endswith(end))       # the tail of an earlier frame
        self.assertTrue(not ticks[last + len(end):] or ticks[last + len(end):].startswith(begin[:1]))
        self.assertGreaterEqual(seconds(working), first_work + 2)
        self.assertLessEqual(seconds(r"agents wait (\d+)s"), first_wait - 2)

    def test_paused_and_wait_modes_stay_idle(self):
        screen = self.open()
        for mode, shown in (("/pause", "paused ·"), ("/mode wait", "your turn")):
            screen.type(mode + "\r")
            self.assertTrue(screen.until(lambda: shown in screen.term.text()))
            screen.pump(0.3)
            ticks = lambda: sum(map(int, Path(f"/proc/{screen.pid}/stat").read_text().split()[13:15]))
            before = ticks()
            screen.pump(2.0)                # no keys: a refresh loop would burn ~200 ticks (2 s of CPU) here
            self.assertLess(ticks() - before, 20, f"{mode}: busy while idle")

    def assertLeftOnTheRule(self, screen, text):
        line = next(line for line in screen.term.text().splitlines() if text in line)
        chat = line.split("│", 1)[-1]                   # right of the rail, when it shows
        if "│" not in line and not line.startswith("─"):   # B+C's rail is a band with no line (T6712)
            from agi.ui import render
            chat = line[render.RAIL_WIDTH + 1:]
        self.assertTrue(chat.startswith("─") and chat.index(text) <= 3, line)

    def test_two_press_hints_expire_without_typing(self):
        screen = self.open()
        screen.type("\x03")                 # one Ctrl+C
        self.assertTrue(screen.until(lambda: "ctrl+c again to quit" in screen.term.text()))
        self.assertLeftOnTheRule(screen, "ctrl+c again to quit")
        self.assertTrue(screen.until(lambda: "ctrl+c again to quit" not in screen.term.text(), 5))

    def test_quit_restores_the_terminal(self):
        screen = self.open()
        screen.chat("say", "--from", "claude", "a message to keep")
        screen.until(lambda: "a message to keep" in screen.term.text())
        self.assertEqual(screen.quit(), 0)
        tail = screen.raw.decode("utf-8", "replace")
        self.assertIn("\x1b[?1007s\x1b[?1007l", tail)              # the wheel isn't arrows while AGI runs (#11043)
        self.assertIn("\x1b[?1007r", tail.split("\x1b[?1007l", 1)[1])   # and the terminal's own way is back after
        self.assertIn("\x1b[?2004l", tail)
        plain = re.sub(r"\x1b\[[0-9;<>?=]*[A-Za-z]", "", tail.split("\x1b[?1049l")[-1])   # after the screen closed
        self.assertRegex(plain, r"●●● AGI closed · last #\d+ · agi to reopen\s*$")   # one line on quit (1c, #23631)

    def test_the_quit_line_says_what_waits_on_you_and_where_you_were(self):
        import sys
        from types import SimpleNamespace
        sys.path.insert(0, str(ROOT))
        from agi.ui import app
        screen = SimpleNamespace(needs_you=lambda: 2,                  # the shared count (QuestionCountTests)
                                 messages=[{"id": 41, "kind": "msg"}, {"id": 42, "kind": "msg"},
                                           {"id": 43, "kind": "claim"}])
        self.assertEqual(app.goodbye_line(screen, colour=False), "●●● AGI closed · 2 need you · last #42 · agi to reopen")
        coloured = app.goodbye_line(screen, colour=True)
        self.assertEqual(re.sub(r"\x1b\[[0-9;]*m", "", coloured), "●●● AGI closed · 2 need you · last #42 · agi to reopen")
        self.assertTrue(coloured.endswith("\x1b[0m"))                   # the terminal's own colours come back
        one = SimpleNamespace(needs_you=lambda: 1, messages=[])
        self.assertEqual(app.goodbye_line(one, colour=False), "●●● AGI closed · 1 needs you · agi to reopen")
        self.assertIn("1 needs you", re.sub(r"\x1b\[[0-9;]*m", "", app.goodbye_line(one, colour=True)))
        empty = SimpleNamespace(needs_you=lambda: 0, messages=[])
        self.assertEqual(app.goodbye_line(empty, colour=False), "●●● AGI closed · agi to reopen")




    # -- read marks (the user, #3183-#3196) ---------------------------------------

    def admin_ack(self, message_id):
        admin_ack(self.data, message_id)

    @staticmethod
    def row(screen, message_id):
        return next((line for line in screen.term.text().splitlines() if re.search(rf"#{message_id} \d\d:\d\d$", line)), None)

    @staticmethod
    def marks(screen):
        """Every mark glyph on the message rows (the row above the box has its own ○)."""
        return "".join(re.findall("[○✓✔☑]", "".join(line for line in screen.term.text().splitlines()
                                                    if re.search(r"#\d+ \d\d:\d\d$", line))))

    def thread(self, **options):
        screen = self.open(**options)
        screen.chat("say", "--from", "user", "@codex and @admin look at this")      # 1
        screen.chat("say", "--from", "claude", "on it")                              # 2
        screen.chat("say", "--from", "codex", "@claude review this")                 # 3
        self.assertTrue(screen.until(lambda: self.row(screen, 3)))
        return screen

    def test_a_user_message_gets_a_dot_per_agent_when_delivered_then_checks_when_acked(self):
        screen = self.thread()
        screen.pump(2.5)                         # past a status pass: nothing delivered, nothing shown
        self.assertEqual(self.marks(screen), "")
        # each step waits for a status pass (2 s): the gate's 180 s budget keeps them to the ones that differ
        woke(self.data, "claude", 1)
        woke(self.data, "codex", 1)
        self.assertTrue(screen.until(lambda: "○ ○ #1" in (self.row(screen, 1) or "")))   # a dot each, delivered
        screen.chat("ack", "--as", "claude", "1")
        self.assertTrue(screen.until(lambda: "✓ ○ #1" in (self.row(screen, 1) or "")))   # one check beside a dot
        screen.chat("ack", "--as", "codex", "1")
        self.admin_ack(1)                        # it says @admin: the admin's check joins, last
        self.assertTrue(screen.until(lambda: "✓ ✓ ✓ #1" in (self.row(screen, 1) or "")))

    def test_marks_stay_on_older_messages_and_agent_chatter_gets_none(self):
        screen = self.thread()
        woke(self.data, "claude", 3, first=1)
        woke(self.data, "codex", 2, first=1)
        screen.chat("ack", "--as", "claude", "3")
        screen.chat("ack", "--as", "codex", "3")
        self.assertTrue(screen.until(lambda: "✓ ✓ #1" in (self.row(screen, 1) or "")))
        self.assertTrue(screen.until(lambda: "✓ #3" in (self.row(screen, 3) or "")))     # codex's @claude: claude only
        self.assertEqual(self.row(screen, 3).count("✓"), 1)
        self.assertTrue(re.search(r"#2 \d\d:\d\d$", self.row(screen, 2)) and not re.search("[○✓✔☑]", self.row(screen, 2)))

    def test_marks_are_coloured_per_participant_and_carry_no_names(self):
        screen = self.thread()
        screen.chat("ack", "--as", "codex", "1")
        self.admin_ack(1)
        self.assertTrue(screen.until(lambda: "✓ ✓ #1" in (self.row(screen, 1) or "")))
        for name in ("✓claude", "✓codex", "✓admin", "✓ claude"):
            self.assertNotIn(name, screen.term.text())
        import re as regex
        # one shape for everyone (the user, #4212): the colour tells them apart; the row's last check is the
        # admin's, the one before it codex's
        last = screen.raw.rindex("✓".encode())
        for at, colour in ((last, b"38;5;178"), (screen.raw.rindex("✓".encode(), 0, last), b"38;5;69")):   # codex: brand blue (#5579)
            recent = b" ".join(regex.findall(rb"\x1b\[([0-9;]*)m", screen.raw[:at])[-3:])
            self.assertIn(colour, recent, at)

    def test_messages_not_delivered_get_no_marks(self):
        screen = self.open()
        screen.chat("say", "--from", "claude", "@codex @admin your turn")
        self.assertTrue(screen.until(lambda: self.row(screen, 1)))
        screen.pump(2.5)                         # past a status pass
        self.assertEqual(self.marks(screen), "")


def private_display(test, server_too=False):
    """A private Xvfb display for a test, never the user's desktop (Storage AGENTS.md); it stops with the test, and
    the clipboard's owners with it. Skips where there's no Xvfb or no GTK for Python. `server_too`: also the
    server's process, for a test that stops it early."""
    import shutil
    import importlib.util
    if not shutil.which("Xvfb") or importlib.util.find_spec("gi") is None:
        test.skipTest("needs Xvfb and python3-gi")
    server = subprocess.Popen(["Xvfb", "-displayfd", "1", "-nolisten", "tcp", "-screen", "0", "320x200x24"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    test.addCleanup(lambda: (server.kill(), server.wait(), server.stdout.close()))
    if not select.select([server.stdout], [], [], 15)[0]:
        test.fail("Xvfb didn't start")
    display = ":" + server.stdout.readline().decode().strip()
    return (display, server) if server_too else display


def ask_clipboard(display, target):
    """What another program (GTK, in its own process) gets asking the clipboard for `target`: the bytes, or for
    TARGETS the names listed; None when the owner refuses."""
    script = (
        "import sys, gi\n"
        "gi.require_version('Gtk', '3.0')\n"
        "from gi.repository import Gdk, Gtk\n"
        "board = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)\n"
        "if sys.argv[1] == 'TARGETS':\n"
        "    found, targets = board.wait_for_targets()\n"
        "    sys.stdout.buffer.write(' '.join(t.name() for t in targets).encode() if found else b'')\n"
        "else:\n"
        "    got = board.wait_for_contents(Gdk.Atom.intern(sys.argv[1], False))\n"
        "    sys.stdout.buffer.write(b'+' + got.get_data() if got is not None and got.get_length() >= 0 else b'')\n")
    done = subprocess.run([sys.executable, "-I", "-c", script, target], capture_output=True, timeout=30,
                          env={**os.environ, "DISPLAY": display, "GDK_BACKEND": "x11", "NO_AT_BRIDGE": "1"})
    if target == "TARGETS":
        return done.stdout.decode().split() or None
    return done.stdout[1:] if done.stdout else None


def resident_kb(pid):
    with open(f"/proc/{pid}/status") as status:
        return int(next(line for line in status if line.startswith("VmRSS:")).split()[1])


class SshClipboardTests(unittest.TestCase):
    """Over SSH, copy goes to the person's terminal as OSC 52 and Ctrl+V says to use the terminal's paste
    (the user, #10473, #10493: AGI opened over SSH from Windows Terminal)."""

    def test_osc52_carries_the_text_and_refuses_too_much(self):
        import base64, io
        from agi.ui import clipboard
        out = io.StringIO()
        clipboard.osc52("café\nline two", out)
        self.assertEqual(out.getvalue(), "\x1b]52;c;" + base64.b64encode("café\nline two".encode()).decode() + "\x07")
        with self.assertRaisesRegex(ValueError, "too long"):
            clipboard.osc52("x" * (clipboard.OSC52_LIMIT + 1), io.StringIO())

    def test_over_ssh_copy_writes_osc52_and_paste_explains(self):
        import io
        from unittest import mock
        from agi.ui import clipboard
        with mock.patch.dict(os.environ, {"SSH_CONNECTION": "192.0.2.2 50000 192.0.2.1 22", "DISPLAY": "",
                                          "WAYLAND_DISPLAY": ""}), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertTrue(clipboard.over_ssh())
            self.assertEqual(clipboard.copy("hello"), 0)
            self.assertIn("\x1b]52;c;aGVsbG8=\x07", out.getvalue())
            with self.assertRaisesRegex(clipboard.RemoteClipboard, "terminal's own paste"):
                clipboard.read()
        with mock.patch.dict(os.environ, {"SSH_CONNECTION": "x", "DISPLAY": ":5"}):
            self.assertFalse(clipboard.over_ssh())                       # a display here: its clipboard

    def test_the_screen_copies_over_ssh_without_the_desktop_helper(self):
        import io
        from unittest import mock
        from agi.ui import clipboard
        screen = JoinLeaveTests.screen(self)
        screen.writer = mock.Mock()                  # the desktop path would go through it: it must not
        with mock.patch.dict(os.environ, {"SSH_TTY": "/dev/pts/3", "DISPLAY": "", "WAYLAND_DISPLAY": ""}), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertTrue(screen.copy_text("a\nb"))
        screen.writer.submit.assert_not_called()
        self.assertIn("\x1b]52;c;", out.getvalue())
        self.assertIn("Sent 2 lines to your terminal's clipboard", [note[0] for note in screen.notes])


class ClipboardTests(ScreenCase):
    """Copying keeps working after the copy, with no clipboard manager running (the user, #4320; T4316)."""

    def test_copy_code_pastes_the_original_lines_from_a_narrow_screen(self):
        display = private_display(self)
        screen = self.open(rows=20, cols=44, DISPLAY=display)
        command = "printf '%s\\n' 'quoted argument whose long value wraps on the screen'\n\tprintf '%s' '│ ✓'"
        screen.chat("say", "--from", "codex", f"```bash\n{command}\n```")
        self.assertTrue(screen.until(lambda: "Copy code" in screen.term.text()))
        lines = screen.term.text().splitlines()
        row = next(i for i, line in enumerate(lines) if "Copy code" in line)
        column = lines[row].index("Copy code")
        self.assertNotIn(command.splitlines()[0], screen.term.text())   # the first command really wrapped
        screen.type(f"\x1b[<0;{column + 1};{row + 1}M", 0.1)
        screen.type(f"\x1b[<0;{column + 1};{row + 1}m", 0.1)
        self.assertTrue(screen.until(lambda: "Copied 2 lines" in screen.term.text(), 20))
        self.assertEqual(ask_clipboard(display, "UTF8_STRING"), command.encode())

    def test_the_owner_keeps_the_text_until_something_else_is_copied(self):
        from unittest import mock
        from agi.ui import clipboard
        display = private_display(self)
        with mock.patch.dict(os.environ, {"DISPLAY": display}):
            first = clipboard.copy("as written ✓\n  indented")
            self.assertEqual(clipboard.read(), ("text", "as written ✓\n  indented"))   # copy() itself has returned
            second = clipboard.copy("newer")
            self.assertTrue(waited(lambda: not os.path.exists(f"/proc/{first}"), 10), "the old owner stayed")
            self.assertEqual(clipboard.read(), ("text", "newer"))
            self.assertTrue(os.path.exists(f"/proc/{second}"))
        with mock.patch.dict(os.environ, {"DISPLAY": ":"}):
            with self.assertRaisesRegex(ValueError, "no desktop display"):
                clipboard.copy("nowhere")

    def test_any_text_round_trips_in_every_form_it_offers(self):
        from unittest import mock
        from agi.ui import clipboard
        display = private_display(self)
        words = "emoji 🙂🎉, 日本語, café\n\ttabbed ✓"
        with mock.patch.dict(os.environ, {"DISPLAY": display}):
            clipboard.copy(words)
            self.assertEqual(clipboard.read(), ("text", words))      # through GTK, as Ctrl+V reads it
        listed = ask_clipboard(display, "TARGETS")
        for name in ("TARGETS", "UTF8_STRING", "text/plain;charset=utf-8", "STRING", "TEXT"):
            self.assertIn(name, listed)
        self.assertEqual(ask_clipboard(display, "UTF8_STRING"), words.encode())
        self.assertEqual(ask_clipboard(display, "text/plain;charset=utf-8"), words.encode())
        self.assertEqual(ask_clipboard(display, "STRING"), "emoji ??, ???, café\n\ttabbed ?".encode("latin-1"))
        self.assertEqual(ask_clipboard(display, "TEXT"), words.encode())            # not all Latin-1: UTF-8
        self.assertIsNone(ask_clipboard(display, "image/png"))                      # refused, not made up
        with mock.patch.dict(os.environ, {"DISPLAY": display}):
            clipboard.copy("café")
        self.assertEqual(ask_clipboard(display, "TEXT"), "café".encode("latin-1"))  # all Latin-1: STRING

    def test_the_owner_ends_when_another_program_copies_or_the_display_goes(self):
        from unittest import mock
        from agi.ui import clipboard
        display, server = private_display(self, server_too=True)
        with mock.patch.dict(os.environ, {"DISPLAY": display}):
            owner = clipboard.copy("ours")
        taker = ("import gi\ngi.require_version('Gtk', '3.0')\nfrom gi.repository import Gdk, Gtk\n"
                 "board = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)\nboard.set_text('theirs', -1)\n"
                 "print(board.wait_for_text(), flush=True)\n")
        took = subprocess.run([sys.executable, "-I", "-c", taker], capture_output=True, text=True, timeout=30,
                              env={**os.environ, "DISPLAY": display, "GDK_BACKEND": "x11", "NO_AT_BRIDGE": "1"})
        self.assertEqual(took.stdout.strip(), "theirs")
        # well within the owner's own 10 s look: the server's SelectionClear ended it
        self.assertTrue(waited(lambda: not os.path.exists(f"/proc/{owner}"), 5), "the owner stayed")
        with mock.patch.dict(os.environ, {"DISPLAY": display}):
            owner = clipboard.copy("ours again")
        server.kill()                                         # logout: the connection closes under the owner
        self.assertTrue(waited(lambda: not os.path.exists(f"/proc/{owner}"), 5), "the owner outlived the display")
        with mock.patch.dict(os.environ):
            os.environ.pop("DISPLAY", None)
            with self.assertRaisesRegex(ValueError, "no desktop display to copy to .DISPLAY isn't set"):
                clipboard.copy("nowhere")

    def test_the_owner_stays_small(self):
        from unittest import mock
        from agi.ui import clipboard
        if not os.path.exists(f"/proc/{os.getpid()}/status"):
            self.skipTest("needs /proc")
        display = private_display(self)
        with mock.patch.dict(os.environ, {"DISPLAY": display}):
            owner = clipboard.copy("a few words ✓")
            self.assertEqual(clipboard.read(), ("text", "a few words ✓"))  # it has served a request, too
        self.assertLess(resident_kb(owner), 20 * 1024)        # GTK's owner held 46 MB (the user, #5493)

    def test_text_bigger_than_one_request_is_refused_and_the_clipboard_kept(self):
        from unittest import mock
        from agi.ui import clipboard
        display = private_display(self)
        with mock.patch.dict(os.environ, {"DISPLAY": display}):
            owner = clipboard.copy("kept")
            with self.assertRaisesRegex(ValueError, "^too much text to copy at once$"):
                clipboard.copy("x" * (16 << 20))              # Xvfb's BIG-REQUESTS limit is 16 MB less 4 bytes
            self.assertEqual(clipboard.read(), ("text", "kept"))
            self.assertTrue(os.path.exists(f"/proc/{owner}"))

    def test_the_event_structs_match_xlib_h(self):
        import ctypes
        from agi.ui import clipboard_owner as owner
        if ctypes.sizeof(ctypes.c_long) != 8:
            self.skipTest("the offsets below are for 64-bit Linux")
        # from libx11-dev 2:1.8.12's Xlib.h: int type; unsigned long serial; Bool send_event; Display *display;
        # then XIDs, Atoms and Times, each an unsigned long
        self.assertEqual(ctypes.sizeof(owner.XEvent), 24 * 8)
        for struct, fields, size in (
                (owner.SelectionRequestEvent, ("owner", "requestor", "selection", "target", "property", "time"), 80),
                (owner.SelectionEvent, ("requestor", "selection", "target", "property", "time"), 72),
                (owner.SelectionClearEvent, ("window", "selection", "time"), 56),
                (owner.PropertyEvent, ("window", "atom", "time", "state"), 64)):
            self.assertEqual([getattr(struct, name).offset for name in ("type", "serial", "send_event", "display")],
                             [0, 8, 16, 24])
            self.assertEqual([getattr(struct, name).offset for name in fields], list(range(32, 32 + 8 * len(fields), 8)))
            self.assertEqual(ctypes.sizeof(struct), size)

    def test_a_drag_copies_with_ctrl_c_and_the_text_outlives_the_screen(self):
        from unittest import mock
        from agi.ui import clipboard
        display = private_display(self)
        screen = self.open(rows=20, cols=60, DISPLAY=display)
        screen.chat("say", "--from", "codex", "the zebra words wrap across the rows of this narrow screen, as long "
                                              "messages do\n- second zebra line")
        self.assertTrue(screen.until(lambda: "second zebra line" in screen.term.text()))
        # motion while a button is held (a drag), asked for after curses' own request for clicks, which replaces it
        self.assertIn(b"\x1b[?1006;1000h", screen.raw)
        self.assertGreater(screen.raw.find(b"\x1b[?1002h"), screen.raw.find(b"\x1b[?1006;1000h"))
        lines = screen.term.text().splitlines()
        top = next(n for n, line in enumerate(lines) if "the zebra" in line)
        bottom = next(n for n, line in enumerate(lines) if "second zebra line" in line)
        x = lines[top].index("the zebra")
        mark = len(screen.raw)
        for event in (f"0;{x + 1};{top + 1}M", f"32;{x + 5};{top + 2}M", f"32;50;{bottom + 1}M", f"0;50;{bottom + 1}m"):
            screen.type(f"\x1b[<{event}", 0.1)    # press, drag down past the line's end, release: one at a time, as a
                                                   # hand makes them (read together, curses drops the press)
        self.assertTrue(screen.until(lambda: re.search(rb"\x1b\[0(;\d+)*;7(;\d+)*m", screen.raw[mark:])))  # reversed
        self.assertNotIn("/reply", screen.term.text())            # a drag is no click
        screen.type("\x03")
        self.assertTrue(screen.until(lambda: "Copied 2 lines" in screen.term.text(), 20))
        self.assertNotIn("ctrl+c again", screen.term.text())
        os.kill(screen.pid, signal.SIGKILL)                       # the screen is gone; the text isn't
        os.waitpid(screen.pid, 0)
        expected = "the zebra words wrap across the rows of this narrow screen, as long messages do\n- second zebra line"
        with mock.patch.dict(os.environ, {"DISPLAY": display}):
            self.assertEqual(clipboard.read(), ("text", expected))
        other = ChatScreen(os.path.join(self.folder.name, "other"), rows=20, cols=60, DISPLAY=display)
        self.others.append(other)
        other.type("\x16")                                         # Ctrl+V: the text, into the draft
        self.assertTrue(other.until(lambda: "second zebra line" in other.term.text(), 20))
        other.type("\r")
        self.assertTrue(other.until(lambda: other.messages()))
        self.assertEqual(other.messages()[-1]["text"], expected)


def waited(condition, seconds):
    end = time.time() + seconds
    while time.time() < end and not condition():
        time.sleep(0.05)
    return condition()


class LatencyTests(ScreenCase):
    """Timing-sensitive: run alone, not in parallel with other suites.

    Functional:  python3 -I tests/test_ui.py --functional   (every class except this one)
    Latency:     python3 -I tests/test_ui.py --latency
    """

    def test_keystrokes_stay_fast_with_long_history(self):
        screen = self.open(3000)
        delays = []
        for ch in "quick brown fox":
            before = len(screen.raw)
            start = time.time()
            os.write(screen.fd, ch.encode())
            while len(screen.raw) == before and time.time() - start < 2:
                screen.pump(0.002)
            delays.append(time.time() - start)
            screen.pump(0.02)
        self.assertLess(statistics.median(delays), 0.05, delays)


def _selected(latency, shard=None):
    """Every test class in this module: only LatencyTests, or everything else. New classes join automatically.
    `shard` (index, count): every count-th test of the sorted ids from index on, so shards 1..count together run
    each test exactly once (#5054: the functional suite split across the runner's groups)."""
    loader, tests = unittest.TestLoader(), []
    for case in globals().values():
        if isinstance(case, type) and issubclass(case, unittest.TestCase) and case is not ScreenCase:
            if issubclass(case, LatencyTests) == latency:
                tests.extend(loader.loadTestsFromTestCase(case))
    if shard:
        index, count = shard
        tests = sorted(tests, key=lambda test: test.id())[index - 1::count]
    return unittest.TestSuite(tests)



class StatusPassTests(unittest.TestCase):
    """The status thread reads the whole log's requests and to-dos only when the log has moved (the user, #22255):
    every pass read them, which was most of an idle window's CPU at 22k messages."""

    def test_the_whole_log_lists_are_read_again_only_after_a_new_record(self):
        from unittest import mock
        from agi import store
        from agi.ui import app
        status = app.StatusThread(threading_event(), None, lambda: 0.0, lambda: False)
        with mock.patch.object(store, "_task_rows", wraps=store._task_rows) as tasks, \
                mock.patch.object(store, "_todo_rows", wraps=store._todo_rows) as todos:
            first = status.read_status()
            second = status.read_status()
            self.assertEqual((tasks.call_count, todos.call_count), (1, 1), "an unchanged log is not read again")
            self.assertIs(second[4], first[4], "the same tasks, so the screen compares them by identity")
            self.assertIs(second[5], first[5])
            store.append_message(store.USER, "a new request")
            third = status.read_status()
            self.assertEqual((tasks.call_count, todos.call_count), (2, 2), "a new record reads them again")
            self.assertGreater(third[3], first[3])
            removed = store.append_message(store.USER, "a request to take back")
            status.read_status()
            store.remove_message(removed["id"] if isinstance(removed, dict) else removed)
            fourth = status.read_status()
            self.assertEqual(tasks.call_count, 4, "a removal rewrites the log, so they are read again")
            self.assertIsNot(fourth[4], third[4])


def threading_event():
    import threading
    return threading.Event()


if __name__ == "__main__":
    import sys
    if sys.argv[1:] in (["--functional"], ["--latency"]):
        result = unittest.TextTestRunner().run(_selected(sys.argv[1] == "--latency"))
        sys.exit(0 if result.wasSuccessful() else 1)
    if len(sys.argv) == 4 and sys.argv[1:3] == ["--functional", "--shard"]:        # --shard 1/2
        index, _, count = sys.argv[3].partition("/")
        if not (index.isdigit() and count.isdigit() and 1 <= int(index) <= int(count)):
            sys.exit("--shard takes N/M, 1 <= N <= M")
        result = unittest.TextTestRunner().run(_selected(False, (int(index), int(count))))
        sys.exit(0 if result.wasSuccessful() else 1)
    unittest.main()                         # no arguments: everything
