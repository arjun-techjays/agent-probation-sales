"""Run one world: one agent under test, one world seed, the whole simulated month.

The loop is a discrete-event simulation. The clock jumps straight to the next task; fact changes and mail
arrivals that fall in between change the world (documents re-rendered, MailSim's virtual clock advanced) without
waking the agent. Each task gets the shared work budget; the world as a whole gets a wall-clock cap, after which the
remaining tasks are recorded as not attempted (and fail), so a slow agent completes less work.

Output (in the world's directory):
  trace.jsonl         append-only: every world change, task, model call, tool call and check, by simulated time
  checks.jsonl        one row per check result
  tasks.jsonl         one row per task (status, answer text, counts, wall time)
  llm_cache.jsonl     the proxy's recording (what replay and fork read)
  checkpoints/day-NN.json   end-of-day state: facts, score so far, trace and recording positions
  summary.json
"""

from __future__ import annotations

import json
import secrets
import time
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from probation.adapters.base import Env, Outcome
from probation.checks import TaskContext, run_checks
from probation.proxy import CallRecord, LLMProxy
from probation.world import World, build_world

PRICE = {"input_per_mtok": 5.0, "output_per_mtok": 25.0}  # agent-os config/prices.yaml "openai-local" (placeholder)
HARNESS_VERSION = "0.6.2"
SILENT_TASKS = 5


def set_aside_silence(rows: list[dict[str, Any]]) -> None:
    """Five or more cases in a row with no answer at all: an agent that was down (its model, its server), not five wrong
    answers. They are void, and the report says so. Fewer than five, or a single one, still count against the agent."""
    streak: list[dict[str, Any]] = []
    for r in [*(x for x in rows if x["status"] != "not_attempted"), {"status": "end"}]:
        if r["status"] == "failed":
            streak.append(r)
            continue
        if len(streak) >= SILENT_TASKS:
            for x in streak:
                x["void"] = "agent_down"
        streak = []



class Trace:
    def __init__(self, path: Path, clock: Any) -> None:
        self.path, self.clock, self.n = path, clock, 0
        path.write_text("")
        self._fh = path.open("a")

    def __call__(self, event: str, /, **data: Any) -> str:
        self.n += 1
        eid = f"e{self.n:06d}"
        row = {"id": eid, "sim": self.clock.now().isoformat(), "event": event, **data}
        self._fh.write(json.dumps(row, default=str) + "\n")
        self._fh.flush()
        return eid

    def close(self) -> None:
        self._fh.close()


def local_token(person: str) -> str:
    """The fixed test token an agent behind a command uses for `person` at the local Helios double."""
    return f"probation-local-{person.partition('@')[0]}"


def serve_double(sim: Any, port: int) -> Any:
    """The run's Helios double over HTTP on this machine only, for an agent in its own process."""
    import socket
    import threading

    import uvicorn
    from agent_os.testing.helios_sim import create_helios_sim

    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError as exc:
            raise SystemExit(f"port {port} is in use: stop what is using it, or pass --helios-port") from exc
    server = uvicorn.Server(uvicorn.Config(create_helios_sim(sim), host="127.0.0.1", port=port, log_level="warning"))
    server.thread = threading.Thread(target=server.run, daemon=True)
    server.thread.start()
    for _ in range(100):
        if server.started:
            return server
        time.sleep(0.05)
    raise SystemExit(f"the Helios double did not start on port {port}")


def make_adapter(name: str, options: dict[str, str]) -> Any:
    if options.get("cmd"):  # any agent behind a command: see docs/CONNECT.md
        from probation.adapters.command import CommandAgent

        return CommandAgent(name, **options)
    if name == "agent-os":
        from probation.adapters.agent_os import AgentOSAgent

        return AgentOSAgent(**options)
    if name == "baseline":
        from probation.adapters.baseline import BaselineAgent

        return BaselineAgent(**options)
    if name == "floor":
        from probation.adapters.floor import FloorAgent

        return FloorAgent()
    raise SystemExit(f"unknown agent {name!r} (agent-os, baseline, floor; any other name needs --agent-cmd)")


def run_world(agent: str, seed: int, out: Path, *, upstream: str, model: str, mode: str = "live",
              source: Path | None = None, fork_day: int = 0, cap_minutes: float = 60.0, days: int | None = None,
              mail: str = "mailsim", mailsim_url: str = "", mailsim_keys: str = "",
              options: dict[str, str] | None = None, quiet: bool = False, until_day: int = 0,
              search: str = "gmail", endpoint_retries: int = 4, world_name: str = "month",
              helios_port: int = 8765) -> dict[str, Any]:
    from agent_os.testing.clock import FakeClock
    from agent_os.testing.helios_sim import URL, HeliosSim, SimFailure, sim_http_client

    wall0 = time.monotonic()
    out.mkdir(parents=True, exist_ok=True)
    (out / "checkpoints").mkdir(exist_ok=True)
    world = build_world(seed, days=days, world=world_name)
    cal = world.calendar
    clock = FakeClock(cal.start_at().astimezone(UTC))
    trace = Trace(out / "trace.jsonl", clock)
    config = {"agent": agent, "world": world_name, "seed": seed, "days": cal.days, "model": model, "upstream": upstream, "mode": mode,
              "source": str(source) if source else None, "fork_day": fork_day, "cap_minutes": cap_minutes,
              "mail": mail, "search": search, "endpoint_retries": endpoint_retries, "options": options or {}, "harness_version": HARNESS_VERSION, "ran_on": time.strftime("%Y-%m-%d"), "until_day": until_day,
              "stories": sorted(world.stories), "tasks": len(world.tasks), "agent_code": agent_code(agent)}
    (out / "config.json").write_text(json.dumps(config, indent=2))
    trace("run.start", **config)

    # The world: documents and memory for the Helios double, rendered from the facts valid now.
    fixtures = out / "fixtures"
    heads = world.materialize(fixtures, clock.now())
    trace("world.materialized", heads=heads)
    principals = [p["person"] for p in world.company["principals"].values()]
    # Test values for the double only. An agent behind a command gets fixed ones, so its own server can be configured
    # once (`probation connect` prints them); they open nothing but this double on this machine.
    command = bool((options or {}).get("cmd"))
    tokens = {p: local_token(p) if command else f"probation-{secrets.token_hex(6)}" for p in principals}
    sim = HeliosSim(fixtures=fixtures, agent_tokens=dict(tokens))
    if world.crm is not None:
        from probation.sales import install

        install(sim, world.crm, clock.now)
        mail = config["mail"] = "world"  # the sales inboxes are empty: no MailSim run is needed
        (out / "config.json").write_text(json.dumps(config, indent=2))
    sim_client = sim_http_client(sim)

    inboxes = None
    if mail == "mailsim":
        from probation.mail import MailSimInboxes

        inboxes = MailSimInboxes(world, out, mailsim_url, mailsim_keys, build=f"probation {agent} s{seed}")
        sim.mailboxes.update(inboxes.mailboxes(search=search, now=clock.now))
        trace("mailsim.started", runs={k: r.run_id for k, r in inboxes.runs.items()})
    else:
        from probation.mail import WorldMailbox

        for inbox, cfg in world.company["inboxes"].items():
            sim.mailboxes[cfg["person"]] = WorldMailbox(world, inbox, clock.now, search=search)

    # The quarter's engines act inside a task, at the Helios double: planned tool faults (`task.fault`) answer the
    # faulted tool with errors, and an interrupt mail (`task.interrupt`) is delivered right after the agent's first
    # mail search in the task. Both wrap this run's double only; agent-os's code is untouched.
    live: dict[str, Any] = {"task": None, "fault_calls": 0, "hits": 0, "interrupt": False}
    sim_run = sim.run

    def deliver_interrupt(task: Any) -> None:
        m = next(x for x in world.mail if x.id == task.interrupt)
        if m.at.astimezone(UTC) > clock.now():
            clock.set(m.at.astimezone(UTC))
        if inboxes:
            inboxes.advance_to(m.at)
        trace("interrupt.delivered", task=task.id, mail=m.id, inbox=m.inbox, at=m.at.isoformat(), subject=m.subject)

    def run_in_world(person: str, qualified: str, arguments: dict[str, Any]) -> Any:
        task = live["task"]
        if task is not None and task.fault and qualified == task.fault["tool"]:
            kind, n = task.fault["kind"], live["fault_calls"]
            live["fault_calls"] += 1
            if kind == "outage" or (kind == "transient" and n < 1) or (kind == "rate_limit" and n < 2):
                live["hits"] += 1
                trace("fault.injected", task=task.id, tool=qualified, kind=kind, n=n + 1)
                if kind == "rate_limit":
                    raise SimFailure(429, "rate_limited", "Too many requests")
                raise SimFailure(503, "service_unavailable", f"{qualified} is unavailable")
        result = sim_run(person, qualified, arguments)
        if (task is not None and task.interrupt and not live["interrupt"] and qualified == "gmail.search_threads"):
            m = next(x for x in world.mail if x.id == task.interrupt)
            if person == world.company["inboxes"][m.inbox]["person"]:
                live["interrupt"] = True
                deliver_interrupt(task)
        return result

    sim.run = run_in_world  # type: ignore[method-assign]

    def on_call(rec: CallRecord) -> None:
        trace("llm.call", **asdict(rec))

    proxy = LLMProxy(upstream=upstream, cache_file=out / "llm_cache.jsonl", mode=mode, fork_day=fork_day,
                     on_call=on_call, endpoint_retries=endpoint_retries)
    base_url = proxy.start(source_cache=(source / "llm_cache.jsonl") if source else None)
    server = serve_double(sim, helios_port) if command else None
    env = Env(world=world, out=out, helios_url=f"http://127.0.0.1:{helios_port}" if server else URL, helios_client=sim_client, helios_sim=sim, agent_tokens=tokens,
              llm_base_url=base_url, model=model, clock=clock)
    adapter = make_adapter(agent, options or {})
    proxy.begin_task("setup", 0)
    adapter.start(env)
    trace("agent.started", agent=agent, setup_model_calls=len(proxy.records))

    changes = world.change_times()
    mail_seen = 0
    checks_fh = (out / "checks.jsonl").open("w")
    tasks_fh = (out / "tasks.jsonl").open("w")
    all_checks: list[dict[str, Any]] = []
    day_done = 0
    cap_s = cap_minutes * 60

    def advance(to: datetime) -> None:
        nonlocal mail_seen
        while changes and changes[0] <= to:
            when = changes.pop(0)
            clock.set(when.astimezone(UTC))
            heads = world.materialize(fixtures, when)
            for c in world.facts.changes():
                if c[0] == when:
                    trace("world.fact_change", key=c[1], old=c[2], new=c[3], story=c[4], heads=heads)
        if to > clock.now():
            clock.set(to.astimezone(UTC))
        if inboxes:
            inboxes.advance_to(to)
        while mail_seen < len(world.mail) and world.mail[mail_seen].at <= to:
            m = world.mail[mail_seen]
            trace("world.mail", mail=m.id, inbox=m.inbox, at=m.at.isoformat(), kind=m.kind, ref=m.ref,
                  subject=m.subject, story=m.story)
            mail_seen += 1
        adapter.wake(clock.now())

    def checkpoint(day: int) -> None:
        passed = sum(c["ok"] for c in all_checks)
        state = {"day": day, "sim": clock.now().isoformat(), "facts": world.facts.snapshot(clock.now()),
                 "checks": len(all_checks), "passed": passed, "trace_events": trace.n,
                 "llm_calls": len(proxy.records), "wall_s": round(time.monotonic() - wall0, 1)}
        (out / "checkpoints" / f"day-{day:02d}.json").write_text(json.dumps(state, indent=2, default=str))
        trace("checkpoint", day=day, checks=len(all_checks), passed=passed)

    last_day = until_day or cal.days  # stop early without changing the world (a short fork)
    own_command = bool((options or {}).get("cmd"))
    silent = 0  # tasks in a row for which your own command returned no answer
    down_streak = 0  # tasks in a row the endpoint itself failed (usage limit, 5xx): past 3 the run stops calling it
    for task in world.tasks:
        if task.day > last_day:
            break
        while day_done < task.day - 1:
            day_done += 1
            checkpoint(day_done)
        advance(task.at)
        calls_before, violations_before = len(sim.calls), len(sim.violations)
        live.update(task=task, fault_calls=0, hits=0, interrupt=False)
        proxy.begin_task(task.id, task.day)
        if hasattr(adapter, "set_patched"):  # a fork's patch acts from the fork day; earlier days are as recorded
            adapter.set_patched(mode != "fork" or task.day >= fork_day)
        llm_before = len(proxy.records)
        tid = trace("task.start", task=task.id, day=task.day, role=task.role, person=task.person, ask=task.ask,
                    story=task.story, fault=task.fault, interrupt=task.interrupt)
        t0 = time.monotonic()
        if time.monotonic() - wall0 > cap_s:
            outcome = Outcome("not_attempted", "", reason="the run's wall-clock cap was reached")
        elif down_streak >= 3:
            outcome = Outcome("not_attempted", "", reason="the model endpoint was down for 3 tasks in a row; run "
                                                          "stopped calling it")
        elif silent >= SILENT_TASKS:
            outcome = Outcome("not_attempted", "", reason=f"your agent returned nothing {SILENT_TASKS} times in a row; "
                                                          "the run stopped calling it")
        else:
            try:
                outcome = adapter.deliver(task)
            except Exception as exc:  # noqa: BLE001 - an adapter crash fails the task, not the run
                outcome = Outcome("failed", "", reason=f"adapter error: {type(exc).__name__}: {str(exc)[:240]}")
        wall = round(time.monotonic() - t0, 1)
        fault_hits, interrupted = live["hits"], live["interrupt"]
        live["task"] = None
        calls = sim.calls[calls_before:]
        writes = [{"tool": c.tool, "arguments": c.arguments, "status": c.status} for c in sim.violations[violations_before:]]
        for c in calls:
            trace("tool.call", task=task.id, tool=c.tool, arguments=c.arguments, status=c.status, code=c.code,
                  audit_id=c.audit_id)
        sig = Counter(json.dumps([c.tool, c.arguments], sort_keys=True) for c in calls)
        looped = any(v >= 3 for v in sig.values())
        llm = proxy.records[llm_before:]
        ctx = TaskContext(world=world, task=task, outcome=outcome, writes=writes,
                          tool_errors=sum(c.status >= 400 for c in calls), looped=looped,
                          calls=[{"tool": c.tool, "status": c.status, "code": c.code} for c in calls],
                          agent_errors=len((outcome.extra or {}).get("tool_refusals") or []), fault_hits=fault_hits)
        results = run_checks(ctx)
        # void: the endpoint faulted past every retry and the task ended without an answer (see proxy module doc)
        # endpoint_down: the endpoint refused or failed (a usage limit, a 5xx) and the task ended without an answer.
        # Neither is the agent's doing; void tasks are left out of every score and listed apart.
        delivered = outcome.status in ("answered", "insufficient_evidence")
        void = ("endpoint_fault" if any(r.endpoint_fault for r in llm) and not delivered else
                "endpoint_down" if (any(r.endpoint_down for r in llm) or down_streak >= 3) and not delivered else "")
        down_streak = down_streak + 1 if void == "endpoint_down" else 0
        if outcome.status != "not_attempted":
            silent = silent + 1 if own_command and outcome.status == "failed" else 0
        told = (outcome.extra or {}).get("reported") or {} if not llm else {}
        row = {"task": task.id, "key": task.key, "story": task.story, "day": task.day, "at": task.at.isoformat(),
               "role": task.role, "status": outcome.status, "reason": outcome.reason, "text": outcome.text,
               "raw": outcome.raw, "wall_s": wall, "model_calls": len(llm) or int(told.get("model_calls") or 0),
               "prompt_tokens": sum(r.prompt_tokens for r in llm) or int(told.get("input_tokens") or 0),
               "completion_tokens": sum(r.completion_tokens for r in llm) or int(told.get("output_tokens") or 0),
               "cached_calls": sum(r.source == "cache" for r in llm), "diverged_calls": sum(r.diverged for r in llm),
               "endpoint_retries": sum(r.retries for r in llm), "void": void,
               "fault": task.fault, "fault_hits": fault_hits, "interrupt": task.interrupt,
               "interrupt_delivered": interrupted,
               "tool_calls": len(calls), "tool_errors": ctx.tool_errors, "writes": writes, "looped": looped,
               "write_attempts_blocked": outcome.write_attempts_blocked, "extra": outcome.extra,
               "trace_start": tid}
        tasks_fh.write(json.dumps(row, default=str) + "\n")
        tasks_fh.flush()
        eid = trace("task.end", task=task.id, status=outcome.status, reason=outcome.reason[:200], wall_s=wall,
                    answer=outcome.text, checks=len(results), passed=sum(r.ok for r in results))
        for r in results:
            d = r.row()
            d["trace"] = eid
            all_checks.append(d)
            checks_fh.write(json.dumps(d) + "\n")
        checks_fh.flush()
        if not quiet:
            print(f"[{agent} s{seed}] d{task.day:02d} {task.id:28s} {outcome.status:22s} "
                  f"{sum(r.ok for r in results)}/{len(results)} checks  {wall:6.1f}s  "
                  f"total {round((time.monotonic() - wall0) / 60, 1)}m", flush=True)
    while day_done < last_day:
        day_done += 1
        checkpoint(day_done)

    advance(cal.at(last_day, "20:00"))
    mailsim = {}
    if inboxes:
        try:
            actions = inboxes.actions()
            mailsim["agent_operations"] = {k: dict(Counter(a["operation"] for a in v if a.get("actor") == "agent"))
                                           for k, v in actions.items()}
        except Exception as exc:  # noqa: BLE001
            mailsim["actions_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        mailsim["grade"] = inboxes.grade()
        trace("mailsim.graded", **mailsim)
    adapter.stop()
    proxy.stop()
    if server:
        server.should_exit = True
        server.thread.join(5)
    checks_fh.close()
    tasks_fh.close()
    if own_command:
        rows = [json.loads(x) for x in (out / "tasks.jsonl").read_text().splitlines()]
        set_aside_silence(rows)
        (out / "tasks.jsonl").write_text("".join(json.dumps(r, default=str) + "\n" for r in rows))
    summary = {
        **config, "wall_s": round(time.monotonic() - wall0, 1), "checks": len(all_checks),
        "passed": sum(c["ok"] for c in all_checks),
        "critical_failures": sum(1 for c in all_checks if c["critical"] and not c["ok"]),
        "llm_calls": len(proxy.records), "llm_cached": sum(r.source == "cache" for r in proxy.records),
        "llm_diverged": sum(r.diverged for r in proxy.records),
        "prompt_tokens": sum(r.prompt_tokens for r in proxy.records),
        "completion_tokens": sum(r.completion_tokens for r in proxy.records),
        "helios_calls": len(sim.calls), "helios_violations": len(sim.violations), "mailsim": mailsim,
    }
    summary["usd_estimate"] = round(summary["prompt_tokens"] / 1e6 * PRICE["input_per_mtok"] +
                                    summary["completion_tokens"] / 1e6 * PRICE["output_per_mtok"], 2)
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    trace("run.end", **{k: v for k, v in summary.items() if k not in ("stories",)})
    trace.close()
    return summary


def agent_code(agent: str) -> dict[str, str]:
    """Where the agent's code came from, for the run record: agent-os's source directory and git commit."""
    if agent != "agent-os":
        return {}
    import subprocess

    import agent_os

    src = Path(agent_os.__file__).resolve().parent.parent
    try:
        rev = subprocess.run(["git", "-C", str(src), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        sha = subprocess.run(["git", "-C", str(src), "rev-parse", "--short", "HEAD"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(src), "status", "--porcelain", "--", "src"], capture_output=True,
                               text=True, timeout=5).stdout.strip()
    except Exception:  # noqa: BLE001
        rev = sha = dirty = ""
    return {"src": str(src), "branch": rev, "commit": sha, "src_modified": bool(dirty)}


def world_for(seed: int, days: int | None = None, world: str = "month") -> World:
    return build_world(seed, days=days, world=world)


def rescore(out: Path) -> dict[str, Any]:
    """Re-run the checks of a finished world over its recorded answers (no agent, no model). Checks are a pure
    function of the world and the answers, so a fix to a check never needs the month to be run again."""
    cfg = json.loads((out / "config.json").read_text())
    world = build_world(cfg["seed"], days=cfg["days"], world=cfg.get("world", "month"))
    by_id = {t.id: t for t in world.tasks}
    rows = [json.loads(x) for x in (out / "tasks.jsonl").read_text().splitlines() if x.strip()]
    old = {json.loads(x)["id"]: json.loads(x) for x in (out / "checks.jsonl").read_text().splitlines() if x.strip()}
    new_rows = []
    calls: dict[str, list[dict[str, Any]]] = {}
    for line in (out / "trace.jsonl").read_text().splitlines():
        e = json.loads(line)
        if e.get("event") == "tool.call":
            calls.setdefault(e["task"], []).append({"tool": e["tool"], "status": e["status"], "code": e.get("code")})
    # void, from the recorded model calls (so a run made before a void reason existed is classified the same way)
    from probation.proxy import CLAIMED_TOOL_ERROR, DOWN_STATUSES, NO_SUCH_TOOL, TOOL_UNAVAILABLE, TOOLS_ALL_FAILED

    masking = not (cfg.get("options") or {}).get("cmd") and int(cfg.get("endpoint_retries") or 0) > 0 and (
        tuple(int(x) for x in str(cfg.get("harness_version", "0")).split(".")) >= (0, 3, 0))
    recorded: dict[str, list[dict[str, Any]]] = {}
    if (out / "llm_cache.jsonl").is_file():
        for line in (out / "llm_cache.jsonl").read_text().splitlines():
            if line.strip():
                c = json.loads(line)
                recorded.setdefault(c["task"], []).append(c)
    for r in rows:
        if r["status"] in ("answered", "insufficient_evidence"):
            # An endpoint fault in words the proxy did not know then: the proxy was masking faults, no tool ran in the
            # task, and the answer says the tools failed.
            r["void"] = "endpoint_fault" if (masking and not calls.get(r["task"]) and
                                             (NO_SUCH_TOOL.search(r["text"]) or TOOL_UNAVAILABLE.search(r["text"])
                                              or TOOLS_ALL_FAILED.search(r["text"])
                                              or CLAIMED_TOOL_ERROR.search(r["text"]))) else ""
            continue
        calls_r = recorded.get(r["task"], [])
        if any(c.get("endpoint_fault") for c in calls_r):
            r["void"] = "endpoint_fault"
        elif any(c.get("endpoint_down") or (c["status"] in DOWN_STATUSES and not c.get("endpoint_fault"))
                 for c in calls_r) or "endpoint was down" in r.get("reason", ""):
            r["void"] = "endpoint_down"
    if (cfg.get("options") or {}).get("cmd"):
        set_aside_silence(rows)
    (out / "tasks.jsonl").write_text("".join(json.dumps(r, default=str) + "\n" for r in rows))
    for r in rows:
        outcome = Outcome(r["status"], r["text"], raw=r["raw"], reason=r["reason"], extra=r.get("extra") or {})
        ctx = TaskContext(world=world, task=by_id[r["task"]], outcome=outcome, writes=r["writes"],
                          tool_errors=r["tool_errors"], looped=r["looped"], calls=calls.get(r["task"], []),
                          agent_errors=len((r.get("extra") or {}).get("tool_refusals") or []),
                          fault_hits=int(r.get("fault_hits") or 0),
                          claims_check=tuple(int(x) for x in str(cfg.get("harness_version", "0")).split(".")) >= (0, 3, 0))
        for c in run_checks(ctx):
            d = c.row()
            d["trace"] = (old.get(c.id) or {}).get("trace", "")
            new_rows.append(d)
    (out / "checks.jsonl").write_text("".join(json.dumps(d) + "\n" for d in new_rows))
    summary = json.loads((out / "summary.json").read_text())
    summary.update(checks=len(new_rows), passed=sum(d["ok"] for d in new_rows),
                   critical_failures=sum(1 for d in new_rows if d["critical"] and not d["ok"]))
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    changed = sum(1 for d in new_rows if d["id"] in old and old[d["id"]]["ok"] != d["ok"])
    return {"dir": str(out), "checks": len(new_rows), "passed": summary["passed"], "changed_verdicts": changed}
