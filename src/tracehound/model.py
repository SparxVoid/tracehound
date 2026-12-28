"""Stage: Python source module -> model of states, events and invariants.

One focused LLM call per attempt: the numbered source goes in, a JSON model
comes out. Every model item must cite the source lines it was derived from;
citations are validated (line ranges exist, optional quotes are verbatim)
and validation failures are fed back to the model for correction, up to
``max_attempts``.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .llm import LLMError, LLMClient, extract_json

MAX_ATTEMPTS = 3

SYSTEM_PROMPT = """\
You are the modeling stage of a bug finder for concurrent and stateful Python code.
You receive one Python module with each line prefixed "L<n>:" (1-based).
Return ONLY a JSON object (no prose, no markdown fences) with exactly these keys:

{
  "states":     [ {"name": str, "description": str,
                   "citations": [ {"start_line": int, "end_line": int, "quote": str|null, "file": "source"|"requirements"} ]} ],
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
- Citations may carry "file": "requirements" to point at the requirements
  file (when one is provided); without it, lines refer to the module source.
- Invariants MUST cite an explicit requirement: a docstring line of the
  module or a line of the requirements file. Citing ordinary code lines is
  not a requirement — do not invent invariants that no requirement text
  supports.
- Do not model the same property twice: if two requirements state the same
  property (even in different words), merge them into ONE invariant that
  cites both requirement lines.
- Statements about what callers or the environment do — preconditions
  ("X is only called with Y"), timing allowances ("acks may be delayed
  arbitrarily"), external behavior — are assumptions, not requirements the
  code guarantees. Never state them as invariants; describe them in the
  affected event's description or in "notes" instead.
- An "eventually X" (liveness) claim is not a safety invariant: never state
  one as an invariant that must hold in an arbitrary state ("every message
  is eventually acked" does NOT mean "every message is acked at every
  moment"). If a requirement is an "eventually" claim, either phrase it as
  the safety property "done or still pending" (a disjunction — at any
  state, each work item is done or still pending) or record it in "notes"
  as not checked; do not force it into a completion requirement.
- Do not invent behavior that is not in the code. If something is ambiguous,
  cite what you see and mention the ambiguity in "notes".
- Keep descriptions to one or two sentences.
"""

_USER_TEMPLATE = """\
Model this Python module ({source_name}).

{numbered_source}
{requirements_section}
Return ONLY the JSON object described in the system message.
"""

_REQUIREMENTS_SECTION = """\

The module has a requirements file ({requirements_name}). Explicit
requirements live there. Numbered lines of the requirements file:

{numbered_requirements}

Cite invariant requirements from these lines with "file": "requirements".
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
    file: str = ""  # "" = module source; "requirements" = requirements file

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "start_line": self.start_line,
            "end_line": self.end_line,
            "quote": self.quote,
        }
        if self.file:
            d["file"] = self.file
        return d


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
            file_ref = c.get("file", "")
            if file_ref not in ("", "source", "requirements"):
                raise ValueError(
                    f"{kind} item '{name.strip()}' citation #{i}: file must be 'source' or 'requirements'"
                )
            if file_ref == "source":
                file_ref = ""
            citations.append(Citation(start_line=start, end_line=end, quote=quote, file=file_ref))
        return cls(kind=kind, name=name.strip(), description=description.strip(), citations=citations)


@dataclass
class StateModel:
    states: list[ModelItem] = field(default_factory=list)
    events: list[ModelItem] = field(default_factory=list)
    invariants: list[ModelItem] = field(default_factory=list)
    notes: str = ""
    # Merge bookkeeping (fix: logically identical invariants are merged):
    # kept invariant name -> names merged into it. Empty when nothing was
    # merged.
    merged: dict[str, list[str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "states": [s.to_dict() for s in self.states],
            "events": [e.to_dict() for e in self.events],
            "invariants": [i.to_dict() for i in self.invariants],
            "notes": self.notes,
        }
        if self.merged:
            d["merged"] = {k: list(v) for k, v in self.merged.items()}
        return d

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
        merged_raw = raw.get("merged")
        if isinstance(merged_raw, dict):
            for kept, dropped in merged_raw.items():
                if isinstance(kept, str) and isinstance(dropped, list):
                    model.merged[kept] = [str(n) for n in dropped if isinstance(n, str)]
        return model

    def all_items(self) -> list[ModelItem]:
        return [*self.states, *self.events, *self.invariants]


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _numbered_source(source: str) -> tuple[str, list[str]]:
    lines = source.splitlines()
    numbered = "\n".join(f"L{i}: {line}" for i, line in enumerate(lines, start=1))
    return numbered, lines


def _validate(
    model: StateModel,
    lines: list[str],
    doc_ranges: list[tuple[int, int]],
    req_lines: list[str],
) -> list[str]:
    """Return a list of validation problems (empty when valid)."""
    problems: list[str] = []
    n = len(lines)
    if n == 0:
        problems.append("source module is empty")
        return problems
    for item in model.all_items():
        for c in item.citations:
            where = f"{item.kind} '{item.name}'"
            if c.file == "requirements":
                pool, label = req_lines, "requirements file"
            else:
                pool, label = lines, "module"
            if c.start_line < 1 or c.end_line < c.start_line or c.end_line > len(pool):
                problems.append(
                    f"{where}: citation lines {c.start_line}-{c.end_line} out of range "
                    f"({label} has {len(pool)} lines)"
                )
                continue
            if c.quote:
                cited = "\n".join(pool[c.start_line - 1 : c.end_line])
                if _normalize_ws(c.quote) not in _normalize_ws(cited):
                    problems.append(
                        f"{where}: quote does not appear verbatim in lines {c.start_line}-{c.end_line}"
                    )
            if item.kind == "invariant" and c.file != "requirements":
                # An invariant is only as good as its requirement: the cited
                # lines must be a docstring, not ordinary code.
                if not _overlaps_any(c.start_line, c.end_line, doc_ranges):
                    problems.append(
                        f"{where}: invariant citations must be an explicit requirement — "
                        f"a docstring line of the module or a line of the requirements file "
                        f"(citation {c.start_line}-{c.end_line} is neither)"
                    )
    return problems


def build_model(
    client: LLMClient,
    source: str,
    source_name: str = "<module>",
    *,
    requirements_text: str | None = None,
    requirements_name: str = "REQUIREMENTS",
    max_attempts: int = MAX_ATTEMPTS,
) -> StateModel:
    """Run the model stage: source in, validated StateModel out.

    ``requirements_text`` is the content of a requirements file found next to
    the module (see :func:`find_requirements_file`); invariant citations may
    point at it with ``"file": "requirements"``.

    Raises ``ModelValidationError`` when every attempt fails validation, and
    lets ``LLMError`` propagate for transport-level failures.
    """
    numbered, lines = _numbered_source(source)
    doc_ranges = _docstring_ranges(source)
    req_lines = requirements_text.splitlines() if requirements_text else []
    if requirements_text:
        numbered_req = "\n".join(f"R{i}: {line}" for i, line in enumerate(req_lines, start=1))
        requirements_section = _REQUIREMENTS_SECTION.format(
            requirements_name=requirements_name, numbered_requirements=numbered_req
        )
    else:
        requirements_section = ""
    messages: list[dict[str, str]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": _USER_TEMPLATE.format(
                source_name=source_name,
                numbered_source=numbered,
                requirements_section=requirements_section,
            ),
        },
    ]
    last_reply: str | None = None
    problems: list[str] = []
    for attempt in range(1, max_attempts + 1):
        reply = client.chat(messages, temperature=0.0, purpose="model")
        last_reply = reply
        try:
            parsed = extract_json(reply)
            model = StateModel.from_dict(parsed)
        except (LLMError, ValueError, json.JSONDecodeError) as exc:
            problems = [f"reply was not a valid model JSON object: {exc}"]
        else:
            problems = _validate(model, lines, doc_ranges, req_lines)
            if not problems:
                # Merge logically identical invariants before returning
                # (structural pass always; one small LLM call when two or
                # more distinct invariants remain).
                return merge_invariants(client, model)
        if attempt < max_attempts:
            messages = [
                *messages,
                {"role": "assistant", "content": reply},
                {"role": "user", "content": _FEEDBACK_TEMPLATE.format(problems="\n".join(f"- {p}" for p in problems))},
            ]
    raise ModelValidationError(problems, last_reply)


# --- merging logically identical invariants ----------------------------------
#
# The model sometimes states the same property twice under different names.
# Two merges run, in order:
#   1. structural — identical normalized descriptions merge with no LLM call;
#   2. semantic — when two or more distinct invariants remain, ONE small LLM
#      call proposes groups of logically identical invariants (it must group
#      them explicitly; a failed or malformed call keeps everything).
# Merged invariants keep the first member's name and union the citations.

_MERGE_SYSTEM = """\
You are the deduplication stage of a bug-finding pipeline. You receive a
list of candidate invariants (name + description) for one Python module.
Some may state the same property in different words.

Identify groups of invariants that are LOGICALLY IDENTICAL — the same
property, possibly rephrased (e.g. "X never exceeds N" and "X is bounded
by N"). Invariants stating different properties are NOT identical, even
when they look similar: do not merge them.

Return ONLY a JSON object: {"merge": [[name, name], ...]} — one array per
group of identical invariants (each group with at least two names). Use
{"merge": []} when no two invariants are logically identical.
"""

_MERGE_USER = """\
Invariants:
{listing}

Return ONLY the JSON object.
"""


def _norm_desc(text: str) -> str:
    """Normalized description key: case- and punctuation-insensitive."""
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _union_citations(primary: ModelItem, other: ModelItem) -> None:
    seen = {(c.start_line, c.end_line, c.file) for c in primary.citations}
    for c in other.citations:
        key = (c.start_line, c.end_line, c.file)
        if key not in seen:
            primary.citations.append(c)
            seen.add(key)


def _structural_merge(
    invariants: list[ModelItem],
) -> tuple[list[ModelItem], dict[str, list[str]]]:
    kept: list[ModelItem] = []
    merged: dict[str, list[str]] = {}
    by_key: dict[str, ModelItem] = {}
    for inv in invariants:
        key = _norm_desc(inv.description)
        primary = by_key.get(key)
        if primary is not None:
            _union_citations(primary, inv)
            merged.setdefault(primary.name, []).append(inv.name)
        else:
            by_key[key] = inv
            kept.append(inv)
    return kept, merged


def _semantic_merge(
    client: LLMClient,
    invariants: list[ModelItem],
    merged: dict[str, list[str]],
) -> tuple[list[ModelItem], dict[str, list[str]]]:
    """One small LLM call groups logically identical invariants. Fail-safe:
    transport failures, malformed replies and unknown names never merge
    anything and never raise — merging problems must not break the stage."""
    if len(invariants) < 2:
        return invariants, merged
    listing = "\n".join(f"- {i.name}: {i.description}" for i in invariants)
    messages = [
        {"role": "system", "content": _MERGE_SYSTEM},
        {"role": "user", "content": _MERGE_USER.format(listing=listing)},
    ]
    try:
        reply = client.chat(messages, temperature=0.0, purpose="merge")
        payload = extract_json(reply)
    except (LLMError, ValueError):
        return invariants, merged
    if not isinstance(payload, dict):
        return invariants, merged
    groups = payload.get("merge")
    if not isinstance(groups, list):
        return invariants, merged
    by_name = {i.name: i for i in invariants}
    dropped: set[str] = set()
    for group in groups:
        if not isinstance(group, list) or len(group) < 2:
            continue
        members = [
            n for n in group
            if isinstance(n, str) and n in by_name and n not in dropped
        ]
        if len(members) < 2:
            continue
        primary = by_name[members[0]]
        for other_name in members[1:]:
            other = by_name[other_name]
            _union_citations(primary, other)
            dropped.add(other_name)
            merged.setdefault(primary.name, []).append(other_name)
    if dropped:
        invariants = [i for i in invariants if i.name not in dropped]
    return invariants, merged


def merge_invariants(client: LLMClient, model: StateModel) -> StateModel:
    """Merge logically identical invariants in place; returns the model.
    ``model.merged`` records kept name -> merged-away names."""
    kept, merged = _structural_merge(model.invariants)
    kept, merged = _semantic_merge(client, kept, merged)
    model.invariants = kept
    model.merged = merged
    return model


# --- invariant grounding verification ---------------------------------------
#
# An invariant is only worth reporting when an explicit requirement supports
# it. Two independent checks run per invariant:
#   1. structural — the cited lines exist and are a docstring (or a line of
#      the requirements file), never ordinary code;
#   2. adversarial — a separate, small LLM call tries to REJECT the claim
#      that the quoted text states the property. Only an explicit
#      "accept" grounds the invariant; anything else (rejection, malformed
#      reply, failed call) leaves it ungrounded, so an unverified invariant
#      can never be reported as confirmed.

_VERIFY_SYSTEM = """\
You are the adversarial requirement checker of a bug-finding tool.
You receive one claimed invariant of a Python module and the exact text
quoted from the module (or its requirements file) as its purported
justification.

Your job is to REJECT the claim that the quoted text states the invariant
as an explicit requirement. Try to reject: the quote may describe different
behavior, an implementation detail, or a side effect; it may be too vague;
it may even contradict the invariant. Accept only when the quote truly
states the property as a requirement — and be conservative: doubt means
reject.

Return ONLY a JSON object: {"verdict": "accept" or "reject", "reason": "<one sentence>"}
"""

_VERIFY_USER = """\
Claimed invariant: {name} — {description}

Quoted requirement text:
{quoted}

Try to reject the claim. Return ONLY the JSON object.
"""

_REQUIREMENT_FILE_NAMES = ("REQUIREMENTS.md", "REQUIREMENTS.txt")


@dataclass
class InvariantCheck:
    """Grounding verdict for one modeled invariant."""

    name: str
    grounded: bool
    verdict: str  # "accepted" | "rejected" | "invalid_citation" | "unavailable"
    reason: str
    cited_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "grounded": self.grounded,
            "verdict": self.verdict,
            "reason": self.reason,
            "cited_text": self.cited_text,
        }


def _overlaps_any(start: int, end: int, ranges: list[tuple[int, int]]) -> bool:
    return any(not (end < r_start or start > r_end) for r_start, r_end in ranges)


def _docstring_ranges(source: str) -> list[tuple[int, int]]:
    """Line ranges (1-based, inclusive) of module/class/function docstrings."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    ranges: list[tuple[int, int]] = []
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        body = getattr(node, "body", None)
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            stmt = body[0]
            if stmt.end_lineno is not None:
                ranges.append((stmt.lineno, stmt.end_lineno))
    return ranges


def find_requirements_file(source_dir: Path) -> Path | None:
    """Return the requirements file next to the module, if one exists."""
    for name in _REQUIREMENT_FILE_NAMES:
        candidate = source_dir / name
        if candidate.is_file():
            return candidate
    return None


def verify_invariants(
    client: LLMClient,
    model: StateModel,
    source_text: str,
    requirements_text: str | None = None,
) -> list[InvariantCheck]:
    """Check every modeled invariant against its cited requirement.

    One small adversarial LLM call per invariant. Never raises for a
    verification failure: an invariant whose grounding cannot be established
    comes back ``grounded=False`` (verdict "unavailable"), so downstream
    stages must report it as an observation, never as a confirmed bug.
    """
    lines = source_text.splitlines()
    req_lines = requirements_text.splitlines() if requirements_text else []
    doc_ranges = _docstring_ranges(source_text)
    return [_verify_one(client, inv, lines, req_lines, doc_ranges) for inv in model.invariants]


def _verify_one(
    client: LLMClient,
    inv: "ModelItem",
    lines: list[str],
    req_lines: list[str],
    doc_ranges: list[tuple[int, int]],
) -> InvariantCheck:
    quoted_parts: list[str] = []
    structural_reason = ""
    for c in inv.citations:
        if c.file == "requirements":
            pool = req_lines
        else:
            pool = lines
        if c.start_line < 1 or c.end_line < c.start_line or c.end_line > len(pool):
            structural_reason = (
                f"cited lines {c.start_line}-{c.end_line} are out of range"
            )
            continue
        if c.file != "requirements" and not _overlaps_any(c.start_line, c.end_line, doc_ranges):
            structural_reason = (
                f"cited lines {c.start_line}-{c.end_line} are not a docstring or the "
                "requirements file — ordinary code is not an explicit requirement"
            )
            continue
        quoted_parts.append("\n".join(pool[c.start_line - 1 : c.end_line]))
    if not quoted_parts:
        return InvariantCheck(
            name=inv.name,
            grounded=False,
            verdict="invalid_citation",
            reason=structural_reason or "invariant has no citations",
        )
    quoted = "\n".join(quoted_parts)
    messages = [
        {"role": "system", "content": _VERIFY_SYSTEM},
        {"role": "user", "content": _VERIFY_USER.format(name=inv.name, description=inv.description, quoted=quoted)},
    ]
    try:
        reply = client.chat(messages, temperature=0.0, purpose=f"verify:{inv.name}")
        payload = extract_json(reply)
    except (LLMError, ValueError) as exc:
        return InvariantCheck(
            name=inv.name,
            grounded=False,
            verdict="unavailable",
            reason=f"verification call failed: {exc}",
            cited_text=quoted,
        )
    if not isinstance(payload, dict):
        return InvariantCheck(
            name=inv.name,
            grounded=False,
            verdict="unavailable",
            reason="verification reply was not a JSON object",
            cited_text=quoted,
        )
    verdict = str(payload.get("verdict", "")).strip().lower()
    reason = str(payload.get("reason", "")).strip() or "(no reason given)"
    if verdict == "accept":
        return InvariantCheck(
            name=inv.name, grounded=True, verdict="accepted", reason=reason, cited_text=quoted
        )
    return InvariantCheck(
        name=inv.name,
        grounded=False,
        verdict="rejected" if verdict == "reject" else "unavailable",
        reason=reason if verdict == "reject" else f"verification reply had verdict {verdict!r}",
        cited_text=quoted,
    )
