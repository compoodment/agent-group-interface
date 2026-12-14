"""Run one hosted test group, with a shorter plan for ordinary prose-only changes."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

GROUPS = ("ui", "core")
DOC_CHECKS = {"test_help_docs.py", "test_portability.py", "test_dev_packages.py",
              "test_installation.py", "test_wording.py", "test_hosted_checks.py"}


def partition(files):
    groups = {name: [] for name in GROUPS}
    for path in files:
        # The drive-stall tests balance the two jobs on both baseline runs.
        ui = path.name.startswith("test_ui") and path.name != "test_ui_drive_stall.py"
        groups["ui" if ui else "core"].append(path)
    assigned = groups["ui"] + groups["core"]
    if not all(groups.values()) or len(set(assigned)) != len(assigned) or set(assigned) != set(files):
        raise ValueError("Expected two nonempty groups covering each test file exactly once")
    return groups


def prose_only(paths):
    # Exclude packaged topics, release notes, workflow files and unfamiliar paths.
    return bool(paths) and all(re.fullmatch(
        rb"(?:README|CONTRIBUTING|CODE_OF_CONDUCT|SECURITY|docs/[A-Za-z0-9_-]+)\.md", path)
                               for path in paths)


def changed(base):
    if not re.fullmatch("[0-9a-f]{40}", base) or not base.strip("0"):
        return []
    # Read modes as well as paths. Additions, deletions, renames and type changes can affect packaged files.
    diff = subprocess.run(["git", "diff", "--no-renames", "--raw", "-z", base, "HEAD", "--"],
                          stdout=subprocess.PIPE)
    if diff.returncode or not diff.stdout.endswith(b"\0"):
        return []
    records = diff.stdout[:-1].split(b"\0")
    if len(records) % 2:
        return []
    paths = []
    entries = iter(records)
    for metadata, path in zip(entries, entries):
        if not re.fullmatch(rb":100644 100644 [0-9a-f]+ [0-9a-f]+ M", metadata):
            return []
        paths.append(path)
    return paths


def command(path):
    if path.name == "test_ui.py":
        return [sys.executable, "-I", str(path), "--functional"]
    isolated = path.name.startswith("test_ui") and path.name != "test_ui_state.py"
    return [sys.executable, *(["-I"] if isolated else []), str(path), "-q"]


def run(group, base, *, event=""):
    files = sorted(Path("tests").glob("test_*.py"))
    selected = partition(files)[group]
    shorter = (event in ("push", "pull_request") and prose_only(changed(base))
               and DOC_CHECKS <= {path.name for path in files})
    print("Hosted check plan:", "documentation only" if shorter else "full", flush=True)
    failed = False
    for path in selected:
        if shorter and path.name not in DOC_CHECKS:
            print("Skipped for prose-only change:", path, flush=True)
            continue
        print("Running", path, flush=True)
        if subprocess.run(command(path)).returncode:
            print(f"::error file={path}::Test suite failed", flush=True)
            failed = True
    if group == "core" and not shorter:
        if subprocess.run([sys.executable, "tests/terminal_probe.py", "bin/agi"]).returncode:
            failed = True
    return int(failed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", choices=GROUPS)
    sys.exit(run(parser.parse_args().group, os.environ.get("CHECK_BASE", ""),
                 event=os.environ.get("GITHUB_EVENT_NAME", "")))
