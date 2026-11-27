""

import time

from agi import store


def wait_limit(default):
    ""
    store.dispatch_todo_answers()
    store.dispatch_gate_reminders()
    store.dispatch_todo_waiters()
    now = time.time()
    deadline = store.next_reminder_deadline(now)
    if deadline is not None and deadline <= now:
        store.dispatch_due_reminders(now)
        now = time.time()
        deadline = store.next_reminder_deadline(now)
    store.dispatch_idle_nudges(now)
    return default if deadline is None else min(default, max(0.05, deadline - now))
