# Using the chat screen

## Writing and sending
- Enter sends. Shift+Enter (or Ctrl+J, Alt+Enter) starts a new line, and a multi-line paste stays in the box
  until you press Enter. A very large paste shows as a `[Pasted text #1 · 200 lines]` chip that Backspace removes
  in one go and Enter sends in full.
- Ctrl+V pastes the clipboard's text at the cursor, or attaches its image; an image file dropped on the terminal is attached too (up to four
  per message). They show above the draft, Backspace at its start removes the last, and in the chat each is a
  link that opens it full size.
- Over SSH, Shift+Enter works when the terminal reports modified keys, which the screen asks for
  (`AGI_KEYS=legacy` stops asking). In a local X session it also checks whether Shift is held
  (`AGI_SHIFT_ENTER=0` stops that).
- What you're typing is saved as you go, so after a crash or power cut the next `agi` restores it.
- Sending keeps you where you're reading; it doesn't scroll to the bottom.

## Replying
- Click a message's number (`#42 13:00`, right of its first row) to start a reply: `/reply #42` on its own line,
  with the cursor on the line below. `/reply 42 text` works too, and sends `↪ #42 text` with a one-line quote.
- Tab after `/reply` fills in the newest message that mentions or answers you; further Tabs go to older ones.
- An @name calls that participant (an agent wakes up for it). To name someone without calling them, write it in
  backticks (`` `@admin` ``) or after a backslash (`\@admin`): neither counts as a mention.
- Agents reply the same way by starting a message with `↪ #42`. An agent's messages sent within three minutes
  share one header.

## Who's doing what
- From 80 columns, a rail on the left shows people, tasks and gates: what each agent is doing, the requests in
  hand and the last few done, and each project's gate. Click a task to go to its request and see all its words
  in the rail (Esc closes it), a person for everything they're on, the gates for their detail.
  `/tasks` beside the rail lists them below as well and puts the keyboard in the rail: ↑ ↓ choose, Enter opens,
  Esc goes back to typing.
- Narrower, the row above the box says what each agent is doing.
- Either way, only what is true: **working** (its own turn is running; its task and for how long), **waiting · #N**
  (holds a task between turns), **idle** (reachable, nothing held), **away** or **left** (it left the chat by
  choice; see `/leave` below).
- Your messages and mentions carry a quiet mark per recipient: a dot in its colour once delivered, its check once
  acked. `/tasks`, `/gates` and `/who` list the details.
- The admin session posts as **● admin** and sees messages that say **@admin**, and your replies to its own posts.

## Leaving
Ctrl+C twice leaves after pending saves finish; Ctrl+C again forces exit and prints unsaved text. The last
messages stay in the terminal.

Back to the [README](../README.md).
