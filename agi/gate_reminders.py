"""Exact-commit checks for the configured projects' local integration gates (agi.projects)."""

from functools import lru_cache
import re
import subprocess

from agi import projects


FULL_COMMIT = re.compile(r"[0-9a-f]{40}")


def display_name(project):
    return projects.label(project)


def project_id(label):
    """The stored id for a project's id or label, ignoring case."""
    found = projects.find(label)
    if found is None:
        raise ValueError(f"Project must be {projects.names()}")
    return found.id


def configured_project(project):
    found = projects.find(project)
    if found is None or found.id != project:
        raise ValueError(f"Project must be {projects.names()}")
    return project


def _repository(project):
    configured_project(project)
    repo = projects.find(project).repo
    if not repo.is_dir():
        raise ValueError(f"The local {display_name(project)} repository is unavailable")
    return repo


def validate_target_format(project, commit):
    """Journal data must be readable even on a machine without these projects."""
    if not isinstance(project, str) or not projects.ID.fullmatch(project):
        raise ValueError("Invalid recorded project id")
    if not isinstance(commit, str) or FULL_COMMIT.fullmatch(commit) is None:
        raise ValueError("Commit must be a full 40-character lowercase SHA-1")
    return project, commit


def validate_commit(project, commit):
    """Require a full, lowercase SHA-1 naming a commit in the selected local repository."""
    project, commit = validate_target_format(project, commit)
    repo = _repository(project)
    try:
        result = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--end-of-options",
                                 f"{commit}^{{commit}}"], capture_output=True, text=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f"Commit is not available in the local {display_name(project)} repository") from error
    if result.stdout.strip() != commit:
        raise ValueError("Commit must identify the exact full revision")
    return commit


def main_head(project):
    """Read the loose main ref cheaply and let Git handle alternate ref storage."""
    repo = _repository(project)
    try:
        with (projects.common_dir(repo) / "refs/heads/main").open("rb") as ref:   # a linked worktree too
            direct = ref.read(64).strip().decode("ascii")
    except (OSError, UnicodeError, ValueError):
        direct = ""
    if FULL_COMMIT.fullmatch(direct):
        return direct
    try:
        result = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "refs/heads/main^{commit}"],
                                capture_output=True, text=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise OSError(f"Could not read {display_name(project)} main") from error
    head = result.stdout.strip()
    if FULL_COMMIT.fullmatch(head) is None:
        raise OSError(f"Invalid {display_name(project)} main revision")
    return head


def is_ancestor(project, commit, head):
    """Whether the exact candidate commit is reachable from the captured main head."""
    repo = _repository(project)
    if FULL_COMMIT.fullmatch(commit) is None or FULL_COMMIT.fullmatch(head) is None:
        raise ValueError("Commit and main head must be full SHA-1 revisions")
    return _is_ancestor(repo, commit, head)


@lru_cache(maxsize=128)
def _is_ancestor(repo, commit, head):
    try:
        result = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, head],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        raise OSError(f"Could not check main history in {repo.name}") from error
    if result.returncode in (0, 1):
        return result.returncode == 0
    raise OSError(f"Could not check main history in {repo.name}")
