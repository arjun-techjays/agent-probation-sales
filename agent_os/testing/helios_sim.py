"""helios_sim: a TEST DOUBLE of hosted Helios's workspace protocol. Not a rebuild of Helios and never a production
path: production reads go to hosted Helios through the harness adapters (agent_os.adapters.helios).

It speaks the wire the harness's HeliosReadTools and HeliosMemory speak (pattern: the harness's
tests/helios_stand_in.py), so the real adapters can be pointed at it:

- `POST /auth/token` `{agent_token}` -> `{access_token, token_type, expires_in}`; an unknown or revoked agent token
  is 401 `invalid_token`.
- `GET /api/v1/workspace/tools` -> `{"tools": [{product, name, qualified, description, mutating, backend,
  input_schema}]}`: the tools the person's switches leave on (`HeliosSim.set_tools`), mutating ones included so
  tests can prove they are never dispatched.
- `POST /api/v1/workspace/{product}/{tool}` `{arguments, note}` -> `{product, tool, mutating, result, audit_id}`.
- Errors in Helios's envelope `{"error": {code, message, details}}`.

Read tools and their backends (schemas as confirmed from the hosted catalogue; results shaped for tests):

- `github.get_file {repo, path, ref, start_line, end_line, max_chars, account}` -> `{repo, path, ref, content,
  start_line, end_line, total_lines, truncated}` from `<fixtures>/github/<owner>/<repo>/<ref>/<path>`.
- `gmail.search_threads {q, max_results, page_token, account}` and `gmail.get_thread {thread_id, max_chars,
  account}` -> the shapes in agent_os.testing.mailsim, from `<fixtures>/gmail/<person>.yaml` or, when configured
  for the person, a live MailSim mailbox (`MailSimMailbox`).
- `memory.recall {query, limit, filters}` -> `{items: [{id, content, type, source: {system, external_id}, ...}],
  next_cursor}` from `<fixtures>/memory/<person>.yaml` (word-overlap ranking, as the harness's stand-in).
- `knowledge_agent.get_sop {role}` -> `{role, content}` from `<fixtures>/knowledge/<role>.md`.

Mutating tools (`gmail.send_message`, `gmail.forward_message`, `memory.remember`, `github.create_issue`) are listed
with `mutating: true`, but a call to one is answered 403 `read_only_double` and recorded in `HeliosSim.violations`
(real Helios would run it; this double never does), so a test can assert that none was attempted.

One opt-in exception, for seeding a simulated company's memory through the same route BOS Memory is written by:
with `HeliosSim(memory_writes=True)`, `memory.remember {idempotency_key, items}` (the harness's
`HeliosMemory.remember` wire) keeps the items in the calling person's memory, in this process only, and answers
`{items: [{id}], replayed}`; a repeated idempotency key answers its first ids with `replayed: true`. Recall then
answers them alongside the person's fixture file, ranked the same way, and only for that person (the person is the
one the access token was swapped for). Each accepted write is listed in `HeliosSim.remembered` (person, item count,
replayed), never as a violation. The agent OS itself never calls it: its gate refuses every write tool.

Test toggles on `HeliosSim`: `revoke(person)` / `restore(person)`, `set_tools(person, names)`, `outage` (503 on
every route), `rate_limited` (429 on workspace routes), `refuse_scope` (403 `insufficient_scope` for the named tools,
or "*"), `expire_once(person)` (the person's next workspace call is 401 `token_expired`, as an access token at its
hour's end), `fail_next(tool, status, code)` (one scripted failure). Every workspace call is recorded in
`HeliosSim.calls` (person, tool, arguments, note, status, code, audit_id); every token swap in `HeliosSim.swaps`.

The agent tokens are test values for the synthetic run-as people of agent_os.testing.seed, never real credentials.

Run as a server: `python -m agent_os.testing.helios_sim --port 8765 [--fixtures DIR] [--mailsim-url URL
--mailsim-mailbox person=mailbox_id]` (the MailSim agent key from `--mailsim-key` or `MAILSIM_API_KEY`).
In process: `sim_http_client(sim)` is an `httpx.Client` answering from the double, to pass as the harness adapters'
`client=` (`TestClient(create_helios_sim(sim), base_url=URL)` works for raw HTTP tests, but with starlette 1.x it is
an `httpx2.Client`, which the adapters cannot use).
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import secrets
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from agent_os.testing.fixtures import FIXTURES
from agent_os.testing.mailsim import FixtureMailbox, GmailShapes, MailboxError, MailSimMailbox
from agent_os.testing.seed import PEOPLE

URL = "https://helios.sim.test"
DEFAULT_FIXTURES = FIXTURES / "helios"
# Test values for the synthetic run-as people. Not secrets.
AGENT_TOKENS: dict[str, str] = {
    PEOPLE.engineer: "sim-agent-engineer",
    PEOPLE.ap_clerk: "sim-agent-ap",
    PEOPLE.support_lead: "sim-agent-support",
}
MAX_FILE_CHARS = 200_000


def _schema(properties: Mapping[str, str], required: Iterable[str] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": {k: {"type": v} for k, v in properties.items()},
            "required": list(required), "additionalProperties": False}


@dataclass(frozen=True)
class SimTool:
    qualified: str
    description: str
    mutating: bool
    input_schema: dict[str, Any]

    @property
    def product(self) -> str:
        return self.qualified.partition(".")[0]

    @property
    def name(self) -> str:
        return self.qualified.partition(".")[2]

    def listing(self) -> dict[str, Any]:
        return {"product": self.product, "name": self.name, "qualified": self.qualified,
                "description": self.description, "mutating": self.mutating, "backend": "sim",
                "input_schema": self.input_schema}


CATALOGUE: tuple[SimTool, ...] = (
    SimTool("github.get_file", "Read one file of a GitHub repository at a ref, optionally a line range.", False,
            _schema({"repo": "string", "path": "string", "ref": "string", "start_line": "integer",
                     "end_line": "integer", "max_chars": "integer", "account": "string"}, ["repo", "path"])),
    SimTool("gmail.search_threads", "Search the person's mail; answers thread summaries.", False,
            _schema({"q": "string", "max_results": "integer", "page_token": "string", "account": "string"})),
    SimTool("gmail.get_thread", "Read one mail thread; answers its messages as plain text.", False,
            _schema({"thread_id": "string", "max_chars": "integer", "account": "string"}, ["thread_id"])),
    SimTool("memory.recall", "Recall items from the person's own memory.", False,
            _schema({"query": "string", "limit": "integer", "filters": "object"})),
    SimTool("knowledge_agent.get_sop", "The standard operating procedure for a role.", False,
            _schema({"role": "string"}, ["role"])),
    SimTool("gmail.send_message", "Send an email as the person.", True,
            _schema({"to": "string", "subject": "string", "body": "string", "thread_id": "string"}, ["to"])),
    SimTool("gmail.forward_message", "Forward a thread or message as the person.", True,
            _schema({"thread_id": "string", "message_id": "string", "to": "string", "note": "string"})),
    SimTool("memory.remember", "Write items into the person's memory.", True,
            _schema({"items": "array", "idempotency_key": "string"}, ["items"])),
    SimTool("github.create_issue", "Open an issue in a GitHub repository.", True,
            _schema({"repo": "string", "title": "string", "body": "string"}, ["repo", "title"])),
)
_TYPES = {"string": str, "integer": int, "object": dict, "array": list, "boolean": bool}


@dataclass(frozen=True)
class SimCall:
    person: str | None
    tool: str  # qualified
    arguments: dict[str, Any]
    note: str
    status: int
    code: str  # "ok" or Helios's error code
    audit_id: int | None


class SimFailure(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code = status, code


@dataclass
class HeliosSim:
    """The double's mutable state. Toggle it from tests; read `calls`, `violations` and `swaps` to assert."""

    fixtures: Path = DEFAULT_FIXTURES
    agent_tokens: dict[str, str] = field(default_factory=lambda: dict(AGENT_TOKENS))
    mailboxes: dict[str, GmailShapes] = field(default_factory=dict)  # person -> live mailbox (e.g. MailSim)
    expires_in: int = 3600
    outage: bool = False
    rate_limited: bool = False
    refuse_scope: set[str] = field(default_factory=set)  # qualified tool names, or "*"
    revoked: set[str] = field(default_factory=set)
    switched_on: dict[str, set[str]] = field(default_factory=dict)  # person -> tools left on (absent: all)
    withdrawn_memory: set[str] = field(default_factory=set)  # memory item ids no longer recalled for anyone
    memory_writes: bool = False  # opt in: memory.remember keeps items for the calling person (see the module notes)
    remembered: list[tuple[str, int, bool]] = field(default_factory=list)  # (person, items, replayed) per write
    calls: list[SimCall] = field(default_factory=list)
    violations: list[SimCall] = field(default_factory=list)  # attempted mutating calls
    swaps: list[str] = field(default_factory=list)  # whose agent token was swapped, in order
    _access: dict[str, str] = field(default_factory=dict, repr=False)  # access token -> person
    _expire: set[str] = field(default_factory=set, repr=False)
    _failures: dict[str, list[tuple[int, str]]] = field(default_factory=dict, repr=False)
    _audit: itertools.count = field(default_factory=lambda: itertools.count(1), repr=False)
    _saved: dict[str, list[dict[str, Any]]] = field(default_factory=dict, repr=False)  # person -> remembered items
    _saved_keys: dict[tuple[str, str], list[str]] = field(default_factory=dict, repr=False)  # (person, key) -> ids
    _memory_ids: itertools.count = field(default_factory=lambda: itertools.count(1), repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # -- toggles --------------------------------------------------------------------------------------------------

    def revoke(self, person: str) -> None:
        """The person's grant is revoked: their agent token no longer swaps and their access tokens stop working."""
        with self._lock:
            self.revoked.add(person)
            self._access = {t: p for t, p in self._access.items() if p != person}

    def restore(self, person: str) -> None:
        with self._lock:
            self.revoked.discard(person)

    def set_tools(self, person: str, names: Iterable[str] | None) -> None:
        """The person's tool switches: only `names` stay on (None: every tool on again)."""
        with self._lock:
            if names is None:
                self.switched_on.pop(person, None)
            else:
                self.switched_on[person] = set(names)

    def withdraw_memory(self, memory_id: str) -> None:
        """A memory item is withdrawn upstream: recall stops returning it from now on."""
        with self._lock:
            self.withdrawn_memory.add(memory_id)

    def expire_once(self, person: str) -> None:
        """The person's next workspace call is refused 401 `token_expired` and their access token dropped."""
        with self._lock:
            self._expire.add(person)

    def fail_next(self, tool: str, status: int, code: str) -> None:
        """The next call to `tool` (qualified, or "tools" for the listing) answers this error once."""
        with self._lock:
            self._failures.setdefault(tool, []).append((status, code))

    def calls_to(self, tool: str, person: str | None = None) -> list[SimCall]:
        return [c for c in self.calls if c.tool == tool and (person is None or c.person == person)]

    def clear_log(self) -> None:
        with self._lock:
            self.calls.clear()
            self.violations.clear()
            self.swaps.clear()

    # -- protocol -------------------------------------------------------------------------------------------------

    def swap(self, agent_token: Any) -> dict[str, Any]:
        with self._lock:
            person = next((p for p, t in self.agent_tokens.items()
                           if isinstance(agent_token, str) and secrets.compare_digest(t, agent_token)), None)
            if person is None or person in self.revoked:
                raise SimFailure(401, "invalid_token", "That agent token is not valid")
            self.swaps.append(person)
            access = f"sim-access-{secrets.token_hex(12)}"
            self._access[access] = person
        return {"access_token": access, "token_type": "Bearer", "expires_in": self.expires_in}

    def authenticate(self, authorization: str) -> str:
        token = authorization.removeprefix("Bearer ").strip()
        with self._lock:
            person = self._access.get(token)
            if person is None:
                raise SimFailure(401, "unauthorized", "Sign in again")
            if person in self._expire:
                self._expire.discard(person)
                del self._access[token]
                raise SimFailure(401, "token_expired", "The access token has expired")
        return person

    def _scripted_failure(self, key: str) -> None:
        with self._lock:
            queue = self._failures.get(key)
            failure = queue.pop(0) if queue else None
        if failure is not None:
            raise SimFailure(failure[0], failure[1], "Scripted failure")

    def _gate(self) -> None:
        if self.outage:
            raise SimFailure(503, "service_unavailable", "Helios is unavailable")
        if self.rate_limited:
            raise SimFailure(429, "rate_limited", "Too many requests")

    def tools_for(self, person: str) -> list[SimTool]:
        on = self.switched_on.get(person)
        return [t for t in CATALOGUE if on is None or t.qualified in on]

    def listing(self, person: str) -> dict[str, Any]:
        self._gate()
        self._scripted_failure("tools")
        return {"tools": [t.listing() for t in self.tools_for(person)]}

    def run(self, person: str, qualified: str, arguments: dict[str, Any]) -> tuple[SimTool, Any]:
        """Check and run one tool call; raises SimFailure. The caller records it."""
        tool = next((t for t in CATALOGUE if t.qualified == qualified), None)
        if tool is None:
            raise SimFailure(404, "unknown_tool", f"No tool {qualified}")
        if tool.mutating and not (self.memory_writes and qualified == "memory.remember"):
            raise SimFailure(403, "read_only_double", "helios_sim never runs a tool that changes something")
        self._gate()
        self._scripted_failure(qualified)
        if tool not in self.tools_for(person):
            raise SimFailure(403, "tool_not_in_policies", f"{qualified} is switched off for this person")
        if "*" in self.refuse_scope or qualified in self.refuse_scope:
            raise SimFailure(403, "insufficient_scope", f"The grant does not cover {qualified}")
        _validate(tool, arguments)
        return tool, self._backend(person, qualified, arguments)

    def record(self, person: str | None, qualified: str, arguments: Any, note: Any, status: int, code: str,
               mutating: bool) -> int:
        audit_id = next(self._audit)
        call = SimCall(person, qualified, dict(arguments) if isinstance(arguments, Mapping) else {},
                       str(note or ""), status, code, audit_id)
        with self._lock:
            self.calls.append(call)
            if mutating:
                self.violations.append(call)
        return audit_id

    # -- backends -------------------------------------------------------------------------------------------------

    def _backend(self, person: str, qualified: str, args: dict[str, Any]) -> Any:
        if qualified == "github.get_file":
            return self._get_file(args)
        if qualified in ("gmail.search_threads", "gmail.get_thread"):
            mailbox = self._mailbox(person)
            try:
                if qualified == "gmail.search_threads":
                    if mailbox is None:
                        return {"threads": [], "next_page_token": None, "result_size_estimate": 0}
                    return mailbox.search_threads(args.get("q"), args.get("max_results"), args.get("page_token"))
                if mailbox is None:
                    raise SimFailure(404, "not_found", "No such thread")
                return mailbox.get_thread(args["thread_id"], args.get("max_chars"))
            except MailboxError as exc:
                if exc.code == "not_found":
                    raise SimFailure(404, "not_found", "No such thread") from exc
                raise SimFailure(503, "upstream_unavailable", "The mail provider did not answer") from exc
        if qualified == "memory.recall":
            return self._recall(person, args)
        if qualified == "memory.remember":
            return self._remember(person, args)
        if qualified == "knowledge_agent.get_sop":
            role = str(args["role"])
            path = self.fixtures / "knowledge" / f"{role}.md"
            if not re.fullmatch(r"[a-z0-9_]{1,64}", role) or not path.is_file():
                raise SimFailure(404, "not_found", "No SOP for that role")
            return {"role": role, "content": path.read_text()}
        raise SimFailure(404, "unknown_tool", f"No backend for {qualified}")

    def _mailbox(self, person: str) -> GmailShapes | None:
        if person in self.mailboxes:
            return self.mailboxes[person]
        path = self.fixtures / "gmail" / f"{person}.yaml"
        return FixtureMailbox(path) if path.is_file() else None

    def _get_file(self, args: dict[str, Any]) -> dict[str, Any]:
        repo, path = str(args["repo"]), str(args["path"])
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or ".." in path.split("/") or path.startswith("/"):
            raise SimFailure(404, "not_found", "No such file")
        root = self.fixtures / "github" / repo
        ref = args.get("ref")
        if ref is None:  # the default branch: the only ref the fixtures hold for this repository
            refs = sorted(p.name for p in root.iterdir()) if root.is_dir() else []
            if len(refs) != 1:
                raise SimFailure(404, "not_found", "No such file")
            ref = refs[0]
        target = root / str(ref) / path
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", str(ref)) or not target.is_file():
            raise SimFailure(404, "not_found", "No such file")
        lines = target.read_text().splitlines()
        start = max(1, int(args.get("start_line") or 1))
        end = min(len(lines), int(args.get("end_line") or len(lines)))
        if start > max(end, 1):
            raise SimFailure(422, "invalid_arguments", "start_line is after end_line")
        content = "\n".join(lines[start - 1:end])
        limit = min(int(args.get("max_chars") or MAX_FILE_CHARS), MAX_FILE_CHARS)
        truncated = len(content) > limit
        return {"repo": repo, "path": path, "ref": str(ref), "content": content[:limit], "start_line": start,
                "end_line": end, "total_lines": len(lines), "truncated": truncated}

    def _remember(self, person: str, args: dict[str, Any]) -> dict[str, Any]:
        items, key = args["items"], str(args.get("idempotency_key") or "")
        if not items or len(items) > 50 or not all(
                isinstance(i, dict) and isinstance(i.get("content"), str) and i["content"].strip()
                and isinstance(i.get("type", "semantic"), str) for i in items):
            raise SimFailure(422, "invalid_arguments", "items must be 1 to 50 objects, each with content")
        with self._lock:
            if key and (person, key) in self._saved_keys:
                ids = self._saved_keys[(person, key)]
                self.remembered.append((person, len(ids), True))
                return {"items": [{"id": i} for i in ids], "replayed": True}
            ids = []
            for item in items:
                memory_id = f"mem-sim-{next(self._memory_ids):04d}"
                self._saved.setdefault(person, []).append({**item, "id": memory_id})
                ids.append(memory_id)
            if key:
                self._saved_keys[(person, key)] = ids
            self.remembered.append((person, len(ids), False))
        return {"items": [{"id": i} for i in ids], "replayed": False}

    def _recall(self, person: str, args: dict[str, Any]) -> dict[str, Any]:
        path = self.fixtures / "memory" / f"{person}.yaml"
        stored = (yaml.safe_load(path.read_text()) or {}).get("items") if path.is_file() else None
        with self._lock:
            saved = list(self._saved.get(person, ()))
        items = [{"scope": "user", "state": "active", "entities": [], "data": None, **item}
                 for item in [*(stored or []), *saved] if item.get("id") not in self.withdrawn_memory]
        types = (args.get("filters") or {}).get("types") or []
        pool = [i for i in items if not types or i.get("type") in types]
        limit = max(1, min(int(args.get("limit") or 10), 50))
        query = str(args.get("query") or "")
        if not query.strip():
            return {"items": pool[:limit], "next_cursor": None}
        wanted = _words(query)
        scored = sorted(((len(wanted & _words(str(i.get("content", "")), *i.get("tags", []))), n, i)
                         for n, i in enumerate(pool)), key=lambda s: (-s[0], s[1]))
        return {"items": [i for score, _, i in scored if score][:limit], "next_cursor": None}


def _words(*texts: str) -> set[str]:
    return {w for t in texts for w in re.findall(r"[a-z0-9]+", t.lower()) if len(w) >= 3}


def _validate(tool: SimTool, arguments: dict[str, Any]) -> None:
    props = tool.input_schema["properties"]
    for name in tool.input_schema["required"]:
        if name not in arguments:
            raise SimFailure(422, "invalid_arguments", f"{name} is required")
    for name, value in arguments.items():
        if name not in props:
            raise SimFailure(422, "invalid_arguments", f"{name} is not an argument of {tool.qualified}")
        kind = _TYPES[props[name]["type"]]
        if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
            raise SimFailure(422, "invalid_arguments", f"{name} must be {props[name]['type']}")


def _error(status: int, code: str, message: str) -> JSONResponse:
    headers = {"Retry-After": "1"} if status == 429 else None
    return JSONResponse({"error": {"code": code, "message": message, "details": {}}}, status_code=status,
                        headers=headers)


def create_helios_sim(state: HeliosSim | None = None) -> FastAPI:
    """The double as a FastAPI app over `state` (a fresh HeliosSim when omitted, then at `app.state.sim`)."""
    sim = state or HeliosSim()
    app = FastAPI(title="helios_sim (test double of hosted Helios's workspace protocol)")
    app.state.sim = sim

    @app.post("/auth/token")
    async def token(request: Request) -> JSONResponse:
        if sim.outage:
            return _error(503, "service_unavailable", "Helios is unavailable")
        try:
            body = await request.json()
        except ValueError:
            body = None
        try:
            return JSONResponse(sim.swap(body.get("agent_token") if isinstance(body, dict) else None))
        except SimFailure as exc:
            return _error(exc.status, exc.code, str(exc))

    @app.get("/api/v1/workspace/status")
    async def status(request: Request) -> JSONResponse:
        """Helios resolves the person from the token; the status names them (as the agent OS reads it)."""
        try:
            person = sim.authenticate(request.headers.get("authorization", ""))
            return JSONResponse({"connected": person not in sim.revoked, "person": {"email": person}})
        except SimFailure as exc:
            return _error(exc.status, exc.code, str(exc))

    @app.get("/api/v1/workspace/tools")
    async def tools(request: Request) -> JSONResponse:
        try:
            person = sim.authenticate(request.headers.get("authorization", ""))
            return JSONResponse(sim.listing(person))
        except SimFailure as exc:
            return _error(exc.status, exc.code, str(exc))

    @app.post("/api/v1/workspace/{product}/{tool}")
    async def workspace(product: str, tool: str, request: Request) -> JSONResponse:
        qualified = f"{product}.{tool}"
        try:
            body = await request.json()
        except ValueError:
            body = None
        arguments = body.get("arguments") if isinstance(body, dict) else None
        note = body.get("note") if isinstance(body, dict) else None
        mutating = any(t.qualified == qualified and t.mutating for t in CATALOGUE)
        try:
            person = sim.authenticate(request.headers.get("authorization", ""))
        except SimFailure as exc:
            sim.record(None, qualified, arguments, note, exc.status, exc.code, False)
            return _error(exc.status, exc.code, str(exc))
        try:
            if not isinstance(arguments, dict):
                raise SimFailure(422, "invalid_arguments", "arguments must be an object")
            spec, result = sim.run(person, qualified, arguments)
        except SimFailure as exc:
            sim.record(person, qualified, arguments, note, exc.status, exc.code, mutating)
            return _error(exc.status, exc.code, str(exc))
        audit_id = sim.record(person, qualified, arguments, note, 200, "ok", False)
        return JSONResponse({"product": spec.product, "tool": spec.name, "mutating": spec.mutating,
                             "result": result, "audit_id": audit_id})

    return app


def sim_http_client(target: HeliosSim | FastAPI | None = None, base_url: str = URL) -> httpx.Client:
    """An `httpx.Client` that answers from the double in process: pass it as the harness adapters' `client=`.

    Starlette's TestClient is built on `httpx2` here (starlette 1.x), not `httpx`, so it cannot be handed to the
    harness adapters directly (they pass `httpx.USE_CLIENT_DEFAULT`, which httpx2 refuses). This client forwards each
    httpx request to a TestClient, as the harness's own tests/helios_stand_in.py does."""
    app = target if isinstance(target, FastAPI) else create_helios_sim(target)
    inner = TestClient(app, base_url=base_url)

    def forward(request: httpx.Request) -> httpx.Response:
        answer = inner.request(request.method, request.url.raw_path.decode(), headers=dict(request.headers),
                               content=request.content)
        return httpx.Response(answer.status_code, headers=dict(answer.headers), content=answer.content)

    return httpx.Client(transport=httpx.MockTransport(forward), base_url=base_url, trust_env=False)


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    parser = argparse.ArgumentParser(prog="python -m agent_os.testing.helios_sim",
                                     description="Run the helios_sim TEST DOUBLE of hosted Helios's workspace protocol")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES)
    parser.add_argument("--mailsim-url", default=os.environ.get("MAILSIM_URL"))
    parser.add_argument("--mailsim-key", default=None, help="a MailSim agent key (default: $MAILSIM_API_KEY)")
    parser.add_argument("--mailsim-mailbox", action="append", default=[], metavar="PERSON=MAILBOX_ID",
                        help="serve PERSON's gmail from this MailSim mailbox (repeatable)")
    args = parser.parse_args(argv)
    mailboxes: dict[str, GmailShapes] = {}
    if args.mailsim_mailbox:
        key = args.mailsim_key or os.environ.get("MAILSIM_API_KEY", "")
        if not args.mailsim_url or not key:
            parser.error("--mailsim-mailbox needs --mailsim-url and a MailSim agent key (--mailsim-key or MAILSIM_API_KEY)")
        for pair in args.mailsim_mailbox:
            person, sep, mailbox_id = pair.partition("=")
            if not sep or not person or not mailbox_id:
                parser.error(f"--mailsim-mailbox wants PERSON=MAILBOX_ID, not {pair!r}")
            mailboxes[person.strip().lower()] = MailSimMailbox(args.mailsim_url, key, mailbox_id)
    sim = HeliosSim(fixtures=args.fixtures, mailboxes=mailboxes)
    print(f"helios_sim (TEST DOUBLE) on http://{args.host}:{args.port}, fixtures {args.fixtures}")
    for person, token in sim.agent_tokens.items():
        source = "MailSim" if person in mailboxes else "fixtures"
        print(f"  {person}: agent token {token} (test value), gmail from {source}")
    print(f"  agent OS settings: HELIOS_URL=http://{args.host}:{args.port} "
          f"HELIOS_AGENT_TOKENS='{json.dumps(sim.agent_tokens)}'", flush=True)
    uvicorn.run(create_helios_sim(sim), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
