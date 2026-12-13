"""Build a reproducible development archive from one committed AGI revision."""
import argparse
import gzip
import hashlib
import io
from pathlib import Path
import re
import subprocess
import tarfile


def preview_base(version):
    number = r"(?:0|[1-9][0-9]*)"
    match = re.fullmatch(rf"({number}\.{number})\.({number})(-alpha\.{number})?", version)
    if not match:
        raise ValueError("A development build needs a stable or numbered alpha base.")
    return version if match[3] else f"{match[1]}.{int(match[2]) + 1}"


def build(repo, commit, output):
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("Supply the full commit ID and a complete repository history.")
    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True, timeout=60).strip()

    if git("rev-parse", "--is-shallow-repository") != "false":
        raise ValueError("A development build needs a complete Git history.")
    number = int(git("rev-list", "--count", "--first-parent", commit))
    raw = subprocess.check_output(["git", "-C", repo, "archive", "--format=tar", commit, "--",
                                   "agi", "docs", "VERSION", "CHANGELOG.md", "README.md", "LICENSE",
                                   "bin/agi", "bin/agi-mcp", "bin/agi-mcp-ssh"], timeout=60)
    with tarfile.open(fileobj=io.BytesIO(raw)) as tree:
        if tree.pax_headers.get("comment") != commit:
            raise ValueError("The Git archive does not identify the selected commit.")
        base = tree.extractfile("VERSION").read().decode("ascii").strip()
        base = preview_base(base)
        prefix = f"agent-group-interface-{base}.dev.{number}"
        data = io.BytesIO()
        with gzip.GzipFile(fileobj=data, mode="wb", mtime=0) as compressed, \
                tarfile.open(fileobj=compressed, mode="w") as archive:
            def add(name, content, mode=0o644):
                member = tarfile.TarInfo(f"{prefix}/{name}")
                member.size, member.mode = len(content), mode
                archive.addfile(member, io.BytesIO(content))

            for item in tree:
                if item.isdir() or item.name == "VERSION":
                    continue
                if not item.isreg():
                    raise ValueError(f"Unexpected archive member {item.name}")
                add(item.name, tree.extractfile(item).read(), 0o755 if item.mode & 0o111 else 0o644)
            add("VERSION", f"{base}.dev.{number}\n".encode())
            add("BUILD_COMMIT", (commit + "\n").encode())
    target = output / f"{prefix}.tar.gz"
    with target.open("xb") as stream:
        stream.write(data.getbuffer())
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit")
    parser.add_argument("--output", type=Path, default=Path.cwd())
    args = parser.parse_args()
    path = build(Path(__file__).resolve().parents[1], args.commit, args.output)
    print(hashlib.sha256(path.read_bytes()).hexdigest(), path.name)
