"""Which build of the harness is running: package version and git commit.

A deploy script may write `_build.json` next to this file before the image is built, because
the image has no git. Elsewhere the commit is read from git, and `dirty` says whether the
working tree had uncommitted changes. The console shows the stamp; run_started events and
audit bundles record it.
"""

from __future__ import annotations

import functools
import json
import subprocess
from pathlib import Path

from . import PROTOCOL_VERSION, __version__

BUILD_FILE = Path(__file__).resolve().parent / "_build.json"


def _git(*args: str) -> str | None:
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True, check=True, timeout=5,
                              cwd=Path(__file__).resolve().parent).stdout.strip()
    except Exception:  # noqa: BLE001
        return None


@functools.lru_cache(maxsize=1)
def build_info() -> dict:
    info: dict = {"version": __version__, "protocol_version": PROTOCOL_VERSION,
                  "commit": None, "short": None, "committed_at": None, "dirty": None, "source": None}
    try:
        stamped = json.loads(BUILD_FILE.read_text())
        info.update({k: stamped.get(k) for k in ("commit", "committed_at", "dirty")})
        info["source"] = "build file"
    except (OSError, ValueError):
        commit = _git("rev-parse", "HEAD")
        if commit:
            status = _git("status", "--porcelain", "--untracked-files=no")
            info.update({"commit": commit, "committed_at": _git("show", "-s", "--format=%cI", "HEAD"),
                         "dirty": bool(status) if status is not None else None, "source": "git"})
    if info["commit"]:
        info["short"] = info["commit"][:7]
    return info


def build_label() -> str:
    b = build_info()
    label = f"v{b['version']}"
    if b["short"]:
        label += f" · {b['short']}" + ("+dirty" if b["dirty"] else "")
    return label
