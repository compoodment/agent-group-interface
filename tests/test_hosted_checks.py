"""Exercise the hosted test plan without starting nested test suites."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import hosted_checks as checks


class HostedTests(unittest.TestCase):
    def test_exact_coverage(self):
        files = [Path(name) for name in ("test_ui_future.py", "test_new.py", "test_ui_drive_stall.py")]
        self.assertEqual(checks.partition(files), {"ui": files[:1], "core": files[1:]})
        for bad in ([], files[:1], files + files):
            with self.assertRaises(ValueError):
                checks.partition(bad)
        workflow = Path(checks.__file__).parents[1] / ".github/workflows/check.yml"
        self.assertIn("group: [" + ", ".join(checks.GROUPS) + "]", workflow.read_text())

    def test_unknown_and_mixed_changes_stay_full(self):
        docs = [b"docs/Architecture.md", b"README.md"]
        self.assertTrue(checks.prose_only(docs))
        self.assertFalse(checks.prose_only([]))
        for path in (b"docs/topics/commands.md", b".github/workflows/check.yml",
                     b"CHANGELOG.md", b"agi/store.py", b"docs/intro.md\nother"):
            self.assertFalse(checks.prose_only(docs + [path]))

    def test_prose_still_runs_everything_and_propagates_failures(self):
        files = [Path("tests") / name for name in ("test_ui.py", "test_ui_state.py",
                                                   "test_ui_drive_stall.py", "test_store.py")]
        with patch("builtins.print"), patch.object(Path, "glob", return_value=files), patch.object(checks, "changed", return_value=[b"README.md"]), \
                patch.object(checks.subprocess, "run") as run:
            run.return_value.returncode = 1
            for group in checks.GROUPS:
                self.assertEqual(checks.run(group, "base"), 1)
        self.assertCountEqual([c.args[0][1:] for c in run.call_args_list], [
            ["-I", str(files[0]), "--functional"], [str(files[1]), "-q"],
            ["-I", str(files[2]), "-q"], [str(files[3]), "-q"], ["tests/terminal_probe.py", "bin/agi"]])


if __name__ == "__main__":
    unittest.main()
