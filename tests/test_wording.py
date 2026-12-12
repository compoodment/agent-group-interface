"""Words people read on screen follow the agreed glossary (T24270, settled in #24292, #24309; drift test T24440).
Every string constant in agi/ui that holds a space is checked, except docstrings; identifiers and saved field
names aren't text people read. An exception names the exact text and why it stays."""
import ast
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

RETIRED = {                                 # the retired word, and what to say instead
    "participant": (r"\bparticipants?\b", "agent"),
    "worktree": (r"\bworktrees?\b", "workspace"),
    "reachable": (r"\breachable\b", "listening, or last seen … ago"),
    "gate": (r"\bgates?\b", "checks, or merging"),
    "room": (r"\brooms?\b", "chat"),
    "adapter": (r"\badapters?\b", "its program"),
    "idle": (r"\bidle\b", "listening"),
    "away": (r"\baway\b", "last seen … ago, or not joined"),
    "delivery": (r"\bdelivery\b", "messages"),
}
# Text that may keep a retired word, with why. Typed commands keep their names until the coordinated rename.
ALLOWED = {
    "[add what when | #N 30m | #N gate PROJECT SHA | #N off]": "the /todo gate syntax people type",
    "Usage: /todo #N 30m [note] · /todo #N gate PROJECT SHA [note] · /todo #N off": "the /todo gate syntax people type",
    "Usage: /todo #N gate PROJECT SHA [note]": "the /todo gate syntax people type",
    "/todo /tasks /gates": "the /gates command's name",
    "away | always | off": "the /sound values people type: away is about you, not an agent",
    " · /sound away · /sound always · /sound off": "the /sound values people type",
    "Sound on while you're away from AGI": "about you being away, not an agent",
    "for you while away": "about you being away, not an agent",
    "when there's room": "space on screen, not a chat",
    "– Idle": "a merge board with nothing running, not an agent's state",
    " already has a key. To give it a new one, run agi participant ssh-remove ": "the agi participant command's name",
}


def strings():
    """(file, line, text) for every string constant with a space in agi/ui, docstrings left out."""
    for path in sorted((ROOT / "agi" / "ui").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                      if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                      and node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
                    and " " in node.value):
                yield path.name, node.lineno, node.value


def offences(texts):
    found = []
    for name, line, text in texts:
        for word, (pattern, instead) in RETIRED.items():
            if re.search(pattern, text, re.I) and text not in ALLOWED:
                found.append(f"{name}:{line}: {word!r} in {text[:60]!r}; say {instead}")
    return found


# A raw error on screen can carry an error number and a file path (Codex, #24585): notes go through text.reason or
# text.problem. These lines interpolate one for a reason.
RAW_ERROR_ALLOWED = {
    "clipboard_owner.py": "a standalone helper that can't import AGI; its parent shows the text through reason()",
    "secrets.py": "the agi secrets command's own exit line in a terminal, not the chat screen",
    "text.py": "reason() itself",
}


def raw_errors():
    """Lines in agi/ui that put an exception's own text into something people read."""
    found = []
    for path in sorted((ROOT / "agi" / "ui").glob("*.py")):
        if path.name in RAW_ERROR_ALLOWED:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.rstrip().endswith("# wording: ok"):    # a value that isn't an error, said so on its line
                continue
            code = line.split("#", 1)[0]
            if (re.search(r"\{(error|exc|exception|result|watcher\.error)\}|\bstr\((error|exc)\)", code)
                    and not re.search(r"\bin str\(error\)", code)):   # result: the status thread hands back errors
                found.append(f"{path.name}:{number}: {line.strip()[:80]}")
    return found


class WordingTests(unittest.TestCase):
    def test_no_raw_error_text_reaches_the_screen(self):
        self.assertEqual(raw_errors(), [])

    def test_no_retired_word_on_screen(self):
        self.assertEqual(offences(strings()), [])

    def test_the_check_catches_a_retired_word(self):
        # a deliberately bad string must fail, so a broken scan can't pass silently (T23838 point 4)
        self.assertEqual(len(offences([("x.py", 1, "Pause delivery for this participant")])), 2)
        self.assertEqual(offences([("x.py", 1, "Messages paused for this agent")]), [])

    def test_every_exception_is_still_needed(self):
        texts = {text for _, _, text in strings()}
        self.assertEqual(sorted(text for text in ALLOWED if text not in texts), [], "remove exceptions no longer used")


if __name__ == "__main__":
    unittest.main()
