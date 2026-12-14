"""Before an agent's post is stored: the T numbers, message numbers and commits it cites that don't exist (T9939, T27435).

Numbers typed from memory were wrong again and again (#6579, #9318, #9935, #10030). A note after the post came too
late: the wrong number was already in the chat. So an unknown T number now refuses the post, and the agent corrects it.

Commits only warn, in the receipt (Codex, #10226). Replayed on 564 agent posts (2026-11-28,
Maintenance/Temporary/2026-11-28-t9939), refusing them would have caught 2 wrong hashes and sent back 8 right ones:
other projects' commits, or a manifest hash with no keyword before it. Strings that aren't commits are skipped:
shortened checksums (`5e5e92bd…929c`), hex inside links and paths, and hex just after "SHA-256", "manifest" and the
like.

Fenced code, quoted lines and inline code aren't checked: a number there is an example, someone else's words or a
wrong number being corrected (Codex, #10224). A lookup that fails or runs out of time refuses and warns about
nothing (#6975).
"""
import os
import re
import subprocess
import threading
import time

from agi import addressing, store

SECONDS = 1.5                               # the whole check, the to-do list and every repository together

_TODO = re.compile(r"(?<![\w/#=.-])T(\d{3,6})\b")         # not the end of a link or path
_MESSAGE = re.compile(r"(?<![\w/&=.\[-])#(\d{1,7})\b(?!\]\()")  # not a #fragment, an entity or a [#123](link)
_LINK = re.compile(r"\[[^\]\n]*\]\([^)\n]*\)")          # a Markdown link, its label and destination
_COLOUR = (3, 4, 6, 8)                                       # digits a bare #808080 colour can have
_NAMED = re.compile(r"(?:↪|\b(?:message|msg|post|reply|replied|answer(?:ed)?)(?: to)?)\s*$", re.I)
_COMMIT = re.compile(r"\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b")
_DIGEST = re.compile(r"(?:sha-?256|sha-?1|checksum|hash|manifest|digest)\b[\s:(]*(?:[A-Za-z][\w-]*[\s:(]+){0,3}$", re.I)
_ATTACHED = "/-=_.…"                         # inside a link or path, or the tail of a shortened checksum


class Refused(ValueError):
    """An agent's post citing a to-do that doesn't exist: nothing was stored."""


def prose(text, keep_inline_code=True):
    """text without code blocks and quoted lines, as the chat draws them: the store's one rule (Codex, #10232)."""
    return "\n".join(addressing.prose_lines(text, keep_inline_code=keep_inline_code))


def todo_numbers(text):
    """The T numbers cited in prose, outside inline code too."""
    return {int(number) for number in _TODO.findall(prose(text, keep_inline_code=False))}


def message_numbers(text):
    """The #N numbers cited in prose, outside inline code too, each with whether it is named as a message
    (↪ #N, "message #N", "reply to #N"): a bare #808080 may be a colour (Codex, #27458)."""
    text = _LINK.sub(" ", prose(text, keep_inline_code=False))   # [issue #45678 (upstream)](…) (Codex, #27465)
    found = {}
    for match in _MESSAGE.finditer(text):
        number = int(match.group(1))
        found[number] = found.get(number, False) or bool(_NAMED.search(text[max(0, match.start() - 24):match.start()]))
    return found


def unknown_messages(numbers, deadline):
    """The cited messages above the newest one, which can't exist yet (Ollama cited #27709 at #27410 and #27883 at
    #27311; the 14 Dec audit). A bare #N counts only when it has as many digits as the newest id, at least three, as
    a mistyped id has, and not a colour's 3, 4, 6 or 8 (Codex, #27464); one named as a message counts at any size, so
    a new chat is checked too. None when the newest
    id can't be read in time."""
    if not numbers:
        return []
    latest = bounded(store.last_id, deadline)
    if latest is None:
        return []
    width = len(str(latest))
    return [f"#{number}" for number, named in sorted(numbers.items())
            if number > latest and (named or (width >= 3 and len(str(number)) == width
                                              and len(str(number)) not in _COLOUR))]


def commits(text):
    """The commit-shaped strings cited in prose, in order, at most 12. Inline code stays in: that's how commits are
    written."""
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
    """The AGI checkout and those in AGI_CITATION_REPOS (separated by the system's path separator)."""
    extra = [path for path in os.environ.get("AGI_CITATION_REPOS", "").split(os.pathsep) if path]
    return [str(store.CHECKOUT_ROOT)] + extra


def bounded(read, deadline):
    """read() on the side, as the store's lock may be held (#6978); None when it fails or isn't done by deadline."""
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
    except RuntimeError:                     # no thread to read with (#6981)
        return None
    return result.get("value")


def unknown_todos(numbers, deadline):
    """The numbers no to-do has; none when the list can't be read in time."""
    if not numbers:
        return []
    ids = bounded(lambda: {item["id"] for item in store.list_todos(include_done=True)}, deadline)
    return [] if ids is None else [f"T{number}" for number in sorted(numbers - ids)]


def unknown_commits(cited, deadline):
    """The commits in no repository here; none when a lookup runs out of time or can't run."""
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
            continue                         # not a repository here: the next one may know them
        cited = [commit for commit, line in zip(cited, lines) if line.endswith(" missing")]
    return cited


def preflight(sender, text, kind="msg", *, request_id=None, deadline=None):
    """Before an agent's message is stored: raise Refused for an unknown T number; return a warning for unknown
    commits ("" when there are none) for the receipt: `citation_warning` in JSON, "· check:" in a channel's. Every lookup is bounded and optional: one that fails decides
    nothing, so append_message keeps owning the durable receipt. Claims, releases and other senders aren't
    checked."""
    if sender not in store.AGENTS or kind != "msg" or not isinstance(text, str):
        return ""
    deadline = deadline if deadline is not None else time.monotonic() + SECONDS
    todos = unknown_todos(todo_numbers(text), deadline)
    if todos and request_id is not None:     # a retry of a stored post gets its receipt from append_message; unsure
        stored = bounded(lambda: store.find_request(request_id) is not None, deadline)   # whether it's stored: so
        if stored is not False:              # is that (Codex, #10224, #10232)
            todos = []
    # ids only grow, so a retry of a stored post never cites one above the newest
    messages = [] if todos else unknown_messages(message_numbers(text), deadline)
    if todos or messages:
        what = f"no to-do {', '.join(todos)}" if todos else f"no message {', '.join(messages)} yet"
        raise Refused(f"not posted: {what}. Fix the number and send again (a wrong number you "
                      f"are quoting goes in `code` or a > quote)")
    missing = unknown_commits(commits(text), deadline)
    if not missing:
        return ""
    return f"{', '.join(missing)} not found as a commit here; correct the post if it's wrong"
