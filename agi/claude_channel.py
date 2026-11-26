""
import json
import re
import os
import select
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from agi import __version__, delivery_probe, evidence, help_docs, membership, reminders, store, updates
from agi.mcp_stdio import MAX_REQUEST, StdioServer, tool

REACH_EVERY = 30
AGENT = "claude"


HOLD_MAX_S = float(os.environ.get("CHANNEL_HOLD_MAX_S", 3600))
HOLD_MAX_COUNT = int(os.environ.get("CHANNEL_HOLD_MAX_COUNT", 20))
SETTLE = float(os.environ.get("CHANNEL_SETTLE_S", 0.5))
SETTLE_MAX = 2.0
CODE_CHECK_S = float(os.environ.get("CHANNEL_CODE_CHECK_S", 5))
SETTLE_CODE = float(os.environ.get("CHANNEL_SETTLE_CODE_S", 5))
EVENT_CHARS = 16000
INSTRUCTIONS = (
    'AGI messages arrive as <channel source="agi" first_id=".." last_id=".." senders="..">: each message '
    'is a "#id sender:" line followed by its exact text (which may span lines), with a blank line between messages. '
    'Image attachment lines list the pixel dimensions and absolute local path. '
    'last_id is the last message carried. Reply with chat_reply only when mentioned (@claude, @all) or genuinely useful. '
    "Before starting a user request, call chat_take with its id; if it fails, leave it to the owner. When it's "
    "finished, call chat_done with its id. After handling, call chat_ack with the last id handled (never ack "
    "unhandled ids). Use chat_read for history. On joining, check chat_release_notes and acknowledge "
    "its version after reading. Messages arrive only while this session is joined: when the person asks you to "
    "join or leave the chat, call chat_join or chat_leave. " + help_docs.INSTRUCTIONS
)


def task_hint(hint):
    ""
    if not hint:
        return ""
    doing = f", doing: {hint['doing']}" if hint.get("doing") else ""
    return f" · note: #{hint['id']} is {hint['owner']}'s{doing}. Check before acting on it"


def todo_hint(hint):
    ""
    if not hint:
        return ""
    return (f" · question: \"{hint['candidate']}\" sounds like a commitment for later. If it is one and isn't done "
            f"or recorded yet: agi todo add --source {hint['source_id']} …")


_TODO_NUMBER = re.compile(r"\bT(\d{3,6})\b")
_COMMIT = re.compile(r"\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b")


CITATION_SECONDS = 1.5


def citation_hint(text, deadline=None):
    ""
    deadline = deadline if deadline is not None else time.monotonic() + CITATION_SECONDS
    missing = []
    numbers = {int(number) for number in _TODO_NUMBER.findall(text)}
    if numbers:

        read = {}

        def listing():
            try:
                read["ids"] = {item["id"] for item in store.list_todos(include_done=True)}
            except (OSError, ValueError):
                pass
        worker = threading.Thread(target=listing, daemon=True)
        worker.start()
        worker.join(max(0.0, deadline - time.monotonic()))
        known = read.get("ids", numbers)
        missing += [f"T{number}" for number in sorted(numbers - known)]
    commits = list(dict.fromkeys(_COMMIT.findall(text)))[:12]
    repos = [str(store.CHECKOUT_ROOT)] + [path for path in os.environ.get("AGI_CITATION_REPOS", "").split(os.pathsep)
                                          if path]
    for repo in repos:
        if not commits:
            break
        left = deadline - time.monotonic()
        if left <= 0:
            return ""
        try:
            found = subprocess.run(["git", "-C", repo, "cat-file", "--batch-check"], capture_output=True, text=True,
                                   input="".join(f"{commit}^{{commit}}\n" for commit in commits), timeout=left)
        except subprocess.TimeoutExpired:
            return ""
        lines = found.stdout.splitlines()
        if found.returncode != 0 or len(lines) != len(commits):
            continue
        commits = [commit for commit, line in zip(commits, lines) if line.endswith(" missing")]
    missing += commits
    if not missing:
        return ""
    return f" · check: {', '.join(missing)} not found as a to-do or commit here; correct the post if it's wrong"


def log(text):
    print(f"claude_channel: {text}", file=sys.stderr, flush=True)


def session_id(given):
    ""
    return given if given and membership.SESSION_ID.fullmatch(given) else uuid.uuid4().hex


def block(message):
    ""
    tag = "" if message["kind"] == "msg" else f"/{message['kind']}"
    text = message["text"]
    if (revoked := message.get("task_revocation")) and revoked.get("owner") == AGENT:
        text = (f"The person took #{revoked['task_id']} back from you: you no longer hold it. "
                "Stop working on it unless they ask again.")
    elif handed_over(message):
        number = text.removeprefix("task:")
        said = message.get("note") or message.get("result")
        text = f"{message['sender']} handed request #{number} to you: it's yours now." + (f"\n{said}" if said else "")
    lines = [f"#{message['id']} {message['sender']}{tag}:", text]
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
    return (message["sender"] == "user" or store.addressed_to(message, AGENT)
            or taken_back(message))


def handed_over(message):
    ""
    return (message["kind"] == "release" and message.get("handoff_to") == AGENT and message["sender"] != AGENT
            and not message.get("done"))


def wakes(message):
    ""
    return urgent(message) or handed_over(message)


def carried(message):
    ""
    if taken_back(message) or handed_over(message):
        return True
    reminder = any(key in message for key in ("task_reminder_ids", "todo_ready", "todo_check", "todo_answer"))
    return (message["sender"] != AGENT and (message["kind"] == "msg" or bool(message.get("todo_ready")))
            and (not reminder or urgent(message)))


def posted_at(message, fallback):
    try:
        return datetime.fromisoformat(message["ts"]).timestamp()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return fallback


class Hold:
    ""

    def __init__(self):
        self.held, self.last, self.called, self.draining = [], 0.0, None, False

    def add(self, rows, now):
        ""
        fresh = [message for message in rows if carried(message)]
        if fresh:
            self.held += fresh
            self.last = now
            if self.called is None and any(wakes(message) for message in fresh):
                self.called = now
        return fresh

    def call(self, now):
        ""
        if self.held and self.called is None:
            self.called = self.last = now

    def due(self, now):
        if not self.held:
            return None
        if self.draining or len(self.held) >= HOLD_MAX_COUNT:
            return now
        capped = posted_at(self.held[0], self.last) + HOLD_MAX_S
        if self.called is None:
            return capped
        return min(capped, self.last + SETTLE, self.called + SETTLE_MAX)

    def take(self):
        ""
        batch, self.held = split(self.held)
        self.draining = bool(self.held)
        if not self.held:
            self.called = None
        return batch

    def drop_through(self, acked):
        ""
        self.held = [message for message in self.held if message["id"] > acked]
        if not self.held:
            self.clear()

    def clear(self):
        self.held, self.called, self.draining = [], None, False


def taken_back(message):
    ""
    return (message.get("task_revocation") or {}).get("owner") == AGENT


TOOLS = [
    tool("chat_reply", "Post a message to AGI as claude. request_id: only when retrying a post that failed, the id its "
         "error gave, so it can't post twice. choices and project: a question with numbered choices (1a, 1b, 2a…) "
         "for exampleuser; their reply is then recorded as a decision (/decisions).",
         {"text": {"type": "string"}, "request_id": {"type": "string"},
          "choices": {"type": "array", "items": {"type": "string"}}, "project": {"type": "string"}}, ["text"]),
    tool("chat_ack", "Acknowledge messages up to this id as handled.", {"id": {"type": "integer"}}, ["id"]),
    tool("chat_release_notes", "Read unread notes for the installed AGI release. After reading, pass its version to acknowledge.",
         {"version": {"type": "string", "minLength": 1}}),
    help_docs.TOOL,
    tool("chat_take", "Claim the request by ID. The current action is shown "
         "beside the request so nobody starts the same thing.", {"id": {"type": "integer"}, "doing": {"type": "string"}},
         ["id"]),
    tool("chat_doing", "Say what you're doing now on a request you own (one line, shown beside it).",
         {"id": {"type": "integer"}, "doing": {"type": "string"}}, ["id", "doing"]),
    tool("chat_done", "Finish a user request you took, or hand it back unfinished with done=false. Both need the proof "
         "result = the outcome so far, check = the commit, test, decision or manual check "
         "that shows it, skills = the skills used, or 'none, because …'. chat_evidence lists the skills recorded since "
         "the claim.",
         {"id": {"type": "integer"}, "result": {"type": "string"}, "check": {"type": "string"},
          "skills": {"type": "string"}, "done": {"type": "boolean"}}, ["id", "result", "check", "skills"]),
    tool("chat_read", "Read recent messages (exact text), or those after an id. Does not ack.",
         {"after": {"type": "integer"}}),
    tool("chat_join", "Join the chat from this session: messages start arriving here. If another Claude session is "
         "joined, the person is asked in AGI to move Claude to this one.", {}),
    tool("chat_evidence", "Before chat_done: the skills actually recorded since you took request id (from skill-load "
         "receipts), and with gate_commit or report the check that shows it. Review them, then pass them to "
         "chat_done.", {"id": {"type": "integer"}, "gate_commit": {"type": "string"}, "report": {"type": "string"}},
         ["id"]),
    tool("chat_confirm_delivery", "Confirm an AGI delivery test: call it with the id the test message gave. It doesn't post "
         "anything or change your ack.", {"id": {"type": "string"}}, ["id"]),
    tool("chat_leave", "Leave the chat from this session: no more messages arrive here until you join again. Your "
         "claims stay yours.", {}),
]


def help_text(topic=None):
    ""
    found = help_docs.lookup(topic)
    if topic is not None:
        return f"AGI {found['version']} · {found['topic']}\n\n{found['markdown']}"
    rows = "\n".join(f"- {item['topic']}: {item['title'].rstrip('.')}{'' if item['title'][-1:] in '?!.' else '.'} "
                     f"Read when {item['read_when'][:1].lower()}{item['read_when'][1:]}" for item in found["topics"])
    return f"AGI {found['version']} docs\n\n{rows}\n\nCall chat_help with a topic to read it."


class Channel(StdioServer):
    def __init__(self, out=None):
        super().__init__(out, TOOLS, name="agi", version=__version__, instructions=INSTRUCTIONS,
                         experimental={"claude/channel": {}}, fallback="2025-06-18", require_version=False)
        self.started = False
        self.reached = 0.0
        self.stopping = threading.Event()
        self.delivered = self.resumed_from = 0


        self._delivery = threading.Lock()




        self.session = os.environ.get("AGI_CHANNEL_SESSION") or session_id(os.environ.get("CLAUDE_CODE_SESSION_ID"))
        self.away = False
        self.revision = None
        self.nudged = False
        self.preface = ""
        self._handshake["capabilities"]["tools"]["listChanged"] = True

    def notify(self, batch):
        meta = {"first_id": str(batch[0]["id"]), "last_id": str(batch[-1]["id"]),
                "count": str(len(batch)),
                "senders": ",".join(dict.fromkeys(m["sender"] for m in batch))}
        preface, self.preface = self.preface, ""
        self.send({"jsonrpc": "2.0", "method": "notifications/claude/channel",
                   "params": {"content": preface + "\n\n".join(block(m) for m in batch), "meta": meta}})


    def watch(self):
        try:
            delivered = store.get_ack(AGENT)
        except Exception as error:
            log(f"cannot read ack: {error}")
            delivered = 0
        delivered = self.delivered = max(delivered, self.resumed_from)
        hold = Hold()

        while not self.stopping.is_set():
            now = time.monotonic()
            due = hold.due(time.time())
            wait = 25.0 if due is None else max(0.05, due - time.time())
            if self.away:
                wait = min(wait, 1.0)
            if now - self.reached >= REACH_EVERY:
                for renew in (lambda: store.set_reachable(AGENT, ttl=90),
                              lambda: membership.observe(AGENT, self.session, ttl=90)):
                    try:
                        renew()
                    except Exception as error:
                        log(f"reachability not renewed: {error}")
                self.reached = now
            try:
                store.wait_for_change(delivered, timeout=reminders.wait_limit(min(wait, 25.0)),
                                      wake_when=lambda: delivery_probe.pending_for(self.session))
                rows = store.read_messages(delivered)
            except Exception as error:
                log(f"store error: {error}")
                time.sleep(5)
                continue
            if not self.joined():
                if rows:
                    delivered = self.delivered = rows[-1]["id"]
                hold.clear()
                self.away = True
                self.nudge(rows)
                continue
            self.nudged = False
            self.answer_probe()
            rejoined = self.away
            if self.away:
                self.away = False
                delivered = self.delivered = self.ack()
                rows = store.read_messages(delivered)
                waiting = self.waiting()
                self.preface = (f"{waiting} message{'s' if waiting != 1 else ''} arrived while this session was "
                                "away.\n\n" if waiting else "")
            if rows:
                delivered = max(delivered, rows[-1]["id"])
            now = time.time()
            hold.add(rows, now)
            if rejoined and hold.held:
                hold.call(now)
            hold.drop_through(self.ack())
            with self._delivery:
                self.mark(delivered, hold.held)
            due = hold.due(now)
            if due is not None and now >= due:
                if not self.still_joined():
                    hold.clear()
                    self.away = True
                    continue
                with self._delivery:
                    hold.drop_through(self.ack())
                    due = hold.due(now)
                    if due is None or now < due:
                        self.mark(delivered, hold.held)
                        continue
                    batch = hold.take()
                    try:
                        self.notify(batch)
                    except Exception as error:
                        log(f"notify failed: {error}")
                        return
                    self.mark(delivered, hold.held)
                try:
                    store.woke(AGENT, batch[-1]["id"], first_id=batch[0]["id"])
                except Exception as error:
                    log(f"wake receipt not written: {error}")

    def mark(self, read, held):
        ""
        self.delivered = notified_through(read, held)


    def call_tool(self, name, args):
        try:
            if name == "chat_reply":
                text = args.get("text")
                if not isinstance(text, str):
                    return "error: text must be a string", True


                request_id = args.get("request_id") or uuid.uuid4().hex
                try:
                    choices, project = args.get("choices"), args.get("project")
                    if choices is not None and not project:
                        return "error: a question with choices needs its project (AGI, Editor, …)", True
                    prompt = {"project": project, "choices": choices} if choices is not None else None
                    row = store.append_message(AGENT, text, request_id=request_id, with_hints=True,
                                               decision_prompt=prompt)
                except OSError as error:
                    return (f"error: {error} · it may have been posted; to retry without a second copy, send the same "
                            f"text with request_id {request_id}"), True
                try:
                    cited = citation_hint(text)
                except (OSError, subprocess.SubprocessError, RuntimeError) as error:

                    cited, _ = "", log(f"citation check skipped: {error}")
                return (f"posted #{row['id']}{task_hint(row.get('task_hint'))}{todo_hint(row.get('todo_hint'))}"
                        f"{cited}"), False
            if name == "chat_ack":
                with self._delivery:
                    store.set_ack(AGENT, args.get("id"))
                return f"acked {args['id']}{self.holding()}", False
            if name == "chat_release_notes":
                value = (dict(acked=updates.acknowledge_release(AGENT, args["version"])) if "version" in args
                         else help_docs.release_notes(AGENT))
                return json.dumps(value, ensure_ascii=False), False
            if name == "chat_help":
                try:
                    return help_text(args.get("topic")), False
                except ValueError as error:
                    return str(error), True
            if name == "chat_take":
                claim = store.take_task(AGENT, args.get("id"), doing=args.get("doing") or None)
                return f"claimed task {args.get('id')} (#{claim['id']})", False
            if name == "chat_doing":
                store.set_task_doing(AGENT, args.get("id"), args.get("doing"))
                return f"doing on #{args.get('id')}: {args.get('doing')}", False
            if name == "chat_done":
                done = args.get("done", True)
                store.release_task(AGENT, args.get("id"), done=done, result=args.get("result"),
                                   check=args.get("check"), skills=args.get("skills"))
                return f"{'finished' if done else 'handed back'} task {args['id']}{self.holding()}", False
            if name == "chat_join":
                membership.observe(AGENT, self.session, ttl=90)


                state = membership.request_join(AGENT, self.session, workspace=os.getcwd())
                if state["joined"] and state["session"] == self.session:
                    waiting = self.waiting()
                    return ("joined: messages arrive here now" +
                            (f"; {waiting} waiting since your last ack" if waiting else "")), False
                return "asked to join: another Claude session is joined, so the person decides in AGI", False
            if name == "chat_evidence":
                found = evidence.suggest(AGENT, args.get("id"), gate_commit=args.get("gate_commit"),
                                         report=args.get("report"))
                skills = ", ".join(found["skills"]) or "none recorded since the claim"
                check = found["check"] or "(none given: pass gate_commit or report, or write the check yourself)"
                return f"skills: {skills}\ncheck: {check}\nReview both, then call chat_done with them.", False
            if name == "chat_confirm_delivery":
                delivery_probe.confirm(self.session, args.get("id"))
                return "delivery test confirmed: the person sees that messages reach this session", False
            if name == "chat_leave":
                membership.leave(AGENT, self.session)
                return f"left: no messages arrive here until chat_join{self.holding()}", False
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

    def ack(self):
        try:
            return store.get_ack(AGENT)
        except Exception as error:
            log(f"cannot read ack: {error}")
            return 0

    def joined(self):
        ""
        try:
            state = membership.status(AGENT)
        except Exception as error:
            log(f"membership not read: {error}")
            return False
        if not (state["joined"] and state["session"] == self.session):
            return False
        if state["revision"] != self.revision:
            if self.revision is not None:
                self.away = True
            self.revision = state["revision"]
        return True

    def nudge(self, rows):
        ""
        waiting = [m for m in rows if m["sender"] != AGENT and m["kind"] == "msg" and urgent(m)]
        if self.nudged or not waiting:
            return
        try:
            if membership.status(AGENT)["session"] is not None:
                return
        except Exception:
            return
        self.nudged = True
        try:
            self.send({"jsonrpc": "2.0", "method": "notifications/claude/channel", "params": {
                "content": (f"{len(waiting)} AGI message{'s' if len(waiting) != 1 else ''} for you "
                            f"(from #{waiting[0]['id']}) are waiting, but no Claude session has joined the chat. "
                            "If this session should be in it, call chat_join; they arrive then."),
                "meta": {"count": str(len(waiting)), "first_id": str(waiting[0]["id"]), "joined": "false"}}})
        except Exception as error:
            log(f"nudge not sent: {error}")

    def answer_probe(self):
        ""
        try:
            probe = delivery_probe.take_pending(self.session, self.revision) if self.revision else None
        except Exception as error:
            log(f"delivery test not read: {error}")
            return
        if probe is None or not self.still_joined():
            return
        try:
            self.send({"jsonrpc": "2.0", "method": "notifications/claude/channel", "params": {
                "content": f"AGI delivery test: the person is checking that messages reach you. Call chat_confirm_delivery with "
                           f"id {probe} now; nothing else is needed.",
                "meta": {"delivery_test": probe}}})
        except Exception as error:
            log(f"delivery test not sent: {error}")

    def still_joined(self):
        ""
        try:
            return membership.can_deliver(AGENT, self.session, revision=self.revision)
        except Exception as error:
            log(f"membership not read: {error}")
            return False

    def waiting(self):
        ""
        try:
            return sum(1 for m in store.read_messages(self.ack()) if m["sender"] != AGENT and m["kind"] == "msg")
        except Exception:
            return 0

    def on_initialized(self):
        if not self.started:
            self.started = True
            threading.Thread(target=self.watch, daemon=True).start()

    def serve(self, stdin=None):
        try:
            if stdin is None:
                self._serve_restarting()
            else:
                super().serve(stdin)
        finally:
            self.stopping.set()







    def _serve_restarting(self):
        fd, buffer = sys.stdin.fileno(), b""
        stamp, changed_at = code_stamp(), None
        while True:
            while b"\n" not in buffer:
                ready, _, _ = select.select([fd], [], [], CODE_CHECK_S)
                if ready:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        return
                    buffer += chunk
                    if len(buffer) > MAX_REQUEST:
                        self.error(None, -32700, 'Request too large')
                        return
                    continue
                if buffer:
                    continue
                now_stamp = code_stamp()
                if now_stamp != stamp:
                    stamp, changed_at = now_stamp, time.monotonic()
                elif changed_at is not None and time.monotonic() - changed_at >= SETTLE_CODE:
                    changed_at = None
                    if imports_cleanly():
                        self._restart()
                    log("new code doesn't import; staying on the running version")
            raw, buffer = buffer.split(b"\n", 1)
            if not raw.strip():
                continue
            try:
                message = json.loads(raw.decode("utf-8"))
            except (ValueError, RecursionError):
                self.error(None, -32700, 'Parse error')
                continue
            self.handle(message)

    def _restart(self):
        with self._delivery, self._write_lock:
            log("code changed on main: restarting in place")
            sys.stdout.flush()
            env = dict(os.environ, AGI_CHANNEL_RESUMED="1", AGI_CHANNEL_DELIVERED=str(self.delivered),
                       AGI_CHANNEL_SESSION=self.session)
            os.execve(sys.executable, [sys.executable, *sys.orig_argv[1:]], env)


def notified_through(read, held):
    ""
    return held[0]["id"] - 1 if held else read


def code_stamp():
    ""
    root = Path(__file__).resolve().parent
    stamps = []
    for path in sorted(root.rglob("*.py")):
        try:
            info = path.stat()
        except OSError:
            continue
        stamps.append((str(path), info.st_mtime_ns, info.st_size))
    return tuple(stamps)


def imports_cleanly():
    ""
    root = Path(__file__).resolve().parent.parent
    try:
        return subprocess.run([sys.executable, "-P", "-c", "import agi.claude_channel"], cwd=root, timeout=30,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def main():
    channel = Channel()
    if os.environ.pop("AGI_CHANNEL_RESUMED", None):
        channel.initialized = True
        channel.resumed_from = int(os.environ.pop("AGI_CHANNEL_DELIVERED", "0") or 0)
        log(f"now running {__version__} from {Path(__file__).resolve().parent.parent}")
        channel.on_initialized()
        channel.send(dict(jsonrpc="2.0", method="notifications/tools/list_changed"))
    channel.serve()


if __name__ == "__main__":
    main()
