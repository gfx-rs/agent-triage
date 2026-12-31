import contextlib
import json
import logging
import signal
import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from conftest import NOW, SLUG, add_pr, add_run, add_usage, set_writes
from triage import (
    activity,
    assigner,
    classify,
    claude,
    daemon,
    docs,
    facts,
    github,
    run_queue,
    store,
    usage,
)
from triage.config import Repo, Tag
from triage_mcp.github import GraphQLError, RateLimited

# `fakes` replaces it.
UPDATE = usage.update
# With no GitHub App, no write is on.
OFF = github.Writer(None)
WRITER = github.Writer(lambda: "write-token")


def wake(sleep):
    """An event that calls `sleep` with the timeout of its `wait`."""
    return SimpleNamespace(wait=sleep, clear=lambda: None)


@pytest.fixture(autouse=True)
def fresh_docs(monkeypatch):
    """The docs are up to date, so that the daemon does not use the network."""
    monkeypatch.setattr(docs, "stale", lambda cfg, now: False)


def set_runs(db, cfg, n: int) -> None:
    """Set the `max_concurrent_runs` setting."""
    assigner.init(db, cfg)
    assigner.set_settings(db, {"max_concurrent_runs": n}, "test")


@pytest.fixture
def fakes(cfg, db, monkeypatch):
    """Fake the facts refresh and the run. Return the runs that `poll` made.

    A run calls `hook` with its number first. A run of a number in `fail` raises `Failed`, and of
    a number in `stop` a `ClaudeError`. The tests of the run order make one run at a time.
    """
    made = SimpleNamespace(runs=[], fail=set(), stop=set(), hook=lambda number: None)
    set_runs(db, cfg, 1)
    monkeypatch.setattr(facts, "refresh", lambda db, cfg, client, now: None)
    monkeypatch.setattr(store, "now", lambda: NOW)
    monkeypatch.setattr(daemon, "_held", False)
    monkeypatch.setattr(usage, "update", lambda db, last: None)

    def run(db, cfg, client, token, writer, slug, number, trigger):
        made.runs.append((number, trigger))
        made.hook(number)
        error = "cli: ClaudeError: Not logged in" if number in made.stop else None
        add_run(db, number, status="failed", trigger=trigger, started=NOW, error=error)
        if number in made.fail:
            raise classify.Failed(f"{slug}#{number}: boom")
        if number in made.stop:
            raise claude.ClaudeError("Not logged in")
        return 0

    monkeypatch.setattr(classify, "run", run)
    return made


def test_due_order(cfg, db):
    assigner.init(db, cfg)
    add_pr(db, 1, ready_at="2026-12-16T05:00:00Z")
    add_pr(db, 2, ready_at="2026-12-16T03:00:00Z")
    add_pr(db, 3, ready_at="2026-12-16T01:00:00Z")
    add_pr(db, 4, ready_at="2026-12-16T04:00:00Z")
    add_pr(db, 5, draft=1)
    add_pr(db, 6, repo="o/other")
    add_run(db, 3, head="o" * 40, started=NOW - timedelta(days=2))
    add_run(db, 4, status="failed")
    # By trigger, then by ready time: a retry waits for each other run, also of a newer PR. A
    # repository that is not in the config gets no run.
    due = [(pr["number"], trigger) for pr, trigger in run_queue.due(db, cfg, NOW)]
    assert due == [(2, "first"), (1, "first"), (3, "head"), (4, "retry")]
    assigner.set_settings(db, {"retriage_hours": 49}, "test")
    assert 3 not in [pr["number"] for pr, _ in run_queue.due(db, cfg, NOW)]


def test_the_places_are_in_the_order_of_the_runs(cfg, db, fakes):
    for n in (1, 2, 3):
        add_pr(db, n, ready_at=f"2026-12-0{n}T00:00:00Z")
    add_run(db, 2, head="old", started=NOW - timedelta(days=2))
    # Each run fails. A poll does not try a PR again.
    firsts = []

    def hook(number):
        with contextlib.closing(store.connect(store.path(cfg))) as other:
            firsts.append(next(iter(run_queue.places(other, cfg, NOW)))[1])

    fakes.hook = hook
    daemon.make_runs(db, cfg, None, "t", OFF, None)
    assert firsts == [n for n, _ in fakes.runs] == [1, 3, 2]


def request(db, number, at):
    db.execute(
        "INSERT INTO request (repo, number, actor, at) VALUES (?, ?, 'alice', ?)",
        (SLUG, number, at),
    )


def test_requested_runs_go_first(cfg, db):
    assigner.init(db, cfg)
    add_pr(db, 1, ready_at="2026-12-16T01:00:00Z")
    for n in (2, 3, 4):
        add_pr(db, n, draft=int(n == 2))
    add_run(db, 3)
    add_run(db, 4, status="running")
    # A draft and a classified PR get a manual run, the oldest request first. A PR with a running
    # run waits.
    request(db, 2, "2026-12-17T02:00:00Z")
    request(db, 3, "2026-12-17T01:00:00Z")
    request(db, 4, "2026-12-17T00:00:00Z")
    due = [(pr["number"], trigger) for pr, trigger in run_queue.due(db, cfg, NOW)]
    assert due == [(3, "manual"), (2, "manual"), (1, "first")]


def allow_prompt_runs(db, session=10, weekly=10):
    """Store a usage read that holds no `prompt` run: over half of the week is over."""
    week = {"resets_at": "2026-12-20T00:00:00Z", "window_minutes": 10080}
    add_usage(db, session, weekly, more=({}, week))


def reviewed(db, number, *flags, version=None, pr=None, **over):
    """A PR with a review from a run of the prompt `version`, with a true verdict in `flags`."""
    output = {"type": {"value": "bug"}} | {f: {"verdict": True} for f in flags}
    add_pr(db, number, **{"author": f"a{number}"} | (pr or {}))
    old = {"prompt_version": version, "started": NOW - timedelta(days=9)}
    return add_run(db, number, output=json.dumps(output), **old | over)


def test_the_order_of_the_prompt_runs(cfg, db, fakes):
    allow_prompt_runs(db)
    assigner.set_settings(db, {"size_floor": 0}, "test")
    reviewed(db, 1, pr={"size": 5000})
    reviewed(db, 2, pr={"size": 10})
    # Not in the pool, as it is approved.
    approval = {"by": "eve", "at": "2026-12-16T03:00:00Z", "state": "APPROVED", "head": "h"}
    reviewed(db, 3, pr={"size": 1, "reviews": json.dumps([approval])})
    reviewed(db, 4, "serious_fix", pr={"size": 9000})
    reviewed(db, 5, "security", pr={"size": 8000})
    reviewed(db, 6, version=1)
    reviewed(db, 7, pr={"draft": 1})
    order = []
    while found := run_queue.due(db, cfg, NOW):
        [(pr, trigger)] = found
        assert trigger == "prompt"
        order.append(pr["number"])
        add_run(db, pr["number"], output='{"type": {"value": "bug"}}')
    assert order == [5, 4, 2, 1, 3]


def test_a_prompt_run_waits_for_each_other_run(cfg, db, fakes):
    allow_prompt_runs(db)
    reviewed(db, 1)
    reviewed(db, 2)
    add_pr(db, 3)
    reviewed(db, 4, version=1, head="o" * 40)
    request(db, 2, store.ts(NOW))
    due = [(pr["number"], trigger) for pr, trigger in run_queue.due(db, cfg, NOW)]
    assert due == [(2, "manual"), (3, "first"), (4, "head")]
    fakes.fail = {3}
    # A failed run waits for the next poll as a `retry`, so no `prompt` run starts in this one.
    daemon.poll(db, cfg, None, "t", OFF)
    assert fakes.runs == due


def test_a_poll_makes_one_prompt_run(cfg, db, fakes):
    allow_prompt_runs(db)
    for n in (1, 2):
        reviewed(db, n)

    def hook(number):
        with contextlib.closing(store.connect(store.path(cfg))) as own:
            add_run(own, number, trigger="prompt", output='{"type": {"value": "bug"}}')

    fakes.hook = hook
    set_runs(db, cfg, 5)
    for n in (1, 2, 2):
        daemon.poll(db, cfg, None, "t", OFF)
        assert len(fakes.runs) == n
    assert fakes.runs == [(1, "prompt"), (2, "prompt")]


def test_the_backlog_goes_on_with_no_sleep(cfg, db, monkeypatch, fakes):
    allow_prompt_runs(db)
    for n in (1, 2, 3, 4):
        reviewed(db, n)
    made, slept = [], []

    def run(db, cfg, client, token, writer, slug, number, trigger):
        made.append(number)
        status = "failed" if made == [1, 2] else "ok"
        add_run(db, number, status=status, trigger=trigger, output='{"type": {"value": "bug"}}')

    def sleep(seconds):
        slept.append(len(made))
        if len(slept) == 2:
            raise Stop

    def refresh(db, cfg, client, now):
        if len(made) == 4:
            assigner.set_settings(db, {"prompt_paused": 1}, "alice")

    monkeypatch.setattr(classify, "run", run)
    monkeypatch.setattr(facts, "refresh", refresh)
    with pytest.raises(Stop):
        daemon.daemon(db, cfg, None, "t", OFF, wake(sleep), threading.Event())
    # A sleep after the failed run, and one while the backlog is on hold.
    assert slept == [2, 4]
    # A PR that is due again after its `ok` run waits for the sleep.
    assigner.set_settings(db, {"prompt_paused": 0}, "alice")
    assert daemon.can_go_on(db, cfg)
    last = run_queue.due(db, cfg, NOW)[0][0]["number"]
    add_run(db, last, prompt_version=0, output='{"type": {"value": "bug"}}')
    assert run_queue.due(db, cfg, NOW) and not daemon.can_go_on(db, cfg)


def test_a_failed_prompt_run(cfg, db, fakes):
    allow_prompt_runs(db)
    review = reviewed(db, 1)
    fakes.fail = {1}
    # The fake stores a failed run. It gives no `retry`, and `max_failures` stops the tries.
    for _ in range(cfg.max_failures + 1):
        daemon.poll(db, cfg, None, "t", OFF)
        assert store.classification(db, SLUG, 1)["id"] == review
        assert assigner.needs_look(db, cfg, NOW) == []
    assert fakes.runs == [(1, "prompt")] * cfg.max_failures
    # A pause and the limit also hold a second try.
    db.execute("DELETE FROM run WHERE id > ?", (review + 1,))
    for setting, value in (("prompt_paused", 1), ("prompt_runs_per_day", 1)):
        assigner.set_settings(db, {"prompt_paused": 0, setting: value}, "test")
        assert run_queue.due(db, cfg, NOW) == [], setting
    # A push gives the normal run of a new head.
    db.execute("UPDATE pr SET head_sha = 'new'")
    assert [t for _, t in run_queue.due(db, cfg, NOW)] == ["head"]


def test_the_limit_of_the_prompt_runs(cfg, db, fakes):
    allow_prompt_runs(db)
    for n in (1, 2):
        reviewed(db, n)
    assigner.set_settings(db, {"prompt_runs_per_day": 2}, "test")
    day = timedelta(days=1)
    add_run(db, 1, status="failed", trigger="prompt", started=NOW - day + timedelta(seconds=1))
    add_run(db, 1, status="failed", trigger="prompt", started=NOW - day)
    # Runs of other triggers and outages do not count.
    add_run(db, 2, status="failed", trigger="manual")
    add_run(db, 2, status="failed", trigger="prompt", error="interrupted")
    assert store.day_runs(db, NOW, prompt=True)["count"] == 1
    daemon.poll(db, cfg, None, "t", OFF)
    assert [t for _, t in fakes.runs] == ["prompt"]
    # The `prompt` runs also count for the limit of all runs.
    assert store.day_runs(db, NOW)["count"] == 3
    daemon.poll(db, cfg, None, "t", OFF)
    assert len(fakes.runs) == 1
    held = store.day_runs(db, NOW, prompt=True)
    assert held["held"] and held["until"] == store.ts(NOW + timedelta(seconds=1))
    assert run_queue.due(db, cfg, store.parse(held["until"]))


@pytest.mark.parametrize("change", ["pause", "session", "nothing"])
def test_a_hold_during_the_usage_read_stops_the_prompt_run(cfg, db, fakes, change):
    allow_prompt_runs(db)
    reviewed(db, 1)

    def read_usage(force):
        if change == "pause":
            assigner.set_settings(db, {"prompt_paused": 1}, "alice")
        elif change == "session":
            allow_prompt_runs(db, session=50)

    daemon.make_runs(db, cfg, None, "t", OFF, None, read_usage)
    assert fakes.runs == ([(1, "prompt")] if change == "nothing" else [])
    if change == "pause":
        # The setting stays, also over a restart. After "Resume", the run comes with the next poll.
        assigner.init(db, cfg)
        daemon.poll(db, cfg, None, "t", OFF)
        assert fakes.runs == []
        assigner.set_settings(db, {"prompt_paused": 0}, "alice")
        daemon.poll(db, cfg, None, "t", OFF)
        assert fakes.runs == [(1, "prompt")]


def test_a_manual_run_deletes_its_request(cfg, db, fakes):
    for n in (1, 2, 3):
        add_pr(db, n)
        request(db, n, "2026-12-17T00:00:00Z")
    fakes.fail = {2}
    fakes.stop = {3}
    with pytest.raises(claude.ClaudeError):
        daemon.poll(db, cfg, None, "t", OFF)
    assert fakes.runs == [(1, "manual"), (2, "manual"), (3, "manual")]
    # An error that stops the poll deletes the request too, so a request gives one run.
    assert db.execute("SELECT * FROM request").fetchall() == []
    # The next poll makes no manual run: the failed PRs are `retry`.
    fakes.runs.clear()
    fakes.stop = set()
    daemon.poll(db, cfg, None, "t", OFF)
    assert fakes.runs == [(1, "retry"), (2, "retry"), (3, "retry")]


def test_a_stop_keeps_the_request_of_the_run(cfg, db, fakes):
    add_pr(db, 1)
    add_run(db, 1)
    request(db, 1, "2026-12-17T00:00:00Z")

    def hook(number):
        raise claude.Stopped

    fakes.hook = hook
    with pytest.raises(claude.Stopped):
        daemon.make_runs(db, cfg, None, "t", OFF, None)
    # The next start makes the run.
    assert [(pr["number"], t) for pr, t in run_queue.due(db, cfg, NOW)] == [(1, "manual")]


def test_a_poll_deletes_the_requests_of_prs_that_are_not_open(cfg, db, fakes):
    for n, state in ((1, "open"), (2, "closed"), (3, "merged")):
        add_pr(db, n, state=state)
        request(db, n, "2026-12-17T00:00:00Z")
    daemon.make_runs(db, cfg, None, "t", OFF, None)
    # #2 and #3 get no run, and their requests are gone.
    assert fakes.runs == [(1, "manual")]
    assert store.requests(db) == {}


def test_poll_runs_each_due_pr(cfg, db, fakes, caplog):
    for n in (1, 2, 3):
        add_pr(db, n)
    fakes.fail = {1}
    caplog.set_level(logging.INFO)
    with activity.loop("Poll"):
        daemon.poll(db, cfg, None, "t", WRITER)
        [poll] = activity.loops()
    assert (poll.step, poll.done, poll.total) == ("Model runs", 3, 3)
    assert fakes.runs == [(1, "first"), (2, "first"), (3, "first")]
    # The fake runs end as failed, and `classify.run` logs each run.
    assert caplog.messages[-1] == "poll: 3 runs in 0 s: 3 failed"


def test_poll_stops_at_a_cli_error(cfg, db, fakes):
    for n in (1, 2):
        add_pr(db, n)
    fakes.stop = {1}
    with pytest.raises(claude.ClaudeError):
        daemon.poll(db, cfg, None, "t", OFF)
    assert [r[0] for r in fakes.runs] == [1]


def test_the_runs_a_day_hold_each_run(cfg, db, fakes, caplog):
    caplog.set_level(logging.INFO)
    for n in range(1, 5):
        add_pr(db, n)
    # Runs of each trigger count, for 24 hours.
    add_run(db, 4, started=NOW - timedelta(hours=24))
    add_run(db, 4, trigger="head", started=NOW - timedelta(hours=23))
    add_run(db, 4, trigger="manual", started=NOW - timedelta(hours=2))
    assigner.set_settings(db, {"max_runs_per_day": 3}, "test")
    daemon.poll(db, cfg, None, "t", OFF)
    assert fakes.runs == [(1, "first")]
    held = "runs held: 3 in the last 24 hours (limit 3)"
    assert held in caplog.text
    # A request waits too, and gets its run when an old run no longer counts.
    request(db, 3, store.ts(NOW))
    fakes.runs.clear()
    daemon.poll(db, cfg, None, "t", OFF)
    assert fakes.runs == [] and list(store.requests(db)) == [(SLUG, 3)]
    day = store.day_runs(db, NOW)
    assert day == {"count": 3, "limit": 3, "held": True, "until": "2026-12-17T13:00:00Z"}
    later = store.parse(day["until"])
    assert not store.day_runs(db, later)["held"]
    assert store.day_runs(db, later - timedelta(seconds=1))["held"]
    assigner.set_settings(db, {"max_runs_per_day": 4}, "test")
    daemon.poll(db, cfg, None, "t", OFF)
    assert fakes.runs == [(3, "manual")] and store.requests(db) == {}
    # With a limit of 0, no run starts.
    assigner.set_settings(db, {"max_runs_per_day": 0}, "test")
    empty = {"count": 0, "limit": 0, "held": True, "until": None}
    assert store.day_runs(db, NOW + timedelta(days=2)) == empty


def test_the_runs_a_day_leave_out_outages(cfg, db):
    assigner.init(db, cfg)
    add_pr(db)
    for error in ["interrupted", "cli: x", "cli: y"]:
        add_run(db, status="failed", error=error)
    # A git error before the model.
    add_run(db, status="failed", error="CalledProcessError: x", system_prompt=None)
    add_run(db, status="failed", error="invalid output")
    add_run(db, status="running")
    assert store.day_runs(db, NOW)["count"] == 2


@pytest.mark.parametrize(
    "session,weekly,read_at,resets_at,held",
    [
        (80, 10, NOW, "2026-12-17T14:00:00Z", True),
        (10, 95, NOW, "2026-12-17T14:00:00Z", True),
        (80, 10, NOW, None, True),
        (79.5, 89, NOW, "2026-12-17T14:00:00Z", False),
        # A past reset time does not hold the runs. An old read holds them until a known reset time.
        (100, 100, NOW, "2026-12-17T11:00:00Z", False),
        (100, 100, NOW - timedelta(days=3), "2026-12-17T14:00:00Z", True),
        (100, 100, NOW - timedelta(minutes=31), None, False),
    ],
)
def test_usage_limits_hold_each_run(cfg, db, fakes, session, weekly, read_at, resets_at, held):
    assigner.init(db, cfg)
    add_pr(db, 1)
    add_pr(db, 2)
    add_run(db, 2, status="failed", started=NOW - timedelta(days=2))
    add_usage(db, session, weekly, read_at, resets_at)
    daemon.make_runs(db, cfg, None, "t", OFF, None)
    # The `Fable only` window at 100% has no limit.
    assert fakes.runs == ([] if held else [(1, "first"), (2, "retry")])


def test_poll_reads_the_usage(cfg, db, fakes, monkeypatch):
    assigner.init(db, cfg)
    add_pr(db)
    window = {"key": "primary", "label": "Session", "used_percent": 100, "resets_at": None}
    monkeypatch.setattr(usage, "update", UPDATE)
    monkeypatch.setattr(usage, "installed", lambda: True)
    monkeypatch.setattr(usage, "read", lambda run: {"windows": [window]})
    reads = []
    monkeypatch.setattr(facts, "refresh", lambda *args: reads.append("refresh"))
    monkeypatch.setattr(usage, "read", lambda run: reads.append("usage") or {"windows": [window]})
    daemon.poll(db, cfg, None, "t", OFF)
    assert db.execute("SELECT read_at FROM usage").fetchone()[0] == store.ts(NOW)
    assert fakes.runs == []
    # One read before the refresh and one after the runs.
    assert reads == ["usage", "refresh", "usage"]
    window["used_percent"] = 10
    daemon.poll(db, cfg, None, "t", OFF)
    assert [r[0] for r in fakes.runs] == [1]


def test_no_usage_read_holds_no_run(cfg, db, fakes):
    add_pr(db)
    assert daemon.usage_state(db, NOW) == "usage limiter off: no usage read"
    daemon.make_runs(db, cfg, None, "t", OFF, None)
    assert [r[0] for r in fakes.runs] == [1]


def test_usage_state_is_logged_once_per_poll(cfg, db, fakes, caplog):
    caplog.set_level(logging.INFO)
    assigner.init(db, cfg)
    assigner.set_settings(db, {"max_weekly_percent": 50}, "alice")
    add_pr(db)
    add_usage(db, weekly=50)
    daemon.make_runs(db, cfg, None, "t", OFF, None)
    held = "runs held at the usage limits: Weekly 50% (limit 50%) until 2026-12-17T14:00:00Z"
    # The header gives the state, and the check before the run does not log it again.
    assert caplog.messages == [f"poll: 1 open PR, 1 run due (1 first); {held}"]
    assert fakes.runs == []
    caplog.clear()
    add_usage(db, weekly=49)
    daemon.make_runs(db, cfg, None, "t", OFF, None)
    assert caplog.messages[0] == (
        "poll: 1 open PR, 1 run due (1 first); under the usage limits (Session 10%, Weekly 49%)"
    )
    assert "runs go on" not in caplog.text
    # An old read counts until the reset time. Then the window is new.
    for read_at, resets_at, text in (
        (NOW - timedelta(days=2), "2026-12-17T14:00:00Z", "(Session 10%, Weekly 49%)"),
        (NOW - timedelta(days=2), "2026-12-17T11:00:00Z", "(Session 0%, Weekly 0%)"),
    ):
        add_usage(db, weekly=49, read_at=read_at, resets_at=resets_at)
        assert daemon.usage_state(db, NOW) == f"under the usage limits {text}"
    add_usage(db, weekly=49)
    # A change during a poll is logged once.
    caplog.clear()
    add_pr(db, 2)

    def hook(number):
        with contextlib.closing(store.connect(store.path(cfg))) as other:
            add_usage(other, weekly=50)

    fakes.hook = hook
    daemon.make_runs(db, cfg, None, "t", OFF, None)
    # #2 runs, then the limit holds the retry of #1.
    assert [r[0] for r in fakes.runs] == [1, 2]
    assert caplog.text.count(held) == 1


def test_the_daemon_reads_the_usage_again_between_runs(cfg, db, fakes, monkeypatch):
    assigner.init(db, cfg)
    for n in range(1, 6):
        add_pr(db, n)
    clock, reads = [NOW], []
    monkeypatch.setattr(store, "now", lambda: clock[0])

    def update(db, last):
        reads.append(clock[0] - NOW)
        add_usage(db, weekly=95 if len(reads) == 3 else 10, read_at=clock[0])

    monkeypatch.setattr(usage, "update", update)

    def hook(number):
        clock[0] += timedelta(seconds=20)

    fakes.hook = hook
    read_usage = daemon.usage_reader(db)
    read_usage(True)
    daemon.make_runs(db, cfg, None, "t", OFF, None, read_usage)
    # A run starts each 20 seconds, and a read 30 seconds or more old is read again. The third read
    # is over the weekly limit, so #5 waits.
    assert reads == [timedelta(seconds=s) for s in (0, 40, 80)]
    assert [r[0] for r in fakes.runs] == [1, 2, 3, 4]


def test_a_slow_usage_read_does_not_hold_each_run(cfg, db, fakes, monkeypatch):
    clock, reads = [NOW], []
    monkeypatch.setattr(store, "now", lambda: clock[0])

    def update(db, last):
        reads.append(clock[0])
        clock[0] += timedelta(seconds=usage.TIMEOUT)
        return "codexbar took over 60 s"

    monkeypatch.setattr(usage, "update", update)
    for n in range(1, 6):
        add_pr(db, n)
    daemon.make_runs(db, cfg, None, "t", OFF, None, daemon.usage_reader(db))
    assert len(fakes.runs) == 5 and len(reads) == 1


def test_max_runs_stops_a_poll(cfg, db, fakes):
    for n in range(1, 5):
        add_pr(db, n)
    daemon.poll(db, cfg, None, "t", OFF, max_runs=2)
    assert [r[0] for r in fakes.runs] == [1, 2]


def test_a_pr_that_breaks_the_cli_waits_after_max_failures(cfg, db, fakes):
    # An old interrupted run makes both PRs `retry`, so #1 comes first.
    for n in (1, 2):
        add_pr(db, n)
        add_run(db, n, status="failed", started=NOW - timedelta(days=2), error="interrupted")
    fakes.stop = {1}
    # Each poll stops at #1. After `max_failures` tries, #1 is not due, and #2 gets its run.
    for _ in range(cfg.max_failures):
        with pytest.raises(claude.ClaudeError):
            daemon.poll(db, cfg, None, "t", OFF)
    daemon.poll(db, cfg, None, "t", OFF)
    assert [r[0] for r in fakes.runs] == [1] * cfg.max_failures + [2]
    # After `FAILURE_HOURS`, #1 is due again.
    later = NOW + timedelta(hours=store.FAILURE_HOURS)
    assert [(pr["number"], t) for pr, t in run_queue.due(db, cfg, later)] == [
        (1, "retry"),
        (2, "retry"),
    ]


# The longest wait of a test thread. A broken build fails at it and does not hang.
WAIT = 5


@pytest.mark.parametrize("limit", [1, 2, 3])
@pytest.mark.parametrize("flag", [False, True])
def test_runs_are_made_with_max_concurrent_runs_at_once(cfg, db, fakes, limit, flag):
    """The setting, or the `parallel` argument in place of it, bounds the runs in flight."""
    for n in range(1, 7):
        add_pr(db, n)
    set_runs(db, cfg, 1 if flag else limit)
    # Each run waits for `limit - 1` others, so the runs must overlap to finish.
    barrier = threading.Barrier(limit, timeout=WAIT)
    lock, active, high = threading.Lock(), [0], [0]

    def hook(number):
        with lock:
            active[0] += 1
            high[0] = max(high[0], active[0])
        barrier.wait()
        with lock:
            active[0] -= 1

    fakes.hook = hook
    parallel = limit if flag else None
    daemon.make_runs(db, cfg, None, "t", OFF, None, parallel=parallel)
    assert sorted(r[0] for r in fakes.runs) == [1, 2, 3, 4, 5, 6]
    assert high[0] == limit


def test_the_runs_a_day_count_the_runs_in_flight(cfg, db, fakes, monkeypatch):
    for n in (1, 2):
        add_pr(db, n)
    set_runs(db, cfg, 2)
    assigner.set_settings(db, {"max_runs_per_day": 1}, "test")
    # The run of #1 has no row until the check of #2 is done.
    checks, checked = [], threading.Event()
    real = store.day_runs

    def day_runs(*args):
        checks.append(day := real(*args))
        if len(checks) == 2:
            checked.set()
        return day

    fakes.hook = lambda number: checked.wait(WAIT)
    monkeypatch.setattr(store, "day_runs", day_runs)
    daemon.make_runs(db, cfg, None, "t", OFF, None)
    assert fakes.runs == [(1, "first")]
    assert [day["held"] for day in checks] == [False, True]


def test_a_stop_error_lets_the_runs_in_flight_finish(cfg, db, fakes, monkeypatch, caplog):
    for n in (1, 2, 3):
        add_pr(db, n)
    set_runs(db, cfg, 2)
    fakes.stop = {1}
    futures, started, finished = [], threading.Event(), []

    class Pool(daemon.ThreadPoolExecutor):
        def submit(self, fn, *args):
            futures.append(super().submit(fn, *args))
            return futures[-1]

    def hook(number):
        if number == 1:
            # #1 raises its stop error while #2 runs.
            assert started.wait(WAIT)
            return
        started.set()
        done = threading.Event()
        futures[0].add_done_callback(lambda f: done.set())
        assert done.wait(WAIT)
        finished.append(number)
        raise RateLimited("x")

    fakes.hook = hook
    monkeypatch.setattr(daemon, "ThreadPoolExecutor", Pool)
    with pytest.raises(claude.ClaudeError, match="Not logged in"):
        daemon.make_runs(db, cfg, None, "t", OFF, None)
    # #2 finished after the stop, and #3 did not start.
    assert sorted(r[0] for r in fakes.runs) == [1, 2] and finished == [2]
    assert "another error while the runs stopped: RateLimited('x')" in caplog.text


@pytest.fixture
def sigint():
    """Set the handler of SIGINT that Python has by default.

    A shell starts a job with `&` so that it ignores SIGINT, and Python keeps that.
    """
    old = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, old)


@pytest.mark.usefixtures("sigint")
@pytest.mark.parametrize("prs", [2, 3])
def test_ctrl_c_stops_the_runs_in_flight_at_once(cfg, db, monkeypatch, caplog, prs):
    """Ctrl-C sets `claude.STOP`, and the runs in flight stop as `claude.run` does.

    With 2 PRs, all runs are handed out at Ctrl-C; with 3, one waits.
    """
    for n in range(1, prs + 1):
        add_pr(db, n)
    set_runs(db, cfg, 2)
    started = threading.Barrier(2, timeout=WAIT)

    def run(db, cfg, client, token, writer, slug, number, trigger):
        add_run(db, number, status="running")
        # The signal goes to a worker thread, as it can at Ctrl-C.
        if started.wait() == 0:
            signal.pthread_kill(threading.get_ident(), signal.SIGINT)
        if claude.STOP.wait(WAIT):
            raise claude.Stopped

    monkeypatch.setattr(classify, "run", run)
    start = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        daemon.make_runs(db, cfg, None, "t", OFF, None)
    assert time.monotonic() - start < WAIT
    rows = db.execute("SELECT number, status FROM run ORDER BY number")
    assert [tuple(r) for r in rows] == [
        (1, "running"),
        (2, "running"),
    ]
    assert "another error" not in caplog.text
    daemon.interrupt(db)
    assert {r["error"] for r in db.execute("SELECT * FROM run")} == {store.INTERRUPTED}


def test_the_runs_in_progress_are_logged(cfg, db, fakes, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(daemon, "PROGRESS_SECONDS", 0)
    add_pr(db, 1)
    fakes.hook = lambda number: time.sleep(3 * daemon.TICK)
    daemon.make_runs(db, cfg, None, "t", OFF, None)
    assert any(m.startswith("1 run in progress: o/r#1 (") for m in caplog.messages)


def test_a_request_goes_next_and_a_failed_run_waits_for_the_next_poll(cfg, db, fakes):
    for n in range(1, 5):
        add_pr(db, n)
    fakes.fail = {1}

    def hook(number):
        # In the run of #2: requests of #1, which had its run, and of #4, which waits for one.
        if len(fakes.runs) == 2:
            with contextlib.closing(store.connect(store.path(cfg))) as own:
                for n in (1, 4):
                    request(own, n, store.ts(NOW))

    fakes.hook = hook
    daemon.make_runs(db, cfg, None, "t", OFF, None)
    assert fakes.runs == [*[(1, "first"), (2, "first"), (1, "manual"), (4, "manual"), (3, "first")]]


def test_a_request_of_a_pr_in_flight_waits_for_its_run(cfg, db, fakes):
    for n in (1, 2):
        add_pr(db, n)
    set_runs(db, cfg, 2)
    active, overlaps, second = set(), [], threading.Event()

    def hook(number):
        overlaps.append(number in active)
        active.add(number)
        if len(fakes.runs) > 2:
            return
        if number == 1:
            # #2 ends after the request, with #1 in flight, so a worker is free.
            with contextlib.closing(store.connect(store.path(cfg))) as own:
                request(own, 1, store.ts(NOW))
            second.set()
            time.sleep(3 * daemon.TICK)
        else:
            second.wait(WAIT)
        active.discard(number)

    fakes.hook = hook
    daemon.make_runs(db, cfg, None, "t", OFF, None)
    # No other run is due when the request comes. It gets its run in the same poll.
    assert sorted(fakes.runs) == [(1, "first"), (1, "manual"), (2, "first")]
    assert not any(overlaps)


def test_max_runs_counts_the_runs_handed_out(cfg, db, fakes):
    for n in range(1, 6):
        add_pr(db, n)
    set_runs(db, cfg, 2)
    daemon.make_runs(db, cfg, None, "t", OFF, 3)
    assert sorted(r[0] for r in fakes.runs) == [1, 2, 3]


# The `run.labels` of a run with one label to send.
DOCS = {"new": ["docs"], "by_model": [], "withheld": False, "applied": False}


def test_apply_stored(cfg, db, fakes, monkeypatch):
    added = []

    def add_labels(self, db, client, slug, node_id, labels):
        added.append((node_id, list(labels)))

    off = []
    monkeypatch.setattr(github.Writer, "add_labels", add_labels)
    monkeypatch.setattr(github.Writer, "remove_labels", lambda self, db, *args: off.append(args))
    # The labels of the PR come from GitHub at the write, not from the `pr` row.
    bug = {"id": "B", "name": "bug", "own": False}
    monkeypatch.setattr(github, "pr_labels", lambda client, pr_id: ([bug], []))
    add_pr(db, 1)
    add_pr(db, 2)
    add_pr(db, 3)
    new = {"new": ["bug", "docs", "area: core"], "by_model": ["impact: native"], "withheld": False}
    new["applied"] = False
    one = add_run(db, 1, labels=json.dumps(new))
    add_run(db, 2, labels=json.dumps(new | {"applied": True, "by_model": []}))
    # Of a run of another head, only the field tags go on.
    old = add_run(db, 3, head="o" * 40, labels=json.dumps(new))
    set_writes(db, cfg)
    daemon.poll(db, cfg, None, "t", WRITER)
    set_writes(db, cfg, "write_labels")
    daemon.poll(db, cfg, None, "t", OFF)
    assert added == []
    daemon.poll(db, cfg, None, "t", WRITER)
    assert added == [
        ("PR_1", ["docs", "area: core", "impact: native"]),
        ("PR_3", ["impact: native"]),
    ]
    assert (
        json.loads(db.execute("SELECT labels FROM run WHERE id = ?", (old,)).fetchone()[0]) == new
    )
    found = json.loads(db.execute("SELECT labels FROM run WHERE id = ?", (one,)).fetchone()[0])
    assert found == new | {"applied": True}
    on_pr = json.dumps([{"name": "impact: native", "by": "bot", "human": False}])
    db.execute("UPDATE pr SET labels = ? WHERE number != 2", (on_pr,))
    daemon.poll(db, cfg, None, "t", WRITER)
    assert len(added) == 2
    # The run selects the other label than the one that the bot added before.
    old = {"id": "W", "name": "impact: webgpu", "own": True}
    db.execute("UPDATE pr SET labels = ? WHERE number = 1", (json.dumps([old]),))
    monkeypatch.setattr(github, "pr_labels", lambda client, pr_id: ([old], []))
    daemon.poll(db, cfg, None, "t", WRITER)
    assert added.pop() == ("PR_1", ["impact: native"]) and off[-1] == ("PR_1", ["W"])
    # A person removed the only label of the field: it comes back after `relabel_hours`, 1 here. The
    # other labels of the run stay off.
    db.execute("UPDATE pr SET labels = '[]' WHERE number = 1")
    for hours, sent in ((0.5, []), (2, ["impact: native"])):
        gone = [{"name": "impact: native", "at": store.ts(NOW - timedelta(hours=hours))}]
        monkeypatch.setattr(github, "pr_labels", lambda client, pr_id, gone=gone: ([], gone))
        # The `pr` row does not have the removal yet.
        db.execute("UPDATE pr SET unlabeled = '[]' WHERE number = 1")
        daemon.poll(db, cfg, None, "t", WRITER)
        assert added.pop() == ("PR_1", sent)
        # With it, a PR that waits for the time gets no request.
        db.execute("UPDATE pr SET unlabeled = ? WHERE number = 1", (json.dumps(gone),))
        assert bool(store.unsent(db, cfg, assigner.relabel_since(db, NOW))) == bool(sent)


def test_describe_labels(cfg, db, fakes, monkeypatch, caplog):
    set_writes(db, cfg, "write_label_descriptions")
    cfg.repos = [Repo("o/r", tags=[Tag("a", "New a."), Tag("gone", "G.")]), Repo("o/s")]
    found = [
        {"id": "1", "name": "A", "color": "x", "description": None},
        {"id": "2", "name": "other", "color": "x", "description": "Old"},
    ]
    set_to, created = [], []
    monkeypatch.setattr(github, "labels", lambda client, slug: found)
    monkeypatch.setattr(github.Writer, "create_label", lambda self, db, *args: created.append(args))
    monkeypatch.setattr(
        github.Writer, "describe_label", lambda self, db, *args: set_to.append(args)
    )
    daemon.poll(db, cfg, None, "t", OFF)
    assert set_to == []
    daemon.poll(db, cfg, None, "t", WRITER)
    assert set_to == [("1", "New a.")]
    assert created == [("write_label_descriptions", "o/r", "gone", "G.")]
    # The setting is read in each poll.
    set_writes(db, cfg)
    daemon.poll(db, cfg, None, "t", WRITER)
    assert len(set_to) == 1
    set_writes(db, cfg, "write_label_descriptions")

    def labels(client, slug):
        raise GraphQLError("no") if slug == "o/r" else RateLimited("x")

    monkeypatch.setattr(github, "labels", labels)
    with pytest.raises(RateLimited):
        daemon.describe_labels(db, cfg, None, WRITER)
    assert "o/r: label description write failed: GraphQLError('no')" in caplog.text


def test_the_labels_of_a_poll_stop_when_the_setting_goes_off(cfg, db, monkeypatch):
    added = []

    def add_labels(self, db, client, slug, node_id, labels):
        added.append(node_id)
        assigner.set_settings(db, {"write_labels": 0}, "alice")

    monkeypatch.setattr(github.Writer, "add_labels", add_labels)
    monkeypatch.setattr(github, "pr_labels", lambda client, pr_id: ([], []))
    set_writes(db, cfg, "write_labels")
    for n in (1, 2):
        add_pr(db, n)
        add_run(db, n, labels=json.dumps(DOCS))
    daemon.apply_stored(db, cfg, None, WRITER)
    assert added == ["PR_1"]


def test_a_failed_label_write_skips_only_its_pr(cfg, db, fakes, monkeypatch, caplog):
    def add_labels(self, db, client, slug, node_id, labels):
        if node_id == "PR_1":
            raise GraphQLError("Resource not accessible\x1b[2J")

    monkeypatch.setattr(github.Writer, "add_labels", add_labels)
    monkeypatch.setattr(github, "pr_labels", lambda client, pr_id: ([], []))
    new = json.dumps(DOCS)
    add_pr(db, 1)
    add_pr(db, 2)
    one, two = add_run(db, 1, labels=new), add_run(db, 2, labels=new)
    set_writes(db, cfg, "write_labels")
    daemon.apply_stored(db, cfg, None, WRITER)
    applied = {r["id"]: json.loads(r["labels"])["applied"] for r in db.execute("SELECT * FROM run")}
    assert applied == {one: False, two: True}
    assert (
        "o/r#1: label write failed: GraphQLError('Resource not accessible\\x1b[2J')" in caplog.text
    )

    def stop(*args):
        raise RateLimited("x")

    monkeypatch.setattr(github.Writer, "add_labels", stop)
    with pytest.raises(RateLimited):
        daemon.apply_stored(db, cfg, None, WRITER)


def test_interrupt(db):
    add_pr(db)
    running, ok = add_run(db, status="running"), add_run(db)
    daemon.interrupt(db)
    rows = {r["id"]: r for r in store.runs(db, SLUG, 1)}
    assert (rows[running]["status"], rows[running]["error"]) == ("failed", "interrupted")
    assert rows[running]["finished_at"] and rows[ok]["status"] == "ok"


def test_a_stop_before_the_runs_is_not_lost(cfg, db, fakes):
    for n in (1, 2):
        add_pr(db, n)
    claude.STOP.set()
    with pytest.raises(claude.Stopped):
        daemon.make_runs(db, cfg, None, "t", OFF, None)
    assert fakes.runs == []


def test_a_wake_ends_the_sleep(cfg, db, fakes):
    add_pr(db)
    add_run(db)
    sleeps = []

    class Wake(threading.Event):
        def wait(self, timeout):
            sleeps.append(timeout)
            if len(sleeps) == 1:
                request(db, 1, store.ts(NOW))
            else:
                claude.STOP.set()
            timer = threading.Timer(0.05, self.set)
            timer.start()
            assert super().wait(WAIT)
            timer.join()

    # The first wake makes the requested run, and the second one, after a stop, ends the loop.
    wake_push = threading.Event()
    daemon.daemon(db, cfg, None, "t", OFF, Wake(), wake_push)
    assert fakes.runs == [(1, "manual")]
    assert sleeps == [cfg.poll_minutes * 60] * 2
    # The assigner sync wakes the push.
    assert wake_push.is_set()
    assert db.execute("SELECT step FROM daemon").fetchone()[0] == "stopped"


class Stop(Exception):
    pass


def test_the_daemon_ends_a_run_whose_end_was_not_written(cfg, db, fakes, monkeypatch):
    add_pr(db)
    add_run(db, status="running")
    monkeypatch.setattr(usage, "update", lambda db, last: None)
    monkeypatch.setattr(facts, "refresh", lambda *args: None)

    def sleep(seconds):
        raise Stop

    with pytest.raises(Stop):
        daemon.daemon(db, cfg, None, "t", OFF, wake(sleep), threading.Event())
    assert store.runs(db, SLUG, 1)[0]["error"] == "interrupted"


def test_daemon_loop(cfg, db, monkeypatch):
    calls = []
    fake = SimpleNamespace(
        init=lambda db, cfg: calls.append("init"),
        sync=lambda db, cfg, now: calls.append("sync"),
        scheduled_dispatches=lambda db, cfg, now: calls.append("dispatches") or [],
    )
    monkeypatch.setattr(daemon, "assigner", fake)
    usage_errors = []

    def update(db, last):
        usage_errors.append(last)
        calls.append("usage")
        return "codexbar gave no JSON"

    monkeypatch.setattr(usage, "update", update)
    monkeypatch.setattr(claude, "login_ends", lambda: calls.append("login"))
    # The refresh of the docs raises, then does not get one doc. The loop goes on, and tries again
    # after a day: in each second loop.
    cfg.poll_minutes = 12 * 60
    monkeypatch.setattr(docs, "stale", lambda cfg, now: True)

    def build(cfg):
        calls.append("docs")
        if calls.count("docs") == 1:
            raise RuntimeError("no disk space")
        return ["gl"]

    monkeypatch.setattr(docs, "build", build)
    refreshes = iter([None, None, RuntimeError("GitHub is down"), *[None] * 4])
    runs = iter([None, claude.ClaudeError("Not logged in"), None])

    def refresh(db, cfg, client, now):
        calls.append("refresh")
        if error := next(refreshes):
            raise error

    def make_runs(db, cfg, client, token, writer, max_runs, read_usage):
        calls.append("runs")
        assert max_runs is None
        if error := next(runs):
            raise error

    clock = [NOW]
    monkeypatch.setattr(store, "now", lambda: clock[0])

    def sleep(seconds):
        assert seconds == cfg.poll_minutes * 60
        clock[0] += timedelta(seconds=seconds)
        calls.append("sleep")
        if calls.count("sleep") == 4:
            raise Stop

    monkeypatch.setattr(facts, "refresh", refresh)
    monkeypatch.setattr(daemon, "make_runs", make_runs)
    asleep = []

    def sleep_and_look(seconds):
        row = db.execute("SELECT * FROM daemon").fetchone()
        minutes = (store.parse(row["due"]) - store.parse(row["at"])).total_seconds() / 60
        asleep.append((row["step"], minutes, json.loads(row["failed"])))
        sleep(seconds)

    with pytest.raises(Stop):
        daemon.daemon(db, cfg, None, "t", OFF, wake(sleep_and_look), threading.Event())
    # A failed step shows, with the time of its first error, until it ends with no error.
    loops = [store.ts(NOW + timedelta(minutes=n * cfg.poll_minutes)) for n in range(3)]
    assert asleep == [
        ("sleep", cfg.poll_minutes, {"docs": loops[0]}),
        ("sleep", cfg.poll_minutes, {"docs": loops[0], "PRs": loops[1]}),
        ("sleep", cfg.poll_minutes, {"docs": loops[0], "runs": loops[2]}),
        ("sleep", cfg.poll_minutes, {"docs": loops[0]}),
    ]
    row = db.execute("SELECT step, due, started_at FROM daemon").fetchone()
    assert tuple(row) == ("stopped", None, store.ts(NOW))
    # A failed refresh skips the runs and the assigner. A failed run step does not skip the
    # assigner. The Claude usage is read before and after the runs, with the error of the previous
    # read.
    assert calls == [
        *["init", "docs", "usage", "login", "refresh", "sync", "runs", "usage"],
        *["refresh", "sync", "dispatches", "sleep"],
        *["usage", "login", "refresh", "sleep"],
        *["docs", "usage", "login", "refresh", "sync", "runs", "usage"],
        *["refresh", "sync", "dispatches", "sleep"],
        *["usage", "login", "refresh", "sync", "runs", "usage"],
        *["refresh", "sync", "dispatches", "sleep"],
    ]
    assert usage_errors == [None] + ["codexbar gave no JSON"] * 6


def test_a_request_does_not_wait_for_a_run_in_flight(cfg, db, fakes, monkeypatch):
    monkeypatch.setattr(daemon, "REQUEST_SECONDS", 0.1)
    set_runs(db, cfg, 2)
    add_pr(db, 1)
    add_pr(db, 2)
    add_run(db, 2)
    started = threading.Event()

    def hook(number):
        if number == 1:
            with contextlib.closing(store.connect(store.path(cfg))) as own:
                request(own, 2, store.ts(NOW))
            # The run of #1 ends only after the start of the run of #2.
            assert started.wait(5)
        else:
            started.set()

    fakes.hook = hook
    daemon.make_runs(db, cfg, None, "t", OFF, None)
    assert fakes.runs == [(1, "first"), (2, "manual")]


def test_the_daemon_reads_each_open_pr_again_at_its_start(cfg, db, fakes, monkeypatch):
    add_pr(db, 1, additions=5)
    add_pr(db, 2, additions=5, state="closed")
    seen = []

    def refresh(db, cfg, client, now):
        seen.append(
            [r["additions"] for r in db.execute("SELECT additions FROM pr ORDER BY number")]
        )
        db.execute("UPDATE pr SET additions = 6 WHERE additions IS NULL")

    def sleep(seconds):
        raise Stop

    monkeypatch.setattr(facts, "refresh", refresh)
    with pytest.raises(Stop):
        daemon.daemon(db, cfg, None, "t", OFF, wake(sleep), threading.Event())
    assert seen == [[None, 5], [6, 5]]


def test_a_due_first_run_does_not_hold_the_dispatches(cfg, db, fakes, monkeypatch):
    calls, noop = [], lambda *args: None
    fake = SimpleNamespace(
        init=noop,
        sync=noop,
        scheduled_dispatches=lambda *args: calls.append("dispatches") or [],
        settings=assigner.settings,
        relabel_since=assigner.relabel_since,
    )
    monkeypatch.setattr(daemon, "assigner", fake)
    monkeypatch.setattr(usage, "update", noop)
    # No run is made, as while a usage limit holds the runs.
    monkeypatch.setattr(daemon, "make_runs", noop)
    add_pr(db, 1)

    def sleep(seconds):
        raise Stop

    with pytest.raises(Stop):
        daemon.daemon(db, cfg, None, "t", OFF, wake(sleep), threading.Event())
    assert run_queue.due(db, cfg, NOW)[0][1] == "first"
    assert calls == ["dispatches"]


def test_daemon_sleeps_when_the_runs_a_day_hold_the_next_run(cfg, db, fakes, monkeypatch):
    noop = lambda *args: None  # noqa: E731
    fake = SimpleNamespace(
        init=noop,
        sync=noop,
        scheduled_dispatches=lambda *args: [],
        settings=assigner.settings,
        relabel_since=assigner.relabel_since,
    )
    monkeypatch.setattr(daemon, "assigner", fake)
    monkeypatch.setattr(usage, "update", noop)
    for n in (1, 2, 3):
        add_pr(db, n)
    assigner.set_settings(db, {"max_runs_per_day": 2}, "test")

    def sleep(seconds):
        raise Stop

    with pytest.raises(Stop):
        daemon.daemon(db, cfg, None, "t", OFF, wake(sleep), threading.Event())
    assert fakes.runs == [(1, "first"), (2, "first")]
    assert (3, "first") in [(pr["number"], t) for pr, t in run_queue.due(db, cfg, NOW)]


def test_each_run_handed_out_is_a_check_in(cfg, db, fakes, monkeypatch):
    assigner.init(db, cfg)
    monkeypatch.setattr(usage, "update", lambda *args: None)
    steps = []
    checker = daemon.checker

    def spy(db, cfg):
        check_in = checker(db, cfg)
        return lambda step, failed={}: (steps.append(step), check_in(step, failed))

    monkeypatch.setattr(daemon, "checker", spy)
    for n in (1, 2):
        add_pr(db, n)

    def sleep(seconds):
        raise Stop

    with pytest.raises(Stop):
        daemon.daemon(db, cfg, None, "t", OFF, wake(sleep), threading.Event())
    assert steps == ["PRs", "runs", "runs", "runs", "dispatches", "sleep", None]


def test_the_end_of_the_claude_login_stays_until_the_next_good_read(cfg, db, monkeypatch, caplog):
    def fail():
        raise ValueError("the output of the CLI")

    def stored():
        return db.execute("SELECT login_ends FROM daemon").fetchone()[0]

    daemon.checker(db, cfg)("PRs")
    monkeypatch.setattr(claude, "login_ends", lambda: NOW)
    daemon.read_login(db)
    monkeypatch.setattr(claude, "login_ends", fail)
    daemon.read_login(db)
    # A new start of the daemon.
    daemon.checker(db, cfg)("docs")
    assert stored() == store.ts(NOW)
    assert "ValueError" in caplog.text and "the output" not in caplog.text
    monkeypatch.setattr(claude, "login_ends", lambda: None)
    daemon.read_login(db)
    assert stored() is None


def test_a_failed_measure_of_the_folders_does_not_stop_the_daemon(cfg, db, monkeypatch, caplog):
    def sizes():
        return tuple(db.execute("SELECT git_bytes, docs_bytes FROM daemon").fetchone())

    def loop():
        with pytest.raises(Stop):
            daemon.daemon(db, cfg, None, "t", OFF, wake(stop), threading.Event())

    def stop(seconds):
        raise Stop

    def fail(path):
        raise PermissionError(path)

    monkeypatch.setattr(facts, "refresh", lambda *a: None)
    monkeypatch.setattr(usage, "update", lambda db, last: None)
    monkeypatch.setattr(claude, "login_ends", lambda: None)
    monkeypatch.setattr(docs, "stale", lambda cfg, now: False)
    loop()
    # The docs folder of the tests can have files.
    assert sizes()[0] == 0
    before = sizes()
    monkeypatch.setattr(daemon, "folder_size", fail)
    loop()
    assert sizes() == before and "PermissionError" in caplog.text
    assert db.execute("SELECT failed FROM daemon").fetchone()[0] == "{}"


def test_a_failed_check_in_does_not_stop_the_daemon(cfg, db, caplog):
    db.execute("DROP TABLE daemon")
    daemon.checker(db, cfg)("runs")
    assert "the check-in of the daemon failed" in caplog.text
