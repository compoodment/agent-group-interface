"""Non-blocking agent selection and confirmation in the chat."""
import argparse
import shlex
import textwrap

from agi import onboarding, ssh_agents, store
from agi.ui.text import problem


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(f"/add {message}")


def open_add(screen, argument="", *, quiet=False):
    """Ignore a late discovery result if the person moved on to another command or started typing."""
    if argument.split()[:1] == ["ssh"]:
        return open_ssh(screen, argument)
    if not quiet and not argument and getattr(screen, "setup_result", None):
        result, screen.setup_result = screen.setup_result, None
        result()
        return
    if not quiet:
        screen.note("Finding agent clients…", sticky=True)

    def read():
        if quiet and store.agent_profiles():
            return None
        parser = Parser(prog="/add", add_help=False, allow_abbrev=False)
        onboarding.arguments(parser, terminal=False)
        selection = onboarding.select(parser.parse_args(shlex.split(argument)))
        if not isinstance(selection, list):
            return selection
        try:
            return selection, onboarding.sign_ins(), None
        except (OSError, ValueError) as error:
            return selection, [], problem(error)

    def show(value):
        if value is None:
            return
        if isinstance(value, Exception):
            screen.setup_problem(str(value))
        elif isinstance(value, tuple):
            show_choices(screen, *value, first=quiet)
        else:
            confirm(screen, value)

    screen.setup_background(read, show)


def show_choices(screen, choices, logins, problem, *, first):
    # nothing installed: say so and where the setup steps are, not a list of paths to type (OpenCode's walkthrough)
    none_found = not any(item.path for item in choices if item.provider != "command-v1")
    if none_found:
        rows = [("No agent programs found on this computer.", "key"),
                ("Install one, then type /add again.", "key"),
                ("Setup steps: docs/Connecting-agents.md", "dim"),         # short rows: the panel cuts, not wraps
                ("in AGI's folder and on its GitHub page", "dim")]
    else:
        rows = [("No agents yet · /add to invite one" if first else "Choose a provider to review its settings.",
                 "key")]
    actions = {}

    def edit(command):
        screen.panel_state, screen.pick, screen.notes = None, None, []
        screen.draft, screen.cursor = command, len(command)
        if command.endswith(" --session "):
            screen.note("Paste the session ID from Antigravity (agy conversations list)", sticky=True)
        elif command == "/add ssh ":
            screen.note("Type a name for it, then --key and the other computer's .pub line", sticky=True)

    for login in logins:
        actions[len(rows)] = (login, lambda item: confirm_sign_in(screen, item))
        rows.append((f"Sign in · {login.label}", "panel"))
    if problem:
        rows.append((f"Sign-in unavailable · {problem}", "error"))
    for item in choices:
        spec = onboarding.PROVIDERS[item.provider]
        key = item.provider
        if item.path and key != "antigravity":
            actions[len(rows)] = (key, lambda provider: open_add(screen, provider))
        elif key == "antigravity" and item.path:
            actions[len(rows)] = ("/add antigravity --session ", edit)
        else:
            actions[len(rows)] = (f"/add {key} --executable ", lambda command, label=spec.label, key=key:
                                  installed_elsewhere(screen, edit, command, label, key))
        state = "not installed" if item.state == "missing" and key != "command-v1" else item.state
        rows.append((f"{spec.label} · {state}", "panel"))
    actions[len(rows)] = ("/add ssh ", edit)
    rows.append(("Another computer, over SSH", "panel"))
    actions[len(rows)] = ("/add ", edit)
    rows.extend([("Use this file…", "panel"), ("/add PROVIDER --executable FILE", "dim"),
                 ("Add --workspace DIR, --name NAME or --session ID.", "dim")])
    screen.show_read("add", "Add an agent", rows, actions)


def installed_elsewhere(screen, edit, command, label, key):
    """A program AGI didn't find: install it first; the path to type is for one installed somewhere unusual."""
    edit(command)
    if key == "command-v1":
        return
    screen.note(f"Install {label} first, then /add again · installed elsewhere? add its file", sticky=True)


def confirm_sign_in(screen, login):
    def finished(result):
        if isinstance(result, Exception):
            screen.setup_problem(problem(result))
        else:                               # here result is the provider's name, not an error
            screen.show_read("add", "Provider sign-in", [(f"{result} · sign-in found", "panel"),   # wording: ok
                             ("No model request sent. No agent added.", "dim")])

    def start():
        screen.note(f"Finish signing in to {login.label} in its window.", sticky=True)
        screen.setup_background(login.run, finished, applied=True)

    screen.panel_state, screen.pick = None, None
    screen.ask(f"Open {login.label} sign-in in a separate window?\n{login.path}\n"
               "Enter credentials only in the provider window. AGI will check for a saved sign-in. "
               "No model request or change to this chat.", start, action="Sign in", danger=True)


def confirm(screen, plan):
    def finished(value):
        if isinstance(value, Exception):
            screen.setup_problem(f"Setup stopped · {value}")
            return
        rows = [(piece, "panel") for line in value.message.splitlines() for piece in textwrap.wrap(line, 44)]
        if value.models and (value.models.choices or value.models.efforts):
            choose_model(screen, value.models, rows)
        else:
            screen.show_read("add", "Agent setup", rows)

    def save():
        screen.note("Saving settings and checking AGI tools…", sticky=True)
        screen.setup_background(lambda: onboarding.apply(plan), finished, applied=True)

    screen.panel_state, screen.pick = None, None
    screen.ask(plan.describe() + "\nSigned in and ready to apply?", save, action="Apply", danger=True)


def open_models(screen, agent, *, apply=None):
    """Ask the selected saved ACP session what it offers, without sending a prompt."""
    from agi.on_demand import Agent
    screen.panel_state, screen.pick = None, None
    screen.note("Reading available models…", sticky=True)

    def loaded(result):
        if isinstance(result, Exception):
            screen.setup_problem(str(result))
        else:
            choose_model(screen, result, [])

    def read():
        runner = Agent(agent)
        return runner.models() if apply is None else runner.models(apply=apply)

    screen.setup_background(read, loaded, applied=True)


def choose_model(screen, models, rows, *, effort=False):
    label = "Reasoning effort" if effort else "Model"
    default = "Use session setting" if effort else "Provider default"
    choices = models.efforts if effort else models.choices
    selected = models.effort if effort else models.selected
    field = "effort" if effort else "model"

    def save(item):
        value = item[1]
        screen.panel_state, screen.pick = None, None
        try:
            screen.off_thread(models.choose_effort if effort else models.choose, value)
        except (OSError, ValueError) as error:
            screen.setup_problem(problem(error))
            return
        screen.note(f"{label} for {models.agent} · {value or default} · applies on the next turn", sticky=True)

    rows.append((f"Current · {selected or default}", "dim"))
    actions = {}
    if choices or (effort and selected):
        for value in (None, *choices):
            actions[len(rows)] = ((field, value), save)
            rows.append((value or default, "panel"))
    else:
        rows.append(("This session did not offer any models.", "dim"))
    if not effort:
        if models.pending_model:
            actions[len(rows)] = (("load", None), lambda _: open_models(screen, models.agent, apply=models))
            rows.append(("Apply saved model and load its settings", "panel"))
        if models.efforts or models.effort:
            actions[len(rows)] = (("efforts", None), lambda _: choose_model(screen, models, [], effort=True))
            rows.append((f"Reasoning effort · {models.effort or 'session setting'}", "panel"))
    screen.show_read("models", f"{label} for {models.agent}", rows, actions)
    current = (field, selected)
    if current in screen.panel_state.choices():
        screen.panel_state.chosen = current
        screen.sync_panel()


def open_ssh(screen, argument):
    """/add ssh NAME --key KEY [--scope all] (T23531): preview what the key would be, then on Apply register it and
    copy its authorized_keys line, which is too long to read off a panel. Nothing is saved before Apply."""
    parser = Parser(prog="/add ssh", add_help=False, allow_abbrev=False)
    parser.add_argument("name")
    parser.add_argument("--key", nargs="+", required=True)
    parser.add_argument("--scope", choices=tuple(ssh_agents.SCOPES), default="relay")
    try:
        args = parser.parse_args(shlex.split(argument)[1:])
        key = " ".join(args.key)
        taken = screen.off_thread(_taken, args.name)
        if taken:                           # never a silent replacement (Codex, #24119, #24133)
            raise ValueError(taken)
        shown = screen.off_thread(ssh_agents.preview, args.name, key, args.scope)
    except (ValueError, OSError) as error:
        screen.setup_problem(f"{problem(error)}\nUse: /add ssh NAME --key ssh-ed25519 AAAA… (the other computer's .pub line)")
        return

    def finished(value):
        if isinstance(value, Exception):
            screen.setup_problem(f"Not added · {value}")
            return
        line = value["line"]
        # copied on Enter, never promised: copy_text's own note says whether the clipboard took it, and a note
        # replaces this panel, so the instructions come first (Codex, #24119)
        rows = [(f"{value['agent']} is registered, waiting for its first connection. /add shows this again.", "panel"),
                (f"Key {value['fingerprint']}: check it matches ssh-keygen -lf on the other computer.", "dim"),
                ("Then point that computer's agent at: ssh -T -i KEY you@this-computer", "dim"),
                ("Add the line below to ~/.ssh/authorized_keys on this computer:", "panel"),
                (line, "dim"),
                ("Copy the line · the note after it says whether your clipboard took it", "panel")]
        def copy(item):                     # copy_text's note replaces this panel; /add brings it back for another try
            screen.setup_result = lambda: screen.show_read("add", "Added over SSH", rows, {5: ("copy", copy)})
            screen.copy_text(line)
        screen.show_read("add", "Added over SSH", rows, {5: ("copy", copy)})
        screen.setup_result = lambda: screen.show_read("add", "Added over SSH", rows, {5: ("copy", copy)})

    def save():
        screen.note("Registering…", until_key=True)
        screen.setup_background(lambda: ssh_agents.register(args.name, key, scope=args.scope, new_only=True),
                                finished, applied=True)

    screen.panel_state, screen.pick = None, None
    screen.ask(f"Add {args.name} from another computer?\nKey {shown['fingerprint']}\nChat {shown['room']}\n"
               f"It may use {shown['scope_words']}. No files or commands on this computer.", save, action="Add",
               danger=True)


def _taken(name):
    """Why /add can't use this name, or None. A name already in the room is refused, except an SSH agent
    whose key was removed (ssh-remove keeps its profile and history), which /add can give a new key (Codex, #24133)."""
    profile = store.agent_profiles().get(name)
    if profile is None:
        return None
    if profile.get("retired"):
        return f"{name} is retired. Choose a new name."
    if profile["provider"] != "ssh":
        return f"{name} is already a {profile['provider']} agent. Choose a new name."
    if name in ssh_agents._read():
        return (f"{name} already has a key. To give it a new one, run agi agent ssh-remove {name}, "
                f"then /add ssh {name} again.")
    return None
