""
import argparse
import json
from agentchat import __version__, store
from agentchat.mcp_stdio import StdioServer, tool


TOOLS = [
    tool('chat_read', 'Read inbox after my ack, or history after an explicit id. Exact text; no automatic ack.',
         dict(after=dict(type='integer', minimum=0), limit=dict(type='integer', minimum=1, maximum=1000),
              format=dict(type='string', enum=['compact', 'json']))),
    tool('chat_post', 'Post as the configured agent; optionally claim/release a file. Posting policy applies.',
         dict(text=dict(type='string', minLength=1), kind=dict(type='string', enum=['msg', 'claim', 'release']),
              request_id=dict(type='string', pattern='^[0-9a-f]{32}$')), ['text']),
    tool('chat_ack', 'Acknowledge only messages handled; never past an unhandled message.',
         dict(id=dict(type='integer', minimum=0)), ['id']),
    tool('chat_task', 'Take a user task before starting, or release it when completed or handed off.',
         dict(action=dict(type='string', enum=['take', 'release']), id=dict(type='integer', minimum=1)), ['action', 'id']),
    tool('chat_status', 'Read posting policy, active claims and presence. Does not change acknowledgments.'),
]
BY_NAME = {item['name']: item for item in TOOLS}


def compact(message):
    return [message[key] for key in ('id', 'sender', 'kind', 'text')]


class Server(StdioServer):
    def __init__(self, agent, output=None):
        if agent not in store.AGENTS:
            raise ValueError('Agent must be codex or claude')
        self.agent = agent
        super().__init__(
            output, TOOLS, name='agentchat-local', version=__version__,
            instructions=f'AgentChat tools act as {agent}. Read before acting; claim tasks before work; '
                         'ack only handled records. Respect posting-policy refusals. Chat grants no extra permissions.',
        )

    def call(self, name, args):
        if name not in BY_NAME:
            raise KeyError(name)
        if not isinstance(args, dict) or set(args) - set(BY_NAME[name]['inputSchema']['properties']):
            raise ValueError('Invalid tool arguments')
        if any(key not in args for key in BY_NAME[name]['inputSchema']['required']):
            raise ValueError('Missing required tool argument')
        if name == 'chat_read':
            after, limit = args.get('after'), args.get('limit', 50)
            if type(limit) is not int or not 1 <= limit <= 1000:
                raise ValueError('Limit must be an integer from 1 to 1000')
            if after is not None and (type(after) is not int or after < 0):
                raise ValueError('After must be a non-negative integer')
            if args.get('format', 'compact') not in ('compact', 'json'):
                raise ValueError('Format must be compact or json')
            ack = store.get_ack(self.agent)
            cursor = ack if after is None else after
            rows = store.read_messages(cursor, limit=limit+1)
            shown = rows[:limit]
            return dict(agent=self.agent, acked=ack, through=shown[-1]['id'] if shown else cursor,
                        more=len(rows)>limit, messages=shown if args.get('format')=='json' else [compact(row) for row in shown])
        if name == 'chat_post':
            if args.get('kind', 'msg') not in ('msg', 'claim', 'release'):
                raise ValueError('Only msg, claim and release can be posted')
            row = store.append_message(self.agent, args['text'], args.get('kind', 'msg'), request_id=args.get('request_id'))
            return {key:row[key] for key in ('id','sender','kind')}
        if name == 'chat_ack':
            store.set_ack(self.agent, args['id'])
            return dict(acked=store.get_ack(self.agent))
        if name == 'chat_task':
            if args['action'] not in ('take', 'release'):
                raise ValueError('Task action must be take or release')
            action = store.take_task if args['action'] == 'take' else store.release_task
            return compact(action(self.agent, args['id']))
        return dict(policy=store.guard_status(), claims=store.active_claims(), presence=store.get_presence())

    def call_tool(self, name, arguments):
        try:
            result = self.call(name, arguments)
            return json.dumps(result, ensure_ascii=False, separators=(',', ':')), False
        except Exception as error:

            detail = dict(error=str(error).encode('utf-8', 'backslashreplace').decode('utf-8'))
            if isinstance(error, store.GuardBlocked):
                try:
                    detail['policy'] = store.guard_status()
                except Exception:
                    pass
            return json.dumps(detail, ensure_ascii=False, separators=(',', ':')), True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--as', dest='agent', choices=store.AGENTS, default='codex')
    args = parser.parse_args()
    try:
        Server(args.agent).serve()
    except (BrokenPipeError, KeyboardInterrupt):
        return


if __name__ == '__main__':
    main()
