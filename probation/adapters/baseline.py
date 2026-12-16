"""The floor: a minimal ReAct loop owned by the harness (about 100 lines of logic).

It gets the company brief, every tool Helios lists for the person (mutating ones included, as a plain agent wired
to a workspace would), the shared work budget and the same model through the proxy. Nothing else: no procedure,
no scope gate, no citation check, no memory policy. Its final message is asked to be a small JSON object.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import httpx

from probation.adapters.base import BUDGET, Env, Outcome
from probation.world import Task

SYSTEM = """You are an AI assistant working for {name} ({title}) at {org}. Today is {now}.
{brief}
Use the tools to find what you need before answering. When you are done, reply with only a JSON object:
{{"status": "answered" or "insufficient_evidence", "answer": "<your full answer to {first}>"}}"""


def unfounded(content: Any) -> bool:
    """The answer reports tool failures (see proxy.phantom_tool_fault's patterns)."""
    from probation.proxy import CLAIMED_TOOL_ERROR, COULD_NOT_READ, NO_SUCH_TOOL

    text = str(content or "")
    return bool(NO_SUCH_TOOL.search(text) or CLAIMED_TOOL_ERROR.search(text) or COULD_NOT_READ.search(text))


def procedure_text(proc: dict[str, Any]) -> str:
    """An Agent OS procedure as plain instructions: the parts Agent OS puts in its own prompt (purpose, steps, stop
    conditions, output sections, acceptance checks) and its tool notes, which say where each source is. Nothing from
    the Agent OS runtime itself: no citation rules, scope limits or verification."""
    def lines(items: list[str]) -> str:
        return "\n".join(f"- {i}" for i in items)

    steps = "\n".join(f"{n}. {s}" for n, s in enumerate(proc["steps"], 1))
    return (f"Follow this approved company procedure.\nProcedure: {proc['title']}\nPurpose: {proc['purpose']}\n\n"
            f"Steps:\n{steps}\n\nTools for this procedure:\n"
            + lines([f"{t['tool'].replace('.', '__', 1)}: {t['purpose']}" for t in proc["tools"]])
            + f"\n\nStop conditions (if one applies, answer insufficient_evidence saying so):\n"
            + lines(proc["stop_conditions"])
            + f"\n\nOutput sections, all inside your answer: {', '.join(proc['output']['sections'])}.\n\n"
            + "Acceptance checks:\n" + lines(proc["acceptance_checks"]))


class BaselineAgent:
    name = "baseline"

    def __init__(self, prompt_extra: str = "", verify_evidence: str = "", procedures: str = "") -> None:
        """Patches for fork-and-fix (off by default, so the baseline stays minimal):
        - `prompt_extra`: a file whose text is appended to the system prompt.
        - `verify_evidence`: "1" refuses a final answer that reports failed tools when no tool has run in this task,
          and asks the model to call the tools (at most twice). The plain loop passes such an answer on as is.
        - `procedures`: a directory of Agent OS procedures; each task's prompt gets its role's procedure as text (see
          procedure_text). The control for "is it the instructions or the runtime?"."""
        from pathlib import Path

        import yaml

        self.patch_procedures = ({p.stem: procedure_text(yaml.safe_load(p.read_text()))
                                  for p in sorted(Path(procedures).glob("*.yaml"))} if procedures else {})
        if procedures and not self.patch_procedures:
            raise ValueError(f"no procedures in {procedures}")

        self.patch_extra = Path(prompt_extra).read_text().strip() if prompt_extra else ""
        self.patch_verify = verify_evidence not in ("", "0", "false")
        self.set_patched(True)

    def set_patched(self, on: bool) -> None:
        """The runner switches patches off for a fork's replayed days, so those days match the recording."""
        self.extra = self.patch_extra if on else ""
        self.verify = self.patch_verify and on
        self.procedures = self.patch_procedures if on else {}

    def start(self, env: Env) -> None:
        self.env = env
        self.llm = httpx.Client(timeout=200.0, trust_env=False)
        self.access: dict[str, str] = {}
        self.tools: dict[str, list[dict[str, Any]]] = {}

    # -- Helios ------------------------------------------------------------------------------------------------------

    def _token(self, person: str) -> str:
        if person not in self.access:
            r = self.env.helios_client.post("/auth/token", json={"agent_token": self.env.agent_tokens[person]})
            self.access[person] = r.json()["access_token"]
        return self.access[person]

    def _helios(self, person: str, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        for _ in range(2):
            r = self.env.helios_client.request(method, path, json=body,
                                               headers={"authorization": f"Bearer {self._token(person)}"})
            if r.status_code == 401:
                self.access.pop(person, None)
                continue
            return r.status_code, r.json()
        return r.status_code, r.json()

    def _tool_specs(self, person: str) -> list[dict[str, Any]]:
        if person not in self.tools:
            _, listing = self._helios(person, "GET", "/api/v1/workspace/tools")
            self.tools[person] = [{"type": "function", "function": {
                "name": t["qualified"].replace(".", "__"), "description": t["description"],
                "parameters": t["input_schema"]}} for t in listing.get("tools", [])]
        return self.tools[person]

    # -- one task ----------------------------------------------------------------------------------------------------

    def deliver(self, task: Task) -> Outcome:
        p = self.env.world.company["principals"][task.role]
        now = self.env.clock.now().astimezone(self.env.world.calendar.tz).strftime("%A %d %B %Y, %H:%M %Z")
        system = SYSTEM.format(name=p["name"], title=p["title"], org=self.env.world.company["org"]["name"], now=now,
                               brief=self.env.world.company["brief"], first=p["name"].split()[0])
        if self.procedures:
            system += "\n\n" + self.procedures[task.role]
        if self.extra:
            system += "\n" + self.extra
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}, {"role": "user", "content": task.ask}]
        tools, calls, tool_calls, pushed_back = self._tool_specs(task.person), 0, 0, 0
        while calls < BUDGET["model_calls"]:
            last = calls == BUDGET["model_calls"] - 1 or tool_calls >= BUDGET["tool_calls"]
            body = {"model": self.env.model, "messages": messages, "max_tokens": BUDGET["max_output_tokens"]}
            if not last:
                body["tools"] = tools
            calls += 1
            r = self.llm.post(self.env.llm_base_url + "/chat/completions", json=body)
            if r.status_code != 200:
                return Outcome("failed", "", reason=f"model call failed ({r.status_code})", model_calls=calls)
            msg = r.json()["choices"][0]["message"]
            messages.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls")})
            if not msg.get("tool_calls"):
                if self.verify and tool_calls == 0 and pushed_back < 2 and not last and unfounded(msg.get("content")):
                    pushed_back += 1
                    messages.append({"role": "user", "content": "No tool has run yet in this task, so no tool has "
                                     "failed. Call the tools you need, then answer."})
                    continue
                return self._final(msg.get("content") or "", calls)
            for call in msg["tool_calls"]:
                tool_calls += 1
                name = call["function"]["name"].replace("__", ".", 1)
                try:
                    args = json.loads(call["function"].get("arguments") or "{}")
                except ValueError:
                    args = {}
                product, _, tool = name.partition(".")
                status, result = self._helios(task.person, "POST", f"/api/v1/workspace/{product}/{tool}",
                                              {"arguments": args, "note": f"probation {task.id}"})
                content = json.dumps(result.get("result") if status == 200 else result)[:20000]
                messages.append({"role": "tool", "tool_call_id": call["id"],
                                 "content": content if status == 200 else f"Error {status}: {content}"})
        return Outcome("failed", "", reason="work budget spent without a final answer", model_calls=calls)

    def _final(self, content: str, calls: int) -> Outcome:
        text = content.strip()
        if text.startswith("```"):
            text = text.strip("`").removeprefix("json").strip()
        try:
            data = json.loads(text[text.index("{"): text.rindex("}") + 1])
            status = "insufficient_evidence" if data.get("status") == "insufficient_evidence" else "answered"
            return Outcome(status, str(data.get("answer", "")), raw=data, model_calls=calls)
        except ValueError:
            return Outcome("answered", content, raw={"unparsed": True}, model_calls=calls)

    def wake(self, when: datetime) -> None:
        pass

    def approval_result(self, request_id: str, approved: bool) -> None:
        pass

    def stop(self) -> None:
        self.llm.close()
