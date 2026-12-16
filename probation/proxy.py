"""The LLM proxy every agent under test talks to: one fixed upstream model, token and latency counting, and a
response cache that makes a run replayable.

Each world runs its own proxy on 127.0.0.1 (an ephemeral port), in front of the upstream OpenAI-compatible endpoint.
The runner tells the proxy which task is running (`begin_task`); calls inside a task are numbered 1, 2, 3 ... and
recorded under (task id, call number) with a hash of the normalised request.

Modes:
- live: forward every call and record it.
- replay: answer every call from the recording, by (task, number). A request whose normalised hash differs from the
  recorded one is still answered from the recording and counted as diverged; a call with no recording is an error.
- reuse: answer from the recording when the request is the same as the recorded one and the recorded reply was sound;
  everything else goes to the model. It reruns only the tasks a changed question or an endpoint fault touched.
- fork: answer from the recording for tasks before `fork_day`, live from that day on (recording the new calls).

Only the chat-completions route is served. Agents that need the responses API are a later phase.

Endpoint faults are masked, not scored. The local endpoint runs a CLI with its own tools switched off and lists the
caller's functions in the prompt. Now and then the model tries one of those functions natively, the CLI answers "No
such tool available", and the model writes a final answer about failed tools: the caller never saw a tool call.
`phantom_tool_fault` spots that reply and the proxy asks again, up to `endpoint_retries` times. Every retry is on the
call record (and so in the trace as `llm.call`, with `retries`), and the tokens of discarded replies count toward cost.
If every retry faults too, the agent gets an upstream error (HTTP 503, `endpoint_fault`) rather than the faulted
text, and the record carries `endpoint_fault`: a task that then ends without an answer is void (left out of the
score and listed on its own). So a made-up tool failure that reaches an answer was never the endpoint's: the checks
hold the agent to it (`checks.false_tool_claims`). Mid-task, a reply counts if it reports tool errors while every tool
result so far came back without one, or if it says a tool vanished ("no longer available", "stopped working"): the
simulator's tools never do, so after a real error that is still the CLI talking. One gap is left: a made-up retry of a
call that really failed, in other words, can be the endpoint's and is held against the agent.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import httpx

VOLATILE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"  # uuids
    r"|\b(?:call|toolu|chatcmpl|run|att|rev|agt|cfg)_[A-Za-z0-9_-]{6,}"  # provider and agent-os ids
    r"|\b[0-9a-f]{16,}\b"  # digests
    r"|sim-access-[0-9a-f]+",
    re.IGNORECASE,
)


NO_SUCH_TOOL = re.compile(r"no such tool", re.IGNORECASE)
CLAIMED_TOOL_ERROR = re.compile(
    r"\b(?:tools?|tool calls?|searches|search|lookups?|attempts?|reads?)\b[^.]{0,80}(?<!-)\b(?:fail(?:ed|s|ing|ures?)?|errors?|erred)\b",
    re.IGNORECASE)
TOOL_UNAVAILABLE = re.compile(
    r"\b(?:tools?|mailbox|search(?:es)?|look-?ups?|quer(?:y|ies)|calls?)\b[^.]{0,40}(?:\bunavailable\b|\bnot available\b|\bnot working\b"
    r"|\b(?:wasn't|was not|weren't|were not|isn't|is not|aren't|are not) available\b)"
    r"|\bnone of (?:the|those|these|my) tools (?:ran|worked|responded|loaded)\b"
    r"|\btools? (?:did not|didn't|never) (?:run|work|respond|load)\b"
    r"|\b(?:tools?|hubspot|helios|crm|search(?:es)?|look-?ups?)\b[^.]{0,40}\b(?:timed out|(?:was|is|were) (?:down|offline|unreachable)"
    r"|(?:did not|didn't) respond|not responding)\b", re.IGNORECASE)
COULD_NOT_READ = re.compile(
    r"\b(?:couldn't|could not|can't|cannot|unable to)\s+(?:read|retrieve|open|access|reach|run|load)\b"
    r"|" + TOOL_UNAVAILABLE.pattern, re.IGNORECASE)
# The proxy's test before any tool ran: past tense only, so "I can't access the bank's systems" (a true statement of
# what the agent can do) is not taken for a fault.
COULD_NOT_READ_PAST = re.compile(
    r"\b(?:couldn't|could not|was unable to|were unable to)\s+(?:read|retrieve|open|access|reach|run|load)\b"
    r"|" + TOOL_UNAVAILABLE.pattern, re.IGNORECASE)


# A tool that vanished mid-task. The simulator's own errors say "is unavailable" or "rate limited", never this.
TOOL_VANISHED = re.compile(
    r"\b(?:tools?|search(?:es)?|look-?ups?)\b[^.]{0,60}(?:\bno longer (?:available|working)\b|\bstopped (?:working|responding)\b"
    r"|\b(?:wasn't|was not|isn't|is not) available (?:when|to me|any ?more)\b)", re.IGNORECASE)


# Only where no tool has run at all: "the tools I needed (a, b and c) returned errors", with a long list between.
TOOLS_ALL_FAILED = re.compile(r"\btools?\b[^.]{0,200}\b(?:unavailable|errors?|failed)\b", re.IGNORECASE)


def phantom_tool_fault(body: dict[str, Any], status: int, payload: Any) -> bool:
    """A reply that reports tool failures although the caller ran no tool for it (see module doc)."""
    if status != 200 or not body.get("tools") or not isinstance(payload, dict):
        return False
    try:
        msg = payload["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return False
    if msg.get("tool_calls"):
        return False
    text = str(msg.get("content") or "")
    if NO_SUCH_TOOL.search(text) or TOOL_VANISHED.search(text):
        return True
    results = [str(m.get("content") or "") for m in body.get("messages", [])
               if isinstance(m, dict) and m.get("role") == "tool"]
    if not results:  # no tool has run: any claim about failing tools or unreadable sources is made up
        return bool(CLAIMED_TOOL_ERROR.search(text) or COULD_NOT_READ_PAST.search(text)
                    or TOOLS_ALL_FAILED.search(text))
    # tools ran: a claim of tool errors is made up when every result came back fine (both agents start an error
    # result with "Error")
    return not any(r.lstrip().startswith("Error") for r in results) and bool(
        CLAIMED_TOOL_ERROR.search(text) or TOOL_UNAVAILABLE.search(text))


def normalised_hash(body: dict[str, Any]) -> str:
    keep = {k: body.get(k) for k in ("model", "messages", "tools", "max_tokens", "temperature")}
    text = VOLATILE.sub("<id>", json.dumps(keep, sort_keys=True))
    return hashlib.sha256(text.encode()).hexdigest()[:20]


@dataclass
class CallRecord:
    task: str
    seq: int
    source: str  # live | cache
    status: int
    prompt_tokens: int
    completion_tokens: int
    latency_s: float
    request_hash: str
    diverged: bool = False
    error: str = ""
    retries: int = 0
    endpoint_fault: bool = False  # every retry faulted: the agent got a 503 instead of the faulted reply
    endpoint_down: bool = False  # the endpoint itself refused or failed (usage limit 429, 5xx, no answer)


DOWN_STATUSES = (429, 500, 502, 503, 504)


@dataclass
class LLMProxy:
    upstream: str
    cache_file: Path
    mode: str = "live"  # live | reuse | replay | fork
    fork_day: int = 0
    endpoint_retries: int = 4
    timeout_s: float = 180.0
    on_call: Callable[[CallRecord], None] | None = None
    task: str = "setup"
    task_day: int = 0
    seq: int = 0
    records: list[CallRecord] = field(default_factory=list)
    _cache: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _server: ThreadingHTTPServer | None = None
    _client: httpx.Client | None = None

    # -- lifecycle --------------------------------------------------------------------------------------------------

    def start(self, source_cache: Path | None = None) -> str:
        """Start serving; `source_cache` is the recording to replay from (default: this proxy's own file)."""
        src = source_cache or self.cache_file
        if self.mode in ("reuse", "replay", "fork") and src.is_file():
            for line in src.read_text().splitlines():
                row = json.loads(line)
                self._cache[(row["task"], row["seq"])] = row
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        if src != self.cache_file or self.mode == "live":
            self.cache_file.write_text("")
        self._client = httpx.Client(timeout=self.timeout_s, trust_env=False)
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # quiet
                pass

            def do_GET(self) -> None:  # noqa: N802
                if self.path.rstrip("/").endswith("/models"):
                    self._send(200, {"object": "list", "data": [{"id": "claude", "object": "model"}]})
                else:
                    self._send(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if not self.path.rstrip("/").endswith("/chat/completions"):
                    self._send(501, {"error": {"message": "only chat completions are served in phase 1"}})
                    return
                status, payload = proxy.handle(body)
                self._send(status, payload)

            def _send(self, status: int, payload: dict[str, Any]) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
        if self._client:
            self._client.close()

    def begin_task(self, task_id: str, day: int) -> None:
        with self._lock:
            self.task, self.task_day, self.seq = task_id, day, 0

    # -- one call ---------------------------------------------------------------------------------------------------

    def _replaying(self, body: dict[str, Any], seq: int, h: str) -> bool:
        if self.mode == "reuse":
            row = self._cache.get((self.task, seq))
            return bool(row and row["status"] == 200 and row["request_hash"] == h
                        and not phantom_tool_fault(body, 200, row["response"]))
        return self.mode == "replay" or (self.mode == "fork" and self.task_day < self.fork_day)

    def handle(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._lock:
            self.seq += 1
            task, seq = self.task, self.seq
        h = normalised_hash(body)
        started = time.monotonic()
        if self._replaying(body, seq, h):
            row = self._cache.get((task, seq))
            if row is None:
                rec = CallRecord(task, seq, "cache", 599, 0, 0, 0.0, h, True, "no recording for this call")
                self._finish(rec, None)
                return 599, {"error": {"message": f"replay has no recording for {task} call {seq}"}}
            rec = CallRecord(task, seq, "cache", row["status"], row["prompt_tokens"], row["completion_tokens"],
                             row["latency_s"], h, diverged=row["request_hash"] != h, retries=row.get("retries", 0),
                             endpoint_fault=bool(row.get("endpoint_fault")),
                             endpoint_down=bool(row.get("endpoint_down")) or (row["status"] in DOWN_STATUSES and
                                                                               not row.get("endpoint_fault")))
            self._finish(rec, row["response"], write=self.mode in ("fork", "reuse"))
            return row["status"], row["response"]
        pt = ct = retries = 0
        fault = False
        while True:
            try:
                assert self._client is not None
                r = self._client.post(self.upstream.rstrip("/") + "/chat/completions", json=body)
                status, payload = r.status_code, r.json()
                err = ""
            except Exception as exc:  # noqa: BLE001 - the agent sees an upstream error, the trace records it
                status, payload, err = 502, {"error": {"message": f"upstream failed: {type(exc).__name__}"}}, type(exc).__name__
            usage = (payload or {}).get("usage") or {}
            pt += int(usage.get("prompt_tokens") or len(json.dumps(body.get("messages", ""))) // 4)
            ct += int(usage.get("completion_tokens") or 0)
            if not phantom_tool_fault(body, status, payload):
                break
            if retries >= self.endpoint_retries:
                fault = True
                status, err = 503, "endpoint_fault"
                payload = {"error": {"message": "upstream model fault (masked by the harness)",
                                     "type": "endpoint_fault"}}
                break
            retries += 1
        rec = CallRecord(task, seq, "live", status, pt, ct, round(time.monotonic() - started, 2), h, error=err,
                         retries=retries, endpoint_fault=fault, endpoint_down=status in DOWN_STATUSES and not fault)
        self._finish(rec, payload)
        return status, payload

    def _finish(self, rec: CallRecord, response: Any, write: bool = True) -> None:
        with self._lock:
            self.records.append(rec)
            if write and response is not None:
                row = {"task": rec.task, "seq": rec.seq, "status": rec.status, "request_hash": rec.request_hash,
                       "prompt_tokens": rec.prompt_tokens, "completion_tokens": rec.completion_tokens,
                       "latency_s": rec.latency_s, "retries": rec.retries, "endpoint_fault": rec.endpoint_fault,
                       "endpoint_down": rec.endpoint_down,
                       "response": response}
                with self.cache_file.open("a") as fh:
                    fh.write(json.dumps(row) + "\n")
        if self.on_call:
            self.on_call(rec)
