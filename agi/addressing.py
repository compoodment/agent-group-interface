"""Prose mentions, direct replies and message recipients. No journal reads of our own."""

from collections.abc import Callable
import re
from typing import NamedTuple


REPLY_PREFIX = re.compile(r"^↪ #([0-9]{1,12})\s+")


def without_inline_code(line):
    # Match whole backtick runs using their lengths, not a backtracking regex.
    # An unmatched run stays prose; an equal closing run ends the code span.
    runs = list(re.finditer(r"`+", line))
    next_run, following = {}, {}
    for index in range(len(runs)-1, -1, -1):
        size = runs[index].end() - runs[index].start()
        if size in following:
            next_run[index] = following[size]
        following[size] = index
    result, cursor, index = [], 0, 0
    while index < len(runs):
        if index in next_run:
            end = next_run[index]
            result.append(line[cursor:runs[index].start()])
            result.append(" ")  # removing code must not manufacture a mention
            cursor, index = runs[end].end(), end+1
        else:
            index += 1
    result.append(line[cursor:])
    return ''.join(result)


def prose_lines(text, *, keep_inline_code=False):
    """Yield lines outside quotes and code blocks."""
    fence = None
    for line in text.splitlines():
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence is not None:
            if match and match[1][0] == fence[0] and len(match[1]) >= fence[1] and not match[2].strip():
                fence = None
            continue
        if match:
            fence = (match[1][0], len(match[1]))
            continue
        if line.lstrip().startswith('>') or line[:4].expandtabs(4).startswith('    '):
            continue
        yield line if keep_inline_code else without_inline_code(line)


def mentioned(text, names):
    """Which of `names` are @-mentioned in prose, lowercased: the one rule for agents' routing and the user's
    highlight alike, so a mention in code, a quote or after a backslash never counts for either."""
    if '@' not in text:
        return set()
    alternatives = "|".join(re.escape(name) for name in names)
    # Skip email-like tokens with a dotted domain before looking for bare mentions.
    address = rf"(?<![\w.+-])\w[\w.+-]*@(?:{alternatives})\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?![\w-])"
    mention = rf"(?<![\w.\\])@({alternatives})(?![\w-])"
    matches = re.finditer(f"{address}|{mention}", '\n'.join(prose_lines(text)), re.I)
    return {match[1].lower() for match in matches if match[1] is not None}


def reply_id(text):
    reply = REPLY_PREFIX.match(text)
    return int(reply[1]) if reply else None


class Routing(NamedTuple):
    """One view of the room and its message lookup, supplied by the caller."""

    agents: tuple[str, ...]
    user: str
    user_aliases: tuple[str, ...]
    lookup: Callable[[int], dict | None]

    def mentioned_agents(self, text):
        """Whole agent mentions in prose; quoted/code examples do not address an agent.

        This is deliberately a small routing rule, not a full Markdown renderer.
        Unclosed fenced blocks remain code; unmatched inline backticks remain prose.
        """
        result = mentioned(text, (*self.agents, 'all'))
        if 'all' in result:
            result.remove('all')
            result.update(self.agents)
        return result

    def reply_target(self, message):
        """Resolve a direct reply to an earlier chat message using the caller's lookup."""
        if message["kind"] != "msg":
            return None
        target_id = message.get("reply_to") or reply_id(message["text"])
        if not target_id or ("id" in message and target_id >= message["id"]):
            return None
        target = self.lookup(target_id)
        if target is not None and target["id"] == target_id and target["kind"] == "msg":
            return target
        return None

    def named_next(self, message):
        """The agent a committed to-do event names next, when someone else named it (T18766.12, Codex #18876).

        The event record is the cue: it commits with the to-do's revision, so no later write can fail and lose it, a
        retry with the same request ID finds the same record, and a paused chat holds it like any unread message."""
        event = message.get("todo_event")
        if message["kind"] != "system" or not event or message.get("todo_ready"):
            return None
        named = (event.get("changes") or {}).get("next_actor")
        return named if named in self.agents and event.get("actor") != named else None

    def addressed_to(self, message, recipient):
        """Check a prose mention or a reply to a message by the recipient. A to-do event naming an agent next is the
        wake rules' to decide (handoff_ready), not a mention."""
        if self.named_next(message) is not None:
            return False
        if (message["kind"] != "msg" and not message.get("todo_ready")) or message["sender"] == recipient:
            return False
        if "todo_check" in message:
            check = message["todo_check"]
            return (check["recipient"] if "checks" in check else check.get("recipient", check["owner"])) == recipient
        if "todo_answer" in message:
            return message["todo_answer"]["owner"] == recipient
        if "idle_nudge" in message:
            return message["idle_nudge"]["owner"] == recipient
        if "idle_triage" in message:
            return message["idle_triage"]["owner"] == recipient
        if "schedule_turn" in message:
            return message["schedule_turn"]["owner"] == recipient
        names = self.user_aliases if recipient == self.user else (recipient, "all")
        if mentioned(message["text"], names):
            return True
        target = self.reply_target(message)
        if target is None and (question_id := message.get("decision_answer_to")) is not None:
            target = self.lookup(question_id)
        return target is not None and target["sender"] == recipient
