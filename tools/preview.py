"""Publish only the tested main commit. Existing tags and published assets are never edited."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agi.release_assets import PROJECT, VERSION
from tools.build_dev import build
from tools.make_installer import installer


def gh(*args):
    return subprocess.check_output(["gh", *args], cwd=ROOT, text=True, timeout=120).strip()


def eligible(tag, commit, main, releases, today):
    match = VERSION.fullmatch(tag.removeprefix("v"))
    if not tag.startswith("v") or not match or not match[5] or commit != main:
        return False
    for release in releases:
        name = release["tag_name"]
        if name == tag:
            return False
        if ".dev." in name and (release["draft"] or release["published_at"][:10] >= today
                                or release["target_commitish"] == commit):
            return False
    return True


def publish(package, commit):
    tag = "v" + package.name.removeprefix("agent-group-interface-").removesuffix(".tar.gz")
    repo = f"repos/{PROJECT}"
    pages = json.loads(gh("api", "--paginate", "--slurp", f"{repo}/releases?per_page=100"))
    main = gh("api", f"{repo}/git/ref/heads/main", "--jq", ".object.sha")
    today = datetime.now(timezone.utc).date().isoformat()
    if not eligible(tag, commit, main, (row for page in pages for row in page), today):
        print("Skipping Preview. Check main, existing Previews and unfinished drafts.")
        return
    script = package.parent / "install.sh"
    script.write_text(installer(package))
    subprocess.run(["sh", script, "--dry-run"], check=True, timeout=15)
    sums = package.parent / "SHA256SUMS"
    sums.write_text("".join(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
                            for path in (package, script)))
    # Reserve the exact ref atomically. A conflicting tag stops the run before any release is created.
    gh("api", "--method", "POST", f"{repo}/git/refs", "-f", f"ref=refs/tags/{tag}", "-f", f"sha={commit}")
    print(gh("release", "create", tag, "--repo", PROJECT, "--verify-tag", "--target", commit,
             "--prerelease", "--latest=false", "--title", f"Preview {tag}", "--notes",
             f"Development build from {commit}. Back up your chat before trying it.\n\n" + sums.read_text(),
             str(package), str(script), str(sums)))
    with tempfile.TemporaryDirectory(dir=package.parent) as downloaded:
        gh("release", "download", tag, "--repo", PROJECT, "--dir", downloaded)
        for path in (package, script, sums):
            if (Path(downloaded) / path.name).read_bytes() != path.read_bytes():
                raise ValueError(f"Published {path.name} differs from tested file.")


def main():
    if (os.getenv("GITHUB_REPOSITORY") != PROJECT or os.getenv("GITHUB_EVENT_NAME") != "schedule"
            or os.getenv("GITHUB_REF") != "refs/heads/main"):
        raise SystemExit("Only the scheduled main workflow can publish a Preview.")
    commit = os.environ["GITHUB_SHA"]
    if subprocess.check_output(["git", "-C", ROOT, "rev-parse", "HEAD"], text=True).strip() != commit:
        raise SystemExit("The checkout changed after testing.")
    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as folder:
        publish(build(ROOT, commit, Path(folder)), commit)


if __name__ == "__main__":
    main()
