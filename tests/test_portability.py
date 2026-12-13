"""Keep personal directories out of code, documentation and tests, even in a source archive."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
HOME = re.compile(r"/(?:home|Users)/([A-Za-z0-9._-]+)")
# These test fixtures render paths or check command arguments without accessing the paths.
EXAMPLES = {"tests/test_ui.py": {"x"}, "tests/test_ui_layout.py": {"someone"},
            "tests/test_access.py": {"me"}, "tests/test_todo_tasks.py": {"example"}}


def personal(path, line):
    return any(user not in EXAMPLES.get(path, ()) for user in HOME.findall(line))


class PortableTreeTests(unittest.TestCase):
    def test_examples_are_local_to_their_fixture(self):
        path = "/" + "home/x/chat"
        self.assertTrue(personal("docs/Using.md", path))
        self.assertFalse(personal("tests/test_ui.py", path))
        self.assertTrue(personal("tests/test_ui.py", path.replace("/x/", "/account/")))

    def test_source_tree(self):
        hits = []
        for folder in ("agi", "bin", "docs", "tests", "tools", ".github", "."):
            base = ROOT / folder
            for file in base.rglob("*") if folder != "." else base.glob("*"):
                if not file.is_file() or file.is_symlink() or "__pycache__" in file.parts:
                    continue
                if file.suffix not in (".md", ".py", ".yml", ".sh", ".txt") and folder != "bin":
                    continue
                path = file.relative_to(ROOT).as_posix()
                for number, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
                    if personal(path, line):
                        hits.append(f"{path}:{number}")
        self.assertEqual(hits, [], "Use a temporary folder or a documented example.")


if __name__ == "__main__":
    unittest.main()
