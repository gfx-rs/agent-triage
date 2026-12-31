"""Tests of the posts of findings: `triage.posting`, and `push.push_posts` with a fake GitHub."""

import contextlib
import json

import httpx
import pytest

from conftest import HEAD, NOW, SLUG, add_pr, add_run, commit, output_value
from conftest import git as git_cmd
from triage import assigner, facts, git, github, posting, push, store
from triage_mcp.github import GraphQLError

ALICE = 42
URL = f"https://github.com/{SLUG}/pull/1"


def finding(title="Lost", **over) -> dict:
    return {
        "path": "a.rs",
        "start_line": None,
        "line": 2,
        "title": title,
        "text": "It fails.",
        "suggestion": None,
        "blocking": True,
        "confidence": "high",
    } | over


def review(db, *findings, number=1, head=HEAD, **over) -> int:
    """Add an `ok` run with these findings."""
    values = {"schema": '{"blocking": 0}', "head": head} | over
    values.setdefault("output", json.dumps(output_value(findings=list(findings))))
    return add_run(db, number, **values)


@pytest.fixture
def on(cfg, db):
    """The tables, and a PR of `alice`."""
    assigner.init(db, cfg)
    add_pr(db, author_id=ALICE)


def pr_of(db, number=1):
    return db.execute("SELECT * FROM pr WHERE number = ?", (number,)).fetchone()


def press(db, run, texts, actor="eve", user_id=1, maintainer=True, number=1):
    """Press the button."""
    who = {"user_id": user_id, "maintainer": maintainer, "repos": [SLUG]}
    posting.queue(db, pr_of(db, number), run, texts, actor, NOW, **who)


def posts(db) -> list[tuple]:
    return [tuple(r) for r in db.execute("SELECT actor, status, error FROM post ORDER BY id")]


def posted(db) -> list[tuple]:
    query = "SELECT post_id, n, origin, text, state FROM post_finding ORDER BY post_id, n"
    return [tuple(r) for r in db.execute(query)]


# Markdown


@pytest.mark.parametrize(
    ("text", "markdown"),
    [
        ("The `loop` of `a_b` fails. See #12.", "The `loop` of `a_b` fails. See #12."),
        ("@alice and a@b.c", "@&#8203;alice and a@&#8203;b.c"),
        ("<img src=x> &lt;", r"\<img src=x> \&lt;"),
        ("![x](http://e.x)", r"![x\](http:&#8203;//e.x)"),
        ("[x]: https://e.x", r"[x\]: https:&#8203;//e.x"),
        ("at WWW.e.x", "at WWW&#8203;.e.x"),
        ("*a* _b_ ~~c~~ a|b", r"\*a\* \_b\_ \~\~c\~\~ a|b"),
        ("wgpu::bug::X", "wgpu::&#8203;bug::X"),
        ("$x$", "<span>$</span>x<span>$</span>"),
        (r"\`@x`", r"\\`@x`"),
        ("a ` @x", r"a \` @&#8203;x"),
        ("``@x``", r"\``@x`\`"),
        ("# a", r"\# a"),
        ("- a", r"\- a"),
        ("1. a", r"1\. a"),
        ("a\n\n# b", "a # b"),
        ("---", r"\---"),
        ("==", r"\=="),
        ("> a", r"\> a"),
        ("* * *", r"\* * \*"),
        # Another issue than one of this repository or of the config, and a commit.
        (f"{SLUG}#1 and #2", f"{SLUG}#1 and #2"),
        (f"x{SLUG}#1", f"x{SLUG}#&#8203;1"),
        ("x/y#1 y#1 GH-1", "x/y#&#8203;1 y#&#8203;1 GH-&#8203;1"),
        ("at 0a1b2c3d", "at 0a1b2c&#8203;3d"),
        # Usual text about code stays easy to read.
        ("Vec<T>", r"Vec\<T>"),
        ("a_b_c and _d", r"a_b_c and \_d"),
        ("x < y && z", "x < y && z"),
        ("#[cfg(test)]", "#[cfg(test)]"),
        ("*const T", r"\*const T"),
        ("a * b -> !", "a * b -> !"),
        ("wgpu::Device::new", "wgpu::Device::new"),
        ("u32::MAX is 4294967295", "u32::MAX is 4294967295"),
        ("-1", "-1"),
    ],
)
def test_model_text_has_no_effect_on_github_but_code(text, markdown):
    assert posting.escape(text, [SLUG]) == markdown


def test_the_text_of_a_finding_has_paragraphs_lists_and_code_blocks():
    text = "It *fails*:\n\n\n```WGSL\nfn f() {\n\n  @x `y`\n}\n```\nIn"
    text += "\n  - `a` and @b\n* # c\n1. d\n==="
    assert posting.prose(text) == (
        "It \\*fails\\*:\n\n```wgsl\nfn f() {\n\n  @x `y`\n}\n```\n\nIn\n\n- `a` and @&#8203;b\n"
        "- \\# c\n\n1\\. d\n\\==="
    )
    # A block that GitHub does more with than color it, one in another, and one with no end.
    assert posting.prose("```suggestion\nx\n```") == "```\nx\n```"
    assert posting.prose("````\n```\n````") == "````\n```\n````"
    assert posting.prose("```c\nx") == "```c\nx\n```"


def test_the_comment_of_a_finding():
    f = finding("`a` *fails*", suggestion="let s = `x`;\n```\n", start_line=1)
    text = "**`a` \\*fails\\***\n\nIt fails.\n\n````suggestion\nlet s = `x`;\n```\n````"
    assert posting.markdown(f) == text
    footer = "\n\n<sub>Major · High confidence</sub>"
    assert posting.comment(f, None) == text + footer
    # A maintainer writes what they want, but the footer stays.
    assert posting.comment(f, "@bob <b>") == "@bob <b>" + footer
    minor = finding("", blocking=False, confidence="medium", suggestion="")
    text = "It fails.\n\n```suggestion\n```\n\n<sub>Minor · Medium confidence</sub>"
    assert posting.comment(minor, None) == text
    # A finding of an old run.
    old = {k: finding()[k] for k in ("path", "line", "title", "text", "blocking")}
    assert posting.comment(old, None) == "**Lost**\n\nIt fails.\n\n<sub>Major</sub>"


def test_a_finding_in_the_text_of_the_review():
    f = finding(path="a_[b].rs", start_line=1, suggestion="x")
    body = posting.in_body(f, None, "https://e.x")
    assert body.startswith("`a_[b].rs:1-2`\n\n**Lost**")
    # A suggestion works only on a line.
    assert "\n\n```\nx\n```\n\n" in body and "```suggestion" not in body
    assert posting.in_body(f, "A\n````suggestion\nx\n````", None).startswith(
        "`a_[b].rs:1-2`\n\nA\n````\nx\n````\n\n<sub>"
    )
    # A path is one code span, also with one in it.
    for path, place in (("a_b.rs", "[`a_b.rs:2`](https://e.x)"), ("a`]: b`", "``a`]: b`:2``")):
        assert posting.in_body(finding(path=path), None, "https://e.x").startswith(place + "\n\n")
    assert posting.in_body(finding(path=None, line=None), None, None).startswith("**Lost**")


# The button


def test_a_maintainer_posts_and_edits(db, on):
    run = review(db, finding("a"), finding("b"), finding("c"))
    press(db, run, {0: posting.markdown(finding("a")).replace("\n", "\r\n") + "\n", 2: "Other @x"})
    # The text of the finding is no edit.
    assert posts(db) == [("eve", "waiting", None)]
    assert posted(db) == [
        (1, 0, f"{run}/0", None, "open"),
        (1, 2, f"{run}/2", "Other @x", "open"),
    ]
    audit = db.execute("SELECT actor, kind, subject, new, reason FROM audit ORDER BY id DESC")
    new = json.dumps({"run": run, "findings": [0, 2], "edited": [2]})
    assert tuple(audit.fetchone()) == ("eve", "post", f"{SLUG}#1", new, None)
    with pytest.raises(ValueError, match="posted already"):
        press(db, run, {0: None, 1: None})
    for texts in ({}, {3: None}, {-1: None}):
        with pytest.raises(ValueError, match="Select"):
            press(db, run, texts)
    for text, match in ((" \n", "needs a text"), ("x" * 40_001, "too long")):
        with pytest.raises(ValueError, match=match):
            press(db, run, {1: text})
    assert len(posts(db)) == 1
    # A post that failed can go again.
    db.execute("UPDATE post SET status = 'failed'")
    press(db, run, {0: None})
    assert len(posts(db)) == 2


def test_an_author_posts_only_on_an_own_pr_and_sends_no_text(db, on):
    add_pr(db, 2, author="alice", author_id=7)
    add_pr(db, 3, author="alice", author_id=None)
    runs = {n: review(db, finding("a"), number=n) for n in (1, 2, 3)}
    alice = {"actor": "alice", "maintainer": False}
    # The login does not count, only the account.
    for number, user_id in ((1, 7), (1, None), (2, ALICE), (3, ALICE), (3, None)):
        with pytest.raises(PermissionError):
            press(db, runs[number], {0: None}, user_id=user_id, number=number, **alice)
    # Also not a text that is equal to the one of the finding.
    for text in ("Mine", posting.markdown(finding("a")), ""):
        with pytest.raises(ValueError, match="Only a maintainer"):
            press(db, runs[1], {0: text}, user_id=ALICE, **alice)
    assert posts(db) == []
    press(db, runs[1], {0: None}, user_id=ALICE, **alice)
    assert posts(db) == [("alice", "waiting", None)]
    reason = db.execute("SELECT reason FROM audit ORDER BY id DESC").fetchone()[0]
    assert reason == f"account {ALICE}"


def test_only_findings_of_the_public_review_of_an_open_pr_can_be_posted(db, on):
    old = review(db, finding())
    run = review(db, finding())

    def refused(run, match):
        with pytest.raises(ValueError, match=match):
            press(db, run, {0: None})

    refused(old, "another review")
    for change, match in (("state = 'merged'", "not open"), ("draft = 1", "a draft")):
        db.execute(f"UPDATE pr SET {change}")
        refused(run, match)
        db.execute("UPDATE pr SET state = 'open', draft = 0")
    # An injection verdict looks like any other review.
    injection = {"verdict": True, "quote": "q"}
    hidden = json.dumps(output_value(findings=[finding()], injection=injection))
    refused(review(db, output=hidden), "another review")
    refused(review(db, finding(), schema="{}"), "another review")
    assert posts(db) == []


# The end of a run


def ended(db, run, earlier=None, write=True):
    with store.write(db):
        posting.run_ended(db, run, earlier or {}, write)


def test_an_automatic_post_follows_the_setting_and_the_choice(db, on):
    def count(**over):
        db.execute("DELETE FROM post_finding")
        db.execute("DELETE FROM post")
        ended(db, review(db, finding("a"), finding("b", blocking=False)), **over)
        return len(posts(db)), len(posted(db))

    def choose(value):
        posting.set_choice(db, ALICE, "alice", value, "alice", own=True)

    none, all_ = (0, 0), (1, 2)
    assert count() == none
    choose(True)
    assert count() == all_ and posts(db) == [(None, "waiting", None)]
    assert count(write=False) == none
    choose(None)
    assigner.set_settings(db, {"auto_reviews": 1}, "eve")
    assert count() == all_
    choose(False)
    assert count() == none
    choose(None)
    for change in ("draft = 1", "state = 'closed'", "head_sha = 'new'", "author_id = NULL"):
        before = dict(pr_of(db))
        db.execute(f"UPDATE pr SET {change}")
        assert count() == none, change
        key = change.split(" ")[0]
        db.execute(f"UPDATE pr SET {key} = ?", (before[key],))
    db.execute("UPDATE pr SET author_class = 'bot'")
    assert count() == none
    query = "SELECT subject, old, new, reason FROM audit WHERE kind = 'author' ORDER BY id"
    rows = [tuple(r) for r in db.execute(query)]
    assert rows[0] == ("alice", None, "true", f"account {ALICE}") and len(rows) == 4


def test_a_run_with_no_public_findings_posts_nothing(db, on):
    assigner.set_settings(db, {"auto_reviews": 1}, "eve")
    injection = {"verdict": True, "quote": "q"}
    ended(
        db, review(db, output=json.dumps(output_value(findings=[finding()], injection=injection)))
    )
    ended(db, review(db, finding(), schema="{}"))
    ended(db, review(db))
    assert posts(db) == []


def test_a_later_run_posts_only_what_is_not_there_and_marks_what_is_fixed(db, on):
    assigner.set_settings(db, {"auto_reviews": 1}, "eve")
    first = review(db, finding("a"), finding("b"))
    ended(db, first)
    db.execute("UPDATE post SET status = 'posted'")
    a, b = f"{first}/0", f"{first}/1"
    second = first + 1
    new = f"{second}/1"
    run = review(db, finding("b"), finding("c"), origins=json.dumps([b, new]))
    ended(db, run, {a: True, b: False})
    db.execute("UPDATE post SET status = 'posted'")
    assert posted(db) == [
        (1, 0, a, None, "fixed"),
        (1, 1, b, None, "open"),
        (2, 1, new, None, "open"),
    ]
    # The problem is back before the bot resolved the comment.
    ended(db, review(db, finding("a"), origins=json.dumps([a])), {a: False})
    assert posted(db)[0][-1] == "open" and len(posts(db)) == 2
    db.execute("UPDATE post_finding SET state = 'done'")
    ended(db, review(db), {a: False})
    assert {p[-1] for p in posted(db)} == {"done"}


def test_a_run_replaces_the_automatic_post_that_waits(db, on):
    assigner.set_settings(db, {"auto_reviews": 1}, "eve")
    first = review(db, finding("a"), finding("b"))
    ended(db, first)
    a = f"{first}/0"
    ended(db, review(db, finding("a"), origins=json.dumps([a])), {a: False})
    assert [(p[2], p[4]) for p in posted(db)] == [(a, "open")]


def test_a_run_for_a_new_prompt_posts_nothing(db, on):
    assigner.set_settings(db, {"auto_reviews": 1}, "eve")
    first = review(db, finding("a"), trigger="prompt")
    ended(db, first)
    assert posts(db) == []
    # The next other run posts its findings.
    ended(db, review(db, finding("a"), origins=json.dumps([f"{first}/0"])))
    assert len(posts(db)) == 1


# The push


class Hub:
    """GitHub for the posts. `sent` has the body of each review, and `resolved` the comments.

    `answers` has a status or an error for each next request; with none, it is good.
    """

    def __init__(self):
        self.sent, self.resolved, self.answers = [], [], []
        self.late = False
        self.writer = github.Writer(lambda: "write-token")
        self.writer.http = httpx.Client(transport=httpx.MockTransport(self.write))

    def write(self, request):
        body = json.loads(request.content)
        if request.url.path == "/graphql":
            assert "minimizeComment" in body["query"] and "RESOLVED" in body["query"]
            self.resolved.append(body["variables"]["id"])
        else:
            assert request.url.path == f"/repos/{SLUG}/pulls/1/reviews"
            self.sent.append(body)
        answer = self.answers.pop(0) if self.answers else 200
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        if request.url.path == "/graphql":
            return httpx.Response(answer, json={"data": {"minimizeComment": {}}})
        n = len(self.sent)
        return httpx.Response(answer, json={"node_id": f"R{n}", "html_url": f"{URL}#r{n}"})

    def run(self, query, id):
        assert query == github.REVIEW_COMMENTS
        n = int(id[1:])
        nodes = [
            {"id": f"C{n}-{i}", "url": f"{URL}#c{n}-{i}", "path": c["path"], "body": c["body"]}
            for i, c in enumerate(self.sent[n - 1]["comments"])
        ]
        return {"node": {"comments": {"nodes": [] if self.late else nodes}}}


@pytest.fixture
def hub(cfg, db, on, work, monkeypatch):
    """The fake GitHub, and a mirror where `a.rs` has changes at line 2 and at line 20."""
    lines = [f"line {n}\n" for n in range(1, 31)]
    (work / "a.rs").write_text("".join(lines))
    base = commit(work, "base")
    lines[1] = lines[19] = "new\n"
    (work / "a.rs").write_text("".join(lines))
    head = commit(work, "head")
    git_cmd(work, "checkout", "-q", "trunk")
    monkeypatch.setattr(git, "mirror", lambda var, slug: work / ".git")
    monkeypatch.setattr(facts, "refresh_pr", lambda *args: True)
    db.execute("UPDATE pr SET head_sha = ?", (head,))
    hub = Hub()
    hub.commits = {"base_sha": base, "head": head}
    hub.push = lambda: push.push_posts(db, cfg, hub, hub.writer)
    return hub


def test_a_post_is_one_review_with_a_comment_for_each_finding_in_the_diff(db, hub):
    findings = [
        finding("one"),
        finding("range", start_line=1, line=3, suggestion="x"),
        finding("over two hunks", start_line=4, line=18, suggestion="x"),
        finding("outside", line=10, suggestion="x"),
        finding("other file", path="b.rs"),
        finding("no place", path=None, line=None),
    ]
    run = review(db, *findings, **hub.commits)
    press(db, run, dict.fromkeys(range(6)) | {0: "Mine"})
    hub.push()
    [sent] = hub.sent
    assert (sent["event"], sent["commit_id"]) == ("COMMENT", hub.commits["head"])
    one, two = sent["comments"]
    assert one.pop("body") == "Mine\n\n<sub>Major · High confidence</sub>"
    assert one == {"path": "a.rs", "line": 2, "side": "RIGHT"}
    assert "```suggestion\nx\n```" in two.pop("body")
    assert two == {
        "path": "a.rs",
        "line": 3,
        "side": "RIGHT",
        "start_line": 1,
        "start_side": "RIGHT",
    }
    first, *others = sent["body"].split(posting.SEPARATOR)
    sha = hub.commits["head"]
    assert first.startswith(
        "**🤖 Beep boop, I'm the wgpu review bot! I found 6 major things.**\n\n"
    )
    link = f"[Full review](https://triage.test/run/{run})"
    who = f"\n\n<sub>AI review of {sha[:10]}, edited and posted by eve · {link}</sub>"
    assert others[-1].endswith(who)
    places = [x.partition("\n")[0] for x in others]
    blob = f"https://github.com/{SLUG}/blob/{sha}"
    assert places == [
        f"[`a.rs:4-18`]({blob}/a.rs?plain=1#L4-L18)",
        f"[`a.rs:10`]({blob}/a.rs?plain=1#L10)",
        f"[`b.rs:2`]({blob}/b.rs?plain=1#L2)",
        "**no place**",
        "<sub>After you push, I'll take another look, at most once every 24 hours. I'll hide the"
        " comments you've fixed. Anything new I find goes on [the triage page]"
        f"(https://triage.test/pr/{SLUG}/1), and a maintainer decides if it gets posted here. If"
        " you'd rather have me post it right away, you can [turn on automatic reviews]"
        "(https://triage.test/contributor/alice).</sub>",
    ]
    assert "```suggestion" not in sent["body"]
    assert posts(db) == [("eve", "posted", None)]
    current = store.classification(db, SLUG, 1)
    urls = [p["url"] for p in posting.posts(db, current)]
    assert urls == [f"{URL}#c1-0", f"{URL}#c1-1", *[f"{URL}#r1"] * 4]
    # Nothing is left to do.
    hub.push()
    assert len(hub.sent) == 1


def test_an_automatic_post_names_no_person(db, hub):
    assigner.set_settings(db, {"auto_reviews": 1}, "eve")
    ended(db, review(db, finding(), **hub.commits))
    hub.push()
    link = "[turn it off](https://triage.test/contributor/alice)"
    body = hub.sent[0]["body"]
    assert f", posted automatically ({link}) · [Full review]" in body
    assert "at most once every 24 hours. " in body and "post anything new I find here." in body


def test_the_text_of_a_review():
    def text(*blocking: bool, automatic: bool = False, again: bool = False) -> str:
        after = posting.next_look(1, automatic, "https://e.x/pr", "https://e.x/me")
        found = dict(enumerate(blocking))
        run = {"id": 7, "head_sha": "0123456789abc"}
        return posting.review_text(run, found, {}, "posted by eve", after, "https://e.x", again)[0]

    last = "<sub>AI review of 0123456789, posted by eve · [Full review](https://e.x/run/7)</sub>"
    assert text(True, False, False) == (
        "**🤖 Beep boop, I'm the wgpu review bot! I found 3 things: 1 major, 2 minor.**\n\n"
        "Fix the ones that make sense to you. If one's wrong or not worth it, just say so and move"
        " on. A maintainer will still review this and has the final say.\n\n---\n\n"
        "<sub>After you push, I'll take another look, at most once every 1 hour. I'll hide the"
        " comments you've fixed. Anything new I find goes on [the triage page](https://e.x/pr), and"
        " a maintainer decides if it gets posted here. If you'd rather have me post it right away,"
        " you can [turn on automatic reviews](https://e.x/me).</sub>\n\n"
        f"{last}"
    )
    one = text(True, automatic=True)
    assert "I found 1 major thing.**\n\nFix it if it makes sense to you. If it's wrong or" in one
    assert "turn on" not in one
    hello = "**🤖 Beep boop, it's the wgpu review bot again! I found"
    assert text(False, False, again=True) == f"{hello} 2 more minor things.**\n\n---\n\n{last}"
    assert text(False, True, again=True).startswith(f"{hello} 2 more things: 1 major, 1 minor.**")


def test_a_second_review_is_short(db, hub):
    run = review(db, finding("one"), finding("two", line=3), **hub.commits)
    press(db, run, {0: None})
    hub.push()
    press(db, run, {1: None})
    hub.push()
    assert ["bot again! I found 1 more major thing" in x["body"] for x in hub.sent] == [False, True]


def test_lines_that_github_refuses_go_in_the_text(db, hub, caplog):
    press(db, review(db, finding(), **hub.commits), {0: None})
    refusal = {"message": "Unprocessable", "errors": ["Line could not be resolved"]}
    hub.answers = [httpx.Response(422, json=refusal)]
    hub.push()
    assert [len(x["comments"]) for x in hub.sent] == [1, 0]
    # The commit can be the reason too.
    assert ["commit_id" in x for x in hub.sent] == [True, False]
    assert "Unprocessable" in caplog.text and "could not be resolved" in caplog.text
    assert "**Lost**" in hub.sent[1]["body"] and "**Lost**" not in hub.sent[0]["body"]
    assert posts(db) == [("eve", "posted", None)]
    # Only once.
    press(db, review(db, finding(), **hub.commits), {0: None})
    hub.answers = [422, 422]
    hub.push()
    hub.push()
    assert len(hub.sent) == 4 and posts(db)[1] == (
        "eve",
        "failed",
        "GitHub refused the review (422).",
    )


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ReadTimeout("slow"),
        httpx.RemoteProtocolError("gone"),
        502,
        httpx.Response(502, headers={"retry-after": "5"}),
        httpx.Response(500, headers={"x-ratelimit-remaining": "0"}),
        "no json",
    ],
)
def test_a_post_with_no_answer_never_goes_out_again(db, hub, answer):
    press(db, review(db, finding(), **hub.commits), {0: None})
    hub.answers = [httpx.Response(200, text="{") if answer == "no json" else answer]
    with contextlib.suppress(httpx.TransportError):
        hub.push()
    for _ in range(2):
        hub.push()
    assert len(hub.sent) == 1 and posts(db) == [("eve", "failed", push.LOST)]


def test_a_post_that_a_stop_of_the_process_cut_never_goes_out_again(db, hub):
    press(db, review(db, finding(), **hub.commits), {0: None})
    db.execute("UPDATE post SET status = 'sending'")
    hub.push()
    assert hub.sent == [] and posts(db) == [("eve", "failed", push.LOST)]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ConnectError("down"),
        httpx.Response(429),
        httpx.Response(401),
        httpx.Response(403, headers={"retry-after": "60"}),
        httpx.Response(403, headers={"x-ratelimit-remaining": "0"}),
    ],
)
def test_a_post_that_did_not_reach_github_waits(db, hub, answer):
    press(db, review(db, finding(), **hub.commits), {0: None})
    hub.answers = [answer]
    with pytest.raises(httpx.HTTPError):
        hub.push()
    assert posts(db) == [("eve", "waiting", None)]
    hub.push()
    assert posts(db) == [("eve", "posted", None)]


def test_a_refused_post_fails(db, hub):
    press(db, review(db, finding(), **hub.commits), {0: None})
    hub.answers = [403]
    with pytest.raises(httpx.HTTPStatusError):
        hub.push()
    hub.push()
    assert posts(db) == [("eve", "failed", "GitHub refused the review (403).")]
    assert len(hub.sent) == 1


@pytest.mark.parametrize("answers", [[403], [422, 422]])
def test_a_later_run_posts_what_github_refused(db, hub, answers):
    assigner.set_settings(db, {"auto_reviews": 1}, "eve")
    first = review(db, finding(), **hub.commits)
    ended(db, first)
    hub.answers = answers
    with contextlib.suppress(httpx.HTTPStatusError):
        hub.push()
    assert posts(db) == []
    ended(db, review(db, finding(), origins=json.dumps([f"{first}/0"]), **hub.commits))
    hub.push()
    assert posts(db) == [(None, "posted", None)]


def test_a_post_that_a_run_deleted_does_not_go_out(db, hub, monkeypatch):
    press(db, review(db, finding(), **hub.commits), {0: None})
    patches = push._patches

    def delete(*args):
        posting.forget(db, [1])
        return patches(*args)

    monkeypatch.setattr(push, "_patches", delete)
    hub.push()
    assert hub.sent == []


def test_a_review_has_the_findings_that_fit(db, hub):
    findings = [finding(str(n), path="b.rs", text="x" * 2000) for n in range(40)]
    run = review(db, *findings, **hub.commits)
    press(db, run, dict.fromkeys(range(40)))
    hub.push()
    [sent] = hub.sent
    count = sent["body"].count("**\n\nxxx")
    assert 25 < count < 40 and len(sent["body"]) <= 65_536
    link = f"[Full review](https://triage.test/run/{run}) with {40 - count} more</sub>"
    assert f"I found {count} major things." in sent["body"] and sent["body"].endswith(link)
    # The others can go out in another post.
    assert len(posted(db)) == count
    press(db, run, dict.fromkeys(range(count, 40)))


def test_a_range_that_starts_above_the_diff_is_cut(db, hub):
    findings = [
        finding("cut", start_line=9, line=20),
        # Its lines are exact.
        finding("suggestion", start_line=9, line=20, suggestion="x"),
        finding("huge", line=2_000_000_000, start_line=1),
        finding("one line", start_line=12, line=17),
    ]
    press(db, review(db, *findings, **hub.commits), dict.fromkeys(range(4)))
    hub.push()
    places = [(c.get("start_line"), c["line"]) for c in hub.sent[0]["comments"]]
    assert places == [(17, 20), (None, 17)]


def test_the_comments_of_a_review_are_looked_for_one_day(db, hub):
    press(db, review(db, finding(), **hub.commits), {0: None})
    hub.late = True
    db.execute("UPDATE post SET at = ?", (store.ts(store.now()),))
    hub.push()
    assert db.execute("SELECT review_id FROM post").fetchone()[0] == "R1"
    db.execute("UPDATE post SET at = '2020-01-01T00:00:00Z'")
    hub.push()
    assert db.execute("SELECT review_id FROM post").fetchone()[0] is None


def test_a_post_looks_at_the_pr_again_before_it_goes_out(db, hub, monkeypatch):
    assigner.set_settings(db, {"auto_reviews": 1}, "eve")

    def push_after(change):
        """Queue a post of a person and an automatic one, and push after `change` of the PR."""
        db.execute("DELETE FROM post_finding")
        db.execute("DELETE FROM post")
        before = dict(pr_of(db))
        run = review(db, finding("a"), finding("b"), **hub.commits)
        press(db, run, {0: None})
        ended(db, run)
        assert len(posts(db)) == 2
        monkeypatch.setattr(facts, "refresh_pr", lambda *args: change() is None)
        hub.push()
        for key in ("state", "draft", "head_sha"):
            db.execute(f"UPDATE pr SET {key} = ?", (before[key],))
        return posts(db)

    def pr(sql):
        return lambda: db.execute(f"UPDATE pr SET {sql}") and None

    # An automatic post goes, so that the next run can post its findings.
    assert push_after(pr("state = 'closed'")) == [("eve", "failed", "The PR is not open.")]
    assert push_after(pr("draft = 1")) == [("eve", "failed", "The PR is a draft.")]
    newer = [("eve", "failed", "The PR has another review.")]
    assert push_after(lambda: review(db, **hub.commits) and None) == newer
    assert push_after(lambda: False) == [("eve", "failed", "The PR does not exist.")]
    assert hub.sent == []
    # A person can post on a PR with a new commit.
    assert push_after(pr("head_sha = 'new'")) == [("eve", "posted", None)]
    off = [("eve", "posted", None)]
    choice = (db, ALICE, "alice", False, "alice", True)
    assert push_after(lambda: posting.set_choice(*choice)) == off
    assert len(hub.sent) == 2


def test_no_post_goes_out_with_no_github_app(db, hub, cfg):
    assigner.set_settings(db, {"auto_reviews": 1}, "eve")
    run = review(db, finding("a"), finding("b"), **hub.commits)
    press(db, run, {0: None})
    ended(db, run)
    db.execute("UPDATE post_finding SET state = 'fixed' WHERE n = 0")
    writer = github.Writer(None)
    push.push_posts(db, cfg, None, writer)
    # Also not later: nobody expects it then.
    db.execute("UPDATE post_finding SET state = 'open'")
    hub.push()
    failed = ("eve", "failed", "There is no GitHub App.")
    assert hub.sent == hub.resolved == [] and posts(db) == [failed]
    with pytest.raises(RuntimeError, match="no GitHub App"):
        writer.post_review(db, SLUG, 1, HEAD, "", [])
    with pytest.raises(RuntimeError, match="no GitHub App"):
        writer.resolve_comment(db, "C")


def test_the_comment_of_a_fixed_finding_is_resolved_once(db, hub, caplog):
    findings = [finding(x) for x in "abc"] + [finding("no place", path=None, line=None)]
    run = review(db, *findings, **hub.commits)
    press(db, run, dict.fromkeys(range(4)))
    db.execute("UPDATE post SET at = ?", (store.ts(store.now()),))
    hub.late = True
    hub.push()
    ended(db, run, {f"{run}/{n}": n != 1 for n in range(4)})
    # GitHub does not show the comments yet.
    hub.push()
    assert hub.resolved == []
    hub.late = False
    refusal = {"errors": [{"type": "FORBIDDEN", "message": "no"}]}
    hub.answers = [httpx.Response(200, json=refusal)]
    caplog.clear()
    for _ in range(3):
        hub.push()
    # A refusal is logged once and not tried again.
    assert hub.resolved == ["C1-0", "C1-2"]
    assert caplog.text.count("resolve of a comment failed") == 1
    assert GraphQLError.__name__ in caplog.text
    assert [p[-1] for p in posted(db)] == ["done", "open", "done", "done"]
    # The findings of the next run: the one that is still open.
    assert [f["title"] for f in store.last_findings(db, SLUG, 1, hub.commits["head"])] == ["b"]
