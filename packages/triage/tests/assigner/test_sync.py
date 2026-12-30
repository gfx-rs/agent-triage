import json
import sqlite3

import pytest

from triage import assigner

SINCE = "2026-12-12T00:00:00Z"


def assign(db, number, reviewer="alice", *, source="dispatch", state="active"):
    return db.execute(
        "INSERT INTO assignment (repo, number, reviewer, source, state, created_at, active_since,"
        " weight) VALUES ('o/r', ?, ?, ?, ?, ?, ?, ?)",
        (number, reviewer, source, state, SINCE, SINCE, None if source == "human" else 1),
    ).lastrowid


def get(db, assignment_id):
    return db.execute("SELECT * FROM assignment WHERE id = ?", (assignment_id,)).fetchone()


def reason(db, assignment_id):
    rows = db.execute(
        "SELECT actor, reason FROM audit WHERE kind = 'assignment' AND subject = ? ORDER BY id",
        (str(assignment_id),),
    ).fetchall()
    assert all(r["actor"] == "daemon" for r in rows)
    return [r["reason"] for r in rows]


def inherit(db, cfg, *logins, on=True):
    """Set "Inherit assignments" of each login, of all reviewers if there is none."""
    for login in logins or [r.login for r in cfg.reviewers]:
        assigner.set_reviewer(db, cfg, login, inherit_assignments=on, actor="a")


def human(login, by="carol"):
    return {"login": login, "by": by, "at": "2026-12-15T00:00:00Z", "human": True}


def test_rule_1_ends_closed_and_merged(db, cfg, add_pr, now):
    add_pr(1, state="closed")
    add_pr(2, state="merged")
    ids = [assign(db, n, state="reviewed") for n in (1, 2)]
    assigner.sync(db, cfg, now)
    rows = [get(db, i) for i in ids]
    assert [(a["state"], a["end_reason"], a["ended_at"]) for a in rows] == [
        ("ended", "closed", "2026-12-17T12:00:00Z"),
        ("ended", "merged", "2026-12-17T12:00:00Z"),
    ]
    assert reason(db, ids[1]) == ["rule 1: PR is merged"]


def test_rule_2_review_after_active_since(db, cfg, add_pr, now):
    old = {"by": "alice", "at": "2026-12-11T00:00:00Z", "state": "COMMENTED"}
    add_pr(1, reviews=[old])
    add_pr(2, reviews=[old, {"by": "ALICE", "at": "2026-12-13T00:00:00Z", "state": "APPROVED"}])
    a, b = assign(db, 1), assign(db, 2)
    assigner.sync(db, cfg, now)
    assert (get(db, a)["state"], get(db, b)["state"]) == ("active", "reviewed")
    assert reason(db, b) == ["rule 2: review of alice at 2026-12-13T00:00:00Z"]
    audit = db.execute("SELECT old, new FROM audit WHERE subject = ?", (str(b),)).fetchone()
    assert (json.loads(audit["old"]), json.loads(audit["new"])) == (
        {"state": "active"},
        {"state": "reviewed"},
    )


def by_dan(at="2026-12-13T00:00:00Z", state="APPROVED"):
    return {"by": "Dan", "at": at, "state": state, "head": "h"}


def test_rule_2_ends_an_approval_with_no_write_access(db, cfg, add_pr, now):
    for n, state in enumerate(("APPROVED", "CHANGES_REQUESTED", "COMMENTED"), 1):
        add_pr(n, reviews=[by_dan(state=state)])
    add_pr(4, reviews=[by_dan(), by_dan("2026-12-14T00:00:00Z", "COMMENTED")])
    # The approval of the same PR by alice, who has write access, does not end hers.
    add_pr(5, reviews=[by_dan(), by_dan() | {"by": "alice"}])
    ids = [assign(db, n, "dan") for n in range(1, 6)] + [assign(db, 5)]
    assigner.sync(db, cfg, now)
    assert [get(db, i)["end_reason"] or get(db, i)["state"] for i in ids] == [
        *["approved", "reviewed", "reviewed", "approved", "approved", "reviewed"]
    ]
    assert reason(db, ids[0]) == [
        "rule 2: review of dan at 2026-12-13T00:00:00Z",
        "rule 2: approval of dan, who has no write access",
    ]


@pytest.mark.parametrize("source", ["dispatch", "manual", "human"])
def test_rule_3_a_request_after_an_approval_with_no_write_access(db, cfg, add_pr, now, source):
    if source == "human":
        inherit(db, cfg, "dan")
    facts = {"reviews": [by_dan()], "assignees": [human("dan")]}
    add_pr(1, **facts)
    old = assign(db, 1, "dan", source=source)

    def rows():
        query = "SELECT id, source, state, active_since FROM assignment WHERE id != ?"
        return [tuple(r)[1:] for r in db.execute(query, (old,))]

    for _ in range(2):
        assigner.sync(db, cfg, now)
        assert get(db, old)["end_reason"] == "approved" and rows() == []
    ask = {"by": "carol", "reviewer": "dan", "at": "2026-12-14T00:00:00Z"}
    add_pr(1, **facts, requests=[ask])
    # The bot can have removed the assignee, so the new one does not depend on it.
    new = "manual" if source == "human" else source
    for _ in range(2):
        assigner.sync(db, cfg, now)
        assert rows() == [(new, "active", ask["at"])]
    # A return is the end of it.
    assigner.return_pr(db, cfg, old + 1, "dan", now)
    assigner.sync(db, cfg, now)
    assert rows() == [(new, "ended", ask["at"])]


def test_a_comment_after_a_new_request_does_not_renew_the_approval(db, cfg, add_pr, now):
    reviews = [by_dan(), by_dan("2026-12-15T00:00:00Z", "COMMENTED")]
    ask = {"by": "carol", "reviewer": "dan", "at": "2026-12-14T00:00:00Z"}
    add_pr(1, reviews=reviews, requests=[ask])
    a = assign(db, 1, "dan")
    for _ in range(2):
        assigner.sync(db, cfg, now)
        assert get(db, a)["state"] == "reviewed"
    add_pr(1, reviews=[*reviews, by_dan("2026-12-16T00:00:00Z")], requests=[ask])
    assigner.sync(db, cfg, now)
    assert get(db, a)["end_reason"] == "approved"


def test_rule_3_makes_no_assignment_that_would_end(db, cfg, add_pr, now):
    ask = {"by": "carol", "reviewer": "dan", "at": "2026-12-14T00:00:00Z"}
    for n in (1, 2, 3):
        add_pr(n, reviews=[by_dan()])
        assign(db, n, "dan")
    db.execute("UPDATE assignment SET weight = 2.5 WHERE number = 1")
    assigner.sync(db, cfg, now)
    db.execute("UPDATE assignment SET reviewer = 'gone' WHERE number = 3")
    for n in (1, 2, 3):
        asks = [ask | {"reviewer": "gone"}] if n == 3 else [ask]
        add_pr(n, reviews=[by_dan()], requests=asks, state="merged" if n == 2 else "open")
    assigner.sync(db, cfg, now)
    new = db.execute("SELECT number, weight FROM assignment WHERE end_reason IS NULL").fetchall()
    assert [tuple(r) for r in new] == [(1, 2.5)]


def test_rule_3_ignores_a_request_of_the_bot(db, cfg, add_pr, now):
    review = {"by": "alice", "at": "2026-12-13T00:00:00Z", "state": "COMMENTED"}
    ask = {"by": "bot", "reviewer": "alice", "at": "2026-12-14T00:00:00Z", "human": False}
    add_pr(1, reviews=[review], requests=[ask])
    a = assign(db, 1, state="reviewed")
    assigner.sync(db, cfg, now)
    assert get(db, a)["state"] == "reviewed"
    add_pr(1, reviews=[review], requests=[ask | {"human": True}])
    assigner.sync(db, cfg, now)
    assert get(db, a)["state"] == "active"


def test_rule_3_re_request_reactivates_and_ends_nothing(db, cfg, add_pr, now):
    review = {"by": "alice", "at": "2026-12-13T00:00:00Z", "state": "COMMENTED"}
    early = {"by": "carol", "reviewer": "alice", "at": "2026-12-12T06:00:00Z"}
    late = {"by": "carol", "reviewer": "Alice", "at": "2026-12-14T00:00:00Z"}
    add_pr(1, reviews=[review], requests=[early])
    add_pr(2, reviews=[review], requests=[early, late])
    others = [assign(db, n) for n in (3, 4, 5)]
    for n in (3, 4, 5):
        add_pr(n)
    a, b = assign(db, 1, state="reviewed"), assign(db, 2, state="reviewed")
    assigner.sync(db, cfg, now)
    assert get(db, a)["state"] == "reviewed"
    assert (get(db, b)["state"], get(db, b)["active_since"]) == ("active", late["at"])
    assert reason(db, b) == [
        "rule 3: review request for alice at 2026-12-14T00:00:00Z"
        " after review at 2026-12-13T00:00:00Z"
    ]
    # Over the limit, the reviewer keeps each PR and gets no more.
    assert all(get(db, i)["state"] == "active" for i in others)
    assert assigner.reviewers(db, cfg)[0]["free"] == -1


def test_rule_5_expiry(db, cfg, add_pr, now):
    add_pr(1)
    add_pr(2)
    late = assign(db, 1)
    done = assign(db, 2, state="reviewed")
    assigner.sync(db, cfg, now)
    assert get(db, late)["state"] == "active"
    assigner.set_settings(db, {"expire_days": 5}, "alice")
    assigner.sync(db, cfg, now)
    assert [get(db, i)["end_reason"] for i in (late, done)] == ["expired", None]
    assert reason(db, late) == [f"rule 5: active and ready since {SINCE}, over 5 days"]


def test_rule_5_keeps_an_assignment_of_a_maintainer(db, cfg, add_pr, now):
    add_pr(1)
    a = assign(db, 1, source="manual")
    assigner.set_settings(db, {"expire_days": 1}, "alice")
    assigner.sync(db, cfg, now)
    assert get(db, a)["state"] == "active"


def test_rule_5_at_the_highest_expire_days(db, cfg, add_pr, now):
    add_pr(1)
    a = assign(db, 1)
    assigner.set_settings(db, {"expire_days": assigner.limit("expire_days").high}, "a")
    assigner.sync(db, cfg, now)
    assert get(db, a)["state"] == "active"


def test_rules_2_then_3_in_one_sync(db, cfg, add_pr, now):
    review = {"by": "alice", "at": "2026-12-13T00:00:00Z", "state": "COMMENTED"}
    ask = {"by": "carol", "reviewer": "alice", "at": "2026-12-14T00:00:00Z"}
    add_pr(1, reviews=[review], requests=[ask])
    a = assign(db, 1)
    assigner.sync(db, cfg, now)
    assert (get(db, a)["state"], get(db, a)["active_since"]) == ("active", ask["at"])
    assert reason(db, a) == [
        "rule 2: review of alice at 2026-12-13T00:00:00Z",
        "rule 3: review request for alice at 2026-12-14T00:00:00Z"
        " after review at 2026-12-13T00:00:00Z",
    ]


def test_rule_5_keeps_human_assignments(db, cfg, add_pr, now):
    inherit(db, cfg)
    add_pr(1, assignees=[human("alice")])
    a = assign(db, 1, source="human")
    assigner.set_settings(db, {"expire_days": 1}, "alice")
    assigner.sync(db, cfg, now)
    assert get(db, a)["state"] == "active"
    assert reason(db, a) == []
    assert db.execute("SELECT count(*) FROM assignment").fetchone()[0] == 1


def test_removed_reviewer_ends_and_returns_the_pr(db, cfg, add_pr, add_run, now):
    add_pr(1)
    add_run(1)
    main = assign(db, 1, "dan")
    cfg.reviewers = [r for r in cfg.reviewers if r.login != "dan"]
    assigner.sync(db, cfg, now)
    assert get(db, main)["end_reason"] == "removed"
    assert reason(db, main) == ["removed: dan is not in [[reviewer]]"]
    assert assigner.pool_reason(db, cfg, "o/r", 1, now) is None


def test_removed_repo_ends_its_assignments_and_frees_the_slot(db, cfg, add_pr, now):
    add_pr(1)
    a = assign(db, 1)
    cfg.repos = []
    with pytest.raises(ValueError, match="o/r is not a repository of the config"):
        assigner.move(db, cfg, a, "Bob", "alice", now)
    assigner.sync(db, cfg, now)
    assert get(db, a)["end_reason"] == "removed"
    assert reason(db, a) == ["removed: o/r is not in [[repo]]"]
    assert assigner.reviewer(db, cfg, "alice")["active"] == 0


def test_rule_6_human_assignee(db, cfg, add_pr, now):
    inherit(db, cfg)
    bot = {"login": "bob", "by": "triage-bot", "at": SINCE, "human": False}
    add_pr(1, assignees=[human("ALICE"), human("zed"), bot])
    add_pr(2, draft=1, assignees=[human("alice")])
    assigner.sync(db, cfg, now)
    (a,) = db.execute("SELECT * FROM assignment").fetchall()
    assert (a["number"], a["reviewer"], a["source"], a["state"], a["weight"]) == (
        1,
        "alice",
        "human",
        "active",
        None,
    )
    assert reason(db, a["id"]) == ["rule 6: GitHub assignee, set by carol at 2026-12-15T00:00:00Z"]
    assigner.sync(db, cfg, now)
    assert db.execute("SELECT count(*) FROM assignment").fetchone()[0] == 1


def test_rule_6_only_for_a_reviewer_that_inherits(db, cfg, add_pr, add_run, now):
    inherit(db, cfg, "bob")
    for n in (1, 2):
        add_pr(n, assignees=[human("alice"), human("bob")][n - 1 :])
        add_run(n)
    assigner.sync(db, cfg, now)
    query = "SELECT number, reviewer FROM assignment WHERE state = 'active' ORDER BY number"
    assert [tuple(r) for r in db.execute(query)] == [(1, "Bob"), (2, "Bob")]
    assert assigner.reviewer(db, cfg, "bob")["free"] == 1
    assert not assigner.pool(db, cfg, now)
    # With the option off, the PRs are in the pool and use no slot.
    inherit(db, cfg, on=False)
    assigner.sync(db, cfg, now)
    ended = db.execute("SELECT id, end_reason FROM assignment WHERE state = 'ended'").fetchall()
    assert [a["end_reason"] for a in ended] == ["unassigned"] * 2
    assert reason(db, ended[0]["id"])[-1] == "rule 7: Bob does not inherit assignments"
    assert assigner.reviewer(db, cfg, "bob")["free"] == 3
    assert [e["number"] for e in assigner.pool(db, cfg, now)] == [1, 2]


def test_rule_6_ends_nothing_over_the_limit(db, cfg, add_pr, add_run, now):
    inherit(db, cfg)
    assigner.set_reviewer(db, cfg, "alice", queue_limit=1, actor="a")
    review = {"by": "alice", "at": "2026-12-15T06:00:00Z", "state": "APPROVED"}
    add_pr(1, assignees=[human("alice")], reviews=[review])
    add_pr(2, assignees=[human("alice")])
    add_pr(3)
    add_run(3)
    kept = assign(db, 3)
    assigner.sync(db, cfg, now)
    (h, _) = db.execute("SELECT * FROM assignment WHERE source = 'human' ORDER BY number")
    assert (h["state"], h["active_since"]) == ("reviewed", "2026-12-15T00:00:00Z")
    assert reason(db, h["id"])[0].endswith("; the review of alice counts")
    assert get(db, kept)["state"] == "active"
    assert assigner.reviewer(db, cfg, "alice")["free"] == -1


def test_rule_6_skips_the_author_and_a_held_pr(db, cfg, add_pr, now):
    inherit(db, cfg)
    add_pr(1, author="Alice", author_class="maintainer", assignees=[human("alice")])
    add_pr(2, assignees=[human("ALICE")])
    held = assign(db, 2)
    assigner.sync(db, cfg, now)
    assert [tuple(r) for r in db.execute("SELECT id, source FROM assignment")] == [
        (held, "dispatch")
    ]


def test_rule_6_an_approval_with_no_write_access_is_the_end_of_it(db, cfg, add_pr, now):
    inherit(db, cfg, "dan")
    add_pr(1, reviews=[by_dan()], assignees=[human("dan")])
    for _ in range(2):
        assigner.sync(db, cfg, now)
        (a,) = db.execute("SELECT * FROM assignment").fetchall()
        assert (a["source"], a["end_reason"]) == ("human", "approved")


def test_rule_6_only_a_reviewer_who_gave_up_the_pr_last_gets_none(db, cfg, add_pr, now):
    """On PR 1, alice returned the PR, took it again, and it closed and opened. On PR 2, a dispatch
    expired while she was an assignee too."""
    inherit(db, cfg)
    assigner.set_settings(db, {"expire_days": 1}, "a")
    for n in (1, 2):
        add_pr(n, assignees=[human("alice")])
    assigner.sync(db, cfg, now)
    [a, b] = [r["id"] for r in db.execute("SELECT id FROM assignment ORDER BY number")]
    assigner.return_pr(db, cfg, a, "alice", now)
    assigner.assign(db, cfg, "o/r", 1, "alice", "alice", now)
    add_pr(1, assignees=[human("alice")], state="closed")
    db.execute("UPDATE assignment SET source = 'dispatch' WHERE id = ?", (b,))
    assigner.sync(db, cfg, now)
    add_pr(1, assignees=[human("alice")])
    assigner.sync(db, cfg, now)
    rows = db.execute("SELECT number, source, end_reason FROM assignment ORDER BY number, id")
    assert [tuple(r) for r in rows] == [
        *[(1, "human", "returned"), (1, "manual", "closed"), (1, "human", None)],
        *[(2, "dispatch", "expired"), (2, "human", None)],
    ]


def test_rule_6_unknown_assign_event(db, cfg, add_pr, now):
    inherit(db, cfg)
    add_pr(1, assignees=[human("alice") | {"by": None, "at": None}])
    assigner.sync(db, cfg, now)
    (a,) = db.execute("SELECT * FROM assignment").fetchall()
    assert a["active_since"] == "2026-12-17T12:00:00Z"
    assert reason(db, a["id"]) == ["rule 6: GitHub assignee, the assign event is unknown"]
    assigner.return_pr(db, cfg, a["id"], "alice", now)
    assigner.sync(db, cfg, now)
    assert db.execute("SELECT count(*) FROM assignment").fetchone()[0] == 1


def test_a_fact_of_github_ends_no_dispatch_assignment(db, cfg, add_pr, add_run, now):
    inherit(db, cfg, "bob")
    request = {"by": "carol", "reviewer": "Bob", "at": SINCE, "human": True, "open": True}
    approval = {"by": "Bob", "at": SINCE, "state": "APPROVED", "head": "h"}
    facts = ({"requests": [request]}, {"reviews": [approval]})
    for n, over in enumerate(facts, 1):
        add_pr(n, **over)
        add_run(n)
        assert assigner.pool_reason(db, cfg, "o/r", n, now)
    ids = [assign(db, n) for n in (1, 2)]
    assigner.sync(db, cfg, now)
    assert [get(db, i)["state"] for i in ids] == ["active"] * 2


def test_rule_7_unassigned(db, cfg, add_pr, now):
    inherit(db, cfg)
    add_pr(1, assignees=[human("bob")])
    gone = assign(db, 1, source="human")
    kept = assign(db, 1, "Bob", source="human")
    assigner.sync(db, cfg, now)
    assert (get(db, gone)["end_reason"], get(db, kept)["state"]) == ("unassigned", "active")
    assert reason(db, gone) == ["rule 7: alice is not an assignee of the PR"]
    # A bot assignee entry keeps the human assignment.
    add_pr(1, assignees=[human("bob") | {"by": "triage-bot", "human": False}])
    assigner.sync(db, cfg, now)
    assert get(db, kept)["state"] == "active"


def test_one_open_assignment_per_reviewer_case_ignored(db):
    assign(db, 1, "alice")
    with pytest.raises(sqlite3.IntegrityError):
        assign(db, 1, "ALICE")


def test_sync_rolls_back_on_error(db, cfg, add_pr, now):
    add_pr(1, state="closed")
    a = assign(db, 1)
    add_pr(2, reviews="not a list")
    assign(db, 2)
    with pytest.raises(TypeError):
        assigner.sync(db, cfg, now)
    assert get(db, a)["state"] == "active"
    assert not db.in_transaction
