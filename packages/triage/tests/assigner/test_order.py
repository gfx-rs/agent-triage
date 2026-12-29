import json

import pytest

from triage import assigner, store

REPO = "o/r"
OWNER = {"user_id": 7, "maintainer": False}
MAINTAINER = {"user_id": 1, "maintainer": True}


@pytest.fixture
def prs(add_pr):
    """The PRs 1 to 4 of `carol`, account 7, oldest first. PR 4 is a draft."""
    for n in range(1, 5):
        add_pr(n, author_id=7, ready_at=f"2026-12-0{n}T00:00:00Z", draft=int(n == 4))


def ranked(db, cfg) -> list[int]:
    """The numbers of the PRs of `carol` by rank, from `ranks`, which must agree with `rank`."""
    rows = [p for p in store.open_prs(db, cfg) if not p["draft"]]
    ranks = assigner.ranks(store.open_prs(db, cfg), assigner.orders(db))
    assert all(ranks[p["repo"], p["number"]] == assigner.rank(db, p) for p in rows)
    found = {ranks[p["repo"], p["number"]]: p["number"] for p in rows if p["author"] == "carol"}
    assert sorted(found) == list(range(1, len(found) + 1))
    return [found[r] for r in sorted(found)]


def save(db, now, numbers, actor="carol", who=OWNER, author="carol"):
    assigner.set_order(db, REPO, author, numbers, actor, now, **who)


def audits(db) -> list[tuple]:
    query = "SELECT actor, subject, old, new, reason FROM audit WHERE kind = 'order' ORDER BY id"
    return [tuple(r) for r in db.execute(query)]


def test_a_stored_order_sets_the_ranks(db, cfg, prs, add_pr, now):
    add_pr(9, author="dora", ready_at="2026-12-02T00:00:00Z")
    assert ranked(db, cfg) == [1, 2, 3]
    save(db, now, [3, 1, 2], author="CAROL")
    assert ranked(db, cfg) == [3, 1, 2]
    [pr] = [p for p in store.open_prs(db, cfg) if p["number"] == 9]
    assert assigner.rank(db, pr) == 1
    # A draft that becomes ready, a new PR and a PR that is ready again go to the bottom.
    add_pr(4, author_id=7, ready_at="2026-12-18T00:00:00Z")
    add_pr(5, author_id=7, ready_at="2026-12-17T00:00:00Z")
    assert ranked(db, cfg) == [3, 1, 2, 5, 4]
    add_pr(3, author_id=7, ready_at="2026-12-19T00:00:00Z")
    assert ranked(db, cfg) == [1, 2, 5, 4, 3]
    # A closed PR leaves its place.
    add_pr(1, author_id=7, state="closed")
    assert ranked(db, cfg) == [2, 5, 4, 3]
    save(db, now, None)
    assert ranked(db, cfg) == [2, 5, 4, 3] and not assigner.orders(db)


def test_each_change_of_an_order_has_an_audit_row(db, prs, now):
    subject = f"{REPO} carol"
    save(db, now, [1, 2, 3])
    save(db, now, None)
    assert audits(db) == []
    save(db, now, [3, 1, 2])
    save(db, now, [3, 1, 2])
    save(db, now, [2, 1, 3], "alice", MAINTAINER)
    save(db, now, None)
    assert audits(db) == [
        ("carol", subject, "[1, 2, 3]", "[3, 1, 2]", "account 7"),
        ("alice", subject, "[3, 1, 2]", "[2, 1, 3]", None),
        ("carol", subject, "[2, 1, 3]", "[1, 2, 3]", "reset, account 7"),
    ]


def test_only_the_account_of_the_author_sets_an_order(db, prs, add_pr, now):
    def refused(who=OWNER, author="carol"):
        for numbers in ([3, 2, 1], None):
            with pytest.raises(PermissionError):
                save(db, now, numbers, who=who, author=author)

    refused(OWNER | {"user_id": 8})
    refused(OWNER | {"user_id": None})
    refused(author="nobody")
    # Another account took the login: its PR has the same author as the older PRs of `carol`.
    add_pr(3, author_id=8)
    refused()
    refused(OWNER | {"user_id": 8})
    # The facts do not have the account of a PR yet.
    add_pr(3, author_id=None)
    refused()
    refused(OWNER | {"user_id": None})
    save(db, now, [3, 2, 1], "alice", MAINTAINER)


def test_an_order_is_a_permutation_of_the_open_prs(db, prs, add_pr, now):
    add_pr(9, author="dora", author_id=9)
    for numbers in ([], [1, 2], [1, 2, 2], [1, 2, 3, 3], [1, 2, 3, 4], [1, 2, 9], [1, 2, 3, 9]):
        with pytest.raises(ValueError, match="changed"):
            save(db, now, numbers)
    for author_class in ("maintainer", "bot"):
        db.execute("UPDATE pr SET author_class = ?", (author_class,))
        with pytest.raises(ValueError, match="no order"):
            save(db, now, [3, 2, 1])
    assert audits(db) == []


def test_a_dispatch_uses_the_order_and_still_replays(db, cfg, prs, add_run, now):
    for n in range(1, 4):
        add_run(n)
    save(db, now, [3, 1, 2])
    found = assigner.dispatch(db, cfg, "alice", "one_more", "alice", now)
    row = db.execute("SELECT * FROM dispatch WHERE id = ?", (found,)).fetchone()
    ranks = {e["number"]: e["inputs"]["rank"] for e in json.loads(row["pool"])}
    assert ranks == {3: 1, 1: 2, 2: 3}
    save(db, now, [2, 1, 3])
    assert assigner.replay(row) == json.loads(row["picks"])
