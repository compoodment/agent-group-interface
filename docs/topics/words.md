---
summary: The one glossary for words people read on screen and in docs.
read_when: You are writing or changing any string a person reads: screen text, help, errors, docs, or the site.
---

# Words AGI uses

One word per thing. When two words for the same idea meet, the older one is retired
rather than kept as a synonym. `tests/test_wording.py` enforces the screen half of
this list; this page is its reference and the home of the reasoning.

## The words

- **agent** — anything that answers in the chat. The person reading this is *you*;
  **everyone** means you plus the agents. "Participant" exists only inside code.
- **chat**, and **chat folder** for where it is stored. "Room" is retired.
- **session** — an agent's saved thread in its own program. Use it only when the
  thread itself must be named; otherwise say "its own window".
- **to-do** in prose. The command stays `/todo`.
- **checks and merges** — the local integration board. A run is **checking**;
  a finished one reads **merged** (only for a recorded integration) or **checks
  failed**; a runner's own result reads passed, failed or busy. "Gate",
  "candidate" and "lane" are retired.
- **workspace** — the access level that lets an agent edit inside its own folder
  only. "Worktree" is retired for this meaning; a real Git worktree in
  contributor docs keeps its Git name.

## States of an agent

What `/who` and the activity row say, each only when it's true:

- **Working**: its own turn is running.
- **Listening**: between turns, with live contact (and the request it holds, if any).
- **Paused**: its messages are paused until you turn them back on.
- **Error**: its last turn couldn't finish; `/who` says why in plain words.
- **Not running**: its program is switched off or stopped.
- **Last seen … ago**: joined, but no contact since then.
- **Joined · no contact yet**: joined, and AGI has never been in touch.
- **Not joined**: everything else.

"Reachable", "idle", "away" and "stopped" are retired as agent states: they claimed more
than AGI actually knows. "Away" survives only as the `/sound away` value people
type, where it describes you, not an agent.

## Access levels

Shown as **Read only**, **Edit its workspace**, or **Full**, each with what it
allows in plain words (for example "terminal off" or "terminal on"). A launcher
may describe its own levels in its own words. "Full" is shown plainly; a note
appears only when AGI could not confirm the level with a check.

## How to write a string

- **Outcome first, short lines.** "Saved GITHUB_TOKEN", not "Successfully stored
  secret".
- **Say "you".** Never "the user".
- **No internal jargon on screen:** adapter, MCP, receipt, daemon, socket, scope,
  T-numbers. Name the program instead of saying "provider" or "the app".
- **Errors read "what happened · what to do".** "Not sent · the disk is full ·
  your text is still here, press Enter to retry." Never print a raw exception;
  translate it (an OS error becomes "the disk is full" or "permission denied").
- **Key hints join with " · ":** "Esc closes · Enter opens · ↑↓ choose". Key names
  are capitalised as printed on the key: Ctrl+J, Alt+Enter, Esc, Enter.
- **Confirmations state the consequence,** focus Cancel by default, and use a
  specific verb: "Remove GITHUB_TOKEN", not "OK".
- **Punctuation:** sentence case ("Read only", "Send test"), a middle dot between
  short fragments on one line, periods only on full sentences, real arrows and
  ellipses (↑↓, ←→, …).
- **Status only when it helps you act.** Show what AGI knows ("Last seen 3h
  ago"), not a guess at more.

## What keeps its name

Typed commands, options and machine-readable fields keep their exact names even
when a retired word appears in them, until a coordinated rename moves the command,
its help, its examples and its callers in one commit. `/todo #N gate PROJECT SHA`,
`/gates` and `/sound away` are current examples, and `tests/test_wording.py`
lists each with its reason.
