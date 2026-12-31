"""The shared database `var/triage.sqlite`: the PR and run tables, times, and the reads of runs.

See DESIGN.md, "Storage". `triage.assigner` creates its own tables. A JSON column holds JSON text. A
column with the comment "zstd" holds a BLOB of `pack`, which a `Row` gives as text.
"""

import contextlib
import functools
import json
import os
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from compression import zstd

from .config import Config

TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# The error of a run that was `running` when its process stopped.
INTERRUPTED = "interrupted"
# 10% smaller than at the default level, 3, for 1 ms more a run.
ZSTD_LEVEL = 9
# The start of the error of a run that a failure of the Claude CLI itself ended.
CLI_ERROR = "cli: "
# The hours for which a failure that is not of the PR counts toward `max_failures`.
FAILURE_HOURS = 24
# The setting that limits the used percent of a window of `usage.parse`, by window key.
USAGE_LIMITS = {"primary": "max_session_percent", "secondary": "max_weekly_percent"}
# The age at which a usage read is old.
USAGE_OLD_MINUTES = 30
# The use of the session window in percent from which no `prompt` run starts. The rest is for the
# other runs, and for the other work of the owner of the account.
PROMPT_SESSION_PERCENT = 50

SCHEMA = """
CREATE TABLE IF NOT EXISTS pr (
  repo TEXT NOT NULL,              -- owner/name
  number INTEGER NOT NULL,
  node_id TEXT NOT NULL,           -- GraphQL id, for add_labels
  title TEXT NOT NULL,
  url TEXT NOT NULL,
  author TEXT NOT NULL,
  author_id INTEGER,               -- account ID of the author on GitHub; NULL for a bot, a deleted
                                   -- account and until a facts read
  author_class TEXT NOT NULL CHECK (author_class IN ('maintainer', 'contributor', 'bot')),
  author_merged INTEGER,           -- merged PRs of the author in repo; NULL for a bot
  size INTEGER NOT NULL,           -- changed lines of the source files
  size_test INTEGER,               -- and of the test files; NULL until a facts read
  size_generated INTEGER,          -- and of the generated files
  additions INTEGER,               -- the added lines of `size`; NULL until a facts read
  additions_test INTEGER,          -- and of `size_test`
  additions_generated INTEGER,     -- and of `size_generated`
  state TEXT NOT NULL CHECK (state IN ('open', 'closed', 'merged')),
  draft INTEGER NOT NULL,          -- 0 or 1
  ready_at TEXT NOT NULL,
  head_sha TEXT NOT NULL,
  committed_at TEXT,               -- commit time of the head; NULL until a facts read
  base_ref TEXT NOT NULL,
  labels TEXT NOT NULL,            -- [{"name", "by", "human", "own"}], "own": the bot added it
  assignees TEXT NOT NULL,         -- [{"login", "by", "at", "human"}]
  reviews TEXT NOT NULL,           -- [{"by", "at", "state", "head"}], oldest first; no
                                   -- PENDING and no review that only answers threads
  requests TEXT NOT NULL,          -- [{"by", "reviewer", "at", "human", "open"}], user
                                   -- reviewers only, oldest first; "open": waits for a review
  files TEXT NOT NULL,             -- ["path"], each changed file of the PR
  updated_at TEXT NOT NULL,        -- updatedAt of GitHub
  seen_at TEXT NOT NULL,           -- the poll that last found the facts true
  unlabeled TEXT,                  -- [{"name", "at"}], the last removals not by the bot; NULL
                                   -- until a facts read
  PRIMARY KEY (repo, number)
);

CREATE TABLE IF NOT EXISTS label (
  repo TEXT NOT NULL,              -- owner/name
  name TEXT NOT NULL,
  color TEXT NOT NULL,             -- 6 hex digits, lower case, no #
  description TEXT,                -- NULL until the next read of the labels
  PRIMARY KEY (repo, name)
);

CREATE TABLE IF NOT EXISTS refresh (
  repo TEXT PRIMARY KEY,           -- owner/name
  at TEXT NOT NULL                 -- start of the last PR facts refresh with no outage
);

CREATE TABLE IF NOT EXISTS refresh_request (
  -- With no reuse of an id, an answer to an old request is not one to a new request.
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ok INTEGER                       -- NULL until the refresh loop answers, then 0 or 1
);

CREATE TABLE IF NOT EXISTS pr_event (
  -- A PR that a webhook names, until the refresh loop has read it. A new event of the PR replaces
  -- the row with one of a new id.
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  repo TEXT NOT NULL,
  number INTEGER NOT NULL,
  updated_at TEXT NOT NULL,        -- updated_at of the PR in the event
  UNIQUE (repo, number)
);

CREATE TABLE IF NOT EXISTS pr_check (
  -- The newest check run of a PR that the push made.
  repo TEXT NOT NULL,
  number INTEGER NOT NULL,
  head_sha TEXT NOT NULL,          -- its commit
  id INTEGER NOT NULL,             -- its ID on GitHub
  line TEXT NOT NULL,              -- its title
  PRIMARY KEY (repo, number)
);

CREATE TABLE IF NOT EXISTS request (
  repo TEXT NOT NULL,
  number INTEGER NOT NULL,
  actor TEXT NOT NULL,             -- the maintainer that asked for the run
  at TEXT NOT NULL,
  PRIMARY KEY (repo, number),
  FOREIGN KEY (repo, number) REFERENCES pr (repo, number)
);

CREATE TABLE IF NOT EXISTS run (
  id INTEGER PRIMARY KEY,
  repo TEXT NOT NULL,
  number INTEGER NOT NULL,
  head_sha TEXT NOT NULL,
  base_sha TEXT,
  trigger TEXT NOT NULL CHECK (trigger IN ('first', 'retry', 'head', 'manual', 'prompt')),
  status TEXT NOT NULL CHECK (status IN ('running', 'ok', 'failed')),
  started_at TEXT NOT NULL,
  finished_at TEXT,
  model TEXT NOT NULL,             -- the model that the CLI reports, else the config value
  effort TEXT NOT NULL,
  prompt_version INTEGER,          -- of the config; NULL counts as older than each version
  prompt_sha TEXT,                 -- first 12 hex digits of the SHA-256 of system_prompt
  system_prompt TEXT,              -- zstd; exact text; NULL if the run failed before it had one
  input TEXT,                      -- zstd; exact user message: sections, see "Input"
  schema TEXT,                     -- exact --json-schema value
  trees TEXT,                      -- {"name": "commit"}
  docs TEXT,                       -- {"doc": "version"}
  output TEXT,                     -- validated output; NULL unless ok
  cuts TEXT,                       -- ["name", ...]
  labels TEXT,                     -- see `classify.labels`
  cost_usd REAL,                   -- sum of the attempts
  error TEXT,                      -- at most 1,000 characters
  origins TEXT,                    -- ["run/n"], for each finding the first one of the same problem:
                                   -- its run and its index there; NULL unless ok, and in old runs
  FOREIGN KEY (repo, number) REFERENCES pr (repo, number)
);
CREATE INDEX IF NOT EXISTS run_pr ON run (repo, number, id);
CREATE INDEX IF NOT EXISTS run_started ON run (started_at);

CREATE TABLE IF NOT EXISTS attempt (
  run_id INTEGER NOT NULL REFERENCES run (id),
  n INTEGER NOT NULL,              -- 1 or 2
  raw_output TEXT,                 -- structured_output as the CLI gave it
  errors TEXT NOT NULL,            -- ["schema error", ...]
  transcript TEXT NOT NULL,        -- zstd; [{"kind", ...}], see `claude.Transcript`
  tool_calls TEXT NOT NULL,        -- [{"tool", "args", "chars", "items", "error"}]
  usage TEXT,                      -- {"token kind": count}
  cost_usd REAL,
  duration_ms INTEGER,
  PRIMARY KEY (run_id, n)
);

CREATE TABLE IF NOT EXISTS post (
  -- A review with findings of a run that the bot posts, or tried to post, on GitHub.
  id INTEGER PRIMARY KEY,
  repo TEXT NOT NULL,
  number INTEGER NOT NULL,
  run_id INTEGER NOT NULL REFERENCES run (id),
  actor TEXT,                      -- the login that pressed the button; NULL: automatic
  at TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('waiting', 'sending', 'posted', 'failed')),
  error TEXT,                      -- why it failed
  url TEXT,                        -- the review on GitHub
  review_id TEXT                   -- its node ID, until its comments are read
);
CREATE INDEX IF NOT EXISTS post_pr ON post (repo, number);

CREATE TABLE IF NOT EXISTS post_finding (
  post_id INTEGER NOT NULL REFERENCES post (id),
  n INTEGER NOT NULL,              -- the index of the finding in its run
  origin TEXT NOT NULL,            -- of `run.origins`
  text TEXT,                       -- the Markdown of a maintainer; NULL: that of the finding
  inline INTEGER NOT NULL DEFAULT 0,  -- 1: a comment on a line, not a part of the review text
  comment_id TEXT,                 -- the node ID of that comment
  url TEXT,                        -- and its URL
  state TEXT NOT NULL DEFAULT 'open' CHECK
    (state IN ('open', 'fixed', 'done')),  -- 'fixed': gone for the newest run; 'done': the bot
                                   -- then tried to mark the comment as resolved
  PRIMARY KEY (post_id, n)
);

CREATE TABLE IF NOT EXISTS author (
  -- The choice of an author for `auto_reviews`; no row: the setting.
  id INTEGER PRIMARY KEY,          -- account ID on GitHub
  auto_reviews INTEGER NOT NULL    -- 0 or 1
);

CREATE TABLE IF NOT EXISTS usage (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  read_at TEXT NOT NULL,           -- the last good read of the Claude subscription use
  data TEXT NOT NULL               -- see usage.parse
);

CREATE TABLE IF NOT EXISTS daemon (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  started_at TEXT NOT NULL,
  at TEXT NOT NULL,                -- the last check-in: the start of `step`
  step TEXT NOT NULL,              -- 'docs', 'PRs', 'runs', 'dispatches', 'sleep' or 'stopped'
  due TEXT,                        -- when the next check-in is due; NULL if the daemon stopped
  failed TEXT NOT NULL,            -- {"step": time}, the first error of each failing step
  docs_at TEXT,                    -- the last refresh of the docs
  login_ends TEXT,                 -- the end of the Claude login; NULL if it is not known
  git_bytes INTEGER,               -- size of `var/git`; NULL until the first read of the PRs
  docs_bytes INTEGER               -- and of `var/docs`
);

CREATE TABLE IF NOT EXISTS activity (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  loops TEXT NOT NULL              -- [{...}], the fields of `activity.Loop`
);

CREATE TABLE IF NOT EXISTS github_limit (
  -- The newest rate limit that GitHub gave. All tokens of a GitHub App share it.
  resource TEXT PRIMARY KEY,       -- 'graphql', or 'core' for the REST API
  allowed INTEGER NOT NULL,        -- the points or requests of a window
  remaining INTEGER NOT NULL,
  resets_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS log (
  id INTEGER PRIMARY KEY,          -- the newest `activity.LINES` lines
  line TEXT NOT NULL               -- {...}, the fields of `activity.Line`
);
"""


def path(cfg: Config) -> Path:
    return cfg.var / "triage.sqlite"


def connect(path: Path) -> sqlite3.Connection:
    """Open the database, and make the file with mode 0600 if it does not exist.

    The connection is in autocommit mode: a caller starts each transaction with `write`.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # Never open a file that exists: the close drops all SQLite locks of this process on it. Then
    # another process can delete the WAL file, and with it each later write of this one.
    with contextlib.suppress(FileExistsError):
        os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = Row
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA busy_timeout = 5000")
    db.execute("PRAGMA foreign_keys = ON")
    # A new connection has an empty cache. With a map, it reads the file from the cache of the OS.
    db.execute(f"PRAGMA mmap_size = {2**30}")
    return db


class Row(sqlite3.Row):
    """A row that gives the text of a BLOB of `pack`. The database has no other BLOB."""

    __slots__ = ()

    def __getitem__(self, key):
        value = super().__getitem__(key)
        return zstd.decompress(value).decode() if isinstance(value, bytes) else value


def texts(db: sqlite3.Connection, query: str, args: Sequence = ()) -> sqlite3.Cursor:
    """Run a query that reads no BLOB of `pack`. Its rows are faster to read than a `Row`."""
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor.execute(query, args)


@functools.lru_cache(maxsize=4096)
def loads(text: str):
    """Return the value of a JSON text. The callers share it, so do not change it."""
    return json.loads(text)


def pack(text: str) -> bytes:
    """Return the value of a long text to store."""
    return zstd.compress(text.encode(), ZSTD_LEVEL)


def _step_1(db: sqlite3.Connection) -> None:
    """Add the columns that a database of version 0 can lack, and empty `daemon`, whose `failed` has
    another form there."""
    added = {
        "pr": {
            "size_test": "INTEGER",
            "size_generated": "INTEGER",
            "additions": "INTEGER",
            "additions_test": "INTEGER",
            "additions_generated": "INTEGER",
            "committed_at": "TEXT",
        },
        "reviewer": {
            "theme": "TEXT NOT NULL DEFAULT 'system'",
            "schedule": "TEXT NOT NULL DEFAULT 'daily'",
            "resumed_at": "TEXT NOT NULL DEFAULT ''",
            "apply_to_github": "INTEGER NOT NULL DEFAULT 0",
            "inherit_assignments": "INTEGER NOT NULL DEFAULT 0",
        },
        "assignment": {"other_reviewer": "TEXT"},
    }
    for table, columns in added.items():
        have = {c["name"] for c in db.execute(f"PRAGMA table_info({table})")}
        # A new database has no assigner table here.
        for name, sql_type in columns.items():
            if have and name not in have:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")
    db.execute("DELETE FROM daemon")


def _step_2(db: sqlite3.Connection) -> None:
    """Compress the long texts."""
    db.create_function("pack", 1, pack, deterministic=True)
    packed = {
        "run": ("system_prompt", "input"),
        "attempt": ("transcript",),
        "dispatch": ("pool",),
    }
    for table, columns in packed.items():
        # A new database has no assigner table here.
        have = {c["name"] for c in db.execute(f"PRAGMA table_info({table})")}
        for name in have.intersection(columns):
            db.execute(f"UPDATE {table} SET {name} = pack({name}) WHERE typeof({name}) = 'text'")


def _step_3(db: sqlite3.Connection) -> None:
    """Clear `other_reviewer`: the next sync sets it again, and gives that reviewer the PR."""
    if db.execute("PRAGMA table_info(assignment)").fetchone():
        db.execute("UPDATE assignment SET other_reviewer = NULL")


def _step_4(db: sqlite3.Connection) -> None:
    """`SCHEMA` makes the new table `refresh_request`."""


def _step_5(db: sqlite3.Connection) -> None:
    """Add `daemon.login_ends`."""
    if "login_ends" not in {c["name"] for c in db.execute("PRAGMA table_info(daemon)")}:
        db.execute("ALTER TABLE daemon ADD COLUMN login_ends TEXT")


def _step_6(db: sqlite3.Connection) -> None:
    """Add `daemon.git_bytes` and `daemon.docs_bytes`."""
    have = {c["name"] for c in db.execute("PRAGMA table_info(daemon)")}
    for name in ("git_bytes", "docs_bytes"):
        if name not in have:
            db.execute(f"ALTER TABLE daemon ADD COLUMN {name} INTEGER")


def _step_7(db: sqlite3.Connection) -> None:
    """`SCHEMA` makes the new table `pr_event`."""


def _step_8(db: sqlite3.Connection) -> None:
    """Add `pr.unlabeled` and `label.description`. `SCHEMA` makes the new table `github_limit`."""
    for table, name in (("pr", "unlabeled"), ("label", "description")):
        if name not in {c["name"] for c in db.execute(f"PRAGMA table_info({table})")}:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} TEXT")


def _step_9(db: sqlite3.Connection) -> None:
    """Add `pr.author_id`, and let `audit.kind` be 'order'. SQLite cannot change a CHECK, so copy
    the table."""
    if "author_id" not in {c["name"] for c in db.execute("PRAGMA table_info(pr)")}:
        db.execute("ALTER TABLE pr ADD COLUMN author_id INTEGER")
    # A new database has no assigner table here.
    if not db.execute("PRAGMA table_info(audit)").fetchone():
        return
    db.execute("""CREATE TABLE audit_new (
      id INTEGER PRIMARY KEY,
      at TEXT NOT NULL,
      actor TEXT NOT NULL,
      kind TEXT NOT NULL CHECK
        (kind IN ('setting', 'reviewer', 'assignment', 'request', 'order')),
      subject TEXT NOT NULL,
      old TEXT,
      new TEXT,
      reason TEXT
    )""")
    names = "id, at, actor, kind, subject, old, new, reason"
    db.execute(f"INSERT INTO audit_new ({names}) SELECT {names} FROM audit")
    db.execute("DROP TABLE audit")
    db.execute("ALTER TABLE audit_new RENAME TO audit")


def _step_10(db: sqlite3.Connection) -> None:
    """Add `run.prompt_version` and the trigger `prompt`.

    Only a new table can have another CHECK. It also puts the column before the long texts: SQLite
    reads all of a row up to the column that it needs.
    """
    # The table, then its indexes.
    query = "SELECT sql FROM sqlite_master WHERE tbl_name = 'run' AND sql NOT NULL ORDER BY"
    table, *indexes = (r["sql"] for r in db.execute(f"{query} type DESC").fetchall())
    if "prompt_version" in table:
        return
    names = ", ".join(c["name"] for c in db.execute("PRAGMA table_info(run)"))
    # Other tables refer to the runs. SQLite checks that at the end of the transaction, when each
    # run is back.
    db.execute("PRAGMA defer_foreign_keys = ON")
    db.execute("CREATE TEMP TABLE old_run AS SELECT * FROM run")
    db.execute("DROP TABLE run")
    table = table.replace("'manual')", "'manual', 'prompt')")
    db.execute(table.replace("prompt_sha TEXT", "prompt_version INTEGER,\n  prompt_sha TEXT"))
    db.execute(f"INSERT INTO run ({names}) SELECT {names} FROM old_run")
    db.execute("DROP TABLE old_run")
    for index in indexes:
        db.execute(index)


def _step_11(db: sqlite3.Connection) -> None:
    """Let `assignment.end_reason` be 'approved'. Only a new table can have another CHECK."""
    query = "SELECT sql FROM sqlite_master WHERE tbl_name = 'assignment' AND sql NOT NULL ORDER BY"
    sql = [r["sql"] for r in db.execute(f"{query} type DESC").fetchall()]
    # A new database has no assigner table here.
    if not sql or "'approved'" in sql[0]:
        return
    # As in step 10: an old table refers to itself.
    db.execute("PRAGMA defer_foreign_keys = ON")
    db.execute("CREATE TEMP TABLE old_assignment AS SELECT * FROM assignment")
    db.execute("DROP TABLE assignment")
    db.execute(sql[0].replace("'given_back')", "'given_back', 'approved')"))
    db.execute("INSERT INTO assignment SELECT * FROM old_assignment")
    db.execute("DROP TABLE old_assignment")
    for index in sql[1:]:
        db.execute(index)


def _step_12(db: sqlite3.Connection) -> None:
    """`SCHEMA` makes the new table `pr_check`."""


def _step_13(db: sqlite3.Connection) -> None:
    """Clear `pr.unlabeled`, whose items have a time now. The start of the daemon reads each PR."""
    db.execute("UPDATE pr SET unlabeled = NULL")


def _step_14(db: sqlite3.Connection) -> None:
    """Add `run.origins`, and let `audit.kind` be 'post' or 'author'. `SCHEMA` makes the new tables
    `post`, `post_finding` and `author`."""
    if "origins" not in {c["name"] for c in db.execute("PRAGMA table_info(run)")}:
        db.execute("ALTER TABLE run ADD COLUMN origins TEXT")
    row = db.execute("SELECT sql FROM sqlite_master WHERE name = 'audit'").fetchone()
    # A new database has no assigner table here.
    if row is None or "'author'" in row["sql"]:
        return
    db.execute("CREATE TEMP TABLE old_audit AS SELECT * FROM audit")
    db.execute("DROP TABLE audit")
    db.execute(row["sql"].replace("'order')", "'order', 'post', 'author')"))
    db.execute("INSERT INTO audit SELECT * FROM old_audit")
    db.execute("DROP TABLE old_audit")


def _step_15(db: sqlite3.Connection) -> None:
    """Delete the setting `write_reviews`."""
    # A new database has no assigner table here.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'setting'").fetchone():
        db.execute("DELETE FROM setting WHERE key = 'write_reviews'")


# Step n brings an old database from schema version n - 1 to n (`PRAGMA user_version`). `init` runs
# the steps on a new database too, so a step must accept a table that is missing or new.
STEPS = [
    _step_1,
    _step_2,
    _step_3,
    _step_4,
    _step_5,
    _step_6,
    _step_7,
    _step_8,
    _step_9,
    _step_10,
    _step_11,
    _step_12,
    _step_13,
    _step_14,
    _step_15,
]


def version(db: sqlite3.Connection) -> int:
    """Return the schema version of the database. The version of this code is `len(STEPS)`."""
    return db.execute("PRAGMA user_version").fetchone()[0]


def init(db: sqlite3.Connection) -> None:
    """Create the tables of `SCHEMA` that do not exist, and make the missing `STEPS`.

    Raise `SystemExit` if the schema version is later than the one of this code.
    """
    old = version(db)
    if old > len(STEPS):
        raise SystemExit(f"the database has schema version {old}, this code has {len(STEPS)}")
    db.executescript(SCHEMA)
    with write(db):
        for step in STEPS[old:]:
            step(db)
        db.execute(f"PRAGMA user_version = {len(STEPS)}")
    if old < len(STEPS):
        # A step can free much space.
        db.execute("VACUUM")


@contextlib.contextmanager
def write(db: sqlite3.Connection):
    """Run the block in one `BEGIN IMMEDIATE` transaction. An exception rolls it back."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")


def insert(db: sqlite3.Connection, table: str, row: dict) -> int:
    """Insert `row`, a dict of column values, in one `write` transaction. Return its row id."""
    sql = f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})"
    with write(db):
        return db.execute(sql, list(row.values())).lastrowid


def ts(dt: datetime) -> str:
    """Return `dt` as UTC text, `YYYY-MM-DDTHH:MM:SSZ`."""
    return dt.astimezone(UTC).strftime(TIME_FORMAT)


def parse(text: str) -> datetime:
    """Return the UTC time of a text of the form of `ts`. Raise `ValueError` for another form."""
    # `fromisoformat` is much faster than `strptime`, but takes other forms too.
    if len(text) != 20 or text[4] + text[7] + text[10] + text[13] + text[16] + text[19] != "--T::Z":
        raise ValueError(f"{text!r} is not a time")
    return datetime.fromisoformat(text)


def count(n: int, noun: str) -> str:
    """Return `n` and `noun`, with an `s` if `n` is not 1, for a log line: `1 run`, `2 runs`."""
    return f"{n} {noun}{'' if n == 1 else 's'}"


def span(seconds: float) -> str:
    """Return a time span for a log line, such as `45 s`, `3 min 12 s` or `2 h 05 min`."""
    s = int(seconds)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min {s % 60} s"
    return f"{s // 3600} h {s % 3600 // 60:02} min"


def now() -> datetime:
    """Return the current time in UTC, to the second."""
    return datetime.now(UTC).replace(microsecond=0)


def runs(db: sqlite3.Connection, repo: str, number: int) -> list[sqlite3.Row]:
    """Return the runs of a PR, oldest first."""
    query = "SELECT * FROM run WHERE repo = ? AND number = ? ORDER BY id"
    return db.execute(query, (repo, number)).fetchall()


# The columns of a run that `run_state` and `is_outage` read. SQLite reads the large texts before
# `error` in a row to get to it, so only for a failed run.
STATE = """run.id, run.repo, run.number, run.head_sha, run.trigger, run.status, run.started_at,
  run.prompt_version,
  CASE run.status WHEN 'failed' THEN run.error END AS error,
  CASE run.status WHEN 'failed' THEN run.system_prompt END AS system_prompt"""


def open_runs(db: sqlite3.Connection, where: str = "1") -> dict[tuple[str, int], list[sqlite3.Row]]:
    """Return the runs of the open PRs with the columns of `STATE`, oldest first, by
    `(repo, number)`. A PR with no run has an empty list. `where` is an SQL condition on `run` and
    `pr`."""
    out = defaultdict(list)
    query = f"SELECT {STATE} FROM run JOIN pr USING (repo, number) WHERE pr.state = 'open'"
    for r in db.execute(f"{query} AND {where} ORDER BY run.id"):
        out[r["repo"], r["number"]].append(r)
    return out


def open_prs(db: sqlite3.Connection, cfg: Config) -> list[sqlite3.Row]:
    """Return the open `pr` rows of the repositories of the config, by repository and number."""
    rows = texts(db, "SELECT * FROM pr WHERE state = 'open' ORDER BY repo, number")
    slugs = {r.slug for r in cfg.repos}
    return [r for r in rows if r["repo"] in slugs]


def unsent(
    db: sqlite3.Connection, cfg: Config, since: str
) -> list[tuple[sqlite3.Row, sqlite3.Row, dict]]:
    """Return each open PR that waits for a label write: its `pr` row, its newest `ok` run and the
    `labels` of that run.

    The run read the current head and its labels did not go to GitHub yet, or the PR has
    `Repo.field_changes`, which get `since`. For the second, `applied` is true and `new` is empty:
    only the field tags change.
    """
    runs, out = classifications(db), []
    for pr in open_prs(db, cfg):
        run = runs.get((pr["repo"], pr["number"]))
        if run is None:
            continue
        found = json.loads(run["labels"])
        if found["applied"] or run["head_sha"] != pr["head_sha"]:
            found |= {"new": [], "applied": True}
        facts = json.loads(pr["labels"]), json.loads(pr["unlabeled"] or "[]")
        if not found["applied"] or any(cfg.repo(pr["repo"]).field_changes(found, *facts, since)):
            out.append((pr, run, found))
    return out


def open_files(db: sqlite3.Connection, slug: str) -> list[dict]:
    """Return `{number, title, draft, author, files}` of each open `pr` row of `slug`."""
    query = "SELECT number, title, draft, author, files FROM pr WHERE repo = ? AND state = 'open'"
    rows = db.execute(query, (slug,)).fetchall()
    return [dict(r) | {"draft": bool(r["draft"]), "files": json.loads(r["files"])} for r in rows]


def changes(db: sqlite3.Connection) -> str:
    """Return a text that is another one after each change that an open page of the web UI shows: of
    the facts of an open PR, of a run or of a post, and each change with an `audit` row."""
    query = """SELECT count(*), sum(unixepoch(seen_at)),
      (SELECT max(id) FROM audit),
      (SELECT max(id) FROM run), (SELECT count(*) FROM run WHERE status = 'running'),
      (SELECT max(id) FROM post), (SELECT count(*) FROM post WHERE status IN ('posted', 'failed'))
      FROM pr WHERE state = 'open'"""
    return "-".join(str(x or 0) for x in tuple(db.execute(query).fetchone()))


def add_pr_event(db: sqlite3.Connection, repo: str, number: int, updated_at: str) -> None:
    """Ask the refresh loop to read a PR. A PR has one row, with a new id after each event and the
    newest time."""
    old = "SELECT updated_at FROM pr_event WHERE repo = :repo AND number = :number"
    sql = f"""INSERT OR REPLACE INTO pr_event (repo, number, updated_at)
      SELECT :repo, :number, max(:at, coalesce(({old}), ''))"""
    with write(db):
        db.execute(sql, {"repo": repo, "number": number, "at": updated_at})


def requests(db: sqlite3.Connection) -> dict[tuple[str, int], sqlite3.Row]:
    """Return the `request` rows by `(repo, number)`."""
    return {(r["repo"], r["number"]): r for r in db.execute("SELECT * FROM request")}


def read_only(path: Path) -> sqlite3.Connection | None:
    """Open the database read-only, or return None if the file does not exist."""
    if not path.exists():
        return None
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.row_factory = Row
    db.execute("PRAGMA busy_timeout = 5000")
    return db


# The columns of a `run` query that tell which texts the model wrote as public, from the schema of
# the run: `reviewed` is 1 for the findings, and `described` is 1 for the other public texts.
PUBLIC = (
    "run.schema LIKE '%\"blocking\"%' AS reviewed, run.schema LIKE '%\"authorship\"%' AS described"
)


_NEWEST = """SELECT max(id) FROM run AS r
    WHERE r.repo = pr.repo AND r.number = pr.number AND r.status = 'ok'"""
# The classification of each PR: its newest `ok` run on the current head, else on any head. A row
# has the columns that the readers of a classification use, not the large texts, with `PUBLIC`.
CLASSIFICATION = f"""SELECT run.id, run.repo, run.number, run.head_sha, run.status, run.started_at,
  run.model, run.prompt_version, run.output, run.origins, run.labels, {PUBLIC}
  FROM pr JOIN run ON run.id = coalesce(({_NEWEST} AND r.head_sha = pr.head_sha), ({_NEWEST}))"""


def classification(db: sqlite3.Connection, repo: str, number: int) -> sqlite3.Row | None:
    """Return the `CLASSIFICATION` of a PR."""
    query = f"{CLASSIFICATION} WHERE pr.repo = ? AND pr.number = ?"
    return db.execute(query, (repo, number)).fetchone()


def classifications(db: sqlite3.Connection, where: str = "1") -> dict[tuple[str, int], sqlite3.Row]:
    """Return the `CLASSIFICATION` of each open PR that has one, by `(repo, number)`. `where` is an
    SQL condition on `run` and `pr`."""
    rows = texts(db, f"{CLASSIFICATION} WHERE pr.state = 'open' AND {where}")
    return {(r["repo"], r["number"]): r for r in rows}


# The most findings of a run that the next run gets. The schema grows with each. `claude` gets the
# schema as one argument, which has a maximum size on Linux.
EARLIER_CAP = 50


def origins(run: sqlite3.Row) -> list[str]:
    """Return `run.origins` of an `ok` run. In an old run, each finding is the first of its kind."""
    if run["origins"]:
        return loads(run["origins"])
    return [f"{run['id']}/{n}" for n in range(len(loads(run["output"])["findings"]))]


def last_findings(db: sqlite3.Connection, repo: str, number: int, head: str) -> list[dict]:
    """Return the earlier findings that a run of a PR on the commit `head` gets: at most
    `EARLIER_CAP`, each with the commit of its run as `head` and its `origin`.

    They come only from `ok` runs that are `reviewed` (`PUBLIC`) and have no injection verdict:
    first the findings with a `post_finding` that is not `done`, from the newest such run that has
    them, then the others of the newest run. The others are left out if that run read `head`: a new
    review of the same code starts with no list.
    """
    query = (
        f"SELECT id, head_sha, output, origins, {PUBLIC} FROM run"
        " WHERE repo = ? AND number = ? AND status = 'ok' AND reviewed"
        " AND NOT json_extract(output, '$.injection.verdict') ORDER BY id DESC"
    )
    posted = "SELECT origin FROM post JOIN post_finding ON post_id = post.id"
    posted += " WHERE repo = ? AND number = ? AND state != 'done'"
    posted = {r["origin"] for r in db.execute(posted, (repo, number))}
    first, others, seen = [], [], set()
    for i, run in enumerate(db.execute(query, (repo, number))):
        found = zip(origins(run), json.loads(run["output"])["findings"], strict=True)
        for origin, finding in list(found):
            finding = finding | {"head": run["head_sha"], "origin": origin}
            if origin in posted - seen:
                first.append(finding)
            elif i == 0 and run["head_sha"] != head:
                others.append(finding)
        seen |= set(origins(run))
        if posted <= seen:
            break
    return (first + others)[:EARLIER_CAP]


def clean(text: str) -> str:
    """Return `text` with each lone surrogate as `?`, so that SQLite can store it."""
    return text.encode("utf-8", "replace").decode()


def json_text(value) -> str:
    """Return the JSON text of `value` for a JSON column, with no lone surrogate."""
    return clean(json.dumps(value, ensure_ascii=False))


def is_outage(run: sqlite3.Row) -> bool:
    """True if a run failed for a reason that is not of the PR: `INTERRUPTED`, an error that starts
    with `CLI_ERROR`, or a failure before the model, such as in a git fetch (no `system_prompt`)."""
    if run["status"] != "failed":
        return False
    error = run["error"] or ""
    return error == INTERRUPTED or error.startswith(CLI_ERROR) or run["system_prompt"] is None


def is_failure(run: sqlite3.Row, now: datetime) -> bool:
    """True if a run counts toward `max_failures`. See DESIGN.md, "Errors"."""
    if is_outage(run):
        return now < parse(run["started_at"]) + timedelta(hours=FAILURE_HOURS)
    return run["status"] == "failed"


def is_old(run: sqlite3.Row, cfg: Config) -> bool:
    """True if a run is from an older prompt than the one of the config."""
    return (run["prompt_version"] or 0) < cfg.prompt_version


def run_state(
    pr: sqlite3.Row, runs: list[sqlite3.Row], cfg: Config, retriage_hours: int, now: datetime
) -> tuple[str | None, str]:
    """Return `(trigger, reason)` for the due rule of DESIGN.md, "Runs".

    `pr` is a `pr` row, `runs` are its runs, and `retriage_hours` is the setting. `trigger` is the
    trigger of the due run, or None if no run is due. `reason` tells why.
    """
    if pr["state"] != "open":
        return None, f"the PR is {pr['state']}"
    if pr["draft"]:
        return None, "the PR is a draft"
    on_head = [r for r in runs if r["head_sha"] == pr["head_sha"]]
    if running := [r for r in on_head if r["status"] == "running"]:
        return None, f"run {running[-1]['id']} is running"
    failed = sum(is_failure(r, now) for r in on_head)
    if done := [r for r in on_head if r["status"] == "ok"]:
        # The failures of an older prompt do not stop the runs of the one that repairs it.
        failed = sum(is_failure(r, now) for r in on_head if not is_old(r, cfg))
        if is_old(done[-1], cfg) and failed < cfg.max_failures:
            return "prompt", f"run {done[-1]['id']} is from an older prompt"
        return None, f"run {done[-1]['id']} classified the current head"
    if failed >= cfg.max_failures:
        return None, f"{failed} runs failed on the current head"
    ok = [r for r in runs if r["status"] == "ok"]
    if not ok:
        if any(r["status"] == "failed" for r in runs):
            tries = f", {count(failed, 'failed run')} on the current head" if failed else ""
            return "retry", f"no review yet{tries}"
        return "first", "the PR has no run"
    # A `prompt` run does not delay the run of a new head.
    last = ([r for r in ok if r["trigger"] != "prompt"] or ok)[-1]
    due = parse(last["started_at"]) + timedelta(hours=retriage_hours)
    if now >= due:
        return "head", f"run {last['id']} classified another head"
    return None, f"run {last['id']} classified another head; a run is due at {ts(due)}"


def _setting(db: sqlite3.Connection, key: str) -> float:
    row = db.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"])


def day_runs(
    db: sqlite3.Connection,
    now: datetime,
    handed: Sequence[str] = (),
    last_id: int | None = None,
    *,
    prompt: bool = False,
) -> dict:
    """Return `{"count", "limit", "held", "until"}`: the runs that started in the last 24 hours, and
    the `max_runs_per_day` setting. With `prompt`, only the `prompt` runs, and the setting
    `prompt_runs_per_day`.

    The runs that `is_outage` matches do not count. `held` is true if the count is at the limit;
    then `until` is when it is under the limit again, or None if the limit is 0.
    `handed` holds the start times (`ts`) of the runs that a poll handed out, which can have no row
    yet. The rows with an id over `last_id` are of these runs, so they do not count again.
    """
    start = ts(now - timedelta(days=1))
    where = "started_at > ?" + (" AND trigger = 'prompt'" if prompt else "")
    rows = db.execute(f"SELECT {STATE} FROM run WHERE {where}", (start,))
    old = [r for r in rows if last_id is None or r["id"] <= last_id]
    starts = [r["started_at"] for r in old if not is_outage(r)]
    starts = sorted(starts + [t for t in handed if t > start])
    limit = _setting(db, "prompt_runs_per_day" if prompt else "max_runs_per_day")
    over = len(starts) - limit
    until = ts(parse(starts[over]) + timedelta(days=1)) if limit and over >= 0 else None
    return {"count": len(starts), "limit": limit, "held": over >= 0, "until": until}


def usage_windows(db: sqlite3.Connection, now: datetime) -> list[dict] | None:
    """The windows of the last usage read, or None if there is no read.

    A window counts until its reset time, whatever the age of the read: until then its use only
    grows. After that, it has `ended`: its use is 0, with no reset time and no pace.
    """
    row = db.execute("SELECT data FROM usage").fetchone()
    if row is None:
        return None
    new = {"used_percent": 0, "resets_at": None, "pace_stage": None, "pace_summary": None}
    new["ended"] = True
    windows = json.loads(row["data"])["windows"]
    return [w | new if w["resets_at"] and parse(w["resets_at"]) <= now else w for w in windows]


def usage_old(db: sqlite3.Connection, now: datetime) -> bool:
    """True if the last usage read is older than `USAGE_OLD_MINUTES`. There must be one."""
    read_at = parse(db.execute("SELECT read_at FROM usage").fetchone()["read_at"])
    return now - read_at > timedelta(minutes=USAGE_OLD_MINUTES)


def usage_holds(db: sqlite3.Connection, now: datetime) -> list[dict]:
    """The `usage_windows` that hold all runs, each with its setting as `limit`.

    A window of `USAGE_LIMITS` holds the runs if its used percent is at or over its setting, until
    its reset time. With an unknown reset time, it holds them until the read is old:
    with no `codexbar`, only a run gives a new read, so a hold with no end would never end.
    """
    windows = usage_windows(db, now)
    if windows is None:
        return []
    old = usage_old(db, now)
    keys = tuple(USAGE_LIMITS.values())
    query = f"SELECT key, value FROM setting WHERE key IN ({', '.join('?' * len(keys))})"
    limits = {r["key"]: json.loads(r["value"]) for r in db.execute(query, keys)}
    held = []
    for w in windows:
        limit = limits.get(USAGE_LIMITS.get(w.get("key")))
        if limit is not None and w["used_percent"] >= limit and (w["resets_at"] or not old):
            held.append(w | {"limit": limit})
    return held


def prompt_hold(db: sqlite3.Connection, now: datetime) -> str | None:
    """Return why no `prompt` run can start, in words for the web UI, or None if one can.

    The account also does other work, so a use that is not known holds these runs: with no read, or
    with a reset time that is not known, less a new session read. A window that `ended` has no use
    until a run gives a new read.
    """
    if _setting(db, "prompt_paused"):
        return "Paused"
    if usage_holds(db, now) or day_runs(db, now)["held"]:
        return "All runs are held"
    windows = {w.get("key"): w for w in usage_windows(db, now) or ()}
    session, week = (windows.get(key) for key in USAGE_LIMITS)
    if not session or not (session.get("ended") or session["resets_at"] or not usage_old(db, now)):
        return "The session use is not known"
    if not week or not (week.get("ended") or (week["resets_at"] and week["window_minutes"])):
        return "The weekly use is not known"
    if session["used_percent"] >= PROMPT_SESSION_PERCENT:
        return (
            f"The session use is {session['used_percent']:g}%, not under {PROMPT_SESSION_PERCENT}%"
        )
    if not week.get("ended"):
        left = (parse(week["resets_at"]) - now) / timedelta(minutes=week["window_minutes"])
        over = max(0, 100 * (1 - left))
        if week["used_percent"] >= over:
            used = f"{week['used_percent']:g}%"
            return f"The weekly use is {used}, and only {over:.0f}% of the week is over"
    if day_runs(db, now, prompt=True)["held"]:
        return "The runs of the last 24 hours are at their limit"
    return None
