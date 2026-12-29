import json
from datetime import timedelta

import pytest

from triage import assigner
from triage.assigner.tables import insert_assignment


def prs(add_pr, add_run, numbers, **over):
    for n in numbers:
        add_pr(n, **over)
        add_run(n)


def rows(db):
    return [
        (a["number"], a["reviewer"], a["source"], a["state"], a["end_reason"])
        for a in db.execute("SELECT * FROM assignment ORDER BY id")
    ]


def audits(db):
    return [
        (int(a["subject"]), a["actor"], a["reason"])
        for a in db.execute("SELECT * FROM audit WHERE kind = 'assignment' ORDER BY id")
    ]


def pool_of(db, cfg, now, login):
    d = assigner.dispatch(db, cfg, login, "fill", login, now, seed=1)
    row = db.execute("SELECT pool FROM dispatch WHERE id = ?", (d,)).fetchone()
    return [e["number"] for e in json.loads(row["pool"])]


def test_give_back_blocks_until_unblock(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, [1])
    a = assigner.assign(db, cfg, "o/r", 1, "alice", "Bob", now)
    assigner.give_back(db, cfg, a, "alice", now)
    assert rows(db) == [(1, "alice", "manual", "ended", "given_back")]
    assert audits(db)[-1] == (a, "alice", "given back by alice")
    # Back in the pool, but not for alice.
    assert [e["number"] for e in assigner.pool(db, cfg, now)] == [1]
    assert pool_of(db, cfg, now, "alice") == []
    d = db.execute("SELECT excluded FROM dispatch").fetchone()
    assert json.loads(d["excluded"]) == [{"repo": "o/r", "number": 1, "reason": "blocked"}]
    assigner.unblock(db, "o/r", 1, "ALICE", "Bob", now)
    assert rows(db)[0][4] == "returned"
    assert audits(db)[-1] == (a, "Bob", "block cleared by Bob")
    assert pool_of(db, cfg, now, "alice") == [1]
    with pytest.raises(ValueError, match="alice is not blocked from o/r#1"):
        assigner.unblock(db, "o/r", 1, "alice", "Bob", now)


def test_clear_ends_all_but_human(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, [1, 2, 3])
    assigner.assign(db, cfg, "o/r", 2, "alice", "alice", now)
    with db:
        human = insert_assignment(db, {"repo": "o/r", "number": 3}, "Bob", "human", "t")
    assigner.dispatch(db, cfg, "dan", "one_more", "dan", now, seed=1)
    assert assigner.clear(db, cfg, "alice", now) == 2
    assert rows(db) == [
        (2, "alice", "manual", "ended", "returned"),
        (3, "Bob", "human", "active", None),
        (1, "dan", "dispatch", "ended", "returned"),
    ]
    assert {a[2] for a in audits(db)[-2:]} == {"cleared by alice"}
    assert human not in {a[0] for a in audits(db)}
    # No reviewer is blocked from the cleared PRs.
    assert pool_of(db, cfg, now, "alice") == [1, 2]


def test_giving_a_pr_to_a_blocked_reviewer_clears_the_block(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, [1])
    a = assigner.assign(db, cfg, "o/r", 1, "alice", "Bob", now)
    assigner.give_back(db, cfg, a, "alice", now)
    b = assigner.assign(db, cfg, "o/r", 1, "alice", "Bob", now)
    assert rows(db)[0][4] == "returned"
    assert audits(db)[-2] == (a, "Bob", "block cleared: assigned by Bob")
    b = assigner.move(db, cfg, b, "Bob", "Bob", now)
    assigner.give_back(db, cfg, b, "Bob", now)
    c = assigner.assign(db, cfg, "o/r", 1, "alice", "alice", now)
    assigner.move(db, cfg, c, "Bob", "alice", now)
    assert audits(db)[-3] == (b, "alice", "block cleared: given to Bob by alice")
    assert [r[4] for r in rows(db)] == ["returned", "returned", "returned", "returned", None]


def test_refusals(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, [1, 2])
    add_pr(3, state="closed")
    add_pr(4, draft=1)
    add_pr(5, author="Bob")
    a = assigner.assign(db, cfg, "o/r", 1, "alice", "alice", now)
    cases = [
        (lambda: assigner.give_back(db, cfg, 99, "alice", now), "no assignment 99"),
        (lambda: assigner.assign(db, cfg, "o/r", 2, "eve", "alice", now), "eve is not a reviewer"),
        (lambda: assigner.assign(db, cfg, "o/r", 3, "alice", "a", now), "the PR is closed"),
        (lambda: assigner.assign(db, cfg, "o/r", 4, "alice", "a", now), "the PR is a draft"),
        (lambda: assigner.assign(db, cfg, "o/r", 5, "bob", "a", now), "Bob wrote the PR"),
        (lambda: assigner.assign(db, cfg, "x/y", 1, "alice", "a", now), "no PR x/y#1"),
        (lambda: assigner.assign(db, cfg, "o/r", 1, "Bob", "a", now), "active assignment of"),
        (lambda: assigner.move(db, cfg, a, "ALICE", "a", now), "alice already has an"),
        (lambda: assigner.move(db, cfg, a, "eve", "a", now), "eve is not a reviewer"),
    ]
    for call, message in cases:
        with pytest.raises(ValueError, match=message):
            call()
    assigner.give_back(db, cfg, a, "alice", now)
    with pytest.raises(ValueError, match=f"assignment {a} is ended"):
        assigner.give_back(db, cfg, a, "alice", now)
    assert len(audits(db)) == 2


def test_human_assignments_change_only_on_github(db, cfg, add_pr, now):
    add_pr(1)
    db.execute(
        "INSERT INTO assignment (repo, number, reviewer, source, state, created_at, active_since)"
        " VALUES ('o/r', 1, 'alice', 'human', 'active', 'x', 'x')"
    )
    for call in (
        lambda: assigner.give_back(db, cfg, 1, "alice", now),
        lambda: assigner.move(db, cfg, 1, "Bob", "alice", now),
    ):
        with pytest.raises(ValueError, match="GitHub assignee"):
            call()


def test_a_move_ends_the_row_and_makes_another(db, cfg, add_pr, add_run, now):
    prs(add_pr, add_run, [1])
    assigner.dispatch(db, cfg, "alice", "one_more", "alice", now)
    assigner.move(db, cfg, 1, "bob", "alice", now)
    assert rows(db) == [
        (1, "alice", "dispatch", "ended", "returned"),
        (1, "Bob", "dispatch", "active", None),
    ]
    old, new = db.execute("SELECT * FROM assignment ORDER BY id").fetchall()
    assert new["active_since"] == "2026-12-17T12:00:00Z"
    assert (new["dispatch_id"], new["weight"]) == (old["dispatch_id"], old["weight"])
    reason = "moved by alice from alice to Bob"
    assert audits(db)[-2:] == [(1, "alice", reason), (2, "alice", reason)]


def test_a_reviewed_assignment_can_change(db, cfg, add_pr, add_run, now):
    """After a review, the PR can go to another reviewer or back to the pool."""
    at = "2026-12-17T13:00:00Z"
    for n in (1, 2):
        add_pr(n, reviews=[{"by": "alice", "at": at, "state": "COMMENTED", "head": "h"}])
        add_run(n)
        assigner.assign(db, cfg, "o/r", n, "alice", "a", now)
    later = now + timedelta(hours=2)
    assigner.sync(db, cfg, later)
    assert [r[3] for r in rows(db)] == ["reviewed", "reviewed"]
    assigner.move(db, cfg, 1, "Bob", "a", later)
    assigner.give_back(db, cfg, 2, "a", later)
    # The review of alice is before the move, so it does not count for Bob.
    assigner.sync(db, cfg, later)
    assert rows(db) == [
        (1, "alice", "manual", "ended", "returned"),
        (2, "alice", "manual", "ended", "given_back"),
        (1, "Bob", "manual", "active", None),
    ]
    assert [e["number"] for e in assigner.pool(db, cfg, later)] == [2]


def test_sync_keeps_manual_changes(db, cfg, add_pr, add_run, now):
    request = {"by": "carol", "reviewer": "alice", "at": "2026-12-17T13:00:00Z"}
    prs(add_pr, add_run, [1, 2, 3], requests=[request])
    gone = assigner.assign(db, cfg, "o/r", 1, "alice", "alice", now)
    assigner.give_back(db, cfg, gone, "alice", now)
    assigner.assign(db, cfg, "o/r", 2, "Bob", "alice", now)
    assigner.sync(db, cfg, now)
    # A review request does not bring back a PR that the reviewer gave back.
    assert [r[3] for r in rows(db)] == ["ended", "active"]
    # A GitHub assignee over the limit ends no manual assignment.
    assigner.set_reviewer(db, cfg, "Bob", queue_limit=0, inherit_assignments=True, actor="a")
    add_pr(3, assignees=[{"login": "Bob", "by": "c", "at": "2026-12-17T00:00:00Z", "human": True}])
    assigner.sync(db, cfg, now)
    assert [r[2:4] for r in rows(db)] == [
        ("manual", "ended"),
        ("manual", "active"),
        ("human", "active"),
    ]
