"""Non-blocking participant selection and confirmation in the chat."""
import argparse
import shlex
import textwrap

from agi import onboarding, store


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(f"/add {message}")


def open_add(screen, argument="", *, quiet=False):
    """Ignore a late discovery result if the person moved on to another command or started typing."""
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
            return selection, [], str(error)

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
    rows = [("No agents yet · /add to invite one" if first else "Choose a provider to review its settings.", "key")]
    actions = {}

    def edit(command):
        screen.panel_state, screen.pick, screen.notes = None, None, []
        screen.draft, screen.cursor = command, len(command)
        if command.endswith(" --session "):
            screen.note("Paste the ID from agy conversations list", sticky=True)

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
            actions[len(rows)] = (f"/add {key} --executable ", edit)
        rows.append((f"{spec.label} · {item.state}", "panel"))
    actions[len(rows)] = ("/add ", edit)
    rows.extend([("Use this file…", "panel"), ("/add PROVIDER --executable FILE", "dim"),
                 ("Add --workspace DIR, --name NAME or --session ID.", "dim")])
    screen.show_read("add", "Add an agent", rows, actions)


def confirm_sign_in(screen, login):
    def finished(result):
        if isinstance(result, Exception):
            screen.setup_problem(str(result))
        else:
            screen.show_read("add", "Provider sign-in", [(f"{result} · sign-in found", "panel"),
                             ("No model request sent. No participant added.", "dim")])

    def start():
        screen.note(f"Finish signing in to {login.label} in its window.", sticky=True)
        screen.setup_background(login.run, finished, applied=True)

    screen.panel_state, screen.pick = None, None
    screen.ask(f"Open {login.label} sign-in in a separate window?\n{login.path}\n"
               "Enter credentials only in the provider window. AGI will check for a saved sign-in. "
               "No model turn or room change.", start, action="Sign in", danger=True)


def confirm(screen, plan):
    def finished(value):
        if isinstance(value, Exception):
            screen.setup_problem(f"Setup stopped · {value}")
            return
        rows = [(piece, "panel") for line in value.message.splitlines() for piece in textwrap.wrap(line, 44)]
        if value.models and value.models.choices:
            choose_model(screen, value.models, rows)
        else:
            screen.show_read("add", "Agent setup", rows)

    def save():
        screen.note("Saving settings and checking AGI tools…", sticky=True)
        screen.setup_background(lambda: onboarding.apply(plan), finished, applied=True)

    screen.panel_state, screen.pick = None, None
    screen.ask(plan.describe() + "\nSigned in and ready to apply?", save, action="Apply", danger=True)


def open_models(screen, agent):
    """Ask the selected saved ACP session what it offers, without sending a prompt."""
    from agi.on_demand import Participant
    screen.panel_state, screen.pick = None, None
    screen.note("Reading available models…", sticky=True)

    def loaded(result):
        if isinstance(result, Exception):
            screen.setup_problem(str(result))
        else:
            choose_model(screen, result, [])

    screen.setup_background(lambda: Participant(agent).models(), loaded, applied=True)


def choose_model(screen, models, rows):
    def save(item):
        model = item[1]
        screen.panel_state, screen.pick = None, None
        try:
            screen.off_thread(models.choose, model)
        except (OSError, ValueError) as error:
            screen.setup_problem(str(error))
            return
        screen.note(f"Model for {models.agent} · {model or 'provider default'} · applies on the next turn",
                    sticky=True)

    rows.append((f"Current · {models.selected or 'provider default'}", "dim"))
    actions = {}
    if models.choices:
        for model in (None, *models.choices):
            actions[len(rows)] = (("model", model), save)
            rows.append((model or "Provider default", "panel"))
    else:
        rows.append(("This session did not offer any models.", "dim"))
    screen.show_read("models", f"Model for {models.agent}", rows, actions)
    current = ("model", models.selected)
    if current in screen.panel_state.choices():
        screen.panel_state.chosen = current
        screen.sync_panel()
