"""Start your own BOS on the simulator's time. Run it with your Brain's Python, from your Brain's folder:

    python /path/to/agent-probation/examples/bos_start.py

BOS shows its model a calendar made from the real clock. The cases happen between August and November 2026, so BOS would
see two dates and sometimes count from the wrong one: in our own run that failed 5 of 20 review packs. This runs
BOS's own start command (`engines`) with your settings, and only the clock is different. bos_bridge.py writes each case's time to a small
file, and the clock reads it and ticks on from there. Both must use the same file: set BOS_CLOCK to change it.
"""

import os
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

CLOCK = Path(os.environ.get("BOS_CLOCK") or Path(tempfile.gettempdir()) / "agent-probation-bos-clock")
BEFORE = "2026-08-31T08:00:00+05:30"  # until the first case says what time it is


class CaseClock:
    """BOS's Clock port: the time of the case being run, plus the seconds since it started."""

    def now(self):
        try:
            at, set_at = CLOCK.read_text().split()
        except (OSError, ValueError):
            at, set_at = BEFORE, time.time()
        return (datetime.fromisoformat(at) + timedelta(seconds=max(0.0, time.time() - float(set_at)))).astimezone(UTC)


def main():
    from engines.bootstrap import container
    from engines.bootstrap.main import serve

    if not hasattr(container, "SystemClock"):
        raise SystemExit("This BOS version sets its clock somewhere else. Give engines.bootstrap.container.build() a "
                         "CaseClock from this file as `clock`, then start the server as usual.")
    CLOCK.unlink(missing_ok=True)
    container.SystemClock = CaseClock
    print(f"BOS will run on the simulator's time (clock file: {CLOCK})", flush=True)
    serve()  # BOS's own start command, with all of its own checks


if __name__ == "__main__":
    main()
