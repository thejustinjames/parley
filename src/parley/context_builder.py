"""Builds exactly what each model sees, and nothing else.

Every piece of context is a `ContextItem` tagged with its namespace. The builder
refuses anything from `evaluation_private` or `operator_notes`, so hidden gold
answers and private operator notes cannot reach an answering agent by accident.
The full built context is returned for logging, so "what did agent B see before
answering?" always has an exact answer.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import AGENT_VISIBLE_NAMESPACES, Namespace, swarm_plan_json_schema
from .prompts import PHASE_INSTRUCTIONS, PROMPT_VERSION, quarantine, system_prompt, task_block
from .util import sha256_json


class ContextLeakError(RuntimeError):
    pass


@dataclass(frozen=True)
class ContextItem:
    namespace: Namespace
    kind: str  # material | memory | peer | own | critique | facilitator | annotation
    label: str
    text: str
    ref: str | None = None  # event id, source ref or memory id


@dataclass
class BuiltContext:
    system: str
    messages: list[dict]
    items: list[dict]
    flags: list[str] = field(default_factory=list)

    @property
    def sha256(self) -> str:
        return sha256_json({"system": self.system, "messages": self.messages})

    def record(self) -> dict:
        return {
            "prompt_version": PROMPT_VERSION,
            "system": self.system,
            "messages": self.messages,
            "items": self.items,
            "quarantine_flags": self.flags,
            "context_sha256": self.sha256,
        }


ALLOWED_KINDS_BY_PHASE = {
    # Phase 0 is blind: no peer, critique or synthesis material of any kind.
    "initial": {"material", "memory", "facilitator", "annotation"},
    "critique": {"material", "memory", "facilitator", "annotation", "peer", "own"},
    "revision": {"material", "memory", "facilitator", "annotation", "own", "critique"},
    "synthesis": {"material", "memory", "facilitator", "annotation", "peer", "finding", "subtask"},
    # Swarm phases. The coordinator sees the blind first answers; a worker sees its part and,
    # from the second wave, the findings on every part.
    "decomposition": {"material", "memory", "facilitator", "annotation", "peer"},
    "work": {"material", "memory", "facilitator", "annotation", "subtask", "finding"},
}

# Phases whose reply follows a contract other than the agent output.
SCHEMA_BY_PHASE = {"decomposition": swarm_plan_json_schema}

SECTION_TITLES = {
    "material": "Evidence material",
    "memory": "Memory handover (derived by earlier sessions; may contain errors; not original speech)",
    "annotation": "Human annotations (written by the human operator; not part of the original record)",
    "facilitator": "Facilitator notes (written by the human operator during this run)",
    "own": "Your current answer",
    "peer": "Other participants (anonymised)",
    "critique": "Critiques raised this round (anonymised)",
    "subtask": "Your part",
    "finding": "Findings on the parts of the task (anonymised)",
}


def build_context(task: dict, phase: str, items: list[ContextItem]) -> BuiltContext:
    if phase not in ALLOWED_KINDS_BY_PHASE:
        raise ValueError(f"no context rules for phase {phase!r}")
    allowed = ALLOWED_KINDS_BY_PHASE[phase]
    flags: list[str] = []
    sections: dict[str, list[str]] = {}
    item_records = []
    for item in items:
        if item.namespace not in AGENT_VISIBLE_NAMESPACES:
            raise ContextLeakError(f"{item.namespace} content may not enter an agent context ({item.label})")
        if item.kind not in allowed:
            raise ContextLeakError(f"{item.kind!r} content is not permitted in phase {phase!r} ({item.label})")
        if item.kind in ("peer", "critique", "own", "finding"):
            body = item.text  # already quarantined by render_peer
        else:
            q = quarantine(item.text, item.label)
            body = q.text
            flags += [f"{item.label}:{f}" for f in q.flags]
        sections.setdefault(item.kind, []).append(body)
        item_records.append({"namespace": str(item.namespace), "kind": item.kind, "label": item.label,
                             "ref": item.ref})

    parts = [task_block(task)]
    for kind in ("material", "memory", "annotation", "facilitator", "own", "peer", "critique", "finding", "subtask"):
        if kind in sections:
            parts += ["", f"## {SECTION_TITLES[kind]}", *sections[kind]]
    parts += ["", "## Instruction", PHASE_INSTRUCTIONS[phase]]
    return BuiltContext(
        system=system_prompt(SCHEMA_BY_PHASE[phase]() if phase in SCHEMA_BY_PHASE else None),
        messages=[{"role": "user", "content": "\n".join(parts)}],
        items=item_records,
        flags=flags,
    )
