"""Reads an issue from GitHub and downloads the project. Read-only: nothing is ever pushed or posted."""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

API = "https://api.github.com"
REF = re.compile(r"^(?:https?://(?:www\.)?github\.com/)?([\w.-]+)/([\w.-]+)(?:/issues/|#)(\d+)(?:[/?#].*)?$")


class GitHubError(Exception):
    pass


def parse_ref(ref: str) -> tuple[str, str, int]:
    m = REF.match(ref.strip())
    if not m or m[1].startswith("-") or {m[1], m[2]} & {".", ".."}:
        raise GitHubError("Use an issue link like https://github.com/owner/repo/issues/12, or owner/repo#12")
    return m[1], m[2], int(m[3])


def fetch_issue(owner: str, repo: str, number: int) -> str:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "issuefix"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    req = urllib.request.Request(f"{API}/repos/{owner}/{repo}/issues/{number}", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        why = {404: "not found, or private", 403: "refused, maybe the hourly limit", 429: "too many requests"}.get(e.code, "failed")
        raise GitHubError(f"GitHub issue {owner}/{repo}#{number}: {why} ({e.code})") from None
    except OSError as e:
        raise GitHubError(f"Couldn't reach GitHub: {getattr(e, 'reason', e)}") from None
    if "pull_request" in d:
        raise GitHubError(f"#{number} is a pull request, not an issue.")
    return f"{d['title']}\n\n{d.get('body') or ''}".strip()


def clone(owner: str, repo: str, dest: Path) -> Path:
    r = subprocess.run(["git", "clone", "--quiet", "--depth", "1", f"https://github.com/{owner}/{repo}.git", str(dest)],
                       capture_output=True, text=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if r.returncode:
        raise GitHubError(f"Couldn't download the project: {r.stderr.strip()}")
    return dest
