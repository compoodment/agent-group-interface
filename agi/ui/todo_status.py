"""/todo's status line: one fact AGI already recorded about each to-do, never a guess (T9729; the user's 22a, #10348).

Checked in this order, the first that holds wins (Codex, #10384):
1. a gate running now on a candidate whose commit subject names the to-do: "checking · on another computer · 4 min",
   or "merging · 4 min" for the merge itself (T24270: "checks" while tests run, "merging" only for the merge);
2. a recorded wait: "waiting for T10141" (the store's own wording);
3. an unanswered choice that names the to-do: "needs your pick: 25a/25b"; any other to-do waiting on the user:
   "waiting on you";
4. the most recent finished gate among the kept records: "merged 03:05" or "checks failed 03:05" (a commit that names a
   to-do proves it mentions it, not that all of it passed);
Otherwise nothing: the row's own age ("3d, still 1d") already says when it last moved. Who changed it last shows
when the to-do is opened ("last changed by codex"), under the key "by:" in the collected lines.
"""
import re
import time
from datetime import datetime

T_NUMBER = re.compile(r"(?<![\w/#=.-])T(\d{3,6})\b")
STAGES = {"waiting": "starting", "rebasing": "preparing", "checks_requested": "on another computer",
          "checking_local": "here", "checking_runner": "on a runner", "merging": "merging"}


def clock(when):
    try:
        stamp = datetime.fromtimestamp(when).astimezone()
    except (OverflowError, OSError, ValueError):
        return "at an unreadable time"
    return stamp.strftime("%H:%M" if stamp.date() == datetime.now().astimezone().date() else "%d %b %H:%M")


def gates_by_todo(records, subject):
    """{to-do id: newest gate record naming it}. records: gate records (state, candidate, updated_at, live);
    subject(sha) is the candidate's commit subject, or None when the commit isn't here."""
    found = {}
    rank = lambda record: (bool(record.get("live")), record.get("updated_at") or 0)   # a live gate first, then newest
    for record in records:
        sha = record.get("candidate")
        words = subject(sha) if sha else None
        for number in {int(found_id) for found_id in T_NUMBER.findall(words or "")}:
            if number not in found or rank(record) > rank(found[number]):
                found[number] = record
    return found


def open_choices(decisions, question_text):
    """{to-do id: [codes]}: the still unanswered parts of questions that name the to-do. A part is answered once its
    number is selected ("25" for 25a/25b); an answer waiting for review counts as answered (Codex, #10414)."""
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
    """The one status line for a to-do, from the facts passed in."""
    now = time.time() if now is None else now
    if gate and gate.get("live") and gate.get("state") in STAGES:
        minutes = max(0, int((now - (gate.get("started_at") or now)) // 60))
        if gate["state"] == "merging":
            return f"merging · {minutes} min"
        return f"checking · {STAGES[gate['state']]} · {minutes} min"
    if todo.get("wait_for") and wait_label:
        return f"waiting for {wait_label}"
    if todo.get("next_actor") == "user":
        return f"needs your pick: {'/'.join(choices)}" if choices else "waiting on you"
    if gate and gate.get("state") in ("integrated", "failed") and gate.get("updated_at"):
        verdict = "merged" if gate["state"] == "integrated" else "checks failed"
        return f"{verdict} {clock(gate['updated_at'])}"
    return ""


class Collector:
    """Every open to-do's line, read in the status thread while /todo is shown. Commit subjects and messages don't
    change, so each is looked up once."""

    def __init__(self):
        self.subjects, self.messages, self.retry_after = {}, {}, {}

    def subject(self, project, sha):
        key = (project, sha)
        if key not in self.subjects:
            import subprocess
            from agi import projects
            found = projects.find(project)          # a record names its project by label (gates.recent)
            if found is None:
                return None
            repo = found.repo
            import time
            if time.monotonic() < self.retry_after.get(project, 0):
                return None
            try:
                found = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%s", sha], capture_output=True,
                                       timeout=5)
                subject = found.stdout.decode("utf-8", "replace").strip() if found.returncode == 0 else None
                self.subjects[key] = None if subject and subject.startswith("Revert ") else subject   # a revert
            except (OSError, subprocess.TimeoutExpired):                    # passes nothing it names (F7)
                self.retry_after[project] = time.monotonic() + 60   # a hung git isn't asked every pass (Opus F8)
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
        records = gates.recent()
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
            # who changed it, not the writer; a wait AGI marked finished names no one (Opus F3)
            result[item["id"]] = line(item, gate=gate.get(item["id"]), choices=choices.get(item["id"]),
                                      wait_label=todo_state.wait_label(wait) if wait else None, now=now)
            if author:
                result[f"by:{item['id']}"] = author
        return result
