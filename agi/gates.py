"""Local integration observations shared with the Artlab gate (version 1)."""

from contextlib import suppress
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import uuid

from agi import gate_reminders


GATE_STATUS_HISTORY = 12
GATE_STATUS_RECORD_LIMIT = 64 * 1024
RUN_ID = re.compile(r"[0-9a-f]{32}")
CANDIDATE = re.compile(r"[0-9a-f]{40,64}")
ACTIVE = {
    "waiting": "Starting",
    "rebasing": "Preparing",
    "mini_requested": "Mini requested",
    "checking_local": "Local checks",
    "checking_laptop": "Laptop checks",
    "merging": "Merging",
}
FINISHED = ("integrated", "failed")
LAPTOP = "Laptop"                               # the shared Windows laptop's row, beside the projects (T16084)
LAPTOP_ACTIVE = ("waiting", "running")          # a laptop check queued for the slot, and one holding it
LAPTOP_OUTCOMES = ("passed", "failed", "busy")  # a laptop check's own words, never the gate's "integrated"
SHOWN_TEXT = 60


def _boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def _process_start(pid):
    # Field 22 is the process start tick. The name before it may contain parentheses.
    return int(Path(f"/proc/{pid}/stat").read_text().rpartition(") ")[2].split()[19])


def _read_status(path):
    if not RUN_ID.fullmatch(path.stem) or not path.is_file():
        return None
    with path.open("rb") as record:
        data = record.read(GATE_STATUS_RECORD_LIMIT + 1)
    if len(data) <= GATE_STATUS_RECORD_LIMIT:
        return json.loads(data)


class GateStatus:
    """Publish a local observation without taking part in the gate's decisions."""

    def __init__(self, common, branch):
        self.directory = common / 'gate-status'
        self.record = None
        self.warned = False
        try:
            run_id = uuid.uuid4().hex
            boot_id = _boot_id()
            process_started = _process_start(os.getpid())
        except (OSError, ValueError, IndexError) as error:
            self.warn(error)
            return
        now = time.time()
        self.path = self.directory / f'{run_id}.json'
        self.record = dict(version=1, run_id=run_id, pid=os.getpid(), boot_id=boot_id,
                           process_started=process_started, state='waiting', branch=branch,
                           candidate=None, started_at=now, updated_at=now)

    def warn(self, error):
        if not self.warned:
            self.warned = True
            with suppress(OSError, ValueError):
                print(f'AGI gate status: {error}', file=sys.stderr)

    def __enter__(self):
        self.update('waiting')
        return self

    def __exit__(self, exc_type, _exc, _traceback):
        if self.record is None:
            return
        if exc_type is not None and self.record['state'] != 'integrated':
            self.update('failed')
        try:
            self.prune()
        except OSError as error:
            self.warn(error)

    def update(self, state, *, candidate=None):
        if self.record is None:
            return
        self.record.update(state=state, updated_at=time.time())
        if candidate is not None:
            self.record['candidate'] = candidate
        temporary = None
        try:
            self.directory.mkdir(mode=0o700, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.directory,
                                             prefix='.gate-', delete=False) as output:
                temporary = Path(output.name)
                json.dump(self.record, output)
            os.replace(temporary, self.path)
            temporary = None
        except OSError as error:
            self.warn(error)
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)

    def prune(self):
        completed = []
        for path in self.directory.glob('*.json'):
            try:
                record = _read_status(path)
                if (isinstance(record, dict) and record.get('version') == 1
                        and record.get('run_id') == path.stem
                        and record.get('state') in ('integrated', 'failed')):
                    completed.append((path.stat().st_mtime_ns, path))
            except (FileNotFoundError, ValueError, RecursionError):
                continue
        for _, path in sorted(completed, reverse=True)[GATE_STATUS_HISTORY:]:
            path.unlink(missing_ok=True)


def _status_records(directory):
    for path in directory.glob("*.json"):
        try:
            record = _read_status(path)
        except (OSError, ValueError, RecursionError):
            continue
        if (isinstance(record, dict) and record.get("version") == 1
                and record.get("run_id") == path.stem and isinstance(record.get("branch"), str)
                and isinstance(record.get("state"), str)):
            yield record


def _status_is_live(record, boot_id, active=ACTIVE):
    pid = record.get("pid")
    if (boot_id is None or record.get("boot_id") != boot_id or record["state"] not in active
            or type(pid) is not int or pid <= 0):
        return False
    try:
        return record.get("process_started") == _process_start(pid)
    except (OSError, ValueError, IndexError):
        return False


def _live_status(directory, boot_id, active=ACTIVE):
    return [record for record in _status_records(directory) if _status_is_live(record, boot_id, active)]


def _projects(main):
    yield "AGI", main / ".git", "agi-integration.lock"
    for project, root in gate_reminders.REPOSITORIES.items():
        if project != "AGI" and root is not None:
            yield gate_reminders.display_name(project), root / ".git", f"{project.lower()}-integration.lock"


def recent(main):
    """Read current and retained finished gate receipts without acquiring any locks."""
    try:
        boot_id = _boot_id()
    except OSError:
        boot_id = None
    result = []
    for project, common, _ in _projects(main):
        for record in _status_records(common / "gate-status"):
            state = record["state"]
            live = _status_is_live(record, boot_id)
            started, updated = record.get("started_at"), record.get("updated_at")
            candidate = record.get("candidate")
            # a run that ends before it starts is no receipt for either view (Codex, #11283)
            if ((not live and state not in FINISHED)
                    or any(type(value) not in (int, float) or not 0 <= value <= 253402300799
                           for value in (started, updated))
                    or started > updated):
                continue
            if not (isinstance(candidate, str) and CANDIDATE.fullmatch(candidate)):
                candidate = None            # the outcome still counts for /gates; /todo needs a commit to name one
            result.append(dict(project=project, state=state, branch=record["branch"], candidate=candidate,
                               started_at=started, updated_at=updated, live=live, run_id=record["run_id"]))
    return sorted(result, key=lambda row: (row["updated_at"], row["run_id"]), reverse=True)


def _lock_holder(path, locks):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    for line in locks:
        fields = line.split()
        if fields[1:4] != ["FLOCK", "ADVISORY", "WRITE"] or len(fields) < 6:
            continue
        major, minor, inode = fields[5].split(":")
        if (int(major, 16), int(minor, 16), int(inode)) == (
                os.major(stat.st_dev), os.minor(stat.st_dev), stat.st_ino):
            return int(fields[4])
    return None


def receipts(main):
    """The recent finished runs for the Gates board, newest first, at most GATE_STATUS_HISTORY per project: the
    finished rows of recent(), the one reader of gate records (T9729), then the laptop's latest check, whose outcome
    is passed, failed or busy and says nothing about main."""
    result, kept = [], {}
    for row in recent(main):
        if row["live"] or row["state"] not in FINISHED:
            continue
        if kept.setdefault(row["project"], 0) >= GATE_STATUS_HISTORY:
            continue
        kept[row["project"]] += 1
        result.append(dict(project=row["project"], id=row["run_id"], outcome=row["state"], branch=row["branch"],
                           commit=row["candidate"], finished_at=row["updated_at"],
                           duration=row["updated_at"] - row["started_at"]))
    for label, common, _ in _projects(main):
        if label == "Artlab" and (laptop := _laptop_last(common)):
            result.append(laptop)
    return result


def _shown(value):
    """A record's text for the screen: printable and short, or nothing."""
    return value[:SHOWN_TEXT] if isinstance(value, str) and value.isprintable() else ""


def _moment(value):
    return float(value) if type(value) in (int, float) and 0 <= value <= 253402300799 else None


def _laptop_started(record):
    """When this check took the laptop's lock: `running_at`, which bin/check sets at the waiting-to-running step
    (updated_at is that same moment while a record is running; started_at is only when it queued)."""
    return _moment(record.get("running_at")) or _moment(record.get("updated_at")) or _moment(record.get("started_at")) or 0


def _laptop_row(common, boot_id):
    """The laptop's row from the live `bin/check --host laptop` records in <repo>/.git/laptop-status. They are written
    by the check's own process and read here without a lock: "running" means wsl-check.sh holds the laptop's lock,
    "waiting" that a check is queued for it. In a handoff the older check may still be finishing its record while the
    next one holds the lock, so the row shows the running record that took the lock last; the queue counts only
    waiting records. Detail is (branch, filter, agent, since); nothing running reads Idle."""
    records = _live_status(common / "laptop-status", boot_id, LAPTOP_ACTIVE)
    running = [record for record in records if record["state"] == "running"]
    active = max(running, key=lambda record: (_laptop_started(record), record["run_id"]), default=None)
    detail, stage = (), "Idle"
    if active is not None:
        detail = (_shown(active["branch"]), _shown(active.get("filter")), _shown(active.get("agent")),
                  _laptop_started(active) or None)
        stage = "Running"
    queued = tuple(sorted(_shown(record["branch"]) for record in records if record["state"] == "waiting"))
    return (LAPTOP, stage, detail, queued)


def _laptop_last(common):
    """The latest finished laptop check, shaped like a gate receipt, or None."""
    best = None
    for record in _status_records(common / "laptop-status"):
        started, updated = _moment(record.get("running_at") or record.get("started_at")), _moment(record.get("updated_at"))
        if (record["state"] != "finished" or record.get("outcome") not in LAPTOP_OUTCOMES
                or started is None or updated is None or started > updated):
            continue
        candidate = record.get("candidate")
        run = dict(project=LAPTOP, id=record["run_id"], outcome=record["outcome"], branch=_shown(record["branch"]),
                   commit=candidate if isinstance(candidate, str) and CANDIDATE.fullmatch(candidate) else None,
                   finished_at=updated, duration=updated - started)
        if best is None or (run["finished_at"], run["id"]) > (best["finished_at"], best["id"]):
            best = run
    return best

def snapshot(main):
    """Read the actual lock holder and live waiting requests without acquiring any locks."""
    try:
        boot_id = _boot_id()
        locks = Path("/proc/locks").read_text().splitlines()
    except OSError:
        return None
    result = []
    for label, common, lock in _projects(main):
        if not common.is_dir():
            continue
        records = _live_status(common / "gate-status", boot_id)
        try:
            holder = _lock_holder(common / lock, locks)
        except OSError:
            result.append((label, "Status unavailable", (), ()))
            continue
        active = next((record for record in records if record["pid"] == holder), None)
        if active is not None:
            sha = active.get("candidate")
            revision = sha[:7] if isinstance(sha, str) and CANDIDATE.fullmatch(sha) else ""
            detail = (active["branch"], revision)
            stage = ACTIVE[active["state"]]
        else:
            stage = "Lock held" if holder is not None else "Idle"
            detail = ()
        queued = tuple(sorted(record["branch"] for record in records
                              if record["state"] == "waiting" and record["pid"] != holder))
        result.append((label, stage, detail, queued))
        if label == "Artlab":               # the laptop runs Artlab's checks, so its records live in Artlab's repo
            result.append(_laptop_row(common, boot_id))
    return tuple(result)
