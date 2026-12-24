"""A review by a write reviewer who has no assignment of the PR: sync rule 4, "Keep" and the
transfer.
"""

import json
from datetime import timedelta

import pytest

from triage import assigner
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


def pair(db, main_state="active") -> tuple[int, int]:
    """An assignment of `dan`, with no write access, and its `co` of `alice`."""
    main, co = assign(db, "dan", state=main_state), assign(db, "alice", "co")
    db.execute("UPDATE assignment SET partner_id = ? WHERE id = ?", (co, main))
    db.execute("UPDATE assignment SET partner_id = ? WHERE id = ?", (main, co))
    return main, co


def rows(db) -> list[tuple]:
    query = "SELECT reviewer, state, other_reviewer FROM assignment ORDER BY id"
    return [tuple(r) for r in db.execute(query)]


def since(db) -> list[str]:
    return [r[0] for r in db.execute("SELECT active_since FROM assignment ORDER BY id")]


def reasons(db) -> list[str]:
    return [r[0] for r in db.execute("SELECT reason FROM audit WHERE kind = 'assignment'")]


def active(db, cfg, login="alice") -> int:
    return assigner.reviewer(db, cfg, login)["active"]


@pytest.mark.parametrize("state", ["APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED"])
def test_a_review_of_someone_else_frees_the_slot(db, cfg, add_pr, add_run, now, state):
    add_pr(1, reviews=[review("BOB", state=state)])
    add_run(1)
    assign(db)
    assert active(db, cfg) == 1
    assigner.sync(db, cfg, now)
    assert rows(db) == [("alice", "active", "Bob")] and active(db, cfg) == 0
    assert assigner.pool(db, cfg, now) == []
    reason = f"rule 4: review of Bob at {REVIEWED}, who has no assignment of the PR"
    assert reasons(db) == [reason]
    old, new = db.execute("SELECT old, new FROM audit ORDER BY id DESC").fetchone()
    assert (json.loads(old), json.loads(new)) == (
        {"other_reviewer": None},
        {"other_reviewer": "Bob"},
    )
    assigner.sync(db, cfg, now)
    assert reasons(db) == [reason]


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
    add_pr(1, reviews=reviews, **over)
    assign(db, source=source)
    assigner.sync(db, cfg, now)
    assert rows(db) == [("alice", "active", None)] and active(db, cfg) == 1


def test_a_reviewer_with_an_open_assignment_is_not_someone_else(db, cfg, add_pr, now):
    add_pr(1, reviews=[review("Bob")])
    assign(db)
    bob = assign(db, "Bob", "human")
    assigner.sync(db, cfg, now)
    assert rows(db) == [("alice", "active", None), ("Bob", "reviewed", None)]
    db.execute("UPDATE assignment SET state = 'ended' WHERE id = ?", (bob,))
    assigner.sync(db, cfg, now)
    assert rows(db)[0] == ("alice", "active", "Bob")


def test_an_assignee_on_github_is_no_longer_someone_else(db, cfg, add_pr, add_run, now):
    add_pr(1, reviews=[review("Bob")])
    add_run(1)
    assign(db)
    assigner.sync(db, cfg, now)
    cfg.simulate_no_assignments = False
    assignee = {"login": "Bob", "by": "carol", "at": SINCE, "human": True}
    add_pr(1, reviews=[review("Bob")], assignees=[assignee])
    assigner.sync(db, cfg, now)
    assert rows(db) == [("alice", "active", None), ("Bob", "reviewed", None)]
    assert "rule 4: the review of Bob does not count" in reasons(db)


def test_the_newest_review_counts(db, cfg, add_pr, now):
    reviews = [review("Bob"), review("eve", "2026-12-14T00:00:00Z", "COMMENTED")]
    add_pr(1, reviews=reviews)
    assign(db)
    assigner.sync(db, cfg, now)
    assert rows(db) == [("alice", "active", "eve")]
    add_pr(1, reviews=[*reviews, review("Bob", "2026-12-15T00:00:00Z")])
    assigner.sync(db, cfg, now)
    assert rows(db) == [("alice", "active", "Bob")]


@pytest.mark.parametrize("at", ["2026-12-12T12:00:00Z", "2026-12-14T00:00:00Z"])
def test_the_review_of_the_reviewer_wins(db, cfg, add_pr, now, at):
    add_pr(1, reviews=[review("Bob")])
    assign(db)
    assigner.sync(db, cfg, now)
    add_pr(1, reviews=sorted([review("Bob"), review("alice", at)], key=lambda x: x["at"]))
    assigner.sync(db, cfg, now)
    assert rows(db) == [("alice", "reviewed", None)]


def test_it_does_not_expire(db, cfg, add_pr, now):
    assigner.set_settings(db, {"expire_days": 2}, "a")
    add_pr(1, reviews=[review("Bob")])
    add_pr(2)
    assign(db)
    assign(db, number=2)
    assigner.sync(db, cfg, now)
    assert rows(db) == [("alice", "active", "Bob"), ("alice", "ended", None)]


@pytest.mark.parametrize("how", ["merged", "return", "clear", "move"])
def test_the_end_and_a_move_clear_it(db, cfg, add_pr, add_run, now, how):
    add_pr(1, reviews=[review("Bob")])
    add_run(1)
    a = assign(db)
    assigner.sync(db, cfg, now)
    if how == "merged":
        add_pr(1, state="merged", reviews=[review("Bob")])
        assigner.sync(db, cfg, now)
    elif how == "return":
        assigner.give_back(db, a, "alice", now)
    elif how == "clear":
        assigner.clear(db, "alice", now)
    else:
        assigner.move(db, cfg, a, "eve", "alice", now)
    want = ("eve", "active", None) if how == "move" else ("alice", "ended", None)
    assert rows(db) == [want]
    assigner.sync(db, cfg, now)
    assert rows(db) == [want]


def test_keep(db, cfg, add_pr, now):
    add_pr(1, reviews=[review("Bob")])
    a = assign(db)
    with pytest.raises(ValueError, match=f"assignment {a} has no review of someone else"):
        assigner.keep(db, a, "dan", now)
    assigner.sync(db, cfg, now)
    assigner.keep(db, a, "dan", now)
    assert rows(db) == [("alice", "active", None)] and active(db, cfg) == 1
    # The time of the review of Bob: a later review of alice counts.
    assert since(db) == [review("Bob")["at"]]
    assert reasons(db)[-1] == "kept by dan after the review of Bob"
    assigner.sync(db, cfg, now)
    assert rows(db) == [("alice", "active", None)]
    # A later review of someone else shows again.
    add_pr(1, reviews=[review("Bob"), review("Bob", "2026-12-18T00:00:00Z")])
    assigner.sync(db, cfg, now + timedelta(days=1))
    assert rows(db) == [("alice", "active", "Bob")]


def test_a_transfer_keeps_the_review(db, cfg, add_pr, now):
    add_pr(1, reviews=[review("Bob")])
    a = assign(db)
    assigner.sync(db, cfg, now)
    assigner.move(db, cfg, a, "bob", "alice", now)
    assert rows(db) == [("Bob", "reviewed", None)] and since(db) == [SINCE]
    assert active(db, cfg, "Bob") == 0
    assert reasons(db)[-2:] == [
        "moved by alice from alice to Bob",
        f"rule 2: review of Bob at {REVIEWED}",
    ]
    # Another request for Bob brings the PR back to him.
    ask = {"by": "carol", "reviewer": "Bob", "at": "2026-12-14T00:00:00Z"}
    add_pr(1, reviews=[review("Bob")], requests=[ask])
    assigner.sync(db, cfg, now)
    assert rows(db) == [("Bob", "active", None)]


def test_a_transfer_after_a_new_request_is_active(db, cfg, add_pr, now):
    ask = {"by": "carol", "reviewer": "Bob", "at": "2026-12-14T00:00:00Z"}
    add_pr(1, reviews=[review("Bob")], requests=[ask])
    a = assign(db)
    assigner.sync(db, cfg, now)
    assigner.move(db, cfg, a, "Bob", "alice", now)
    assert rows(db) == [("Bob", "active", None)] and since(db) == [ask["at"]]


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
        assert rows(db) == [("alice", "active", other)], requests
    assert since(db) == [SINCE] and active(db, cfg) == 1
    # A review after the request counts.
    add_pr(1, reviews=[review("Bob", "2026-12-15T00:00:00Z")], requests=[ask])
    assigner.sync(db, cfg, now)
    assert rows(db) == [("alice", "active", "Bob")]


def test_a_pair(db, cfg, add_pr, now):
    add_pr(1, reviews=[review("Bob")])
    main, co = pair(db)
    assigner.sync(db, cfg, now)
    both = [("dan", "active", "Bob"), ("alice", "active", "Bob")]
    assert rows(db) == both and (active(db, cfg), active(db, cfg, "dan")) == (0, 0)
    # "Keep" of one keeps the two.
    for a in (main, co):
        db.execute("UPDATE assignment SET active_since = ?, other_reviewer = 'Bob'", (SINCE,))
        assigner.keep(db, a, "x", now)
        assert rows(db) == [("dan", "active", None), ("alice", "active", None)]
        assert since(db) == [review("Bob")["at"]] * 2


def test_a_request_for_one_of_a_pair_counts_for_both(db, cfg, add_pr, now):
    asked = {"by": "x", "reviewer": "dan", "at": "2026-12-17T00:00:00Z", "human": True}
    add_pr(1, reviews=[review("Bob")], requests=[asked])
    pair(db)
    assigner.sync(db, cfg, now)
    assert rows(db) == [("dan", "active", None), ("alice", "active", None)]


def test_a_transfer_of_the_co_review_clears_the_pair(db, cfg, add_pr, now):
    add_pr(1, reviews=[review("Bob")])
    _, co = pair(db)
    assigner.sync(db, cfg, now)
    assigner.move(db, cfg, co, "Bob", "alice", now)
    assert rows(db) == [("dan", "reviewed", None), ("Bob", "reviewed", None)]


def test_a_transfer_of_the_main_ends_the_co_reviewer(db, cfg, add_pr, now):
    add_pr(1, reviews=[review("Bob")])
    main, _ = pair(db)
    assigner.sync(db, cfg, now)
    assigner.move(db, cfg, main, "Bob", "dan", now)
    assert rows(db) == [("Bob", "reviewed", None), ("alice", "ended", None)]


def test_a_move_to_a_third_reviewer_resets_the_pair(db, cfg, add_pr, now):
    add_pr(1, reviews=[review("Bob")])
    _, co = pair(db)
    assigner.sync(db, cfg, now)
    assigner.move(db, cfg, co, "eve", "alice", now)
    assert rows(db) == [("dan", "active", None), ("eve", "active", None)]
    assert since(db) == ["2026-12-17T12:00:00Z"] * 2


def test_a_pair_with_a_review_of_the_main(db, cfg, add_pr, now):
    add_pr(1, reviews=[review("dan"), review("Bob", "2026-12-14T00:00:00Z")])
    _, co = pair(db, main_state="reviewed")
    assigner.sync(db, cfg, now)
    assert rows(db) == [("dan", "reviewed", None), ("alice", "active", "Bob")]
    assigner.keep(db, co, "alice", now)
    assert rows(db) == [("dan", "reviewed", None), ("alice", "active", None)]
    assert since(db) == [SINCE, "2026-12-14T00:00:00Z"]


@pytest.mark.parametrize("reviewed", [True, False])
def test_a_dispatch_does_not_take_its_co_review(db, cfg, add_pr, now, reviewed):
    """The assignment of `dan` waits for a co-reviewer, but not after a review of someone else."""
    add_pr(1, reviews=[review("Bob")] if reviewed else [])
    main = assign(db, "dan")
    assigner.sync(db, cfg, now)
    assigner.dispatch(db, cfg, "alice", "fill", "alice", now)
    if not reviewed:
        assert rows(db) == [("dan", "active", None), ("alice", "active", None)]
        return
    assert rows(db) == [("dan", "active", "Bob")]
    assigner.move(db, cfg, main, "Bob", "dan", now)
    assert rows(db) == [("Bob", "reviewed", None)]
