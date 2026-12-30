"""The model runs that are due, in run order. See DESIGN.md, "Runs"."""

import sqlite3
from datetime import datetime

from . import assigner, store
from .config import Config

# The run order of the triggers. A `manual` run of the daemon comes from a `request` row.
TRIGGER_RANK = {"manual": 0, "first": 1, "retry": 2, "head": 3, "prompt": 4}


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
