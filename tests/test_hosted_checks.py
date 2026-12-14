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

    def test_only_modified_regular_markdown_can_be_a_prose_change(self):
        base = "a" * 40
        edited = b":100644 100644 1234567 abcdef0 M\0README.md\0"
        with patch.object(checks.subprocess, "run") as git:
            git.return_value.returncode = 0
            git.return_value.stdout = edited
            self.assertEqual(checks.changed(base), [b"README.md"])
            for record in (b":100644 000000 1234567 0000000 D\0docs/Guide.md\0",
                           b":100644 120000 1234567 abcdef0 T\0docs/Guide.md\0",
                           b":100644 100755 1234567 abcdef0 M\0docs/Guide.md\0",
                           b":100644 100644 1234567 abcdef0 M\0."):
                with self.subTest(record=record):
                    git.return_value.stdout = edited + record
                    self.assertEqual(checks.changed(base), [])
            git.return_value.returncode = 128
            self.assertEqual(checks.changed(base), [])

    def test_full_plan_runs_everything_and_propagates_failures(self):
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

    def test_shorter_plan_keeps_document_checks_and_schedule_stays_full(self):
        retained = sorted(Path("tests") / name for name in checks.DOC_CHECKS)
        files = [*retained, Path("tests/test_store.py"), Path("tests/test_ui.py")]
        with patch("builtins.print"), patch.object(Path, "glob", return_value=files), \
                patch.object(checks, "changed", return_value=[b"README.md"]), patch.object(checks.subprocess, "run") as run:
            run.return_value.returncode = 1
            self.assertEqual(checks.run("ui", "base", event="push"), 0)
            run.assert_not_called()
            self.assertEqual(checks.run("core", "base", event="pull_request"), 1)
            self.assertCountEqual([c.args[0] for c in run.call_args_list], [checks.command(path) for path in retained])
            run.reset_mock()
            for group in checks.GROUPS:
                self.assertEqual(checks.run(group, "base", event="schedule"), 1)
            self.assertCountEqual([c.args[0] for c in run.call_args_list],
                                  [checks.command(path) for path in files]
                                  + [[sys.executable, "tests/terminal_probe.py", "bin/agi"]])


if __name__ == "__main__":
    unittest.main()
