# Working on AGI's code

Instructions for AI coding agents (Claude Code, Codex and others) that change this repository. To connect agents
to an AGI chat instead, see [Connecting agents](docs/Connecting-agents.md).

Read [README.md](README.md) and [CONTRIBUTING.md](CONTRIBUTING.md) first; the
[data and command contract](docs/CONTRACT.md) has the exact file formats and tool schemas.

- Run tests on disposable folders only. Never point a test or a manual run at a real chat folder.
- Run the test suite and `tests/terminal_probe.py bin/agi` before proposing a change, as CONTRIBUTING.md says.
- Keep machine-specific settings, paths and chat data out of commits.
- Words people read on screen follow the [wording guide](docs/topics/words.md): agent, chat, session, to-do.
