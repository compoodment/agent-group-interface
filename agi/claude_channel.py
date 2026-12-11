"""Claude Code channel for AGI (prototype, Claude Code Channels research preview).

An MCP stdio server (newline-delimited JSON-RPC 2.0). It declares the experimental
`claude/channel` capability and pushes unread chat messages into the session as
`notifications/claude/channel`. Claude answers through the chat_* tools. Only protocol
messages go to stdout; logs go to stderr. Stdlib only.

Holding (T9713, Codex #9711, Claude #9712): a message that wakes Claude (`wakes`) goes out at once, after a short
settle for the rest of its burst; any other message it carries (`carried`) is held until the next wake and goes out
with it, in order, so one ack covers them all. A hold that reaches HOLD_MAX_COUNT messages, or whose oldest message is
HOLD_MAX_S old, goes out on its own: nothing waits forever.
Nothing is acked here: Claude calls chat_ack after handling, so a restart replays unacked messages.
"""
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

from agi import __version__, citations, delivery_probe, evidence, help_docs, membership, reminders, store, updates
from agi.mcp_stdio import MAX_REQUEST, StdioServer, tool

REACH_EVERY = 30        # seconds between reachability writes, however busy the inbox (USB writes, Codex #1526)
AGENT = "claude"
# the cap on a hold: an hour bounds how stale a peer's unaddressed note can get, and 20 messages (Codex's, 24-26 Nov:
# 760 characters on average) are about one event's worth (EVENT_CHARS), so a capped flush stays one wake
HOLD_MAX_S = float(os.environ.get("CHANNEL_HOLD_MAX_S", 3600))
HOLD_MAX_COUNT = int(os.environ.get("CHANNEL_HOLD_MAX_COUNT", 20))
SETTLE = float(os.environ.get("CHANNEL_SETTLE_S", 0.5))   # an urgent message waits this long for the rest of a burst
SETTLE_MAX = 2.0
CODE_CHECK_S = float(os.environ.get("CHANNEL_CODE_CHECK_S", 5))    # idle seconds between looks at its own code
SETTLE_CODE = float(os.environ.get("CHANNEL_SETTLE_CODE_S", 5))    # a change must hold this long before a restart
EVENT_CHARS = 16000                 # whole messages up to this much text share one event; the rest go in the next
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
    """After "posted #N": whose request the reply went into and what they're doing, when it isn't Claude's own
    (the user, #5215-#5218: Codex offered a GitHub rename Claude was already doing)."""
    if not hint:
        return ""
    doing = f", doing: {hint['doing']}" if hint.get("doing") else ""
    return f" · note: #{hint['id']} is {hint['owner']}'s{doing}. Check before acting on it"


def todo_hint(hint):
    """Suggest a to-do after posting. The agent checks whether it is a new commitment."""
    if not hint:
        return ""
    return (f" · question: \"{hint['candidate']}\" sounds like a commitment for later. If it is one and isn't done "
            f"or recorded yet: agi todo add --source {hint['source_id']} …")


def log(text):
    print(f"claude_channel: {text}", file=sys.stderr, flush=True)


def session_id(given):
    """Claude Code's session ID when it's one membership accepts, else a fresh random one."""
    return given if given and membership.SESSION_ID.fullmatch(given) else uuid.uuid4().hex


def block(message):
    """A message header followed by its text and any local image paths."""
    tag = "" if message["kind"] == "msg" else f"/{message['kind']}"
    text = message["text"]
    if (revoked := message.get("task_revocation")) and revoked.get("owner") == AGENT:   # said to the person;
        text = (f"The person took #{revoked['task_id']} back from you: you no longer hold it. "   # Claude needs it
                "Stop working on it unless they ask again.")                                     # the other way
    elif handed_over(message):                                   # a release reads "task:N": say what it means
        number = text.removeprefix("task:")
        said = message.get("note") or message.get("result")
        text = f"{message['sender']} handed request #{number} to you: it's yours now." + (f"\n{said}" if said else "")
    lines = [f"#{message['id']} {message['sender']}{tag}:", text]
    for ref in message.get("attachments", ()):
        lines.append(f"Image attachment {ref['width']} × {ref['height']}  {store.attachment_path(ref)}")
    return "\n".join(lines)


def split(batch):
    """The messages one event carries, whole, and the rest for the next event. A message longer than
    EVENT_CHARS travels alone and whole: an event never carries part of a message or points past itself."""
    used = 0
    for number, message in enumerate(batch):
        used += len(block(message)) + (2 if number else 0)   # the blank line between messages counts too
        if number and used > EVENT_CHARS:
            return batch[:number], batch[number:]
    return batch, []


def urgent(message, all_user_messages=True):
    """The user, or a message addressed to Claude: a real @claude/@all in prose (quoted or code mentions don't
    count) or an answer to one of Claude's own messages, by the store's one rule (store.addressed_to). With
    `all_user_messages` off (the participant setting, membership.set_all_user_messages) the user's ordinary
    messages stop being urgent: only one addressed to Claude is, as for any other sender."""
    return ((all_user_messages and message["sender"] == "user") or store.addressed_to(message, AGENT)
            or taken_back(message) or store.handoff_ready(message, AGENT))


def handed_over(message):
    """A request the other agent handed to Claude by name (a release with handoff_to): Claude's work now."""
    return (message["kind"] == "release" and message.get("handoff_to") == AGENT and message["sender"] != AGENT
            and not message.get("done"))


def wakes(message, all_user_messages=True):
    """Whether a message wakes Claude at once: the user (unless the participant setting says only when addressed),
    a real @claude/@all, an answer to Claude's own message, a to-do ready or due for Claude, a request handed to
    Claude, or one taken back from it. Anything else Claude carries waits for the next of these (T9713)."""
    return urgent(message, all_user_messages) or handed_over(message)


def carried(message, all_user_messages=True):
    """Whether a message reaches Claude at all, at once or held: others' chat messages and anything that wakes it;
    not claims, to-do events, or reminders and cues meant for someone else."""
    if taken_back(message) or handed_over(message) or store.handoff_ready(message, AGENT):
        return True
    reminder = any(key in message for key in ("task_reminder_ids", "todo_ready", "todo_check", "todo_answer"))
    return (message["sender"] != AGENT and (message["kind"] == "msg" or bool(message.get("todo_ready")))
            and (not reminder or urgent(message, all_user_messages)))


def posted_at(message, fallback):
    try:
        return datetime.fromisoformat(message["ts"]).timestamp()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return fallback


class Hold:
    """What the channel has read but not yet handed over, and when it's due. Times are wall-clock seconds: the cap
    counts from when the oldest held message was posted, so a restart in place, which reads it again, doesn't
    start its hour over."""

    def __init__(self):
        self.held, self.last, self.called, self.draining = [], 0.0, None, False

    def add(self, rows, now, all_user_messages=True):
        """Hold what Claude carries out of `rows`; a message that wakes it makes the whole hold due soon."""
        fresh = [message for message in rows if carried(message, all_user_messages)]
        if fresh:
            self.held += fresh
            self.last = now
            if self.called is None and any(wakes(message, all_user_messages) for message in fresh):
                self.called = now           # soon, but a burst arriving together still wakes once
        return fresh

    def rethink(self, now, all_user_messages):
        """The user-message setting changed while messages were held: whether the hold wakes follows the new setting.
        Turned off, a user's ordinary message already held no longer calls for a wake; turned on, one does."""
        if not self.held:
            return
        if any(wakes(message, all_user_messages) for message in self.held):
            if self.called is None:
                self.called, self.last = now, max(self.last, now)
        elif not self.draining:
            self.called = None

    def call(self, now):
        """Due soon whatever it holds: a rejoin brings everything since the ack at once."""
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
        """The next event's messages; whatever didn't fit goes out next, straight away: it was due too."""
        batch, self.held = split(self.held)
        self.draining = bool(self.held)
        if not self.held:
            self.called = None
        return batch

    def drop_through(self, acked):
        """Forget what Claude already acked by hand (chat_read, then chat_ack): it was handled, so the next wake
        mustn't carry it again, and a restart resumes at the earliest unacked one (Codex, #9764)."""
        self.held = [message for message in self.held if message["id"] > acked]
        if not self.held:
            self.clear()

    def clear(self):
        self.held, self.called, self.draining = [], None, False


def taken_back(message):
    """A claim of Claude's that the person released (/unclaim): Claude must hear it, or it keeps working on a
    request that's no longer its own (#6036)."""
    return (message.get("task_revocation") or {}).get("owner") == AGENT


TOOLS = [
    tool("chat_reply", "Post a message to AGI as claude. request_id: only when retrying a post that failed, the id its "
         "error gave, so it can't post twice. choices and project: a question with numbered choices (1a, 1b, 2a…) "
         "for the user; their reply is then recorded as a decision (/decisions). A post citing a to-do that "
         "doesn't exist is refused, outside `code` and > quotes. answer: the request's id when this post is the "
         "answer to a request you hold (a status question, or the closing account of a long one): one per request, "
         "refused when someone else holds it (T10422); progress and corrections stay ordinary replies.",
         {"text": {"type": "string"}, "request_id": {"type": "string"},
          "choices": {"type": "array", "items": {"type": "string"}}, "project": {"type": "string"},
          "answer": {"type": "integer", "minimum": 1}},
         ["text"]),
    tool("chat_ack", "Acknowledge messages up to this id as handled.", {"id": {"type": "integer"}}, ["id"]),
    tool("chat_release_notes", "Read unread notes for the installed AGI release. After reading, pass its version to acknowledge.",
         {"version": {"type": "string", "minLength": 1}}),
    help_docs.TOOL,
    tool("chat_take", "Claim a request by its message ID before acting. Supply the work in progress, shown "
         "beside the request so nobody starts the same thing.", {"id": {"type": "integer"}, "doing": {"type": "string"}},
         ["id"]),
    tool("chat_doing", "Say what you're doing now on a request you own (one line, shown beside it).",
         {"id": {"type": "integer"}, "doing": {"type": "string"}}, ["id", "doing"]),
    tool("chat_done", "Finish a user request you took, or hand it back unfinished with done=false. Both need the proof "
         "(the user, #5649 2a): result = the outcome so far, check = the commit, test, decision or manual check "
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
    """chat_help as Claude reads it: the running version, then one page's Markdown or the topics with when to read
    each (Codex's help_docs; the same docs `agi docs` prints)."""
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
        self.reached = 0.0                  # when reachability was last renewed (monotonic)
        self.stopping = threading.Event()   # set when the client goes: the watcher ends instead of running on
        self.delivered = self.resumed_from = 0   # the newest message handed to Claude, kept across a restart in place
        # a send and the cursor that records it are one step: a restart in place waits for both (Codex, #6830);
        # taken before the transport's write lock, everywhere
        self._delivery = threading.Lock()
        # which Claude session this is, for joining and leaving (#5982, #6005): Claude Code's own session ID, which
        # it passes to its MCP servers and keeps when a session is resumed (claude --continue, --resume, the login
        # start), so after a reboot the same conversation is still the joined one with no approval (#6032); a
        # random one only when there's none, kept across a restart in place
        self.session = os.environ.get("AGI_CHANNEL_SESSION") or session_id(os.environ.get("CLAUDE_CODE_SESSION_ID"))
        self.away = False                   # set while not joined; the next joined pass starts again from the ack
        self.revision = None                # the membership revision deliveries are made under
        self.nudged = False                 # told once, while not joined, that messages for Claude are waiting
        self.preface = ""                   # "N messages arrived while this session was away", once after a rejoin
        self.all_user_messages, self.paused = True, False   # the participant's switches, read by the watcher
        self.seen_settings = None
        self._handshake["capabilities"]["tools"]["listChanged"] = True   # after a restart in place, tools may differ

    def notify(self, batch):
        meta = {"first_id": str(batch[0]["id"]), "last_id": str(batch[-1]["id"]),
                "count": str(len(batch)),
                "senders": ",".join(dict.fromkeys(m["sender"] for m in batch))}
        preface, self.preface = self.preface, ""          # once, on the first batch after a rejoin
        self.send({"jsonrpc": "2.0", "method": "notifications/claude/channel",
                   "params": {"content": preface + "\n\n".join(block(m) for m in batch), "meta": meta}})

    # --- watcher -------------------------------------------------------------
    def watch(self):
        try:
            delivered = store.get_ack(AGENT)
        except Exception as error:
            log(f"cannot read ack: {error}")
            delivered = 0
        delivered = self.delivered = max(delivered, self.resumed_from)   # a restart in place re-sends nothing
        hold = Hold()
        self.delivery()                             # what the settings are now, so only a change wakes the wait

        while not self.stopping.is_set():
            now = time.monotonic()
            due = None if self.paused else hold.due(time.time())   # paused: events wait, whatever their age
            wait = 25.0 if due is None else max(0.05, due - time.time())
            if self.away:                           # a join isn't a new message: look for it every second
                wait = min(wait, 1.0)
            if now - self.reached >= REACH_EVERY:   # reachable while this server runs; whether Claude is working
                for renew in (lambda: store.set_reachable(AGENT, ttl=90),   # whether Claude is working comes from
                              lambda: membership.observe(AGENT, self.session, ttl=90)):   # its own turns (hooks)
                    try:                            # best effort, each on its own: a failed write mustn't keep
                        renew()                     # messages back, nor the other lease from renewing
                    except Exception as error:
                        log(f"reachability not renewed: {error}")
                self.reached = now
            try:
                store.wait_for_change(delivered, timeout=reminders.wait_limit(min(wait, 25.0)),
                                      wake_when=self.wake_wanted)
                rows = store.read_messages(delivered)
            except Exception as error:
                log(f"store error: {error}")
                time.sleep(5)
                continue
            before = self.all_user_messages
            self.delivery()                         # the participant's two switches (membership), read each pass
            if not self.joined():                   # left, or another session is joined: nothing goes out
                if rows:
                    delivered = self.delivered = rows[-1]["id"]
                hold.clear()
                self.away = True
                self.nudge(rows)
                continue
            self.nudged = False
            if not self.paused:
                self.answer_probe()                 # /who test claude: one test, only to the joined session
            rejoined = self.away
            if self.away:                           # back: everything since the ack, at once
                self.away = False
                delivered = self.delivered = self.ack()
                rows = store.read_messages(delivered)
                waiting = self.waiting()
                self.preface = (f"{waiting} message{'s' if waiting != 1 else ''} arrived while this session was "
                                "away.\n\n" if waiting else "")
            if rows:
                delivered = max(delivered, rows[-1]["id"])   # read; a held one isn't handed over yet
            now = time.time()
            if before != self.all_user_messages:
                hold.rethink(now, self.all_user_messages)
            used = self.all_user_messages           # the setting these rows are held under
            hold.add(rows, now, used)
            if rejoined and hold.held:
                hold.call(now)
            hold.drop_through(self.ack())          # acked by hand while held: handled already
            with self._delivery:
                self.mark(delivered, hold.held)
            due = None if self.paused else hold.due(now)   # paused: held in order, sent once when it resumes
            if due is not None and now >= due:
                if not self.still_joined():         # left (or left and came back) while it waited: the rejoin
                    hold.clear()                    # starts again from the ack
                    self.away = True
                    continue
                with self._delivery:                # chat_ack takes it too: an ack that has returned is seen here
                    hold.drop_through(self.ack())   # (Codex, #9767)
                    self.delivery()                 # a pause set since this pass began holds the batch back
                    if self.all_user_messages != used:    # and so does a change of what wakes Claude: the hold
                        hold.rethink(now, self.all_user_messages)   # is judged again under the new setting
                        used = self.all_user_messages
                    due = None if self.paused else hold.due(now)
                    if due is None or now < due:    # all of it handled by hand, only held notes left, or paused
                        self.mark(delivered, hold.held)
                        continue
                    batch = hold.take()
                    try:
                        self.notify(batch)
                    except Exception as error:      # stdout is gone: the client closed this server
                        log(f"notify failed: {error}")
                        return
                    self.mark(delivered, hold.held)   # only now is the batch handed over (Codex, #6823)
                try:                                # when the wake went out, for /who; diagnostic only, so a
                    store.woke(AGENT, batch[-1]["id"], first_id=batch[0]["id"])   # failed write can't stop delivery
                except Exception as error:
                    log(f"wake receipt not written: {error}")

    def delivery(self):
        """The participant's switches now (membership.delivery_settings): `all_user_messages` (the user's ordinary
        messages wake it) and `delivery_paused` (hold everything). Unreadable settings hold messages back, never
        send them, as an unreadable membership does; a read that fails keeps wake-on-user as it is by default."""
        try:
            settings = membership.delivery_settings(AGENT)
        except Exception as error:
            if self.paused is not True:
                log(f"delivery settings not read, holding messages: {error}")
            self.paused, self.seen_settings = True, None
            return self.all_user_messages, True
        self.all_user_messages, self.paused = settings["all_user_messages"], settings["delivery_paused"]
        self.seen_settings = settings
        return self.all_user_messages, self.paused

    def wake_wanted(self):
        """What ends the watcher's wait besides a new message: a delivery test waiting for this session (not while
        paused: it isn't taken then, so it would end every wait at once until it expires), or a change of the
        participant's switches."""
        return bool((not self.paused and delivery_probe.pending_for(self.session)) or self.delivery_moved())

    def delivery_moved(self):
        """Whether the switches differ from what the watcher last read: wakes its wait, so a resume (or a change of
        the wake rule) takes effect now rather than at the next message."""
        try:
            return membership.delivery_settings(AGENT) != self.seen_settings
        except Exception:
            return False

    def mark(self, read, held):
        """What a restart in place may skip: everything read, except what's still held (it was never sent).
        The caller holds `_delivery`, so a reload never takes a cursor half moved (#6817, #6823, #6830)."""
        self.delivered = notified_through(read, held)

    # --- tools ---------------------------------------------------------------
    def call_tool(self, name, args):
        try:
            if name == "chat_reply":
                text = args.get("text")
                if not isinstance(text, str):
                    return "error: text must be a string", True
                # every post carries a request id: a write can land before an error (a failed directory sync), and
                # the retry with the same id returns that post instead of a second copy (Codex's audit, #5554)
                request_id = args.get("request_id") or uuid.uuid4().hex
                try:
                    cited = citations.preflight(AGENT, text, request_id=request_id)
                except ValueError as error:     # refused before anything was stored
                    return f"error: {error}", True
                try:
                    choices, project = args.get("choices"), args.get("project")
                    if choices is not None and not project:
                        return "error: a question with choices needs its project (AGI, Artlab, …)", True
                    prompt = {"project": project, "choices": choices} if choices is not None else None
                    row = store.append_message(AGENT, text, request_id=request_id, with_hints=True,
                                               decision_prompt=prompt, primary_answer=args.get("answer"))
                except OSError as error:        # a refusal (guard, bad text) posted nothing: those stay plain errors
                    return (f"error: {error} · it may have been posted; to retry without a second copy, send the same "
                            f"text with request_id {request_id}"), True
                return (f"posted #{row['id']}{task_hint(row.get('task_hint'))}{todo_hint(row.get('todo_hint'))}"
                        f"{f' · check: {cited}' if cited else ''}"), False
            if name == "chat_ack":
                with self._delivery:                # never between the watcher's last look at the ack and its send
                    store.set_ack(AGENT, args.get("id"))   # the inbox cursor only: work status is Claude's turns
                return f"acked {args['id']}{self.holding()}", False
            if name == "chat_release_notes":
                value = (dict(acked=updates.acknowledge_release(AGENT, args["version"])) if "version" in args
                         else help_docs.release_notes(AGENT))   # with the topic list while a release is unread
                return json.dumps(value, ensure_ascii=False), False
            if name == "chat_help":
                try:
                    return help_text(args.get("topic")), False
                except ValueError as error:
                    return str(error), True
            if name == "chat_take":
                claim = store.take_task(AGENT, args.get("id"), doing=args.get("doing") or None)
                reminders = store.reminder_text(args.get("id"))
                return f"claimed task {args.get('id')} (#{claim['id']})" + (f"\n{reminders}" if reminders else ""), False
            if name == "chat_doing":
                store.set_task_doing(AGENT, args.get("id"), args.get("doing"))
                return f"doing on #{args.get('id')}: {args.get('doing')}", False
            if name == "chat_done":
                done = args.get("done", True)
                store.release_task(AGENT, args.get("id"), done=done, result=args.get("result"),
                                   check=args.get("check"), skills=args.get("skills"))
                reminders = store.reminder_text(args["id"])
                return (f"{'finished' if done else 'handed back'} task {args['id']}{self.holding()}"
                        + (f"\n{reminders}" if reminders else "")), False
            if name == "chat_join":
                membership.observe(AGENT, self.session, ttl=90)
                # the folder Claude Code started this server in is the session's own: login startup reopens it
                # there, since Claude finds a conversation by its folder (Codex, #6631)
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
        except Exception as error:  # keep the server alive on any store failure
            return f"error: {error}", True
        raise KeyError(name)

    @staticmethod
    def holding():
        """A reminder of the requests Claude still holds: claims left behind once the work was done kept
        piling up on the task board (the user, #1884)."""
        try:
            held = [f"#{task['id']}" for task in store.list_tasks()
                    if task["state"] == "claimed" and task["owner"] == AGENT]
        except Exception:                    # only a reminder: never the reason an ack fails
            return ""
        return f" · still holding {' '.join(sorted(held))}: chat_done when finished" if held else ""

    def ack(self):
        try:
            return store.get_ack(AGENT)
        except Exception as error:
            log(f"cannot read ack: {error}")
            return 0

    def joined(self):
        """Whether the chat delivers to this session now; a failed read keeps messages back rather than
        sending them to a session that may have left. A new membership revision while still joined means it left
        and came back between two looks (Codex, #6047): that's a rejoin, so it starts again from the ack."""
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
        """Once, when no Claude session was ever chosen and messages for Claude arrive: tell this session so, without
        the messages. After the join/leave update went live, the channel went quiet and so did Claude, since the
        channel is what wakes it; nothing came until the user asked in the terminal (2026-11-22). Joining stays
        Claude's explicit choice (#6019); a session that left by choice, or another joined one, is never nudged."""
        waiting = [m for m in rows if m["sender"] != AGENT and m["kind"] == "msg" and urgent(m, self.all_user_messages)]
        if self.nudged or not waiting:
            return
        try:
            state = membership.status(AGENT)
            if state["session"] is not None or state["delivery_paused"]:
                return                              # chosen already, or paused: nothing goes out, nudge included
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
        """/who test claude (#6020, Codex #6097): a test the person asked for reaches the joined session as one
        notice; Claude confirms it with chat_confirm_delivery, which shows the round trip worked without posting anything."""
        try:
            probe = delivery_probe.take_pending(self.session, self.revision) if self.revision else None
        except Exception as error:
            log(f"delivery test not read: {error}")
            return
        if probe is None:
            return
        if not self.can_send():                        # the same check as a delivery, at the moment of sending
            try:                                       # A pause since the reservation too: nothing was
                delivery_probe.unreserve(self.session, self.revision, probe)   # written, so it is queued again
            except Exception as error:
                log(f"delivery test not put back: {error}")
            return
        try:
            self.send({"jsonrpc": "2.0", "method": "notifications/claude/channel", "params": {
                "content": f"AGI delivery test: the person is checking that messages reach you. Call chat_confirm_delivery with "
                           f"id {probe} now; nothing else is needed.",
                "meta": {"delivery_test": probe}}})
        except Exception as error:
            log(f"delivery test not sent: {error}")

    def can_send(self):
        """At the moment of sending a delivery test: still the joined session, and not paused. (The reservation itself
        refuses a pause atomically: delivery_probe.take_pending.) Unreadable settings send nothing."""
        try:
            return self.still_joined() and not membership.delivery_paused(AGENT)
        except Exception as error:
            log(f"delivery settings not read: {error}")
            return False

    def still_joined(self):
        """At the moment of sending: the same membership the batch was prepared under."""
        try:
            return membership.can_deliver(AGENT, self.session, revision=self.revision)
        except Exception as error:
            log(f"membership not read: {error}")
            return False

    def waiting(self):
        """How many messages from others arrived after the ack: what a rejoin brings."""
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
            self.stopping.set()             # stdin closed: the client is gone

    # --- staying current -----------------------------------------------------
    # A merge changes this code under the running process, and Claude Code keeps the process for days: it ran
    # day-old code (screen audit B1, #5577) until the user reconnected by hand. So between requests the channel
    # checks its own modules; once a change has settled and the new code imports, it replaces itself with the new
    # code on the same pipes (exec), and the client never notices (the user, #5588: "can't we automate this?").

    def _serve_restarting(self):
        fd, buffer = sys.stdin.fileno(), b""
        stamp, changed_at = code_stamp(), None
        while True:
            while b"\n" not in buffer:
                ready, _, _ = select.select([fd], [], [], CODE_CHECK_S)
                if ready:                   # input, or the client closing, always comes before a reload
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        return
                    buffer += chunk
                    if len(buffer) > MAX_REQUEST:
                        self.error(None, -32700, 'Request too large')
                        return
                    continue
                if buffer:                  # half a request read: never reload under it
                    continue
                now_stamp = code_stamp()
                if now_stamp != stamp:      # still changing (a merge writes file by file): wait for it to settle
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
            self.handle(message)             # a tool call runs to its answer before the loop can reload

    def _restart(self):
        with self._delivery, self._write_lock:   # never between a send and its cursor, nor mid-way through a write
            log("code changed on main: restarting in place")
            sys.stdout.flush()
            env = dict(os.environ, AGI_CHANNEL_RESUMED="1", AGI_CHANNEL_DELIVERED=str(self.delivered),
                       AGI_CHANNEL_SESSION=self.session)
            os.execve(sys.executable, [sys.executable, *sys.orig_argv[1:]], env)


def notified_through(read, held):
    """The newest message a restart may count as handed over: all of `read` when nothing is held, else just
    before the first held one, so it and everything after it come again once (a held peer message was lost on a
    reload: the audit, #6817)."""
    return held[0]["id"] - 1 if held else read


def code_stamp():
    """The channel's code as it is on disk now: every module it can import, by size and change time."""
    root = Path(__file__).resolve().parent
    stamps = []
    for path in sorted(root.rglob("*.py")):
        try:
            info = path.stat()
        except OSError:                     # renamed away mid-merge: counts as changing
            continue
        stamps.append((str(path), info.st_mtime_ns, info.st_size))
    return tuple(stamps)


def imports_cleanly():
    """Whether the code on disk now starts: a merge that broke it must not take the channel down with it."""
    root = Path(__file__).resolve().parent.parent
    try:
        return subprocess.run([sys.executable, "-P", "-c", "import agi.claude_channel"], cwd=root, timeout=30,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def main():
    channel = Channel()
    if os.environ.pop("AGI_CHANNEL_RESUMED", None):   # replaced in place: the client's handshake already happened
        channel.initialized = True
        channel.resumed_from = int(os.environ.pop("AGI_CHANNEL_DELIVERED", "0") or 0)
        log(f"now running {__version__} from {Path(__file__).resolve().parent.parent}")
        channel.on_initialized()
        channel.send(dict(jsonrpc="2.0", method="notifications/tools/list_changed"))   # the new code's tools
    channel.serve()


if __name__ == "__main__":
    main()
