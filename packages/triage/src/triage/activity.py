"""What each loop of the service does now, the newest log lines, and the rate limits of GitHub.

A thread names its loop with `loop`, and then each part of its work with `step`. Below that,
`advance` counts. Outside of a `loop`, as in `triage poll`, `step` and `advance` do nothing. Each
response of GitHub gives its rate limit to `note_limit`. The state is in memory. `publish` copies it
to the database, where the web UI, which can be another process, reads it.
"""

import contextlib
import json
import logging
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime

from . import store

# The count of the log lines that are kept.
LINES = 1000
# The loggers whose lines are kept. The web server has others.
LOGGERS = ("triage", "agent_docs")


@dataclass
class Loop:
    """A loop, and the part of its work that it does now."""

    name: str
    pr: tuple[str, int] | None = None
    """The PR of a model run."""
    step: str = ""
    """Empty while the loop waits for work."""
    done: int = 0
    total: int | None = None
    """None if the loop does not know it."""
    unit: str = ""
    """What `done` counts, if there is no `total`."""
    since: float = 0
    """The `time.time` of the start of the step."""

    @property
    def seconds(self) -> float:
        """The time since the start of the step."""
        return max(0, time.time() - self.since)


@dataclass(frozen=True)
class Line:
    """A log line. The `id` of a later line is higher, also after a restart of the service."""

    id: int
    at: float
    level: str
    loop: str
    text: str
    trace: str


_current: ContextVar[Loop | None] = ContextVar("loop", default=None)
_lock = threading.Lock()
_loops: list[Loop] = []
_lines: deque[Line] = deque(maxlen=LINES)
# The newest values of a `github_limit` row by resource, until `publish` stores them.
_limits: dict[str, tuple] = {}


@contextlib.contextmanager
def loop(name: str, pr: tuple[str, int] | None = None):
    """The block is the loop `name`: `loops` has it until the block ends."""
    me = Loop(name, pr, since=time.time())
    token = _current.set(me)
    with _lock:
        _loops.append(me)
    try:
        yield
    finally:
        _current.reset(token)
        with _lock:
            # Not `remove`: two loops can be equal.
            _loops[:] = [x for x in _loops if x is not me]


def step(text: str, total: int | None = None, unit: str = "") -> None:
    """Start the part `text` of the work of this loop. An empty `text` is the wait for work."""
    if me := _current.get():
        with _lock:
            me.step, me.done, me.total, me.unit = text, 0, total, unit
            me.since = time.time()


def advance(n: int = 1) -> None:
    """Count `n` more items of the step as done."""
    if me := _current.get():
        with _lock:
            me.done += n


def loops() -> list[Loop]:
    """A copy of each loop, oldest first."""
    with _lock:
        return [replace(x) for x in _loops]


def lines(after: int = 0) -> list[Line]:
    """The log lines whose id is over `after`, newest first."""
    with _lock:
        return [x for x in reversed(_lines) if x.id > after]


def note_limit(headers: Mapping[str, str]) -> None:
    """Keep the rate limit in the `headers` of a response of GitHub, if it has one."""
    try:
        allowed, remaining, reset = (
            int(headers[f"x-ratelimit-{name}"]) for name in ("limit", "remaining", "reset")
        )
        resets_at = store.ts(datetime.fromtimestamp(reset, UTC))
        resource = headers["x-ratelimit-resource"]
    except (KeyError, ValueError, OverflowError, OSError):
        return
    with _lock:
        _limits[resource] = (allowed, remaining, resets_at)


def publish(db: sqlite3.Connection, old: list[Loop] | None) -> list[Loop]:
    """Store the loops, the new log lines and the new rate limits, if there is a change. `old` is
    the result of the last call, or None. Return the loops."""
    now = loops()
    with _lock:
        limits = [(resource, *values) for resource, values in _limits.items()]
        _limits.clear()
    new = lines(db.execute("SELECT coalesce(max(id), 0) FROM log").fetchone()[0])
    if now != old or new or limits:
        with store.write(db):
            db.execute(
                "INSERT OR REPLACE INTO activity (id, loops) VALUES (1, ?)",
                (store.json_text([asdict(x) for x in now]),),
            )
            db.executemany("INSERT OR REPLACE INTO github_limit VALUES (?, ?, ?, ?)", limits)
            rows = [(x.id, store.json_text(asdict(x))) for x in new]
            db.executemany("INSERT INTO log (id, line) VALUES (?, ?)", rows)
            db.execute(
                "DELETE FROM log WHERE id NOT IN (SELECT id FROM log ORDER BY id DESC LIMIT ?)",
                (LINES,),
            )
    return now


def stored_loops(db: sqlite3.Connection) -> list[Loop]:
    """The loops of the last `publish`."""
    row = db.execute("SELECT loops FROM activity").fetchone()
    return [Loop(**x) for x in json.loads(row["loops"])] if row else []


def stored_lines(db: sqlite3.Connection, after: int = 0) -> list[Line]:
    """The published log lines whose id is over `after`, newest first."""
    rows = db.execute("SELECT line FROM log WHERE id > ? ORDER BY id DESC", (after,))
    return [Line(**json.loads(row["line"])) for row in rows]


class Handler(logging.Handler):
    """Keeps the lines of `LOGGERS` for `lines`."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.addFilter(lambda record: record.name.split(".")[0] in LOGGERS)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            trace = ""
            if record.exc_info:
                trace = (self.formatter or logging.Formatter()).formatException(record.exc_info)
            me = _current.get()
            text = record.getMessage()
        except Exception:
            return self.handleError(record)
        with _lock:
            last = _lines[-1].id if _lines else 0
            line_id = max(last + 1, int(record.created * 1000))
            name = me.name if me else ""
            _lines.append(Line(line_id, record.created, record.levelname, name, text, trace))
