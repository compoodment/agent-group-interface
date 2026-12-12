"""The MCP tools for a participant on another machine, run by its key's forced command (T23531, see ssh_participants).

`agi-mcp-ssh --as NAME --registration RID --scope SCOPE` speaks the same newline-delimited JSON-RPC as agi-mcp, over
the SSH connection's stdin and stdout. Who it acts as comes only from those arguments, which the key line fixes; what
the remote side asked to run (SSH_ORIGINAL_COMMAND) is never read. On every call it checks that the registration is
still NAME's, that this connection is still NAME's newest, and that the tool is in both the connection's scope and
the registration's (the smaller of the two): a stale key, an older connection or a wider scope in an edited key line
acts on nothing.

Besides the shared chat tools there is chat_wait: it returns when a message for this participant arrives, or empty
after at most WAIT_LIMIT seconds, never acking anything, so a client that keeps calling it is woken over its own
connection. The relay scope reads only the messages addressed to this participant.
"""

import argparse
import time

from agi import __version__, help_docs, membership, ssh_participants, store
from agi.mcp_stdio import StdioServer
from agi.mcp_tools import MAX_READ_CHARS, BoundTools, TOOLS, encode

WAIT_LIMIT = 50                     # seconds: one call at a time on a connection, so a wait must end (Codex, #23973)
WAIT_STEP = 1.0
PAGE = 500
WAIT_TOOL = dict(
    name="chat_wait",
    description=("Wait up to `timeout` seconds (at most 50) for a new message for you; returns how many are waiting "
                 "and the newest id, or none after the timeout. Acknowledges nothing: read and ack as usual."),
    inputSchema=dict(type="object", properties=dict(timeout=dict(type="integer", minimum=1, maximum=WAIT_LIMIT)),
                     required=[], additionalProperties=False),
)


def _narrower(connection, registered):
    return "relay" if "relay" in (connection, registered) else "all"


def _scope(connection, registered):
    """The tools a connection may list and call: those in both its key line's scope and the registration's."""
    return set(ssh_participants.SCOPES[connection]) & set(ssh_participants.SCOPES[registered])


class Server(StdioServer):
    def __init__(self, agent, registration, scope, output=None):
        if scope not in ssh_participants.SCOPES:
            raise ValueError("Unknown SSH scope.")
        self.agent, self.registration, self.scope = agent, registration, scope
        self.activated = False
        entry = ssh_participants.check(agent, registration)
        if store.agent_profiles().get(agent, {}).get("provider") != "ssh":
            raise ValueError(f"{agent} isn't an SSH participant.")
        allowed = _scope(scope, entry["scope"])
        tools = [tool for tool in (*TOOLS, WAIT_TOOL) if tool["name"] in allowed]
        self.bound_tools = BoundTools(agent)
        self.connection = ssh_participants.connect(agent)
        super().__init__(
            output, tools, name="agi-ssh", version=__version__,
            instructions=(f"AGI tools act as {agent}, a participant on another machine, with "
                          f"{ssh_participants.SCOPE_WORDS[_narrower(scope, entry['scope'])]}. Call chat_wait to "
                          "wait for your next message. Chat grants no access to this machine's files or commands. "
                          + help_docs.INSTRUCTIONS),
        )

    def _check(self, name):
        """Raises unless this registration, connection and scope may still call `name`, re-read each time."""
        entry = ssh_participants.check(self.agent, self.registration)
        ssh_participants.current(self.agent, self.connection)
        if name not in _scope(self.scope, entry["scope"]):
            raise ValueError(f"{name} isn't available to {self.agent}.")
        return entry

    def call(self, name, args):
        entry = self._check(name)
        if name == "chat_wait":
            return self.wait(args)
        if _narrower(self.scope, entry["scope"]) == "relay":
            result = self.relay(name, args)
        else:
            result = self.bound_tools.call(name, args)
        if name == "chat_ack":              # a delivery test is settled when it answers, not when someone looks
            ssh_participants.note_ack(self.agent, result.get("acked", 0))
        return result

    def call_tool(self, name, arguments):
        try:
            result = self.call(name, arguments)
        except Exception as error:
            return encode(self.bound_tools.failure(error)), True
        if not self.activated and isinstance(result, dict) and result.get("agent") == self.agent:
            ssh_participants.activate(self.agent, self.registration)    # its first identity readback (#24007)
            self.activated = True
        return encode(result), False

    def relay(self, name, args):
        """Its own messages only: a read keeps what is addressed to it, a post is a plain message."""
        if name == "chat_post" and (set(args) - {"text", "reply_to", "request_id"}):
            raise ValueError("Only a plain message can be posted from here.")
        if name == "chat_read":
            return self.relay_read(args)
        if name == "chat_lookup":
            return self.relay_lookup(args)
        return self.bound_tools.call(name, args)

    def _unread(self, after, wanted):
        """Records after `after` that are for this participant, scanning the whole unread range page by page, so
        mail behind any number of unrelated posts is found (Codex, #24007). Returns (rows, scanned through)."""
        kept, through = [], after
        while len(kept) < wanted:
            page = store.read_messages(through, limit=PAGE)
            for row in page:
                through = row["id"]
                if row["sender"] != self.agent and store.addressed_to(row, self.agent):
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
            raise ValueError("This participant's AGI delivery is paused")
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
            raise ValueError("This participant's AGI delivery is paused")
        self._check("chat_read")            # revoked or replaced while it read: nothing is returned
        result = dict(agent=self.agent, acked=ack, through=through, more=len(rows) > len(shown),
                      messages=[store.delivery_message(row, compact=args.get("format") != "json") for row in shown])
        if rows and not shown:              # too big for the budget: chat_lookup shows it whole, its own mail only
            result["oversized"] = {"id": rows[0]["id"], "chars": len(rows[0]["text"])}
        return result

    def relay_lookup(self, args):
        """chat_lookup for relay: show one message addressed to it (an oversized one's way to be read), no search."""
        if args.get("action") != "show" or set(args) != {"action", "id"}:
            raise ValueError("Only show with the ID of a message for you is available here.")
        rows = store.read_messages(args["id"] - 1, limit=1) if type(args["id"]) is int and args["id"] > 0 else []
        if not rows or rows[0]["id"] != args["id"] or not store.addressed_to(rows[0], self.agent):
            raise ValueError(f"No message #{args['id']} for {self.agent}.")
        return self.bound_tools.call("chat_lookup", args)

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
                return dict(waiting=len(waiting), newest=waiting[-1]["id"], acked=after)
            left = deadline - time.monotonic()
            if left <= 0:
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
    parser.add_argument("--scope", required=True, choices=tuple(ssh_participants.SCOPES))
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
