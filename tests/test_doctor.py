"""The doctor report names the running build only when the install carries one (T26595)."""
import contextlib
import io
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import doctor, runtime


class BuildLine(unittest.TestCase):
    def report_text(self, build):
        with mock.patch.object(runtime, "revision", return_value=build):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                doctor.report()
        return out.getvalue()

    def test_a_checkout_or_preview_reports_its_build(self):
        commit = "a" * 40
        self.assertIn(f"Build: {commit}", self.report_text(commit))

    def test_a_tagged_release_names_no_build(self):
        self.assertNotIn("Build:", self.report_text(None))


if __name__ == "__main__":
    unittest.main()
