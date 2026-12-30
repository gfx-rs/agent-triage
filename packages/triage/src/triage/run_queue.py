"""The model runs that are due, in run order, and the place of each. See DESIGN.md, "Runs"."""

import sqlite3
from datetime import datetime

from . import assigner, store
from .config import Config

# The run order of the triggers. A `manual` run of the daemon comes from a `request` row. A `retry`
# comes after the others, as a poll does not try a failed PR again.
TRIGGER_RANK = {"manual": 0, "first": 1, "head": 2, "retry": 3, "prompt": 4}
# The minutes of a run in the estimate of a start: about the mean of the runs on the server.
RUN_MINUTES = 5


def due(
    db: sqlite3.Connection, cfg: Config, now: datetime, prompt: bool = True
) -> list[tuple[sqlite3.Row, str]]:
    """Return each PR that is due for a run, with the trigger, in run order.

    A PR with a `request` row and no `running` run is due for a `manual` run. The order is by
    trigger (`TRIGGER_RANK`), then by request time for `manual` and by ready time for the others,
    oldest first. If nothing else is due and nothing holds them (`store.prompt_hold`), the result is
    the next one of the `prompt` runs, or nothing if `prompt` is false.
    """
    requests = store.requests(db)
    hours = assigner.settings(db)["retriage_hours"]
    all_runs = store.open_runs(db)
    out, old = [], []
    for pr in store.open_prs(db, cfg):
        key = (pr["repo"], pr["number"])
        runs = all_runs[key]
        trigger = store.run_state(pr, runs, cfg, hours, now)[0]
        if key in requests and not any(r["status"] == "running" for r in runs):
            out.append((pr, "manual", requests[key]["at"]))
        elif trigger == "prompt":
            old.append(pr)
        elif trigger:
            out.append((pr, trigger, pr["ready_at"]))
    if prompt and old and not out and not store.prompt_hold(db, now):
        return [(assigner.first_for_prompt(db, cfg, old, now), "prompt")]
    out.sort(key=lambda d: (TRIGGER_RANK[d[1]], d[2], d[0]["repo"], d[0]["number"]))
    return [(pr, trigger) for pr, trigger, _ in out]


def places(db: sqlite3.Connection, cfg: Config, now: datetime) -> dict[tuple[str, int], dict]:
    """The place of each PR that has a `running` run or is `due`, by `(repo, number)`, in run order.

    A `prompt` run has a place only while it runs. `position` starts at 1, and is None for a running
    run. `minutes` is the time to the start if each run takes `RUN_MINUTES`, or None if the usage
    limits or the runs a day hold the run. It has no part of the clock or of the runs in progress,
    so it changes only with the position.
    """
    out = {
        tuple(r): {"running": True, "position": None, "minutes": None}
        for r in db.execute("SELECT repo, number FROM run WHERE status = 'running'")
    }
    at_once = int(assigner.settings(db)["max_concurrent_runs"])
    day = store.day_runs(db, now)
    left = 0 if store.usage_holds(db, now) else day["limit"] - day["count"]
    todo = [x for x in due(db, cfg, now, prompt=False) if (x[0]["repo"], x[0]["number"]) not in out]
    for i, (pr, trigger) in enumerate(todo):
        out[pr["repo"], pr["number"]] = {
            "running": False,
            "position": i + 1,
            "minutes": i // at_once * RUN_MINUTES if i < left else None,
            "trigger": trigger,
            "title": pr["title"],
        }
    return out
