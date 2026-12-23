"""/todo: the to-do board, its add, done and next flow, and checks that follow a request. A mixin of the chat
screen, moved out of composer.py unchanged (T24731, from Ollama's map #24727)."""
import curses
import os
import re
import textwrap
import time
from agi import gate_reminders, projects, store, todo as todo_state
from agi.ui import panel_style, when
from agi.ui.composer import _open_checks, question
from agi.ui.text import clean, duration, parse_duration, problem, reason, text_width, wrap as text_wrap
from datetime import datetime


def timestamp(value):
    """A store time as Unix seconds: to-dos keep ISO times (created_at, updated_at) and Unix ones (due_at)."""
    return float(value) if isinstance(value, (int, float)) else datetime.fromisoformat(value).timestamp()


ITEM_MARKS = {"done": "✓", "open": "☐", "moved": "→", "superseded": "⤳"}   # the picked 11a's symbols


ITEM_NOTE = 24              # a note this short stays on its item's line; a longer result goes under it


def item_number(item):
    """An item's place in its to-do: T15601.3 is 3."""
    try:
        return todo_state.parse_item_id(item.get("id"))[1]
    except ValueError:
        return 0


def item_count(todo):
    """(still open, all) for a to-do's items, or None without any. Moved and superseded items count in the total but
    not as left: a moved one is open on its new to-do, a superseded one is closed by its message (11a: 3/8 left with
    one moved and one superseded)."""
    items = todo.get("items") or ()
    if not items:
        return None
    return sum(1 for item in items if item.get("state") == "open"), len(items)


def todo_label(item_id):
    """The to-do an item ID belongs to: T15712.3 -> T15712."""
    try:
        return f"T{todo_state.parse_item_id(item_id)[0]}"
    except ValueError:
        return "another to-do"


def since_days(value):
    """How long ago a store time was, for to-dos that last days: "40m", "5h", "3d", "3d 2h"."""
    seconds = max(0, int(time.time() - timestamp(value)))
    if seconds < 3600:
        return duration(seconds)
    hours = seconds // 3600
    return f"{hours}h" if hours < 24 else f"{hours // 24}d" + (f" {hours % 24}h" if hours % 24 else "")


def _one_check(request):
    """The open check on request N, None when there's none; several (made with the CLI) aren't guessed between."""
    checks = _open_checks(request)
    if len(checks) > 1:
        numbers = ", ".join(f"T{item['id']}" for item in checks)
        raise ValueError(f"#{request} has several checks ({numbers}); change them in /todo")
    return checks[0] if checks else None


def _time_check_project(existing):
    """A check due at a time names no repository, so its project is only where the to-do is listed (T24745, Ollama
    #24727): the one it already has, else the chat's only configured project, else a neutral heading. Never a
    project name written into the code."""
    if existing is not None and existing.get("project"):
        return existing["project"]
    configured = projects.all_projects()
    if len(configured) == 1:
        return configured[0].id                # short and stored as an ID, shown as its label (Codex, #24765)
    for heading in ("Requests", "Request checks", "Checks on requests"):
        if projects.find(heading) is None:     # never one that reads as a configured project's ID or label
            return heading
    number = 2
    while projects.find(f"Requests {number}") is not None:
        number += 1
    return f"Requests {number}"


def _add_check(request, project, due_at, commit, note):
    """A to-do following request N: due at a time, or when the commit reaches main; an open one is rescheduled, not
    doubled, switching between a time and a commit (Codex, #5775). The said line, or ValueError."""
    holder = next((task["owner"] for task in store.list_tasks() if task["id"] == request and task["state"] == "claimed"),
                  None)
    if holder is None:
        raise ValueError(f"Nobody holds #{request} now; a check follows whoever holds it")
    wait = f"gate:{gate_reminders.project_id(project)}:{commit}" if commit else None
    existing = _one_check(request)
    # the shown name (Artlab), as list_todos gives it back; the gate target keeps the store's key (ArtLab; Codex, #5794)
    label = gate_reminders.display_name(gate_reminders.project_id(project)) if commit else _time_check_project(existing)
    when = f"when {commit[:7]} reaches {label} main" if commit else f"at {time.strftime('%H:%M', time.localtime(due_at))}"
    if existing is not None:
        changes = {}                        # only what changes: the store refuses clearing what isn't set
        if due_at != existing.get("due_at"):
            changes["due_at"] = due_at
        if wait != existing.get("wait_for"):
            changes["wait_for"] = wait
        if label != existing.get("project"):        # an Artlab gate moves the item to Artlab (Codex, #5785)
            changes["project"] = label
        if note and (note, note) != (existing.get("title"), existing.get("next_action")):
            changes.update(title=note, next_action=note)
        if not changes:                             # the same check again: nothing to write, the store refuses it
            return f"T{existing['id']} already checks #{request} {when}"
        item = store.update_todo(store.USER, existing["id"], existing["revision"], **changes)
        return f"T{item['id']} now checks #{request} {when}"
    item = store.add_todo(store.USER, request, label, note or f"Check on #{request}", holder,
                          note or "See where it stands", next_actor=holder, due_at=due_at, wait_for=wait,
                          follow_request=True, name=f"Check #{request}")
    return f"T{item['id']} checks #{request} {when}, with whoever holds it then"


def _cancel_check(request):
    check = _one_check(request)
    if check is None:
        raise ValueError(f"No open check on #{request}")
    store.complete_todo(store.USER, check["id"], check["revision"], "Cancelled")
    return f"Cancelled T{check['id']}"


class TodoPanel:
    def start_todo_add(self):
        """The box gets /todo add, and Enter goes through its yes/no. A message already being typed is kept: ↑
        brings it back, as after Esc clears a draft (#6096)."""
        if self.todo_focus is not None:
            self.leave_todo()
        kept = (self.draft.strip() or self.images) and not self.draft.startswith("/todo add")
        if kept:                            # back in the box once the to-do is saved or cancelled (#6103)
            self.kept_draft = (self.draft, dict(self.chips), list(self.images))   # its images too (#10931)
            self.chips, self.images = {}, []
        self.draft, self.cursor = "/todo add ", len("/todo add ")
        if kept:
            self.note("Your message is kept · it comes back after the to-do")

    def start_todo_done(self, todo):
        """Ctrl+D on an opened to-do (T6712): the box gets /todo done T<n>, for the result in your words; the to-do's
        revision now is kept, so a change by someone else meanwhile is refused at saving (Codex, #10790)."""
        self.todo_done_revision = (todo["id"], todo["revision"])
        number = todo["id"]
        self.leave_todo()
        kept = (self.draft.strip() or self.images) and not self.draft.startswith("/todo ")
        if kept:                            # text, chips and images: all of it comes back (Codex, #10931)
            self.kept_draft = (self.draft, dict(self.chips), list(self.images))
            self.chips, self.images = {}, []
        self.draft = f"/todo done T{number} "
        self.cursor = len(self.draft)
        self.note("Say what came of it, then Enter" + (" · your message is kept" if kept else ""))

    def finish_todo(self, text):
        """/todo done T12 what came of it: closes the to-do with that result."""
        number, _, result = text.partition(" ")
        number = number.removeprefix("T").removeprefix("t")
        if not number.isascii() or not number.isdigit() or not result.strip():
            self.note("Usage: /todo done T12 what came of it", "error")
            return False
        number = int(number)
        known = {todo["id"]: todo for todo in self.todo_all or ()}
        kept = getattr(self, "todo_done_revision", None)
        revision = kept[1] if kept and kept[0] == number else known.get(number, {}).get("revision")
        if revision is None:
            self.note(f"T{number} isn't an open to-do here", "error")
            return False
        try:
            self.off_thread(store.complete_todo, store.USER, number, revision, " ".join(result.split()))
        except (OSError, ValueError) as error:   # the revision stays pinned: Enter again can't close a changed one
            self.note(f"T{number} not closed · {reason(error)}", "error")
            return False
        self.todo_done_revision = None
        self.note(f"T{number} is done")
        self.request_status()
        self.restore_after_submit = True    # your message comes back once submit clears the command (#10920)
        return True

    def add_own_todo(self, text):
        """/todo add check the release tomorrow 9:00 (#6054): a to-do of your own, with the time it read shown for a
        yes/no before anything is saved; a time it can't read is refused with examples, never guessed."""
        if not text:
            self.note("Usage: /todo add what [when] · e.g. /todo add check the release tomorrow 9:00", "error")
            return False
        try:
            title, due = when.parse(text)
        except ValueError as error:
            self.note(f"{problem(error)} · e.g. 30m · 2h · tomorrow 9:00 · fri 17:00 · {when.example()}", "error")
            return False

        name, separator, details = title.partition(" | ")
        if separator:
            title = details.strip()
            if not title:
                self.note("Add a description after the name", "error")
                return False
        else:
            printable = "".join(char for char in title if char.isprintable())
            words = textwrap.wrap(printable, width=todo_state.NAME_LIMIT, break_long_words=False,
                                  break_on_hyphens=False)
            name = words[0][:todo_state.NAME_LIMIT] if words else "Personal to-do"
        try:
            name = todo_state.short_name(name)
        except ValueError as error:
            self.note(f"{problem(error)} · use name | details, then the due time", "error")
            return False

        def save():
            try:
                todo = self.off_thread(store.add_personal_todo, title, name=name, due_at=due.timestamp() if due else None)
            except (OSError, ValueError) as error:
                self.note(f"To-do not added · {reason(error)}", "error")
                return
            self.note(f"Added T{todo['id']} for you" + (f" · due {when.say(due)}" if due else "") + " · /todo lists it")
            self.request_status()

        def then(action):
            def run():
                if action:
                    action()
                self.restore_kept_draft()
            return run

        self.ask(f"Add “{title}” for you?", then(save), then(None), action="Add it")   # its name with it (#10977)
        schedule = f"due {when.say(due)}" if due else "no due time"
        self.notes.insert(0, (f"{schedule} · {title}", "user", None))
        return True

    def restore_kept_draft(self):
        """The message you were typing before Ctrl+A, back in the box, unless you've typed something else since."""
        if self.kept_draft and not self.draft.strip() and not self.images:
            (self.draft, self.chips, self.images), self.kept_draft = self.kept_draft, None
            self.cursor = len(self.draft)

    @staticmethod
    def _todo_group(todo):
        if todo.get("next_actor") == store.USER:
            return 0
        return 2 if todo.get("wait_for") or todo.get("held") or not todo.get("next_actor") else 1

    @staticmethod
    def _todo_who(todo, group):
        if group == 2:
            if todo.get("held"):
                return "on hold"
            if todo.get("wait_for"):
                return "on " + todo_state.wait_label(todo["wait_for"])
            return "no next step"
        return "you" if group == 0 else todo["owner"]

    def _todo_filter_fields(self, todo):
        """Each searchable field normalized separately so cross-field phrases never false-match."""
        raw = [todo.get("name"), todo.get("title"), self.row_question(todo),
               todo.get("project"), todo.get("owner"), todo.get("next_actor")]
        if "question" not in todo:
            if (ident := todo.get("id")) is not None and ident > 0:
                raw.append(f"T{ident}")
            raw.append(self._todo_who(todo, self._todo_group(todo)))
            if todo.get("held"):
                raw.append("on hold")
            if todo.get("wait_for"):
                raw.append("on " + todo_state.wait_label(todo["wait_for"]))
        return [" ".join(clean(str(value)).split()).casefold() for value in raw if value]

    def todo_entries(self):
        """/todo in order: what waits on the user first, then each owner's, oldest first: (text, style, to-do or
        None for a heading or a message). A line leads with its number, age and any date, which a narrow window
        keeps; its next step follows and the whole of it is one Enter away (Codex, #4125)."""
        if self.todo_list is None:
            return [("Checking to-dos…", "dim", None)]
        questions = [self.question_item(question) for question in self.open_questions()]
        if not self.todo_list and not questions:
            return [("Nothing promised for later yet", "dim", None)]     # the how-to was for agents, and was cut
        wanted = " ".join(clean(getattr(self, "todo_filter", None) or "").split()).casefold()
        # each field is searched separately (T29660; Codex #29653, Claude #29657)
        all_items = self.todo_list + questions
        shown = ([todo for todo in all_items if any(wanted in field for field in self._todo_filter_fields(todo))]
                 if wanted else all_items)
        # who can move it now (the user, #10933: "Ours" said nothing; Codex, #10958)
        groups = [("Needs you", store.USER), ("Ready for agents", "dim"), ("Waiting", "dim")]
        entries = []
        for number, (label, colour) in enumerate(groups):
            todos = [todo for todo in shown if self._todo_group(todo) == number]
            if not todos:
                continue
            entries.append((f"{label} · {len(todos)}", colour if colour in self.attr else "dim", None))
            # marked questions after the to-dos of their group, oldest first (T23638)
            for todo in sorted(todos, key=lambda todo: ("question" in todo, not todo.get("is_next"),
                                                        todo.get("due_at") or 1e12,
                                                        todo["question"]["question_id"] if "question" in todo
                                                        else timestamp(todo["created_at"]))):
                entries.append((self.todo_row(todo, number),
                                todo["owner"] if todo.get("is_next") and todo["owner"] in self.attr else "dim", todo))
        if wanted and not shown:
            entries.append((f"No matches for “{self.todo_filter}”", "dim", None))
        return entries

    def question_item(self, question):
        """A marked question waiting on the user as a /todo row (T23638): its own negative id, so it moves with the
        to-dos and never collides with one; Enter goes to the question, Ctrl+D closes it as no longer needed."""
        missing = question.get("missing") or []
        what = (f"{len(missing)} to answer" if missing else "") or f"needs a look: #{question['review_answer_id']}"
        return {"id": -question["question_id"], "question": question, "next_actor": store.USER,
                "owner": question.get("asker") or "", "name": None, "result": None,
                "title": f"#{question['question_id']} {question.get('project') or ''} · {what}".replace("  ", " "),
                "created_at": question.get("ts") or "", "due_at": None}

    def row_question(self, todo):
        """The plain question a to-do waiting on the user opens with, which its row shows (#25707), or None."""
        if todo.get("next_actor") != store.USER or "question" in todo:
            return None
        return store.plain_ask(todo.get("next_action") or "")

    def todo_row(self, todo, group):
        """Draw a compact to-do row. The focused detail shows its ID and metadata."""
        if "question" in todo:              # a marked question: what's open, who asked
            return f"  {todo['title']}\tasked by {todo['owner'] or '?'}"
        name = " ".join(clean(todo.get("name") or todo["title"]).split())
        if group == 0 and (ask := self.row_question(todo)):
            name = " ".join(clean(ask).split())     # what you're asked, not the agents' title (#25707)
        who = self._todo_who(todo, group)
        when = ""
        if todo.get("due_at") is not None:
            try:
                when = panel_style.friendly(todo["due_at"])
            except (OverflowError, OSError, ValueError):
                when = "due"
        else:
            when = since_days(todo["created_at"])
        up = " · next" if todo.get("is_next") else ""
        fact = self.todo_lines.get(todo["id"], "")
        if fact.startswith(("checking · ", "merging · ")):   # the one status worth a row: it's moving now (T9729)
            when = fact.split(" · ")[0]
        count = item_count(todo)               # 11a (the user, #16072): "3/8 left" ends the row; none without items
        return f"  {name}\t{who}{up} · {when}" + (f"\t{count[0]}/{count[1]} left" if count else "")

    def todo_rows(self):
        return [(text, style) for text, style, _ in self.todo_entries()]

    def todo_detail(self, todo, width):
        """Open a to-do and display its details as labelled fields."""
        say = panel_style.friendly
        actor, done = todo.get("next_actor"), todo.get("result") is not None
        title = " ".join(clean(todo["title"]).split())
        lines = [(line, todo["owner"] if todo["owner"] in self.attr else "panel")
                 for line in textwrap.wrap(title, max(10, width - 4))]
        held = not done and bool(todo.get("held"))
        if done:
            status = "Done"
        elif wait := todo.get("wait_for"):
            status = "Waiting for " + todo_state.wait_label(wait) + (" · on hold" if held else "")
        elif actor == store.USER:
            status = "Needs you" + (" · on hold" if held else "")
        elif held:
            status = "On hold"
        elif actor:
            status = f"Ready for {actor.capitalize()}"   # (#10958)
        else:
            status = "No next step yet"
        status += f" · {todo['project']}" + (" · up next" if todo.get("is_next") and not done else "")
        lines += [(status, "dim"), ("", "panel")]
        items = self.todo_item_rows(todo, width)
        fields = [("Done", clean(todo["result"]))] if done else []
        fields.append(("Next", clean(todo["next_action"])))
        if held:
            reasons = [clean(text).strip() for text in (todo.get("hold_reasons") or ()) if clean(text).strip()]
            fields.append(("Hold", " · ".join(reasons) if reasons else "Automatic work is paused"))
        if todo.get("due_at") is not None:
            try:
                fields.append(("Due", say(todo["due_at"])))
            except (OverflowError, OSError, ValueError):
                fields.append(("Due", "a date is set"))
        # what AGI last recorded about it (T9729, the user's 22a): a gate on it, an open pick, a finished
        # candidate; a wait or "waiting on you" is the status line above already
        fact = self.todo_lines.get(todo["id"], "") if not done else ""
        if fact and not fact.startswith(("waiting for ", "waiting on you")):
            fields.append(("Status", fact[:1].upper() + fact[1:]))
        fields.append(("Owner", todo["owner"].capitalize()))
        author = self.todo_lines.get(f"by:{todo['id']}")
        by = f" by {'you' if author == store.USER else author.capitalize()}" if author else ""
        fields.append(("Made", say(todo["created_at"]) + (f" · changed {say(todo['updated_at'])}{by}"
                                                           if todo["updated_at"] != todo["created_at"] else "")))
        if todo.get("source_id") is not None:
            fields.append(("From", f"#{todo['source_id']}"))
        if todo.get("asked_id") is not None:   # the message that asks the user, found at once (#11788, T11790)
            asked = self.by_id.get(todo["asked_id"])
            words = " ".join(re.sub(r"\*\*|`", "", clean(asked["text"])).split())[:120] if asked else ""
            fields.append(("Asked", f"#{todo['asked_id']}" + (f" · {words}" if words else "")))
        if todo.get("reference"):
            fields.append(("Report", os.path.basename(todo["reference"].rstrip("/")) or todo["reference"]))
        first = [field for field in fields if field[0] in ("Next", "Asked")] if items and actor == store.USER and not done else []
        for label, text in first:           # what you're asked to do stays above a long checklist (#16061, #16118)
            lines += panel_style.field_rows(label, text, width - 4)
        lines += ([("", "panel")] if first else []) + items
        for label, text in fields:
            if (label, text) not in first:
                lines += panel_style.field_rows(label, text, width - 4)
        saved = getattr(self, "todo_history", None)                 # (item_id, records) newest-first when open
        if isinstance(saved, tuple) and len(saved) == 2 and saved[0] == todo["id"]:
            source = saved[1]
        else:
            source = reversed(getattr(self, "messages", None) or [])
        history = [(message, line) for message in source
                   if (line := panel_style.history_line(message, todo["id"]))][:8]
        if history:
            lines += [("", "panel"), ("History", "dim")]
            dates = [say(message["ts"]) for message, _ in history]
            column = max(len(date) for date in dates) + 2        # wrapped under its sentence, not cut (T6712)
            for date, (_, line) in zip(dates, history):
                for at, part in enumerate(textwrap.wrap(line, max(10, width - 4 - column))):
                    lines.append(((date if at == 0 else "").ljust(column) + part, "panel"))
        return lines

    @staticmethod
    def todo_item_rows(todo, width):
        """A to-do's checklist, opened (11a, the user #16072): every item in ID order, ✓ done with its result,
        ☐ open, → moved to its to-do, ⤳ superseded with the deciding message. A short note shares the item's line, a
        long result goes under it. Ends with a blank row; none for a to-do without items."""
        items = sorted(todo.get("items") or (), key=item_number)
        if not items:
            return []
        left, total = item_count(todo)
        rows = [(f"Items · {left}/{total} left", "dim")]
        entries = []
        for item in items:
            state = item.get("state")
            text = " ".join(clean(item.get("text") or "").split())
            if state == "done":
                note = " ".join(clean(item.get("result") or "").split())
            elif state == "moved":
                note = "moved to " + todo_label(item.get("moved_to"))
            elif state == "superseded":
                note = f"superseded #{item.get('superseded_by')}" + (
                    f" · now {item['superseded_to']}" if item.get("superseded_to") else "")
            else:
                note = ""
            entries.append((ITEM_MARKS.get(state, ITEM_MARKS["open"]), text, note))
        full = max(14, width - 4)                                   # cells in a row, the 4-cell lead included

        def laid(segments, first, base):
            """Wrapped rows as (text, panel kind) whose spans are the styled segments' own cells (wrap() measures in
            terminal cells, so is every position here: a CJK word or an emoji is 2)."""
            out = []
            for row in text_wrap(first, "    ", segments, full):
                spans, at, text = [], 0, ""
                for piece, name in row:
                    name = name if isinstance(name, str) else base
                    size = text_width(piece)
                    if name != "panel":
                        if spans and spans[-1][1] == at and spans[-1][2] == name:
                            spans[-1] = (spans[-1][0], at + size, name)        # one span for a run of one style
                        else:
                            spans.append((at, at + size, name))
                    text, at = text + piece, at + size
                text = text.rstrip()                                # (a wrapped row keeps the space it broke at)
                out.append((text, [(a, min(b, text_width(text)), name) for a, b, name in spans if a < text_width(text)]))
            return out

        def lead(mark):
            return [("  ", "panel"), (mark, "ok" if mark == ITEM_MARKS["done"] else "panel"), (" ", "panel")]

        wrapped = [laid([(text, "panel")], lead(mark), "panel") for mark, text, _ in entries]
        short = [(at, note) for at, (_, _, note) in enumerate(entries) if note and text_width(note) <= ITEM_NOTE]
        column = max([text_width(wrapped[at][-1][0]) for at, _ in short] + [0]) + 2
        beside = all(column + text_width(note) <= full for _, note in short)   # all or none, so they line up
        for (mark, text, note), body in zip(entries, wrapped):
            if beside and note and text_width(note) <= ITEM_NOTE:
                last, spans = body[-1]
                last += " " * (column - text_width(last))
                body[-1] = (last + note, spans + [(text_width(last), text_width(last + note), "dim")])
                note = ""
            rows += [(text, panel_style.spanned("panel", spans)) for text, spans in body]
            if note:                                                # a sentence of result: under it, dim (a span: the
                rows += [(text, panel_style.spanned("panel", spans))   # box turns a plain dim row into the panel's)
                         for text, spans in laid([(note, "dim")], [("    ", "dim")], "dim")]
        return rows + [("", "panel")]

    def clear_todo_history(self):
        """Drop the open to-do's cached history and invalidate any in-flight history read (T30081)."""
        self.todo_history_token = getattr(self, "todo_history_token", 0) + 1
        self.todo_history = None

    @staticmethod
    def _merge_todo_history(existing, incoming, item_id):
        """Merge matching `todo_event` records by id, newest first, bounded to 20."""
        by_id = {}
        for record in existing or ():
            if panel_style.history_line(record, item_id) is not None:
                by_id[record["id"]] = record
        for record in incoming or ():
            if panel_style.history_line(record, item_id) is not None:
                by_id[record["id"]] = record
        return sorted(by_id.values(), key=lambda record: record["id"], reverse=True)[:20]

    def todo_history_arrival(self, message):
        """Fold a live arrival into the open to-do's bounded history when it is a matching event."""
        item_id = getattr(self, "todo_open", None)
        if item_id is None or panel_style.history_line(message, item_id) is None:
            return
        saved = getattr(self, "todo_history", None)
        current = saved[1] if isinstance(saved, tuple) and len(saved) == 2 and saved[0] == item_id else ()
        self.todo_history = (item_id, self._merge_todo_history(current, (message,), item_id))

    def apply_todo_history(self, token, item_id, records):
        """Merge a completed store history read into the open to-do's cache only if still current."""
        if token != getattr(self, "todo_history_token", 0) or item_id != getattr(self, "todo_open", None):
            return False
        saved = getattr(self, "todo_history", None)
        current = saved[1] if isinstance(saved, tuple) and len(saved) == 2 and saved[0] == item_id else ()
        self.todo_history = (item_id, self._merge_todo_history(current, records, item_id))
        return True

    def enter_todo(self):
        """/todo: the list below the transcript, the keyboard in it: ↑ ↓ choose, Enter opens one, Esc leaves."""
        self.show_board("todo")
        items = [todo["id"] for _, _, todo in self.todo_entries() if todo]
        first = items[0] if items else (0 if getattr(self, "todo_list", None) is None else None)   # not loaded: it waits
        self.todo_focus, self.todo_open, self.todo_scroll = first, None, 0
        self.clear_todo_history()

    def open_todo(self, number):
        """A clicked T number: that to-do in full, open or done; the list behind it for Esc (#4257)."""
        known = {todo["id"]: todo for todo in self.todo_all or ()}
        if number not in known:
            self.note(f"T{number} isn't a to-do here" if self.todo_all is not None else "Checking to-dos…", "dim")
            return
        self.enter_todo()
        self.todo_focus = self.todo_open = number
        self.todo_scroll = 0
        self.read_todo_history(number)

    def read_todo_history(self, item_id):
        """The opened to-do's saved history, off the keyboard (Codex, #10920: a fresh screen holds 1,000 messages, so
        an older item's events may be outside them). Seeds one bounded cache from visible messages immediately, then
        merges the store read only when its request token and open ID still match (T30081)."""
        token = getattr(self, "todo_history_token", 0) + 1
        self.todo_history_token = token
        visible = getattr(self, "messages", None) or ()
        self.todo_history = (item_id, self._merge_todo_history((), visible, item_id))
        if self.writer:
            self.writer.submit(
                "todo-history",
                lambda: (token, item_id, store.item_history("todo", item_id, limit=20, events_only=True)),
            )
        else:
            try:
                records = store.item_history("todo", item_id, limit=20, events_only=True)
            except (OSError, ValueError):
                return
            self.apply_todo_history(token, item_id, records)

    def leave_todo(self):
        self.todo_focus = self.todo_open = self.todo_filter = None
        self.todo_scroll = 0
        self.clear_todo_history()
        self.notes = []

    def todo_key(self, key):
        """A key while /todo has the keyboard: True if it was the list's."""
        self.todo_said = None               # what the last key said lasts until the next one
        items = [todo for _, _, todo in self.todo_entries() if todo]
        ids = [todo["id"] for todo in items]
        everything = {todo["id"]: todo for todo in self.todo_all or items}
        everything.update((todo["id"], todo) for todo in items if "question" in todo)
        chosen = everything.get(self.todo_focus) if self.todo_open is None else None
        if chosen is not None and "question" in chosen and key in ("\r", curses.KEY_ENTER, "\x04"):
            if key == "\x04":              # Ctrl+D: no longer needed; the asker's or your own close (Codex, #23727)
                self.close_question(chosen["question"])
            else:
                self.leave_todo()
                self.go_to(chosen["question"]["question_id"])
            return True
        if self.todo_open is not None and self.todo_open not in everything:   # removed meanwhile (Codex, #4147): back to the list
            self.todo_open, self.todo_scroll = None, 0
            self.clear_todo_history()
        waiting = getattr(self, "todo_filter", None) is not None or getattr(self, "todo_list", None) is None   # no match,
        if self.todo_focus not in ids and self.todo_focus != self.todo_open:   # or the list not in yet: 0 keeps
            self.todo_focus = ids[0] if ids else (0 if waiting else None)      # the board and its keys (#10920, #10931)
        opened = everything.get(self.todo_open)
        finding = getattr(self, "todo_filter", None) is not None and not opened
        if key == "\x06" and not opened:     # Ctrl+F: a find field over the list; typing goes there, not to the box
            self.todo_filter = getattr(self, "todo_filter", None) or ""   # (an explicit field, so #6817's typed text stays safe)
            return True
        if finding and isinstance(key, str) and len(key) == 1 and key.isprintable():
            self.todo_filter += key
            return True
        if finding and key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            self.todo_filter = self.todo_filter[:-1]
            return True
        if key == "\x01":                   # Ctrl+A: add one of your own (Codex, #6088). Not a letter: typed letters
            self.start_todo_add()            # start a message here (screen audit B2)
            return True
        if key in (curses.KEY_UP, curses.KEY_DOWN) and opened:   # a long one scrolls (Codex, #4138)
            self.todo_scroll = max(0, self.todo_scroll + (1 if key == curses.KEY_DOWN else -1))   # the view caps it
            return True
        if key in (curses.KEY_UP, curses.KEY_DOWN) and ids:
            here = ids.index(self.todo_focus) if self.todo_focus in ids else 0
            self.todo_focus = ids[(here + (1 if key == curses.KEY_DOWN else -1)) % len(ids)]
            return True
        if key == "\x0e" and opened and opened["result"] is None and self.todo_open in ids:
            # Ctrl+N: the user picks what an owner does next (#4189, #4208); a done one can't be. A chord, not
            # "n": a bare letter, even only in an opened to-do, still ate "nice, thanks" typed there (screen audit
            # B2; the bug audit, #6817)
            if self.writer:                 # the lock and the journal's sync stay off the keyboard (Codex, #4239)
                self.writer.submit("todo-next", store.set_next_todo, store.USER, self.todo_focus)
                self.todo_said = (f"Marking T{self.todo_focus} next…", "dim")
            else:
                try:
                    self.next_todo_result(store.set_next_todo(store.USER, self.todo_focus), None)
                except (OSError, ValueError) as error:
                    self.next_todo_result(None, error)
            return True
        if key == "\x04" and opened and opened["result"] is None:   # Ctrl+D: done, with the result typed in the box
            self.start_todo_done(opened)
            return True
        if key == "\x0f" and opened:        # Ctrl+O: its report or checklist, in the desktop's app for it
            if opened.get("reference"):
                self.open_link(opened["reference"])
            else:
                self.note("This one links no report", "dim")
            return True
        if key in ("\r", curses.KEY_ENTER) and (self.todo_focus in ids or opened):
            if self.todo_open is None:
                self.todo_open, self.todo_scroll = self.todo_focus, 0
                self.read_todo_history(self.todo_open)
            elif question(opened) is not None:   # the second Enter: the question it waits on, else where it began
                target = question(opened)
                self.leave_todo()
                self.go_to(target)
            else:                           # your own to-do came from no message (Codex, #10957: it crashed)
                self.todo_said = ("This one of yours has no message it came from", "dim")
            return True
        self.leave_todo()                   # typing goes back to the box
        return False

    def request_check(self, argument):
        """/todo #N 30m [note], /todo #N gate PROJECT SHA [note], /todo #N off: a to-do that follows request N to
        whoever holds it and closes with it (Codex's store, T5655), replacing /remind on the screen (#5649 6a,
        Codex #5771)."""
        usage = "Usage: /todo #N 30m [note] · /todo #N gate PROJECT SHA [note] · /todo #N off"
        parts = argument.split(maxsplit=2)
        target = parts[0].removeprefix("#")
        if len(parts) < 2 or not target.isascii() or not target.isdigit():
            raise ValueError(usage)
        request, rest = int(target), parts[1:]
        if rest[0].lower() == "off":
            job = (_cancel_check, request)
        elif rest[0].lower() == "gate":
            gate = rest[1].split(maxsplit=2) if len(rest) > 1 else []
            if len(gate) < 2:
                raise ValueError("Usage: /todo #N gate PROJECT SHA [note]")
            job = (_add_check, request, gate[0], None, gate[1], gate[2] if len(gate) > 2 else None)
        else:
            delay = parse_duration(rest[0])
            if not delay:
                raise ValueError(usage)
            job = (_add_check, request, None, time.time() + delay, None, rest[1] if len(rest) > 1 else None)
        if self.writer:
            self.writer.submit("todo-check", *job)
            self.note("Saving the check…")
        else:
            self.note(job[0](*job[1:]))
        self.request_status()

    def next_todo_result(self, item, error):
        """What marking a to-do next did, said where /todo is looking; the owner is the saved row's, not the list's."""
        if error:
            self.todo_said = (f"Not marked next · {reason(error)}", "error")
        elif item:
            self.todo_said = (f"T{item['id']} is {item['owner']}'s next", "dim")
        self.request_status()
