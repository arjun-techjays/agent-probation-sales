"""Shared value objects. Pure Python: no framework, SDK or database imports.

Every scope builds on these. Changing a field here is a contract change: say so in the change description.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

JsonValue = Any


# ---------------------------------------------------------------------------------------------------------------------
# Identity and permissions
# ---------------------------------------------------------------------------------------------------------------------


class Role(StrEnum):
    PROCESS_OWNER = "process_owner"  # draft, test and submit procedures for assigned teams
    REVIEWER = "reviewer"  # approve or reject procedure revisions and agent configurations (never their own)
    IT_ADMIN = "it_admin"  # assign roles, configure agents, activate approved configs, stop any agent in the tenant
    OPERATOR = "operator"  # stop and resume agents of assigned teams
    AUDITOR = "auditor"  # read aggregates and redacted run and change history only
    REQUESTER = "requester"  # an employee: submits manual runs to agents of their teams, reads their own reports


@dataclass(frozen=True)
class Actor:
    """A verified, signed-in member. Built server-side from the session, never from client-supplied fields."""

    org_id: str
    person: str  # lower-cased email
    roles: frozenset[Role]
    teams: frozenset[str]  # empty means none; "*" means every team

    def has(self, role: Role) -> bool:
        return role in self.roles

    def in_team(self, team: str) -> bool:
        return "*" in self.teams or team in self.teams


# ---------------------------------------------------------------------------------------------------------------------
# Procedures (company SOPs)
# ---------------------------------------------------------------------------------------------------------------------


class RevisionState(StrEnum):
    DRAFT = "draft"
    SUBMITTED = "submitted"  # awaiting an independent reviewer; any edit returns it to draft
    APPROVED = "approved"  # immutable, published version
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"  # was approved; every binding to it is disabled


class ProcedureStatus(StrEnum):
    ACTIVE = "active"
    RETIRED = "retired"  # no new assignments; existing approved bindings keep working


@dataclass(frozen=True)
class ArgRule:
    """How one argument of a tool call is limited. All given conditions must hold."""

    one_of: tuple[JsonValue, ...] | None = None  # exact allowed values
    prefix: str | None = None  # string must start with this
    max: int | None = None  # integer upper bound
    required: bool = False  # the call must carry this argument (with a value meeting the rule)
    fixed: JsonValue | None = None  # the runtime always sends this value; the model may not change it


@dataclass(frozen=True)
class ToolGrant:
    """One read-only Helios tool a procedure may use, by qualified name (`github.get_file`), and its argument rules.
    Arguments not named in `args` are refused unless `allow_other_args` is true."""

    tool: str
    args: Mapping[str, ArgRule] = field(default_factory=dict)
    allow_other_args: bool = False
    purpose: str = ""


@dataclass(frozen=True)
class OutputSpec:
    sections: tuple[str, ...] = ("Summary", "Findings", "Still unknown", "Proposed checks")
    min_citations: int = 1  # for a `complete` report
    max_findings: int = 8


@dataclass(frozen=True)
class TestCase:
    """A synthetic case used by the Test step: a permitted example, a denial and an evidence gap at least."""

    name: str
    kind: str  # "permitted" | "denial" | "evidence_gap"
    question: str
    tool_call: Mapping[str, JsonValue] | None = None  # {"tool": ..., "arguments": {...}} checked against the gate


@dataclass(frozen=True)
class ProcedureContent:
    title: str
    purpose: str
    team: str
    process_owner: str
    steps: tuple[str, ...]
    tools: tuple[ToolGrant, ...]
    escalation_owner: str
    expected_inputs: tuple[str, ...] = ()
    stop_conditions: tuple[str, ...] = ()
    output: OutputSpec = field(default_factory=OutputSpec)
    acceptance_checks: tuple[str, ...] = ()
    memory_allowed: bool = False  # personal recall may be enabled per agent only if the procedure allows it
    test_cases: tuple[TestCase, ...] = ()

    def to_json(self) -> dict[str, JsonValue]:
        return _plain(asdict(self))

    @classmethod
    def from_json(cls, data: Mapping[str, JsonValue]) -> ProcedureContent:
        d = dict(data)
        d["tools"] = tuple(
            ToolGrant(
                tool=t["tool"],
                args={k: ArgRule(**_rule(v)) for k, v in (t.get("args") or {}).items()},
                allow_other_args=bool(t.get("allow_other_args", False)),
                purpose=t.get("purpose", ""),
            )
            for t in d.get("tools", ())
        )
        if "output" in d and d["output"] is not None:
            o = dict(d["output"])
            if "sections" in o:
                o["sections"] = tuple(o["sections"])
            d["output"] = OutputSpec(**o)
        d["test_cases"] = tuple(TestCase(**tc) for tc in d.get("test_cases", ()))
        for key in ("steps", "expected_inputs", "stop_conditions", "acceptance_checks"):
            d[key] = tuple(d.get(key, ()))
        return cls(**d)

    def digest(self) -> str:
        return digest_of(self.to_json())


def _rule(v: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    out = dict(v)
    if out.get("one_of") is not None:
        out["one_of"] = tuple(out["one_of"])
    return out


def _plain(value: JsonValue) -> JsonValue:
    """Tuples to lists, mappings to dicts, recursively: the canonical JSON form."""
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, frozenset, set)):
        items = [_plain(v) for v in value]
        return sorted(items) if isinstance(value, (frozenset, set)) else items
    return value


def canonical_json(value: JsonValue) -> str:
    return json.dumps(_plain(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest_of(value: JsonValue) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode()).hexdigest()


# ---------------------------------------------------------------------------------------------------------------------
# Agents and their configurations
# ---------------------------------------------------------------------------------------------------------------------


class ConfigState(StrEnum):
    DRAFT = "draft"
    SUBMITTED = "submitted"
    APPROVED = "approved"  # signed off by an independent reviewer; may be activated
    ACTIVE = "active"  # the agent's current configuration
    REJECTED = "rejected"
    SUPERSEDED = "superseded"  # an older configuration of the agent


class TriggerKind(StrEnum):
    MANUAL = "manual"  # on demand only
    DAILY = "daily"  # at a local time in an IANA timezone, plus on demand
    WATCH = "watch"  # poll one read-only Helios tool; new items start a run (agent_os.services.watch), plus on demand


@dataclass(frozen=True)
class Trigger:
    kind: TriggerKind = TriggerKind.MANUAL
    local_time: str = "09:00"  # HH:MM, for DAILY
    timezone: str = "UTC"  # IANA name
    grace_minutes: int = 60  # a slot found later than this after its time is recorded missed (no backfill)
    schedule_id: str = "daily"  # stable id of the schedule within the agent
    # WATCH only (agent_os.domain.watch validates them; the defaults keep older stored configurations loading).
    watch_tool: str = ""  # qualified read tool polled as the run-as person, e.g. "gmail.search_threads"
    watch_args: Mapping[str, JsonValue] = field(default_factory=dict)  # must pass the scope gate (check_call)
    id_field: str = "id"  # the key that identifies one item in the tool's result
    interval_minutes: int = 15  # at least agent_os.domain.watch.MIN_INTERVAL_MINUTES; missed polls are not backfilled
    max_runs_per_day: int = 10  # watch-started runs per UTC day


@dataclass(frozen=True)
class Limits:
    daily_usd: float = 5.0  # the lower of this and the organisation's cap applies
    max_attempts: int = 2
    max_concurrency: int = 1
    deadline_seconds: int = 120
    max_model_calls: int = 6  # per attempt
    max_tool_calls: int = 12  # Helios requests per attempt (reads, recall)
    max_input_tokens: int = 8000  # per model call
    max_output_tokens: int = 1000  # per model call


@dataclass(frozen=True)
class AgentConfigInput:
    """What a proposer submits for an agent. The approval digest covers all of it."""

    procedure_revision_id: str
    run_as: str  # the consenting person whose Helios grant the agent uses (lower-cased email)
    trigger: Trigger = field(default_factory=Trigger)
    limits: Limits = field(default_factory=Limits)
    tools: tuple[str, ...] = ()  # subset of the procedure's tools; empty means all of them
    memory_enabled: bool = False  # personal recall; only if the procedure allows it
    self_review: bool = False  # one extra tool-less model call reviews a verified report before release

    def to_json(self) -> dict[str, JsonValue]:
        data = _plain(asdict(self))
        if not self.self_review:  # omitted when off, so configurations proposed before the option keep their digest
            data.pop("self_review")
        return data

    @classmethod
    def from_json(cls, d: Mapping[str, JsonValue]) -> AgentConfigInput:
        return cls(
            procedure_revision_id=d["procedure_revision_id"],
            run_as=d["run_as"],
            trigger=Trigger(**{**d.get("trigger", {}), "kind": TriggerKind(d.get("trigger", {}).get("kind", "manual"))}),
            limits=Limits(**d.get("limits", {})),
            tools=tuple(d.get("tools", ())),
            memory_enabled=bool(d.get("memory_enabled", False)),
            self_review=bool(d.get("self_review", False)),
        )


# ---------------------------------------------------------------------------------------------------------------------
# Runs and attempts
# ---------------------------------------------------------------------------------------------------------------------


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    BLOCKED = "blocked"  # permission, grant, budget or dependency stopped it
    FAILED = "failed"
    CANCELLED = "cancelled"  # paused, withdrawn or superseded while queued or running

    @property
    def terminal(self) -> bool:
        return self not in (RunStatus.QUEUED, RunStatus.RUNNING)


class SlotStatus(StrEnum):
    CLAIMED = "claimed"  # a run was created for it
    MISSED = "missed"  # found too late (beyond grace), or overlapped a running run
    NONEXISTENT = "nonexistent"  # the local time does not exist that day (DST gap)


class ChargeState(StrEnum):
    ESTIMATED = "estimated"  # priced from measured tokens and the rate table
    CONFIRMED = "confirmed"  # the provider reported the charge
    PENDING = "pending"  # outcome unknown: the reservation is kept until reconciled
    NONE = "none"  # no model call was made


# ---------------------------------------------------------------------------------------------------------------------
# Model and connector exchange types
# ---------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: Mapping[str, JsonValue] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Mapping[str, JsonValue]


@dataclass(frozen=True)
class Message:
    role: str  # "user" | "assistant" | "tool"
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()  # on assistant messages
    tool_call_id: str | None = None  # on tool messages
    is_error: bool = False  # on tool messages


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class ModelReply:
    text: str
    tool_calls: tuple[ToolCall, ...]
    usage: Usage
    model: str  # the model id that answered
    cost_usd: float | None = None  # when the provider reports it (then the charge is confirmed)
    stop_reason: str = ""


@dataclass(frozen=True)
class MemoryRecord:
    memory_id: str
    text: str
    kind: str = ""
    source: str | None = None  # provenance reference, e.g. "docs:note-source"


class GrantState(StrEnum):
    LIVE = "live"
    REVOKED = "revoked"
    MISSING = "missing"
    UNKNOWN = "unknown"  # could not be checked (outage)


# ---------------------------------------------------------------------------------------------------------------------
# Evidence and reports
# ---------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Citation:
    evidence: str  # "E1"
    quote: str  # verbatim text from that evidence item


@dataclass(frozen=True)
class Finding:
    text: str
    citations: tuple[Citation, ...]


CHART_TYPES = ("bar", "line")


@dataclass(frozen=True)
class ChartSpec:
    """How a table may be drawn: one label column and one numeric value column."""

    type: str  # "bar" | "line"
    label_column: str
    value_column: str


@dataclass(frozen=True)
class Table:
    """A report table. Every row cites at least one valid id (E source evidence or a citable C computation)."""

    title: str
    columns: tuple[str, ...]
    rows: tuple[tuple[JsonValue, ...], ...]  # cells: str, number or None
    row_citations: tuple[tuple[str, ...], ...]  # one list of ids per row
    chart: ChartSpec | None = None


@dataclass(frozen=True)
class ComputeRef:
    name: str
    value: JsonValue  # number
    evidence: str  # the E id the value was read from


@dataclass(frozen=True)
class ComputedValue:
    """A `compute` result the released report cites (attached by the runtime after verification, never by the model)."""

    id: str  # "C1"
    expression: str
    inputs: tuple[ComputeRef, ...]
    result: JsonValue  # number


@dataclass(frozen=True)
class Report:
    status: str  # "complete" | "insufficient_evidence"
    summary: str
    findings: tuple[Finding, ...] = ()
    unknowns: tuple[str, ...] = ()
    proposed_checks: tuple[str, ...] = ()
    tables: tuple[Table, ...] = ()  # optional; omitted from the JSON when empty
    computations: tuple[ComputedValue, ...] = ()  # runtime-attached; omitted from the JSON when empty

    def to_json(self) -> dict[str, JsonValue]:
        d = _plain(asdict(self))
        for key in ("tables", "computations"):
            if not d.get(key):
                d.pop(key, None)
        for table in d.get("tables", ()):
            if table.get("chart") is None:
                table.pop("chart", None)
        return d

    @classmethod
    def from_json(cls, d: Mapping[str, JsonValue]) -> Report:
        return cls(
            status=str(d.get("status", "")),
            summary=str(d.get("summary", "")),
            findings=tuple(
                Finding(text=str(f.get("text", "")),
                        citations=tuple(Citation(str(c.get("evidence", "")), str(c.get("quote", "")))
                                        for c in f.get("citations", ())))
                for f in d.get("findings", ())
            ),
            unknowns=tuple(str(u) for u in d.get("unknowns", ())),
            proposed_checks=tuple(str(p) for p in d.get("proposed_checks", ())),
            tables=tuple(_table(t) for t in d.get("tables") or () if isinstance(t, Mapping)),
            computations=tuple(
                ComputedValue(id=str(c.get("id", "")), expression=str(c.get("expression", "")),
                              inputs=tuple(ComputeRef(str(i.get("name", "")), i.get("value"), str(i.get("evidence", "")))
                                           for i in c.get("inputs") or () if isinstance(i, Mapping)),
                              result=c.get("result"))
                for c in d.get("computations") or () if isinstance(c, Mapping)
            ),
        )


def _cell(value: JsonValue) -> JsonValue:
    if value is None or isinstance(value, str) or (isinstance(value, (int, float)) and not isinstance(value, bool)):
        return value
    return str(value)


def _table(t: Mapping[str, JsonValue]) -> Table:
    chart = t.get("chart")
    return Table(
        title=str(t.get("title", "")),
        columns=tuple(str(c) for c in t.get("columns") or ()),
        rows=tuple(tuple(_cell(v) for v in row) for row in t.get("rows") or () if isinstance(row, (list, tuple))),
        row_citations=tuple(tuple(str(i) for i in ids) for ids in t.get("row_citations") or ()
                            if isinstance(ids, (list, tuple))),
        chart=ChartSpec(str(chart.get("type", "")), str(chart.get("label_column", "")),
                        str(chart.get("value_column", ""))) if isinstance(chart, Mapping) else None,
    )


@dataclass(frozen=True)
class ManifestEntry:
    """What entered an attempt, without its body: an opaque reference only."""

    evidence: str  # "E1", "M1" or "C1"
    kind: str  # "source" | "memory" | "compute"
    tool: str  # qualified tool, "memory.recall" or "compute"
    args_digest: str
    reference: str  # e.g. "acme/payments@<sha>:runbooks/payments.md#L1-L40", "gmail:thread/<id>", "memory:<id>"
    cited: bool = False
