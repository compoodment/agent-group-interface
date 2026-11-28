""
import os
import re
import subprocess
import threading
import time

from agi import store

SECONDS = 1.5

_TODO = re.compile(r"(?<![\w/#=.-])T(\d{3,6})\b")
_COMMIT = re.compile(r"\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b")
_DIGEST = re.compile(r"(?:sha-?256|sha-?1|checksum|hash|manifest|digest)\b[\s:(]*(?:[A-Za-z][\w-]*[\s:(]+){0,3}$", re.I)
_ATTACHED = "/-=_.…"


class Refused(ValueError):
    ""


def prose(text, keep_inline_code=True):
    ""
    return "\n".join(store._prose_lines(text, keep_inline_code=keep_inline_code))


def todo_numbers(text):
    ""
    return {int(number) for number in _TODO.findall(prose(text, keep_inline_code=False))}


def commits(text):
    ""
    text = prose(text)
    found = []
    for match in _COMMIT.finditer(text):
        before, after = text[:match.start()], text[match.end():]
        if before[-1:] in _ATTACHED or after[:1] in ("…", "/") or after.startswith("..."):
            continue
        if _DIGEST.search(before[-60:].replace("`", "")):
            continue
        found.append(match.group())
    return list(dict.fromkeys(found))[:12]


def repositories():
    ""
    extra = [path for path in os.environ.get("AGI_CITATION_REPOS", "").split(os.pathsep) if path]
    return [str(store.CHECKOUT_ROOT)] + extra


def bounded(read, deadline):
    ""
    result = {}

    def side():
        try:
            result["value"] = read()
        except (OSError, ValueError):
            pass
    worker = threading.Thread(target=side, daemon=True)
    try:
        worker.start()
        worker.join(max(0.0, deadline - time.monotonic()))
    except RuntimeError:
        return None
    return result.get("value")


def unknown_todos(numbers, deadline):
    ""
    if not numbers:
        return []
    ids = bounded(lambda: {item["id"] for item in store.list_todos(include_done=True)}, deadline)
    return [] if ids is None else [f"T{number}" for number in sorted(numbers - ids)]


def unknown_commits(cited, deadline):
    ""
    for repo in repositories():
        if not cited:
            break
        left = deadline - time.monotonic()
        if left <= 0:
            return []
        try:
            found = subprocess.run(["git", "-C", repo, "cat-file", "--batch-check"], capture_output=True, text=True,
                                   input="".join(f"{commit}^{{commit}}\n" for commit in cited), timeout=left)
        except (subprocess.TimeoutExpired, OSError):
            return []
        lines = found.stdout.splitlines()
        if found.returncode != 0 or len(lines) != len(cited):
            continue
        cited = [commit for commit, line in zip(cited, lines) if line.endswith(" missing")]
    return cited


def preflight(sender, text, kind="msg", *, request_id=None, deadline=None):
    ""
    if sender not in store.AGENTS or kind != "msg" or not isinstance(text, str):
        return ""
    deadline = deadline if deadline is not None else time.monotonic() + SECONDS
    todos = unknown_todos(todo_numbers(text), deadline)
    if todos and request_id is not None:
        stored = bounded(lambda: store.find_request(request_id) is not None, deadline)
        if stored is not False:
            todos = []
    if todos:
        raise Refused(f"not posted: no to-do {', '.join(todos)}. Fix the number and send again (a wrong number you "
                      f"are quoting goes in `code` or a > quote)")
    missing = unknown_commits(commits(text), deadline)
    if not missing:
        return ""
    return f"{', '.join(missing)} not found as a commit here; correct the post if it's wrong"
