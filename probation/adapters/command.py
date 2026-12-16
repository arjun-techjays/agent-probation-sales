"""Any agent behind a command: the way in for an agent the harness does not know, such as BOS.

For each task the command is started once, given one JSON object on stdin, and must print one JSON object on stdout
(docs/CONNECT.md has the fields). It reads the company through the Helios double, served over HTTP on this machine.
How the agent works, its SOPs included, is its own business: only the answer and the calls it makes are scored.
"""

from __future__ import annotations

import json
import os
import secrets
import signal
import subprocess
import sys
from datetime import datetime
from typing import Any

from probation.adapters.base import Env, Outcome
from probation.world import Task



def agent_env() -> dict[str, str]:
    """The developer's environment without the harness's own Python, so `python` in their command is theirs."""
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONDONTWRITEBYTECODE")}
    own = os.path.dirname(sys.executable)
    env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if p != own) if sys.prefix != sys.base_prefix \
        else env.get("PATH", "")
    return env


STATUSES = ("answered", "insufficient_evidence", "failed")


class CommandAgent:
    def __init__(self, name: str, cmd: str, timeout: str = "600") -> None:
        self.name, self.cmd, self.timeout = name, cmd, float(timeout)

    def start(self, env: Env) -> None:
        self.env, self.run_id = env, f"run-{secrets.token_hex(4)}"
        self.log = (env.out / "agent-stderr.log").open("w")

    def request(self, task: Task) -> dict[str, Any]:
        world, p = self.env.world, self.env.world.company["principals"][task.role]
        return {"protocol": 1, "run_id": self.run_id, "task_id": task.id, "trigger": task.vars.get("trigger", "question"),
                "now": self.env.clock.now().astimezone(world.calendar.tz).isoformat(),
                "timezone": world.calendar.timezone,
                "person": {"email": p["person"], "name": p["name"], "title": p["title"]},
                "company": world.company["org"]["name"], "brief": world.company["brief"], "ask": task.ask,
                "helios": {"url": self.env.helios_url, "agent_token": self.env.agent_tokens[task.person]},
                "llm": {"base_url": self.env.llm_base_url, "model": self.env.model}, "time_limit_s": self.timeout}

    def deliver(self, task: Task) -> Outcome:
        self.log.write(f"=== {task.id}\n")
        self.log.flush()
        # its own process group, so a timeout also stops whatever the command started
        proc = subprocess.Popen(self.cmd, shell=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log,
                                text=True, start_new_session=True, env=agent_env())
        try:
            stdout, _ = proc.communicate(json.dumps(self.request(task)), timeout=self.timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            return Outcome("failed", "", reason=f"no answer within {self.timeout:.0f} s")
        if proc.returncode:
            return Outcome("failed", "", reason=f"the agent command exited with code {proc.returncode} (agent-stderr.log)")
        return parse_reply(stdout)

    def wake(self, when: datetime) -> None:
        pass

    def approval_result(self, request_id: str, approved: bool) -> None:
        pass

    def stop(self) -> None:
        self.log.close()


def parse_reply(stdout: str) -> Outcome:
    """The reply is all of stdout, or its last line when the command printed other things first."""
    data: Any = None
    for text in (stdout, (stdout.strip().splitlines() or [""])[-1]):
        try:
            data = json.loads(text)
            break
        except ValueError:
            continue
    if not isinstance(data, dict):
        return Outcome("failed", "", reason="the agent command printed no JSON object on stdout")
    status, answer = data.get("status"), data.get("answer", "")
    if status not in STATUSES or not isinstance(answer, str):
        return Outcome("failed", "", raw=data, reason=f"bad reply: status must be one of {', '.join(STATUSES)} and answer "
                                                      "must be text")
    usage = {k: data[k] for k in ("model_calls", "input_tokens", "output_tokens")
             if isinstance(data.get(k), int) and not isinstance(data.get(k), bool) and data[k] >= 0}
    return Outcome(status, answer, raw=data, reason=str(data.get("reason") or "")[:300],
                   model_calls=usage.get("model_calls", 0), extra={"reported": usage})
