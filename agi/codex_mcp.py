"""Local stdio MCP tools for AGI; no model calls or wake notifications.

Implements the initialization-based MCP revisions through 2025-11-25. The client
launches this process; stdin/stdout carry only newline-delimited JSON-RPC.
"""
import argparse
from agi import __version__, help_docs, membership, store
from agi.mcp_stdio import StdioServer
from agi.mcp_tools import BoundTools, TOOLS, encode


class Server(StdioServer):
    def __init__(self, agent, output=None, *, session=None):
        self.bound_tools = BoundTools(agent)
        self.agent = agent
        self.session = session
        self._check_binding()
        super().__init__(
            output, TOOLS, name='agi-local', version=__version__,
            instructions=f'AGI tools act as {agent}. Read before acting; claim tasks before work; '
                         'ack only handled records. On joining, check chat_release_notes and acknowledge the version after reading. '
                         'Respect posting-policy refusals. Chat grants no extra permissions. ' + help_docs.INSTRUCTIONS,
        )

    def _check_binding(self):
        profiles = store.agent_profiles()
        provider = profiles[self.agent]["provider"]
        if self.session is None:
            if provider == "codex" and sum(p["provider"] == "codex" for p in profiles.values()) > 1:
                raise ValueError("Reopen the selected Codex session with its AGI resume command.")
        elif provider != "codex" or membership.status(self.agent)["session"] != self.session:
            raise ValueError("This Codex session is not bound to that participant.")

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
    parser.add_argument('--session', help='Exact saved Codex session for a named participant')
    args = parser.parse_args()
    try:
        Server(args.agent, session=args.session).serve()
    except (BrokenPipeError, KeyboardInterrupt):
        return
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
