"""/tasks and the side panel's requests: opening a task, its rows, and releasing a claim. A mixin of the chat
screen, moved out of composer.py unchanged (T24731, from Ollama's map #24727)."""
import curses
import time
from agi import store
from agi.ui import panel_state, panel_style, when
from agi.ui.composer import UNTIL_KEY
from agi.ui.text import clean, duration, fit, held_over_a_day, helpers_tag, problem, reason, waiting_for
from datetime import datetime


class TasksPanel:
    def enter_rail(self):
        """/tasks beside the rail: the keyboard moves into its tasks, newest first (the user's rail, #3302)."""
        self.show_board()                   # the whole list below as before, with what the rail cuts (reminders, results)
        tasks = self.rail_tasks()
        if tasks:
            self.rail_focus = tasks[0][0]["id"]
            self.notes = self.notes + [("↑ ↓ choose a task in the rail · Enter opens it · Esc back to typing", "dim",
                                        UNTIL_KEY)]

    def leave_rail(self):
        self.rail_focus = None
        self.notes = []

    def unclaim(self, argument):
        number = argument.lstrip("#")
        if not number.isdigit():
            self.note("Usage: /unclaim #N · takes an agent's claim off request N", "error")
            return False
        try:
            claim = self.off_thread(store.task_claim, int(number))
        except ValueError as error:
            self.note(problem(error), "error")
            return False
        if not claim:
            self.note(f"Nobody holds #{number}", "error")
            return False
        doing = f" (doing: {claim['doing']})" if claim.get("doing") else ""
        self.ask(f"Take #{number} from {claim['owner']}{doing}? It goes back to open",
                 lambda: self.release_claim(int(number), claim), action=f"Take #{number}", danger=True,
                 still=lambda: self.off_thread(store.task_claim, int(number)) == claim)
        return True

    def release_claim(self, number, claim):
        try:
            self.off_thread(store.release_task_claim, number, claim["claim_id"])
        except (ValueError, OSError, store.ClaimConflict) as error:
            self.note(f"#{number} not released · {reason(error)}", "error")
            return
        self.note(f"#{number} released from {claim['owner']}")
        self.request_status()

    def _jump_from_task(self, task_id):
        """Close the opened task detail and rail focus before jumping so the jump note survives."""
        self.panel_state = None
        self.panel_back = None
        self.task_detail_notes = None
        self.leave_rail()
        self.go_to(task_id)

    def open_task(self, task_id):
        """One task in a box (task_detail), from /tasks' Enter."""
        task = next((task for task in self.task_list or () if task["id"] == task_id), None)
        if task is None:
            self.note(f"#{task_id} isn't a task here any more", "dim")
            return
        back = self.panel_state if getattr(self, "panel_state", None) and self.panel_state.kind == "tasks" else None
        self.pick, self.row_actions = None, {}
        detail = self.task_detail(task, self.chat_width() - 2)   # its title row, then rows to read and scroll
        rows = [panel_state.Row(text, style) for text, style in detail[1:-1]]
        panel = self.panel_state = panel_state.Panel("task", detail[0][0].strip("─ ").strip(), rows)
        panel.actions = [
            panel_state.Action("Esc back" if back is not None else "Esc closes", (), None, 0),
            panel_state.Action(lambda: "" if self.draft else f"Enter jumps to #{task_id}",
                               ("\r", curses.KEY_ENTER),
                               lambda _item, target=task_id: self._jump_from_task(target), 1),
            panel_state.Action("↑↓ scroll", (), None, 2),
        ]
        self.sync_panel()
        self.task_detail_id = task_id
        self.task_detail_notes, self.panel_back = self.notes, back   # Esc goes back to that list, same row (#11007)

    def task_detail(self, task, width):
        """Show the request and its current status in a detail panel."""
        name = " ".join(clean(task.get("name") or "").split())
        since = self._since(task["event_ts"])
        if task["state"] == "claimed":
            status = f"{task['owner'].capitalize()}{helpers_tag(task)} is on it · {since}"
        elif task["state"] == "done":
            status = f"Done by {task['owner'].capitalize()} · {since} ago"
        else:
            status = (waiting_for(task).capitalize() if task.get("handoff_to") or task.get("deferred_todos")
                      else "Released") + f" · {since} ago"
        lines = [(f"── {name + ' · ' if name else ''}#{task['id']} ", "rule"), (status, "dim"), ("", "panel")]
        fields = [("Asked", clean(task["text"]))]
        if task.get("doing") and task["state"] == "claimed":
            fields.append(("Doing", clean(task["doing"])))
        if task.get("until_done") and task["state"] == "claimed":
            fields.append(("Until", f"all {clean(task['until_done'])} to-dos are done"))
        for agent, numbers in sorted(task.get("helper_todos", {}).items()):
            fields.append(("Linked", f"{agent} · " + ", ".join(f"T{number}" for number in numbers)))
        if task.get("note"):
            fields.append(("Note", clean(task["note"])))
        if task.get("result"):
            fields.append(("Result", clean(task["result"])))
        for label, text in fields:
            lines += panel_style.field_rows(label, text, width - 4)
        return lines + [(f"Its request is #{task['id']} · Esc closes", "dim")]   # a click on #N goes there

    def task_rows(self, ended_shown=3):
        """/tasks: active work and annotated handoffs, then the latest few that ended."""
        if self.task_list is None:
            return [("Checking tasks…", "dim")]
        held, handoffs, ended = [], [], []
        for task in self.task_list:         # newest change first
            about = " ".join(clean(task.get("name") or "").split()) or fit(" ".join(clean(task["text"]).split()), 48)
            since = self._since(task["event_ts"])
            due = task.get("reminder_due")
            gate = task.get("reminder_gate")
            if gate is not None:
                about = f"Waiting for {gate['project']} {gate['commit'][:7]} · {about}"
            elif due is not None:
                try:
                    when = datetime.fromtimestamp(due).astimezone()
                    label = when.strftime("%H:%M" if when.date() == datetime.now().date() else "%d %b %H:%M")
                    about = f"Reminder at {label} · {about}"
                except (OverflowError, OSError, ValueError):
                    about = f"Reminder set · {about}"
            if task["state"] == "claimed":
                doing = fit(" ".join(clean(task.get("doing") or "").split()), 48)
                stale = " · over a day" if held_over_a_day(task) else ""
                project = " ".join(clean(task.get("until_done") or "").split())     # one line (Codex, #10377)
                until = f"until all {project} to-dos are done" if project else ""
                held.append((task["id"], " · ".join(part for part in (f"#{task['id']} {task['owner']}{helpers_tag(task)} on it {since}{stale}",
                                                         until, f"▸ {doing}" if doing else "", about) if part)))
            elif task["state"] == "released" and (task.get("note") or task.get("handoff_to") or gate is not None
                                                  or due is not None):
                named = task.get("handoff_to") or task.get("deferred_todos")
                note = " ".join(clean(task.get("note") or "").split())
                generated = "Waiting for " + ", ".join(f"T{number}" for number in task.get("deferred_todos") or ())
                if note == generated:           # the store's own note: the label already says it (#4406, #4415)
                    note = ""
                label = waiting_for(task) if named else "handoff"
                note = fit(note or ("" if named else "Waiting for an owner"), 60)
                handoffs.append((task["id"], " · ".join(part for part in (f"#{task['id']} {label}", note, about) if part)))
            elif len(ended) < ended_shown:
                who = f"{task['owner']} done ✓" if task["state"] == "done" else "released"
                result = f" · {fit(task['result'], 40)}" if task.get("result") else ""
                ended.append((task["id"], f"#{task['id']} {who} {since} ago{result} · {about}"))
        rows, self.task_row_ids = [], []    # grouped like /todo, a heading with its count (T6712, #10785); each row's
                                            # task ID kept beside it, never read back from its text (Codex, #10979)
        for label, group in (("Working", held[::-1]), ("Waiting", handoffs[::-1]), ("Done lately", ended)):
            if group:
                rows += [(f"{label} · {len(group)}" if label != "Done lately" else label, "heading")]
                rows += [("  " + text, "dim") for _, text in group]
                self.task_row_ids += [None] + [number for number, _ in group]
        return rows or [("No requests taken yet", "dim")]

    @staticmethod
    def _since(ts):
        try:
            return duration(max(0, time.time() - datetime.fromisoformat(ts).timestamp()))
        except ValueError:
            return "a while"
