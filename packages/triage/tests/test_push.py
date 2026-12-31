"""Tests of the push: the assignments of the database against a fake GitHub."""

import json
import threading
from datetime import timedelta

import httpx
import pytest

from conftest import HEAD, NOW, SLUG, add_pr, add_run, output_value
from triage import activity, assigner, claude, github, push, store
from triage.config import Reviewer
from triage.web import views


class Hub:
    """GitHub with the PRs of `people`, for the reads and the writes. `sent` has each write.

    It refuses a login of `refused` with a 422, drops one of `dropped`, and answers a write of a PR
    of `broken` with that status.
    """

    KINDS = {"assignees": "assignee", "requested_reviewers": "review_request"}

    def __init__(self):
        self.people = {}
        # The logins that a person set, not the bot, by kind.
        self.by_person = {"assignee": set(), "review_request": set()}
        self.state, self.draft = "OPEN", False
        self.sent, self.reads, self.tokens = [], [], 0
        self.refused, self.dropped, self.broken = set(), set(), {}
        self.writer = github.Writer(self.token)
        self.writer.http = httpx.Client(transport=httpx.MockTransport(self.write))

    def token(self) -> str:
        self.tokens += 1
        return "write-token"

    def of(self, number: int) -> dict[str, set]:
        return self.people.setdefault(number, {"assignee": set(), "review_request": set()})

    def run(self, query, owner, name, number):
        assert query == github.PEOPLE and f"{owner}/{name}" == SLUG
        self.reads.append(number)
        now = self.of(number)
        asked = [{"requestedReviewer": {"login": x}} for x in now["review_request"]]

        def events(kind):
            bot, person = {"__typename": "Bot"}, {"__typename": "User"}
            # Each value has an event of the bot, then those of a person.
            nodes = [{"actor": bot, "user": {"login": x}} for x in now[kind]]
            nodes += [{"actor": person, "user": {"login": x}} for x in self.by_person[kind]]
            return {"nodes": [*nodes, {"actor": None, "user": None}]}

        pr = {
            "state": self.state,
            "isDraft": self.draft,
            "assignees": {"nodes": [{"login": x} for x in now["assignee"]]},
            # A team and a deleted reviewer.
            "reviewRequests": {
                "nodes": [*asked, {"requestedReviewer": {}}, {"requestedReviewer": None}]
            },
            "assigned": events("assignee"),
            "requested": events("review_request"),
        }
        return {"repository": {"pullRequest": pr}}

    def write(self, request):
        assert request.headers["authorization"] == "bearer write-token"
        *repo, _, number, path = request.url.path.split("/")
        assert repo == ["", "repos", *SLUG.split("/")]
        kind, now = self.KINDS[path], self.of(int(number))
        [login] = json.loads(request.content)["assignees" if kind == "assignee" else "reviewers"]
        self.sent.append((int(number), request.method, kind, login))
        if int(number) in self.broken:
            return httpx.Response(self.broken[int(number)])
        if login in self.refused:
            return httpx.Response(422, json={"message": "no"})
        if login not in self.dropped:
            (now[kind].add if request.method == "POST" else now[kind].discard)(login)
        answer = {
            "assignees": [{"login": x} for x in now["assignee"]],
            "requested_reviewers": [{"login": x} for x in now["review_request"]],
        }
        return httpx.Response(200, json=answer)


@pytest.fixture
def clock(monkeypatch):
    """The time of `store.now`, which each call of `clock()` moves by a minute and returns."""
    now = [NOW]

    def tick():
        now[0] += timedelta(minutes=1)
        return now[0]

    monkeypatch.setattr(store, "now", lambda: now[0])
    return tick


@pytest.fixture
def hub(cfg, db, clock):
    """The fake GitHub. The switches of `eve` and `bob` are on, and that of `Dan` is off. No
    reviewer is paused."""
    cfg.reviewers.append(Reviewer("bob", 3))
    assigner.init(db, cfg)
    db.execute("UPDATE reviewer SET paused = 0")
    for login in ("eve", "bob"):
        assigner.set_reviewer(db, cfg, login, queue_limit=9, apply_to_github=True, actor="eve")
    return Hub()


@pytest.fixture
def go(cfg, db, hub, clock):
    """Push, and return the writes of this push."""

    def go():
        clock()
        before = len(hub.sent)
        push.push(db, cfg, hub, hub.writer)
        return hub.sent[before:]

    return go


@pytest.fixture
def assign(cfg, db, clock):
    """Assign a PR to a login by hand. Return the id of the assignment."""
    return lambda login, number=1: assigner.assign(db, cfg, SLUG, number, login, "eve", clock())


def both(method: str, login: str, number: int = 1) -> list[tuple]:
    """The writes of the assignee and of the review request of one person."""
    return [(number, method, kind, login) for kind in ("assignee", "review_request")]


def rows(db) -> list[tuple]:
    query = "SELECT reviewer, kind, added FROM on_github ORDER BY number, reviewer, kind"
    return [tuple(r) for r in db.execute(query)]


def facts(db, number=1, **values) -> None:
    """Change the facts of a PR."""
    for key, value in values.items():
        value = value if isinstance(value, int | str) else json.dumps(value)
        db.execute(f"UPDATE pr SET {key} = ? WHERE number = ?", (value, number))


def review(by, at):
    return {"by": by, "at": store.ts(at), "state": "COMMENTED", "head": "h"}


def request(reviewer, at, human=True):
    return {"by": "x", "reviewer": reviewer, "at": store.ts(at), "human": human}


def test_an_assignment_gets_both_and_a_give_back_takes_them_away(cfg, db, hub, go, assign, clock):
    add_pr(db)
    a = assign("eve")
    assert go() == both("POST", "eve")
    assert rows(db) == [("eve", "assignee", 1), ("eve", "review_request", 1)]
    # Nothing to do: no read and no token.
    done = len(hub.reads), hub.tokens
    assert go() == [] and (len(hub.reads), hub.tokens) == done
    assigner.return_pr(db, cfg, a, "eve", clock())
    assert go() == both("DELETE", "eve") and rows(db) == []


def test_a_move_changes_the_people(cfg, db, hub, go, assign, clock):
    add_pr(db)
    a = assign("eve")
    go()
    assigner.move(db, cfg, a, "bob", "eve", clock())
    assert sorted(go()) == sorted(both("DELETE", "eve") + both("POST", "bob"))
    assert hub.people[1] == {"assignee": {"bob"}, "review_request": {"bob"}}


def test_a_switch_that_is_off_writes_nothing(cfg, db, hub, go, assign, clock):
    add_pr(db)
    a = assign("Dan")
    assert go() == [] and hub.reads == []
    a = assigner.move(db, cfg, a, "bob", "eve", clock())
    assert go() == both("POST", "bob")
    assigner.set_reviewer(db, cfg, "bob", apply_to_github=False, actor="eve")
    done = len(hub.reads), hub.tokens
    assigner.return_pr(db, cfg, a, "eve", clock())
    # Also no removal. The rows stay, and the switch takes the values away later.
    assert go() == [] and len(rows(db)) == 2 and (len(hub.reads), hub.tokens) == done
    assigner.set_reviewer(db, cfg, "bob", apply_to_github=True, actor="eve")
    assert go() == both("DELETE", "bob") and rows(db) == []


def test_no_github_app_makes_no_push(cfg, db, hub, assign):
    add_pr(db)
    assign("eve")
    push.push(db, cfg, hub, github.Writer(None))
    assert hub.reads == [] and rows(db) == []


def test_the_bot_removes_only_what_it_added(cfg, db, hub, go, assign, clock):
    add_pr(db)
    hub.of(1)["assignee"] = {"EVE"}
    hub.of(1)["review_request"] = {"zed"}
    a = assign("eve")
    assert go() == [(1, "POST", "review_request", "eve")]
    assert rows(db) == [("eve", "assignee", 0), ("eve", "review_request", 1)]
    assigner.return_pr(db, cfg, a, "eve", clock())
    assert go() == [(1, "DELETE", "review_request", "eve")] and rows(db) == []
    assert hub.people[1] == {"assignee": {"EVE"}, "review_request": {"zed"}}


def test_a_human_removal_is_not_undone(cfg, db, hub, go, assign, clock):
    add_pr(db)
    a = assign("eve")
    go()
    hub.people.clear()
    assert go() == [] and len(rows(db)) == 2
    # There is nothing to remove later.
    assigner.return_pr(db, cfg, a, "eve", clock())
    assert go() == [] and rows(db) == []


def test_a_person_who_sets_it_again_owns_it(cfg, db, hub, go, assign, clock):
    add_pr(db)
    a = assign("eve")
    go()
    # Only GitHub knows it: the facts of the database can be older.
    hub.by_person = {"assignee": {"Eve"}, "review_request": {"Eve"}}
    assigner.return_pr(db, cfg, a, "eve", clock())
    assert go() == [] and rows(db) == []
    assert hub.people[1] == {"assignee": {"eve"}, "review_request": {"eve"}}


def test_a_human_assignment_gets_no_write(cfg, db, hub, go, clock):
    assigner.set_reviewer(db, cfg, "eve", inherit_assignments=True, actor="eve")
    assignee = {"login": "eve", "by": "x", "at": store.ts(NOW), "human": True}
    add_pr(db, assignees=json.dumps([assignee]))
    assigner.sync(db, cfg, clock())
    assert [r["source"] for r in assigner.queue(db, "eve")] == ["human"]
    assert go() == [] and hub.reads == []


@pytest.mark.parametrize(
    ("source", "inherit"), [("human", True), ("manual", True), ("manual", False)]
)
def test_a_reviewer_who_gives_up_a_pr_is_no_longer_an_assignee(
    cfg, db, hub, go, assign, clock, source, inherit
):
    """A person made eve and Dan assignees, and eve gives up the PR."""
    assigner.set_reviewer(db, cfg, "eve", inherit_assignments=inherit, actor="eve")
    eve = {"login": "eve", "by": "x", "at": store.ts(NOW), "human": True}
    add_pr(db, assignees=json.dumps([eve, eve | {"login": "Dan"}]))
    hub.people[1] = {"assignee": {"eve", "Dan"}, "review_request": {"eve"}}
    hub.by_person = {"assignee": {"eve", "Dan"}, "review_request": {"eve"}}
    if source == "manual":
        assign("eve")
    assigner.sync(db, cfg, clock())
    [a] = assigner.queue(db, "eve")
    assert a["source"] == source and go() == []
    assigner.return_pr(db, cfg, a["id"], "eve", clock())
    assert go() == ([(1, "DELETE", "assignee", "eve")] if inherit else [])
    assert go() == [] and rows(db) == []
    # An assignee that is there again, but not of a person, is not hers to give up.
    hub.people[1]["assignee"].add("eve")
    facts(db, assignees=[eve | {"human": False}])
    assert go() == []
    # Eve takes the PR again: she stays an assignee.
    facts(db, assignees=[eve])
    b = assigner.assign(db, cfg, SLUG, 1, "eve", "eve", clock())
    assert (1, "DELETE", "assignee", "eve") not in go()
    assigner.return_pr(db, cfg, b, "eve", clock())
    go()
    # A person assigns eve again: the bot does not touch it.
    hub.people[1]["assignee"].add("eve")
    facts(db, assignees=[eve | {"at": store.ts(clock())}])
    assert go() == []


def test_a_review_ends_the_request_and_a_new_one_starts_it_again(cfg, db, hub, go, assign, clock):
    add_pr(db)
    assign("eve")
    go()
    # GitHub ends the request at the review.
    hub.people[1]["review_request"].clear()
    facts(db, reviews=[review("eve", clock())])
    assigner.sync(db, cfg, clock())
    assert go() == [] and rows(db) == [("eve", "assignee", 1)]
    # A person asks again: the bot does not own that request.
    hub.people[1]["review_request"].add("eve")
    facts(db, requests=[request("eve", clock())])
    assigner.sync(db, cfg, clock())
    assert go() == [] and rows(db) == [("eve", "assignee", 1), ("eve", "review_request", 0)]


def test_a_request_of_the_bot_brings_nothing_back(cfg, db, hub, go, assign, clock):
    add_pr(db)
    assign("eve")
    facts(db, reviews=[review("eve", clock())])
    assigner.sync(db, cfg, clock())
    facts(db, requests=[request("eve", clock(), human=False)])
    assigner.sync(db, cfg, clock())
    assert [r["state"] for r in assigner.queue(db, "eve")] == ["reviewed"]
    assert go() == [(1, "POST", "assignee", "eve")]


def test_keep_makes_no_new_request(cfg, db, hub, go, assign, clock):
    add_pr(db)
    a = assign("eve")
    go()
    facts(db, reviews=[review("bob", clock())], seen_at=store.ts(NOW))
    assigner.sync(db, cfg, clock())
    # `eve` reviews, which ends her request, and presses "Keep" before the next facts refresh.
    own = review("eve", clock())
    hub.people[1]["review_request"].clear()
    assigner.keep(db, a, "eve", clock())
    # The review puts the PR on the queue of `bob` too.
    assert go() == [(1, "POST", "assignee", "bob")]
    facts(db, reviews=[review("bob", NOW), own])
    assigner.sync(db, cfg, clock())
    assert [r["state"] for r in assigner.queue(db, "eve")] == ["reviewed"]
    assert go() == [] and rows(db) == [("bob", "assignee", 1), ("eve", "assignee", 1)]


def test_the_progress_of_a_push(cfg, db, hub, go):
    for n in (1, 2):
        add_pr(db, n)
    with activity.loop("Push"):
        go()
        [loop] = activity.loops()
    assert (loop.done, loop.total) == (2, 2)


def test_a_change_during_a_push_counts(cfg, db, hub, go, assign, clock):
    add_pr(db)
    add_pr(db, 2)
    assign("eve")
    b = assign("eve", 2)
    read = hub.run

    def run(query, **variables):
        if variables["number"] == 1:
            assigner.return_pr(db, cfg, b, "eve", clock())
        return read(query, **variables)

    hub.run = run
    assert go() == both("POST", "eve") and hub.reads == [1]


def test_a_reviewer_who_left_the_config_gets_only_removals(cfg, db, hub, go, assign):
    add_pr(db)
    add_pr(db, 2)
    assign("bob")
    go()
    assign("bob", 2)
    cfg.reviewers = [r for r in cfg.reviewers if r.login != "bob"]
    assert go() == []
    assigner.sync(db, cfg, store.now())
    assert go() == both("DELETE", "bob") and rows(db) == []


def test_no_request_while_someone_else_reviewed_the_pr(cfg, db, hub, go, assign):
    add_pr(db)
    a = assign("eve")
    db.execute("UPDATE assignment SET other_reviewer = 'bob' WHERE id = ?", (a,))
    assert go() == [(1, "POST", "assignee", "eve")]


def test_a_draft_gets_no_addition(cfg, db, hub, go, assign, clock):
    for n in (1, 2):
        add_pr(db, n)
    a = assign("eve")
    go()
    assign("bob", 2)
    # The facts can be older than GitHub.
    hub.draft = True
    assert go() == []
    for n in (1, 2):
        facts(db, n, draft=1)
    reads = len(hub.reads)
    assert go() == [] and len(hub.reads) == reads
    assigner.return_pr(db, cfg, a, "eve", clock())
    assert go() == both("DELETE", "eve")
    hub.draft = False
    facts(db, 2, draft=0)
    assert go() == both("POST", "bob", 2)


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_a_pr_that_is_not_open_gets_no_write(cfg, db, hub, go, assign, state):
    add_pr(db)
    assign("eve")
    go()
    db.execute("DELETE FROM assignment")
    hub.state = state
    assert go() == [] and len(rows(db)) == 2
    facts(db, state=state.lower())
    reads = len(hub.reads)
    assert go() == [] and len(hub.reads) == reads and len(rows(db)) == 2


@pytest.mark.parametrize("how", ["refused", "dropped"])
def test_a_refusal_is_logged_once(cfg, db, hub, go, assign, clock, caplog, how):
    add_pr(db)
    a = assign("eve")
    getattr(hub, how).add("eve")
    assert go() == both("POST", "eve")
    assert rows(db) == [("eve", "assignee", 0), ("eve", "review_request", 0)]
    assert caplog.text.count("GitHub refused to add") == 2
    assert go() == []
    assigner.return_pr(db, cfg, a, "eve", clock())
    assert go() == [] and rows(db) == []


def test_an_error_of_one_pr_is_tried_again(cfg, db, hub, go, assign, caplog):
    for n in (1, 2):
        add_pr(db, n)
        assign("eve", n)
    hub.broken = {1: 500}
    # The first write of PR 1 fails once, and PR 2 gets its writes.
    assert go() == [(1, "POST", "assignee", "eve"), *both("POST", "eve", 2)]
    assert "o/r#1: assignment write failed" in caplog.text
    hub.broken = {}
    assert go() == both("POST", "eve")


def test_an_error_that_is_not_of_one_pr_stops_the_push(cfg, db, hub, go, assign):
    for n in (1, 2):
        add_pr(db, n)
        assign("eve", n)
    hub.broken = {1: 403}
    with pytest.raises(httpx.HTTPStatusError):
        go()
    assert hub.reads == [1] and rows(db) == []


def test_the_writer_reads_the_switch_just_before_each_write(cfg, db, hub, go, assign, caplog):
    add_pr(db)
    assign("eve")
    write = hub.write

    def off(request):
        assigner.set_reviewer(db, cfg, "eve", apply_to_github=False, actor="eve")
        return write(request)

    hub.writer.http = httpx.Client(transport=httpx.MockTransport(off))
    # The switch goes off during the first write.
    assert go() == [(1, "POST", "assignee", "eve")] and hub.tokens == 1
    assert "apply_to_github of eve is off" in caplog.text


def test_the_stop_ends_a_push(cfg, db, hub, assign):
    add_pr(db)
    assign("eve")
    claude.STOP.set()
    with pytest.raises(claude.Stopped):
        push.push(db, cfg, github.Client(lambda: "read-token"), hub.writer)
    assert hub.sent == []


class Checks:
    """The check runs on GitHub: `sent` has each write as (ID, or None for a new one; commit; line).
    A write of a PR of `broken` fails with that status."""

    def __init__(self):
        self.sent, self.broken = [], {}

    def on(self, db, setting):
        return assigner.settings(db)[setting] == 1

    def set_check(self, db, slug, head, check, line, url):
        number = int(url.removeprefix(f"https://triage.test/pr/{SLUG}/"))
        if status := self.broken.get(number):
            request = httpx.Request("POST", github.API)
            httpx.Response(status, request=request).raise_for_status()
        self.sent.append((check, head, line))
        return check or len(self.sent)


@pytest.fixture
def checks(cfg, db, monkeypatch):
    """Push the check runs, and return the writes of this push. `checks.hub` is the GitHub."""
    monkeypatch.setattr(push, "CHECK_PAUSE", 0)
    assigner.init(db, cfg)
    assigner.set_settings(db, {"write_checks": 1}, "eve")
    hub = Checks()

    def checks(wake=False):
        before, event = len(hub.sent), threading.Event()
        if wake:
            event.set()
        push.push_checks(db, cfg, hub, event)
        return hub.sent[before:]

    checks.hub = hub
    return checks


def add_review(db, number=1, **over) -> None:
    """Add a run whose findings are public, if `over` has no injection verdict."""
    add_run(db, number, schema='{"blocking": 0}', output=json.dumps(output_value(**over)))


def test_a_check_run_follows_the_state_of_the_pr(cfg, db, clock, checks):
    add_pr(db)
    queued = "AI review: position 1 in the queue, starts soon"
    assert checks() == [(None, HEAD, queued)]
    run = add_run(db, status="running")
    assert checks() == [(1, HEAD, "AI review in progress")]
    db.execute("DELETE FROM run WHERE id = ?", (run,))
    add_review(db)
    review = "AI review: no findings"
    assert checks() == [(1, HEAD, f"Waiting for a reviewer · {review}")]
    assert checks() == []
    assigner.assign(db, cfg, SLUG, 1, "eve", "eve", clock())
    assert checks() == [(1, HEAD, f"Waiting for review by eve · {review}")]
    # A new commit needs a new check run, also for the same line.
    facts(db, head_sha="new")
    line = "Waiting for review by eve · AI review of an older commit: no findings"
    assert checks() == [(None, "new", line)]
    facts(db, draft=1)
    draft = "Draft: ready the PR to enter the review queue"
    assert checks() == [(5, "new", draft)]
    facts(db, head_sha="newer")
    assert checks() == [(None, "newer", draft)]
    facts(db, draft=0, state="closed")
    assert checks() == []


def test_a_check_run_counts_a_finding_with_a_suggestion(db, checks):
    add_pr(db)
    place = {"path": "a.rs", "start_line": None, "line": 1, "suggestion": "x"}
    said = {"title": "T", "text": "T", "blocking": True, "confidence": "low"}
    add_review(db, findings=[place | said])
    assert checks() == [(None, HEAD, "Waiting for a reviewer · AI review: 1 possible problem")]


def test_the_check_runs_follow_the_run_queue(db, checks):
    assigner.set_settings(db, {"max_concurrent_runs": 1}, "eve")
    for n in (1, 2, 3):
        add_pr(db, n, ready_at=f"2026-12-0{n}T00:00:00Z")
    line = "AI review: position {} in the queue, starts {}"
    first = [line.format(1, "soon"), line.format(2, "in about 5 min")]
    third = line.format(3, "in about 10 min")
    assert sorted(x[2] for x in checks()) == [*first, third]
    run = add_run(db, 1, status="running")
    assert sorted(x[2] for x in checks()) == ["AI review in progress", *first]
    # The end of a run changes no other line: the next start does.
    db.execute("DELETE FROM run WHERE id = ?", (run,))
    add_review(db, 1)
    assert [x[2] for x in checks()] == ["Waiting for a reviewer · AI review: no findings"]
    assert checks() == []


def test_a_check_run_loses_its_text_with_the_public_result(db, checks):
    add_pr(db)
    add_review(db)
    checks()
    add_review(db, injection={"verdict": True, "quote": "q"})
    assert checks() == [(1, HEAD, views.NO_REVIEW)]


def test_an_error_of_a_check_run(cfg, db, checks, caplog):
    for n in (1, 2):
        add_pr(db, n)
        add_review(db, n)
    checks.hub.broken = {1: 422}
    assert len(checks()) == 1 and "#1: check run write failed" in caplog.text
    checks.hub.broken = {}
    assert len(checks()) == 1
    # After an error of a change, the next push makes a new check run.
    assigner.assign(db, cfg, SLUG, 2, "eve", "eve", store.now())
    checks.hub.broken = {2: 404}
    assert checks() == []
    checks.hub.broken = {}
    [(check, _, _)] = checks()
    assert check is None
    # A limit of GitHub ends the push.
    facts(db, 1, head_sha="new")
    checks.hub.broken = {1: 403}
    with pytest.raises(httpx.HTTPStatusError):
        checks()


def test_a_check_run_needs_the_setting(db, checks):
    add_pr(db)
    add_review(db)
    assigner.set_settings(db, {"write_checks": 0}, "eve")
    assert checks() == []


def test_a_wake_ends_the_push_of_the_check_runs_after_a_write(db, checks):
    for n in (1, 2):
        add_pr(db, n)
    assert [len(checks(wake=True)) for _ in range(3)] == [1, 1, 0]


def test_a_stop_ends_the_push_of_the_check_runs(db, checks):
    for n in (1, 2):
        add_pr(db, n)
        add_review(db, n)
    claude.STOP.set()
    with pytest.raises(claude.Stopped):
        checks()
    assert len(checks.hub.sent) == 1
