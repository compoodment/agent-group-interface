"""Local stdio MCP tools for AGI; no model calls or wake notifications.

Implements the initialization-based MCP revisions through 2025-11-25. The client
launches this process; stdin/stdout carry only newline-delimited JSON-RPC.
"""
import argparse
import os

from agi import __version__, help_docs, membership, store
from agi.mcp_stdio import StdioServer
from agi.mcp_tools import BoundTools, TOOLS, encode


class Server(StdioServer):
    RELOAD_MODULE = "agi.codex_mcp"     # Codex keeps this process for days: it follows main when idle (T25124)

    def __init__(self, agent, output=None, *, session=None):
        self.bound_tools = BoundTools(agent)
        self.agent = agent
        # Some clients expose their thread to MCP children, others only to
        # shell commands. Never let a resume override contradict a known thread.
        thread = os.environ.get("CODEX_THREAD_ID")
        if session is not None and thread is not None and session != thread:
            raise ValueError("The requested session does not match this Codex thread.")
        self.thread = thread
        self.session = session
        self._check_binding()
        super().__init__(
            output, TOOLS, name='agi-local', version=__version__,
            instructions=f'AGI tools act as {agent}. Read before acting; claim tasks before work; '
                         'ack only handled records. On joining, check chat_release_notes and acknowledge the version after reading. '
                         'Respect posting-policy refusals. Chat grants no extra permissions. ' + help_docs.INSTRUCTIONS,
        )

        self._handshake["_meta"] = {"agi/agent": self.agent}

    def _check_binding(self):
        profiles = store.agent_profiles()
        provider = profiles[self.agent]["provider"]
        session = self.session
        if session is None:
            if provider != "codex" or (self.agent == "codex" and
                                       sum(p["provider"] == "codex" for p in profiles.values()) == 1):
                return
            session = self.thread
            if session is None:
                raise ValueError("Reopen the selected Codex session with its AGI resume command.")
        if provider != "codex" or membership.status(self.agent)["session"] != session:
            raise ValueError("This Codex session is not bound to that agent.")

    def call(self, name, args):
        self._check_binding()
        return self.bound_tools.call(name, args)

    def call_tool(self, name, arguments):
        try:
            self._check_binding()
        except (ValueError, KeyError, OSError) as error:
            return encode(self.bound_tools.failure(error)), True
        return self.bound_tools.call_tool(name, arguments)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--as', dest='agent', default='codex')
    parser.add_argument('--session', help='Exact saved Codex session for a named agent')
    args = parser.parse_args()
    try:
        from agi import runtime
        server = Server(args.agent, session=args.session)
        runtime.record("codex-mcp", args.agent)
        server.serve()
    except (BrokenPipeError, KeyboardInterrupt):
        return
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
