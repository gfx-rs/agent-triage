"""A review by a write reviewer who has no assignment of the PR: sync rule 4, "Keep" and "Leave"."""

import json
from datetime import timedelta

import pytest

from triage import assigner, store
from triage.config import Reviewer

SINCE = "2026-12-12T00:00:00Z"
REVIEWED = "2026-12-13T00:00:00Z"


@pytest.fixture
def cfg(cfg):
    """Also the write reviewer `eve`."""
    cfg.reviewers.append(Reviewer("eve", 4))
    return cfg


def review(by, at=REVIEWED, state="APPROVED"):
    return {"by": by, "at": at, "state": state, "head": "h"}


def assign(db, reviewer="alice", source="dispatch", state="active", number=1) -> int:
    return db.execute(
        "INSERT INTO assignment (repo, number, reviewer, source, state, created_at, active_since)"
        " VALUES ('o/r', ?, ?, ?, ?, ?, ?)",
        (number, reviewer, source, state, SINCE, SINCE),
    ).lastrowid


def rows(db) -> list[tuple]:
    query = "SELECT reviewer, state, other_reviewer FROM assignment ORDER BY id"
    return [tuple(r) for r in db.execute(query)]


def open_rows(db) -> list[tuple]:
    return [r for r in rows(db) if r[1] != "ended"]


def since(db) -> list[str]:
    return [r[0] for r in db.execute("SELECT active_since FROM assignment ORDER BY id")]


def reasons(db) -> list[str]:
    return [r[0] for r in db.execute("SELECT reason FROM audit WHERE kind = 'assignment'")]


def active(db, cfg, login="alice") -> int:
    return assigner.reviewer(db, cfg, login)["active"]


@pytest.mark.parametrize("state", ["APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED"])
def test_a_review_of_someone_else_puts_the_pr_on_both_queues(db, cfg, add_pr, add_run, now, state):
    add_pr(1, reviews=[review("BOB", state=state)])
    add_run(1)
    assign(db)
    assert active(db, cfg) == 1
    assigner.sync(db, cfg, now)
    assert rows(db) == [("alice", "active", "Bob"), ("Bob", "reviewed", None)]
    assert active(db, cfg) == 0 and active(db, cfg, "Bob") == 0
    assert since(db) == [SINCE, SINCE]
    assert assigner.pool(db, cfg, now) == []
    want = [
        f"rule 4: review of Bob at {REVIEWED}, who had no assignment of the PR",
        f"rule 4: review of Bob at {REVIEWED}, who also has the PR now",
        f"rule 2: review of Bob at {REVIEWED}",
    ]
    assert reasons(db) == want
    old, new = db.execute("SELECT old, new FROM audit WHERE reason = ?", (want[1],)).fetchone()
    assert json.loads(old) == {"other_reviewer": None}
    assert json.loads(new) == {"other_reviewer": "Bob"}
    assigner.sync(db, cfg, now)
    assert reasons(db) == want


@pytest.mark.parametrize(
    ("reviews", "over", "source"),
    [
        ([review("Bob", at=SINCE)], {}, "dispatch"),
        ([review("dan")], {}, "dispatch"),
        ([review("mallory")], {}, "dispatch"),
        ([review("Bob")], {"author": "BOB"}, "dispatch"),
        ([review("Bob")], {}, "human"),
    ],
    ids=["before active_since", "no write access", "no reviewer", "the author", "human"],
)
def test_reviews_that_do_not_count(db, cfg, add_pr, now, reviews, over, source):
    assignee = {"login": "alice", "by": "carol", "at": SINCE, "human": True}
    add_pr(1, reviews=reviews, assignees=[assignee] if source == "human" else [], **over)
    assigner.set_reviewer(db, cfg, "alice", inherit_assignments=True, actor="a")
    assign(db, source=source)
    assigner.sync(db, cfg, now)
    assert rows(db) == [("alice", "active", None)] and active(db, cfg) == 1


def test_a_reviewer_with_an_assignment_is_not_someone_else(db, cfg, add_pr, now):
    add_pr(1, reviews=[review("Bob")])
    assign(db)
    bob = assign(db, "Bob", "manual")
    assigner.sync(db, cfg, now)
    want = ("alice", "active", None)
    assert rows(db) == [want, ("Bob", "reviewed", None)]
    # Bob returns the PR: the review does not give it back.
    assigner.give_back(db, cfg, bob, "Bob", now)
    assigner.sync(db, cfg, now)
    assert rows(db) == [want, ("Bob", "ended", None)] and since(db)[0] == SINCE


def test_each_reviewer_gets_the_pr_and_the_newest_shows(db, cfg, add_pr, now):
    late = "2026-12-14T00:00:00Z"
    add_pr(1, reviews=[review("Bob"), review("eve", late, "COMMENTED")])
    assign(db)
    # Its request is not before the reviews.
    asked = assign(db, "dan", "manual")
    db.execute("UPDATE assignment SET active_since = ? WHERE id = ?", (late, asked))
    assigner.sync(db, cfg, now)
    assert rows(db) == [
        ("alice", "active", "eve"),
        ("dan", "active", None),
        ("Bob", "reviewed", None),
        ("eve", "reviewed", None),
    ]


def test_all_active_assignments_share(db, cfg, add_pr, now):
    add_pr(1, reviews=[review("Bob")])
    assign(db)
    assign(db, "eve", "manual")
    assigner.sync(db, cfg, now)
    assert rows(db) == [
        ("alice", "active", "Bob"),
        ("eve", "active", "Bob"),
        ("Bob", "reviewed", None),
    ]


def test_the_other_reviewer_gets_a_later_request(db, cfg, add_pr, now):
    ask = {"by": "carol", "reviewer": "Bob", "at": "2026-12-14T00:00:00Z"}
    add_pr(1, reviews=[review("Bob")], requests=[ask])
    assign(db)
    assigner.sync(db, cfg, now)
    assert rows(db) == [("alice", "active", "Bob"), ("Bob", "active", None)]
    assert active(db, cfg) == 0 and active(db, cfg, "Bob") == 1


@pytest.mark.parametrize("at", ["2026-12-12T12:00:00Z", "2026-12-14T00:00:00Z"])
def test_the_review_of_the_reviewer_wins(db, cfg, add_pr, now, at):
    add_pr(1, reviews=[review("Bob")])
    assign(db)
    assigner.sync(db, cfg, now)
    add_pr(1, reviews=sorted([review("Bob"), review("alice", at)], key=lambda x: x["at"]))
    assigner.sync(db, cfg, now)
    assert rows(db) == [("alice", "reviewed", None), ("Bob", "reviewed", None)]


def test_it_does_not_expire(db, cfg, add_pr, now):
    assigner.set_settings(db, {"expire_days": 2}, "a")
    add_pr(1, reviews=[review("Bob")])
    add_pr(2)
    assign(db)
    assign(db, number=2)
    assigner.sync(db, cfg, now)
    assert open_rows(db) == [("alice", "active", "Bob"), ("Bob", "reviewed", None)]


@pytest.mark.parametrize("how", ["merged", "return", "leave", "clear", "move"])
def test_the_end_and_a_move_clear_it(db, cfg, add_pr, add_run, now, how):
    add_pr(1, reviews=[review("Bob")])
    add_run(1)
    a = assign(db)
    assigner.sync(db, cfg, now)
    if how == "merged":
        add_pr(1, state="merged", reviews=[review("Bob")])
        assigner.sync(db, cfg, now)
    elif how == "return":
        assigner.give_back(db, cfg, a, "alice", now)
    elif how == "leave":
        assigner.leave(db, cfg, a, "alice", now)
        assert reasons(db)[-1] == "left to Bob by alice"
    elif how == "clear":
        assigner.clear(db, cfg, "alice", now)
    else:
        assigner.move(db, cfg, a, "eve", "alice", now)
    bob = "ended" if how in ("merged", "clear") else "reviewed"
    want = [("alice", "ended", None), ("Bob", bob, None)]
    want += [("eve", "active", None)] if how == "move" else []
    assert rows(db) == want
    assigner.sync(db, cfg, now)
    assert rows(db) == want


@pytest.mark.parametrize("how", ["return", "leave", "move", "removed"])
def test_the_reviewer_has_the_pr_alone_when_the_other_goes(db, cfg, add_pr, now, how):
    """It uses a slot again, and its days start again."""
    assigner.set_settings(db, {"expire_days": 2}, "a")
    seen = store.ts(now)
    add_pr(1, reviews=[review("Bob")], seen_at=seen)
    assign(db)
    assigner.sync(db, cfg, now)
    [bob] = db.execute("SELECT id FROM assignment WHERE reviewer = 'Bob'").fetchone()
    if how == "return":
        assigner.give_back(db, cfg, bob, "Bob", now)
    elif how == "leave":
        assigner.leave(db, cfg, bob, "Bob", now)
        assert "left to alice by Bob" in reasons(db)
    elif how == "move":
        assigner.move(db, cfg, bob, "eve", "Bob", now)
    else:
        cfg.reviewers = [r for r in cfg.reviewers if r.login != "Bob"]
        assigner.sync(db, cfg, now)
    want = [("alice", "active", None), *([("eve", "active", None)] if how == "move" else [])]
    for _ in range(2):
        assert open_rows(db) == want and since(db)[0] == seen
        assert active(db, cfg) == 1
        assigner.sync(db, cfg, now)


def test_leave_is_for_a_pr_that_another_reviewer_has(db, cfg, add_pr, now):
    add_pr(1)
    a, bob = assign(db), assign(db, "Bob", "manual")
    assigner.leave(db, cfg, bob, "Bob", now)
    with pytest.raises(ValueError, match=f"nobody else has the PR of assignment {a}"):
        assigner.leave(db, cfg, a, "alice", now)
    assert rows(db) == [("alice", "active", None), ("Bob", "ended", None)]


@pytest.mark.parametrize("how", ["give_back", "leave", "move"])
def test_a_review_before_the_end_does_not_bring_the_pr_back(db, cfg, add_pr, now, how):
    """Bob reviews again and leaves, before the facts have the second review."""
    add_pr(1, reviews=[review("Bob")])
    assign(db)
    assigner.sync(db, cfg, now)
    [bob] = db.execute("SELECT id FROM assignment WHERE reviewer = 'Bob'").fetchone()
    second = review("Bob", store.ts(now + timedelta(minutes=1)))
    to = ["eve"] if how == "move" else []
    getattr(assigner, how)(db, cfg, bob, *to, "Bob", now + timedelta(minutes=2))
    add_pr(1, reviews=[review("Bob"), second])
    assigner.sync(db, cfg, now + timedelta(minutes=3))
    assert open_rows(db) == [("alice", "active", None), *((x, "active", None) for x in to)]
    # A review after the end does, and ends the block of a return.
    add_pr(1, reviews=[second, review("Bob", store.ts(now + timedelta(minutes=4)))])
    assigner.sync(db, cfg, now + timedelta(minutes=5))
    others = [(x, "active", "Bob") for x in ("alice", *to)]
    assert open_rows(db) == [*others, ("Bob", "reviewed", None)]
    ended = "SELECT end_reason FROM assignment WHERE state = 'ended'"
    assert db.execute(ended).fetchone()[0] == "returned"


@pytest.mark.parametrize("how", ["keep", "leave"])
def test_a_known_review_of_the_reviewer_still_counts(db, cfg, add_pr, now, how):
    """The facts have the review of alice, but no sync saw it."""
    add_pr(1, reviews=[review("Bob")])
    a = assign(db)
    assigner.sync(db, cfg, now)
    add_pr(1, reviews=[review("Bob"), review("alice", store.ts(now))], seen_at=store.ts(now))
    if how == "keep":
        assigner.keep(db, a, "alice", now)
    else:
        assigner.leave(db, cfg, a + 1, "Bob", now)
    assigner.sync(db, cfg, now)
    assert rows(db)[0] == ("alice", "reviewed", None)


def test_the_next_reviewer_takes_the_place_of_one_that_leaves(db, cfg, add_pr, now):
    reviews = [review("Bob"), review("eve", "2026-12-14T00:00:00Z")]
    add_pr(1, reviews=reviews)
    assign(db)
    assigner.sync(db, cfg, now)
    assert rows(db)[0] == ("alice", "active", "eve")
    ids = {r["reviewer"]: r["id"] for r in db.execute("SELECT * FROM assignment")}
    assert [assigner.shared_with(db, cfg, r) for r in db.execute("SELECT * FROM assignment")] == [
        "eve",
        "alice",
        "alice",
    ]
    assigner.leave(db, cfg, ids["eve"], "eve", now)
    for _ in range(2):
        assert open_rows(db) == [("alice", "active", "Bob"), ("Bob", "reviewed", None)]
        assigner.sync(db, cfg, now)


def test_a_reviewer_with_no_write_access_does_not_take_the_place(db, cfg, add_pr, now):
    """Nobody can leave the PR to dan, and his review does not free the slot of alice."""
    add_pr(1, reviews=[review("dan"), review("Bob", "2026-12-14T00:00:00Z")])
    a = assign(db)
    assign(db, "dan", state="reviewed")
    assigner.sync(db, cfg, now)
    [bob] = db.execute("SELECT id FROM assignment WHERE reviewer = 'Bob'").fetchone()
    assigner.leave(db, cfg, bob, "Bob", now)
    assert open_rows(db) == [("alice", "active", None), ("dan", "reviewed", None)]
    with pytest.raises(ValueError, match="nobody else"):
        assigner.leave(db, cfg, a, "alice", now)


def test_the_last_of_three_keeps_the_pr_shared(db, cfg, add_pr, now):
    """The reviewers leave in another order than their reviews."""
    cfg.reviewers.append(Reviewer("fay", 5))
    assigner.init(db, cfg)
    times = {"eve": "2026-12-13T00:00:00Z", "Bob": "2026-12-14T00:00:00Z"}
    times["fay"] = "2026-12-15T00:00:00Z"
    add_pr(1, reviews=[review(x, at) for x, at in times.items()], seen_at=store.ts(now))
    assign(db)
    assigner.sync(db, cfg, now)
    ids = {r["reviewer"]: r["id"] for r in db.execute("SELECT * FROM assignment")}
    assert rows(db)[0] == ("alice", "active", "fay")
    assigner.leave(db, cfg, ids["Bob"], "Bob", now)
    assert rows(db)[0] == ("alice", "active", "fay") and since(db)[0] == SINCE
    assigner.leave(db, cfg, ids["fay"], "fay", now)
    assert rows(db)[0] == ("alice", "active", "eve")


@pytest.mark.parametrize("first", ["alice", "Bob"])
def test_the_order_of_the_assignments_does_not_matter(db, cfg, add_pr, now, first):
    """Bob reviewed, was asked again, and then eve reviewed."""
    ask = {"by": "carol", "reviewer": "Bob", "at": "2026-12-14T00:00:00Z"}
    late = review("eve", "2026-12-15T00:00:00Z")
    add_pr(1, reviews=[review("Bob"), late], requests=[ask])
    for login in sorted(["alice", "Bob"], key=lambda x: x != first):
        assign(db, login, state="reviewed" if login == "Bob" else "active")
    assigner.sync(db, cfg, now)
    assert sorted(rows(db)) == [
        ("Bob", "active", "eve"),
        ("alice", "active", "eve"),
        ("eve", "reviewed", None),
    ]


def test_leave_is_no_block(db, cfg, add_pr, add_run, now):
    add_pr(1, reviews=[review("Bob")])
    add_run(1)
    a = assign(db)
    assigner.sync(db, cfg, now)
    assigner.leave(db, cfg, a, "alice", now)
    reason = db.execute("SELECT end_reason FROM assignment WHERE id = ?", (a,)).fetchone()[0]
    assert reason == "returned"


def test_keep(db, cfg, add_pr, now):
    assigner.set_settings(db, {"expire_days": 2}, "a")
    seen = store.ts(now)
    add_pr(1, reviews=[review("Bob")], seen_at=seen)
    a = assign(db)
    with pytest.raises(ValueError, match=f"assignment {a} has no review of someone else"):
        assigner.keep(db, a, "dan", now)
    assigner.sync(db, cfg, now)
    assigner.keep(db, a, "dan", now)
    want = [("alice", "active", None), ("Bob", "reviewed", None)]
    assert rows(db) == want and active(db, cfg) == 1
    # The days start again: the assignment does not expire although the review of Bob is old.
    assert since(db) == [seen, SINCE]
    assert reasons(db)[-1] == "kept by dan after the review of Bob"
    assigner.sync(db, cfg, now)
    assert rows(db) == want
    # Both have the PR, so a later review of Bob changes nothing for alice.
    later = store.ts(now + timedelta(hours=1))
    add_pr(1, reviews=[review("Bob"), review("Bob", later)])
    assigner.sync(db, cfg, now + timedelta(hours=2))
    assert rows(db) == want
    # A review of a third person shows.
    add_pr(1, reviews=[review("Bob"), review("eve", later)])
    assigner.sync(db, cfg, now + timedelta(hours=2))
    assert rows(db) == [("alice", "active", "eve"), want[1], ("eve", "reviewed", None)]


def test_a_review_that_the_facts_do_not_have_yet_counts_after_keep(db, cfg, add_pr, now):
    seen = store.ts(now)
    add_pr(1, reviews=[review("Bob")], seen_at=seen)
    a = assign(db)
    assigner.sync(db, cfg, now)
    assigner.keep(db, a, "alice", now + timedelta(hours=1))
    at = store.ts(now + timedelta(minutes=1))
    add_pr(1, reviews=[review("Bob"), review("alice", at)])
    assigner.sync(db, cfg, now + timedelta(hours=1))
    assert rows(db)[0] == ("alice", "reviewed", None)


def test_a_later_request_for_the_reviewer_ends_the_choice(db, cfg, add_pr, now):
    """A person who asks the reviewer after the review of Bob still wants that review."""
    ask = {"by": "carol", "reviewer": "ALICE", "at": "2026-12-14T00:00:00Z", "human": True}
    assign(db)
    for requests, other in (
        ([], "Bob"),
        ([ask | {"human": False}], "Bob"),
        ([ask | {"at": SINCE}], "Bob"),
        ([ask | {"reviewer": "eve"}], "Bob"),
        ([ask], None),
    ):
        add_pr(1, reviews=[review("Bob")], requests=requests)
        assigner.sync(db, cfg, now)
        assert rows(db) == [("alice", "active", other), ("Bob", "reviewed", None)], requests
    assert since(db) == [ask["at"], SINCE] and active(db, cfg) == 1
    # A review of a third person after the request counts.
    add_pr(1, reviews=[review("Bob"), review("eve", "2026-12-15T00:00:00Z")], requests=[ask])
    assigner.sync(db, cfg, now)
    assert rows(db)[0] == ("alice", "active", "eve")
