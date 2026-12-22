"""Import of the canonical record (a source transcript) and its handover files.

The original bytes are hashed and stored untouched. Line-ending normalisation is
the only transformation offered, it is opt-in, and when used the normalised copy
is stored as a separate object with its own hash, linked to the original.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .storage import LabDB, ObjectStore, get_verified
from .util import iso_now, sha256_bytes

TURN_PATTERNS = [
    # "**Human:** text" / "Human: text" / "### Assistant" style speaker lines
    re.compile(r"^\s*(?:#{1,6}\s*)?\**\s*(?P<speaker>[A-Z][\w .'-]{0,40}?)\s*\**\s*:\s*\**\s*(?P<rest>.*)$"),
]


def import_source(db: LabDB, objects: ObjectStore, path: str | Path, *, kind: str, source_uri: str | None = None,
                  normalise_line_endings: bool = False, derived_from: str | None = None) -> dict:
    path = Path(path)
    original = path.read_bytes()
    digest = sha256_bytes(original)
    key = f"canonical_source/{digest}/original{path.suffix}"
    objects.put(key, original)
    stored_key, stored_digest, normalisation = key, digest, "none"
    if normalise_line_endings:
        normalised = original.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        if normalised != original:
            stored_digest = sha256_bytes(normalised)
            stored_key = f"canonical_source/{digest}/normalised-lf{path.suffix}"
            objects.put(stored_key, normalised)
            normalisation = "line_endings_crlf_to_lf"
    manifest = {
        "source_sha256": digest,
        "kind": kind,
        "source_uri": source_uri or path.resolve().as_uri(),
        "file_name": path.name,
        "byte_length": len(original),
        "original_object_key": key,
        "working_object_key": stored_key,
        "working_sha256": stored_digest,
        "normalisation": normalisation,
        "derived_from_sha256": derived_from,
        "ingested_at": iso_now(),
        "note": "Original bytes preserved. Corrections are annotations, never edits.",
    }
    return db.record_source({
        "source_sha256": digest,
        "kind": kind,
        "source_uri": manifest["source_uri"],
        "object_key": stored_key,
        "byte_length": len(original),
        "normalisation": normalisation,
        "stored_sha256": stored_digest,
        "derived_from_sha256": derived_from,
        "manifest": manifest,
    })


def write_manifest_file(db: LabDB, out: str | Path) -> dict:
    """Write source_manifest.json listing every imported source."""
    sources = [s["manifest"] for s in db.list_sources()]
    doc = {"generated_at": iso_now(), "sources": sources}
    Path(out).write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return doc


def source_text(db: LabDB, objects: ObjectStore, sha: str) -> str:
    row = db.get_source(sha)
    if row is None:
        raise KeyError(sha)
    return get_verified(objects, row["object_key"], row["stored_sha256"]).decode("utf-8", errors="replace")


def split_turns(text: str) -> list[dict]:
    """Best-effort turn segmentation for display and citation (turn ids are 1-based).

    Segmentation is a view over the verbatim text. Each turn keeps its exact
    character span so a citation can always be checked against the original.
    """
    turns: list[dict] = []
    offset = 0
    current: dict | None = None
    for line in text.splitlines(keepends=True):
        m = TURN_PATTERNS[0].match(line.rstrip("\n"))
        is_speaker = bool(m) and len(line) < 4000 and m.group("speaker").strip().lower() not in ("note", "http", "https")
        if is_speaker:
            if current:
                current["end"] = offset
                turns.append(current)
            current = {"turn": len(turns) + 1, "speaker": m.group("speaker").strip(), "start": offset}
        elif current is None:
            current = {"turn": 1, "speaker": "(preamble)", "start": offset}
        offset += len(line)
    if current:
        current["end"] = offset
        turns.append(current)
    for t in turns:
        t["text"] = text[t["start"]:t["end"]]
    return turns
