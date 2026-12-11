"""Local stdio MCP tools for AGI; no model calls or wake notifications.

Implements the initialization-based MCP revisions through 2025-11-25. The client
launches this process; stdin/stdout carry only newline-delimited JSON-RPC.
"""
import argparse
from agi import __version__, help_docs
from agi.mcp_stdio import StdioServer
from agi.mcp_tools import BoundTools, TOOLS


class Server(StdioServer):
    def __init__(self, agent, output=None):
        self.bound_tools = BoundTools(agent)
        self.agent = agent
        super().__init__(
            output, TOOLS, name='agi-local', version=__version__,
            instructions=f'AGI tools act as {agent}. Read before acting; claim tasks before work; '
                         'ack only handled records. On joining, check chat_release_notes and acknowledge the version after reading. '
                         'Respect posting-policy refusals. Chat grants no extra permissions. ' + help_docs.INSTRUCTIONS,
        )

    def call(self, name, args):
        return self.bound_tools.call(name, args)

    def call_tool(self, name, arguments):
        return self.bound_tools.call_tool(name, arguments)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--as', dest='agent', default='codex')
    args = parser.parse_args()
    try:
        Server(args.agent).serve()
    except (BrokenPipeError, KeyboardInterrupt):
        return
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
