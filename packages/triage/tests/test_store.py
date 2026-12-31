import contextlib
import json
import sqlite3
import stat
import subprocess
import sys
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest

from conftest import NOW, SLUG, add_pr, add_run, add_usage
from triage import assigner, store
from triage.assigner.tables import insert_assignment

FAILED = {"status": "failed", "trigger": "prompt"}


def pr_row(db, number=1):
    return db.execute("SELECT * FROM pr WHERE number = ?", (number,)).fetchone()


def test_connect(cfg, db):
    path = store.path(cfg)
    assert path == cfg.var / "triage.sqlite"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.isolation_level is None
    # A run needs its PR.
    with pytest.raises(Exception, match="FOREIGN KEY"):
        add_run(db)
    store.init(db)  # Again: the tables exist.


def test_an_old_database_gets_the_later_columns_and_the_version(db):
    add_pr(db)
    for name in ("size_test", "additions", "committed_at"):
        db.execute(f"ALTER TABLE pr DROP COLUMN {name}")
    db.execute(
        "INSERT INTO daemon (id, started_at, at, step, failed)"
        " VALUES (1, 'x', 'x', 'sleep', '[\"docs\"]')"
    )
    late = {"login_ends", "git_bytes", "docs_bytes"}
    for name in late:
        db.execute(f"ALTER TABLE daemon DROP COLUMN {name}")
    db.execute("ALTER TABLE pr DROP COLUMN unlabeled")
    db.execute("ALTER TABLE label DROP COLUMN description")
    db.execute("INSERT INTO label VALUES ('o/r', 'bug', 'd73a4a')")
    db.execute("DROP TABLE github_limit")
    db.execute("PRAGMA user_version = 0")
    store.init(db)
    # Not known until the next read, so not an empty value.
    assert db.execute("SELECT description FROM label").fetchone()[0] is None
    assert pr_row(db)["unlabeled"] is None
    assert db.execute("SELECT * FROM github_limit").fetchall() == []
    assert late <= {c["name"] for c in db.execute("PRAGMA table_info(daemon)")}
    assert db.execute("SELECT * FROM daemon").fetchone() is None
    row = pr_row(db)
    assert row["size_test"] is None and row["additions"] is None and row["committed_at"] is None
    assert store.version(db) == len(store.STEPS)


# The table `run` of schema version 8.
OLD_RUN = """CREATE TABLE run (
  id INTEGER PRIMARY KEY,
  repo TEXT NOT NULL,
  number INTEGER NOT NULL,
  head_sha TEXT NOT NULL,
  base_sha TEXT,
  trigger TEXT NOT NULL CHECK (trigger IN ('first', 'retry', 'head', 'manual')),
  status TEXT NOT NULL CHECK (status IN ('running', 'ok', 'failed')),
  started_at TEXT NOT NULL,
  finished_at TEXT,
  model TEXT NOT NULL,             -- the model that the CLI reports, else the config value
  effort TEXT NOT NULL,
  prompt_sha TEXT,                 -- first 12 hex digits of the SHA-256 of system_prompt
  system_prompt TEXT,              -- zstd; exact text; NULL if the run failed before it had one
  input TEXT, schema TEXT, trees TEXT, docs TEXT, output TEXT, cuts TEXT, labels TEXT,
  cost_usd REAL,                   -- sum of the attempts
  error TEXT,                      -- at most 1,000 characters
  FOREIGN KEY (repo, number) REFERENCES pr (repo, number)
)"""


def test_step_10_keeps_each_run_and_what_refers_to_it(db):
    db.execute("DROP TABLE run")
    db.execute(OLD_RUN)
    db.execute("CREATE INDEX run_pr ON run (repo, number, id)")
    add_pr(db)
    row = {"repo": SLUG, "number": 1, "head_sha": "h", "trigger": "head", "status": "ok"}
    row |= {"started_at": store.ts(NOW), "model": "m", "effort": "e", "cost_usd": 0.5}
    ids = [store.insert(db, "run", row | {"input": store.pack(text)}) for text in ("a", "b")]
    old = [dict(r) for r in db.execute("SELECT * FROM run")]
    attempt = (
        "INSERT INTO attempt (run_id, n, errors, transcript, tool_calls) VALUES (?, 1, 1, 1, 1)"
    )
    db.execute(attempt, (ids[1],))
    db.execute("PRAGMA user_version = 9")
    store.init(db)
    new = {"prompt_version": None, "origins": None}
    assert [dict(r) for r in db.execute("SELECT * FROM run")] == [r | new for r in old]
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    # The attempt still refers to the table, which takes the new trigger and still refuses others.
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        db.execute("DELETE FROM run")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        db.execute(attempt, (99,))
    add_run(db, trigger="prompt")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        add_run(db, trigger="other")
    names = {r["name"] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"run_pr", "run_started"} <= names


def test_step_15_deletes_the_setting_of_the_posts(cfg, db):
    assigner.init(db, cfg)
    before = assigner.settings(db)
    db.execute("INSERT INTO setting (key, value) VALUES ('write_reviews', '0')")
    db.execute("PRAGMA user_version = 14")
    store.init(db)
    assert assigner.settings(db) == before


def test_step_14_keeps_the_audit_rows_and_adds_the_origins(cfg, db):
    assigner.init(db, cfg)
    new = db.execute("SELECT sql FROM sqlite_master WHERE name = 'audit'").fetchone()[0]
    old = new.replace("'order', 'post', 'author')", "'order')")
    assert old != new
    db.execute("DROP TABLE audit")
    db.execute(old)
    insert = "INSERT INTO audit (at, actor, kind, subject) VALUES ('x', 'eve', ?, 's')"
    for kind in ("setting", "order"):
        db.execute(insert, (kind,))
    before = [dict(r) for r in db.execute("SELECT * FROM audit")]
    for table in ("post_finding", "post", "author"):
        db.execute(f"DROP TABLE {table}")
    add_pr(db)
    run = add_run(db, output=json.dumps({"findings": [{}, {}]}))
    db.execute("ALTER TABLE run DROP COLUMN origins")
    db.execute("PRAGMA user_version = 13")
    store.init(db)
    assert [dict(r) for r in db.execute("SELECT * FROM audit")] == before
    for kind in ("post", "author"):
        db.execute(insert, (kind,))
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute(insert, ("other",))
    assert store.origins(store.classification(db, SLUG, 1)) == [f"{run}/0", f"{run}/1"]
    assert db.execute("SELECT count(*) FROM post").fetchone()[0] == 0


def test_step_11_keeps_each_assignment(cfg, db):
    assigner.init(db, cfg)
    add_pr(db)
    query = "SELECT sql FROM sqlite_master WHERE tbl_name = 'assignment' ORDER BY type"
    new = [r["sql"] for r in db.execute(query)]
    [table] = [x for x in new if x and x.startswith("CREATE TABLE")]
    old = table.replace("'given_back',\n     'approved')", "'given_back')")
    assert old != table
    db.execute("DROP TABLE assignment")
    db.execute(old)
    db.execute(next(x for x in new if x and "INDEX" in x))
    pr = {"repo": SLUG, "number": 1}
    ids = [insert_assignment(db, pr, x, "dispatch", "2026", weight=1.5) for x in ("a", "b")]
    before = [dict(r) for r in db.execute("SELECT * FROM assignment")]
    db.execute("PRAGMA user_version = 10")
    store.init(db)
    assert [dict(r) for r in db.execute("SELECT * FROM assignment")] == before
    db.execute("UPDATE assignment SET end_reason = 'approved' WHERE id = ?", (ids[0],))
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute("UPDATE assignment SET end_reason = 'other'")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        insert_assignment(db, pr, "a", "dispatch", "2026")


def test_the_long_texts_are_compressed(db):
    add_pr(db)
    text = "é" * 1000
    run_id = add_run(db, system_prompt=text, input=text)
    db.execute(
        "INSERT INTO attempt VALUES (?, 1, NULL, '[]', ?, '[]', NULL, NULL, 1)", (run_id, text)
    )
    db.execute("PRAGMA user_version = 1")
    for _ in range(2):
        store.init(db)
        sizes = "SELECT length(system_prompt), length(input), length(transcript) FROM run, attempt"
        assert max(tuple(db.execute(sizes).fetchone())) < 100
        run, attempt = (db.execute(f"SELECT * FROM {t}").fetchone() for t in ("run", "attempt"))
        assert run["system_prompt"] == dict(run)["input"] == attempt["transcript"] == text


def test_step_13_clears_the_removed_labels(db):
    add_pr(db, unlabeled='["bug"]')
    db.execute("PRAGMA user_version = 12")
    store.init(db)
    assert pr_row(db)["unlabeled"] is None


def test_a_failed_step_changes_nothing(db, monkeypatch):
    old = store.version(db)

    def fail(db):
        db.execute("ALTER TABLE pr ADD COLUMN half TEXT")
        raise RuntimeError

    monkeypatch.setattr(store, "STEPS", [*store.STEPS, fail])
    with pytest.raises(RuntimeError):
        store.init(db)
    assert store.version(db) == old
    assert "half" not in {c["name"] for c in db.execute("PRAGMA table_info(pr)")}


def test_init_refuses_a_later_version(db):
    db.execute(f"PRAGMA user_version = {len(store.STEPS) + 1}")
    with pytest.raises(SystemExit, match="schema version"):
        store.init(db)


def test_write_rolls_back(db):
    add_pr(db)
    with pytest.raises(RuntimeError), store.write(db):
        db.execute("DELETE FROM pr")
        raise RuntimeError
    assert not db.in_transaction and pr_row(db) is not None


def test_times():
    assert store.ts(NOW) == "2026-12-17T12:00:00Z"
    assert store.ts(NOW.astimezone(ZoneInfo("Asia/Tokyo"))) == "2026-12-17T12:00:00Z"
    assert store.parse("2026-12-17T12:00:00Z") == NOW
    bad = ("2026-12-17", "2026-12-17T12:00:00", "2026-12-17T12:00+00:00Z", "x" * 20)
    for text in (*bad, "2026-W01-1T12:00:00Z", "2026-12-17T120000.5Z"):
        with pytest.raises(ValueError):
            store.parse(text)
    with pytest.raises(ValueError):
        store.parse("2026-12-17T12:00:00+01:00")


def test_classification_is_the_newest_ok_run_on_any_head(db):
    add_pr(db)
    assert store.classification(db, SLUG, 1) is None
    first = add_run(db, head="o" * 40)
    add_run(db, status="failed")
    assert store.classification(db, SLUG, 1)["id"] == first
    assert [r["id"] for r in store.runs(db, SLUG, 1)] == [first, first + 1]


def test_last_findings_are_of_the_newest_ok_run_that_reviewed_the_pr(db):
    add_pr(db)
    head = "n" * 40
    assert store.last_findings(db, SLUG, 1, head) == []

    def reviewed(title, schema='{"blocking"}', injection=False, **over):
        injection = {"verdict": injection}
        output = json.dumps({"findings": [{"title": title}], "injection": injection})
        return add_run(db, output=output, schema=schema, **over)

    reviewed("a")
    b = reviewed("b", head="o" * 40)
    reviewed("c", schema="{}")
    reviewed("d", injection=True)
    add_run(db, status="failed")
    assert store.last_findings(db, SLUG, 1, "o" * 40) == []
    assert store.last_findings(db, SLUG, 1, head) == [
        {"title": "b", "head": "o" * 40, "origin": f"{b}/0"}
    ]
    many = {"findings": [{"title": str(n)} for n in range(60)], "injection": {"verdict": False}}
    add_run(db, output=json.dumps(many), schema='{"blocking"}')
    titles = [f["title"] for f in store.last_findings(db, SLUG, 1, head)]
    assert titles == [str(n) for n in range(store.EARLIER_CAP)]


def test_last_findings_have_the_open_posted_ones_of_each_run_first(db):
    add_pr(db)
    head = "n" * 40

    def run(titles, origins=None, head=head):
        output = {"findings": [{"title": t} for t in titles], "injection": {"verdict": False}}
        values = {"output": json.dumps(output), "schema": '{"blocking"}', "head": head}
        return add_run(db, origins=json.dumps(origins) if origins else None, **values)

    def last():
        found = store.last_findings(db, SLUG, 1, head)
        return [(f["title"], f["head"][0], f["origin"]) for f in found]

    first = run("abc", head="o" * 40)
    post = {"repo": SLUG, "number": 1, "run_id": first, "at": "x", "status": "posted"}
    post = store.insert(db, "post", post)
    for n in (0, 1):
        store.insert(db, "post_finding", {"post_id": post, "n": n, "origin": f"{first}/{n}"})
    # The newest run read the same head: only the posted ones, in their newest words.
    second = run(["x", "B"], [f"{first + 1}/0", f"{first}/1"])
    assert last() == [("B", "n", f"{first}/1"), ("a", "o", f"{first}/0")]
    db.execute("UPDATE run SET head_sha = ? WHERE id = ?", ("p" * 40, second))
    assert last() == [
        ("B", "p", f"{first}/1"),
        ("a", "o", f"{first}/0"),
        ("x", "p", f"{second}/0"),
    ]
    # A finding that the bot marked as resolved does not go in.
    db.execute("UPDATE post_finding SET state = 'done' WHERE n = 0")
    assert [t for t, *_ in last()] == ["B", "x"]


def test_classification_prefers_the_current_head(db):
    """After a push back to an old head, its run counts, as no new run is due."""
    add_pr(db)
    run = add_run(db)
    add_run(db, head="o" * 40)
    assert store.classification(db, SLUG, 1)["id"] == run
    new = add_run(db)
    assert store.classification(db, SLUG, 1)["id"] == new


@pytest.mark.parametrize(
    "pr,runs,state",
    [
        ({"state": "merged"}, [], (None, "the PR is merged")),
        ({"draft": 1}, [], (None, "the PR is a draft")),
        # The backlog is in scope: an old PR gets a first run too.
        ({"ready_at": "2020-01-01T00:00:00Z"}, [], ("first", "the PR has no run")),
        ({}, [], ("first", "the PR has no run")),
        ({}, [{"status": "failed", "head": "o" * 40}], ("retry", "no review yet")),
        (
            {},
            [{"status": "failed"}] * 2,
            ("retry", "no review yet, 2 failed runs on the current head"),
        ),
        ({}, [{"status": "failed"}] * 3, (None, "3 runs failed on the current head")),
        # Interrupted runs and failures of the CLI count for `FAILURE_HOURS` after their start.
        (
            {},
            [{"status": "failed", "error": e} for e in ["interrupted", "cli: x", "cli: y"]],
            (None, "3 runs failed on the current head"),
        ),
        (
            {},
            [
                *[
                    {"status": "failed", "error": e, "started": NOW - timedelta(hours=24)}
                    for e in ["interrupted", "cli: x", "cli: y"]
                ],
                {"status": "failed", "error": "z", "started": NOW - timedelta(days=30)},
            ],
            ("retry", "no review yet, 1 failed run on the current head"),
        ),
        ({}, [{"status": "running"}], (None, "run 1 is running")),
        ({}, [{}], (None, "run 1 classified the current head")),
        # A review from an older prompt, or from a run with no version.
        ({}, [{"prompt_version": 0}], ("prompt", "run 1 is from an older prompt")),
        ({}, [{"prompt_version": None}], ("prompt", "run 1 is from an older prompt")),
        ({}, [{"prompt_version": 2}], (None, "run 1 classified the current head")),
        ({}, [{"prompt_version": None}, {}], (None, "run 2 classified the current head")),
        ({}, [{"prompt_version": None}, {"status": "running"}], (None, "run 2 is running")),
        ({"draft": 1}, [{"prompt_version": None}], (None, "the PR is a draft")),
        # After a failed `prompt` run, no `retry` is due, and `max_failures` holds.
        ({}, [{"prompt_version": None}, *[FAILED] * 2], ("prompt", "run 1")),
        ({}, [{"prompt_version": None}, *[FAILED] * 3], (None, "run 1 classified the current")),
        # Failures of an older prompt do not count for the current one.
        (
            {},
            [{"prompt_version": None}, *[FAILED | {"prompt_version": 0}] * 3],
            ("prompt", "run 1"),
        ),
        # A new head: only the `head` run is due, at the same time as with no `prompt` run.
        (
            {},
            [{"head": "o" * 40, "prompt_version": None, "started": NOW - timedelta(hours=23)}],
            (None, "run 1 classified another head; a run is due at 2026-12-17T13:00:00Z"),
        ),
        (
            {},
            [
                {"head": "o" * 40, "started": NOW - timedelta(days=2)},
                {"head": "o" * 40, "trigger": "prompt"},
            ],
            ("head", "run 1 classified another head"),
        ),
        ({}, [{"head": "o" * 40, "trigger": "prompt"}], (None, "run 1 classified another head;")),
        # A new head: a run is due `retriage_hours` after the start of the newest ok run.
        ({}, [{"head": "o" * 40, "started": NOW - timedelta(hours=24)}], ("head", "run 1")),
        (
            {},
            [{"head": "o" * 40, "started": NOW - timedelta(hours=23)}],
            (None, "run 1 classified another head; a run is due at 2026-12-17T13:00:00Z"),
        ),
        # Failed runs on a new head do not stop the head trigger below the limit.
        (
            {},
            [{"head": "o" * 40, "started": NOW - timedelta(days=2)}, {"status": "failed"}],
            ("head", "run 1 classified another head"),
        ),
    ],
)
def test_run_state(cfg, db, pr, runs, state):
    add_pr(db, **pr)
    for r in runs:
        add_run(db, **r)
    trigger, reason = store.run_state(pr_row(db), store.runs(db, SLUG, 1), cfg, 24, NOW)
    assert trigger == state[0] and reason.startswith(state[1]), reason


# The time is 12:00. Then 60 of the 100 hours of the weekly window are over.
WEEK = {"resets_at": "2026-12-19T04:00:00Z", "window_minutes": 6000}


@pytest.mark.parametrize(
    "session,week,read,settings,reason",
    [
        ({"used_percent": 49.9}, {"used_percent": 59.9}, NOW, {}, None),
        ({"used_percent": 50}, {}, NOW, {}, "The session use is 50%, not under 50%"),
        (
            {},
            {"used_percent": 60},
            NOW,
            {},
            "The weekly use is 60%, and only 60% of the week is over",
        ),
        # An old read counts until the reset time. After it, the use is 0.
        ({}, {}, NOW - timedelta(hours=4), {}, None),
        (
            {"used_percent": 90, "resets_at": store.ts(NOW)},
            {},
            NOW - timedelta(hours=9),
            {},
            None,
        ),
        ({}, {"used_percent": 70, "resets_at": store.ts(NOW)}, NOW, {}, None),
        # A session with no known reset time counts until the read is old.
        ({"resets_at": None}, {}, NOW - timedelta(minutes=30), {}, None),
        (
            {"resets_at": None},
            {},
            NOW - timedelta(minutes=31),
            {},
            "The session use is not known",
        ),
        ({}, {"resets_at": None}, NOW, {}, "The weekly use is not known"),
        ({}, {"window_minutes": None}, NOW, {}, "The weekly use is not known"),
        ({"key": None}, {}, NOW, {}, "The session use is not known"),
        ({}, {"key": None}, NOW, {}, "The weekly use is not known"),
        ({}, {}, None, {}, "The session use is not known"),
        # The limits of all runs, and the pause, which is before each other reason.
        ({}, {}, NOW, {"max_session_percent": 10}, "All runs are held"),
        ({}, {}, NOW, {"max_runs_per_day": 0}, "All runs are held"),
        (
            {},
            {},
            NOW,
            {"prompt_runs_per_day": 0},
            "The runs of the last 24 hours are at their limit",
        ),
        ({}, {}, NOW, {"prompt_paused": 1, "max_runs_per_day": 0}, "Paused"),
    ],
)
def test_prompt_hold(cfg, db, session, week, read, settings, reason):
    assigner.init(db, cfg)
    assigner.set_settings(db, settings, "test")
    if read:
        add_usage(db, read_at=read, more=(session, WEEK | week))
    assert store.prompt_hold(db, NOW) == reason


def test_is_failure(db):
    add_pr(db)
    hours = timedelta(hours=store.FAILURE_HOURS)
    for error in ["interrupted", "cli: ClaudeError: Not logged in", "invalid output", None]:
        add_run(db, status="failed", error=error)
    add_run(db)
    # A git error before the model.
    add_run(db, status="failed", error="CalledProcessError: x", system_prompt=None)
    runs = store.runs(db, SLUG, 1)
    assert [store.is_failure(r, NOW) for r in runs] == [True, True, True, True, False, True]
    # After `FAILURE_HOURS`, only the ordinary failures count.
    later = NOW + hours
    assert [store.is_failure(r, later) for r in runs] == [
        False,
        False,
        True,
        True,
        False,
        False,
    ]


def test_another_process_does_not_delete_the_log_of_an_open_database(tmp_path):
    path = tmp_path / "triage.sqlite"
    # The last process that closes a database deletes its WAL file. The locks of this process show
    # that it is not the last one, and a new connection must not drop them. Without the locks, this
    # fails only on Linux.
    with contextlib.closing(store.connect(path)) as db:
        db.execute("CREATE TABLE t (x)")
        with contextlib.closing(store.connect(path)):
            code = "import sqlite3, sys; db = sqlite3.connect(sys.argv[1]); "
            code += "print(db.execute('SELECT count(*) FROM t').fetchone()[0]); db.close()"
            for rows in range(3):
                run = subprocess.run(
                    [sys.executable, "-c", code, path], capture_output=True, text=True, check=True
                )
                assert int(run.stdout) == rows
                assert path.with_name("triage.sqlite-wal").exists()
                db.execute("INSERT INTO t VALUES (1)")


def test_an_old_audit_table_takes_the_kind_order(cfg, db):
    assigner.init(db, cfg)
    new = db.execute("SELECT sql FROM sqlite_master WHERE name = 'audit'").fetchone()[0]
    rows = [tuple(r) for r in db.execute("SELECT * FROM audit")]
    assert rows
    db.execute("ALTER TABLE audit RENAME TO current")
    db.execute(new.replace(", 'order'", ""))
    db.execute("INSERT INTO audit SELECT * FROM current")
    db.execute("DROP TABLE current")
    db.execute("ALTER TABLE pr DROP COLUMN author_id")
    db.execute("PRAGMA user_version = 8")
    store.init(db)
    assert [tuple(r) for r in db.execute("SELECT * FROM audit")] == rows
    db.execute("INSERT INTO audit (at, actor, kind, subject) VALUES ('x', 'x', 'order', 'x')")
    add_pr(db)
    assert pr_row(db)["author_id"] is None
