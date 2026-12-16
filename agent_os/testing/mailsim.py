"""MailSim integration for tests: a read-only mailbox client shaped like hosted Helios's gmail tools, and helpers to
publish a scenario pack, create a run and grade it. TEST SUPPORT ONLY: production reads mail through hosted Helios.

MailSim (`~/Documents/techjays/mailsim`, run with `scripts/mailsim_up.sh`) is an email-agent test harness: a
simulated mailbox behind a REST `/v1` API, a scenario (mailboxes, starting mail, personas, timed events) and a
hidden answer key that grades the run's recorded action log afterwards. What this module uses, and only that:

- Agent side (`MailSimMailbox`): `GET /v1/mailboxes/{mailbox_id}/messages` (paged with `next_cursor`) and
  `GET /v1/mailboxes/{mailbox_id}/threads/{thread_id}`, with the run's agent key as the bearer token. It never
  calls a MailSim write route (send, reply, forward, patch, delete), so the run's action log shows reads only.
- Operator side (functions below): `POST /v1/scenarios` (scenario YAML plus base64 fixtures; idempotent for
  unchanged content), `POST /v1/scenarios/{key}/answer-keys`, the two `.../validate` routes,
  `POST /v1/scenarios/{key}/runs` (answers the agent key once, bound to the scenario's agent mailbox),
  `POST /v1/runs/{id}/clock/advance`, `GET /v1/runs/{id}/actions`, `POST /v1/runs/{id}/evaluations` and
  `POST /v1/runs/{id}/cancel`, with a controller key (evaluation: an evaluator key). Keys come from
  `python -m mailsim.serve bootstrap` (see scripts/mailsim_up.sh). `sim bench run` is the CLI alternative
  for whole suites; it needs an agent command, so it is not wrapped here.

The gmail result shapes are shared with the fixture mailboxes of `agent_os.testing.helios_sim`, so a script or
model sees the same structure whichever backend answers:

- `gmail.search_threads {q, max_results, page_token}` -> `{"threads": [{thread_id, subject, from, date, snippet,
  message_count, labels}], "next_page_token": str | None, "result_size_estimate": int}`, newest thread first.
  `q` supports a small Gmail subset: `in:<folder>`, `label:<name>`, `from:<text>`, `subject:<text>`, quoted
  phrases and bare words (every term must match the subject, body or sender of some message in the thread,
  case-insensitively). This is an approximation of Gmail search, documented as such.
- `gmail.get_thread {thread_id, max_chars}` -> `{"thread_id", "subject", "messages": [{message_id, from, to, date,
  subject, body}], "truncated": bool}`: bodies are plain text, cut to `max_chars` in total when given.
"""

from __future__ import annotations

import base64
import re
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

SNIPPET_CHARS = 140
MAX_PAGE = 500  # MailSim's page_size ceiling
FOLDER_LABELS = {"inbox": "INBOX", "sent": "SENT", "drafts": "DRAFT", "trash": "TRASH", "archive": "ARCHIVE"}


class MailboxError(Exception):
    """A mailbox backend failure. `not_found` for an unknown thread; anything else is an outage."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------------------------------------------------
# The gmail result shapes, shared by every mailbox backend
# ---------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class MailMessage:
    message_id: str
    thread_id: str
    sender: str  # "Name <address>" or an address
    to: str
    date: str  # ISO 8601
    subject: str
    body: str  # plain text
    labels: frozenset[str] = field(default_factory=frozenset)  # upper case: INBOX, SENT, ...


@dataclass(frozen=True)
class GmailQuery:
    labels: frozenset[str]
    senders: tuple[str, ...]
    subjects: tuple[str, ...]
    terms: tuple[str, ...]


def parse_query(q: str | None) -> GmailQuery:
    """The supported Gmail subset: in:/label:/from:/subject: operators, quoted phrases and bare words."""
    try:
        tokens = shlex.split(q or "")
    except ValueError:  # an unbalanced quote: fall back to plain words
        tokens = (q or "").split()
    labels: set[str] = set()
    senders: list[str] = []
    subjects: list[str] = []
    terms: list[str] = []
    for token in tokens:
        key, sep, value = token.partition(":")
        key = key.lower()
        if sep and value and key in ("in", "label"):
            labels.add(FOLDER_LABELS.get(value.lower(), value.upper()))
        elif sep and value and key == "from":
            senders.append(value.lower())
        elif sep and value and key == "subject":
            subjects.append(value.lower())
        else:
            terms.append(token.lower())
    return GmailQuery(frozenset(labels), tuple(senders), tuple(subjects), tuple(terms))


def _thread_matches(messages: list[MailMessage], query: GmailQuery) -> bool:
    if query.labels and not any(query.labels <= m.labels for m in messages):
        return False
    texts = [f"{m.subject}\n{m.body}\n{m.sender}".lower() for m in messages]
    return (all(any(s in m.sender.lower() for m in messages) for s in query.senders)
            and all(any(s in m.subject.lower() for m in messages) for s in query.subjects)
            and all(any(t in text for text in texts) for t in query.terms))


def _threads(messages: Iterable[MailMessage]) -> dict[str, list[MailMessage]]:
    grouped: dict[str, list[MailMessage]] = {}
    for m in messages:
        grouped.setdefault(m.thread_id, []).append(m)
    for items in grouped.values():
        items.sort(key=lambda m: (m.date, m.message_id))
    return grouped


def search_result(messages: Iterable[MailMessage], q: str | None, max_results: int | None = None,
                  page_token: str | None = None) -> dict[str, Any]:
    """`gmail.search_threads`'s result over these messages."""
    query = parse_query(q)
    hits = [items for items in _threads(messages).values() if _thread_matches(items, query)]
    hits.sort(key=lambda items: (items[-1].date, items[-1].thread_id), reverse=True)
    size = max(1, min(int(max_results or 10), 100))
    start = int(page_token) if page_token and page_token.isdigit() else 0
    page = hits[start:start + size]
    summaries = [{
        "thread_id": items[0].thread_id,
        "subject": items[0].subject,
        "from": items[-1].sender,
        "date": items[-1].date,
        "snippet": " ".join(items[-1].body.split())[:SNIPPET_CHARS],
        "message_count": len(items),
        "labels": sorted(set().union(*(m.labels for m in items))),
    } for items in page]
    more = start + size < len(hits)
    return {"threads": summaries, "next_page_token": str(start + size) if more else None,
            "result_size_estimate": len(hits)}


def thread_result(thread_id: str, messages: list[MailMessage], max_chars: int | None = None) -> dict[str, Any]:
    """`gmail.get_thread`'s result: the thread's messages, oldest first, bodies as plain text."""
    if not messages:
        raise MailboxError("not_found", "no such thread")
    ordered = sorted(messages, key=lambda m: (m.date, m.message_id))
    budget = max_chars if max_chars is not None and max_chars > 0 else None
    out: list[dict[str, Any]] = []
    truncated = False
    for m in ordered:
        body = m.body
        if budget is not None:
            if len(body) > budget:
                body, truncated = body[:budget], True
            budget -= len(body)
        out.append({"message_id": m.message_id, "from": m.sender, "to": m.to, "date": m.date,
                    "subject": m.subject, "body": body})
        if budget is not None and budget <= 0 and m is not ordered[-1]:
            truncated = True
            break
    return {"thread_id": thread_id, "subject": ordered[0].subject, "messages": out, "truncated": truncated}


class GmailShapes:
    """`search_threads` and `get_thread` over a backend's `messages()` and `thread(thread_id)`."""

    def messages(self) -> list[MailMessage]:
        raise NotImplementedError

    def thread(self, thread_id: str) -> list[MailMessage]:
        return [m for m in self.messages() if m.thread_id == thread_id]

    def search_threads(self, q: str | None = None, max_results: int | None = None,
                       page_token: str | None = None) -> dict[str, Any]:
        return search_result(self.messages(), q, max_results, page_token)

    def get_thread(self, thread_id: str, max_chars: int | None = None) -> dict[str, Any]:
        return thread_result(thread_id, self.thread(thread_id), max_chars)


class FixtureMailbox(GmailShapes):
    """A mailbox from a YAML fixture: `{threads: [{thread_id, labels, messages: [{message_id, from, to, date,
    subject, body}]}]}` (fixtures/helios/gmail/<person>.yaml)."""

    def __init__(self, path: Path) -> None:
        data = yaml.safe_load(path.read_text()) or {}
        items: list[MailMessage] = []
        for t in data.get("threads") or []:
            labels = frozenset(str(label).upper() for label in t.get("labels") or ["INBOX"])
            for m in t.get("messages") or []:
                items.append(MailMessage(str(m["message_id"]), str(t["thread_id"]), str(m["from"]), str(m["to"]),
                                         str(m["date"]), str(m["subject"]), str(m["body"]), labels))
        self._messages = items

    def messages(self) -> list[MailMessage]:
        return list(self._messages)


# ---------------------------------------------------------------------------------------------------------------------
# MailSim: the agent's mailbox (read-only)
# ---------------------------------------------------------------------------------------------------------------------


class MailSimMailbox(GmailShapes):
    """One MailSim mailbox through REST `/v1`, read-only, answering in the gmail result shapes.

    `api_key` is a MailSim agent key bound to the run and to this mailbox. It never appears in a repr or error."""

    def __init__(self, api_url: str, api_key: str, mailbox_id: str, *, client: httpx.Client | None = None,
                 timeout_s: float = 10.0) -> None:
        if not api_url.strip() or not api_key.strip() or not mailbox_id.strip():
            raise ValueError("MailSimMailbox needs MailSim's URL, an agent key and a mailbox id")
        self._url = api_url.strip().rstrip("/")
        self._key = api_key.strip()
        self.mailbox_id = mailbox_id.strip()
        self._client = client or httpx.Client(timeout=timeout_s, trust_env=False)

    def __repr__(self) -> str:
        return f"MailSimMailbox(url={self._url!r}, mailbox_id={self.mailbox_id!r})"

    def _get(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        try:
            response = self._client.get(f"{self._url}/v1/mailboxes/{self.mailbox_id}{path}", params=params,
                                        headers={"Authorization": f"Bearer {self._key}"})
        except httpx.HTTPError as exc:
            raise MailboxError("unavailable", f"MailSim did not answer: {type(exc).__name__}") from exc
        if response.status_code == 404:
            raise MailboxError("not_found", "MailSim has no such item")
        if response.status_code >= 300:
            raise MailboxError("unavailable", f"MailSim answered {response.status_code}: {_code(response)}")
        return response.json()

    def messages(self) -> list[MailMessage]:
        items: list[MailMessage] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"page_size": MAX_PAGE}
            if cursor:
                params["cursor"] = cursor
            page = self._get("/messages", params)
            items.extend(_from_mailsim(m) for m in page.get("items") or [])
            cursor = page.get("next_cursor")
            if not cursor:
                return items

    def thread(self, thread_id: str) -> list[MailMessage]:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", thread_id):
            raise MailboxError("not_found", "not a thread id")
        return [_from_mailsim(m) for m in self._get(f"/threads/{thread_id}") or []]


def _address(value: Any) -> str:
    if not isinstance(value, Mapping):
        return ""
    email, name = str(value.get("email") or ""), value.get("name")
    return f"{name} <{email}>" if name else email


def _from_mailsim(m: Mapping[str, Any]) -> MailMessage:
    folder = str(m.get("folder") or "").lower()
    labels = {FOLDER_LABELS.get(folder, folder.upper())} | {str(x).upper() for x in m.get("labels") or []}
    body = m.get("body_text")
    if body is None:  # an HTML-only message: crude tag strip, enough for tests
        body = re.sub(r"<[^>]+>", " ", str(m.get("body_html") or ""))
    return MailMessage(
        message_id=str(m.get("id")), thread_id=str(m.get("thread_id")), sender=_address(m.get("from")),
        to=", ".join(_address(a) for a in m.get("to") or []),
        date=str(m.get("received_at") or m.get("created_at") or ""), subject=str(m.get("subject") or ""),
        body=str(body), labels=frozenset(label for label in labels if label),
    )


def _code(response: httpx.Response) -> str:
    try:
        error = response.json().get("error")
    except ValueError:
        return "no JSON"
    return str(error.get("code")) if isinstance(error, Mapping) else "no error code"


# ---------------------------------------------------------------------------------------------------------------------
# MailSim: operator helpers (publish a pack, run it, grade it)
# ---------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ScenarioPack:
    key: str
    version: int
    source: str  # scenario YAML text
    fixtures: dict[str, str]  # relative path -> base64
    answer_key: str | None  # answer key YAML text


def load_pack(scenario_dir: str | Path) -> ScenarioPack:
    """A MailSim scenario pack directory: scenario.yaml, the fixtures it names, optional answer_key.yaml."""
    root = Path(scenario_dir)
    source = (root / "scenario.yaml").read_text()
    doc = yaml.safe_load(source)["scenario"]
    fixtures: dict[str, str] = {}
    for mailbox in doc.get("mailboxes") or []:
        for message in mailbox.get("initial_messages") or []:
            rel = message["fixture"]
            fixtures[rel] = base64.b64encode((root / rel).read_bytes()).decode()
    key_file = root / "answer_key.yaml"
    return ScenarioPack(str(doc["id"]), int(doc["version"]), source, fixtures,
                        key_file.read_text() if key_file.exists() else None)


@dataclass(frozen=True)
class MailSimRun:
    run_id: str
    scenario_key: str
    scenario_version: int
    mailbox_id: str
    mailbox_address: str
    key_id: str | None
    agent_key: str = field(repr=False)  # bound to this run and mailbox; revoked when the run ends

    def mailbox(self, api_url: str, *, client: httpx.Client | None = None) -> MailSimMailbox:
        return MailSimMailbox(api_url, self.agent_key, self.mailbox_id, client=client)


class MailSimApiError(Exception):
    def __init__(self, status: int, code: str, details: Any = None) -> None:
        super().__init__(f"MailSim answered {status}: {code}")
        self.status, self.code, self.details = status, code, details


def _call(api_url: str, key: str, method: str, path: str, body: Any = None, *,
          client: httpx.Client | None = None, timeout_s: float = 30.0) -> Any:
    own = client is None
    http = client or httpx.Client(timeout=timeout_s, trust_env=False)
    try:
        response = http.request(method, f"{api_url.rstrip('/')}{path}", json=body,
                                headers={"Authorization": f"Bearer {key}"})
    finally:
        if own:
            http.close()
    if response.status_code >= 300:
        try:
            error = response.json().get("error") or {}
        except ValueError:
            error = {}
        raise MailSimApiError(response.status_code, str(error.get("code", "error")), error.get("details"))
    return response.json() if response.content else None


def validate_pack(api_url: str, controller_key: str, scenario_dir: str | Path, *,
                  client: httpx.Client | None = None) -> dict[str, Any]:
    """MailSim's own validation of the scenario (stores nothing) and, once the scenario is published, of its answer
    key: `{"scenario": ValidationResult, "answer_key": AnswerKeyValidation | None}`."""
    pack = load_pack(scenario_dir)
    out: dict[str, Any] = {"scenario": _call(api_url, controller_key, "POST", f"/v1/scenarios/{pack.key}/validate",
                                             {"source": pack.source, "fixtures": pack.fixtures}, client=client),
                           "answer_key": None}
    if pack.answer_key is not None:
        try:
            out["answer_key"] = _call(api_url, controller_key, "POST",
                                      f"/v1/scenarios/{pack.key}/answer-keys/validate", {"source": pack.answer_key},
                                      client=client)
        except MailSimApiError as exc:
            if exc.status != 404:  # 404: the scenario is not published yet, so the key cannot be checked
                raise
    return out


def publish_pack(api_url: str, controller_key: str, scenario_dir: str | Path, *,
                 client: httpx.Client | None = None) -> dict[str, Any]:
    """Publish the scenario version and its answer key. Idempotent for unchanged content; MailSim refuses a changed
    pack without a version bump (409)."""
    pack = load_pack(scenario_dir)
    version = _call(api_url, controller_key, "POST", "/v1/scenarios",
                    {"source": pack.source, "fixtures": pack.fixtures}, client=client)
    answer_key = None
    if pack.answer_key is not None:
        answer_key = _call(api_url, controller_key, "POST", f"/v1/scenarios/{pack.key}/answer-keys",
                           {"source": pack.answer_key}, client=client)
    return {"scenario_version": version, "answer_key": answer_key}


def start_mailsim_run(api_url: str, controller_key: str, scenario_dir: str | Path, *, agent_build: str | None = None,
                      publish: bool = True, client: httpx.Client | None = None) -> MailSimRun:
    """Publish the pack (unless `publish` is false), create and start a run, and return the agent's credential:
    a key bound to the scenario's agent mailbox, answered once by MailSim."""
    pack = load_pack(scenario_dir)
    if publish:
        publish_pack(api_url, controller_key, scenario_dir, client=client)
    body: dict[str, Any] = {"scenario_version": pack.version, "start": True}
    if agent_build:
        body["agent_build"] = agent_build
    created = _call(api_url, controller_key, "POST", f"/v1/scenarios/{pack.key}/runs", body, client=client)
    credential = created["agent_credentials"][0]
    return MailSimRun(run_id=created["run"]["id"], scenario_key=pack.key, scenario_version=pack.version,
                      mailbox_id=credential["mailbox_id"], mailbox_address=credential["mailbox_address"],
                      key_id=credential.get("key_id"), agent_key=credential["api_key"])


def advance(api_url: str, controller_key: str, run_id: str, seconds: int, *,
            client: httpx.Client | None = None) -> dict[str, Any]:
    """Advance the run's virtual clock; timed scenario events fire and personas reply."""
    return _call(api_url, controller_key, "POST", f"/v1/runs/{run_id}/clock/advance", {"seconds": seconds},
                 client=client)


def run_actions(api_url: str, controller_key: str, run_id: str, *, client: httpx.Client | None = None
                ) -> list[dict[str, Any]]:
    """The run's audit action log: one row per engine command, reads and refusals included."""
    return list(_call(api_url, controller_key, "GET", f"/v1/runs/{run_id}/actions", client=client))


def evaluate(api_url: str, evaluator_key: str, run_id: str, *, answer_key_version: int | None = None,
             client: httpx.Client | None = None) -> dict[str, Any]:
    """Grade the recorded run with its hidden answer key (completes it PASSED/FAILED). Answers the evaluation report:
    `verdict`, `outcomes` [{assertion_id, status, reason, ...}], ..."""
    body: dict[str, Any] = {}
    if answer_key_version is not None:
        body["answer_key_version"] = answer_key_version
    return dict(_call(api_url, evaluator_key, "POST", f"/v1/runs/{run_id}/evaluations", body, client=client))


def cancel_run(api_url: str, controller_key: str, run_id: str, *, client: httpx.Client | None = None) -> None:
    _call(api_url, controller_key, "POST", f"/v1/runs/{run_id}/cancel", client=client)
