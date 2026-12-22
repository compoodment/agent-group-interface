"""Shared AGI MCP tool contract for a server with one bound identity."""

import json

from agi import citations, help_docs, history_view, membership, store, todo, updates
from agi.mcp_stdio import tool


MAX_READ_CHARS = 100_000

TOOLS = [
    tool('chat_read', 'Read inbox after my ack, or history after an explicit id. Exact text and local image paths. No automatic ack.',
         dict(after=dict(type='integer', minimum=0), limit=dict(type='integer', minimum=1, maximum=1000),
              max_chars=dict(type='integer', minimum=1, maximum=MAX_READ_CHARS,
                             description='Budget for the sum of message text lengths. Use chat_lookup to read an oversized record.'),
              format=dict(type='string', enum=['compact', 'json']))),
    tool('chat_post', 'Post as the configured agent or claim/release a file. Posting policy applies. '
         'Set reply_to to a message ID for a thread reply. To ask a marked decision, provide choices and project. '
         'Set seen_through to receive a bounded list of IDs that arrived before this reply. No automatic ack. '
         'A confirmed unknown to-do number in prose is refused. An unknown commit may produce a citation_warning. '
         'For a todo_hint, check the quoted commitment and record a to-do only if it is new and carries across turns.',
         dict(text=dict(type='string', minLength=1), kind=dict(type='string', enum=['msg', 'claim', 'release']),
              request_id=dict(type='string', pattern='^[0-9a-f]{32}$'),
              reply_to=dict(type='integer', minimum=1), seen_through=dict(type='integer', minimum=0),
              primary_answer=dict(type='integer', minimum=1),
              project=dict(type='string'), choices=dict(type='array', items=dict(type='string'))), ['text']),
    tool('chat_ack', 'Acknowledge only messages handled; never past an unhandled message.',
         dict(id=dict(type='integer', minimum=0)), ['id']),
    tool('chat_release_notes', 'Read unread notes for the installed AGI release. After reading, pass its version to acknowledge the notes.',
         dict(version=dict(type='string', minLength=1))),
    help_docs.TOOL,
    tool('chat_task', 'Take a task, update its action, hand it off, or mark it done. '
         'Done may accept all open helper to-do IDs in follow_ups. Done and release require result; check and skills are optional.',
         dict(action=dict(type='string', enum=['take', 'doing', 'release', 'done']), id=dict(type='integer', minimum=1),
              doing=dict(type='string', minLength=1, maxLength=store.MAX_TASK_DOING_CHARS),
              name=dict(type='string', minLength=1, maxLength=todo.NAME_LIMIT),
              result=dict(type='string'), check=dict(type='string'), skills=dict(type='string'),
              note=dict(type='string'), handoff_to=dict(type='string'),
              follow_ups=dict(type='array', items=dict(type='integer', minimum=1))), ['action', 'id']),
    tool('chat_task_evidence', 'Suggest the recorded skills for an active claim and an optional exact gate '
         'receipt or local report. Review the evidence before submitting a completion or handoff.',
         dict(id=dict(type='integer', minimum=1), gate_commit=dict(type='string'), report=dict(type='string'),
              project=dict(type='string')), ['id']),
    tool('chat_lookup', 'Show one exact message or search the chat without advancing the read cursor.',
         dict(action=dict(type='string', enum=['show', 'search']), id=dict(type='integer', minimum=1),
              query=dict(type='string'), before=dict(type='integer', minimum=0),
              limit=dict(type='integer', minimum=1, maximum=100)), ['action']),
    tool('chat_todo', 'Read or change to-dos as the bound agent. Updates require the revision you read.',
         dict(action=dict(type='string', enum=['list', 'show', 'add', 'update', 'done', 'item_add', 'item_done']),
              id=dict(type='integer', minimum=1), revision=dict(type='integer', minimum=1),
              include_done=dict(type='boolean'), fields=dict(type='object'),
              item=dict(type='string'), text=dict(type='string'), result=dict(type='string'),
              request_id=dict(type='string', pattern='^[0-9a-f]{32}$')), ['action']),
    tool('chat_decision', 'List tracked decisions or return a clarified question to the user’s open list. '
         'Reopen requires the question ID, current revision, exact review_answer_id and clarification_id.',
         dict(action=dict(type='string', enum=['list', 'reopen']),
              id=dict(type='integer', minimum=1), revision=dict(type='integer', minimum=1),
              review_answer_id=dict(type='integer', minimum=1),
              clarification_id=dict(type='integer', minimum=1)), ['action']),
    tool('chat_status', 'Read posting policy, active claims and presence. Does not change acknowledgments. '
         'With watch: true, only what went wrong that is new since your own previous watch (agents in error or not '
         'running, quiet claims, overdue or stuck to-dos), and how many you have already seen.',
         {'watch': {'type': 'boolean'}}),
]
BY_NAME = {item['name']: item for item in TOOLS}


class BoundTools:
    def __init__(self, agent):
        store._agent(agent)
        self.agent = agent

    def call(self, name, args):
        if name not in BY_NAME:
            raise KeyError(name)
        if not isinstance(args, dict) or set(args) - set(BY_NAME[name]['inputSchema']['properties']):
            raise ValueError('Invalid tool arguments')
        if any(key not in args for key in BY_NAME[name]['inputSchema']['required']):
            raise ValueError('Missing required tool argument')
        if name == 'chat_read':
            if membership.delivery_paused(self.agent):
                raise ValueError('This agent’s AGI delivery is paused')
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
            if membership.delivery_paused(self.agent):
                raise ValueError('This agent’s AGI delivery is paused')
            budget = args.get('max_chars', MAX_READ_CHARS)
            if type(budget) is not int or not 1 <= budget <= MAX_READ_CHARS:
                raise ValueError(f'Max chars must be an integer from 1 to {MAX_READ_CHARS}')
            compact = args.get('format') != 'json'
            shown, through, chars = [], cursor, 0
            for row in rows[:limit]:
                chars += len(row['text'])
                if chars > budget:
                    break
                through = row['id']
                shown.append(store.delivery_message(row, compact=compact))
            result = dict(agent=self.agent, acked=ack, through=through, more=len(rows) > len(shown), messages=shown)
            if rows and not shown:
                result['oversized'] = {'id': rows[0]['id'], 'chars': len(rows[0]['text'])}
            return result
        if name == 'chat_post':
            kind = args.get('kind', 'msg')
            if kind not in ('msg', 'claim', 'release'):
                raise ValueError('Only msg, claim and release can be posted')
            text, request_id = args['text'], args.get('request_id')
            decision = None
            if 'project' in args or 'choices' in args:
                decision = {'project': args.get('project'), 'choices': args.get('choices')}
            warning = citations.preflight(self.agent, text, kind, request_id=request_id)
            row = store.append_message(self.agent, text, kind, request_id=request_id, with_hints=True,
                                       primary_answer=args.get('primary_answer'), decision_prompt=decision,
                                       reply_to=args.get('reply_to'), seen_through=args.get('seen_through'))
            receipt = {key: row[key] for key in ('id', 'sender', 'kind', 'task_hint', 'todo_hint',
                                                   'decision_hint', 'primary_answer', 'reply_to', 'missed') if key in row}
            if warning:
                receipt['citation_warning'] = warning
            return receipt
        if name == 'chat_todo':
            return self.todo(args)
        if name == 'chat_decision':
            return self.decision(args)
        if name == 'chat_lookup':
            if membership.delivery_paused(self.agent):
                raise ValueError('This agent’s AGI delivery is paused')
            if args['action'] == 'show' and set(args) == {'action', 'id'}:
                number = args['id']
                todo.positive_id(number, 'Message ID')
                rows = store.read_messages(number - 1, limit=1)
                if not rows or rows[0]['id'] != number:
                    raise ValueError(f'No message #{number}')
                result = {'message': store.delivery_message(rows[0], compact=False)}
            elif args['action'] == 'search' and 'query' in args and 'id' not in args:
                limit = args.get('limit', 30)
                if type(limit) is not int or not 1 <= limit <= 100:
                    raise ValueError('Search limit must be an integer from 1 to 100')
                result = history_view.find(args['query'], before=args.get('before'), limit=limit)
                result['messages'] = [store.delivery_message(row, compact=False) for row in result['messages']]
            else:
                raise ValueError('Choose show with a message ID, or search with a query')
            if membership.delivery_paused(self.agent):
                raise ValueError('This agent’s AGI delivery is paused')
            return result
        if name == 'chat_ack':
            store.set_ack(self.agent, args['id'])
            return dict(acked=store.get_ack(self.agent))
        if name == 'chat_release_notes':
            if 'version' in args:
                return dict(acked=updates.acknowledge_release(self.agent, args['version']))
            return help_docs.release_notes(self.agent)
        if name == 'chat_help':
            return help_docs.lookup(args.get('topic'))
        if name == 'chat_task_evidence':
            from agi import evidence
            return evidence.suggest(self.agent, args['id'], gate_commit=args.get('gate_commit'),
                                    report=args.get('report'), project=args.get('project', 'AGI'))
        if name == 'chat_task':
            action, task_id = args['action'], args['id']
            if 'follow_ups' in args and action != 'done':
                raise ValueError('Follow-ups belong to a completion')
            if 'name' in args and action != 'take':
                raise ValueError('A task name belongs to take')
            evidence = {key: value for key, value in args.items()
                        if key in ('result', 'check', 'skills', 'note', 'handoff_to')}
            if action in ('release', 'done') and 'doing' not in args:
                row = store.release_task(self.agent, task_id, done=action == 'done', **evidence,
                                         follow_ups=args.get('follow_ups'))
                return store.task_receipt(row, task_id)
            if evidence:
                raise ValueError('Evidence belongs to a task release or completion')
            if action == 'take':
                row = store.take_task(self.agent, task_id, doing=args.get('doing'), name=args.get('name'))
                return store.task_receipt(row, task_id, compact=True)
            elif action == 'doing':
                row = store.set_task_doing(self.agent, task_id, args.get('doing'))
            else:
                raise ValueError('Use take or doing for current actions, and release or done for evidence.')
            return store.delivery_message(row, compact=True)
        if args.get('watch') is True:            # T24388: a cheap Watch, the user's #24377
            from agi import watch
            return watch.since_last(self.agent)
        return dict(policy=store.guard_status(), claims=store.active_claims(), presence=store.get_presence())

    def todo(self, args):
        action = args["action"]
        required, optional = {
            "list": (set(), {"include_done"}),
            "show": ({"id"}, set()),
            "add": ({"fields"}, {"request_id"}),
            "update": ({"id", "revision", "fields"}, {"request_id"}),
            "done": ({"id", "revision", "result"}, {"request_id"}),
            "item_add": ({"id", "revision", "text"}, {"request_id"}),
            "item_done": ({"item", "revision", "result"}, {"request_id"}),
        }.get(action, (None, None)) if isinstance(action, str) else (None, None)
        provided = set(args) - {"action"}
        if required is None or not required <= provided <= required | optional:
            raise ValueError("Invalid to-do action or arguments")
        if action == "list":
            include_done = args.get("include_done", False)
            if type(include_done) is not bool:
                raise ValueError("Include done must be true or false")
            return {"todos": store.list_todos(include_done=include_done)}
        if action == "show":
            return store.get_todo(args["id"])
        request_id = args.get("request_id")
        if action in ("add", "update"):
            fields = args["fields"]
            if not isinstance(fields, dict):
                raise ValueError("To-do fields must be an object")
            if action == "add":
                required = {"source_id", "project", "title", "next_action"}
                allowed = required | {
                    "owner", "next_actor", "due_at", "reference", "wait_for", "remind_next_actor",
                    "follow_request", "name", "asked_id", "items",
                }
                if not required <= fields.keys() <= allowed:
                    raise ValueError("To-do add needs source_id, project, title and next_action")
                fields = {"owner": self.agent, **fields}
                return store.add_todo(self.agent, request_id=request_id, **fields)
            if not fields or not fields.keys() <= todo.FIELDS:
                raise ValueError("Unknown or uneditable to-do field")
            return store.update_todo(self.agent, args["id"], args["revision"], request_id=request_id, **fields)
        if action == "done":
            return store.complete_todo(self.agent, args["id"], args["revision"], args["result"], request_id=request_id)
        if action == "item_add":
            return store.add_todo_item(self.agent, args["id"], args["text"], revision=args["revision"], request_id=request_id)
        return store.finish_todo_item(self.agent, args["item"], args["result"], revision=args["revision"], request_id=request_id)

    def decision(self, args):
        if membership.delivery_paused(self.agent):
            raise ValueError("This agent’s AGI delivery is paused")
        action = args.get("action")
        required = {
            "list": set(),
            "reopen": {"id", "revision", "review_answer_id", "clarification_id"},
        }.get(action) if isinstance(action, str) else None
        provided = set(args) - {"action"}
        if required is None or provided != required:
            raise ValueError("Invalid decision action or arguments")
        if action == "list":
            return {"decisions": store.list_decisions()}
        return store.reopen_decision(
            self.agent, args["id"], revision=args["revision"],
            review_answer_id=args["review_answer_id"], clarification_id=args["clarification_id"],
        )

    def call_tool(self, name, arguments):
        try:
            return encode(self.call(name, arguments)), False
        except Exception as error:
            return encode(self.failure(error)), True

    @staticmethod
    def failure(error):
        """The refusal a client reads: the message, plus the posting policy for a guard block."""
        # Filesystem errors can contain bytes represented as surrogate code points.
        detail = dict(error=str(error).encode('utf-8', 'backslashreplace').decode('utf-8'))
        if isinstance(error, store.GuardBlocked):
            try:
                detail['policy'] = store.guard_status()
            except Exception:
                pass  # preserve the original refusal if the data drive disappears
        return detail


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))
