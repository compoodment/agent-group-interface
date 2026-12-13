#!/usr/bin/env python3
"""Print the versioned AGI installer for one reviewed release archive."""

import argparse
import hashlib
from pathlib import Path
import re
import tarfile


ARCHIVE = re.compile(r"agent-group-interface-(\d+\.\d+\.\d+(?:-alpha\.\d+)?(?:\.dev\.\d+)?)\.tar\.gz")
DOWNLOAD = "https://github.com/compoodment/agent-group-interface/releases/download"


def installer(archive):
    filename = archive.name
    match = ARCHIVE.fullmatch(filename)
    if not match:
        raise ValueError("Expected the versioned AGI release archive.")
    version = match[1]
    directory = filename.removesuffix(".tar.gz")
    with tarfile.open(archive, "r:gz") as package:
        entry = package.getmember(f"{directory}/VERSION")
        if not entry.isreg() or entry.size > 64:
            raise ValueError("The AGI release archive has an invalid VERSION file.")
        with package.extractfile(entry) as stream:
            if stream.read().decode("ascii").strip() != version:
                raise ValueError("The AGI archive VERSION differs from its filename.")
        commit = ""
        if ".dev." in version:
            marker = package.getmember(f"{directory}/BUILD_COMMIT")
            if not marker.isreg() or marker.size != 41:
                raise ValueError("Invalid Preview commit marker.")
            commit = package.extractfile(marker).read().decode("ascii").strip()
            if not re.fullmatch("[0-9a-f]{40}", commit):
                raise ValueError("Invalid Preview commit.")
    with archive.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    return f"""#!/bin/sh
# Install AGI {version} for this user.
set -eu

for command in curl sha256sum tar python3; do
    if ! command -v "$command" >/dev/null 2>&1; then
        printf 'AGI installation needs %s.\\n' "$command" >&2
        exit 1
    fi
done
if ! python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'; then
    printf 'AGI needs Python 3.11 or newer.\\n' >&2
    exit 1
fi

printf 'AGI %s %s\\nSHA-256 %s\\n' '{version}' '{commit}' '{checksum}'
if [ "$#" -eq 1 ] && [ "$1" = --dry-run ]; then
    printf 'Checks the archive and installs user commands in ~/.local/bin. No changes made.\\n'
    exit 0
fi
scratch=$(mktemp -d "${{TMPDIR:-/tmp}}/agi-install.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
trap 'exit 1' HUP INT TERM
printf 'Downloading AGI %s…\\n' '{version}'
curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \\
    --max-time 120 --retry 2 --output "$scratch/{filename}" '{DOWNLOAD}/v{version}/{filename}'
(
    cd "$scratch"
    printf '%s  %s\\n' '{checksum}' '{filename}' | sha256sum -c -
)
tar -xzf "$scratch/{filename}" -C "$scratch" --no-same-owner --no-same-permissions
"$scratch/{directory}/bin/agi" install "$@"
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    try:
        print(installer(args.archive), end="")
    except (OSError, KeyError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"Could not make AGI installer: {error}\n")


if __name__ == "__main__":
    main()
