from datetime import timedelta

from conftest import NOW, SLUG, add_pr, add_run, add_usage
from triage import assigner, run_queue


def places(db, cfg) -> list[tuple]:
    """The number, the position and the minutes of each place."""
    found = run_queue.places(db, cfg, NOW)
    assert all(p["running"] == (p["position"] is None) for p in found.values())
    return [(n, p["position"], p["minutes"]) for (_, n), p in found.items()]


def test_places(cfg, db):
    assigner.init(db, cfg)
    assigner.set_settings(db, {"max_concurrent_runs": 1}, "eve")
    for n in range(1, 6):
        add_pr(db, n, ready_at=f"2026-12-0{n}T00:00:00Z")
    assert places(db, cfg) == [(1, 1, 0), (2, 2, 5), (3, 3, 10), (4, 4, 15), (5, 5, 20)]
    # A request goes next.
    add_run(db, 1, status="running")
    assigner.request_run(db, cfg, SLUG, 5, "eve", NOW)
    assert places(db, cfg) == [(1, None, None), (5, 1, 0), (2, 2, 5), (3, 3, 10), (4, 4, 15)]
    assigner.set_settings(db, {"max_concurrent_runs": 2}, "eve")
    assert places(db, cfg) == [(1, None, None), (5, 1, 0), (2, 2, 0), (3, 3, 5), (4, 4, 5)]
    # A push during its run gives the PR no second place.
    db.execute("UPDATE pr SET head_sha = 'new' WHERE number = 1")
    assert places(db, cfg)[0] == (1, None, None) and len(places(db, cfg)) == 5


def test_a_hold_leaves_the_position_and_no_time(cfg, db):
    assigner.init(db, cfg)
    add_pr(db)
    add_usage(db, session=100)
    assert places(db, cfg) == [(1, 1, None)]
    add_usage(db)
    assert places(db, cfg) == [(1, 1, 0)]
    # The runs of the last day leave one more.
    add_pr(db, 2, ready_at="2026-12-16T00:00:00Z")
    add_pr(db, 3)
    add_run(db, 3)
    assigner.set_settings(db, {"max_runs_per_day": 2, "max_concurrent_runs": 1}, "eve")
    assert [x[2] for x in places(db, cfg)] == [0, None]


def test_a_prompt_run_has_a_place_only_while_it_runs(cfg, db):
    assigner.init(db, cfg)
    add_pr(db)
    add_run(db, prompt_version=None, started=NOW - timedelta(days=2))
    add_usage(db)
    assert places(db, cfg) == []
    add_run(db, status="running", trigger="prompt")
    assert places(db, cfg) == [(1, None, None)]
