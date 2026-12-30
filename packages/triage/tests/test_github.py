import json

import httpx
import pytest

from conftest import WRITES, FakeClient, set_writes
from triage import assigner, claude, github
from triage_mcp.github import GraphQLError


def page(nodes, more=True, cursor="c"):
    info = {"hasNextPage": more, "endCursor": cursor}
    return {"repository": {"pullRequests": {"pageInfo": info, "nodes": nodes}}}


def test_open_prs_reads_each_page():
    a = {"id": "PR_1", "number": 1, "isDraft": False, "updatedAt": "u"}
    b = {"id": "PR_2", "number": 2, "isDraft": True, "updatedAt": "u"}
    client = FakeClient(page([a], cursor="c1"), page([b], more=False))
    assert github.open_prs(client, "o/r") == [a, b]
    assert [v["after"] for _, v in client.calls] == [None, "c1"]


def test_labels_reads_each_page():
    def labels(nodes, more, cursor="c"):
        info = {"hasNextPage": more, "endCursor": cursor}
        return {"repository": {"labels": {"pageInfo": info, "nodes": nodes}}}

    a, b = {"name": "bug", "color": "d73a4a"}, {"name": "docs", "color": "0075ca"}
    client = FakeClient(labels([a], True, "c1"), labels([b], False))
    assert github.labels(client, "o/r") == [a, b]
    assert client.calls == [
        (github.LABELS, {"owner": "o", "name": "r", "after": None}),
        (github.LABELS, {"owner": "o", "name": "r", "after": "c1"}),
    ]


def files(paths, more, cursor="c"):
    nodes = [{"path": p, "additions": 1, "deletions": 0} for p in paths]
    return {"pageInfo": {"hasNextPage": more, "endCursor": cursor}, "nodes": nodes}


def answer(pr):
    return {"repository": {"pullRequest": pr}}


def test_pr_facts_reads_each_page_of_files():
    client = FakeClient(
        answer({"number": 1, "files": files(["a"], True, "c1")}),
        answer({"files": files(["b"], True, "c2")}),
        answer({"files": files(["c"], False)}),
    )
    pr = github.pr_facts(client, "o/r", 1)
    assert [f["path"] for f in pr["files"]["nodes"]] == ["a", "b", "c"]
    assert [v.get("after") for _, v in client.calls] == [None, "c1", "c2"]
    assert github.pr_facts(FakeClient(answer(None)), "o/r", 1) is None
    assert github.pr_facts(FakeClient(answer({"files": None})), "o/r", 1) == {"files": None}


def test_prs_facts_reads_many_prs_in_one_request():
    nodes = [
        {"number": 1, "files": files(["a"], False)},
        None,
        {"number": 3, "files": files(["b"], True, "c1")},
    ]
    client = FakeClient({"nodes": nodes}, answer({"files": files(["c"], False)}))
    out = github.prs_facts(client, "o/r", ["PR_1", "PR_2", "PR_3"])
    # A PR that does not exist is None. A PR with more files gets its next pages.
    assert out[1] is None
    assert [[f["path"] for f in pr["files"]["nodes"]] for pr in (out[0], out[2])] == [
        ["a"],
        ["b", "c"],
    ]
    assert client.calls == [
        (github.FACTS_BY_ID, {"ids": ["PR_1", "PR_2", "PR_3"]}),
        (github.FILES, {"owner": "o", "name": "r", "number": 3, "after": "c1"}),
    ]


def test_pr_state_and_viewer():
    def state(value):
        return {"repository": {"pullRequest": value and {"state": value}}}

    client = FakeClient(state("MERGED"), state("CLOSED"), state(None))
    assert [github.pr_state(client, "o/r", 1) for _ in range(3)] == ["merged", "closed", "closed"]
    client = FakeClient({"nodes": [{"state": "MERGED"}, None, {"state": "OPEN"}]})
    assert github.pr_states(client, ["a", "b", "c"]) == ["merged", "closed", "open"]
    assert client.calls == [(github.STATES, {"ids": ["a", "b", "c"]})]
    assert github.viewer(FakeClient({"viewer": {"login": "bot"}})) == "bot"


def test_merged_counts():
    client = FakeClient({"c0": {"issueCount": 4}, "c2": {"issueCount": 0}})
    # A login goes into a search query, so it must be a plain login.
    assert github.merged_counts(client, "o/r", ["alice", "a repo:x/y", "Bob-2"]) == [4, None, 0]
    # The query text is fixed. Each unused search is off.
    assert client.calls == [
        (
            github.COUNTS,
            {
                "q0": "repo:o/r is:pr is:merged author:alice",
                "u0": True,
                "q2": "repo:o/r is:pr is:merged author:Bob-2",
                "u2": True,
            },
        )
    ]
    assert github.COUNTS.count("search(") == github.COUNT_BATCH
    client = FakeClient()
    assert github.merged_counts(client, "o/r", ["a b"]) == [None]
    assert client.calls == []
    with pytest.raises(ValueError):
        github.merged_counts(client, "o/r", ["a"] * (github.COUNT_BATCH + 1))


def labels_page(**nodes):
    """The answer of `github.LABELS` with these labels, by node id."""
    page = {"pageInfo": {"hasNextPage": False}, "nodes": []}
    page["nodes"] = [{"id": i, "name": name} for i, name in nodes.items()]
    return {"repository": {"labels": page}}


def writer(token="write-token", status=200):
    """A `Writer` whose HTTP is fake, and the list of its requests: the token and the body."""
    out, sent = github.Writer(token and (lambda: token)), []

    def answer(request):
        sent.append((request.headers["authorization"], json.loads(request.content)))
        body = {"node_id": "NEW"} if request.url.path.endswith("/labels") else {"data": {"x": 1}}
        return httpx.Response(status, json=body)

    out.http = httpx.Client(transport=httpx.MockTransport(answer))
    return out, sent


def test_add_labels(cfg, db):
    set_writes(db, cfg, "write_labels")
    hub, sent = writer()
    client = FakeClient(labels_page(L0="A", L2="c"))
    # Labels compare by `label_key`: `A` of the repository is `a`.
    hub.add_labels(db, client, "o/r", "PR_1", {"a": "A.", "b": "B.", "c": "C."})
    # The read of the labels goes through the client that can only read.
    [(query, _)] = client.calls
    assert query == github.LABELS and "mutation" not in query
    # The label that the repository does not have is made first.
    [(first, new), (second, body)] = sent
    assert first == second == "bearer write-token"
    assert new == {"name": "b", "description": "B.", "color": github.LABEL_COLOR}
    assert body["query"].startswith("mutation")
    assert body["variables"] == {"id": "PR_1", "labels": ["L0", "NEW", "L2"]}
    hub.add_labels(db, FakeClient(), "o/r", "PR_1", {})
    assert len(sent) == 2


def test_remove_labels(cfg, db):
    set_writes(db, cfg)
    hub, sent = writer()
    with pytest.raises(RuntimeError, match="write_labels is off"):
        hub.remove_labels(db, "PR_1", ["A"])
    set_writes(db, cfg, "write_labels")
    hub.remove_labels(db, "PR_1", [])
    assert sent == []
    hub.remove_labels(db, "PR_1", ["A"])
    [(_, body)] = sent
    assert "removeLabelsFromLabelable" in body["query"]
    assert body["variables"] == {"id": "PR_1", "labels": ["A"]}


def test_a_label_that_github_refuses_adds_none(cfg, db):
    set_writes(db, cfg, "write_labels")
    hub, sent = writer(status=422)
    with pytest.raises(httpx.HTTPStatusError):
        hub.add_labels(db, FakeClient(labels_page()), "o/r", "PR_1", {"a": "A."})
    # Only the request that creates the label went out.
    assert [body.get("name") for _, body in sent] == ["a"]


def test_describe_label_sets_only_the_description(cfg, db):
    set_writes(db, cfg, "write_label_descriptions")
    hub, sent = writer()
    hub.describe_label(db, "L0", "Text.")
    [(_, body)] = sent
    assert "updateLabel(input: { id: $id, description: $description })" in body["query"]
    assert body["variables"] == {"id": "L0", "description": "Text."}


def test_the_writer_makes_no_token_while_the_setting_is_off(cfg, db):
    hub, sent = writer()
    asked = []
    hub.token = lambda: asked.append("token") or "write-token"
    writes = {
        "write_labels": lambda hub: hub.add_labels(
            db, FakeClient(labels_page()), "o/r", "PR_1", {"a": "A."}
        ),
        "write_label_descriptions": lambda hub: hub.describe_label(db, "L0", "Text."),
    }
    assert set(writes) == set(WRITES)
    for setting, write in writes.items():
        # The other setting does not turn this write on.
        set_writes(db, cfg, *(set(WRITES) - {setting}))
        with pytest.raises(RuntimeError, match=f"{setting} is off"):
            write(hub)
    assert asked == sent == []
    set_writes(db, cfg, *WRITES)
    for write in writes.values():
        write(hub)
    assert len(asked) == len(sent) == 3
    # With no GitHub App, the settings have no effect.
    hub, sent = writer(None)
    for setting, write in writes.items():
        with pytest.raises(RuntimeError, match=f"{setting} is off"):
            write(hub)
    assert sent == []


def test_set_check(cfg, db):
    assigner.init(db, cfg)
    asked, sent = [], []
    hub = github.Writer(lambda: asked.append("token") or "write-token")

    def answer(request):
        sent.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"id": 7})

    hub.http = httpx.Client(transport=httpx.MockTransport(answer))
    url = "https://triage.test/pr/o/r/1"
    assigner.set_settings(db, {"write_checks": 0}, "eve")
    with pytest.raises(RuntimeError, match="write_checks is off"):
        hub.set_check(db, "o/r", "abc", None, "Line", url)
    assert asked == sent == []
    assigner.set_settings(db, {"write_checks": 1}, "eve")
    assert hub.set_check(db, "o/r", "abc", None, "Line", url) == 7
    assert hub.set_check(db, "o/r", "abc", 7, "Other", url) == 7
    (new, path, body), (change, changed_path, other) = sent
    assert (new, path) == ("POST", "/repos/o/r/check-runs")
    assert (change, changed_path) == ("PATCH", "/repos/o/r/check-runs/7")
    assert (body.pop("name"), body.pop("head_sha")) == ("wgpu triage", "abc")
    # It is never red, yellow or green.
    for x, line in ((body, "Line"), (other, "Other")):
        assert (x["status"], x["conclusion"], x["details_url"]) == ("completed", "neutral", url)
        assert x["output"]["title"] == line and url in x["output"]["summary"]


def test_the_writer_makes_no_token_while_the_switch_of_the_person_is_off(cfg, db):
    set_writes(db, cfg, *WRITES)
    # The settings and the switch of another person do not turn the write on.
    assigner.set_reviewer(db, cfg, "Dan", apply_to_github=True, actor="eve")
    changes = [
        assigner.Change("o/r", 1, "eve", kind, add, added=True)
        for kind in github.Writer.PERSON
        for add in (True, False)
    ]
    hub, sent = writer()
    asked = []
    hub.token = lambda: asked.append("token") or "write-token"
    for change in changes:
        with pytest.raises(RuntimeError, match="apply_to_github of eve is off"):
            hub.set_person(db, change)
    assigner.set_reviewer(db, cfg, "eve", apply_to_github=True, actor="eve")
    hub.token = None
    for change in changes:
        with pytest.raises(RuntimeError, match="apply_to_github of eve is off"):
            hub.set_person(db, change)
    assert asked == sent == []


def test_the_client_refuses_a_mutation_and_stops():
    client = github.Client(lambda: "read-token")
    client.http = None
    with pytest.raises(ValueError, match="cannot write"):
        client.run("mutation { x }")
    claude.STOP.set()
    with pytest.raises(claude.Stopped):
        github.viewer(client)


def test_pr_labels():
    nodes = {"nodes": [{"id": "A", "name": "a"}, {"id": "B", "name": "b"}]}

    def event(at, kind, login, label):
        return {"createdAt": at, "actor": {"__typename": kind, "login": login}, "label": label}

    a, b, c, d = ({"name": x} for x in "abcd")
    added = [event("1", "Bot", "app", a), event("2", "Bot", "app", b), event("3", "User", "x", b)]
    # The app removed `d` last, and others `c` and `e`.
    removals = [event("4", "User", "x", c), event("5", "User", "x", c)]
    removals += [event("6", "User", "x", d), event("7", "Bot", "app", d)]
    removals.append({"createdAt": "8", "actor": None, "label": {"name": "e"}})
    node = {"labels": nodes, "labeled": {"nodes": added}, "unlabeled": {"nodes": removals}}
    viewer = {"viewer": {"login": "app[bot]"}}
    client = FakeClient(viewer | {"node": node}, viewer | {"node": None})
    assert github.pr_labels(client, "PR_1") == (
        [{"id": "A", "name": "a", "own": True}, {"id": "B", "name": "b", "own": False}],
        [{"name": "c", "at": "5"}, {"name": "e", "at": "8"}],
    )
    assert github.pr_labels(client, "PR_1") == ([], [])
    assert client.calls[0] == (github.PR_LABELS, {"id": "PR_1"})
    assert "mutation" not in github.PR_LABELS


def test_pull_request_reads_each_page_of_checks():
    def rollup(oid, names, more):
        page = {"pageInfo": {"hasNextPage": more, "endCursor": f"after-{names[-1]}"}}
        nodes = [{"__typename": "StatusContext", "context": n, "state": "SUCCESS"} for n in names]
        commit = {
            "oid": oid,
            "statusCheckRollup": {"state": "SUCCESS", "contexts": page | {"nodes": nodes}},
        }
        return {"commits": {"nodes": [{"commit": commit}]}}

    first = answer({"number": 1} | rollup("h", ["a", "b"], True))
    client = FakeClient(first, answer(rollup("h", ["c"], True)), answer(rollup("h", ["d"], False)))
    pr = github.pull_request(client, "o/r", 1)
    contexts = pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]
    assert [n["context"] for n in contexts["nodes"]] == ["a", "b", "c", "d"]
    assert [v.get("after") for _, v in client.calls] == [None, "after-b", "after-c"]
    client = FakeClient(
        answer({"number": 1} | rollup("h", ["a"], True)), answer(rollup("x", ["b"], False))
    )
    with pytest.raises(GraphQLError):
        github.pull_request(client, "o/r", 1)
    assert github.pull_request(FakeClient(answer(None)), "o/r", 1) is None


def test_referenced_reads_each_repository_in_one_request():
    issue = {"__typename": "Issue", "title": "A", "issueState": "CLOSED"}
    pr = {"__typename": "PullRequest", "title": "B", "prState": "OPEN", "isDraft": True}
    client = FakeClient(
        {"repository": {"i0": issue, "i1": None, "i2": pr}},
        {"repository": {"i0": issue}},
    )
    refs = [("o/r", 3), ("o/r", 4), ("o/s", 1), ("o/r", 5)]
    assert github.referenced(client, refs) == [
        {"repo": "o/r", "number": 3, "kind": "issue", "state": "closed", "title": "A"},
        {"repo": "o/s", "number": 1, "kind": "issue", "state": "closed", "title": "A"},
        {"repo": "o/r", "number": 5, "kind": "pr", "state": "open", "draft": True, "title": "B"},
    ]
    [(query, first), (_, second)] = client.calls
    assert first == {"owner": "o", "name": "r", "n0": 3, "n1": 4, "n2": 5}
    assert second == {"owner": "o", "name": "s", "n0": 1}
    assert "i2: issueOrPullRequest(number: $n2)" in query and "mutation" not in query
