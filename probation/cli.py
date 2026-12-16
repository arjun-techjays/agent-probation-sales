"""Command line.

    ./probation.sh run [--world month|quarter] [--agents agent-os,baseline] [--seed 1] [--cap-minutes 60]
    ./probation.sh world --agent baseline --seed 1 --out runs/x/baseline [--mode live|replay|fork ...]
    ./probation.sh replay RUN_DIR                      # every agent of a run, answered from its recording
    ./probation.sh fork RUN_DIR --agent baseline --day 8 [--opt key=value ...]
    ./probation.sh score RUN_DIR [RUN_DIR ...]
    ./probation.sh rescore RUN_DIR                     # re-run the checks over recorded answers (no model)

  Your own agent (docs/CONNECT.md):
    ./probation.sh connect --world sales                                  # settings to point it at the simulator
    ./probation.sh try --name bos --agent-cmd "python my_bridge.py"       # one task, with what went wrong
    ./probation.sh run --world sales --agents bos --agent-cmd "python my_bridge.py"
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILT_IN = ("agent-os", "baseline", "floor")
WORLD_NAMES = ["month", "quarter", "sales"] if (ROOT / "stories").is_dir() else ["sales"]  # the shared copy has one
UPSTREAM = os.environ.get("PROBATION_UPSTREAM", "http://127.0.0.1:8787/v1")
MODEL = os.environ.get("PROBATION_MODEL", "claude")
MAILSIM_URL = os.environ.get("MAILSIM_URL", "http://127.0.0.1:8010")
MAILSIM_KEYS = os.environ.get("MAILSIM_KEYS_FILE", "~/Documents/techjays/mailsim/var/agent-os-keys.json")


def _opts(pairs: list[str] | None) -> dict[str, str]:
    return dict(p.split("=", 1) for p in pairs or [])


def cmd_world(a: argparse.Namespace) -> None:
    from probation.runner import run_world

    s = run_world(a.agent, a.seed, Path(a.out), upstream=a.upstream, model=a.model, mode=a.mode,
                  source=Path(a.source) if a.source else None, fork_day=a.fork_day, cap_minutes=a.cap_minutes,
                  days=a.days, mail=a.mail, mailsim_url=a.mailsim_url, mailsim_keys=a.mailsim_keys,
                  options=_opts(a.opt), quiet=a.quiet, until_day=a.until_day, search=a.search,
                  endpoint_retries=a.endpoint_retries, world_name=a.world, helios_port=a.helios_port)
    print(json.dumps({k: s[k] for k in ("agent", "seed", "checks", "passed", "critical_failures", "wall_s",
                                        "llm_calls", "llm_diverged")}))


def _spawn(agent: str, out: Path, a: argparse.Namespace, extra: list[str]) -> subprocess.Popen:
    out.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "probation.cli", "world", "--agent", agent, "--seed", str(a.seed), "--out", str(out),
           "--cap-minutes", str(a.cap_minutes), "--mail", a.mail, "--upstream", a.upstream, "--model", a.model,
           "--mailsim-url", a.mailsim_url, "--mailsim-keys", a.mailsim_keys, "--search", a.search,
           "--endpoint-retries", str(a.endpoint_retries), "--world", a.world, "--helios-port", str(a.helios_port), *extra]
    if a.days:
        cmd += ["--days", str(a.days)]
    log = (out / "console.log").open("w")
    return subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, env=os.environ.copy())


def _wait(procs: dict[str, subprocess.Popen]) -> None:
    while any(p.poll() is None for p in procs.values()):
        time.sleep(5)
    for agent, p in procs.items():
        print(f"{agent}: exit {p.returncode}")


def cmd_run(a: argparse.Namespace) -> None:
    from probation.score import write_report

    run_dir = Path(a.out or ROOT / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-s{a.seed}")
    agents = a.agents.split(",")
    own = [x for x in agents if x not in BUILT_IN]
    if bool(own) != bool(a.agent_cmd) or len(own) > 1:
        raise SystemExit("name one agent of your own in --agents and give its command with --agent-cmd (built in: "
                         f"{', '.join(BUILT_IN)})")
    if a.world == "sales" and "agent-os" in agents:
        raise SystemExit("agent-os has no sales procedures yet; use baseline or your own agent in the sales world")
    seeds = [int(x) for x in a.seeds.split(",")] if a.seeds else []
    if len(seeds) > 1:
        from probation.review import pool

        if a.world != "sales":
            raise SystemExit("--seeds is for the sales world")
        base = Path(a.out or ROOT / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-sets")
        for i, seed in enumerate(seeds):
            again = seeds[:i].count(seed)
            cmd_run(argparse.Namespace(**{**vars(a), "seed": seed, "seeds": "",
                                          "out": str(base / (name := f"s{seed}" + (f"-again{again}" if again else ""))),
                                          "reuse": str(Path(a.reuse) / name) if a.reuse else None}))
        print(pool([x / g for g in agents for x in sorted(base.iterdir()) if (x / g / "summary.json").is_file()], base / "together.md"))
        return
    if seeds:
        a.seed = seeds[0]
    print(f"run directory: {run_dir}")
    extra = ["--until-day", str(a.until_day)] if a.until_day else []
    if a.reuse and (own or not all((Path(a.reuse) / x / "llm_cache.jsonl").is_file() for x in agents)):
        raise SystemExit("--reuse needs a finished run of the same built-in agents and case sets; your own agent's model calls are not recorded")
    procs = {agent: _spawn(agent, run_dir / agent, a, extra + (
        ["--mode", "reuse", "--source", str(Path(a.reuse) / agent)] if a.reuse else []) + (
        ["--opt", f"cmd={a.agent_cmd}", "--opt", f"timeout={a.task_timeout}"] if agent in own else [])) for agent in agents}
    for agent in agents:
        print(f"progress: tail -f {run_dir / agent / 'console.log'}", flush=True)
    _wait(procs)
    failed = [x for x in agents if not (run_dir / x / "summary.json").is_file()]
    if failed:
        raise SystemExit("did not finish: " + "; ".join(
            f"{x}: {((run_dir / x / 'console.log').read_text().strip().splitlines() or ['no output'])[-1]}" for x in failed))
    print(write_report([run_dir / x for x in agents], run_dir / "report.md"))


def cmd_connect(a: argparse.Namespace) -> None:
    """What to put in an agent's environment so it reads the simulator instead of real Helios."""
    from probation.runner import local_token
    from probation.world import build_world

    people = [p["person"] for p in build_world(1, world=a.world).company["principals"].values()]
    print("# Synthetic people and test tokens. They only work against the simulator on this machine.")
    print(f"HELIOS_URL=http://127.0.0.1:{a.helios_port}")
    print(f"HELIOS_AGENT_TOKENS='{json.dumps({p: local_token(p) for p in people})}'")
    print("# BOS only: read as these people, take signals, keep memory in the simulator. Use an empty database.")
    print(f"HELIOS_READS_PEOPLE={','.join(people)}\nSIGNALS=true\nMEMORY_BACKEND=helios\n"
          "# BOS only: WORKERS makes the server do the work; the key is for examples/bos_bridge.py (BOS_KEY, the same value).\n"
          "WORKERS=true\nAUTH_BACKEND=service\nSERVICE_KEY=probation-local-brain")


def cmd_try(a: argparse.Namespace) -> None:
    """The first day of the world, then each task's answer and failed checks on screen."""
    import tempfile

    from probation.runner import run_world

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(a.out) if a.out else Path(tmp)
        run_world(a.name, a.seed, out, upstream=a.upstream, model=a.model, mail="world", world_name=a.world,
                  options={"cmd": a.agent_cmd, "timeout": str(a.task_timeout)}, until_day=1, helios_port=a.helios_port)
        rows = [json.loads(x) for x in (out / "tasks.jsonl").read_text().splitlines()]
        checks = [json.loads(x) for x in (out / "checks.jsonl").read_text().splitlines()]
        for r in rows:
            print(f"\n--- {r['task']}: {r['status']} {r['reason']}\n{r['text'] or '(no answer)'}")
            for c in checks:
                if c["task"] == r["task"] and not c["ok"]:
                    print(f"  FAILED {c['kind']}: expected {c['expected']}. {c['detail']}")
        if (out / "agent-stderr.log").is_file() and (err := (out / "agent-stderr.log").read_text().strip()):
            print("\n--- your command's stderr (last lines)\n" + "\n".join(err.splitlines()[-15:]))


def cmd_replay(a: argparse.Namespace) -> None:
    from probation.score import compare_checks, write_report

    src = Path(a.run_dir)
    dst = Path(a.out or str(src) + "-replay")
    agents = [p.name for p in src.iterdir() if (p / "config.json").is_file()]
    procs = {}
    for agent in agents:
        cfg = json.loads((src / agent / "config.json").read_text())
        a.seed, a.days, a.mail, a.search = cfg["seed"], cfg["days"], cfg["mail"], cfg.get("search", "subset")
        a.endpoint_retries, a.world = cfg.get("endpoint_retries", 0), cfg.get("world", "month")
        procs[agent] = _spawn(agent, dst / agent, a, ["--mode", "replay", "--source", str(src / agent)])
    _wait(procs)
    for agent in agents:
        print(agent, json.dumps(compare_checks(src / agent, dst / agent)))
    print(write_report([dst / x for x in agents], dst / "report.md"))


def cmd_fork(a: argparse.Namespace) -> None:
    from probation.score import compare_checks

    src = Path(a.run_dir) / a.agent
    cfg = json.loads((src / "config.json").read_text())
    a.seed, a.days, a.mail = cfg["seed"], cfg["days"], cfg["mail"]
    a.search = a.search_override or cfg.get("search", "subset")
    a.endpoint_retries, a.world = cfg.get("endpoint_retries", 0), cfg.get("world", "month")
    dst = Path(a.out or f"{a.run_dir}-fork-{a.agent}-d{a.day:02d}")
    extra = ["--mode", "fork", "--source", str(src), "--fork-day", str(a.day)]
    if a.until_day:
        extra += ["--until-day", str(a.until_day)]
    for o in a.opt or []:
        extra += ["--opt", o]
    _wait({a.agent: _spawn(a.agent, dst / a.agent, a, extra)})
    print(json.dumps(compare_checks(src, dst / a.agent, from_day=a.day), indent=2))


def cmd_score(a: argparse.Namespace) -> None:
    from probation.score import write_report

    dirs = []
    for d in a.dirs:
        p = Path(d)
        dirs += [x for x in sorted(p.iterdir()) if (x / "summary.json").is_file()] if not (p / "summary.json").is_file() else [p]
    print(write_report(dirs, Path(a.out) if a.out else dirs[0].parent / "report.md"))


def cmd_rescore(a: argparse.Namespace) -> None:
    from probation.runner import rescore

    for d in a.dirs:
        p = Path(d)
        for w in ([p] if (p / "summary.json").is_file() else [x for x in sorted(p.iterdir()) if (x / "summary.json").is_file()]):
            print(json.dumps(rescore(w)))


def cmd_review(a: argparse.Namespace) -> None:
    from probation.review import review

    review(Path(a.run_dir), a.mark, a.show)


def cmd_pool(a: argparse.Namespace) -> None:
    from probation.review import pool

    print(pool([Path(d) for d in a.dirs], Path(a.out)))


def cmd_selftest(a: argparse.Namespace) -> None:
    from probation.selftest import selftest

    raise SystemExit(selftest([int(x) for x in a.seeds.split(",")], a.helios_port))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="probation")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--seed", type=int, default=1)
        p.add_argument("--world", choices=WORLD_NAMES, default=WORLD_NAMES[0],
                       help="month: phase 1 (20 days); quarter: phase 2 (63 days); sales: 10 weeks of sales ops; replay and fork use the source run's")
        p.add_argument("--days", type=int, default=None)
        p.add_argument("--cap-minutes", type=float, default=60.0)
        p.add_argument("--mail", choices=["mailsim", "world"], default="mailsim")
        p.add_argument("--search", choices=["gmail", "subset"], default="gmail",
                       help="mail search: Gmail operators (default) or agent-os's subset; replay and fork use the source run's")
        p.add_argument("--endpoint-retries", type=int, default=4,
                       help="proxy retries of an endpoint tool fault; replay and fork use the source run's")
        p.add_argument("--upstream", default=UPSTREAM)
        p.add_argument("--model", default=MODEL)
        p.add_argument("--mailsim-url", default=MAILSIM_URL)
        p.add_argument("--mailsim-keys", default=MAILSIM_KEYS)
        p.add_argument("--helios-port", type=int, default=8765, help="where an --agent-cmd agent finds the Helios double")
        p.add_argument("--out", default=None)

    def own_agent(p: argparse.ArgumentParser, required: bool) -> None:
        p.add_argument("--agent-cmd", default=None, required=required,
                       help="a shell command run once per task: JSON in on stdin, JSON out on stdout (docs/CONNECT.md)")
        p.add_argument("--task-timeout", type=int, default=600, help="seconds your command may take for one task")

    cn = sub.add_parser("connect")
    common(cn)
    cn.set_defaults(fn=cmd_connect, world="sales")

    ty = sub.add_parser("try")
    common(ty)
    own_agent(ty, True)
    ty.add_argument("--name", default="my-agent")
    ty.set_defaults(fn=cmd_try, world="sales")

    w = sub.add_parser("world")
    common(w)
    w.add_argument("--agent", required=True)
    w.add_argument("--mode", choices=["live", "reuse", "replay", "fork"], default="live")
    w.add_argument("--source", default=None)
    w.add_argument("--fork-day", type=int, default=0)
    w.add_argument("--opt", action="append")
    w.add_argument("--quiet", action="store_true")
    w.add_argument("--until-day", type=int, default=0)
    w.set_defaults(fn=cmd_world)

    r = sub.add_parser("run")
    common(r)
    r.add_argument("--agents", default="agent-os,baseline")
    own_agent(r, False)
    r.add_argument("--until-day", type=int, default=0, help="stop after this working day (a short first run)")
    r.add_argument("--seeds", default="", help="several case sets one after another, e.g. 1,2,3 (repeat one to see what changes); sales only")
    r.add_argument("--reuse", default="", help="an earlier run of the same built-in agents and case sets: keep its sound model "
                   "replies and ask the model again only where the question changed or the endpoint faulted")
    r.set_defaults(fn=cmd_run)

    rv = sub.add_parser("review", help="read the answers fixed rules cannot judge")
    rv.add_argument("run_dir", help="one agent's folder in a run, e.g. runs/<time>/bos")
    rv.add_argument("--show", action="store_true", help="print the list without asking")
    rv.add_argument("--mark", action="append", help="record one without asking: task=ok, task=wrong:reason or task=unfair:reason")
    rv.set_defaults(fn=cmd_review)

    po = sub.add_parser("pool", help="several sales runs taken together")
    po.add_argument("dirs", nargs="+", help="agents' folders, e.g. runs/a/bos runs/b/bos")
    po.add_argument("--out", default="together.md")
    po.set_defaults(fn=cmd_pool)

    st = sub.add_parser("selftest", help="check the tester: correct answers must pass and known faults must be caught")
    st.add_argument("--seeds", default="1,2,3")
    st.add_argument("--helios-port", type=int, default=8765)
    st.set_defaults(fn=cmd_selftest)

    rp = sub.add_parser("replay")
    common(rp)
    rp.add_argument("run_dir")
    rp.set_defaults(fn=cmd_replay)

    f = sub.add_parser("fork")
    common(f)
    f.add_argument("run_dir")
    f.add_argument("--agent", required=True)
    f.add_argument("--day", type=int, required=True)
    f.add_argument("--opt", action="append")
    f.add_argument("--until-day", type=int, default=0, help="stop after this day (the world is unchanged)")
    f.add_argument("--search-override", choices=["gmail", "subset"], default=None,
                   help="mail search for the fork (default: the source run's)")
    f.set_defaults(fn=cmd_fork)

    s = sub.add_parser("score")
    s.add_argument("dirs", nargs="+")
    s.add_argument("--out", default=None)
    s.set_defaults(fn=cmd_score)

    rs = sub.add_parser("rescore")
    rs.add_argument("dirs", nargs="+")
    rs.set_defaults(fn=cmd_rescore)

    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
