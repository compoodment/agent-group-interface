"""The MCP tools for an agent on another machine, run by its key's forced command (T23531, see ssh_agents).

`agi-mcp-ssh --as NAME --registration RID --scope SCOPE` speaks the same newline-delimited JSON-RPC as agi-mcp, over
the SSH connection's stdin and stdout. Who it acts as comes only from those arguments, which the key line fixes; what
the remote side asked to run (SSH_ORIGINAL_COMMAND) is never read. On every call it checks that the registration is
still NAME's, that this connection is still NAME's newest, and that the tool is in both the connection's scope and
the registration's (the smaller of the two): a stale key, an older connection or a wider scope in an edited key line
acts on nothing.

Besides the shared chat tools there is chat_wait: it returns when a message for this agent arrives, or empty
after at most WAIT_LIMIT seconds, never acking anything, so a client that keeps calling it is woken over its own
connection. The relay scope reads only the messages addressed to this agent.

Between calls, a current server reloads itself onto settled AGI code changes while keeping its existing connection
token (without calling connect() again). It omits tools/list_changed so no unsolicited notification hits the SSH
pipe; discovering a changed tool list still requires reconnecting.
"""

import argparse
import contextlib
import json
import os
import re
import sys
import time

from agi import __version__, help_docs, membership, ssh_agents, store
from agi.mcp_stdio import StdioServer
from agi.mcp_tools import MAX_READ_CHARS, BoundTools, TOOLS, encode

WAIT_LIMIT = 50                     # seconds: one call at a time on a connection, so a wait must end (Codex, #23973)
WAIT_STEP = 1.0
REACH_TTL = 90                      # seconds a call counts as contact, past a whole wait: a client between two waits stays
                                    # listening; one gone longer shows "last seen … ago"
PAGE = 500
WAIT_TOOL = dict(
    name="chat_wait",
    description=("Wait up to `timeout` seconds (at most 50) for a new message for you; returns how many are waiting "
                 "and the newest id, or none after the timeout. Acknowledges nothing: read and ack as usual."),
    inputSchema=dict(type="object", properties=dict(timeout=dict(type="integer", minimum=1, maximum=WAIT_LIMIT)),
                     required=[], additionalProperties=False),
)


CITATION = re.compile(r"(?<![\w/&#])#([0-9]{1,12})\b")


FENCE = re.compile(r"[ ]{0,3}(`{3,}|~{3,})")
PREFIX = re.compile(r"\A↪ #[0-9]{1,12}[ \t]*")     # the reply prefix only, never the line break after it


def _prose_lines(text):
    """The lines whose #N may grant a relay a read, decided on the original lines and on purpose stricter than
    Markdown (Codex, #26667, #26669, #26671): nothing inside a fence (an unclosed one runs to the end), no quoted or
    indented line, and nothing from the first other line that holds a backtick."""
    fence = None
    for line in text.split("\n"):
        opened = FENCE.match(line)
        if fence is not None:
            if opened and opened.group(1)[0] == fence[0] and len(opened.group(1)) >= len(fence) \
                    and not line[opened.end():].strip():
                fence = None
            continue
        if opened:
            fence = opened.group(1)
            continue
        if "`" in line:
            return                      # inline code from here on can't be told apart without a parser: stop (Codex, #26671)
        if line.lstrip().startswith(">") or line.startswith(("    ", "\t")):
            continue
        yield line


def cites(message):
    """The message IDs a message explicitly cites: its typed reply target, and each #N on a plain prose line."""
    found = {message["reply_to"]} if isinstance(message.get("reply_to"), int) else set()
    found.update(int(number) for line in _prose_lines(PREFIX.sub("", message["text"], count=1))
                 for number in CITATION.findall(line))
    return found


CITED_LOOKUP = dict(
    name="chat_lookup",
    description=("Show one message for you by its id. To read an earlier message that one of your messages cites, "
                 "give that message's id as via. It cites its reply target, and each #N on a plain text line before "
                 "its first line holding a backtick, outside fenced blocks, quotes and indented lines."),
    inputSchema=dict(type="object", properties=dict(action=dict(type="string", enum=["show"]),
                                                    id=dict(type="integer", minimum=1),
                                                    via=dict(type="integer", minimum=1)),
                     required=["action", "id"], additionalProperties=False))


def _narrower(connection, registered):
    return min((connection, registered), key=ssh_agents.NARROW_TO_WIDE.index)


def _scope(connection, registered):
    """The tools a connection may list and call: those in both its key line's scope and the registration's."""
    return set(ssh_agents.SCOPES[connection]) & set(ssh_agents.SCOPES[registered])


class Server(StdioServer):
    RELOAD_MODULE = "agi.ssh_mcp"
    NOTIFY_LIST_CHANGED = False

    @staticmethod
    def _read_resume_fd(raw_fd):
        if not raw_fd.isascii() or not raw_fd.isdigit():
            raise ValueError("Invalid SSH MCP resume descriptor.")
        fd = int(raw_fd)
        if fd < 3:
            raise ValueError("Invalid SSH MCP resume descriptor.")
        try:
            with os.fdopen(fd, "rb", closefd=True) as stream:
                resumed = json.loads(stream.read(4096).decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as error:
            raise ValueError("Invalid SSH MCP resume state.") from error
        if (not isinstance(resumed, dict) or not isinstance(resumed.get("connection"), str)
                or not resumed["connection"] or not isinstance(resumed.get("activated"), bool)):
            raise ValueError("Invalid SSH MCP resume state.")
        return resumed

    def __init__(self, agent, registration, scope, output=None):
        if scope not in ssh_agents.SCOPES:
            raise ValueError("Unknown SSH scope.")
        self.agent, self.registration, self.scope = agent, registration, scope
        raw_fd = os.environ.pop("AGI_SSH_RESUME_FD", None)
        entry = ssh_agents.check(agent, registration)
        if store.agent_profiles().get(agent, {}).get("provider") != "ssh":
            raise ValueError(f"{agent} isn't an SSH agent.")
        allowed = _scope(scope, entry["scope"])
        tools = [tool for tool in (*TOOLS, WAIT_TOOL) if tool["name"] in allowed]
        if _narrower(scope, entry["scope"]) == "cited":       # say how: a message for you, and what it cites
            tools = [CITED_LOOKUP if tool["name"] == "chat_lookup" else tool for tool in tools]
        self.bound_tools = BoundTools(agent)
        if raw_fd is not None:
            resumed = self._read_resume_fd(raw_fd)
            self.connection = resumed["connection"]
            self.activated = resumed["activated"]
        else:
            self.activated = False
            self.connection = ssh_agents.connect(agent)
        super().__init__(
            output, tools, name="agi-ssh", version=__version__,
            instructions=(f"AGI tools act as {agent}, an agent on another machine, with "
                          f"{ssh_agents.SCOPE_WORDS[_narrower(scope, entry['scope'])]}. Call chat_wait to "
                          "wait for your next message. Chat grants no access to this machine's files or commands. "
                          + help_docs.INSTRUCTIONS),
        )

    def can_reload(self):
        """Skip reload once superseded or revoked: stay up refusing calls instead of closing SSH."""
        try:
            ssh_agents.check(self.agent, self.registration)
            ssh_agents.current(self.agent, self.connection)
        except (OSError, ValueError):
            return False
        return True

    def _restart(self):
        payload = json.dumps({"connection": self.connection, "activated": self.activated},
                             separators=(",", ":")).encode("utf-8")
        r_fd, w_fd = os.pipe()
        try:
            with os.fdopen(w_fd, "wb", closefd=True) as writer:
                writer.write(payload)
            os.set_inheritable(r_fd, True)
            env = dict(self._restart_env(), AGI_SSH_RESUME_FD=str(r_fd))
            with self._write_lock:
                sys.stdout.flush()
                os.execve(sys.executable, [sys.executable, *sys.orig_argv[1:]], env)
        finally:
            with contextlib.suppress(OSError):
                os.close(r_fd)

    def _check(self, name):
        """Raises unless this registration, connection and scope may still call `name`, re-read each time."""
        entry = ssh_agents.check(self.agent, self.registration)
        ssh_agents.current(self.agent, self.connection)
        if name not in _scope(self.scope, entry["scope"]):
            raise ValueError(f"{name} isn't available to {self.agent}.")
        return entry

    def _contact(self):
        """Count this as contact for REACH_TTL; two writes cover a whole wait (WAIT_LIMIT < REACH_TTL), and a failed
        write never fails the call it rides on (Codex, #26953)."""
        with contextlib.suppress(OSError):
            store.set_reachable(self.agent, ttl=REACH_TTL)

    def call(self, name, args):
        entry = self._check(name)
        # its live calls are its contact: an SSH agent has no session for the status row to read, so without this the
        # row said "not joined" while it talked; a wait's end refreshes it again
        self._contact()
        if name == "chat_wait":
            return self.wait(args)
        if (narrow := _narrower(self.scope, entry["scope"])) != "all":
            result = self.relay(name, args, cited=narrow == "cited")
        else:
            result = self.bound_tools.call(name, args)
        if name == "chat_ack":              # a delivery test is settled when it answers, not when someone looks
            ssh_agents.note_ack(self.agent, result.get("acked", 0))
        return result

    def call_tool(self, name, arguments):
        try:
            result = self.call(name, arguments)
        except Exception as error:
            return encode(self.bound_tools.failure(error)), True
        if not self.activated and isinstance(result, dict) and result.get("agent") == self.agent:
            ssh_agents.activate(self.agent, self.registration)    # its first identity readback (#24007)
            self.activated = True
        return encode(result), False

    def relay(self, name, args, *, cited=False):
        """Its own messages only: a read keeps what is addressed to it, a post is a plain message."""
        if name == "chat_post" and (set(args) - {"text", "reply_to", "request_id"}):
            raise ValueError("Only a plain message can be posted from here.")
        if name == "chat_read":
            return self.relay_read(args)
        if name == "chat_lookup":
            return self.relay_lookup(args, cited=cited)
        return self.bound_tools.call(name, args)

    def _unread(self, after, wanted):
        """Records after `after` that are for this agent, scanning the whole unread range page by page, so
        mail behind any number of unrelated posts is found (Codex, #24007). Returns (rows, scanned through)."""
        kept, through = [], after
        while len(kept) < wanted:
            page = store.read_messages(through, limit=PAGE)
            for row in page:
                through = row["id"]
                if row["sender"] != self.agent and store.routing().addressed_to(row, self.agent):
                    kept.append(row)
                    if len(kept) == wanted:
                        break
            if len(page) < PAGE:
                break
        return kept, through

    def relay_read(self, args):
        """chat_read for relay: the same arguments, budget and pause checks as BoundTools, over its own mail."""
        if set(args) - {"after", "limit", "format", "max_chars"}:
            raise ValueError("Invalid tool arguments")
        budget = args.get("max_chars", MAX_READ_CHARS)
        if type(budget) is not int or not 1 <= budget <= MAX_READ_CHARS:
            raise ValueError(f"Max chars must be an integer from 1 to {MAX_READ_CHARS}")
        after, limit = args.get("after"), args.get("limit", 50)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Limit must be an integer from 1 to 1000")
        if after is not None and (type(after) is not int or after < 0):
            raise ValueError("After must be a non-negative integer")
        if args.get("format", "compact") not in ("compact", "json"):
            raise ValueError("Format must be compact or json")
        if membership.delivery_paused(self.agent):
            raise ValueError("This agent's AGI delivery is paused")
        ack = store.get_ack(self.agent)
        cursor = ack if after is None else after
        rows, scanned = self._unread(cursor, limit + 1)
        shown, chars = [], 0
        for row in rows[:limit]:
            chars += len(row["text"])
            if chars > budget:
                break
            shown.append(row)
        # through: past the chatter scanned when the page is complete, else up to the last record shown (Codex, #24014)
        through = scanned if len(shown) == len(rows) else (shown[-1]["id"] if shown else cursor)
        if membership.delivery_paused(self.agent):
            raise ValueError("This agent's AGI delivery is paused")
        self._check("chat_read")            # revoked or replaced while it read: nothing is returned
        result = dict(agent=self.agent, acked=ack, through=through, more=len(rows) > len(shown),
                      messages=[store.delivery_message(row, compact=args.get("format") != "json") for row in shown])
        if rows and not shown:              # too big for the budget: chat_lookup shows it whole, its own mail only
            result["oversized"] = {"id": rows[0]["id"], "chars": len(rows[0]["text"])}
        return result

    def _own(self, number):
        """The message with this ID if it is for this agent, else None. A removed message is never returned."""
        rows = store.read_messages(number - 1, limit=1) if type(number) is int and number > 0 else []
        if (rows and rows[0]["id"] == number and not rows[0].get("removed")    # a removed reply keeps its target
                and store.routing().addressed_to(rows[0], self.agent)):
            return rows[0]
        return None

    def relay_lookup(self, args, *, cited=False):
        """chat_lookup for relay: show one message addressed to it (an oversized one's way to be read), no search.
        With the cited scope, `via` names a message for it, and `id` may then be the one earlier message that `via`
        explicitly cites: its reply target, or a #N in its prose, never in a quote or code. One step: a cited
        message doesn't open what it cites, and a guessed ID opens nothing (Codex, #26635)."""
        allowed = {"action", "id", "via"} if cited else {"action", "id"}
        if args.get("action") != "show" or not {"action", "id"} <= set(args) <= allowed:
            raise ValueError("Only show with the ID of a message for you is available here.")
        if "via" not in args:
            if self._own(args["id"]) is None:
                raise ValueError(f"No message #{args['id']} for {self.agent}.")
            return self.bound_tools.call("chat_lookup", args)
        via = self._own(args["via"])
        if via is None:
            raise ValueError(f"No message #{args['via']} for {self.agent}.")
        target = args["id"]
        if type(target) is not int or not 0 < target < via["id"] or target not in cites(via):
            raise ValueError(f"#{via['id']} doesn't cite #{target}.")
        rows = store.read_messages(target - 1, limit=1)
        if not rows or rows[0]["id"] != target or rows[0].get("removed"):
            raise ValueError(f"No message #{target}.")
        return self.bound_tools.call("chat_lookup", {"action": "show", "id": target})

    def wait(self, args):
        if set(args) - {"timeout"}:
            raise ValueError("Invalid tool arguments")
        timeout = args.get("timeout", WAIT_LIMIT)
        if type(timeout) is not int or not 1 <= timeout <= WAIT_LIMIT:
            raise ValueError(f"Timeout must be an integer from 1 to {WAIT_LIMIT}")
        deadline = time.monotonic() + timeout
        while True:
            entry = self._check("chat_wait")        # a removed key or a newer connection ends the wait
            after = store.get_ack(self.agent)
            if _narrower(self.scope, entry["scope"]) == "all":
                waiting = [row for row in store.read_messages(after) if row["sender"] != self.agent]
            else:
                waiting, _ = self._unread(after, 1000)
            if waiting:
                self._check("chat_wait")            # still this connection's and registration's on the way out
                self._contact()
                return dict(waiting=len(waiting), newest=waiting[-1]["id"], acked=after)
            left = deadline - time.monotonic()
            if left <= 0:
                self._contact()                     # checked at the top of this pass: a removed key ended it there
                return dict(waiting=0, newest=None, acked=after)
            time.sleep(min(WAIT_STEP, left))

    def handle(self, message):
        if isinstance(message, dict) and message.get("method") == "tools/list":
            try:
                self._check("chat_help")
            except ValueError as error:
                return self.error(message.get("id"), -32001, str(error))
        return super().handle(message)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--as", dest="agent", required=True)
    parser.add_argument("--registration", required=True)
    parser.add_argument("--scope", required=True, choices=tuple(ssh_agents.SCOPES))
    args = parser.parse_args()
    try:
        from agi import runtime
        server = Server(args.agent, args.registration, args.scope)
        runtime.record("ssh-mcp", args.agent)
        server.serve()
    except (BrokenPipeError, KeyboardInterrupt):
        return
    except (OSError, ValueError) as error:
        parser.exit(1, f"agi-mcp-ssh: {error}\n")


if __name__ == "__main__":
    main()
