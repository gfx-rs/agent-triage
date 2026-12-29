import contextlib
import json
import stat
import subprocess
import sys
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest

from conftest import NOW, SLUG, add_pr, add_run
from triage import assigner, store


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
    assert store.last_findings(db, SLUG, 1) == []

    def reviewed(title, schema='{"blocking"}', injection=False, **over):
        injection = {"verdict": injection}
        output = json.dumps({"findings": [{"title": title}], "injection": injection})
        return add_run(db, output=output, schema=schema, **over)

    reviewed("a")
    reviewed("b", head="o" * 40)
    reviewed("c", schema="{}")
    reviewed("d", injection=True)
    add_run(db, status="failed")
    assert store.last_findings(db, SLUG, 1) == [{"title": "b", "head": "o" * 40}]
    many = {"findings": [{"title": str(n)} for n in range(60)], "injection": {"verdict": False}}
    add_run(db, output=json.dumps(many), schema='{"blocking"}')
    titles = [f["title"] for f in store.last_findings(db, SLUG, 1)]
    assert titles == [str(n) for n in range(store.EARLIER_CAP)]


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
        ({}, [{"status": "failed", "head": "o" * 40}], ("retry", "the PR has no ok run")),
        ({}, [{"status": "failed"}] * 2, ("retry", "the PR has no ok run, and 2 failed")),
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
            ("retry", "the PR has no ok run, and 1 failed"),
        ),
        ({}, [{"status": "running"}], (None, "run 1 is running")),
        ({}, [{}], (None, "run 1 classified the current head")),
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
