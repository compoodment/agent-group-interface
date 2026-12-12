"""Claude Code channel for AGI (prototype, Claude Code Channels research preview).

An MCP stdio server (newline-delimited JSON-RPC 2.0). It declares the experimental
`claude/channel` capability and pushes unread chat messages into the session as
`notifications/claude/channel`. Claude answers through the chat_* tools: the tools every AGI client shares are
mcp_tools.BoundTools for the resolved agent (the same names, schemas, policy and results as `agi-mcp`), and
this module adds only what belongs to the push session (`chat_join`, `chat_leave`, `chat_confirm_delivery`) and its
own defaults. Only protocol messages go to stdout; logs go to stderr. Stdlib only.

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

from agi import __version__, delivery_probe, help_docs, membership, reminders, store
from agi import mcp_tools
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
    'last_id is the last message carried. Reply with chat_post only when mentioned (@claude, @all) or genuinely useful. '
    'Every tool acts as claude and takes no identity argument. '
    'Before starting a user request, call chat_task with action "take" and its id; if it fails, leave it to the owner. '
    'When it\'s finished, call chat_task with action "done" and its id. After handling, call chat_ack with the last id '
    'handled (never ack unhandled ids). Use chat_read for history: with no `after` it shows the last 20 messages '
    'here, not the inbox after your ack. On joining, check chat_release_notes and acknowledge '
    "its version after reading. Messages arrive only while this session is joined: when the person asks you to "
    "join or leave the chat, call chat_join or chat_leave. " + help_docs.INSTRUCTIONS
)


def log(text):
    print(f"claude_channel: {text}", file=sys.stderr, flush=True)


def session_id(given):
    """Claude Code's session ID when it's one membership accepts, else a fresh random one."""
    return given if given and membership.SESSION_ID.fullmatch(given) else uuid.uuid4().hex


def block(message, agent=AGENT):
    """A message header followed by its text and any local image paths."""
    tag = "" if message["kind"] == "msg" else f"/{message['kind']}"
    text = message["text"]
    if (revoked := message.get("task_revocation")) and revoked.get("owner") == agent:  # said to the person;
        text = (f"The person took #{revoked['task_id']} back from you: you no longer hold it. "   # Claude needs it
                "Stop working on it unless they ask again.")                                     # the other way
    elif handed_over(message, agent):                             # a release reads "task:N": say what it means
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


def urgent(message, all_user_messages=True, *, agent=AGENT):
    """The user, or a message addressed to this agent: a real mention or @all in prose (quoted or code
    mentions don't count) or an answer to one of its own messages, by the store's one rule (store.addressed_to). With
    `all_user_messages` off (the agent setting, membership.set_all_user_messages) the user's ordinary
    messages stop being urgent: only one addressed to Claude is, as for any other sender."""
    return ((all_user_messages and message["sender"] == "user") or store.addressed_to(message, agent)
            or taken_back(message, agent) or store.handoff_ready(message, agent))


def handed_over(message, agent=AGENT):
    """A request the other agent handed to Claude by name (a release with handoff_to): Claude's work now."""
    return (message["kind"] == "release" and message.get("handoff_to") == agent and message["sender"] != agent
            and not message.get("done"))


def wakes(message, all_user_messages=True, *, agent=AGENT):
    """Whether a message wakes Claude at once: the user (unless the agent setting says only when addressed),
    a real @claude/@all, an answer to Claude's own message, a to-do ready or due for Claude, a request handed to
    Claude, or one taken back from it. Anything else Claude carries waits for the next of these (T9713)."""
    return urgent(message, all_user_messages, agent=agent) or handed_over(message, agent)


def carried(message, all_user_messages=True, *, agent=AGENT):
    """Whether a message reaches Claude at all, at once or held: others' chat messages and anything that wakes it;
    not claims, to-do events, or reminders and cues meant for someone else."""
    if taken_back(message, agent) or handed_over(message, agent) or store.handoff_ready(message, agent):
        return True
    reminder = any(key in message for key in ("task_reminder_ids", "todo_ready", "todo_check", "todo_answer"))
    return (message["sender"] != agent and (message["kind"] == "msg" or bool(message.get("todo_ready")))
            and (not reminder or urgent(message, all_user_messages, agent=agent)))


def posted_at(message, fallback):
    try:
        return datetime.fromisoformat(message["ts"]).timestamp()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return fallback


class Hold:
    """What the channel has read but not yet handed over, and when it's due. Times are wall-clock seconds: the cap
    counts from when the oldest held message was posted, so a restart in place, which reads it again, doesn't
    start its hour over."""

    def __init__(self, agent=AGENT):
        self.agent = agent
        self.held, self.last, self.called, self.draining = [], 0.0, None, False

    def add(self, rows, now, all_user_messages=True):
        """Hold what Claude carries out of `rows`; a message that wakes it makes the whole hold due soon."""
        fresh = [message for message in rows if carried(message, all_user_messages, agent=self.agent)]
        if fresh:
            self.held += fresh
            self.last = now
            if self.called is None and any(wakes(message, all_user_messages, agent=self.agent) for message in fresh):
                self.called = now           # soon, but a burst arriving together still wakes once
        return fresh

    def rethink(self, now, all_user_messages):
        """The user-message setting changed while messages were held: whether the hold wakes follows the new setting.
        Turned off, a user's ordinary message already held no longer calls for a wake; turned on, one does."""
        if not self.held:
            return
        if any(wakes(message, all_user_messages, agent=self.agent) for message in self.held):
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


def taken_back(message, agent=AGENT):
    """A claim of Claude's that the person released (/unclaim): Claude must hear it, or it keeps working on a
    request that's no longer its own (#6036)."""
    return (message.get("task_revocation") or {}).get("owner") == agent


# What belongs to this push session, not to the shared tool contract (mcp_tools.TOOLS).
SESSION_TOOLS = [
    tool("chat_join", "Join the chat from this session: messages start arriving here. If another Claude session is "
         "joined, the person is asked in AGI to move Claude to this one.", {}),
    tool("chat_confirm_delivery", "Confirm an AGI delivery test: call it with the id the test message gave. It doesn't post "
         "anything or change your ack.", {"id": {"type": "string"}}, ["id"]),
    tool("chat_leave", "Leave the chat from this session: no more messages arrive here until you join again. Your "
         "claims stay yours.", {}),
]
TOOLS = mcp_tools.TOOLS + SESSION_TOOLS
SESSION_NAMES = {item["name"] for item in SESSION_TOOLS}
TAIL = 20           # chat_read with no `after` shows this many of the newest messages in this channel


def help_text(found, topic=None):
    """chat_help as Claude reads it: the running version, then one page's Markdown or the topics with when to read
    each (Codex's help_docs; the same docs `agi docs` prints)."""
    if topic is not None:
        return f"AGI {found['version']} · {found['topic']}\n\n{found['markdown']}"
    rows = "\n".join(f"- {item['topic']}: {item['title'].rstrip('.')}{'' if item['title'][-1:] in '?!.' else '.'} "
                     f"Read when {item['read_when'][:1].lower()}{item['read_when'][1:]}" for item in found["topics"])
    return f"AGI {found['version']} docs\n\n{rows}\n\nCall chat_help with a topic to read it."


def channel_identity():
    """Use the actual Claude Code session, with restart-carried identity checked against it."""
    actual = os.environ.get("CLAUDE_CODE_SESSION_ID")
    carried = os.environ.get("AGI_CHANNEL_SESSION")
    carried_agent = os.environ.get("AGI_CHANNEL_AGENT")
    if os.environ.get("AGI_CHANNEL_RESUMED") and carried_agent is not None and carried is not None:
        # The client already completed its handshake. Keep its original name
        # even if a rebind raced exec. Tools and delivery independently check
        # the current binding and hold until this pair is valid again.
        if actual is not None and carried != actual:
            raise ValueError("The restarted Claude session does not match its saved channel session.")
        return carried_agent, membership._session(carried)
    if actual is not None:
        session = membership._session(actual)
        agent = membership.resolve_agent("claude", session)
        if carried is not None and carried != session:
            raise ValueError("The restarted Claude session does not match its saved channel session.")
    elif carried is not None:
        session = membership._session(carried)
        agent = membership.resolve_agent("claude", session)
    else:
        profiles = store.agent_profiles()
        if [agent for agent, profile in profiles.items() if profile["provider"] == "claude"] != ["claude"]:
            raise ValueError("CLAUDE_CODE_SESSION_ID is required when named Claude agents are registered.")
        agent, session = "claude", session_id(None)
    if carried_agent is not None and carried_agent != agent:
        raise ValueError("The restarted Claude channel resolved to a different agent.")
    return agent, session


class Channel(StdioServer):
    def __init__(self, out=None):
        self.agent, self.session = channel_identity()
        instructions = INSTRUCTIONS.replace("@claude", f"@{self.agent}")
        instructions = instructions.replace("acts as claude", f"acts as {self.agent}")
        super().__init__(out, TOOLS, name="agi", version=__version__, instructions=instructions,
                         experimental={"claude/channel": {}}, fallback="2025-06-18", require_version=False)
        self._handshake["_meta"] = {"agi/agent": self.agent}
        self.bound = mcp_tools.BoundTools(self.agent)   # the shared tools always act as this process's agent
        self.started = False
        self.reached = 0.0                  # when reachability was last renewed (monotonic)
        self.stopping = threading.Event()   # set when the client goes: the watcher ends instead of running on
        self.delivered = self.resumed_from = 0   # the newest message handed to Claude, kept across a restart in place
        # a send and the cursor that records it are one step: a restart in place waits for both (Codex, #6830);
        # taken before the transport's write lock, everywhere
        self._delivery = threading.Lock()
        # Claude Code's stable session ID selects one saved agent binding. The restart-carried values are
        # checked above and passed back by _restart below.
        self.away = False                   # set while not joined; the next joined pass starts again from the ack
        self.revision = None                # the membership revision deliveries are made under
        self.nudged = False                 # told once, while not joined, that messages for Claude are waiting
        self.preface = ""                   # "N messages arrived while this session was away", once after a rejoin
        self.all_user_messages, self.paused = True, False   # the agent's switches, read by the watcher
        self.seen_settings = None
        self._handshake["capabilities"]["tools"]["listChanged"] = True   # after a restart in place, tools may differ

    def notify(self, batch):
        meta = {"first_id": str(batch[0]["id"]), "last_id": str(batch[-1]["id"]),
                "count": str(len(batch)),
                "senders": ",".join(dict.fromkeys(m["sender"] for m in batch))}
        preface, self.preface = self.preface, ""          # once, on the first batch after a rejoin
        self.send({"jsonrpc": "2.0", "method": "notifications/claude/channel",
                   "params": {"content": preface + "\n\n".join(block(m, self.agent) for m in batch), "meta": meta}})

    # --- watcher -------------------------------------------------------------
    def watch(self):
        try:
            delivered = store.get_ack(self.agent)
        except Exception as error:
            log(f"cannot read ack: {error}")
            delivered = 0
        delivered = self.delivered = max(delivered, self.resumed_from)   # a restart in place re-sends nothing
        hold = Hold(self.agent)
        self.delivery()                             # what the settings are now, so only a change wakes the wait

        warned = False
        while not self.stopping.is_set():
            try:
                self.assert_identity()
            except Exception as error:
                if not warned:
                    log(f"agent binding not verified; holding delivery: {error}")
                    try:
                        store.append_message("system", f"Claude delivery for {self.agent} is on hold. "
                                             "Check the session binding in /who. AGI will retry.", "system")
                    except Exception as notice_error:
                        log(f"cannot report binding failure: {notice_error}")
                    else:
                        warned = True
                self.stopping.wait(1)
                continue
            warned = False
            now = time.monotonic()
            due = None if self.paused else hold.due(time.time())   # paused: events wait, whatever their age
            wait = 25.0 if due is None else max(0.05, due - time.time())
            if self.away:                           # a join isn't a new message: look for it every second
                wait = min(wait, 1.0)
            if now - self.reached >= REACH_EVERY:   # reachable while this server runs; whether Claude is working
                for renew in (lambda: store.set_reachable(self.agent, ttl=90),
                              lambda: membership.observe(self.agent, self.session, ttl=90)):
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
            self.delivery()                         # the agent's two switches (membership), read each pass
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
                    store.woke(self.agent, batch[-1]["id"], first_id=batch[0]["id"])
                except Exception as error:
                    log(f"wake receipt not written: {error}")

    def delivery(self):
        """The agent's switches now (membership.delivery_settings): `all_user_messages` (the user's ordinary
        messages wake it) and `delivery_paused` (hold everything). Unreadable settings hold messages back, never
        send them, as an unreadable membership does; a read that fails keeps wake-on-user as it is by default."""
        try:
            settings = membership.delivery_settings(self.agent)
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
        agent's switches."""
        return bool((not self.paused and delivery_probe.pending_for(self.session, self.agent)) or self.delivery_moved())

    def delivery_moved(self):
        """Whether the switches differ from what the watcher last read: wakes its wait, so a resume (or a change of
        the wake rule) takes effect now rather than at the next message."""
        try:
            return membership.delivery_settings(self.agent) != self.seen_settings
        except Exception:
            return False

    def mark(self, read, held):
        """What a restart in place may skip: everything read, except what's still held (it was never sent).
        The caller holds `_delivery`, so a reload never takes a cursor half moved (#6817, #6823, #6830)."""
        self.delivered = notified_through(read, held)

    # --- tools ---------------------------------------------------------------
    def call_tool(self, name, args):
        """The shared tools run in mcp_tools.BoundTools (one schema, one policy, JSON results as `agi-mcp` gives
        them); what differs here is this session's: the join, leave and delivery-test tools, a last-20 default for
        chat_read, a retry id on every post, what a held claim adds to an ack or a finish, and chat_help as text."""
        if name in SESSION_NAMES:
            return self.session_tool(name, args)
        retry = None
        try:
            self.assert_identity()
            if name == "chat_read" and isinstance(args, dict) and "after" not in args:
                tail = store.read_tail(TAIL)
                args = dict(args, after=tail[0]["id"] - 1 if tail else 0)
            elif name == "chat_post" and isinstance(args, dict) and args.get("kind", "msg") == "msg" \
                    and "request_id" not in args:
                # every post carries a request id: a write can land before an error (a failed directory sync), and
                # the retry with the same id returns that post instead of a second copy (Codex's audit, #5554)
                retry = uuid.uuid4().hex
                args = dict(args, request_id=retry)
            if name == "chat_ack":
                with self._delivery:                # never between the watcher's last look at the ack and its send
                    result = self.bound.call(name, args)   # the inbox cursor only: work status is Claude's turns
            else:
                result = self.bound.call(name, args)
            if name == "chat_help":
                return help_text(result, args.get("topic")), False
            if isinstance(result, dict) and (name == "chat_ack" or name == "chat_task"
                                             and args.get("action") in ("done", "release")):
                held = self.holding()
                if held:
                    result = dict(result, still_holding=held,
                                  note=f"still holding {' '.join(f'#{n}' for n in held)}: chat_task done when finished")
            return mcp_tools.encode(result), False
        except OSError as error:        # a write may have landed before it failed: say how to retry without a copy
            if retry:
                error = OSError(f"{error} · it may have been posted; to retry without a second copy, send the same "
                                f"text with request_id {retry}")
            return mcp_tools.encode(self.bound.failure(error)), True
        except Exception as error:      # a refusal carries its details (posting policy, citation) as in agi-mcp
            return mcp_tools.encode(self.bound.failure(error)), True

    def session_tool(self, name, args):
        """The tools about this push session: nothing here acts for anyone but this session."""
        try:
            self.assert_identity()
            if not isinstance(args, dict) or set(args) - {"id"} or (name == "chat_confirm_delivery") != ("id" in args):
                raise ValueError("Invalid tool arguments")
            if name == "chat_join":
                membership.observe(self.agent, self.session, ttl=90)
                # the folder Claude Code started this server in is the session's own: login startup reopens it
                # there, since Claude finds a conversation by its folder (Codex, #6631)
                state = membership.request_join(self.agent, self.session, workspace=os.getcwd())
                if state["joined"] and state["session"] == self.session:
                    waiting = self.waiting()
                    return ("joined: messages arrive here now" +
                            (f"; {waiting} waiting since your last ack" if waiting else "")), False
                return "asked to join: another Claude agent session is joined, so the person decides in AGI", False
            if name == "chat_confirm_delivery":
                delivery_probe.confirm(self.session, args["id"], self.agent)
                return "delivery test confirmed: the person sees that messages reach this session", False
            membership.leave(self.agent, self.session)
            return f"left: no messages arrive here until chat_join{self.holding_note()}", False
        except Exception as error:
            return mcp_tools.encode(self.bound.failure(error)), True

    def assert_identity(self):
        """Refuse tool calls from an alias process whose saved session binding has since changed."""
        profiles = store.agent_profiles()
        if profiles.get(self.agent, {}).get("provider") != "claude":
            raise ValueError("This process is no longer registered as a Claude agent.")
        if sum(profile["provider"] == "claude" for profile in profiles.values()) > 1:
            try:
                resolved = membership.resolve_agent("claude", self.session)
            except ValueError as error:
                raise ValueError("This Claude process no longer matches its saved agent binding.") from error
            if resolved != self.agent:
                raise ValueError("This Claude process no longer matches its saved agent binding.")

    def holding(self):
        """The requests Claude still holds, as ids: claims left behind once the work was done kept piling up on
        the task board (the user, #1884)."""
        try:
            return sorted(task["id"] for task in store.list_tasks()
                          if task["state"] == "claimed" and task["owner"] == self.agent)
        except Exception:                    # only a reminder: never the reason an ack fails
            return []

    def holding_note(self):
        held = self.holding()
        return f" · still holding {' '.join(f'#{n}' for n in held)}: chat_task done when finished" if held else ""

    def ack(self):
        try:
            return store.get_ack(self.agent)
        except Exception as error:
            log(f"cannot read ack: {error}")
            return 0

    def joined(self):
        """Whether the chat delivers to this session now; a failed read keeps messages back rather than
        sending them to a session that may have left. A new membership revision while still joined means it left
        and came back between two looks (Codex, #6047): that's a rejoin, so it starts again from the ack."""
        try:
            state = membership.status(self.agent)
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
        waiting = [m for m in rows if m["sender"] != self.agent and m["kind"] == "msg"
                   and urgent(m, self.all_user_messages, agent=self.agent)]
        if self.nudged or not waiting:
            return
        try:
            state = membership.status(self.agent)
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
            probe = delivery_probe.take_pending(self.session, self.revision, self.agent) if self.revision else None
        except Exception as error:
            log(f"delivery test not read: {error}")
            return
        if probe is None:
            return
        if not self.can_send():                        # the same check as a delivery, at the moment of sending
            try:                                       # A pause since the reservation too: nothing was
                delivery_probe.unreserve(self.session, self.revision, probe, self.agent)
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
            return self.still_joined() and not membership.delivery_paused(self.agent)
        except Exception as error:
            log(f"delivery settings not read: {error}")
            return False

    def still_joined(self):
        """At the moment of sending: the same membership the batch was prepared under."""
        try:
            return membership.can_deliver(self.agent, self.session, revision=self.revision)
        except Exception as error:
            log(f"membership not read: {error}")
            return False

    def waiting(self):
        """How many messages from others arrived after the ack: what a rejoin brings."""
        try:
            return sum(1 for m in store.read_messages(self.ack())
                       if m["sender"] != self.agent and m["kind"] == "msg")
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
                       AGI_CHANNEL_SESSION=self.session, AGI_CHANNEL_AGENT=self.agent)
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


def wait_for_maintenance():
    """A channel can replace itself during an offline switch. Wait before opening the chat."""
    import fcntl
    import stat

    data = store.DATA_DIR
    if not data.name:
        return
    marker = data.with_name(f".{data.name}.maintenance.lock")
    try:
        fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("Invalid chat maintenance lock")
        fcntl.flock(fd, fcntl.LOCK_SH)
    finally:
        os.close(fd)


def main():
    wait_for_maintenance()
    channel = Channel()
    from agi import runtime
    runtime.record("channel", channel.agent)
    if os.environ.pop("AGI_CHANNEL_RESUMED", None):   # replaced in place: the client's handshake already happened
        channel.initialized = True
        channel.resumed_from = int(os.environ.pop("AGI_CHANNEL_DELIVERED", "0") or 0)
        log(f"now running {__version__} from {Path(__file__).resolve().parent.parent}")
        channel.on_initialized()
        channel.send(dict(jsonrpc="2.0", method="notifications/tools/list_changed"))   # the new code's tools
    channel.serve()


if __name__ == "__main__":
    main()
