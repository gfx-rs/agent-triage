"""The use of the Claude subscription. See DESIGN.md, "Usage limits".

With the CodexBar CLI on `PATH`, `poll`, the daemon and `run` read it (`daemon.usage_reader`).
Without it, each model run reports the use (`report`). The `usage` table keeps the last good read. A
failure keeps the old row. Only a fixed shape of numbers, times and short texts goes into the row.
"""

import json
import logging
import math
import shutil
import sqlite3
import subprocess
from datetime import UTC, datetime

from . import store

log = logging.getLogger(__name__)

COMMAND = ["codexbar", "usage", "--provider", "claude", "--format", "json"]
TIMEOUT = 60
# The longest text that the row keeps of each label, summary or name.
TEXT_CHARS = 200
# The windows of a `rate_limit_event`: the key and the minutes of each window of `parse`.
EVENT_WINDOWS = {"five_hour": ("primary", 300), "seven_day": ("secondary", 10080)}
LABELS = {"primary": "Session", "secondary": "Weekly"}


def installed() -> bool:
    """True if the CodexBar CLI is on `PATH`. Then it is the only source of the usage."""
    return shutil.which(COMMAND[0]) is not None


def read(run=subprocess.run) -> dict:
    """Run `COMMAND` and return the `parse` of its output. Raise `ValueError` on a failure."""
    try:
        done = run(
            COMMAND, capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"codexbar took over {TIMEOUT} s") from None
    if done.returncode != 0:
        raise ValueError(f"codexbar exited with code {done.returncode}")
    try:
        data = json.loads(done.stdout)
    except ValueError:
        raise ValueError("codexbar gave no JSON") from None
    return parse(data)


def parse(data) -> dict:
    """Return the usage of the `claude` entry of the CodexBar output. Raise `ValueError` if it has
    no valid window.

    The shape: `{"plan", "updated_at", "windows": [{"key", "label", "used_percent", "resets_at",
    "window_minutes", "pace_stage", "pace_summary"}], "cost": {"used", "limit", "currency",
    "period"} or None}`. A value that is not valid is None. `key` is `primary` (the session
    window), `secondary` (the weekly window) or `tertiary`, and None for each other window.
    """
    entries = data if isinstance(data, list) else [data]
    entry = next((e for e in entries if isinstance(e, dict) and e.get("provider") == "claude"), {})
    use, pace, labels = (_dict(entry.get(k)) for k in ("usage", "pace", "rateWindowLabels"))
    windows = [
        _window(use.get(key), key, labels.get(key) or key.title(), _dict(pace.get(key)))
        for key in ("primary", "secondary", "tertiary")
    ]
    extra = use.get("extraRateWindows")
    for w in extra if isinstance(extra, list) else []:
        w = _dict(w)
        windows.append(_window(w.get("window"), None, w.get("title"), {}))
    windows = [w for w in windows if w]
    if not windows:
        raise ValueError("no usage window of claude")
    cost = _dict(use.get("providerCost"))
    return {
        "plan": _text(use.get("loginMethod")),
        "updated_at": _time(use.get("updatedAt")),
        "windows": windows,
        "cost": {
            "used": _number(cost.get("used")),
            "limit": _number(cost.get("limit")),
            "currency": _text(cost.get("currencyCode")),
            "period": _text(cost.get("period")),
        }
        if cost
        else None,
    }


def update(db: sqlite3.Connection, last: str | None, run=subprocess.run) -> str | None:
    """Read the usage and store it as the one row of `usage`. Never raise an `Exception`.

    `last` is the error of the previous call, or None. Return the error of this call, or None.
    Log only a change of the error, so that a long outage logs once. Do nothing if the CLI is not
    `installed`.
    """
    if not installed():
        return None
    try:
        _store(db, read(run))
        error = None
    except Exception as e:
        error = str(e) if isinstance(e, ValueError) else repr(e)
    if error != last:
        if error:
            log.warning("no Claude usage: %s", error)
        else:
            log.info("Claude usage: read again")
    return error


def report(db: sqlite3.Connection, info) -> None:
    """Store the usage of `info`, the `rate_limit_info` of a `rate_limit_event` of a model run.

    Do nothing if the CodexBar CLI is `installed`. Never raise an `Exception`.
    """
    if installed():
        return
    try:
        found = parse(_from_event(info))
        # An event can lack a window. The stored one stays, because it can hold the runs.
        lacks = LABELS.keys() - {w["key"] for w in found["windows"]}
        for row in db.execute("SELECT data FROM usage").fetchall():
            found["windows"] += [w for w in json.loads(row["data"])["windows"] if w["key"] in lacks]
        _store(db, found)
    except Exception as e:
        log.warning("no Claude usage from the run: %r", e)


def _from_event(info) -> dict:
    """The windows of a `rate_limit_event` in the form that `parse` reads."""
    windows = _dict(_dict(info).get("unifiedWindows"))
    found = {}
    for name, (key, minutes) in EVENT_WINDOWS.items():
        w = _dict(windows.get(name))
        # `utilization` is a fraction, and `resetsAt` is in Unix seconds.
        used, resets = _number(w.get("utilization")), _number(w.get("resetsAt"))
        found[key] = {
            "usedPercent": None if used is None else round(used * 100, 1),
            "resetsAt": resets and datetime.fromtimestamp(resets, UTC).isoformat(),
            "windowMinutes": minutes,
        }
    return {"provider": "claude", "usage": found, "rateWindowLabels": LABELS}


def _store(db: sqlite3.Connection, found: dict) -> None:
    """Store `found`, a result of `parse`, as the one row of `usage`."""
    db.execute(
        "INSERT OR REPLACE INTO usage (id, read_at, data) VALUES (1, ?, ?)",
        (store.ts(store.now()), store.json_text(found)),
    )


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value) -> str | None:
    return value[:TEXT_CHARS] if isinstance(value, str) and value else None


def _number(value) -> float | None:
    ok = isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
    return value if ok else None


def _time(value) -> str | None:
    """An ISO 8601 time with a zone as `store.ts` text, else None."""
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return store.ts(dt) if dt.tzinfo else None


def _window(value, key: str | None, label, pace: dict) -> dict | None:
    """A rate window with a used percent from 0 to 100, else None. A percent over 100 is 100."""
    w = _dict(value)
    used = _number(w.get("usedPercent"))
    if used is None or used < 0:
        return None
    minutes = _number(w.get("windowMinutes"))
    return {
        "key": key,
        "label": _text(label),
        "used_percent": min(used, 100),
        "resets_at": _time(w.get("resetsAt")),
        "window_minutes": minutes if minutes and minutes > 0 else None,
        "pace_stage": _text(pace.get("stage")),
        "pace_summary": _text(pace.get("summary")),
    }
