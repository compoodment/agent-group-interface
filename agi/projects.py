"""The projects this machine integrates and the runners that check them (T23801, T23802; settled in T23838 point 2,
#24390, #24392), from one machine-local setting, AGI_PROJECTS. Nothing here names a project, a runner or a machine.

    {"projects": [{"id": "AGI", "label": "AGI", "repo": "/path/to/repo", "runners": ["laptop"]}],
     "runners": [{"id": "laptop", "label": "Laptop", "status": "/path/to/status-directory"}]}

A project's `id` is stored in reminder events and never changes; `label` is what people read. `runners` lists, in
order, the runners that check it; a runner's records name the project they checked. `lock` (optional) is the file
name of the project's integration lock in its common Git directory, by default `<id lowercased>-integration.lock`.
Paths are this machine's: they live in launch settings, never in the chat folder, so a restored chat opens nothing.
Unset, there are no projects: no merge board and no exact-commit reminders."""

from dataclasses import dataclass
from functools import lru_cache
import json
import os
from pathlib import Path
import re


ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,39}")


@dataclass(frozen=True)
class Runner:
    id: str
    label: str
    status: Path


@dataclass(frozen=True)
class Project:
    id: str
    label: str
    repo: Path
    lock: str
    runners: tuple

    def common(self):
        """The repository's common Git directory: `.git`, or where a linked worktree's `.git` file points."""
        return common_dir(self.repo)


def common_dir(repo):
    git = Path(repo) / ".git"
    if not git.is_file():
        return git
    line = git.read_text(encoding="utf-8").strip()
    if not line.startswith("gitdir: "):
        raise ValueError(f"{git} isn't a Git link file")
    worktree = (git.parent / line[len("gitdir: "):]).resolve()
    commondir = worktree / "commondir"
    return (worktree / commondir.read_text(encoding="utf-8").strip()).resolve() if commondir.is_file() else worktree


def _text(entry, key, what):
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError(f"AGI_PROJECTS: each {what} needs a {key}")
    return value.strip()


def _path(entry, key, what):
    path = Path(_text(entry, key, what)).expanduser()
    if not path.is_absolute():
        raise ValueError(f"AGI_PROJECTS: a {what}'s {key} must be an absolute path")
    return path


def parse(raw):
    """(projects, runners) from the setting's text, each a dict by id; a mistake is refused whole, never half-read."""
    if not raw or not raw.strip():
        return {}, {}
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise ValueError(f"AGI_PROJECTS isn't valid JSON: {error}") from None
    if not isinstance(data, dict) or set(data) - {"projects", "runners"}:
        raise ValueError('AGI_PROJECTS must be an object with "projects" and "runners"')
    for key in ("projects", "runners"):                 # lists of objects, or refused before anything is read
        if not isinstance(data.get(key, []), list) or not all(isinstance(entry, dict) for entry in data.get(key, [])):
            raise ValueError(f'AGI_PROJECTS: "{key}" must be a list of objects')
    runners = {}
    for entry in data.get("runners", []):
        if not isinstance(entry, dict) or set(entry) - {"id", "label", "status"}:
            raise ValueError("AGI_PROJECTS: a runner has id, label and status")
        runner = Runner(_text(entry, "id", "runner"), _text(entry, "label", "runner"), _path(entry, "status", "runner"))
        if not ID.fullmatch(runner.id) or runner.id in runners:
            raise ValueError(f"AGI_PROJECTS: runner id {runner.id!r} is invalid or repeated")
        runners[runner.id] = runner
    projects = {}
    for entry in data.get("projects", []):
        if not isinstance(entry, dict) or set(entry) - {"id", "label", "repo", "lock", "runners"}:
            raise ValueError("AGI_PROJECTS: a project has id, label, repo, and optionally lock and runners")
        identity = _text(entry, "id", "project")
        if not ID.fullmatch(identity) or identity.casefold() in {key.casefold() for key in projects}:
            raise ValueError(f"AGI_PROJECTS: project id {identity!r} is invalid or repeated")
        listed = entry.get("runners", [])
        if (not isinstance(listed, list) or not all(isinstance(name, str) for name in listed)
                or any(name not in runners for name in listed) or len(set(listed)) != len(listed)):
            raise ValueError(f"AGI_PROJECTS: {identity} names a runner that isn't defined, or one twice")
        lock = entry.get("lock", f"{identity.lower()}-integration.lock")
        if not isinstance(lock, str) or not re.fullmatch(r"[A-Za-z0-9._-]+\.lock", lock):
            raise ValueError(f"AGI_PROJECTS: {identity}'s lock must be a plain file name ending in .lock")
        projects[identity] = Project(identity, _text(entry, "label", "project"), _path(entry, "repo", "project"),
                                     lock, tuple(listed))
    # find() matches an id or a label, so no project's names may be another's: a stored id must find its own
    # project (Codex, #24468). A project may use its id as its label.
    names = [{project.id.casefold(), project.label.casefold()} for project in projects.values()]
    if sum(len(own) for own in names) != len(set().union(*names)):
        raise ValueError("AGI_PROJECTS: a project's id or label is another project's id or label")
    labels = [project.label.casefold() for project in projects.values()] + [r.label.casefold() for r in runners.values()]
    if len(set(labels)) != len(labels):
        raise ValueError("AGI_PROJECTS: every project and runner needs its own label")
    return projects, runners


@lru_cache(maxsize=4)
def _load(raw):
    return parse(raw)


def load():
    return _load(os.environ.get("AGI_PROJECTS", ""))


def all_projects():
    """Every configured project, in the setting's order."""
    return tuple(load()[0].values())


def runners():
    return tuple(load()[1].values())


def find(name):
    """The project whose id or label is `name`, ignoring case, or None."""
    if isinstance(name, str):
        for project in all_projects():
            if name.casefold() in (project.id.casefold(), project.label.casefold()):
                return project
    return None


def label(project_id):
    """What people read for a stored project id; an id no longer configured shows as itself."""
    found = find(project_id)
    return found.label if found is not None else project_id


def names():
    """"AGI or Artlab" for a refusal: the configured labels, or that none are set up."""
    labels = [project.label for project in all_projects()]
    if not labels:
        return "a configured project (AGI_PROJECTS is unset)"
    return labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " or " + labels[-1]
