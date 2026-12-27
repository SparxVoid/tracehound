"""Stage: Python source module -> model of states, events and invariants.

One focused LLM call per attempt: the numbered source goes in, a JSON model
comes out. Every model item must cite the source lines it was derived from;
citations are validated (line ranges exist, optional quotes are verbatim)
and validation failures are fed back to the model for correction, up to
``max_attempts``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from .llm import LLMError, LLMClient, extract_json

MAX_ATTEMPTS = 3

SYSTEM_PROMPT = """\
You are the modeling stage of a bug finder for concurrent and stateful Python code.
You receive one Python module with each line prefixed "L<n>:" (1-based).
Return ONLY a JSON object (no prose, no markdown fences) with exactly these keys:

{
  "states":     [ {"name": str, "description": str,
                   "citations": [ {"start_line": int, "end_line": int, "quote": str|null} ]} ],
  "events":     [ ... same shape ... ],
  "invariants": [ ... same shape ... ],
  "notes": str
}

Definitions:
- states:     mutable state the module tracks (variables, dicts, sets, flags, counters).
- events:     actions/transitions the code performs (method calls, message handling,
              thread/lock operations, sends, retries, acknowledgements).
- invariants: properties that should hold at all times, phrased as checkable
              conditions (safety properties the model checker should verify).

Rules:
- Every item MUST have at least one citation: real line numbers from the L-numbering.
- "quote", when present, must be copied verbatim from within the cited range.
- Do not invent behavior that is not in the code. If something is ambiguous,
  cite what you see and mention the ambiguity in "notes".
- Keep descriptions to one or two sentences.
"""

_USER_TEMPLATE = """\
Model this Python module ({source_name}).

{numbered_source}

Return ONLY the JSON object described in the system message.
"""

_FEEDBACK_TEMPLATE = """\
Your previous reply failed validation. Fix exactly these problems and
return ONLY the corrected JSON object:

{problems}
"""


class ModelValidationError(Exception):
    """Raised when the model stage exhausts its attempts."""

    def __init__(self, problems: list[str], last_reply: str | None) -> None:
        self.problems = problems
        self.last_reply = last_reply
        super().__init__("model validation failed: " + "; ".join(problems))


@dataclass
class Citation:
    start_line: int
    end_line: int
    quote: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"start_line": self.start_line, "end_line": self.end_line, "quote": self.quote}


@dataclass
class ModelItem:
    kind: str  # "state" | "event" | "invariant"
    name: str
    description: str
    citations: list[Citation] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "name": self.name,
            "description": self.description,
            "citations": [c.to_dict() for c in self.citations],
        }

    @classmethod
    def from_dict(cls, kind: str, raw: Any) -> "ModelItem":
        if not isinstance(raw, dict):
            raise ValueError(f"{kind} item must be an object, got {type(raw).__name__}")
        name = raw.get("name")
        description = raw.get("description")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{kind} item missing non-empty 'name'")
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"{kind} item '{name.strip()}' missing non-empty 'description'")
        citations_raw = raw.get("citations")
        if not isinstance(citations_raw, list) or not citations_raw:
            raise ValueError(f"{kind} item '{name.strip()}' needs a non-empty 'citations' list")
        citations = []
        for i, c in enumerate(citations_raw):
            if not isinstance(c, dict):
                raise ValueError(f"{kind} item '{name.strip()}' citation #{i} must be an object")
            start, end = c.get("start_line"), c.get("end_line")
            if not isinstance(start, int) or not isinstance(end, int):
                raise ValueError(
                    f"{kind} item '{name.strip()}' citation #{i}: "
                    "start_line/end_line must be integers"
                )
            quote = c.get("quote")
            if quote is not None and not isinstance(quote, str):
                raise ValueError(f"{kind} item '{name.strip()}' citation #{i}: quote must be string or null")
            citations.append(Citation(start_line=start, end_line=end, quote=quote))
        return cls(kind=kind, name=name.strip(), description=description.strip(), citations=citations)


@dataclass
class StateModel:
    states: list[ModelItem] = field(default_factory=list)
    events: list[ModelItem] = field(default_factory=list)
    invariants: list[ModelItem] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "states": [s.to_dict() for s in self.states],
            "events": [e.to_dict() for e in self.events],
            "invariants": [i.to_dict() for i in self.invariants],
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "StateModel":
        if not isinstance(raw, dict):
            raise ValueError(f"model must be a JSON object, got {type(raw).__name__}")
        model = cls()
        for kind in ("states", "events", "invariants"):
            items = raw.get(kind, [])
            if not isinstance(items, list):
                raise ValueError(f"'{kind}' must be a list")
            setattr(model, kind, [ModelItem.from_dict(kind[:-1], item) for item in items])
        notes = raw.get("notes", "")
        model.notes = notes if isinstance(notes, str) else ""
        return model

    def all_items(self) -> list[ModelItem]:
        return [*self.states, *self.events, *self.invariants]


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _numbered_source(source: str) -> tuple[str, list[str]]:
    lines = source.splitlines()
    numbered = "\n".join(f"L{i}: {line}" for i, line in enumerate(lines, start=1))
    return numbered, lines


def _validate(model: StateModel, lines: list[str]) -> list[str]:
    """Return a list of validation problems (empty when valid)."""
    problems: list[str] = []
    n = len(lines)
    if n == 0:
        problems.append("source module is empty")
        return problems
    for item in model.all_items():
        for c in item.citations:
            where = f"{item.kind} '{item.name}'"
            if c.start_line < 1 or c.end_line < c.start_line or c.end_line > n:
                problems.append(
                    f"{where}: citation lines {c.start_line}-{c.end_line} out of range (module has {n} lines)"
                )
                continue
            if c.quote:
                cited = "\n".join(lines[c.start_line - 1 : c.end_line])
                if _normalize_ws(c.quote) not in _normalize_ws(cited):
                    problems.append(
                        f"{where}: quote does not appear verbatim in lines {c.start_line}-{c.end_line}"
                    )
    return problems


def build_model(
    client: LLMClient,
    source: str,
    source_name: str = "<module>",
    *,
    max_attempts: int = MAX_ATTEMPTS,
) -> StateModel:
    """Run the model stage: source in, validated StateModel out.

    Raises ``ModelValidationError`` when every attempt fails validation, and
    lets ``LLMError`` propagate for transport-level failures.
    """
    numbered, lines = _numbered_source(source)
    messages: list[dict[str, str]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": _USER_TEMPLATE.format(source_name=source_name, numbered_source=numbered)},
    ]
    last_reply: str | None = None
    problems: list[str] = []
    for attempt in range(1, max_attempts + 1):
        reply = client.chat(messages, temperature=0.0)
        last_reply = reply
        try:
            parsed = extract_json(reply)
            model = StateModel.from_dict(parsed)
        except (LLMError, ValueError, json.JSONDecodeError) as exc:
            problems = [f"reply was not a valid model JSON object: {exc}"]
        else:
            problems = _validate(model, lines)
            if not problems:
                return model
        if attempt < max_attempts:
            messages = [
                *messages,
                {"role": "assistant", "content": reply},
                {"role": "user", "content": _FEEDBACK_TEMPLATE.format(problems="\n".join(f"- {p}" for p in problems))},
            ]
    raise ModelValidationError(problems, last_reply)
