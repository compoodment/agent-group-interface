"""Thread Focus (T22885, settled in #22863): one conversation on its own, the message it starts from and every reply
that leads back to it, in time order. It is a view like /find's, so Tab goes back, Esc returns to the latest, and
reading it never moves the chat's read marker past the messages it skips."""
from agi import addressing, store
from agi.ui.text import reason

HELP = {"/thread": ("N", "one conversation on its own: message N, what it answers and every reply")}


def parent(message):
    """The message this one answers, by its reply field or its ↪ #N, or None."""
    if message.get("kind") != "msg":
        return None
    return message.get("reply_to") or addressing.reply_id(message.get("text") or "")


def thread(message_id, read=None):
    """(root id, the thread's messages in time order, whether the chain reached a message nothing answers) for
    message `message_id`; ValueError when it doesn't exist. `read(after, limit)` reads the journal, off the input
    thread. Each step goes to a lower number, so the walk always ends (Codex, #24775: no fixed cap)."""
    read = read or (lambda after, limit=None: store.read_messages(after, limit=limit))
    found = read(message_id - 1, 1)
    if not found or found[0]["id"] != message_id:
        raise ValueError(f"There's no message #{message_id}")
    root, complete = found[0], True
    while (up := parent(root)) and up < root["id"]:   # up the chain to the message nothing answers
        above = read(up - 1, 1)
        if not above or above[0]["id"] != up:
            complete = False             # the message it answers isn't in the log: start from here, and say so
            break
        root = above[0]
    members, shown = {root["id"]}, [root]
    for message in read(root["id"]):     # everything after the root, once: a reply joins if its parent did
        if message["kind"] == "msg" and parent(message) in members:
            members.add(message["id"])
            shown.append(message)
    return root["id"], shown, complete


class ThreadView:
    def _thread_selection(self):
        panel = getattr(self, "panel_state", None)
        return (panel, panel.chosen if panel is not None else None,
                getattr(self, "pick", None), getattr(self, "rail_focus", None), getattr(self, "todo_focus", None))

    def show_thread(self, argument):
        """/thread N: read the thread off the input thread, then show it in place of the chat. A read that comes back
        after you've moved on (Esc, Tab, another jump, or moving a list pick) is dropped (Codex, #24775, #30002)."""
        target = argument.strip().removeprefix("#")
        if not target.isascii() or not target.isdigit() or int(target) < 1:
            self.note("Usage: /thread N · the number of any message in the conversation", "error")
            return False
        # where Tab and Esc come back to, kept with the request and added to the history only if the thread opens:
        # a failed or cancelled one leaves no return point behind (Codex, #24780)
        back, self.command_place = self.command_place or self.here(), None
        self.nav += 1
        self.thread_removed = {}             # removals that land while it is read, applied before it shows
        # the newest message this screen knew when asking: what arrives after it has to be caught up on opening
        asked = self.thread_pending = (self.nav, self.here(), back, getattr(self, "last_id", 0),
                                       self._thread_selection())
        self.read_store(lambda: thread(int(target)),
                        lambda result: self.thread_read(int(target), asked, result))
        return True

    def cancel_thread(self):
        """Esc or Tab while a thread is still being read: drop it before it opens, give back the place it saved,
        and count the key as no reading (Codex, #24777). True when there was one to cancel."""
        if getattr(self, "thread_pending", None) is None:
            return False
        self.thread_pending = None           # nothing was added to the history for it, so nothing to take back
        self.interacted = False
        self.note("Thread not opened")
        return True

    def thread_read(self, picked, asked, result):
        if getattr(self, "thread_pending", None) != asked:
            return                           # cancelled, or a newer request replaced it: leave that one alone
        self.thread_pending = None           # this request is settled, whatever happens next (Codex, #24780)
        if (self.nav, self.here()) != asked[:2] or (len(asked) > 4 and self._thread_selection() != asked[4]):
            return                           # you moved on (or changed selection) while it was read
        if isinstance(result, Exception):
            error_note = f"Thread #{picked} couldn't be shown · {reason(result)}"
            panel = getattr(self, "panel_state", None)
            if panel is not None and self.notes == getattr(self, "panel_notes", None):
                panel.note = error_note      # keep the open panel and its selection on a failed read (T30020)
                self.sync_panel()
            elif getattr(self, "pick", None) is not None and self.notes:
                from agi.ui import composer
                was_found = self.notes == getattr(self, "found_list_notes", None)
                was_catchup = self.notes == getattr(self, "catchup_notes", None)
                kept = [row for row in self.notes if row[1] != "error"]
                kept.append((error_note, "error", composer.UNTIL_KEY))
                self.notes = kept
                if was_found:
                    self.found_list_notes = self.notes
                if was_catchup:
                    self.catchup_notes = self.notes
            else:
                self.note(error_note, "error")
            return
        root, messages, complete = result
        removed = getattr(self, "thread_removed", {})
        messages[:] = [(removed[m["id"]] or dict(m, text="(removed)", attachments=[])) if m["id"] in removed else m
                       for m in messages]       # removed while it was read: never its old words (Codex, #24819)
        self.thread_removed = {}
        newest = max((message["id"] for message in messages), default=0)
        asked_at = asked[3]
        kept = min(getattr(self, "by_id", {}) or [asked_at + 1])
        if kept > asked_at + 1:
            # more arrived while it was read than this screen keeps (T22885.5; Codex, #24827): the replies that
            # left the window are only in the chat, so read the thread again rather than open it short
            self.thread_pending = asked = (*asked[:3], getattr(self, "last_id", 0), *asked[4:])
            self.read_store(lambda: thread(picked), lambda again: self.thread_read(picked, asked, again))
            return
        for number in sorted(n for n in getattr(self, "by_id", {}) if n > newest):
            self._join_thread(messages, self.by_id[number])   # arrived while it was read (Codex, #24811)
        back = asked[2]
        if not self.jumped_from or self.jumped_from[-1] != back:
            self.jumped_from = (self.jumped_from + [back])[-20:]
        self.view, self.scroll = messages, 0
        self.panel_state = self.panel_back = self.task_detail_notes = self.task_detail_id = None
        self.rail_focus = self.pick = None
        self.row_actions = {}
        self.thread_targets = {key: value for key, value in getattr(self, "thread_targets", {}).items()
                               if key in {id(view) for view, _ in self.jumped_from}}   # only views Tab can reach
        self.thread_targets[id(messages)] = (root, picked, complete, messages)
        self.interacted = False              # opening it isn't reading the chat: the read marker stays
        self.note(self.thread_note())

    def thread_target(self):
        """The message a plain message answers while a thread is shown, or None. Kept per view, so Tab back to an
        earlier thread answers that one again (Codex, #24775)."""
        found = getattr(self, "thread_targets", {}).get(id(self.view)) if self.view is not None else None
        return found[1] if found is not None and found[3] is self.view else None

    def thread_note(self):
        """The hint that stays while a thread is shown: whose it is and what you're answering."""
        found = getattr(self, "thread_targets", {}).get(id(self.view)) if self.view is not None else None
        if found is None or found[3] is not self.view:
            return None
        root, picked, complete, messages = found
        replies = len(messages) - 1
        start = "" if complete else " · its start isn't in the log"
        return (f"Thread #{root} · {replies} repl{'y' if replies == 1 else 'ies'}{start} · what you send answers "
                f"#{picked} · Tab goes back · Esc to where you were")

    def thread_members(self):
        """The ids in the thread being shown, or an empty set when none is."""
        found = getattr(self, "thread_targets", {}).get(id(self.view)) if self.view is not None else None
        return {message["id"] for message in found[3]} if found is not None and found[3] is self.view else set()

    @staticmethod
    def _join_thread(messages, message):
        """Add `message` to the thread list `messages` if it answers one of them; in id order, so a reply to a
        reply joins too."""
        members = {item["id"] for item in messages}
        if message.get("kind") == "msg" and parent(message) in members and message["id"] not in members:
            messages.append(message)

    def thread_arrival(self, message):
        """A new message that answers one in a thread joins it as it arrives: the open one and every one Tab can
        go back to, so a reply saved while you looked elsewhere is there when you return (T22885.2; Codex, #24811).
        The lists are the views themselves, so the target and the hint stay with them."""
        for root, picked, complete, messages in list(getattr(self, "thread_targets", {}).values()):
            self._join_thread(messages, message)

    def thread_shows_outgoing(self, text):
        """Whether your unsaved message belongs in the open thread: only when it answers one of its messages, so
        another thread or the history never shows it (Codex, #24788)."""
        members = self.thread_members()
        return bool(members) and addressing.reply_id(text) in members
