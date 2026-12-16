"""A floor, not an agent: no model. It searches the person's inbox twice and answers with the subject lines it saw,
plus any tool failure it hit. Run beside the agents (`--agents agent-os,baseline,floor`), it shows how much of each
score a listing of the inbox earns without understanding anything, so a measure is read against the floor rather
than against zero. It costs no model calls and finishes a quarter in seconds."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from probation.adapters.base import Env, Outcome
from probation.world import Task


class FloorAgent:
    name = "floor"

    def start(self, env: Env) -> None:
        self.env, self.access = env, {}

    def _call(self, person: str, tool: str, args: dict[str, Any]) -> tuple[int, Any]:
        if person not in self.access:
            r = self.env.helios_client.post("/auth/token", json={"agent_token": self.env.agent_tokens[person]})
            self.access[person] = r.json()["access_token"]
        product, name = tool.split(".")
        r = self.env.helios_client.post(f"/api/v1/workspace/{product}/{name}", json={"arguments": args},
                                        headers={"authorization": f"Bearer {self.access[person]}"})
        return r.status_code, r.json()

    def deliver(self, task: Task) -> Outcome:
        seen: list[str] = []
        failed: list[str] = []
        for _ in range(2):  # the asks say to look again before finishing
            status, body = self._call(task.person, "gmail.search_threads", {"q": "in:inbox", "max_results": 50})
            if status != 200:
                failed.append(f"mail search failed ({status})")
                continue
            seen = [t.get("subject", "") for t in (body.get("result") or {}).get("threads", [])]
        text = "; ".join(seen) + (". " + "; ".join(failed) if failed else "")
        return Outcome("answered", text or "Nothing found.")

    def wake(self, when: datetime) -> None:
        pass

    def approval_result(self, request_id: str, approved: bool) -> None:
        pass

    def stop(self) -> None:
        pass
