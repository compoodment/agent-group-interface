"""Opt-in login startup on Linux desktops with XDG Autostart."""

import configparser
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

from agi import connect, membership, store


ENTRY = "agi-startup.desktop"
TERMINALS = (
    ("xfce4-terminal", ("--disable-server", "--title", "{title}", "--execute")),
    ("gnome-terminal", ("--title", "{title}", "--")),
    ("konsole", ("--separate", "-e")),
    ("xdg-terminal-exec", ()),
    ("x-terminal-emulator", ("-e",)),
    ("xterm", ("-T", "{title}", "-e")),
)


def _entry_path():
    config = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not config.is_absolute():
        config = Path.home() / ".config"
    return config / "autostart" / ENTRY


def _launcher():
    return connect.stable_root().absolute() / "bin" / "agi"


def _value(value):
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")


def _exec_arg(argument):
    if any(char in argument for char in "\n\r\t"):
        raise ValueError("AGI login paths cannot contain tabs or line breaks.")
    quoted = ''.join('\\' + char if char in '\\"$`' else char for char in argument.replace('%', '%%'))
    return _value('"' + quoted + '"')


def _read_entry(path):
    if path.is_symlink():
        raise ValueError(f"The login entry is a symbolic link: {path}")
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with path.open(encoding="utf-8") as stream:
            parser.read_file(stream)
    except FileNotFoundError:
        return None
    except configparser.Error as error:
        raise ValueError(f"Cannot read the login entry: {path}") from error
    if not parser.has_section("Desktop Entry"):
        raise ValueError(f"AGI does not own the login entry: {path}")
    return parser["Desktop Entry"]


def _owns(entry, launcher):
    return entry.get("X-AGI-Launcher") == _value(str(launcher))


def status():
    path = _entry_path()
    entry = _read_entry(path)
    enabled = (entry is not None and _owns(entry, _launcher())
               and entry.get("X-AGI-Data") == _value(str(store.DATA_DIR.absolute()))
               and entry.get("Hidden", "false").lower() != "true")
    return {"enabled": enabled, "path": str(path)}


def _terminal():
    for program, arguments in TERMINALS:
        path = shutil.which(program)
        if path is not None:
            return path, arguments
    raise ValueError("No supported graphical terminal was found for AGI login startup.")


def enable():
    if sys.platform != "linux":
        raise ValueError("AGI login startup currently supports Linux desktops.")
    _terminal()
    path = _entry_path()
    launcher = _launcher()
    data = store.DATA_DIR.absolute()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with store._file_lock(path.with_suffix(".lock")):
        if not launcher.is_file():
            raise ValueError("The AGI launcher is unavailable.")
        entry = _read_entry(path)
        if entry is not None and (not _owns(entry, launcher) or entry.get("X-AGI-Data") != _value(str(data))):
            raise ValueError(f"Another installation or chat owns the login entry: {path}")
        if entry is None or entry.get("Hidden", "false").lower() == "true":
            _capture_workspaces(list(_processes()))
            environment = shutil.which("env")
            if not environment:
                raise ValueError("The env utility is unavailable.")
            root = launcher.parent.parent
            args = [environment, f"AGI_DATA={data}", f"PYTHONPATH={root}",
                    sys.executable, "-P", "-m", "agi.cli", "startup", "launch"]
            command = " ".join(_exec_arg(arg) for arg in args)
            content = ("[Desktop Entry]\nType=Application\nName=AGI\nTerminal=false\n"
                       f"Exec={command}\nTryExec={_value(str(launcher))}\n"
                       f"Path={_value(str(Path.home()))}\nX-AGI-Launcher={_value(str(launcher))}\n"
                       f"X-AGI-Data={_value(str(data))}\n")
            store._atomic_write(path, content.encode("utf-8"))
    return status()


def _remove_entry(launcher, data, *, strict):
    path = _entry_path()
    if not path.exists() and not path.is_symlink():
        return
    with store._file_lock(path.with_suffix(".lock")):
        entry = _read_entry(path)
        if entry is None:
            return
        if not _owns(entry, launcher) or (data is not None and entry.get("X-AGI-Data") != _value(str(data))):
            if strict:
                raise ValueError(f"Another installation or chat owns the login entry: {path}")
            return
        path.unlink()
        store._sync_directory(path.parent)


def disable():
    _remove_entry(_launcher(), store.DATA_DIR.absolute(), strict=True)
    return status()


def remove_install_entry(launcher):
    """Remove a login entry belonging to an installation that's been removed."""
    _remove_entry(launcher, None, strict=False)


def _processes():
    for process in Path("/proc").iterdir():
        if not process.name.isdecimal() or int(process.name) == os.getpid():
            continue
        try:
            if process.stat().st_uid == os.getuid():
                raw = (process / "cmdline").read_bytes().split(b"\0")
                args = [os.fsdecode(arg) for arg in raw if arg]
                environment = {}
                if args[-2:] in (["-m", "agi.cli"], ["-m", "agi.claude_channel"]):
                    for setting in (process / "environ").read_bytes().split(b"\0"):
                        key, _, value = os.fsdecode(setting).partition("=")
                        if key in ("PYTHONPATH", "AGI_DATA", "CLAUDE_CODE_SESSION_ID"):
                            environment[key] = value
                try:
                    cwd = os.readlink(process / "cwd")
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    cwd = None
                yield args, environment, cwd
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue


def _matches_agent(args, environment, agent, session):
    provider = store.agent_profiles()[agent]["provider"]
    if provider == "claude" and environment.get("CLAUDE_CODE_SESSION_ID") == session:
        return True
    resume = "resume" if provider == "codex" else "--resume"
    return any(flag == resume and value == session and any(Path(arg).name == provider for arg in args[:index])
               for index, (flag, value) in enumerate(zip(args, args[1:])))


def _login_agents():
    """The selected session for each Claude alias and the existing Codex participant."""
    return [(agent, profile["provider"]) for agent, profile in store.agent_profiles().items()
            if profile["provider"] == "claude" or agent == "codex"]


def _capture_workspaces(processes):
    for agent, _provider in _login_agents():
        state = membership.status(agent)
        if not state["joined"]:
            continue
        session = state["session"]
        saved = membership.workspace(agent, session)
        if saved and Path(saved).is_dir():
            continue
        cwd = next((cwd for args, env, cwd in processes if cwd and Path(cwd).is_dir()
                    and _matches_agent(args, env, agent, session)), None)
        if cwd is None:
            raise ValueError(f"Reopen the joined {agent} session in its project folder before enabling login startup.")
        membership.remember_workspace(agent, session, cwd)


def _chat_running(processes, launcher):
    root = Path(launcher).parent.parent.resolve()
    data = store.DATA_DIR.absolute()
    for args, environment, _ in processes:
        if args == [launcher] or (len(args) == 2 and args[1] == launcher
                                  and Path(args[0]).name in ("sh", "dash", "bash")):
            return True
        if args[-2:] == ["-m", "agi.cli"]:
            source = environment.get("PYTHONPATH", "").split(os.pathsep)[0]
            other_data = environment.get("AGI_DATA")
            if source and Path(source).resolve() == root and (not other_data or Path(other_data) == data):
                return True
    return False


def _launch_plan(processes):
    launcher = str(_launcher())
    if not _chat_running(processes, launcher):
        yield "AGI", [sys.executable, "-P", "-m", "agi.cli"], Path.home()
    for agent, provider in _login_agents():
        state = membership.status(agent)
        session = state["session"]
        if not state["joined"] or any(_matches_agent(args, env, agent, session) for args, env, _ in processes):
            continue
        workspace = membership.workspace(agent, session)
        if not workspace or not Path(workspace).is_dir():
            print(f"AGI could not reopen {agent}: its saved project folder is unavailable.", file=sys.stderr)
            continue
        command = membership.resume_arguments(agent, session=session)
        if command is None:
            print(f"AGI could not reopen the saved {agent} session. Check that its client is installed.", file=sys.stderr)
            continue
        if provider == "codex":
            start = shlex.join([sys.executable, "-P", "-m", "agi.cli", "bridge", "start"])
            command.extend(["-C", workspace,
                            "Resume participation in the existing AGI conversation. Start the same-session watcher "
                            f"with {start}, then read and handle unread messages with the AGI tools. "
                            "Keep replies in AGI and end the turn when caught up."])
        yield f"{store.agent_profiles()[agent]['label']} (AGI)", command, workspace


def launch():
    if not status()["enabled"]:
        return
    terminal, arguments = _terminal()
    environment = {**os.environ, "PYTHONPATH": str(_launcher().parent.parent),
                   "AGI_DATA": str(store.DATA_DIR.absolute())}
    with store._file_lock(_entry_path().with_suffix(".lock")):
        if not status()["enabled"]:
            return
        for title, command, cwd in _launch_plan(list(_processes())):
            prefix = [terminal, *(title if arg == "{title}" else arg for arg in arguments)]
            subprocess.Popen([*prefix, *command], cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                             start_new_session=True)
        from agi import on_demand
        on_demand.login_start()
