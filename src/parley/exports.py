"""Audit bundle export.

A bundle is a gzipped tar containing everything needed to audit an experiment:
the experiment row, runs with their resolved configs, every event row as JSONL,
every payload object, scores, submissions, memory items, annotations, operator
actions, source manifests, the code commit and a manifest of SHA-256 hashes.
Private evaluation material is left out unless explicitly included.
"""

from __future__ import annotations

import io
import json
import platform
import tarfile

from . import PROTOCOL_VERSION, __version__
from .build import build_info
from .storage import LabDB, ObjectStore, get_verified
from .util import canonical_json, iso_now, sha256_bytes


def code_commit() -> str | None:
    from .build import build_info

    return build_info()["commit"]


def build_bundle(db: LabDB, objects: ObjectStore, experiment_ref: str, *, include_private: bool = False) -> bytes:
    exp = db.get_experiment(experiment_ref)
    if exp is None:
        raise KeyError(experiment_ref)
    eid = exp["experiment_id"]
    visibility = ("experiment", "operator", "evaluation_private") if include_private else ("experiment", "operator")
    runs = db.list_runs(eid)
    events = db.list_events(experiment_id=eid, visibility=visibility)
    files: dict[str, bytes] = {}

    def jsonl(rows: list[dict]) -> bytes:
        return b"".join(canonical_json(r) + b"\n" for r in rows)

    files["experiment.json"] = canonical_json(exp)
    files["runs.jsonl"] = jsonl(runs)
    files["events.jsonl"] = jsonl(events)
    scores = db.list_scores(experiment_id=eid)
    if not include_private:
        # A score row names its run; with the blind submission id beside it, the bundle would
        # carry the very mapping the evaluation_private events exist to hold back.
        scores = [{**s, "evidence": {k: v for k, v in (s.get("evidence") or {}).items() if k != "submission_id"}}
                  for s in scores]
    files["scores.jsonl"] = jsonl(scores)
    files["annotations.jsonl"] = jsonl(db.list_annotations(experiment_id=eid))
    files["operator_actions.jsonl"] = jsonl(db.list_actions())
    files["sources.jsonl"] = jsonl([s["manifest"] for s in db.list_sources()])
    mem_rows = db.query("SELECT * FROM memory_items WHERE CAST(experiment_id AS text) = ? ORDER BY scope, memory_version",
                        (eid,))
    files["memory_items.jsonl"] = jsonl(mem_rows)
    problems = []
    for e in events:
        try:
            files[f"objects/{e['payload_object_key']}"] = get_verified(objects, e["payload_object_key"], e["payload_sha256"])
        except Exception as exc:  # noqa: BLE001
            problems.append(f"event {e['event_id']}: {exc}")
    for m in mem_rows:
        try:
            files[f"objects/{m['content_object_key']}"] = get_verified(objects, m["content_object_key"], m["content_sha256"])
        except Exception as exc:  # noqa: BLE001
            problems.append(f"memory {m['memory_id']}: {exc}")
    if include_private:
        subs = db.list_submissions(eid)
        files["submissions.jsonl"] = jsonl(subs)
        for s in subs:
            files[f"objects/{s['payload_object_key']}"] = get_verified(objects, s["payload_object_key"], s["payload_sha256"])

    manifest = {
        "bundle_format": "parley-audit-v1",
        "experiment": exp["slug"],
        "experiment_id": eid,
        "protocol_version": PROTOCOL_VERSION,
        "package_version": __version__,
        "code_commit": code_commit(),
        "build": build_info(),
        "python": platform.python_version(),
        "exported_at": iso_now(),
        "include_private": include_private,
        "integrity_problems": problems,
        "files": {name: sha256_bytes(data) for name, data in sorted(files.items())},
    }
    files["MANIFEST.json"] = json.dumps(manifest, indent=2, sort_keys=True).encode()

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(name=f"{exp['slug']}/{name}")
            info.size = len(data)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def verify_bundle(data: bytes) -> list[str]:
    """Check every file in a bundle against its manifest hash. Empty list means intact."""
    problems = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        members = {m.name.split("/", 1)[1]: m for m in tar.getmembers() if m.isfile()}
        manifest = json.loads(tar.extractfile(members["MANIFEST.json"]).read())
        for name, digest in manifest["files"].items():
            if name not in members:
                problems.append(f"missing {name}")
                continue
            if sha256_bytes(tar.extractfile(members[name]).read()) != digest:
                problems.append(f"hash mismatch {name}")
    return problems + manifest.get("integrity_problems", [])
