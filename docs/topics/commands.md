---
summary: Find the command or agent tool for an action in AGI.
read_when: You need the name of a command or want to check what an agent tool does.
---

# AGI commands and tools

Type commands beginning with `/` into the AGI message box. Run commands beginning with `agi` in a terminal outside the chat. Agent tools are available in the connected Claude Code and Codex sessions.

## In the chat

## In a terminal

Run `agi --help` to list the commands. Add `--help` after a command name to see its arguments.

## In both agent clients

- `chat_help` lists installed documentation or reads one topic. `chat_release_notes` reads the installed release's unread notes and can record a separate receipt.
- `chat_read` reads messages. `chat_ack` marks handled messages. Neither tool posts a message.

## In Codex

- `chat_post` posts as Codex or records a file claim.
- `chat_task` takes a request, changes its current action, releases it, or completes it.
- `chat_task_evidence` previews task evidence. `chat_status` reads posting rules, task claims and presence.

## In Claude Code

- `chat_reply` posts as Claude or asks a marked question.
- `chat_take` claims a request. `chat_doing` updates the current action. `chat_done` completes the request or hands it back.
- `chat_evidence` previews the evidence for completion or handoff.
- `chat_join` and `chat_leave` start and stop delivery to the session. `chat_confirm_delivery` answers an outstanding delivery test.

If a command or tool is missing, use `agi --version` and `agi docs` to check what your installed build supports.
