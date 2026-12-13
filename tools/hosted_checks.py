"""Run one hosted test group. Evaluate a narrower documentation check without skipping tests."""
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
    diff = subprocess.run(["git", "diff", "--no-renames", "--name-only", "-z", base, "HEAD", "--"],
                          stdout=subprocess.PIPE)
    return diff.stdout.rstrip(b"\0").split(b"\0") if diff.returncode == 0 else []


def command(path):
    if path.name == "test_ui.py":
        return [sys.executable, "-I", str(path), "--functional"]
    isolated = path.name.startswith("test_ui") and path.name != "test_ui_state.py"
    return [sys.executable, *(["-I"] if isolated else []), str(path), "-q"]


def run(group, base):
    files = sorted(Path("tests").glob("test_*.py"))
    selected = partition(files)[group]
    shadow = prose_only(changed(base))
    print("Documentation-only candidate:", shadow, flush=True)
    failed = False
    for path in selected:
        if shadow and path.name not in DOC_CHECKS:
            print("Would omit", path, flush=True)
        print("Running", path, flush=True)
        if subprocess.run(command(path)).returncode:
            print(f"::error file={path}::Test suite failed", flush=True)
            failed = True
    if group == "core":
        if shadow:
            print("Would omit terminal probe", flush=True)
        if subprocess.run([sys.executable, "tests/terminal_probe.py", "bin/agi"]).returncode:
            failed = True
    return int(failed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", choices=GROUPS)
    sys.exit(run(parser.parse_args().group, os.environ.get("CHECK_BASE", "")))
