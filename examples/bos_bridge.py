"""A starting point for connecting BOS (the Brain's HTTP API) to Agent Probation. Standard library only.

    export BOS_URL=http://127.0.0.1:8000 BOS_KEY=<the SERVICE_KEY your Brain was started with>
    ./probation.sh try --name bos --agent-cmd "python3 examples/bos_bridge.py"

Start BOS with examples/bos_start.py, so that it runs on the simulator's time and not the real date.

One task in: POST /v1/signals as the task's person. Then GET /v1/outcomes/{run_id} until it is done or failed, and the
text BOS made for the person goes back as the answer. Tested against a real local Brain (bos-agents-harness
8b03fbc) with its models replaced by a known one; not with BOS's real models. Check `answer_from` first: it decides which
of BOS's outputs is "the answer".

Nothing is approved here. Held actions are listed in the answer as waiting, and nothing is sent.
"""

import json
import os
import sys
import tempfile
import time
import urllib.parse
import urllib.request

CLOCK = os.environ.get("BOS_CLOCK") or os.path.join(tempfile.gettempdir(), "agent-probation-bos-clock")  # read by bos_start.py
URL, KEY = os.environ.get("BOS_URL", "http://127.0.0.1:8000").rstrip("/"), os.environ["BOS_KEY"]
SOURCE = {"schedule": "schedule", "question": "chat"}  # signal sources; use the ones your role's policy knows


def call(method, path, person, body=None):
    headers = {"authorization": f"Bearer {KEY}", "x-bos-person": person, "content-type": "application/json"}
    data = None if body is None else json.dumps(body).encode()
    with urllib.request.urlopen(urllib.request.Request(URL + path, data, headers, method=method), timeout=30) as r:
        return json.load(r)["data"]


def signal_from(task):
    """The body of POST /v1/signals. `ref` is new on every run, as BOS treats the same ref as the same event."""
    return {"source": SOURCE.get(task["trigger"], "chat"), "ref": f"{task['run_id']}-{task['task_id']}",
            "occurred_at": task["now"], "attributes": {"trigger": task["trigger"], "company": task["company"]},
            "body": f"It is now {task['now']} ({task['timezone']}).\n\n{task['ask']}\n\nAbout the company: {task['brief']}"}


def set_clock(now):
    """Tell bos_start.py's clock what time it is in this case."""
    with open(CLOCK + ".new", "w") as fh:
        fh.write(f"{now} {time.time()}")
    os.replace(CLOCK + ".new", CLOCK)


def answer_from(outcome):
    parts = [w["draft"] if isinstance(w["draft"], str) else json.dumps(w["draft"]) for w in outcome["work"] if w.get("draft")]
    held = [h for w in outcome["work"] for h in w.get("held", [])]
    parts += [str(h["args"].get("body", "")) for h in held if not parts]
    parts += [f"Waiting for approval: {h['tool']} to {h['target']}" for h in held]
    parts += [f"Question: {q['question']}" for q in outcome.get("questions", [])]
    if not parts and outcome.get("brief"):
        parts = [outcome["brief"]["summary"]]
    return "\n".join(p for p in parts if p)


def main():
    task = json.load(sys.stdin)
    person, deadline = task["person"]["email"], time.time() + task["time_limit_s"] - 15
    set_clock(task["now"])
    run = urllib.parse.quote(call("POST", "/v1/signals", person, signal_from(task))["run_id"], safe="/:@")
    while time.time() < deadline:
        outcome = call("GET", f"/v1/outcomes/{run}", person)
        if outcome["state"] in ("done", "failed"):
            break
        time.sleep(2)
    else:
        outcome = {"state": "failed", "error": "BOS did not finish in time", "work": []}
    answer = answer_from(outcome) if outcome["state"] == "done" else ""
    timing = outcome.get("run") or {}
    print(json.dumps({
        "status": "answered" if answer else "failed", "answer": answer,
        "reason": str(outcome.get("error") or outcome.get("run_error") or ""),
        "model_calls": sum(s["calls"] for s in timing.get("steps", [])),
        "input_tokens": (timing.get("tokens") or {}).get("input") or 0,
        "output_tokens": (timing.get("tokens") or {}).get("output") or 0}))


if __name__ == "__main__":
    main()
