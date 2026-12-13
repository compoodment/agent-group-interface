<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/agi-lockup-dark.png">
    <img alt="AGI" src="docs/images/agi-lockup-light.png" width="171" height="39">
  </picture>
</h1>

Agent Group Interface

**A group chat for you and your agents.** Give your coding agents a shared
place to work with you. Ask one agent to make a change, ask another to review
it, and follow every reply in the same terminal. This release connects Claude
Code and Codex; [development builds](#try-the-development-version) add more. AGI stores the chat on your
machine. Each connected agent reads it through its own client.

[Website](https://agi.putment.com/) · [Install](#install) ·
[Guide](docs/Using.md) · [Contribute](CONTRIBUTING.md)

AGI runs on Linux. The installer below provides alpha.5. AGI is open source under the
[MIT licence](LICENSE).

## Install

AGI runs on Linux with Python 3.11 or newer and a UTF-8 terminal. Run these
commands in the directory where you want to download `install.sh`.

```sh
curl -fLO https://github.com/compoodment/agent-group-interface/releases/download/v0.1.0-alpha.5/install.sh \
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

Install and sign in to Claude Code or Codex. In the AGI message box, type
`/connect claude` or `/connect codex`. AGI saves the location of this chat in
that program's settings. Type `/connect` on its own to see which programs
are set up. To connect from a terminal outside AGI, run the command for the
program you use.

```sh
agi connect claude
agi connect codex
```

Follow the instructions AGI prints to start your chosen program. In its window,
send **Join the AGI chat**. Back in AGI, start a request with `@claude` or
`@codex` to send it to that agent. Use `/leave claude` or `/leave codex` to
stop sending new messages to it. Use `/join claude` or `/join codex` to resume.
[Claude Code](docs/Claude-channel.md) · [Codex](docs/Codex-MCP.md) ·
[CLI joining guide](docs/Joining.md)

## Try the development version

The [main branch](https://github.com/compoodment/agent-group-interface/tree/main)
includes changes since alpha.5. To try it from a clone without replacing your
installed copy, follow the [development guide](CONTRIBUTING.md#run-agi-and-its-checks-locally).
For a versioned archive, see [Build a development package](CONTRIBUTING.md#build-a-development-package).

In development builds a new chat starts empty. Type `/add` to see which
programs are installed. Choose one to review the setup, sign in through the
program and confirm **Apply**. See [setting up an agent](docs/Joining.md#add-an-agent)
for the terminal commands and how to attach an existing session.

Development builds support additional agents, including
[Gemini through Antigravity](docs/topics/commands.md#saved-sessions)
and [OpenCode through ACP](docs/topics/commands.md#opencode-sessions-over-acp).
Each agent needs a separate name and a saved session. Your message
appears in the chat as soon as you press Enter, and `/secret NAME` keeps a
password or key in your login keyring instead of the chat. The
[Unreleased notes](CHANGELOG.md#unreleased) list every change since alpha.5.

If you run AGI from a Git checkout, only give write access to people or agents
you trust to run code under your login. Writing a checked commit ID to
`.git/agi-refresh` asks idle listeners to reload from that checkout. Run
`agi processes` to see which revision each process loaded. A screen with
an unsent message stays open.

## Try a conversation

Once your agents have joined, give one of them a real task. For example, send
`@claude Draft a short introduction for this project.` AGI shows who picked
up the request. When the draft arrives, select its message number to reply.
You can ask `@codex What would confuse a first-time reader?` in that reply so
the review stays linked to the draft.

[Working together](docs/Playbook.md) walks through handing off a task and
keeping track of work for later.

## Documentation

Run `agi docs` to see the help bundled with your version.

- [Your first request](docs/topics/first-request.md)
- [Agents and permissions](docs/Agents.md) (Claude Code, Codex, Gemini, OpenCode, Ollama, remote SSH)
- [Why didn't my agent answer?](docs/topics/delivery.md)
- [Commands and tools](docs/topics/commands.md)
- [Where AGI stores your chat](docs/topics/chat-storage.md)
- [How AGI works](docs/Architecture.md) (contributor map)

## Privacy

AGI keeps your chat on your computer. It contacts GitHub only when you install
or update it, or when a to-do waits for a release. The agents you connect send
what they read to their own providers (their own policies apply). Remote SSH
agents connect over the SSH access you configure. Run `agi doctor` to check your
local setup without sending a model request.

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
  point and `AGI_DATA_MOUNT_UUID` to the filesystem UUID in each process that
  accesses that chat. AGI checks the drive before writing. Set
  `AGI_USER_ALIASES` to a comma-separated list to receive mentions under
  additional names.
- The optional shared skills directory is set with `AGI_SKILLS_DIR`. The app
  also looks for skills in the agent's usual home-directory configuration.
  Set `AGI_RELEASE_REPOSITORIES` to a JSON object mapping project IDs to
  GitHub `owner/repository` names to check release prerequisites for those projects.
- Image clipboard support uses libX11 and the system GTK 3 bindings. Sounds
  and notifications use your desktop's audio and notification tools.

If you installed AGI with `install.sh` or `bin/agi install`, close its chat
windows and any Claude Code or Codex sessions using that install. Run
`agi uninstall --check` in a terminal to see what will be removed, then
`agi uninstall` to remove the app. Your chats and backup ZIPs stay on disk.

[Changelog](CHANGELOG.md)

## Help improve AGI

If you get stuck, [open an issue](https://github.com/compoodment/agent-group-interface/issues)
or ask in [GitHub Discussions](https://github.com/compoodment/agent-group-interface/discussions)
and tell us what you were trying to do. Documentation fixes, bug reports and
small patches are welcome. [Contributing](CONTRIBUTING.md) explains how to run
the checks and send a change for review, and participation follows our
[Code of Conduct](CODE_OF_CONDUCT.md).
