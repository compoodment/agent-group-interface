"""Remote report links use the same path rules as a click in chat."""
import curses
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

from agi.ui import composer, render


class RemoteReport(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.enterContext(patch.object(render, "LINK_ROOT", str(self.root)))
        self.enterContext(patch.dict(os.environ, {"SSH_TTY": "/dev/pts/1", "DISPLAY": "", "WAYLAND_DISPLAY": "",
                                                "AGI_OPEN": ""}))
        self.screen = composer.Composer.__new__(composer.Composer)
        def background(work, then):
            try:
                result = work()
            except Exception as error:
                result = error
            then(result)
        self.screen.in_background = background
        self.screen.secret = None
        self.screen.draft = "unsent"
        self.screen.win = Mock()
        self.screen.win.getmaxyx.return_value = (24, 80)
        self.screen.note = Mock()
        self.path = self.root / "report.md"
        self.path.write_text("A report\n" + "another line\n"*50)

    def test_remote_report_opens_without_a_desktop_and_preserves_input(self):
        with patch("subprocess.Popen") as opener:
            self.screen.open_link(str(self.path))
            opener.assert_not_called()
        self.screen.key(curses.KEY_DOWN)
        self.screen.key("x")
        self.screen.paste("hello")
        self.assertEqual(self.screen.report.y, 1)
        self.screen.escape()
        self.assertIsNone(self.screen.report)
        self.assertEqual(self.screen.draft, "unsent")


    def test_html_report_shows_local_images_and_never_opens_external_resources(self):
        page = self.root / "page.html"
        image = self.root / "example.png"
        image.write_bytes((Path(__file__).resolve().parents[1] / "docs/images/agi-lockup-dark.png").read_bytes())
        page.write_text('<style>hidden</style><p>Visible</p><img src="example.png"><a href="example.png">Again</a>'
                        '<img src="https://example.com/image.jpg"><script>ignored</script><img src="../outside.png">')
        self.screen.open_link(str(page))
        viewer = self.screen.report
        self.assertEqual(viewer.content, "VisibleAgain")
        self.assertEqual(len(viewer.paths), 3)
        self.screen.key("]")
        self.assertIsInstance(viewer.content, tuple, str(viewer.content)[:100])
        w, h, rgb = viewer.content
        self.assertEqual(len(rgb), w*h*3)
        self.screen._put = Mock()
        viewer.draw(self.screen, 24, 80)
        self.assertGreater(self.screen._put.call_count, 2)
        self.screen.key("+")
        self.assertEqual(viewer.zoom, 2)
        self.screen.key("]")
        self.assertIn("only links inside", viewer.content)
        self.screen.key("]")
        self.assertEqual(viewer.index, 0)

    def test_relative_report_and_hidden_chat_focus(self):
        from agi.ui.screen import Screen
        with patch.dict(os.environ, {"AGI_LINK_BASE": str(self.root)}):
            self.screen.open_link("report.md")
            self.assertIsNone(render.safe_target("../outside")[0])
        self.assertIn("A report", self.screen.report.content)
        self.screen.desktop = Mock()
        self.screen.view = None
        self.screen.scroll = self.screen.seen = 0
        self.screen.last_id = 17
        with patch("curses.keyname", return_value=b"kxIN"):
            self.screen.key(500)
        self.screen.desktop.focused.assert_called_once_with(True)
        Screen.capture_seen(self.screen)
        self.assertEqual(self.screen.seen, 0)
        self.screen.escape()
        self.screen.focus(True)
        Screen.capture_seen(self.screen)
        self.assertEqual(self.screen.seen, 17)

    def test_wsl_with_a_display_retains_the_desktop_opener(self):
        folder = self.root / "subfolder"
        folder.mkdir()
        with patch.dict(os.environ, {"WSL_DISTRO_NAME": "Linux", "WAYLAND_DISPLAY": "wayland-0"}), \
                patch("subprocess.Popen") as opener:
            self.screen.open_link(str(folder))
            self.assertEqual(opener.call_args.args[0], ["xdg-open", str(folder)])

    def test_explicit_opener_takes_precedence(self):
        with patch.dict(os.environ, {"AGI_OPEN": "viewer"}), patch("subprocess.Popen") as opener:
            self.screen.open_link(str(self.path))
            self.assertEqual(opener.call_args.args[0], ["viewer", str(self.path)])

    def test_control_sequences_and_special_files(self):
        from agi.ui.report import read
        self.path.write_text("test\x1b[2J")
        self.assertNotIn("\x1b", read(self.path)[0])
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(ValueError, "regular file"):
            read(fifo)


if __name__ == "__main__":
    unittest.main()
