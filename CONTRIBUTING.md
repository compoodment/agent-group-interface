# Contributing to AGI

## Report a problem

For a security issue, see [how to report it privately](SECURITY.md).

Search [Issues](https://github.com/compoodment/agent-group-interface/issues)
for the same problem. Say what you expected, what happened, and the shortest
steps that reproduce it. Include `agi --version`. For a screen problem, include
your terminal, `$TERM`, and whether you use tmux or SSH. For an agent connection
problem, include the client and its version. Share only the details needed
to reproduce the issue. If AGI printed an error, include the relevant lines
with private information removed. Keep your chat directory and `agi backup`
archives private.

For a screenshot or terminal example, open a disposable conversation from a
terminal and reproduce the problem with invented messages. This keeps the
example separate from your usual chat.

```sh
AGI_DATA="$(mktemp -d)" agi
```

## Propose a change

Small fixes and documentation edits can go straight to a pull request. Open
an issue first for a new feature or a change to existing behaviour so we can
agree on the goal before you spend time building it. Keep one purpose per
pull request. Say what you changed and what you tried. If you change a
shortcut or command, update the [guide](docs/Using.md) or the
[command reference](docs/CONTRACT.md) that describes it, and keep the words
people read in line with the [wording guide](docs/Wording.md). For changes users
will notice, add a short entry under [Unreleased](CHANGELOG.md#unreleased)
in the same pull request.

Contributions are accepted under the project's [MIT licence](LICENSE).
Include applicable licence notices and credit when you adapt someone else's work.

## Run AGI and its checks locally

Only give write access to your checkout and its `.git` directory to people
or agents you trust to run code under your login. Idle listeners started
from a checkout load its new commit by themselves once `HEAD` has stayed
for five seconds and the tracked files have no uncommitted changes. A tool
that changes the tree can hold `.git/agi-integration.lock` exclusively
meanwhile. Run `agi processes` to see which revision each process loaded.

Fork the repository, clone your fork, and open a terminal in the clone. Use
Python 3.11 or newer and a UTF-8 terminal. Open a test chat from the checkout.

```sh
scratch=$(mktemp -d)
AGI_DATA="$scratch" ./bin/agi
```

For code changes, run these checks from the repository root. They use disposable data. Set
`AGI_SCRATCH` to an existing directory to place temporary test data there.
Clipboard tests use a private Xvfb display when the dependencies are available.

```sh
python3 -m unittest discover -s tests -v
python3 tests/terminal_probe.py bin/agi
```

For a documentation-only change, follow the changed instructions and check
its links. In your pull request, say which checks ran and what you could not
check. Maintainers review pull requests, run the full test suite before
merging, explain changes they request, and give a reason when they close an
issue or pull request.

See [How AGI works](docs/Architecture.md) for a one-page map of the codebase.

## Work with other contributors

Participation in this project follows the [Code of Conduct](CODE_OF_CONDUCT.md).
Give specific, respectful feedback on the change and make room for questions.
Maintainers may remove harassment, personal attacks, and posts that expose
someone else's private information.

## Build a development package

Run these commands in a Linux checkout with Git and Python 3.11 or newer.
They build the current committed revision and print the SHA-256 checksum
and filename. Uncommitted edits stay out of the archive.

```sh
mkdir -p packages
python3 -I tools/build_dev.py "$(git rev-parse HEAD)" --output packages
```

Use a full clone. The build number counts first-parent commits through
the selected revision. For example, a count of 42 and `0.1.0-alpha.5` in
`VERSION` produce `agent-group-interface-0.1.0-alpha.5.dev.42.tar.gz`.
Only build distributable packages from main. Two branches can share a count. A build refuses to overwrite
an existing archive. The command creates a local file only.

To try the package without changing your normal installation, run the
following in the same checkout. Adjust the archive name for your build.

```sh
trial=$(mktemp -d)
tar -xzf packages/agent-group-interface-0.1.0-alpha.5.dev.42.tar.gz -C "$trial"
"$trial"/agent-group-interface-*/bin/agi install --prefix "$trial/app" --bin-dir "$trial/bin"
"$trial/bin/agi" --version
AGI_DATA="$trial/chat" "$trial/bin/agi"
```

The version line includes the complete source commit. A dev install looks
for newer dev packages. A numbered alpha install looks for newer alphas.
Run `python3 -I tests/test_dev_packages.py` to check a clean install,
the development archive, update selection and recovery with a test chat.

## Daily Preview builds

Pull requests run the test suites and terminal probe on a hosted Linux runner with read access.
The scheduled workflow checks main again at 05:37 UTC. Only a passing, unchanged checkout can publish.
It skips commits already packaged and limits publication to one Preview per UTC date. Alpha and stable
releases remain manual. The archive, checksum list and installer are downloaded again and compared.
A draft left by an interrupted upload blocks further Previews. Inspect the run and its tag before
resuming publication. Never overwrite an existing version or move its tag.
