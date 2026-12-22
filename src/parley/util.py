"""Small shared helpers: hashing, canonical JSON, identifiers, clocks."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(obj: Any) -> bytes:
    """Deterministic JSON encoding used for every hashed payload.

    Sorted keys, no insignificant whitespace, UTF-8. Two payloads with the same
    content always hash the same, regardless of dict insertion order.
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode(
        "utf-8"
    )


def sha256_json(obj: Any) -> str:
    return sha256_bytes(canonical_json(obj))


def new_id() -> str:
    return str(uuid.uuid4())


def deterministic_id(*parts: str) -> str:
    """A UUIDv5 derived from the parts, for idempotent identifiers."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "parley:" + "|".join(parts)))


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso_now() -> str:
    return utcnow().isoformat()


def approx_tokens(text: str) -> int:
    """Rough token estimate (4 characters per token).

    Only used for context budgeting before a call. Billing and analysis use the
    provider-reported usage, never this estimate.
    """
    return max(1, len(text) // 4) if text else 0


# Token counts a route does not report (some queue workers report none) are estimated
# from the text so that budgets still apply. Characters divided by four, rounded up: a rough
# figure for English, recorded as an estimate and never presented as a measurement.
ESTIMATE_METHOD = "characters/4"


def estimate_tokens(text: str | None) -> int:
    return -(-len(text or "") // 4)
