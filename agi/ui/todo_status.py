""
import re
import time
from datetime import datetime

T_NUMBER = re.compile(r"(?<![\w/#=.-])T(\d{3,6})\b")
STAGES = {"waiting": "starting", "rebasing": "preparing", "mini_requested": "Mini requested",
          "checking_local": "local checks", "merging": "merging"}


def clock(when):
    try:
        stamp = datetime.fromtimestamp(when).astimezone()
    except (OverflowError, OSError, ValueError):
        return "at an unreadable time"
    return stamp.strftime("%H:%M" if stamp.date() == datetime.now().astimezone().date() else "%d %b %H:%M")


def gates_by_todo(records, subject):
    ""
    found = {}
    rank = lambda record: (bool(record.get("live")), record.get("updated_at") or 0)
    for record in records:
        sha = record.get("candidate")
        words = subject(sha) if sha else None
        for number in {int(found_id) for found_id in T_NUMBER.findall(words or "")}:
            if number not in found or rank(record) > rank(found[number]):
                found[number] = record
    return found


def open_choices(decisions, question_text):
    ""
    found = {}
    for row in decisions:
        if row.get("review_answer_id"):
            continue
        left = [code for code in row["choices"] if code[:-1] not in (row.get("selections") or {})]
        if not left:
            continue
        for number in {int(found_id) for found_id in T_NUMBER.findall(question_text(row["question_id"]) or "")}:
            found.setdefault(number, []).extend(left)
    return found


def line(todo, *, gate=None, choices=None, wait_label=None, now=None):
    ""
    now = time.time() if now is None else now
    if gate and gate.get("live") and gate.get("state") in STAGES:
        minutes = max(0, int((now - (gate.get("started_at") or now)) // 60))
        return f"gate running · {STAGES[gate['state']]} · {minutes} min"
    if todo.get("wait_for") and wait_label:
        return f"waiting for {wait_label}"
    if todo.get("next_actor") == "user":
        return f"needs your pick: {'/'.join(choices)}" if choices else "waiting on you"
    if gate and gate.get("state") in ("integrated", "failed") and gate.get("updated_at"):
        verdict = "passed" if gate["state"] == "integrated" else "failed"
        return f"candidate {verdict} {clock(gate['updated_at'])}"
    return ""


class Collector:
    ""

    def __init__(self, main):
        self.main = main
        self.subjects, self.messages, self.retry_after = {}, {}, {}

    def subject(self, project, sha):
        key = (project, sha)
        if key not in self.subjects:
            import subprocess
            repo = self.main if project == "AGI" else self.main.parents[1] / "Editor" / "repo"
            import time
            if time.monotonic() < self.retry_after.get(project, 0):
                return None
            try:
                found = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%s", sha], capture_output=True,
                                       timeout=5)
                subject = found.stdout.decode("utf-8", "replace").strip() if found.returncode == 0 else None
                self.subjects[key] = None if subject and subject.startswith("Revert ") else subject
            except (OSError, subprocess.TimeoutExpired):
                self.retry_after[project] = time.monotonic() + 60
                return None
        return self.subjects[key]

    def message(self, number):
        if number not in self.messages:
            from agi import store
            found = store.read_messages(number - 1, limit=1)
            self.messages[number] = found[0] if found and found[0]["id"] == number else None
        return self.messages[number]

    def lines(self, todos, now=None):
        from agi import gates, store, todo as todo_state
        records = gates.recent(self.main)
        gate = gates_by_todo(records, lambda sha: next(
            (self.subject(row["project"], sha) for row in records if row["candidate"] == sha), None))
        text = lambda number: (self.message(number) or {}).get("text")
        choices = open_choices(store.list_decisions(), text)
        result = {}
        for item in todos:
            if item.get("result") is not None:
                continue
            wait = item.get("wait_for")
            record = (self.message(item["revision"]) or {}) if item.get("revision") else {}
            event = record.get("todo_event")
            author = event.get("actor") if isinstance(event, dict) and not record.get("todo_ready") else None

            result[item["id"]] = line(item, gate=gate.get(item["id"]), choices=choices.get(item["id"]),
                                      wait_label=todo_state.wait_label(wait) if wait else None, now=now)
            if author:
                result[f"by:{item['id']}"] = author
        return result
