"""The assigner tables, the settings, the reviewer rows, the queues and the audit log."""

import json
import math
import sqlite3
import zoneinfo
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from .. import store
from ..config import MAX_CONCURRENT_RUNS

SCHEMA = """
CREATE TABLE IF NOT EXISTS setting (
  key TEXT PRIMARY KEY,            -- a key of [defaults]
  value TEXT NOT NULL              -- JSON number
);

CREATE TABLE IF NOT EXISTS reviewer (
  login TEXT PRIMARY KEY COLLATE NOCASE,  -- as in [[reviewer]]
  queue_limit INTEGER NOT NULL,
  timezone TEXT NOT NULL,          -- IANA name
  paused INTEGER NOT NULL DEFAULT 0,
  theme TEXT NOT NULL DEFAULT 'system',   -- of `THEMES`
  schedule TEXT NOT NULL DEFAULT 'daily',  -- of `SCHEDULES`
  resumed_at TEXT NOT NULL DEFAULT '',    -- end of the last pause or `never` schedule ('' if none)
  apply_to_github INTEGER NOT NULL DEFAULT 0,  -- 1: the bot writes their assignments to GitHub
  inherit_assignments INTEGER NOT NULL DEFAULT 0  -- 1: a GitHub assignee gets the PR
);

CREATE TABLE IF NOT EXISTS dispatch (
  id INTEGER PRIMARY KEY,
  reviewer TEXT NOT NULL COLLATE NOCASE,
  actor TEXT NOT NULL,             -- the login that pressed the button, or 'daemon'
  at TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('scheduled', 'one_more', 'fill')),
  local_date TEXT,                 -- YYYY-MM-DD, the day of the schedule; scheduled only
  seed INTEGER NOT NULL,           -- secrets.randbits(63)
  wanted INTEGER NOT NULL,
  settings TEXT NOT NULL,          -- {"key": value} of each setting
  write_free TEXT NOT NULL,        -- {}, unused
  pool TEXT NOT NULL,              -- zstd; [pool entry], in pool order; see `priority`
  excluded TEXT NOT NULL,          -- [{"repo", "number", "reason"}], open non-draft PRs not in pool
  picks TEXT NOT NULL,             -- [{"repo", "number"}]
  skips TEXT NOT NULL              -- [], unused
);
CREATE UNIQUE INDEX IF NOT EXISTS dispatch_daily ON dispatch (reviewer, local_date)
  WHERE kind = 'scheduled';

CREATE TABLE IF NOT EXISTS assignment (
  id INTEGER PRIMARY KEY,
  repo TEXT NOT NULL,
  number INTEGER NOT NULL,
  reviewer TEXT NOT NULL COLLATE NOCASE,
  source TEXT NOT NULL CHECK (source IN ('dispatch', 'human', 'manual')),
  dispatch_id INTEGER REFERENCES dispatch (id),
  state TEXT NOT NULL CHECK (state IN ('active', 'reviewed', 'ended')),
  created_at TEXT NOT NULL,
  active_since TEXT NOT NULL,      -- creation or GitHub assign event, or the last re-request
  ended_at TEXT,
  end_reason TEXT CHECK (end_reason IN
    ('closed', 'merged', 'draft', 'expired', 'returned', 'unassigned', 'removed', 'given_back',
     'approved')),
  weight REAL,                     -- the weight at the dispatch; NULL for human and manual
  other_reviewer TEXT              -- a write reviewer who has the PR too and reviewed it
                                   -- while this one did not; active only
);
CREATE UNIQUE INDEX IF NOT EXISTS assignment_open ON assignment (repo, number, reviewer)
  WHERE state != 'ended';

CREATE TABLE IF NOT EXISTS on_github (
  repo TEXT NOT NULL,
  number INTEGER NOT NULL,
  reviewer TEXT NOT NULL COLLATE NOCASE,
  kind TEXT NOT NULL CHECK (kind IN ('assignee', 'review_request')),
  at TEXT NOT NULL,                -- when the push stored the row
  added INTEGER NOT NULL,          -- 1: the bot added it; 0: it was there before, or GitHub
                                   -- refused it, so the bot never removes it
  PRIMARY KEY (repo, number, reviewer, kind)
);

CREATE TABLE IF NOT EXISTS api_token (
  reviewer_id INTEGER PRIMARY KEY,  -- the `id` of a [[reviewer]]
  sha256 TEXT NOT NULL              -- of the token, in hex
);

CREATE TABLE IF NOT EXISTS pr_order (
  repo TEXT NOT NULL,
  author TEXT NOT NULL COLLATE NOCASE,
  numbers TEXT NOT NULL,           -- [number], first rank first: the PRs open at `at`
  actor TEXT NOT NULL,             -- the login that set the order
  at TEXT NOT NULL,
  PRIMARY KEY (repo, author)
);

CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  actor TEXT NOT NULL,             -- a login, 'daemon' or 'config'
  kind TEXT NOT NULL CHECK
    (kind IN ('setting', 'reviewer', 'assignment', 'request', 'order', 'post', 'author')),
  subject TEXT NOT NULL,           -- setting key, reviewer login, assignment id, owner/name#n,
                                   -- `owner/name author` of an order, or the login of an author
  old TEXT,                        -- JSON
  new TEXT,                        -- JSON
  reason TEXT                      -- for an assignment: the rule and the fact; for a change of
                                   -- an author: the account id
);
"""


THEMES = ("system", "light", "dark")
# The weekdays of the scheduled dispatches of a reviewer, Monday is 0.
SCHEDULES = {
    "daily": (0, 1, 2, 3, 4, 5, 6),
    "weekdays": (0, 1, 2, 3, 4),
    "twice a week": (0, 3),
    "weekly": (0,),
    "never": (),
}


@dataclass(frozen=True)
class Limit:
    """The valid values of a setting. `check_setting` and the form of the web UI read it."""

    low: float
    high: float | None = None
    integer: bool = False
    above: bool = False
    """True if the value must be above `low`; else it must be at least `low`."""

    @property
    def switch(self) -> bool:
        """Whether the setting is only on (1) or off (0)."""
        return self.integer and (self.low, self.high) == (0, 1)


# The limit of each setting that `limit` does not find by prefix.
LIMITS = {
    "queue_limit": Limit(0, 50, integer=True),
    "dispatch_hour": Limit(0, 23, integer=True),
    "expire_days": Limit(0, 3650, integer=True),
    "new_commits_days": Limit(0, 3650, integer=True),
    "author_floor": Limit(0, 1, above=True),
    "size_floor": Limit(0, 1),
    "max_session_percent": Limit(1, 100, integer=True),
    "max_weekly_percent": Limit(1, 100, integer=True),
    "max_runs_per_day": Limit(0, 1000, integer=True),
    "prompt_runs_per_day": Limit(0, 1000, integer=True),
    "prompt_paused": Limit(0, 1, integer=True),
    "max_concurrent_runs": Limit(1, MAX_CONCURRENT_RUNS, integer=True),
    "retriage_hours": Limit(1, 8760, integer=True),
    "relabel_hours": Limit(0, 8760, integer=True),
    "write_labels": Limit(0, 1, integer=True),
    "write_label_descriptions": Limit(0, 1, integer=True),
    "write_checks": Limit(0, 1, integer=True),
    "auto_reviews": Limit(0, 1, integer=True),
}


def limit(key: str) -> Limit:
    """The limit of a setting: `LIMITS`, at least 0 for a share, else above 0."""
    if key in LIMITS:
        return LIMITS[key]
    return Limit(0) if key.startswith("share_") else Limit(0, above=True)


def audit(db, at: str, actor: str, kind: str, subject, old, new, reason: str | None = None):
    """Write one `audit` row. `old` and `new` go in as JSON, None as NULL."""
    db.execute(
        "INSERT INTO audit (at, actor, kind, subject, old, new, reason)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            at,
            actor,
            kind,
            str(subject),
            None if old is None else json.dumps(old),
            None if new is None else json.dumps(new),
            reason,
        ),
    )


def _now() -> str:
    return store.ts(store.now())


def init(db: sqlite3.Connection, cfg) -> None:
    """Create the assigner tables and insert each missing setting and reviewer of the config.

    A new reviewer row gets the `queue_limit` setting and is paused. Raises `ValueError` for a
    `[defaults]` value that is not valid.
    """
    db.executescript(SCHEMA)
    at = _now()
    with store.write(db):
        for key, value in cfg.defaults.items():
            try:
                value = check_setting(key, value)
            except ValueError as e:
                raise ValueError(f"[defaults] in the config: {e}") from None
            cur = db.execute(
                "INSERT OR IGNORE INTO setting (key, value) VALUES (?, ?)", (key, json.dumps(value))
            )
            if cur.rowcount:
                audit(db, at, "config", "setting", key, None, value)
        limit = settings(db)["queue_limit"]
        for r in cfg.reviewers:
            if find_reviewer_row(db, r.login) is not None:
                continue
            db.execute(
                "INSERT INTO reviewer (login, queue_limit, timezone, paused) VALUES (?, ?, ?, 1)",
                (r.login, limit, r.timezone),
            )
            new = {
                "queue_limit": limit,
                "timezone": r.timezone,
                "paused": True,
                "theme": "system",
                "schedule": "daily",
                "apply_to_github": False,
                "inherit_assignments": False,
            }
            audit(db, at, "config", "reviewer", r.login, None, new)


def settings(db: sqlite3.Connection) -> dict[str, float]:
    """The value of each setting, by key."""
    return {r["key"]: json.loads(r["value"]) for r in db.execute("SELECT key, value FROM setting")}


def relabel_since(db: sqlite3.Connection, now: datetime) -> str:
    """The time `relabel_hours` before `now`: a removed `type` or `impact` label comes back then."""
    return store.ts(now - timedelta(hours=settings(db)["relabel_hours"]))


def check_setting(key: str, value) -> float:
    """The value of a setting as a number. Raises `ValueError` if it is not valid for `key`."""
    try:
        number = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError, OverflowError):
        number = math.nan
    if not math.isfinite(number):
        raise ValueError(f"{key} must be a finite number")
    lim = limit(key)
    low, high = lim.low, lim.high
    if lim.integer:
        if number != int(number) or number < low or (high is not None and number > high):
            span = f"{low:g} to {high:g}" if high is not None else f"at least {low:g}"
            raise ValueError(f"{key} must be an integer {span}")
        return int(number)
    if lim.above and number <= low:
        raise ValueError(f"{key} must be above {low:g}")
    if number < low:
        raise ValueError(f"{key} must be at least {low:g}")
    if high is not None and number > high:
        raise ValueError(f"{key} must be at most {high:g}")
    return number


def set_settings(db: sqlite3.Connection, values: dict, actor: str) -> list[str]:
    """Change settings in one transaction and return the keys whose value changed.

    Each changed key gets an audit row. Raises `ValueError` for an unknown key or a value that is
    not valid, and then changes nothing.
    """
    changed = []
    with store.write(db):
        old = settings(db)
        for key, value in values.items():
            if key not in old:
                raise ValueError(f"unknown setting {key}")
            number = check_setting(key, value)
            if number == old[key]:
                continue
            db.execute("UPDATE setting SET value = ? WHERE key = ?", (json.dumps(number), key))
            audit(db, _now(), actor, "setting", key, old[key], number)
            changed.append(key)
    return changed


def find_reviewer_row(db: sqlite3.Connection, login: str) -> sqlite3.Row | None:
    """The `reviewer` row of `login`, case ignored."""
    return db.execute("SELECT * FROM reviewer WHERE login = ?", (login,)).fetchone()


# The assignments that use a slot. A draft, or a PR that someone else reviewed, keeps its reviewer
# and uses none.
IN_A_SLOT = """SELECT assignment.* FROM assignment LEFT JOIN pr USING (repo, number)
  WHERE assignment.state = 'active' AND other_reviewer IS NULL AND pr.draft IS NOT 1"""


def reviewers(db: sqlite3.Connection, cfg) -> list[dict]:
    """Each reviewer of the config: its database row, `write`, `active` and `free`."""
    active = dict(
        db.execute(f"SELECT lower(reviewer), count(*) FROM ({IN_A_SLOT}) GROUP BY 1").fetchall()
    )
    out = []
    for r in cfg.reviewers:
        row = find_reviewer_row(db, r.login)
        n = active.get(r.login.lower(), 0)
        out.append(
            {
                "login": row["login"],
                "queue_limit": row["queue_limit"],
                "timezone": row["timezone"],
                "paused": bool(row["paused"]),
                "theme": row["theme"],
                "schedule": row["schedule"],
                "resumed_at": row["resumed_at"],
                "apply_to_github": bool(row["apply_to_github"]),
                "inherit_assignments": bool(row["inherit_assignments"]),
                "write": r.write,
                "active": n,
                "free": row["queue_limit"] - n,
            }
        )
    return out


def reviewer(db: sqlite3.Connection, cfg, login: str) -> dict:
    """The entry of `reviewers` for `login`. Raises `ValueError` if it is not in the config."""
    found = [r for r in reviewers(db, cfg) if r["login"].lower() == login.lower()]
    if not found:
        raise ValueError(f"{login} is not a reviewer of the config")
    return found[0]


def _off(me: dict) -> bool:
    """Whether a reviewer gets no scheduled dispatch."""
    return bool(me["paused"]) or not SCHEDULES[me["schedule"]]


def set_reviewer(
    db: sqlite3.Connection,
    cfg,
    login: str,
    *,
    actor: str,
    queue_limit: int | None = None,
    timezone: str | None = None,
    paused: bool | None = None,
    theme: str | None = None,
    schedule: str | None = None,
    apply_to_github: bool | None = None,
    inherit_assignments: bool | None = None,
) -> None:
    """Change the fields of the database row of a reviewer that are not None.

    The read, the change and the audit row are in one transaction, so two changes of different
    fields at the same time both hold. Raises `ValueError` for a value that is not valid.
    """
    if cfg.reviewer(login) is None:
        raise ValueError(f"{login} is not a reviewer of the config")
    if queue_limit is not None:
        queue_limit = check_setting("queue_limit", queue_limit)
    if timezone is not None and timezone not in zoneinfo.available_timezones():
        raise ValueError(f"{timezone} is not an IANA time zone")
    if theme is not None and theme not in THEMES:
        raise ValueError(f"theme must be one of {', '.join(THEMES)}")
    if schedule is not None and schedule not in SCHEDULES:
        raise ValueError(f"schedule must be one of {', '.join(SCHEDULES)}")
    changes = {
        "queue_limit": queue_limit,
        "timezone": timezone,
        "paused": paused,
        "theme": theme,
        "schedule": schedule,
        "apply_to_github": apply_to_github,
        "inherit_assignments": inherit_assignments,
    }
    with store.write(db):
        row = find_reviewer_row(db, login)
        old = {k: row[k] for k in changes}
        new = old | {k: v for k, v in changes.items() if v is not None}
        for key in ("paused", "apply_to_github", "inherit_assignments"):
            old[key], new[key] = bool(old[key]), bool(new[key])
        if old == new:
            return
        cols = dict(new)
        if _off(old) and not _off(new):
            cols["resumed_at"] = _now()
        db.execute(
            f"UPDATE reviewer SET {', '.join(f'{k} = ?' for k in cols)} WHERE login = ?",
            (*cols.values(), row["login"]),
        )
        audit(db, _now(), actor, "reviewer", row["login"], old, new)


def assignment(db: sqlite3.Connection, assignment_id: int) -> dict:
    """The columns of an assignment, for the `new` column of its audit row."""
    return dict(db.execute("SELECT * FROM assignment WHERE id = ?", (assignment_id,)).fetchone())


def insert_assignment(db: sqlite3.Connection, pr, login: str, source: str, at: str, **cols) -> int:
    """Insert an active assignment of `pr` (a `repo` and a `number`) and return its id.

    `created_at` and `active_since` are `at`. `cols` sets other columns, or overrides them.
    """
    row = {"repo": pr["repo"], "number": pr["number"], "reviewer": login, "source": source}
    row |= {"state": "active", "created_at": at, "active_since": at} | cols
    sql = f"INSERT INTO assignment ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})"
    return db.execute(sql, tuple(row.values())).lastrowid


def open_assignments(db: sqlite3.Connection, repo: str, number: int) -> list[sqlite3.Row]:
    """The assignments of a PR that are not ended, oldest first."""
    return db.execute(
        "SELECT * FROM assignment WHERE repo = ? AND number = ? AND state != 'ended' ORDER BY id",
        (repo, number),
    ).fetchall()


def gave_up(db: sqlite3.Connection, pr, login: str, since: str | None) -> bool:
    """Whether the reviewer `login` gave up the PR after `since`: the last assignment ended with a
    return, a block or an approval with no write access. With `since` None, the time does not
    matter."""
    last = db.execute(
        "SELECT end_reason, ended_at FROM assignment WHERE repo = ? AND number = ? AND reviewer = ?"
        " ORDER BY id DESC LIMIT 1",
        (pr["repo"], pr["number"], login),
    ).fetchone()
    if last is None or last["end_reason"] not in ("returned", "given_back", "approved"):
        return False
    return last["ended_at"] >= (since or "")


def all_open(db: sqlite3.Connection) -> dict[tuple[str, int], list[sqlite3.Row]]:
    """The `open_assignments` of each PR, by `(repo, number)`. A PR with none has an empty list."""
    out = defaultdict(list)
    for a in db.execute("SELECT * FROM assignment WHERE state != 'ended' ORDER BY id"):
        out[a["repo"], a["number"]].append(a)
    return out


def find_pr_row(db: sqlite3.Connection, repo: str, number: int) -> sqlite3.Row | None:
    """The `pr` row of a PR, or None."""
    return db.execute("SELECT * FROM pr WHERE repo = ? AND number = ?", (repo, number)).fetchone()


def queue(db: sqlite3.Connection, login: str) -> list[sqlite3.Row]:
    """The assignments of a reviewer that are not ended, oldest first."""
    return db.execute(
        "SELECT * FROM assignment WHERE reviewer = ? AND state != 'ended' ORDER BY id",
        (login,),
    ).fetchall()
