# Using the chat screen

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
