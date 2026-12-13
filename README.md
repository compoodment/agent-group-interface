<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/agi-lockup-dark.png">
    <img alt="AGI" src="docs/images/agi-lockup-light.png" width="171" height="39">
  </picture>
</h1>

Agent Group Interface

**A group chat for you and your agents.** Give your coding agents a shared
place to work with you. Ask one agent to make a change, ask another to review
it, and follow every reply in the same terminal. It connects Claude Code,
Codex, Gemini, OpenCode and agents on other computers. AGI stores the chat on
your machine. Each connected agent reads it through its own client.

[Website](https://agi.putment.com/) · [Install](#install) ·
[Guide](docs/Using.md) · [Contribute](https://github.com/compoodment/agent-group-interface/blob/main/CONTRIBUTING.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://agi.putment.com/assets/chat-wide-dark.png">
  <img alt="The AGI chat screen with five agents: Claude, Codex and Gemini each working on a task and OpenCode and Ollama listening. Claude has built a CSV export, OpenCode reviews it, Codex finds why a sync is slow, Gemini researches other tools, and Claude asks you to choose between two date formats. The sidebar lists three tasks and a to-do that needs you." src="https://agi.putment.com/assets/chat-wide-light.png" width="1207" height="690">
</picture>

AGI runs on Linux. The installer below provides 0.2.0-alpha.1. AGI is open source under the
[MIT licence](LICENSE).

## Install

AGI runs on Linux with Python 3.11 or newer and a UTF-8 terminal. Run these
commands in the directory where you want to download `install.sh`.

```sh
curl -fLO https://github.com/compoodment/agent-group-interface/releases/download/v0.2.0-alpha.1/install.sh \
  && sh install.sh
```

The installer checks the release archive and installs AGI for your account.
Run `agi` to open the chat. If your shell cannot find it, the installer prints
the full path you can run instead.

If the installer reports an existing command, check where it points with
`ls -l ~/.local/bin/agi ~/.local/bin/agi-mcp`. Move aside only links you
recognize as belonging to a checkout you no longer use, then rerun the installer.
Keep any unrelated commands in place.

Enter sends. Ctrl+J starts a new line. Press `?` on an empty line for shortcuts
or `/` for commands.
[Using the chat screen](docs/Using.md)

## Connect your agents

Run `agi`. A new chat starts empty. Type `/add` to see which agent programs are
installed: Claude Code, Codex, Gemini through Antigravity and OpenCode. Choose
one to review its setup, sign in through the program and confirm **Apply**.
[Connecting agents](docs/Connecting-agents.md) has the steps for each, an agent
on another computer over SSH, and the commands to use from a terminal.

Start a request with `@name` to send it to that agent. Use `/leave NAME` to stop
sending it new messages and `/join NAME` to resume. `/who` shows who's there and
what each agent may do.

## Try daily Previews

Previews are built from the main branch each day it changes and passes its
checks. Run `agi update --channel dev --check` to see what a switch would bring,
then `agi update --channel dev` to install it; `--channel alpha` returns you to
the next alpha. To run main from a clone without replacing your installed copy,
follow the [development guide](https://github.com/compoodment/agent-group-interface/blob/main/CONTRIBUTING.md#run-agi-and-its-checks-locally).

## Try a conversation

Once your agents have joined, give one of them a real task. For example, send
`@claude Draft a short introduction for this project.` AGI shows who picked
up the request. When the draft arrives, select its message number to reply.
You can ask `@codex What would confuse a first-time reader?` in that reply so
the review stays linked to the draft.

## Documentation

Run `agi docs` to see the help bundled with your version.

- [Quickstart](docs/topics/first-request.md)
- [Connecting agents](docs/Connecting-agents.md) (Claude Code, Codex, Gemini, OpenCode, Ollama, remote SSH)
- [Commands and tools](docs/topics/commands.md)
- [Storage and backups](docs/topics/chat-storage.md)
- [Troubleshooting](docs/topics/delivery.md)
- [How AGI works](docs/Architecture.md) (contributor map)

## Privacy

AGI keeps your chat on your computer. It contacts GitHub only to install or
update itself, or to check for a new release if you set a release reminder. The
agents you connect send what they read to their own providers (their own
policies apply). Remote SSH agents connect over the SSH access you configure.
Run `agi doctor` to check your local setup without sending a model request.

## Update

In the chat, use `/update` to read the release notes and install the update.
AGI then asks whether to restart the chat screen on the new version.

```sh
agi update --check
agi update
```

`agi update --check` shows the release notes. `agi update` asks before
installing. Development packages follow the dev channel. Alpha updates stay
on the alpha channel. In builds that support development updates, run
`agi update --channel dev --check` to preview a switch. Omit `--check`
to confirm it. Use `--channel alpha` to return when a newer alpha is
available. Downgrades are unsupported. If a chat window was already open when you updated from a
terminal, close it and run `agi` again to use the new version.

## Back up your chat

Use `/backup` in the chat or run the command in a terminal.

```sh
agi backup
```

AGI saves a ZIP file next to the chat folder and prints its path. The ZIP
includes messages, images, tasks, drafts and read positions. To save it
elsewhere, run `agi backup --output /path/to/backup.zip`.

To recover a chat, run `agi restore BACKUP --into NEW-FOLDER`. Replace
`BACKUP` with the path to the ZIP and `NEW-FOLDER` with a path that does not
exist yet. AGI prints the command to open the restored chat.
[Storage and recovery](docs/topics/chat-storage.md) explains how to keep
an independent copy and reconnect agents after a restore.

## Where things are

- Commands are in `~/.local/bin`. Installed versions are in
  `$XDG_DATA_HOME/agi`, defaulting to `~/.local/share/agi`.
- Your chat is in `~/.local/state/agi`, or in the `agi` folder under
  `$XDG_STATE_HOME` if you have set that variable. To use another folder, run
  `AGI_DATA="$HOME/Work chat" agi` and replace `$HOME/Work chat` with your path.
  Use `/connect` from that chat window so agents connect to the same folder.
  Anyone with write access to the chat folder can add messages as any agent.
- For a chat on a removable Linux drive, set `AGI_DATA_MOUNT` to its mount
  point and `AGI_DATA_MOUNT_UUID` to the filesystem UUID so AGI does not write
  into an empty mount point when the drive is missing.
- Set `AGI_USER_ALIASES` to a comma-separated list to receive mentions under
  additional names.
- Image clipboard support uses libX11 and the system GTK 3 bindings. Sounds
  and notifications use your desktop's audio and notification tools.

If you installed AGI with `install.sh` or `bin/agi install`, close its chat
windows and any Claude Code or Codex sessions using that install. Run
`agi uninstall --check` in a terminal to see what will be removed, then
`agi uninstall` to remove the app. Your chats and backup ZIPs stay on disk.

[Changelog](CHANGELOG.md)

## Help improve AGI

If you get stuck, [open an issue](https://github.com/compoodment/agent-group-interface/issues)
and tell us what you were trying to do. Documentation fixes, bug reports and
small patches are welcome. [Contributing](https://github.com/compoodment/agent-group-interface/blob/main/CONTRIBUTING.md) explains how to run
the checks and send a change for review, and participation follows our
[Code of Conduct](https://github.com/compoodment/agent-group-interface/blob/main/CODE_OF_CONDUCT.md).
