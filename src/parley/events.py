"""Append-only event log.

Each event is a small row (who, when, what kind, lineage) plus a payload stored
as content-addressed bytes. The row carries the payload hash, so any alteration
of stored bytes is detectable on read. Corrections are new events that point at
the event they correct; nothing here edits or deletes.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from . import PROTOCOL_VERSION
from .models import Actor
from .storage import LabDB, ObjectStore, get_verified
from .util import canonical_json, new_id


@dataclass
class Event:
    row: dict
    payload: dict

    @property
    def event_id(self) -> str:
        return self.row["event_id"]

    @property
    def event_type(self) -> str:
        return self.row["event_type"]


class EventLog:
    def __init__(self, db: LabDB, objects: ObjectStore, experiment_slug: str):
        self.db = db
        self.objects = objects
        self.experiment_slug = experiment_slug

    def append(
        self,
        run_id: str,
        event_type: str,
        actor: Actor,
        payload: dict[str, Any],
        *,
        step_key: str | None = None,
        phase: str | None = None,
        round: int | None = None,
        parent_ids: list[str] | None = None,
        source_refs: list[str] | None = None,
        visibility: str = "experiment",
        metadata: dict | None = None,
        prompt_version: str = PROTOCOL_VERSION,
    ) -> Event:
        """Append an event. With a step_key, a repeated append returns the original event."""
        if step_key:
            existing = self.db.get_event_by_step(run_id, step_key)
            if existing:
                return Event(existing, self.read_payload(existing))
        event_id = new_id()
        key = f"runs/{self.experiment_slug}/{run_id}/events/{event_id}.json"
        data = canonical_json(payload)
        digest = self.objects.put(key, data)
        row = self.db.insert_event({
            "event_id": event_id,
            "run_id": run_id,
            "event_type": event_type,
            "step_key": step_key,
            "phase": phase,
            "round": round,
            "actor": actor.as_dict(),
            "parent_ids": parent_ids or [],
            "source_refs": source_refs or [],
            "visibility": visibility,
            "payload_object_key": key,
            "payload_sha256": digest,
            "prompt_version": prompt_version,
            "metadata": metadata or {},
        })
        if row["event_id"] != event_id:
            # Lost a race on the same step_key; the stored event wins. Our orphan
            # payload object stays in the store but is referenced by nothing.
            return Event(row, self.read_payload(row))
        return Event(row, payload)

    def read_payload(self, row: dict) -> dict:
        data = get_verified(self.objects, row["payload_object_key"], row["payload_sha256"])
        return json.loads(data)

    def get(self, event_id: str) -> Event | None:
        row = self.db.get_event(event_id)
        return Event(row, self.read_payload(row)) if row else None

    def by_step(self, run_id: str, step_key: str) -> Event | None:
        row = self.db.get_event_by_step(run_id, step_key)
        return Event(row, self.read_payload(row)) if row else None

    def list(self, run_id: str, *, event_type: str | None = None) -> list[Event]:
        rows = self.db.list_events(run_id=run_id)
        if event_type:
            rows = [r for r in rows if r["event_type"] == event_type]
        return [Event(r, self.read_payload(r)) for r in rows]

    def verify_run(self, run_id: str) -> list[str]:
        """Return a list of integrity problems for a run (empty when intact)."""
        problems = []
        rows = self.db.list_events(run_id=run_id)
        expected = 1
        for row in rows:
            if row["seq"] != expected:
                problems.append(f"seq gap: expected {expected}, found {row['seq']}")
                expected = row["seq"]
            expected += 1
            try:
                get_verified(self.objects, row["payload_object_key"], row["payload_sha256"])
            except Exception as exc:  # noqa: BLE001 - report every kind of failure
                problems.append(f"{row['event_id']}: {exc}")
        return problems
