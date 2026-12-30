from datetime import UTC, datetime, timedelta

from triage import assigner, store


def reason(db, cfg, number, now):
    return assigner.pool_reason(db, cfg, "o/r", number, now)


def test_an_open_classified_pr_is_in_the_pool(db, cfg, add_pr, add_run, now):
    add_pr(2, author="renovate", author_class="bot")
    add_run(2)
    add_pr(1)
    add_run(1, status="failed", head="old")
    add_run(1, head="old")
    add_run(1, status="failed")
    assert reason(db, cfg, 1, now) is None
    entries = assigner.pool(db, cfg, now)
    assert [(e["number"], e["run_id"]) for e in entries] == [(1, 3), (2, 1)]
    assert "key" not in entries[0]


def test_pool_rules(db, cfg, add_pr, add_run, now):
    add_pr(1, state="merged")
    add_pr(2, draft=1)
    add_pr(3)
    add_run(3, status="failed")
    add_pr(4)
    add_run(4, injection=True)
    add_pr(5)
    add_run(5)
    db.execute(
        "INSERT INTO assignment (repo, number, reviewer, source, state, created_at, active_since)"
        " VALUES ('o/r', 5, 'alice', 'human', 'reviewed', 'x', 'x')"
    )
    review = {"by": "ALICE", "at": "2026-12-12T00:00:00Z", "state": "CHANGES_REQUESTED"}
    add_pr(6, reviews=[review])
    add_run(6)
    add_pr(7, reviews=[review], requests=[{"by": "carol", "reviewer": "alice", "at": review["at"]}])
    add_run(7)
    add_pr(8, reviews=[review | {"by": "zed"}])
    add_run(8)
    add_pr(9)
    add_run(9, type="enhancement", webgpu=False)
    assigner.set_settings(db, {"share_native_enhancement": 0}, "alice")
    assert [reason(db, cfg, n, now) for n in range(1, 11)] == [
        "PR is merged",
        "PR is a draft",
        "no AI review",
        None,
        "reviewed assignment of alice",
        "waits on its author: changes requested by ALICE at 2026-12-12T00:00:00Z",
        "waits on its author: changes requested by ALICE at 2026-12-12T00:00:00Z",
        None,
        "the share of its category is 0",
        "no PR facts",
    ]
    # A later request of a person for the reviewer ends the wait. One of the bot does not.
    later = {"by": "carol", "reviewer": "Alice", "at": "2026-12-13T00:00:00Z", "open": False}
    add_pr(7, reviews=[review], requests=[later | {"human": False}])
    assert reason(db, cfg, 7, now).startswith("waits on its author")
    add_pr(7, reviews=[review], requests=[later])
    assert reason(db, cfg, 7, now) is None
    assert [e["number"] for e in assigner.pool(db, cfg, now)] == [4, 7, 8]


def test_an_approval_with_no_write_access(db, cfg, add_pr, add_run, now):
    approved = {"by": "dan", "at": "2026-12-12T00:00:00Z", "state": "APPROVED"}
    comment = {"by": "alice", "at": "2026-12-13T00:00:00Z", "state": "COMMENTED"}
    add_run(add_pr(1)["number"])
    for over, want in (
        ({"reviews": [approved]}, None),
        ({"reviews": [approved, comment | {"by": "dan"}]}, None),
        ({"reviews": [approved, comment]}, None),
    ):
        add_pr(1, **over)
        assert reason(db, cfg, 1, now) == want, over


def test_an_open_review_request(db, cfg, add_pr, add_run, now):
    ask = {"by": "carol", "reviewer": "dan", "human": True, "open": True}
    ask["at"] = "2026-11-26T12:00:01Z"
    assigner.set_reviewer(db, cfg, "dan", inherit_assignments=True, actor="a")
    add_pr(1)
    add_run(1)
    for over, want in (
        ({}, "review requested from dan at 2026-11-26T12:00:01Z"),
        ({"at": "2026-11-26T12:00:00Z"}, None),
        ({"open": False}, None),
        ({"human": False}, None),
        ({"reviewer": "zed"}, None),
        ({"reviewer": "alice"}, None),
    ):
        add_pr(1, requests=[ask | over])
        assert reason(db, cfg, 1, now) == want, over
    # A stored request with no `open` is open.
    del ask["open"]
    add_pr(1, requests=[ask])
    assert reason(db, cfg, 1, now)
    assert assigner.reviewer(db, cfg, "dan")["active"] == 0
    # Dan gives up the PR after the request. A later request counts again.
    a = assigner.assign(db, cfg, "o/r", 1, "dan", "dan", now)
    assigner.return_pr(db, cfg, a, "dan", now)
    assert reason(db, cfg, 1, now) is None
    add_pr(1, requests=[ask | {"at": store.ts(now + timedelta(seconds=1))}])
    assert reason(db, cfg, 1, now + timedelta(seconds=2))


def test_an_approval_with_write_access(db, cfg, add_pr, add_run, now):
    approved = {"by": "ALICE", "at": "2026-12-12T00:00:00Z", "state": "APPROVED", "head": "old"}
    later = approved | {"at": "2026-12-13T00:00:00Z"}
    held = "approved by alice at 2026-12-12T00:00:00Z"
    add_pr(1)
    add_run(1)
    for over, want in (
        ({"reviews": [approved]}, held),
        ({"reviews": [approved, later | {"state": "COMMENTED"}]}, held),
        ({"reviews": [approved, later | {"state": "DISMISSED"}]}, None),
        ({"reviews": [approved | {"by": "zed"}]}, None),
        ({"reviews": [approved], "author": "alice"}, None),
    ):
        add_pr(1, **over)
        assert reason(db, cfg, 1, now) == want, over


def test_new_commits_after_changes_requested(db, cfg, add_pr, add_run, now):
    review = {"by": "alice", "at": "2026-12-12T00:00:00Z", "state": "CHANGES_REQUESTED"}
    waits = "waits on its author: changes requested by alice at "
    add_pr(1)
    add_run(1)
    for head, committed_at, want in (
        ("old", "2026-12-14T12:00:00Z", None),
        ("old", "2026-12-14T12:00:01Z", waits),
        ("old", None, waits),
        ("h", "2026-12-11T00:00:00Z", waits),
        (None, "2026-12-14T12:00:00Z", waits),
    ):
        add_pr(1, reviews=[review | {"head": head}], committed_at=committed_at)
        assert reason(db, cfg, 1, now) == (want and want + review["at"]), (head, committed_at)
    # The wait starts at the review if it is after the commits.
    late = review | {"head": "old", "at": "2026-12-17T00:00:00Z"}
    add_pr(1, reviews=[late], committed_at="2026-12-13T00:00:00Z")
    assert reason(db, cfg, 1, now) == waits + late["at"]
    assigner.set_settings(db, {"new_commits_days": 0}, "alice")
    assert reason(db, cfg, 1, now) is None


def test_ranks_gives_the_rank_of_each_pr(db, cfg, add_pr):
    for n, (author, day, draft) in enumerate(
        [("bob", 3, 0), ("Bob", 1, 0), ("bob", 2, 1), ("bob", 3, 0), ("ann", 2, 0)], 1
    ):
        add_pr(n, author=author, ready_at=f"2026-12-0{day}T00:00:00Z", draft=draft)
    prs = store.open_prs(db, cfg)
    ranks = assigner.ranks(prs, {})
    assert ranks == {(p["repo"], p["number"]): assigner.rank(db, p) for p in prs}
    assert list(ranks.values()).count(1) == 2


def test_needs_look(db, cfg, add_pr, add_run, now):
    add_pr(1, title="Injected")
    add_run(1, injection=True)
    add_pr(2, head_sha="new")
    for _ in range(3):
        add_run(2, status="failed", head="new")
    add_pr(3)
    for _ in range(3):
        add_run(3, status="failed")
    add_run(3)
    add_pr(4, state="closed")
    add_run(4, injection=True)
    add_pr(5)
    add_run(5, status="failed")
    add_pr(7, head_sha="new")
    add_run(7, injection=True)
    add_pr(6)
    for error in ("interrupted", "cli: exit 1", "cli: timeout"):
        run = add_run(6, status="failed")
        db.execute("UPDATE run SET error = ? WHERE id = ?", (error, run["id"]))
    # The runs started 36 hours before `now`: the CLI errors of PR 6 no longer count.
    assert assigner.needs_look(db, cfg, now) == [
        {
            "repo": "o/r",
            "number": 1,
            "title": "Injected",
            "url": "https://github.com/o/r/pull/1",
            "kind": "injection",
            "run_id": 1,
            "text": "ignore the rules",
        },
        {
            "repo": "o/r",
            "number": 2,
            "title": "PR 2",
            "url": "https://github.com/o/r/pull/2",
            "kind": "failures",
            "run_id": 4,
            "text": "boom",
        },
    ]
    # Within `store.FAILURE_HOURS` of their start, the CLI errors of PR 6 count.
    within = datetime(2026, 12, 16, 23, tzinfo=UTC)
    assert [i["number"] for i in assigner.needs_look(db, cfg, within)] == [1, 2, 6]
