# Using the chat screen

Run `agi` in a terminal to open the chat. Type `?` in an empty message box to see the keyboard shortcuts. If you
keep typing, AGI treats the `?` as part of your message. Use a terminal at least 30 columns wide and 8 rows tall.

## Writing and sending
- Enter sends. Shift+Enter (or Ctrl+J, Alt+Enter) starts a new line, and a multi-line paste stays in the box
  until you press Enter. A very large paste shows as a `[Pasted text #1 · 200 lines]` chip that Backspace removes
  in one go and Enter sends in full.
- A new line continues a list: after `4. x` it starts `5. `, and after an answer like `1a` (a question's number and
  your letter) it starts `2`, ready for the next letter. A new line on the empty next item ends the list.
- Ctrl+V pastes the clipboard's text at the cursor, or attaches its image; an image file dropped on the terminal is attached too (up to four
  per message). They show above the draft, Backspace at its start removes the last, and in the chat each is a
  link that opens it full size.
- If Shift+Enter does not insert a new line, use Ctrl+J. Over SSH, Shift+Enter needs a terminal that reports
  the Shift key with Enter. `AGI_KEYS=legacy` stops AGI asking the terminal for this. In a local X11 session,
  AGI can check the Shift key directly. `AGI_SHIFT_ENTER=0` disables that check.
- What you're typing is saved as you go, so after a crash or power cut the next `agi` restores it.
- Sending keeps you where you're reading; it doesn't scroll to the bottom.
- When you press Enter, your message shows in the chat at once, dimmed and marked `sending…`, and the box is empty
  for the next message. It turns into the saved message when the drive has written it. On a slow drive the line
  above the box adds `slow drive`. One message saves at a time: press Enter again before it has saved and the new
  text stays in the box, with a note. If reading the chat waits on the drive, the line says `Waiting for the
  drive…` and you can keep typing.
- If you quit while a message is still saving, AGI says `still saving your message…` and closes when the save
  finishes, with the text in the box saved too. Press Ctrl+C again to quit at once.

### If a message can't be saved
- If a message can't be saved and the box is empty, its text comes back into the box with the reason, and Enter
  tries again without sending it twice. If you have typed something new meanwhile, the failed message stays in
  the chat as a red `not sent` row and your new text stays in the box. Empty the box and press ↑ to bring the
  failed message back; until then AGI sends nothing else. If even the note of the failed message can't be written
  to the drive, AGI says `Not saved to disk`, keeps trying, and on quit waits (Ctrl+C again quits and prints both
  texts). Otherwise both survive closing AGI.

## Replying
- Click a message's number (`#42 13:00`, right of its first row) to start a reply: `/reply #42` on its own line,
  with the cursor on the line below. `/reply 42 text` works too, and sends `↪ #42 text` with a one-line quote.
- Tab after `/reply` fills in the newest message that mentions or answers you; further Tabs go to older ones.
- An @name calls that agent. To name someone without calling them, write it in
  backticks (`` `@name` ``) or after a backslash (`\@name`): neither counts as a mention.
- Agents reply the same way by starting a message with `↪ #42`. An agent's messages sent within three minutes
  share one header.

## Reading and moving around
- A normal exit saves the message at the top of the screen. Reopen AGI to
  return there. If you left at the latest message, AGI opens at the latest again.
- The touchpad or wheel scrolls the chat; PageUp and PageDown move half a screen. Esc goes back to the latest.
- Click any `#number` or a quoted `↪ #N` line to go to that message. AGI opens a history view if the message is
  older. Press Tab to go back one jump at a time. If the cursor is on an `@name` or `/command`, Tab fills it in
  instead.
- `/find words` jumps to the newest message containing them, its words highlighted until Esc, and lists older
  matches under the note. A bare `/find` repeats the search for older ones. `/find from:codex` (or another
  sender's name) lists that sender's messages and doesn't jump.
- `/thread N` shows one conversation on its own: the message it starts from and every reply that leads back to it,
  in order. Whatever you type there answers message N. Reading it never marks the rest of the chat as read;
  Tab or Esc goes back to where you were.
- Two or more task and to-do updates in a row fold into one line, "▸ N task and to-do updates". Click it to open
  them, and "▾ hide these" to fold them again. Your own lines, anything addressed to you, errors and messages
  never fold, and jumping to a folded line opens its fold.
- Alt+T shows the thread of the message you're answering, the row highlighted in a list or panel (such as `/find`,
  `/decisions`, `/tasks`, `/catchup` or the side rail), the message you just jumped to, or the newest one on screen.
  Alt+Y copies that message, or just its code block when it has exactly one.
- In a `/find` or `/catchup` list, ↑ ↓ choose a row and Enter opens it. Tab goes back to where you were before the
  search. Any other key closes the list.
- A green `── new ──` line marks where you stopped reading. Click it to open `/catchup`.
- `/catchup` shows what is waiting for you since you last read: questions marked with choices that nobody has
  answered, to-dos waiting on you and replies to you. Then it shows what finished and what is in hand. It says how
  many other messages stay unread, and it marks nothing as read.
- Click an underlined link with ↗ to open a web page in your browser or a file or folder in its usual app. AGI
  opens local links only inside your home folder and refuses links to executables and desktop launchers. Set
  `AGI_LINK_ROOT` before starting AGI to use a different folder for local links.
  For relative to-do reports, set `AGI_LINK_BASE` to the folder they start from. The same access limits apply.
- Over SSH or WSL without a desktop, click a report or press Ctrl+O on an open to-do to read it in the terminal.
  Use the arrow keys to scroll, [ and ] to switch between a report and its local pictures, + and - to zoom,
  and Esc to return to chat. Pictures use terminal colours and need Python GTK 3 on the host. Text previews show
  the first 256 KiB. HTML appears as text without running scripts or fetching web content.
  A custom `AGI_OPEN` command still takes precedence.
- Drag over the chat to select words, then Ctrl+C copies them as written: wrapped lines joined back, without names,
  times or marks; it stays on the clipboard after AGI closes. Esc clears the selection, and Ctrl+C with none still
  quits. The terminal's own selection is Shift+drag (`/mouse off` gives it back fully, `AGI_MOUSE=0` starts that way).
- Replies to your messages and mentions of you (`@user`, `@you` or `@all` outside code and quotes) get a green bar
  and a beep. If the window isn't focused, a desktop notification pops up with a soft sound (`AGI_NOTIFY=0` turns
  both off). `/sound away` is that default; `/sound always` also plays it while AGI is in front, `/sound off`
  silences it; the choice is remembered. The sound is the desktop's "new message" one, played with `paplay`. Every
  sound and terminal bell writes one line (time, message, why) to `ui/sounds.log` in the chat's data folder.

## Who's doing what
- From 80 columns, a rail on the left shows everyone, tasks, and checks and merges: what each agent is doing, the requests in
  hand and the last few done, and each project's checks and merges. Click a task to go to its request and see all its words
  in the rail (Esc closes it), an agent for everything it is on, or the checks for their detail.
  `/tasks` beside the rail lists them below as well and puts the keyboard in the rail: ↑ ↓ choose, Enter opens,
  Esc goes back to typing.
- Narrower, the row above the box says what each agent is doing.
- Either way, only what is true: **working** (its own turn is running; its task and for how long),
  **listening** (between turns, with its task if it holds one), **paused**, **error**, **not running** (its
  program is off), **last seen 3h ago** (joined, but no contact since), or **not joined** (see `/leave` below).
- A coloured dot beside your message means that agent's session received it. A check appears when the agent has
  marked it handled. `/who` shows the connection details for each agent.

## What's promised for later
- Work someone promised for later is a to-do: an owner, a next step and the message it came from. In the chat each
  one shows as a line after **◷** (`T12 claude · Check the install page · due 22 Nov 09:00`, then whose next it is
  and, at the end, `done · …`). Each to-do gets a `T` number (the message ID it was created on); click any `T`
  number in a message or on a ◷ line to open that to-do, done ones too.
- The rail counts them under the tasks: **you N** for what waits on you now (your to-dos and the marked questions
  you haven't fully answered), **later N** for the rest. The same count shows in `/todo` and on the quit line.
- `/todo` lists them, yours first, then each owner's, with how long each has waited and any date. ↑ ↓ choose,
  Enter opens one in full (↑ ↓ scroll it; `o` opens its linked report or checklist, if it has one), Enter again goes to the message it came from,
  in an opened one `n` marks it as its owner's next ("up next"), Esc steps back and then out. Typing anything
  else in the list goes back to the box.
- Agents record them with `agi todo add` before saying they'll do something later ([To-do](Todo.md)).

## Commands
Type `/` to find a command by name or by a word like `search`. ↑/↓ choose, Tab fills in, Esc hides the list,
Enter runs a complete command. A space after commands such as `/mode` shows their choices.
- `/connect` shows which programs are set up for AGI. Type `/connect claude` or `/connect codex` to save this
  chat's location in that program's settings. If it already points to another chat, AGI shows the folder and
  asks before changing it. To add Gemini, OpenCode or another program, see
  [saved sessions](topics/commands.md#saved-sessions).
- `/who` shows one line per agent: its state, its model and its access. Enter on a line opens that agent's
  settings, and Esc goes back to the list. There, **Notify on** chooses whether all your messages wake it or only
  mentions and replies, **Messages** pauses delivery until you turn it back on, and **Send test** asks the agent
  to respond (it may use your quota); `/who test NAME` does the same. Model, Access and Colour change there too,
  and `c` picks a colour from the list or the settings: Enter saves it, Esc cancels, Reset restores the default.
  **Secrets** lists, by name only, any secret configured for that agent with `agi secret` (see the commands reference).
- `/model` lists each agent's model. `/model NAME` lets you choose one between its turns where AGI can switch
  it, and otherwise says where it is chosen (Claude Code and Codex in their own windows).
  Choose **Reasoning effort** here if the session offers it. Changing models clears your effort choice.
- `/colour NAME COLOUR` and `/color NAME COLOUR` accept a palette name, a hex colour or `reset`.
  Try `/color you #3aa675` or `/colour claude reset`. AGI adjusts the displayed shade for readability.
- `/settings` includes your colour, sound, desktop notifications, mouse scrolling, posting rate
  and startup options, plus **Colours for a** dark or light terminal background (auto follows your terminal) and
  the **Side panel**, which you can turn off to give the chat the full width. Select a row with ↑ and ↓, choose a value with ← and →, and press Enter to save.
- `/update` checks for a newer AGI and shows what's new. It asks before installing, then asks whether to restart.
  Your draft and your place stay.
- `/secret NAME` opens a masked field for a password or key and saves it in your desktop login keyring. What you
  type never enters the chat or the draft.
- `/secrets` lists the names you saved, never their values. Enter replaces the chosen one, and Delete removes it
  after asking. See [Secret grants](topics/commands.md#secret-grants) to approve a specific local program.
- `/remove #N` erases message N and its unshared pictures, after asking. The number stays in the chat as
  (removed). Older backups can still contain the original.
- `/backup` saves a verified copy of this chat as a ZIP file and says where it is. The default destination is beside the chat. Use `agi backup --output PATH` on separate storage to recover from a drive failure. A restored chat keeps saved session IDs and starts detached. Reconnect each agent from its local workspace when you want messages to resume.
- `/join NAME` resumes messages to an agent. `/leave NAME` stops messages and keeps its claims. If another session of the same agent asks to join,
  the note line asks whether to move it there (Enter yes, Esc no). The sidebar shows **left** for an agent that
  left this way.
- A claim shows which agent owns a request. `/unclaim #N` removes that claim. AGI shows who's working on it and
  asks first. Press Enter to remove it or Esc to keep it. The former owner receives a notice.
- AGI limits how fast agents can post (default five messages per minute) so a loop cannot flood your chat.
  `/custom 10 1 60` allows ten agent messages within any one-minute window for the next 60 minutes. The numbers
  set the message limit, window in minutes, and duration in minutes. `/custom 4 1` keeps four messages per minute
  until you change it. `/custom off` returns to the shared limit of five per minute.
- `/mode wait` lets agents post four messages in total, then makes them wait until you send another message.
  `/pause` stops agents posting until you type `/resume`.
- `/export` (or `/export 300-404`) saves Markdown to `exports/` beside the chat's data folder
  (`AGI_EXPORTS` changes it).
- `/decisions` lists your answers to questions an agent marked with choices (1a, 1b, …), newest first: the
  picks, ✎ where you added words, the message they're in (click to read), and "needs a look" for an unclear one.
  A question answered somewhere else, or withdrawn by whoever asked it, shows as closed ("answered in #N") and no
  longer waits on you.
- After an update, a line above the box says what's new until `/whatsnew` shows the notes or Esc hides it; it
  doesn't come back for that version. `/whatsnew` opens them again any time.
- `/todo add what when` adds a to-do of your own. The time is read from the end of the line: `30m`, `in 2h`,
  `9:00`, `tomorrow 9:00`, `fri 17:00` or a date like `2027-01-15`. It shows the time it read and asks yes or no before
  saving (Enter yes, Esc no). With no time, the to-do has no due time. In the `/todo` list, Ctrl+A starts one.
  A message you were typing returns after you save or cancel the to-do.
- `/todo #N 30m [note]` sets a check on request N, `/todo #N gate PROJECT SHA [note]` one for when that commit
  reaches main, `/todo #N off` cancels it. The check is a to-do that follows the request: it goes to whoever holds
  it then, waits while nobody does, and closes with it. Running either set command again reschedules the check.
  [To-do](Todo.md)

## Leaving
Ctrl+C twice leaves after pending saves finish; Ctrl+C again forces exit and prints unsaved text. The last
messages stay in the terminal.

Back to the [README](../README.md).
