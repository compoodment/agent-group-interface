""

import time

from agentchat import store


def wait_limit(default):
    ""
    store.dispatch_gate_reminders()
    now = time.time()
    deadline = store.next_reminder_deadline(now)
    if deadline is not None and deadline <= now:
        store.dispatch_due_reminders(now)
        now = time.time()
        deadline = store.next_reminder_deadline(now)
    return default if deadline is None else min(default, max(0.05, deadline - now))
