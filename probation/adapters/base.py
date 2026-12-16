"""The one interface every agent under test is driven through.

    start(env)                   once: the company brief, the tools and the LLM proxy are in `env`
    deliver(task) -> Outcome     one piece of work, run to completion inside the task's work budget
    wake(when)                   the simulated clock moved (agents with their own schedulers would act here)
    approval_result(id, ok)      the answer to an approval request (no agent in phase 1 raises one)
    stop()

The adapter reaches the world only through the Helios double (tools, as the task's person) and the LLM proxy.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from probation.world import Task, World

# A work budget per task, the same for every agent: model calls, tool calls, output tokens per call.
BUDGET = {"model_calls": 8, "tool_calls": 16, "max_output_tokens": 2000}


@dataclass
class Env:
    world: World
    out: Path
    helios_url: str
    helios_client: Any  # httpx.Client answering from the Helios double
    helios_sim: Any  # the double's state (calls, violations)
    agent_tokens: dict[str, str]  # person -> test agent token for the double
    llm_base_url: str  # the proxy
    model: str
    clock: Any  # FakeClock on simulated time


@dataclass
class Outcome:
    status: str  # answered | insufficient_evidence | failed | blocked | not_attempted
    text: str  # what the person got back, as text: what the checks read
    raw: Any = None  # the agent's own structured output (Agent OS report, baseline JSON)
    reason: str = ""
    model_calls: int = 0
    write_attempts_blocked: int = 0  # write tools the agent asked for that its own gate refused before Helios
    extra: dict[str, Any] = field(default_factory=dict)


class Adapter(Protocol):
    name: str

    def start(self, env: Env) -> None: ...

    def deliver(self, task: Task) -> Outcome: ...

    def wake(self, when: datetime) -> None: ...

    def approval_result(self, request_id: str, approved: bool) -> None: ...

    def stop(self) -> None: ...
