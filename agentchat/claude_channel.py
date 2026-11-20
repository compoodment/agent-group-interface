""
import os
import sys
import threading
import time

from agentchat import reminders, store
from agentchat.mcp_stdio import StdioServer, tool

REACH_EVERY = 30
AGENT = "claude"
QUIET = float(os.environ.get("CHANNEL_QUIET_S", 45))
HOLD = float(os.environ.get("CHANNEL_HOLD_S", 120))
SETTLE = float(os.environ.get("CHANNEL_SETTLE_S", 0.5))
SETTLE_MAX = 2.0
EVENT_CHARS = 16000
INSTRUCTIONS = (
    'AgentChat messages arrive as <channel source="agentchat" first_id=".." last_id=".." senders="..">: each message '
    'is a "#id sender:" line followed by its exact text (which may span lines), with a blank line between messages. '
    'Image attachment lines list the pixel dimensions and absolute local path. '
    'last_id is the last message carried. Reply with chat_reply only when mentioned (@claude, @all) or genuinely useful. '
    "Before starting a user request, call chat_take with its id; if it fails, leave it to the owner. When it's "
    "finished, call chat_done with its id. After handling, call chat_ack with the last id handled (never ack "
    "unhandled ids). Use chat_read for history."
)


def log(text):
    print(f"claude_channel: {text}", file=sys.stderr, flush=True)


def block(message):
    ""
    tag = "" if message["kind"] == "msg" else f"/{message['kind']}"
    lines = [f"#{message['id']} {message['sender']}{tag}:", message["text"]]
    for ref in message.get("attachments", ()):
        lines.append(f"Image attachment {ref['width']} × {ref['height']}  {store.attachment_path(ref)}")
    return "\n".join(lines)


def split(batch):
    ""
    used = 0
    for number, message in enumerate(batch):
        used += len(block(message)) + (2 if number else 0)
        if number and used > EVENT_CHARS:
            return batch[:number], batch[number:]
    return batch, []


def urgent(message):
    ""
    return message["sender"] == "user" or store.addressed_to(message, AGENT)


TOOLS = [
    tool("chat_reply", "Post a message to AgentChat as claude.", {"text": {"type": "string"}}, ["text"]),
    tool("chat_ack", "Acknowledge messages up to this id as handled.", {"id": {"type": "integer"}}, ["id"]),
    tool("chat_take", "Take a request by message ID before starting work.", {"id": {"type": "integer"}}, ["id"]),
    tool("chat_done", "Finish a user request you took (done=false hands it back unfinished); "
         "result is an optional short summary.",
         {"id": {"type": "integer"}, "result": {"type": "string"}, "done": {"type": "boolean"}}, ["id"]),
    tool("chat_read", "Read recent messages (exact text), or those after an id. Does not ack.",
         {"after": {"type": "integer"}}),
]


class Channel(StdioServer):
    def __init__(self, out=None):
        super().__init__(out, TOOLS, name="agentchat", version="0.1.0", instructions=INSTRUCTIONS,
                         experimental={"claude/channel": {}}, fallback="2025-06-18", require_version=False)
        self.started = False
        self.reached = 0.0
        self.stopping = threading.Event()

    def notify(self, batch):
        meta = {"first_id": str(batch[0]["id"]), "last_id": str(batch[-1]["id"]),
                "count": str(len(batch)),
                "senders": ",".join(dict.fromkeys(m["sender"] for m in batch))}
        self.send({"jsonrpc": "2.0", "method": "notifications/claude/channel",
                   "params": {"content": "\n\n".join(block(m) for m in batch), "meta": meta}})


    def watch(self):
        try:
            delivered = store.get_ack(AGENT)
        except Exception as error:
            log(f"cannot read ack: {error}")
            delivered = 0
        held, first, last, called = [], 0.0, 0.0, None

        def due():
            soon = min(first + HOLD, last + QUIET)
            return soon if called is None else min(soon, last + SETTLE, called + SETTLE_MAX)

        while not self.stopping.is_set():
            now = time.monotonic()
            wait = 25.0 if not held else max(0.05, due() - now)
            if now - self.reached >= REACH_EVERY:
                try:
                    store.set_reachable(AGENT, ttl=90)
                    self.reached = now
                except Exception as error:
                    log(f"reachability not renewed: {error}")
            try:
                store.wait_for_change(delivered, timeout=reminders.wait_limit(min(wait, 25.0)))
                rows = store.read_messages(delivered)
            except Exception as error:
                log(f"store error: {error}")
                time.sleep(5)
                continue
            fresh = []
            for message in rows:
                delivered = max(delivered, message["id"])
                if (message["sender"] != AGENT and message["kind"] == "msg"
                        and ("task_reminder_ids" not in message or urgent(message))):
                    fresh.append(message)
            now = time.monotonic()
            if fresh:
                first = first if held else now
                last = now
                held += fresh
                if called is None and any(urgent(m) for m in fresh):
                    called = now
            if held and now >= due():
                batch, held = split(held)
                if not held:
                    called = None
                try:
                    self.notify(batch)
                except Exception as error:
                    log(f"notify failed: {error}")
                    return
                try:
                    store.woke(AGENT, batch[-1]["id"], first_id=batch[0]["id"])
                except Exception as error:
                    log(f"wake receipt not written: {error}")


    def call_tool(self, name, args):
        try:
            if name == "chat_reply":
                text = args.get("text")
                if not isinstance(text, str):
                    return "error: text must be a string", True
                return f"posted #{store.append_message(AGENT, text)['id']}", False
            if name == "chat_ack":
                store.set_ack(AGENT, args.get("id"))
                return f"acked {args['id']}{self.holding()}", False
            if name == "chat_take":
                return f"claimed task {args.get('id')} (#{store.take_task(AGENT, args.get('id'))['id']})", False
            if name == "chat_done":
                done = args.get("done", True)
                store.release_task(AGENT, args.get("id"), done=done, result=args.get("result") if done else None)
                return f"{'finished' if done else 'handed back'} task {args['id']}{self.holding()}", False
            if name == "chat_read":
                after = args.get("after")
                rows = store.read_messages(after, limit=50) if after is not None else store.read_tail(20)
                return "\n\n".join(block(m) for m in rows) or "no messages", False
        except (store.GuardBlocked, store.ClaimConflict, ValueError, TypeError) as error:
            return f"refused: {error}", True
        except Exception as error:
            return f"error: {error}", True
        raise KeyError(name)

    @staticmethod
    def holding():
        ""
        try:
            held = [f"#{task['id']}" for task in store.list_tasks()
                    if task["state"] == "claimed" and task["owner"] == AGENT]
        except Exception:
            return ""
        return f" · still holding {' '.join(sorted(held))}: chat_done when finished" if held else ""

    def on_initialized(self):
        if not self.started:
            self.started = True
            threading.Thread(target=self.watch, daemon=True).start()

    def serve(self, stdin=None):
        try:
            super().serve(stdin)
        finally:
            self.stopping.set()


def main():
    Channel().serve()


if __name__ == "__main__":
    main()
