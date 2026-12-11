"""Check published tags in the public repositories configured for release reminders."""

from functools import lru_cache
import json
import os
import re
import time
from urllib.parse import quote


from agi.release_assets import PROJECT


SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*")
POLL_SECONDS = 120
MAX_RESPONSE = 128 * 1024


@lru_cache(maxsize=64)
def _published(repo, tag, _interval):
    from urllib.request import Request, urlopen

    url = f"https://api.github.com/repos/{repo}/releases/tags/{quote(tag, safe='')}"
    request = Request(url, headers={"Accept": "application/vnd.github+json"})
    try:
        with urlopen(request, timeout=3) as response:
            payload = response.read(MAX_RESPONSE + 1)
        if len(payload) > MAX_RESPONSE:
            return False
        release = json.loads(payload)
    except (OSError, ValueError):
        return False
    return (isinstance(release, dict) and release.get("tag_name") == tag and release.get("draft") is False
            and isinstance(release.get("published_at"), str) and bool(release["published_at"]))


def published(project, tag):
    configured = json.loads(os.environ.get("AGI_RELEASE_REPOSITORIES", "{}"))
    if not isinstance(configured, dict) or any(
        not isinstance(repo, str) or not SLUG.fullmatch(repo) for repo in configured.values()
    ):
        raise ValueError("AGI_RELEASE_REPOSITORIES must map projects to GitHub owner/repository names")
    repo = configured.get(project, PROJECT if project == "AGI" else None)
    return bool(repo and _published(repo, tag, int(time.monotonic() // POLL_SECONDS)))
