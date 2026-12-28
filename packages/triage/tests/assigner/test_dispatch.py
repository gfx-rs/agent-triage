import json
import sqlite3
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest

from triage import assigner, store
from triage.assigner.dispatch import choose
from triage.assigner.tables import insert_assignment
from triage.config import Reviewer
from triage.web import views


def row(db, dispatch_id):
    return db.execute("SELECT * FROM dispatch WHERE id = ?", (dispatch_id,)).fetchone()


def prs(add_pr, add_run, numbers, **over):
    for n in numbers:
        add_pr(n, **over)
        add_run(n)


SHARES = {
    "share_maintainer": 6,
    "share_webgpu_bug": 2,
    "share_native_bug": 2,
    "share_webgpu_enhancement": 1,
    "share_native_enhancement": 1,
}


def pool_entry(number, category, weight=1):
    return {
        "repo": "o/r",
        "number": number,
        "author": "x",
        "category": category,
        "weight": weight,
    }


def test_categories_follow_the_shares():
    # 100 WebGPU bugs and 1 PR of each other category: the count does not change the share.
    entries = [pool_entry(n, "webgpu_bug") for n in range(100)]
    entries += [
        pool_entry(100, "native_bug"),
        pool_entry(101, "webgpu_enhancement"),
        pool_entry(102, "native_enhancement"),
        pool_entry(103, "maintainer", 0.01),
    ]
    categories = {e["number"]: e["category"] for e in entries}
    runs = 3000
    first = Counter()
    for seed in range(runs):
        [pick] = choose(entries, seed, 1, SHARES)[1]
        first[categories[pick["number"]]] += 1
    for category, share in [
        ("maintainer", 6 / 12),
        ("webgpu_bug", 2 / 12),
        ("native_bug", 2 / 12),
        ("webgpu_enhancement", 1 / 12),
        ("native_enhancement", 1 / 12),
    ]:
        assert first[category] / runs == pytest.approx(share, abs=0.04)
    # An empty category gives its picks to the others, and each PR is picked once.
    picks = choose(entries, 1, 200, SHARES)[1]
    assert sorted(p["number"] for p in picks) == list(range(104))
    # With the settings of an older dispatch, the maintainer goes first.
    old = {k: v for k, v in SHARES.items() if k != "share_maintainer"}
    assert all(choose(entries, n, 1, old)[1][0]["number"] == 103 for n in range(50))


def test_picks_of_a_category_follow_the_weights():
    entries = [pool_entry(n, "webgpu_bug", w) for n, w in [(1, 1), (2, 2), (3, 5)]]
    runs = 4000
    first = Counter(choose(entries, seed, 1, SHARES)[1][0]["number"] for seed in range(runs))
    for number, share in [(1, 1 / 8), (2, 2 / 8), (3, 5 / 8)]:
        assert first[number] / runs == pytest.approx(share, abs=0.03)
    # Without replacement: after 3, 1 and 2 share the second place as 1 to 2.
    second = Counter()
    for seed in range(runs):
        picks = choose(entries, seed, 2, SHARES)[1]
        if picks[0]["number"] == 3:
            second[picks[1]["number"]] += 1
    assert second[1] / second.total() == pytest.approx(1 / 3, abs=0.04)


def test_fill_takes_free_slots_without_replacement(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, range(1, 6))
    first = row(db, assigner.dispatch(db, cfg, "Alice", "fill", "alice", now, seed=1))
    assert (first["reviewer"], first["kind"], first["wanted"], first["local_date"]) == (
        "alice",
        "fill",
        3,
        None,
    )
    picked = {p["number"] for p in json.loads(first["picks"])}
    assert len(picked) == 3
    assert len(json.loads(first["pool"])) == 5
    assert db.execute("SELECT typeof(pool) FROM dispatch").fetchone()[0] == "blob"
    queue = assigner.queue(db, "alice")
    assert [(a["number"], a["source"], a["state"]) for a in queue] == [
        (p["number"], "dispatch", "active") for p in json.loads(first["picks"])
    ]
    # The queue is full, so a fill dispatch wants none; the picked PRs left the pool.
    assert row(db, assigner.dispatch(db, cfg, "alice", "fill", "alice", now))["wanted"] == 0
    other = row(db, assigner.dispatch(db, cfg, "Bob", "fill", "Bob", now))
    assert {e["number"] for e in json.loads(other["pool"])} == {1, 2, 3, 4, 5} - picked
    assert len(json.loads(other["picks"])) == 2


def test_one_more_also_over_the_limit(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, range(1, 4))
    assigner.set_reviewer(db, cfg, "alice", queue_limit=0, timezone="UTC", paused=True, actor="a")
    one = row(db, assigner.dispatch(db, cfg, "alice", "one_more", "alice", now))
    assert (one["wanted"], len(json.loads(one["picks"]))) == (1, 1)
    assert assigner.reviewers(db, cfg)[0]["free"] == -1
    assert row(db, assigner.dispatch(db, cfg, "alice", "fill", "alice", now))["wanted"] == 0


def test_scheduled_wants_the_free_slots(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, range(1, 3))
    d = row(db, assigner.dispatch(db, cfg, "Bob", "scheduled", "daemon", now))
    assert (d["wanted"], d["local_date"], len(json.loads(d["picks"]))) == (3, "2026-12-17", 2)


def test_never_the_authors_own_pr(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, [1, 2], author="ALICE", author_class="maintainer")
    prs(add_pr, add_run, [3])
    for seed in range(20):
        d = row(db, assigner.dispatch(db, cfg, "alice", "one_more", "alice", now, seed=seed))
        assert [e["number"] for e in json.loads(d["pool"])] in ([3], [])
        db.execute("DELETE FROM assignment")
    assert assigner.queue(db, "alice") == []


APPROVED = {"by": "Dan", "at": "2026-12-13T00:00:00Z", "state": "APPROVED", "head": "h"}


def test_an_approval_with_no_write_access_goes_first(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, range(1, 5), author_class="maintainer")
    prs(add_pr, add_run, [5], reviews=[APPROVED])
    prs(add_pr, add_run, [6], reviews=[APPROVED | {"at": "2026-12-12T00:00:00Z"}])
    # dan has PR 5 from the tool, and approved PR 6 on GitHub only.
    assigner.set_reviewer(db, cfg, "dan", queue_limit=4, actor="a")
    dans = insert_assignment(db, {"repo": "o/r", "number": 5}, "dan", "dispatch", APPROVED["at"])
    db.execute("UPDATE assignment SET state = 'reviewed' WHERE id = ?", (dans,))
    # Another reviewer with no write access gets neither.
    cfg.reviewers.append(Reviewer("eve", 4, write=False))
    assigner.init(db, cfg)
    for login in ("dan", "eve"):
        d = row(db, assigner.dispatch(db, cfg, login, "one_more", login, now))
        assert not {5, 6} & {e["number"] for e in json.loads(d["pool"])}
        reasons = {x["number"]: x["reason"] for x in json.loads(d["excluded"])}
        assert reasons[5] == reasons[6] == "approved with no write access"
    d = row(db, assigner.dispatch(db, cfg, "alice", "fill", "alice", now))
    picks = json.loads(d["picks"])
    assert [p["number"] for p in picks[:2]] == [6, 5] and len(picks) == 3
    assert assigner.replay(d) == picks
    assert db.execute("SELECT state FROM assignment WHERE id = ?", (dans,)).fetchone()[0] == (
        "reviewed"
    )
    reasons = [r[0] for r in db.execute("SELECT reason FROM audit WHERE kind = 'assignment'")]
    assert reasons[-3].endswith("; approved with no write access at 2026-12-12T00:00:00Z")


def test_replay_of_a_dispatch_with_a_co_reviewer_key(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, range(1, 9))
    d = dict(row(db, assigner.dispatch(db, cfg, "alice", "fill", "alice", now)))
    picks = [p | {"co_reviewer": None} for p in json.loads(d["picks"])]
    db.execute("UPDATE dispatch SET picks = ?, write_free = '{\"alice\": 3}'", (json.dumps(picks),))
    page = views.dispatch_page(db, d["id"])
    assert page["replays"] and page["picks"] == picks
    db.execute("UPDATE dispatch SET picks = ?", (json.dumps(picks[:2]),))
    assert not views.dispatch_page(db, d["id"])["replays"]


def test_replay_gives_the_same_picks(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, range(1, 9))
    no_write = row(db, assigner.dispatch(db, cfg, "dan", "fill", "dan", now, seed=1))
    write = row(db, assigner.dispatch(db, cfg, "Bob", "fill", "Bob", now))
    for d in (no_write, write):
        assert len(json.loads(d["picks"])) == 3
        assert d["seed"] >= 0
        assert assigner.replay(d) == json.loads(d["picks"])
        for e in json.loads(d["pool"]):
            assert set(e) == {
                "repo",
                "number",
                "author",
                "run_id",
                "category",
                "weight",
                "factors",
                "inputs",
                "key",
            }


def test_replay_uses_the_seed(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, range(1, 9))
    d = dict(row(db, assigner.dispatch(db, cfg, "alice", "fill", "alice", now, seed=1)))
    stored = json.loads(d["picks"])
    assert assigner.replay(d) == stored
    assert assigner.replay(d | {"seed": 2}) != stored
    # A dispatch from before the categories took the highest keys.
    pool = json.loads(d["pool"])
    old = [{k: v for k, v in e.items() if k != "category"} for e in pool]
    best = sorted(old, key=lambda e: -e["key"])[:3]
    replayed = assigner.replay(d | {"pool": json.dumps(old), "settings": "{}"})
    assert [p["number"] for p in replayed] == [e["number"] for e in best]


def test_replay_uses_the_stored_shares(db, cfg, add_pr, add_run, now):
    for n in range(1, 21):
        add_pr(n)
        add_run(n, type="bug" if n % 2 else "enhancement", webgpu=n % 4 < 2)
    shares = {"share_webgpu_bug": 50, "share_native_bug": 9, "share_native_enhancement": 3}
    assigner.set_settings(db, shares, "a")
    d = dict(row(db, assigner.dispatch(db, cfg, "alice", "fill", "alice", now, seed=1)))
    assigner.set_settings(db, dict.fromkeys(SHARES, 1), "a")
    assert len({e["category"] for e in json.loads(d["pool"])}) == 4
    equal = json.dumps(json.loads(d["settings"]) | dict.fromkeys(SHARES, 1))
    seeds = [d | {"seed": n} for n in range(20)]
    assert any(assigner.replay(x) != assigner.replay(x | {"settings": equal}) for x in seeds)
    assert assigner.replay(d) == json.loads(d["picks"])
    # The settings of a dispatch from before the GitHub writes.
    old = {k: v for k, v in json.loads(d["settings"]).items() if not k.startswith("write_")}
    assert assigner.replay(d | {"settings": json.dumps(old)}) == json.loads(d["picks"])


def test_dispatch_stores_the_excluded_prs(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, [1])
    prs(add_pr, add_run, [2], author="Alice", author_class="maintainer")
    add_pr(3)
    add_pr(4, draft=1)
    d = row(db, assigner.dispatch(db, cfg, "alice", "one_more", "alice", now, seed=1))
    assert [e["number"] for e in json.loads(d["pool"])] == [1]
    assert json.loads(d["excluded"]) == [
        {"repo": "o/r", "number": 2, "reason": "own PR"},
        {"repo": "o/r", "number": 3, "reason": "no ok run"},
    ]
    other = row(db, assigner.dispatch(db, cfg, "Bob", "one_more", "Bob", now, seed=1))
    assert json.loads(other["excluded"]) == [
        {"repo": "o/r", "number": 1, "reason": "active assignment of alice"},
        {"repo": "o/r", "number": 3, "reason": "no ok run"},
    ]


def test_dispatch_refuses_and_rolls_back(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, [1])
    with pytest.raises(ValueError):
        assigner.dispatch(db, cfg, "zed", "fill", "zed", now)
    with pytest.raises(ValueError):
        assigner.dispatch(db, cfg, "alice", "more", "alice", now)
    assigner.dispatch(db, cfg, "alice", "scheduled", "daemon", now)
    assert db.execute("SELECT count(*) FROM dispatch").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM assignment").fetchone()[0] == 1
    assert not db.in_transaction


def test_a_dispatch_that_fails_leaves_nothing(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, [1])
    db.execute("CREATE TEMP TRIGGER t BEFORE INSERT ON audit BEGIN SELECT RAISE(ABORT, 'no'); END")
    with pytest.raises(sqlite3.IntegrityError):
        assigner.dispatch(db, cfg, "alice", "fill", "alice", now, seed=3)
    for table in ("dispatch", "assignment"):
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_scheduled_dispatch_checks_in_its_transaction(db, cfg, now):
    # `now` is 12:00 UTC: 12:00 for alice and 07:00 for dan.
    assert assigner.dispatch(db, cfg, "alice", "scheduled", "daemon", now) is not None
    assert assigner.dispatch(db, cfg, "alice", "scheduled", "daemon", now) is None
    # A new time zone gives the same local date: no second dispatch and no UNIQUE error.
    assigner.set_reviewer(db, cfg, "alice", timezone="Europe/Paris", actor="a")
    assert assigner.dispatch(db, cfg, "alice", "scheduled", "daemon", now) is None
    assigner.set_reviewer(db, cfg, "dan", paused=True, actor="a")
    assert assigner.dispatch(db, cfg, "dan", "scheduled", "daemon", now) is None
    # A pause that ended before each day of this test.
    db.execute("UPDATE reviewer SET paused = 0, resumed_at = '2026-12-01T00:00:00Z'")
    # The dispatch of the 16th is late, and that of the 17th is not due before the hour.
    assigner.set_settings(db, {"dispatch_hour": 8}, "a")
    late = assigner.dispatch(db, cfg, "dan", "scheduled", "daemon", now)
    assert row(db, late)["local_date"] == "2026-12-16"
    assert assigner.dispatch(db, cfg, "dan", "scheduled", "daemon", now) is None
    assigner.set_settings(db, {"dispatch_hour": 7}, "a")
    today = assigner.dispatch(db, cfg, "dan", "scheduled", "daemon", now)
    assert row(db, today)["local_date"] == "2026-12-17"
    assert db.execute("SELECT count(*) FROM dispatch").fetchone()[0] == 3
    assert not db.in_transaction


@pytest.mark.parametrize(
    "schedule, days",
    [
        ("daily", [14, 15, 16, 17, 18, 19, 20, 21]),
        ("weekdays", [14, 15, 16, 17, 18, 21]),
        ("twice a week", [14, 17, 21]),
        ("weekly", [14, 21]),
        ("never", []),
    ],
)
def test_scheduled_dispatch_on_the_days_of_the_schedule(db, cfg, schedule, days):
    # Each hour from Monday 2026-12-14 at 03:00, the dispatch hour, to the next Monday.
    assigner.set_reviewer(db, cfg, "alice", schedule=schedule, actor="a")
    start = datetime(2026, 12, 14, 3, tzinfo=UTC)
    hours = [start + timedelta(hours=n) for n in range(7 * 24 + 1)]
    ran = [at for at in hours if assigner.dispatch(db, cfg, "alice", "scheduled", "daemon", at)]
    assert ran == [datetime(2026, 12, day, 3, tzinfo=UTC) for day in days]


def test_a_missed_scheduled_dispatch_runs_once_and_late(db, cfg):
    def run(day, hour):
        at = datetime(2026, 12, day, hour, tzinfo=UTC)
        i = assigner.dispatch(db, cfg, "alice", "scheduled", "daemon", at)
        return i and row(db, i)["local_date"]

    assigner.set_reviewer(db, cfg, "alice", schedule="weekly", actor="a")
    assert run(7, 3) == "2026-12-07"
    # Monday the 14th is missed. The next Monday keeps its dispatch.
    assert run(16, 1) == "2026-12-14"
    assert (run(16, 5), run(21, 2), run(21, 3)) == (None, None, "2026-12-21")
    # Several missed days give one dispatch.
    assigner.set_reviewer(db, cfg, "alice", schedule="daily", actor="a")
    assert (run(25, 9), run(25, 10)) == ("2026-12-25", None)


@pytest.mark.parametrize(
    "off, on",
    [({"paused": True}, {"paused": False}), ({"schedule": "never"}, {"schedule": "weekly"})],
)
def test_no_late_dispatch_for_a_day_of_a_pause(db, cfg, monkeypatch, off, on):
    def ran(day, hour):
        at = datetime(2026, 12, day, hour, tzinfo=UTC)
        return assigner.dispatch(db, cfg, "alice", "scheduled", "daemon", at) is not None

    def change(day, hour, **fields):
        monkeypatch.setattr(store, "now", lambda: datetime(2026, 12, day, hour, tzinfo=UTC))
        assigner.set_reviewer(db, cfg, "alice", actor="a", **fields)

    change(8, 0, schedule="weekly")
    assert ran(8, 0)
    # The pause ends on a Wednesday, after the Monday of its schedule.
    change(9, 0, **off)
    assert not ran(14, 3)
    change(16, 0, **on)
    # Another change does not move the end of the pause.
    change(21, 4, queue_limit=5)
    assert (ran(16, 1), ran(21, 2), ran(21, 5)) == (False, False, True)
    # A pause that ends before the hour of the day does not stop its dispatch.
    change(22, 0, **off)
    change(28, 2, **on)
    assert ran(28, 3)


def test_scheduled_dispatches_once_per_local_date(db, cfg):
    before = datetime(2026, 12, 16, 3, tzinfo=UTC)
    assert len(assigner.scheduled_dispatches(db, cfg, before)) == 3
    at = datetime(2026, 12, 17, 2, tzinfo=UTC)
    # alice (UTC) is at 02:00, Bob (Tokyo) at 11:00, dan (New York) at 21:00 of 2026-12-16.
    ids = assigner.scheduled_dispatches(db, cfg, at)
    assert {(row(db, i)["reviewer"], row(db, i)["local_date"]) for i in ids} == {
        ("dan", "2026-12-16"),
        ("Bob", "2026-12-17"),
    }
    assert assigner.scheduled_dispatches(db, cfg, at) == []
    later = datetime(2026, 12, 17, 3, tzinfo=UTC)
    ids = assigner.scheduled_dispatches(db, cfg, later)
    assert [(row(db, i)["reviewer"], row(db, i)["actor"]) for i in ids] == [("alice", "daemon")]
    assigner.set_reviewer(
        db, cfg, "dan", queue_limit=3, timezone="America/New_York", paused=True, actor="a"
    )
    ids = assigner.scheduled_dispatches(db, cfg, datetime(2026, 12, 18, 12, tzinfo=UTC))
    assert sorted(row(db, i)["reviewer"] for i in ids) == ["Bob", "alice"]


def test_scheduled_dispatches_on_a_dst_day(db, cfg):
    # On 2026-03-08 New York skips 02:00 to 03:00 local time, at 07:00 UTC.
    assigner.set_settings(db, {"dispatch_hour": 2}, "alice")

    def dans(at):
        ids = assigner.scheduled_dispatches(db, cfg, at)
        return [row(db, i)["local_date"] for i in ids if row(db, i)["reviewer"] == "dan"]

    assert dans(datetime(2026, 3, 7, 23, tzinfo=UTC)) == ["2026-03-07"]
    assert dans(datetime(2026, 3, 8, 6, 59, tzinfo=UTC)) == []
    assert dans(datetime(2026, 3, 8, 7, tzinfo=UTC)) == ["2026-03-08"]
    assert dans(datetime(2026, 3, 8, 23, tzinfo=UTC)) == []
