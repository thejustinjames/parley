"""API keys entered from the console.

Write-only: a key can be set, replaced or removed, never read back through the API. The
console sees whether it is set, where it came from, a short fingerprint (the first 8 hex
characters of its SHA-256, enough to tell two keys apart and useless to an attacker) and
when it changed. Keys live in var/secrets.env (mode 0600, git-ignored), are loaded into
the process environment at start-up, and never enter configs, prompts, events or bundles.
The process environment wins over the file, so a deployment's secret store stays in charge.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from .util import iso_now

SECRETS_FILE = Path(os.environ.get("PARLEY_SECRETS_FILE", "var/secrets.env"))
META_FILE = SECRETS_FILE.with_suffix(".meta.json")
NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")
ALLOWED_SUFFIXES = ("_API_KEY", "_KEY", "_TOKEN")
KNOWN = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "SPARK_API_KEY", "BOSGAME_LLAMA_API_KEY")
_FROM_FILE: set[str] = set()


class SecretError(ValueError):
    pass


def _read() -> dict[str, str]:
    out = {}
    try:
        for line in SECRETS_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v
    except OSError:
        pass
    return out


def _meta() -> dict:
    try:
        return json.loads(META_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(values: dict[str, str], meta: dict) -> None:
    SECRETS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = SECRETS_FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("# Written by the Parley console. Do not commit.\n")
        for k in sorted(values):
            fh.write(f"{k}={values[k]}\n")
    os.replace(tmp, SECRETS_FILE)
    os.chmod(SECRETS_FILE, 0o600)
    META_FILE.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:8]


def load_into_env() -> None:
    for k, v in _read().items():
        if k not in os.environ:
            os.environ[k] = v
            _FROM_FILE.add(k)


def check_name(name: str) -> None:
    if not NAME_RE.match(name) or not (name in KNOWN or name.endswith(ALLOWED_SUFFIXES)):
        raise SecretError("key names are upper case and end in _API_KEY, _KEY or _TOKEN")
    if name.startswith("PARLEY_"):
        raise SecretError("PARLEY_ settings are not managed here")


def set_secret(name: str, value: str) -> dict:
    check_name(name)
    value = value.strip()
    if not value or any(c in value for c in "\r\n\0") or len(value) > 4096:
        raise SecretError("the key is empty, too long, or contains a line break")
    values = _read()
    values[name] = value
    meta = _meta()
    meta[name] = {"fingerprint": fingerprint(value), "updated_at": iso_now()}
    _write(values, meta)
    if name in os.environ and name not in _FROM_FILE:
        # The deployment's own environment wins, as at start-up: stored, but not in use.
        return {"name": name, **meta[name], "in_use": False,
                "note": f"{name} is set in the process environment, which takes precedence"}
    os.environ[name] = value
    _FROM_FILE.add(name)
    return {"name": name, **meta[name], "in_use": True}


def delete_secret(name: str) -> None:
    check_name(name)
    values, meta = _read(), _meta()
    if name not in values:
        raise SecretError(f"{name} is not stored here (it may come from the process environment)")
    values.pop(name)
    meta.pop(name, None)
    _write(values, meta)
    if name in _FROM_FILE:
        os.environ.pop(name, None)
        _FROM_FILE.discard(name)


def status(names: list[str]) -> list[dict]:
    meta, stored = _meta(), _read()
    out = []
    for n in sorted(set(names) | set(KNOWN) | set(stored)):
        v = os.environ.get(n)
        source = None
        if v is not None:
            source = "console" if n in _FROM_FILE or (n in stored and stored[n] == v) else "environment"
        out.append({"name": n, "set": v is not None, "source": source,
                    "fingerprint": fingerprint(v) if v else None,
                    "updated_at": meta.get(n, {}).get("updated_at") if source == "console" else None})
    return out
