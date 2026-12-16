"""The application database: SQLAlchemy Core tables, SQLite for development and tests, PostgreSQL in deployment.

Every table carries `org_id`, and every query filters on it. JSON columns hold canonical JSON values (lists, not
tuples). Timestamps are aware UTC datetimes (TZDateTime). Bodies of sources, memory and prompts are never stored.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    TypeDecorator,
    UniqueConstraint,
)


class TZDateTime(TypeDecorator[datetime]):
    """Stores UTC; always returns an aware UTC datetime (SQLite drops the zone otherwise)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: object) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime given to the database")
        return value.astimezone(UTC).replace(tzinfo=None) if getattr(dialect, "name", "") == "sqlite" else value

    def process_result_value(self, value: datetime | None, dialect: object) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


metadata = MetaData()

# Organisation-level settings.
org_settings = Table(
    "org_settings", metadata,
    Column("org_id", String(64), primary_key=True),
    Column("name", String(200), nullable=False),
    Column("daily_usd_cap", Float, nullable=False, default=50.0),  # the lower of this and an agent's cap applies
)

# Verified members of an organisation and their explicit application permissions.
members = Table(
    "members", metadata,
    Column("org_id", String(64), primary_key=True),
    Column("person", String(320), primary_key=True),  # lower-cased email
    Column("display_name", String(200), nullable=False, default=""),
    Column("roles", JSON, nullable=False, default=list),  # list of Role values
    Column("teams", JSON, nullable=False, default=list),  # list of team names, or ["*"]
    Column("active", Boolean, nullable=False, default=True),
    Column("updated_at", TZDateTime, nullable=False),
)

procedures = Table(
    "procedures", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False, index=True),
    Column("name", String(200), nullable=False),
    Column("team", String(100), nullable=False),
    Column("status", String(16), nullable=False, default="active"),  # ProcedureStatus
    Column("created_by", String(320), nullable=False),
    Column("created_at", TZDateTime, nullable=False),
    UniqueConstraint("org_id", "name", name="uq_procedure_name"),
)

procedure_revisions = Table(
    "procedure_revisions", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False, index=True),
    Column("procedure_id", String(40), ForeignKey("procedures.id"), nullable=False),
    Column("revision", Integer, nullable=False),  # 1, 2, ... per procedure
    Column("state", String(16), nullable=False),  # RevisionState
    Column("content", JSON, nullable=False),  # ProcedureContent.to_json()
    Column("digest", String(80), nullable=False),  # of content
    Column("lock_version", Integer, nullable=False, default=1),  # optimistic lock: checked on every write
    Column("author", String(320), nullable=False),
    Column("test_result", JSON, nullable=True),  # last Test step result, with the digest it was run on
    Column("submitted_at", TZDateTime, nullable=True),
    Column("approved_by", String(320), nullable=True),
    Column("approved_at", TZDateTime, nullable=True),
    Column("approval_digest", String(80), nullable=True),  # digest of {content digest, test digest} approved
    Column("effective_at", TZDateTime, nullable=True),
    Column("review_date", TZDateTime, nullable=True),
    Column("rejected_reason", Text, nullable=True),
    Column("withdrawn_reason", Text, nullable=True),
    Column("withdrawn_at", TZDateTime, nullable=True),
    Column("created_at", TZDateTime, nullable=False),
    Column("updated_at", TZDateTime, nullable=False),
    UniqueConstraint("procedure_id", "revision", name="uq_revision"),
)

agents = Table(
    "agents", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False, index=True),
    Column("name", String(200), nullable=False),
    Column("team", String(100), nullable=False),
    Column("owner", String(320), nullable=False),  # the named human responsible for exceptions
    Column("enabled", Boolean, nullable=False, default=False),
    Column("generation", Integer, nullable=False, default=0),  # incremented by activate, pause, resume, withdraw
    Column("active_config_id", String(40), nullable=True),
    Column("next_due_at", TZDateTime, nullable=True),  # next scheduled slot (UTC), for DAILY triggers
    Column("paused_reason", Text, nullable=True),
    Column("created_by", String(320), nullable=False),
    Column("created_at", TZDateTime, nullable=False),
    UniqueConstraint("org_id", "name", name="uq_agent_name"),
)

agent_configs = Table(
    "agent_configs", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False, index=True),
    Column("agent_id", String(40), ForeignKey("agents.id"), nullable=False, index=True),
    Column("state", String(16), nullable=False),  # ConfigState
    Column("config", JSON, nullable=False),  # AgentConfigInput.to_json()
    Column("procedure_revision_id", String(40), ForeignKey("procedure_revisions.id"), nullable=False),
    Column("procedure_digest", String(80), nullable=False),  # pinned exact approved content
    Column("digest", String(80), nullable=False),  # of {config, procedure_digest}: what a reviewer approves
    Column("proposer", String(320), nullable=False),
    Column("approved_by", String(320), nullable=True),
    Column("approved_at", TZDateTime, nullable=True),
    Column("dry_run", JSON, nullable=True),  # intended reads, identity, timing, maximum spend (with digest)
    Column("unattended_test", JSON, nullable=True),  # {ok, grant_state, at, digest}: grant tested without a browser
    Column("rejected_reason", Text, nullable=True),
    Column("created_at", TZDateTime, nullable=False),
    Column("updated_at", TZDateTime, nullable=False),
)

# One row per scheduled occurrence that was considered. The unique key makes duplicate ticks one logical slot.
schedule_slots = Table(
    "schedule_slots", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False),
    Column("agent_id", String(40), ForeignKey("agents.id"), nullable=False),
    Column("schedule_id", String(64), nullable=False),
    Column("slot_at", TZDateTime, nullable=False),  # the scheduled UTC instant
    Column("local_label", String(64), nullable=False),  # e.g. "2026-12-14 09:00 Asia/Kolkata"
    Column("status", String(16), nullable=False),  # SlotStatus
    Column("reason", String(200), nullable=False, default=""),
    Column("run_id", String(40), nullable=True),
    Column("created_at", TZDateTime, nullable=False),
    UniqueConstraint("org_id", "agent_id", "schedule_id", "slot_at", name="uq_schedule_slot"),
)

runs = Table(
    "runs", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False, index=True),
    Column("team", String(100), nullable=False),  # agent's team at run time
    Column("agent_id", String(40), ForeignKey("agents.id"), nullable=False, index=True),
    Column("config_id", String(40), ForeignKey("agent_configs.id"), nullable=False),
    Column("procedure_revision_id", String(40), nullable=False),
    Column("procedure_digest", String(80), nullable=False),
    Column("generation", Integer, nullable=False),  # agent generation at creation: a mismatch fences the run
    Column("trigger", String(16), nullable=False),  # "manual" | "scheduled"
    Column("slot_id", String(40), nullable=True),
    Column("requester", String(320), nullable=True),  # manual runs: the verified requester
    Column("run_as", String(320), nullable=False),
    Column("idempotency_key", String(200), nullable=True),
    Column("input_digest", String(80), nullable=False),  # of {question, resources}: a reused key must match
    Column("question", Text, nullable=False),  # the protected question (the task, not source content)
    Column("status", String(24), nullable=False),  # RunStatus
    Column("reason", String(300), nullable=False, default=""),  # safe reason for blocked/failed/cancelled
    Column("lease_owner", String(100), nullable=True),
    Column("lease_token", String(40), nullable=True),
    Column("lease_until", TZDateTime, nullable=True),
    Column("attempts_used", Integer, nullable=False, default=0),
    Column("report", JSON, nullable=True),  # the permitted, verified report (Report.to_json())
    Column("manifest", JSON, nullable=True),  # list of ManifestEntry: opaque references, no bodies
    Column("released", Boolean, nullable=False, default=False),  # at most one result is ever released
    Column("created_at", TZDateTime, nullable=False),
    Column("started_at", TZDateTime, nullable=True),
    Column("finished_at", TZDateTime, nullable=True),
    UniqueConstraint("org_id", "requester", "idempotency_key", name="uq_run_idempotency"),
    Index("ix_runs_org_created", "org_id", "created_at"),
)

attempts = Table(
    "attempts", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False, index=True),
    Column("run_id", String(40), ForeignKey("runs.id"), nullable=False, index=True),
    Column("n", Integer, nullable=False),
    Column("status", String(24), nullable=False),  # running | RunStatus terminal values
    Column("reason", String(300), nullable=False, default=""),
    Column("model", String(100), nullable=False, default=""),
    Column("price_version", String(64), nullable=False, default=""),
    Column("model_calls", Integer, nullable=False, default=0),
    Column("tool_calls", Integer, nullable=False, default=0),  # Helios requests including retries and refusals
    Column("tool_refusals", Integer, nullable=False, default=0),
    Column("input_tokens", Integer, nullable=False, default=0),
    Column("output_tokens", Integer, nullable=False, default=0),
    Column("cost_usd", Float, nullable=True),  # None: unavailable (no rate)
    Column("charge_state", String(16), nullable=False, default="none"),  # ChargeState
    Column("started_at", TZDateTime, nullable=False),
    Column("finished_at", TZDateTime, nullable=True),
    UniqueConstraint("run_id", "n", name="uq_attempt"),
)

# Daily spend per agent: the conditional UPDATE on `total` is the atomic cap check (SQLite and PostgreSQL).
spend_days = Table(
    "spend_days", metadata,
    Column("org_id", String(64), primary_key=True),
    Column("scope", String(64), primary_key=True),  # agent id, or "org" for the organisation total
    Column("day", String(10), primary_key=True),  # UTC date, YYYY-MM-DD
    Column("total_usd", Float, nullable=False, default=0.0),  # reserved + settled
)

spend_reservations = Table(
    "spend_reservations", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False),
    Column("agent_id", String(40), nullable=False),
    Column("run_id", String(40), nullable=False, index=True),
    Column("attempt_n", Integer, nullable=False),
    Column("day", String(10), nullable=False),
    Column("reserved_usd", Float, nullable=False),
    Column("charged_usd", Float, nullable=True),
    Column("state", String(16), nullable=False),  # reserved | estimated | confirmed | pending
    Column("created_at", TZDateTime, nullable=False),
)

# Raw usage events, deduplicated by event id: replaying an event never double counts.
usage_events = Table(
    "usage_events", metadata,
    Column("event_id", String(80), primary_key=True),
    Column("org_id", String(64), nullable=False, index=True),
    Column("run_id", String(40), nullable=False),
    Column("attempt_n", Integer, nullable=True),
    Column("kind", String(40), nullable=False),  # model_call | tool_call | tool_refusal | run_status
    Column("data", JSON, nullable=False),
    Column("at", TZDateTime, nullable=False),
)

# Append-only administrative history. No raw content.
audit_events = Table(
    "audit_events", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("org_id", String(64), nullable=False, index=True),
    Column("actor", String(320), nullable=False),
    Column("action", String(64), nullable=False),
    Column("target_type", String(32), nullable=False),
    Column("target_id", String(40), nullable=False),
    Column("before_digest", String(80), nullable=True),
    Column("after_digest", String(80), nullable=True),
    Column("decision", String(32), nullable=False, default="ok"),  # ok | denied
    Column("reason", Text, nullable=False, default=""),
    Column("request_id", String(64), nullable=False, default=""),
    Column("at", TZDateTime, nullable=False),
)

# Audit export cursor (plan §4 "export to the existing protected log sink"): the last audit id forwarded per sink.
audit_exports = Table(
    "audit_exports", metadata,
    Column("sink", String(64), primary_key=True),
    Column("last_id", Integer, nullable=False, default=0),
)

feedback = Table(
    "feedback", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False),
    Column("run_id", String(40), ForeignKey("runs.id"), nullable=False),
    Column("person", String(320), nullable=False),
    Column("accepted", Boolean, nullable=False),  # accepted without material correction
    Column("rating", Integer, nullable=True),
    Column("correction", Text, nullable=False, default=""),
    Column("report_digest", String(80), nullable=False),
    Column("at", TZDateTime, nullable=False),
    UniqueConstraint("run_id", "person", name="uq_feedback"),
)


# Each person's own Helios agent token, added by that person in the portal (services/helios_tokens). The token itself
# lives only in the secrets vault (ports.SecretVault); this row is the reference to it: where it is, which version,
# whose it is (as Helios resolved it) and whether Helios still accepts it. No column holds the token or a ciphertext.
helios_token_refs = Table(
    "helios_token_refs", metadata,
    Column("person", String(320), primary_key=True),  # lower-cased email, as Helios resolved it from the token
    Column("org_id", String(64), nullable=False, index=True),
    Column("vault", String(32), nullable=False),  # the SecretVault adapter's name, e.g. hashicorp-vault
    Column("vault_path", String(512), nullable=False),  # prefix/org/digest of the person: no email in vault paths
    Column("vault_version", String(32), nullable=False, default=""),
    Column("fingerprint", String(16), nullable=False),  # first 16 hex of sha256(token): tells tokens apart, safely
    Column("status", String(16), nullable=False),  # live | refused
    Column("refused_code", String(64), nullable=False, default=""),
    Column("added_at", TZDateTime, nullable=False),
    Column("verified_at", TZDateTime, nullable=False),
    Column("refused_at", TZDateTime, nullable=True),
)
# The table that held encrypted tokens before the vault; dropped at startup (services.helios_tokens).
LEGACY_TOKEN_TABLE = "helios_person_tokens"


# Report delivery (services/delivery.py). Destinations live in the environment only; rows hold the destination NAME,
# never a URL, address, report text or summary.
delivery_subscriptions = Table(
    "delivery_subscriptions", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False, index=True),
    Column("agent_id", String(40), ForeignKey("agents.id"), nullable=False),
    Column("destination", String(64), nullable=False),  # a name from DELIVERY_DESTINATIONS
    Column("events", JSON, nullable=False),  # list of DeliveryEvent values
    Column("include_summary", Boolean, nullable=False, default=False),  # default: link and status only
    Column("created_by", String(320), nullable=False),
    Column("created_at", TZDateTime, nullable=False),
    Column("updated_by", String(320), nullable=False),
    Column("updated_at", TZDateTime, nullable=False),
    UniqueConstraint("org_id", "agent_id", "destination", name="uq_delivery_subscription"),
)

# The delivery outbox: one row per run, destination and event, written in the transaction that made the run terminal.
deliveries = Table(
    "deliveries", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False, index=True),
    Column("run_id", String(40), ForeignKey("runs.id"), nullable=False),
    Column("agent_id", String(40), ForeignKey("agents.id"), nullable=False, index=True),
    Column("destination", String(64), nullable=False),
    Column("event", String(32), nullable=False),  # DeliveryEvent
    Column("include_summary", Boolean, nullable=False, default=False),  # the subscription's choice at enqueue time
    Column("status", String(16), nullable=False),  # DeliveryStatus: pending | sent | dead
    Column("attempts", Integer, nullable=False, default=0),
    Column("next_attempt_at", TZDateTime, nullable=False),
    Column("last_error_code", String(40), nullable=True),  # a fixed code, never a message
    Column("created_at", TZDateTime, nullable=False),
    Column("updated_at", TZDateTime, nullable=False),
    Column("sent_at", TZDateTime, nullable=True),
    UniqueConstraint("run_id", "destination", "event", name="uq_delivery"),
    Index("ix_deliveries_due", "status", "next_attempt_at"),
)


# Report ratings (learning from feedback): one row per person per run, updated in place. The note is the rater's own
# words; it is shown to the agent's owner only and never written to logs, audit or usage events.
report_ratings = Table(
    "report_ratings", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False),
    Column("run_id", String(40), ForeignKey("runs.id"), nullable=False),
    Column("agent_id", String(40), ForeignKey("agents.id"), nullable=False),
    Column("person", String(320), nullable=False),
    Column("useful", Boolean, nullable=False),
    Column("note", Text, nullable=False, default=""),
    Column("report_digest", String(80), nullable=False),  # the released report that was rated
    Column("created_at", TZDateTime, nullable=False),
    Column("updated_at", TZDateTime, nullable=False),
    UniqueConstraint("run_id", "person", name="uq_report_rating"),
    Index("ix_report_ratings_agent", "org_id", "agent_id"),
)

# Owner guidance notes, append-only and versioned: every add or retire is one row and creates the agent's next guidance
# version (unique per agent, so concurrent changes cannot share a version). The active notes at version v are the
# adds with version <= v that no retire with version <= v names. Text lives on the add row only.
agent_guidance = Table(
    "agent_guidance", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False),
    Column("agent_id", String(40), ForeignKey("agents.id"), nullable=False),
    Column("version", Integer, nullable=False),  # the guidance version this change created: 1, 2, ...
    Column("action", String(8), nullable=False),  # add | retire
    Column("note_id", String(40), nullable=False),  # the note: its add row's id (equal to `id` on an add)
    Column("text", Text, nullable=False, default=""),  # the note, on add rows; "" on retire rows
    Column("source_rating_id", String(40), nullable=True),  # the report rating the note was written from, if any
    Column("actor", String(320), nullable=False),
    Column("at", TZDateTime, nullable=False),
    UniqueConstraint("agent_id", "version", name="uq_agent_guidance_version"),
    Index("ix_agent_guidance_agent", "org_id", "agent_id"),
)


# Watch triggers (agent_os.services.watch): one row per agent whose active configuration watches a Helios read tool.
# Seen items are kept as sha256 digests only (agent_os.domain.watch.item_digest), never ids, titles or bodies.
watch_state = Table(
    "watch_state", metadata,
    Column("org_id", String(64), primary_key=True),
    Column("agent_id", String(40), ForeignKey("agents.id"), primary_key=True),
    Column("config_id", String(40), nullable=False),
    Column("watch_key", String(80), nullable=False),  # digest of {config, tool, args, id field}; a change re-baselines
    Column("seen", JSON, nullable=False, default=list),  # list of hex digests, most recent first, at most 2000
    Column("baselined", Boolean, nullable=False, default=False),  # the first successful poll starts nothing
    Column("status", String(16), nullable=False, default="pending"),  # pending | ok | capped | blocked | backoff | error
    Column("last_error_code", String(40), nullable=False, default=""),  # a safe code, never a message
    Column("failures", Integer, nullable=False, default=0),  # consecutive unavailable polls (backoff exponent)
    Column("last_items", Integer, nullable=False, default=0),  # items in the last successful poll
    Column("last_new", Integer, nullable=False, default=0),  # new items in the last successful poll
    Column("last_run_id", String(40), nullable=True),
    Column("last_polled_at", TZDateTime, nullable=True),
    Column("next_poll_at", TZDateTime, nullable=False),  # claimed with a conditional UPDATE before each poll
    Column("updated_at", TZDateTime, nullable=False),
)


# Conversation threads: a follow-up run and the run it follows (ids only; the prior question and report stay on the
# parent run row and are read from there when the follow-up executes). A run without a row here is a thread root.
run_links = Table(
    "run_links", metadata,
    Column("run_id", String(40), ForeignKey("runs.id"), primary_key=True),
    Column("org_id", String(64), nullable=False, index=True),
    Column("parent_run_id", String(40), ForeignKey("runs.id"), nullable=False, index=True),
    Column("root_run_id", String(40), ForeignKey("runs.id"), nullable=False, index=True),
    Column("depth", Integer, nullable=False),  # 1 for a follow-up of a root run, at most MAX_FOLLOW_UP_DEPTH
    Column("created_at", TZDateTime, nullable=False),
)


# SCIM 2.0 provisioning (new tables only; `members` stays the source of roles, teams and the active flag).
# One row per member the identity provider has touched: the SCIM resource id, the IdP's externalId, the roles and teams
# SCIM group membership granted last (so a group change revokes only what groups gave, never a portal assignment) and
# when the IdP deactivated or deleted the person. Deleting never removes the member row or any history.
scim_users = Table(
    "scim_users", metadata,
    Column("id", String(40), primary_key=True),  # SCIM id (derived from org and person; not an email)
    Column("org_id", String(64), nullable=False, index=True),
    Column("person", String(320), nullable=False),  # members.person
    Column("external_id", String(200), nullable=True),
    Column("group_roles", JSON, nullable=False, default=list),
    Column("group_teams", JSON, nullable=False, default=list),
    Column("deactivated_at", TZDateTime, nullable=True),
    Column("deleted_at", TZDateTime, nullable=True),  # SCIM DELETE: deactivated and hidden from SCIM (404)
    Column("created_at", TZDateTime, nullable=False),
    Column("updated_at", TZDateTime, nullable=False),
    UniqueConstraint("org_id", "person", name="uq_scim_user_person"),
)

# IdP groups. A group named in SCIM_ROLE_GROUPS grants roles; any other group is a team named after it.
scim_groups = Table(
    "scim_groups", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False, index=True),
    Column("display_name", String(200), nullable=False),
    Column("external_id", String(200), nullable=True),
    Column("deleted_at", TZDateTime, nullable=True),
    Column("created_at", TZDateTime, nullable=False),
    Column("updated_at", TZDateTime, nullable=False),
)

scim_group_members = Table(
    "scim_group_members", metadata,
    Column("group_id", String(40), ForeignKey("scim_groups.id"), primary_key=True),
    Column("person", String(320), primary_key=True),
    Column("org_id", String(64), nullable=False, index=True),
    Column("added_at", TZDateTime, nullable=False),
)

# A procedure revision drafted by the model ("Suggest with the model"). Marks the revision as model-suggested; the
# content itself lives only in the revision, which goes through the ordinary review and approval. Counts and ids only.
procedure_suggestions = Table(
    "procedure_suggestions", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False, index=True),
    Column("procedure_id", String(40), nullable=False),
    Column("revision_id", String(40), nullable=False, unique=True),
    Column("author", String(320), nullable=False),
    Column("model", String(100), nullable=False),
    Column("price_version", String(64), nullable=False, default=""),
    Column("input_tokens", Integer, nullable=False, default=0),
    Column("output_tokens", Integer, nullable=False, default=0),
    Column("cost_usd", Float, nullable=True),
    Column("charge_state", String(16), nullable=False, default="none"),
    Column("tools_kept", Integer, nullable=False, default=0),
    Column("tools_dropped", Integer, nullable=False, default=0),
    Column("created_at", TZDateTime, nullable=False),
)


# Stand-up sessions (the standup role): one row per meeting the agent attended for its owner, linked to the approved
# draft run whose report it spoke. `record` is the session's run report: the caption transcript, what the agent said,
# the questions it could not answer and the items put on the owner (the owner asked for these to be kept). It is shown
# to the owner only. Spoken text is fixed templates plus the approved update; `spoken_digest` binds it to the report.
standup_sessions = Table(
    "standup_sessions", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False),
    Column("run_id", String(40), ForeignKey("runs.id"), nullable=True),  # the approved draft (none in lead mode)
    Column("agent_id", String(40), ForeignKey("agents.id"), nullable=True),
    Column("person", String(320), nullable=False),  # the owner (the draft's run-as person, who approved it)
    Column("meeting_code", String(16), nullable=False),
    Column("mode", String(16), nullable=False),  # account | guest
    Column("report_digest", String(80), nullable=False),  # the approved report, or the approved lead script
    Column("spoken_digest", String(80), nullable=False),  # the exact update words
    Column("state", String(16), nullable=False),  # joining | in_call | ended | failed
    Column("outcome", String(40), nullable=False, default=""),  # LeaveReason, or the failure
    Column("update_spoken", Boolean, nullable=False, default=False),
    Column("record", JSON, nullable=True),
    Column("summary_location", Text, nullable=False, default=""),
    Column("started_at", TZDateTime, nullable=False),
    Column("ended_at", TZDateTime, nullable=True),
    Index("ix_standup_sessions_person", "org_id", "person"),
)


# Stand-up preps (standup.prep): the owner sends the agent to a stand-up from the portal. The agent reads their recent
# mail, Chat and call transcripts through Helios, drafts a brief and a plan; the owner edits and approves the plan by
# its digest; then the agent joins (`session_id`). Only what was read is kept (ids, titles, senders, times and a digest
# of each body), never the bodies: they are used to draft the brief and dropped.
standup_preps = Table(
    "standup_preps", metadata,
    Column("id", String(40), primary_key=True),
    Column("org_id", String(64), nullable=False),
    Column("person", String(320), nullable=False),  # the owner
    Column("standup_id", String(64), nullable=False),  # the stand-up in the standup config ("bos-daily")
    Column("state", String(16), nullable=False),  # preparing | ready | failed | approved | joining | ended
    Column("sources", JSON, nullable=True),  # what was read: [{id, kind, title, who, at, digest}], counts, warnings
    Column("brief", JSON, nullable=True),
    Column("plan", JSON, nullable=True),  # the plan as last saved (StandupPlan.to_json)
    Column("plan_digest", String(80), nullable=False, default=""),
    Column("approved_digest", String(80), nullable=False, default=""),  # set only by the owner's approval
    Column("approved_at", TZDateTime, nullable=True),
    Column("session_id", String(40), nullable=True),  # the meeting it ran (standup_sessions.id)
    Column("pid", Integer, nullable=True),  # the agent process started from the portal
    Column("error", Text, nullable=False, default=""),
    Column("created_at", TZDateTime, nullable=False),
    Column("updated_at", TZDateTime, nullable=False),
    Index("ix_standup_preps_person", "org_id", "person"),
)


# Stand-ups the owner marked from their own calendar on the portal (standup.prep). Stand-ups in the standup config
# file work alongside these. The agent still joins only meetings whose code is in join.allowed_meetings.
standups = Table(
    "standups", metadata,
    Column("id", String(40), primary_key=True),  # "std_..."
    Column("org_id", String(64), nullable=False),
    Column("owner", String(320), nullable=False),
    Column("title", String(300), nullable=False),  # the calendar event's name: finds the team and call transcripts
    Column("meeting", String(300), nullable=False),  # its Meet link, from the calendar
    Column("team", JSON, nullable=False),  # names to ask; empty: the event's attendees that day
    Column("chat_spaces", JSON, nullable=False),  # Chat spaces to read, by display name
    Column("days", Integer, nullable=False),
    Column("created_at", TZDateTime, nullable=False),
    Column("updated_at", TZDateTime, nullable=False),
    UniqueConstraint("org_id", "owner", "title", name="uq_standups_owner_title"),
)


# Sending the agent to a meeting, as a conversation on the portal's Ask tab (standup.meeting_chat). The meeting is a
# snapshot of the calendar event the owner clicked (title, times, Meet link, invited names); the messages are the
# conversation (what the owner typed, the agent's replies). The brief and plan live in standup_preps (prep_id).
# Meetings the owner allowed the agent to join from the portal, besides join.allowed_meetings in the standup config.
standup_allowed = Table(
    "standup_allowed", metadata,
    Column("code", String(16), primary_key=True),  # abc-defg-hij
    Column("org_id", String(64), nullable=False),
    Column("person", String(320), nullable=False),  # who allowed it
    Column("title", Text, nullable=False, default=""),
    Column("created_at", TZDateTime, nullable=False),
)

meeting_threads = Table(
    "meeting_threads", metadata,
    Column("id", String(40), primary_key=True),  # "mtg_..."
    Column("org_id", String(64), nullable=False),
    Column("person", String(320), nullable=False),  # the owner
    Column("event", JSON, nullable=False),
    Column("step", String(16), nullable=False),  # purpose | read | reading | share | plan | joining | ended
    Column("purpose", Text, nullable=False, default=""),
    Column("topics", JSON, nullable=False),  # what the owner asked it to read ("BOS")
    Column("messages", JSON, nullable=False),
    Column("prep_id", String(40), nullable=True),
    Column("created_at", TZDateTime, nullable=False),
    Column("updated_at", TZDateTime, nullable=False),
    Index("ix_meeting_threads_person", "org_id", "person"),
)
