"""Tests of the web UI with a real SQLite file, hand-made rows and a fake GitHub."""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import threading
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import agent_docs.config
import agent_docs.fetch
import httpx
import jsonschema
import pytest
from markupsafe import Markup
from starlette.testclient import TestClient

from conftest import WRITES
from triage import activity, assigner, claude, daemon, facts, posting, service, store
from triage import github as github_api
from triage.config import Config, PathLabel, Repo, Reviewer, Tag, Web
from triage.web import api, auth, views
from triage.web import app as web
from triage.web.limits import Window

REPO = "o/r"
# Its name on the pages.
NAME = "r"
ENV = {"TRIAGE_SESSION_SECRET": "s" * 40, "TRIAGE_OAUTH_CLIENT_SECRET": "client-secret"}
TOKEN = "gho_user_token_value"
# Each model text and private field of the seed holds this marker.
MARK = "ZQXMARK"
DEFAULTS = {
    "queue_limit": 3,
    "dispatch_hour": 3,
    "expire_days": 0,
    "new_commits_days": 3,
    "share_maintainer": 6,
    "share_webgpu_bug": 2,
    "share_native_bug": 2,
    "share_webgpu_enhancement": 1,
    "share_native_enhancement": 1,
    "size_half": 400,
    "size_floor": 0,
    "author_floor": 0.5,
    "author_half": 3,
    "concurrency_half": 2,
    "wait_days": 14,
    "wait_cap": 3,
    "max_session_percent": 80,
    "max_weekly_percent": 90,
    "max_runs_per_day": 100,
    "prompt_runs_per_day": 50,
    "prompt_paused": 0,
    "max_concurrent_runs": 5,
    "retriage_hours": 24,
    "relabel_hours": 24,
    "write_labels": 0,
    "write_label_descriptions": 0,
    "write_checks": 0,
    "auto_reviews": 0,
}


@pytest.fixture(autouse=True)
def now(monkeypatch) -> datetime:
    """Fix the time that the app and the assigner read through `store.now`."""
    fixed = datetime(2026, 12, 17, 12, tzinfo=UTC)
    monkeypatch.setattr(store, "now", lambda: fixed)
    return fixed


class FakeGitHub:
    """The two OAuth calls. `login` is the login that `GET /user` gives, with its ID of `ids`."""

    def __init__(self):
        self.login = "alice"
        self.ids = {"alice": 1, "bob": 2, "dan": 3}
        self.calls = []
        self.fail = False

    def __call__(self, method, url, *, headers, data=None):
        self.calls.append((method, url, headers, data))
        if self.fail:
            raise httpx.ConnectError("down")
        if url == auth.TOKEN_URL:
            return {"access_token": TOKEN, "token_type": "bearer", "scope": ""}
        assert url == auth.USER_URL
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        return {"login": self.login, "id": self.ids.get(self.login.lower(), 99)}


@pytest.fixture
def cfg(tmp_path) -> Config:
    """Write reviewers `alice` and `Bob`, and `dan` with no write access."""
    tags = [
        Tag("crash", "A crash."),
        Tag("docs", "Docs."),
        Tag("type: bug", "A fix.", field="type.bug"),
        Tag("type: enhancement", "Not a fix.", field="type.enhancement"),
        Tag("impact: webgpu impls", "WebGPU.", field="webgpu.true"),
        Tag("impact: native", "Native.", field="webgpu.false"),
    ]
    return Config(
        root=tmp_path,
        repos=[Repo(REPO, tags=tags, path_labels=[PathLabel("area: core", ["core/**"])])],
        readable=[REPO],
        defaults=dict(DEFAULTS),
        web=Web("https://triage.test", "client-id"),
        reviewers=[
            Reviewer("alice", 1, timezone="UTC"),
            Reviewer("Bob", 2, timezone="Asia/Tokyo"),
            Reviewer("dan", 3, write=False),
        ],
    )


@pytest.fixture
def db(cfg):
    db = store.connect(store.path(cfg))
    store.init(db)
    assigner.init(db, cfg)
    db.execute("UPDATE reviewer SET paused = 0")
    yield db
    db.close()


@pytest.fixture
def github():
    return FakeGitHub()


def create_app(cfg, **options):
    """The app with no GitHub App."""
    options = {
        "can_write": False,
        "stop": threading.Event(),
    } | options
    return web.create_app(cfg, store.path(cfg), **options)


@pytest.fixture
def client(cfg, db, github, monkeypatch):
    """A client of the app, with high rate limits so that the tests do not reach them. The stream of
    `/changes` ends after its first event."""
    monkeypatch.setattr(web, "CHANGES_END", 0)
    cfg.web.public_per_ip_per_minute = cfg.web.login_per_ip_per_minute = 10_000
    app = create_app(cfg, env=ENV, http=github)
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def user(login) -> str:
    """The HTML of the `user` macro."""
    src = f"https://avatars.githubusercontent.com/{login}?s=64"
    return f'<span class="login"><img src="{src}" alt="" loading="lazy">{login}</span>'


def test_inherit_assignments(client, github, db, cfg):
    log_in(client, github, "bob")
    assignee = {"login": "bob", "by": "carol", "at": "2026-12-16T00:00:00Z", "human": True}
    add_pr(db, 1, assignees=[assignee])
    for path, name in (("/me", ""), ("/reviewers", "Bob.")):
        box = f'name="{name}inherit_assignments"'
        for value, count in (("1", 1), ("0", 0)):
            assert post(client, path, {f"{name}inherit_assignments": value}).json() == {"ok": True}
            assert len(assigner.queue(db, "Bob")) == count, (path, value)
            tag = client.get(path).text.split(box)[1].split(">")[0]
            assert ("checked" in tag) == bool(count), (path, value)
    assert "Bob does not inherit assignments" in client.get("/audit").text


def reviewer(login) -> str:
    """The HTML of a reviewer with the link to its queue."""
    return f'<a class="reviewer" href="/queue/{login}">{user(login)}</a>'


def avatar(login, status, tone="", mark="", new="", link=False, hide=False) -> str:
    """The HTML of the `review_avatar` macro."""
    text = f"{login}: {status}" + (", then new commits" if new else "")
    tag, href = ("a", f' href="/queue/{login}"') if link else ("span", "")
    tone = f" {tone}" if tone else ""
    img = f'<img src="https://avatars.githubusercontent.com/{login}?s=64" alt="" loading="lazy">'
    mark = f'<b aria-hidden="true">{mark}</b>' if mark else ""
    return (
        f'<{tag} class="review-avatar{tone}{" old" if new else ""}"{href} title="{text}"'
        f"{' aria-hidden="true"' if hide else ''}>"
        f'{img}<span class="unseen">{text}</span>{mark}</{tag}>'
    )


def person(login, status, tone="", mark="", new="", link=False) -> str:
    """The HTML of the `review_person` macro."""
    name = f'<a class="reviewer" href="/queue/{login}">{login}</a>' if link else login
    badge = f'<span class="badge{tone and " " + tone}">{status}</span>'
    badge += ' <span class="badge info">New commits</span>' if new else ""
    return f"{avatar(login, status, tone, mark, new, hide=True)} <b>{name}</b> {badge}"


def add_pr(db, number, **over):
    row = {
        "repo": REPO,
        "number": number,
        "node_id": f"PR_{number}",
        "title": f"PR {number}",
        "url": f"https://github.com/{REPO}/pull/{number}",
        "author": "carol",
        "author_class": "contributor",
        "author_merged": 3,
        "size": 400,
        "state": "open",
        "draft": 0,
        "ready_at": "2026-12-10T12:00:00Z",
        "head_sha": "h",
        "base_ref": "trunk",
        "labels": [],
        "assignees": [],
        "reviews": [],
        "requests": [],
        "files": [],
        "updated_at": "2026-12-10T12:00:00Z",
        "seen_at": "2026-12-17T12:00:00Z",
    } | over
    for k in ("labels", "assignees", "reviews", "requests", "files"):
        row[k] = json.dumps(row[k])
    db.execute(
        f"INSERT INTO pr ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )


def finding(**over) -> dict:
    return {
        "path": "src/a.rs",
        "start_line": None,
        "line": 1,
        "title": "Finding title",
        "text": "Finding text.",
        "suggestion": None,
        "blocking": True,
        "confidence": "high",
    } | over


def output(text: str = "", said: str | None = None, **over) -> dict:
    """A run output whose each free-text field holds a field name after `text`, or after `said`,
    if given, for a field that is public in a `described` run."""
    said = text if said is None else said
    return {
        "findings": [finding()],
        "injection": {"verdict": False, "quote": f"{text}quote"},
        "security": {"verdict": True, "confidence": "low", "reason": f"{text}security"},
        "related": [
            {
                "repo": REPO,
                "number": 9,
                "relation": "blocked_by",
                "confidence": "medium",
                "reason": f"{said}rel",
            }
        ],
        "authorship": {"value": "ai_written", "confidence": "low", "reason": f"{said}authorship"},
        "type": {"value": "bug", "confidence": "high", "reason": f"{said}type"},
        "webgpu": {"verdict": True, "confidence": "high", "reason": f"{said}webgpu"},
        "trivial": {"verdict": False, "confidence": "high", "reason": f"{said}trivial"},
        "serious_fix": {"verdict": False, "confidence": "high", "reason": f"{text}serious"},
        "tags": [
            {"label": "crash", "confidence": "medium", "reason": f"{said}tag"},
            {"label": f"{text}badtag", "confidence": "high", "reason": "r"},
        ],
        "drop": [{"label": "area: ci", "reason": f"{said}drop"}],
        "summary": f"{said}summary",
    } | over


def add_run(
    db,
    number,
    *,
    status="ok",
    out=None,
    text="",
    head="h",
    repo=REPO,
    labels=None,
    reviewed=True,
    described=False,
) -> int:
    """Insert a run whose each text column holds `text`, and two attempts.

    The schema of a run that is not `reviewed` has no `blocking`, and that of a run that is not
    `described` has no `authorship`.
    """
    fields = {"blocking": reviewed, "authorship": described}
    run_id = db.execute(
        "INSERT INTO run (repo, number, head_sha, base_sha, trigger, status, started_at,"
        " finished_at, model, effort, prompt_version, prompt_sha, system_prompt, input, schema,"
        " trees, docs, output, cuts, labels, cost_usd, error)"
        " VALUES (?, ?, ?, 'b', 'first', ?, '2026-12-16T00:00:00Z', '2026-12-16T00:05:00Z',"
        " 'model', 'medium', 1, 'abc', ?, ?, ?, ?, ?, ?, ?, ?, 0.5, ?)",
        (
            repo,
            number,
            head,
            status,
            f"{text}system prompt",
            json.dumps({"body": f"{text}input"}),
            json.dumps({"title": f"{text}schema"} | {k: 1 for k, v in fields.items() if v}),
            json.dumps({"base": f"{text}tree"}),
            json.dumps({"doc": f"{text}docver"}),
            json.dumps(out if out is not None else output(text)) if status == "ok" else None,
            json.dumps([f"{text}cut"]),
            json.dumps(
                {"applied": True, "withheld": False}
                | (labels or {"by_model": [f"{text}label"], "new": []})
            ),
            f"{text}error" if status == "failed" else None,
        ),
    ).lastrowid
    for n in (1, 2):
        db.execute(
            "INSERT INTO attempt (run_id, n, raw_output, errors, transcript, tool_calls, usage,"
            " cost_usd, duration_ms) VALUES (?, ?, ?, ?, ?, ?, ?, 0.25, 1000)",
            (
                run_id,
                n,
                json.dumps({"summary": f"{text}raw"}),
                json.dumps([f"{text}schema error"]),
                json.dumps(
                    [
                        {"kind": "text", "text": f"{text}note"},
                        {
                            "kind": "tool_use",
                            "id": "1",
                            "tool": "read_file",
                            "input": f"{text}toolinput",
                        },
                        {"kind": "tool_result", "id": "1", "text": f"{text}result", "error": True},
                    ]
                ),
                json.dumps(
                    [
                        {
                            "tool": "read_file",
                            "args": {"path": f"{text}arg"},
                            "chars": 10,
                            "items": [],
                            "error": f"{text}toolerror",
                        },
                        {"tool": "list_dir", "args": {}, "chars": 3, "items": []},
                    ]
                ),
                json.dumps({"input_tokens": 5}),
            ),
        )
    return run_id


def log_in(client, github, login="alice"):
    """Run the OAuth flow with the fake GitHub, and return the authorize URL query."""
    github.login = login
    r = client.get("/login", follow_redirects=False)
    assert r.status_code == 303
    query = parse_qs(urlparse(r.headers["location"]).query)
    r = client.get(
        "/auth/callback", params={"code": "c", "state": query["state"][0]}, follow_redirects=False
    )
    assert r.status_code == 303, r.text
    return query


def csrf(client) -> str:
    """The CSRF token of the session, from the `<meta>` of a page."""
    return re.search(r'<meta name="csrf" content="([^"]+)">', client.get("/").text).group(1)


def post(client, path: str, body: dict | None = None, token: str | None = None):
    """A POST as `static/app.js` sends it: a JSON body and the CSRF token in a header."""
    token = csrf(client) if token is None else token
    return client.post(path, json=body or {}, headers={"X-CSRF-Token": token})


def session(client) -> dict:
    """The data of the session cookie, which is signed but not encrypted."""
    value = client.cookies["session"]
    data = value.split(".")[0]
    return json.loads(base64.b64decode(data + "=" * (-len(data) % 4)))


def test_the_routes_for_all():
    assert {(m, p) for m, p, _, who in web.ROUTES if who == web.ALL} == {
        ("GET", "/"),
        ("GET", "/pr/{owner}/{name}/{number:int}"),
        ("GET", "/run/{id:int}"),
        ("GET", "/contributor/{login}"),
        ("GET", "/queues"),
        ("GET", "/healthz"),
        ("GET", "/login"),
        ("GET", "/auth/callback"),
        ("POST", "/logout"),
        ("POST", "/public-view/stop"),
    }
    assert {(m, p) for m, p, _, who in api.ROUTES if who == web.ALL} == {
        ("GET", "/api"),
        ("GET", "/api/openapi.json"),
        ("GET", "/api/prs"),
        ("GET", "/api/pr/{owner}/{name}/{number:int}"),
        ("GET", "/api/run/{id:int}"),
        ("GET", "/api/contributor/{login}"),
        ("GET", "/api/queues"),
    }


# The routes that need a browser, make a token, or have another path in the API.
NOT_IN_THE_API = {
    ("GET", "/"): "/api/prs",
    ("GET", "/healthz"): None,
    ("GET", "/login"): None,
    ("GET", "/auth/callback"): None,
    ("POST", "/logout"): None,
    ("POST", "/me/token"): None,
    ("POST", "/me/token/delete"): None,
    ("POST", "/public-view/start"): None,
    ("POST", "/public-view/stop"): None,
}


def test_each_route_is_in_the_api_with_the_same_access():
    found = {(m, p): who for m, p, _, who in api.ROUTES}
    for method, path, _, who in web.ROUTES:
        twin = NOT_IN_THE_API.get((method, path), f"/api{path}")
        assert twin is None or found.pop((method, twin)) == who, (method, path)
    assert set(found) == {("GET", "/api"), ("GET", "/api/openapi.json")}


def test_the_routes_for_each_account():
    assert {(m, p) for m, p, _, who in web.ROUTES if who == web.USER} == {
        ("POST", "/contributor/{login}/{owner}/{name}/order"),
        ("POST", "/contributor/{login}/{owner}/{name}/reset"),
        ("POST", "/contributor/{login}/reviews"),
        ("POST", "/pr/{owner}/{name}/{number:int}/post"),
    }
    assert {(m, p) for m, p, _, who in web.ROUTES if who == web.USER_READ} == {
        ("POST", "/pr/{owner}/{name}/{number:int}/post/preview"),
    }


def paths():
    """A path for each route, with the ids of the seed."""
    out = []
    for method, path, _, who in web.ROUTES + api.ROUTES:
        path = (
            path.replace("{owner}/{name}/{number:int}", f"{REPO}/1")
            .replace("{owner}/{name}", REPO)
            .replace("{id:int}", "1")
            .replace("{login}", "bob")
            .replace("{key}", "write_labels")
        )
        out.append((method, path, who))
    return out


def seed_private(db):
    """Rows with a marker in each text.

    PR 1 has a failed and an ok run that drops a path label, PR 2 an injection, PR 3 three failed
    runs. Also a dispatch, an assignment and an audit row.
    """
    add_pr(db, 1)
    add_run(db, 1, status="failed", text=MARK)
    labels = {"by_path": ["area: ci"], "by_model": ["crash"], "dropped": ["area: ci"], "new": []}
    add_run(db, 1, out=output(MARK, "The "), text=MARK, labels=labels, described=True)
    add_pr(db, 2)
    out = output(MARK, injection={"verdict": True, "quote": f"{MARK}injection"})
    add_run(db, 2, out=out, text=MARK, described=True)
    add_pr(db, 3)
    for _ in range(3):
        add_run(db, 3, status="failed", text=MARK)
    db.execute(
        "INSERT INTO dispatch (reviewer, actor, at, kind, seed, wanted, settings, write_free, pool,"
        " excluded, picks, skips) VALUES ('alice', 'alice', '2026-12-17T00:00:00Z', 'fill', 1, 1,"
        " '{}', '{}', '[]', ?, '[]', ?)",
        (
            json.dumps([{"repo": REPO, "number": 2, "reason": f"{MARK}excluded"}]),
            json.dumps([{"repo": REPO, "number": 1, "reason": f"{MARK}skip"}]),
        ),
    )
    db.execute(
        "INSERT INTO assignment (repo, number, reviewer, source, dispatch_id, state, created_at,"
        " active_since) VALUES (?, 1, 'Bob', 'dispatch', 1, 'active',"
        " '2026-12-16T00:00:00Z', '2026-12-16T00:00:00Z')",
        (REPO,),
    )
    db.execute(
        "INSERT INTO audit (at, actor, kind, subject, reason)"
        " VALUES ('x', 'alice', 'assignment', '1', ?)",
        (f"{MARK}audit",),
    )
    add_usage(db, plan=f"{MARK}plan")


def add_usage(db, read_at="2026-12-17T11:50:00Z", **over):
    """Insert the `usage` row: a session and a weekly window, and a cost."""
    window = {"resets_at": "2026-12-20T11:20:00Z", "pace_stage": None, "pace_summary": None}
    data = {
        "plan": "Claude Example",
        "updated_at": read_at,
        "windows": [
            window
            | {"key": "primary", "label": "Session", "used_percent": 5, "window_minutes": 300},
            window
            | {
                "key": "secondary",
                "label": "Weekly",
                "used_percent": 12.5,
                "window_minutes": 10080,
            },
        ],
        "cost": {"used": 17.5, "limit": 100, "currency": "USD", "period": "Monthly cap"},
    } | over
    db.execute(
        "INSERT OR REPLACE INTO usage (id, read_at, data) VALUES (1, ?, ?)",
        (read_at, json.dumps(data)),
    )


def test_public_pages_hold_only_the_public_view(client, github, db, cfg):
    cfg.repos[0].path_labels.append(PathLabel("area: ci", ["ci/**"]))
    seed_private(db)
    public = ["/", "/queues", f"/pr/{REPO}/1", f"/pr/{REPO}/2", f"/pr/{REPO}/3"]
    public += [f"/api{path}" for path in public if path != "/"]
    public += ["/contributor/carol", "/api/contributor/carol", "/static/style.css"]
    every = public + ["/login", "/auth/callback?code=x&state=y", "/nope"]
    every += [p for m, p, _ in paths() if m == "GET"]

    def check():
        token = csrf(client) if client.cookies.get("session") else ""
        for m, path, _ in paths():
            if m == "POST" and path != "/logout":
                body = post(client, path, token=token).text
                assert MARK not in body, path
        for path in every:
            body = client.get(path, follow_redirects=False).text
            assert MARK not in body, path
            assert "assignment of" not in body, path
            shows = ("/", "/queues", "/contributor/carol", f"/pr/{REPO}/1", "/prs")
            assert ("Bob" in body) == (path.removeprefix("/api") in shows), path

    check()
    log_in(client, github, "mallory")
    check()
    # The public view shows the fixed values and the free tags of the config only.
    body = client.get(f"/pr/{REPO}/1").text
    assert "crash" in body
    for field in ("summary", "rel", "authorship", "type", "webgpu", "trivial", "tag", "drop"):
        assert f"The {field}" in body, field
    # A visitor and a maintainer find the authorship in the classification, and the category at the
    # weight.
    for login in (None, "alice"):
        if login:
            log_in(client, github, login)
        page = client.get(f"/pr/{REPO}/1").text
        found = page.split('id="classification"')[1].split("</details>")[0]
        assert "AI-written" in found and "The authorship" in found, login
        assert page.count("The authorship") == 1, login
        assert '<h2>Priority <span class="count">WebGPU bug</span></h2>' in page, login
    post(client, "/logout")
    assert f"<li>{person('Bob', 'Review requested', 'warn', '•')}</li>" in body
    assert "Finding title" in body and "Finding text." in body
    assert "<h2>Priority" not in client.get(f"/pr/{REPO}/2").text
    # The same pages hold the private text for a maintainer.
    log_in(client, github, "alice")
    page = client.get(f"/pr/{REPO}/1").text
    assert f"{MARK}security" in page and "The drop" in page


def test_public_pr_is_an_allowlist(db, cfg):
    add_pr(db, 1)
    # Path labels come from the config; a path label that is not in it, and model text, stay out.
    labels = {
        "by_path": ["area: core", "crash", f"{MARK}path"],
        "by_model": ["crash", f"{MARK}label", "type: bug"],
        "new": [],
    }
    add_run(db, 1, text=MARK, labels=labels)
    pr = db.execute("SELECT * FROM pr").fetchone()
    run = store.classification(db, REPO, 1)
    entry = views.weigh(db, cfg, pr, run, assigner.settings(db), store.now())
    who = {"login": "Bob", "status": "Approved", "new_commits": False}
    view = views.public_pr(
        pr, run, entry, cfg, {"reviewers": [who | {"weight": MARK}], "phase": "Approved", "x": MARK}
    )
    assert MARK not in json.dumps(view)
    assert view["reviewers"] == [who] and view["phase"] == "Approved"
    assert view["labels"] == ["area: core", "crash"]
    cfg.repos[0].path_labels.append(PathLabel("crash", ["x/**"]))
    view = views.public_pr(pr, run, entry, cfg)
    assert view["labels"] == ["area: core", "crash"]
    # A path label that the model dropped is not public.
    db.execute("UPDATE run SET labels = ?", (json.dumps(labels | {"dropped": ["area: core"]}),))
    run = store.classification(db, REPO, 1)
    assert views.public_pr(pr, run, entry, cfg)["labels"] == ["crash"]
    assert set(view) == {
        "repo",
        "number",
        "title",
        "author",
        "author_class",
        "author_merged",
        "state",
        "draft",
        "lines",
        "ready_at",
        "updated_at",
        "assignees",
        "reviewers",
        "phase",
        "classified",
        "ai_queue",
        "type",
        "impact",
        "category",
        "labels",
        "label_table",
        "weight",
        "factors",
        "inputs",
        "review",
        "text",
    }
    assert set(view["review"]) == {
        *("run_id", "verdict", "confidence", "model", "at", "head", "outdated", "findings")
    }
    # The other texts are public only if the prompt of the run told the model so.
    assert view["text"] is None
    assert [x["label"] for x in view["label_table"]["labels"]] == [
        "area: core",
        "crash",
        "type: bug",
    ]
    assert not any(x["reason"] for x in view["label_table"]["labels"])
    out = output(MARK, "The ", drop=[{"label": "area: core", "reason": "The drop"}])
    told = views.public_pr(pr, dict(run) | {"described": 1, "output": json.dumps(out)}, entry, cfg)
    reasons = {x["label"]: x["reason"] for x in told["label_table"]["labels"]}
    assert reasons == {"area: core": "The drop", "crash": "The tag", "type: bug": None}
    text = told["text"]
    assert MARK not in json.dumps(text)
    assert set(text) == {"summary", "authorship", "verdicts", "related"}
    assert [v["name"] for v in text["verdicts"]] == ["authorship", "type", "impact", "trivial"]
    extra = finding(note=MARK)
    href = f"https://github.com/{REPO}/blob/h/src/a.rs?plain=1#L1"
    assert views.public_review(cfg, pr, run, [extra])["findings"] == [finding(href=href, diff=None)]
    # An injection verdict and a draft leave no review.
    out = output(injection={"verdict": True, "quote": "q"})
    injected = dict(run) | {"output": json.dumps(out)}
    for hidden in (
        views.public_pr(pr, injected, entry, cfg),
        views.public_pr(dict(pr) | {"draft": 1}, run, entry, cfg),
    ):
        assert not {"review", "text", "labels", "label_table"} & set(hidden)


def bars(level):
    """The start of the mark of a confidence."""
    return f'<span class="confidence {level}"><svg viewBox="0 0 13 11" aria-hidden="true">'


def test_public_review(client, db):
    def shown(number, findings, **over):
        add_pr(db, number)
        add_run(db, number, out=output(findings=findings), **over)
        body = client.get(f"/pr/{REPO}/{number}").text
        found = re.search(r"<summary>Automated review (.*?)</details>", body, re.S)
        return found and found[1]

    minor = finding(title="Small <b>", blocking=False)
    review = shown(1, [finding(), minor])
    assert f'<span class="badge bad">Possible problems</span> {bars("high")}' in review
    # The commit is below the summary of the PR.
    assert "<p><code>h</code></p>" in client.get(f"/pr/{REPO}/1").text and "<code>h<" not in review
    assert ">2 findings<" in review and review.count(">Blocking<") == 1
    assert "Small &lt;b&gt;" in review
    assert "<code>src/a.rs:1</code></a>\n<p>Finding text.</p>" in review
    review = shown(2, [minor])
    assert '<span class="badge warn">Minor problems</span>' in review and "Blocking" not in review
    assert "found no problems" not in review
    review = shown(40, [finding(confidence="low")])
    assert f'<span class="badge bad">Possible problems</span> {bars("low")}' in review
    review = shown(3, [], head="old")
    assert '<span class="badge">No findings</span>' in review and "Outdated" not in review
    assert "The review finished and found no problems." in review
    run = db.execute("SELECT id FROM run WHERE number = 3").fetchone()["id"]
    assert "The review finished and found no problems." in client.get(f"/run/{run}").text
    outdated = '<p><span class="badge">Outdated</span> <code>old</code></p>'
    assert outdated in client.get(f"/pr/{REPO}/3").text
    assert "<ul" not in review
    assert ">Blocking<" in shown(4, [finding(title="")])
    # An older run has no review, also with no finding.
    assert shown(5, [{"path": None, "line": None, "text": "Old."}], reviewed=False) is None
    assert shown(6, [], reviewed=False) is None
    add_pr(db, 7, draft=1)
    add_run(db, 7)
    assert "Automated review" not in client.get(f"/pr/{REPO}/7").text


def test_each_review_tells_who_made_it(client, github, cfg, db):
    note = "By model on 2026-12-16</p>"
    old = {"path": None, "line": None, "text": "Old."}
    for n, (findings, reviewed) in enumerate([([finding()], 1), ([], 1), ([old], 0)], 1):
        add_pr(db, n)
        add_run(db, n, out=output(findings=findings), reviewed=reviewed)
    for n in (1, 2):
        assert note in client.get(f"/pr/{REPO}/{n}").text, n
    log_in(client, github)
    for n in (1, 2, 3):
        for path in (f"/pr/{REPO}/{n}", f"/run/{n}"):
            assert client.get(path).text.count(note) == 1, path
    # The date is in the time zone of the maintainer.
    assigner.set_reviewer(db, cfg, "alice", timezone="America/Toronto", actor="alice")
    assert "By model on 2026-12-15</p>" in client.get(f"/pr/{REPO}/1").text


def test_a_finding_links_to_its_code(client, github, cfg, db):
    path = 'src/a b"#.rs'
    add_pr(db, 1, files=[path], head_sha="new")
    findings = [
        finding(path=path, line=7),
        finding(path=path, line=None),
        # A file that is not in the diff.
        finding(path="naga/src/.x/a-b_c+d.rs", line=2),
        finding(path=None, line=None),
    ]
    add_run(db, 1, out=output(findings=findings), head="old")
    root = f"https://github.com/{REPO}/blob/old"
    code = f"{root}/src/a%20b%22%23.rs"
    links = [f"{code}?plain=1#L7", code, f"{root}/naga/src/.x/a-b_c%2Bd.rs?plain=1#L2"]
    for login in (None, "alice"):
        if login:
            log_in(client, github, login)
        page = client.get(f"/pr/{REPO}/1").text
        assert re.findall(r'<a href="([^"]*)" target="_blank" rel="noopener"><code>', page) == links
    # The run page links to the file in the input, never to GitHub.
    assert "/blob/" not in client.get("/run/1").text
    pr, run = views.find_pr(db, REPO, 1), store.classification(db, REPO, 1)
    for bad in (
        *("https://evil.example", "//evil.example", "/a.rs", "a//b.rs", "a.rs/", "a\\b.rs", ""),
        *("..", "../a.rs", "a/../b.rs", "a/..", "./a.rs", "a/...", f"{path}/../x", "a%2f..%2fb"),
        *("a?b=1", "a#b", "a b.rs", "a&b", "a@b", "a:b", 'a"b', "<b>", "a\n", "\u0430.rs"),
    ):
        assert views.code_href(cfg, pr, run, finding(path=bad)) is None, bad
    cfg.repos[0].slug = "o/other"
    assert views.code_href(cfg, pr, run, findings[0]) is None


def test_a_finding_shows_its_range_its_code_and_its_suggestion(client, github, db):
    patch = "diff --git a/src/a.rs b/src/a.rs\n@@ -1,3 +1,3 @@\n a\n-b\n+<i>\n c\n"
    text = f'===== triage:file {{"path": "src/a.rs", "class": "source"}} =====\n{patch}'
    findings = [
        finding(start_line=1, line=3, suggestion="a\n<b>`x`\nc\n", title="`<a>` fails"),
        finding(line=2, suggestion=""),
        # Lines that the input does not have, also of a model that wants a very long page.
        finding(start_line=1, line=2_000_000_000, suggestion=""),
        finding(line=9, suggestion="new\n"),
        finding(text="Not `closed <u>"),
        finding(text="A `b`\n- c\n- <i>\n\n```rust\nx < `y`\n  z\n```\n1\n2"),
    ]
    add_pr(db, 1, files=["src/a.rs"])
    add_run(db, 1, out=output(findings=findings))
    db.execute("UPDATE run SET input = ?", (text,))
    for login in (None, "alice"):
        if login:
            log_in(client, github, login)
        for path in (f"/pr/{REPO}/1", "/run/1"):
            page = client.get(path).text
            assert "<b><code>&lt;a&gt;</code> fails</b>" in page
            assert "<code>src/a.rs:1-3</code></a>\n<p>Finding text.</p>" in page
            assert "<p>A <code>b</code></p><ul><li>c</li><li>&lt;i&gt;</li></ul>" in page
            assert '<pre class="code">x &lt; `y`\n  z</pre><p>1<br>2</p>' in page
            assert "Not `closed &lt;u&gt;" in page
            diffs = re.findall(r'<pre class="code suggestion">(.*?)</pre>', page, re.S)
            lines = [re.findall(r'<span class="(\w*)">(.*?)</span>\n', x) for x in diffs]
            assert lines == [
                [
                    ("removed", "-a"),
                    ("removed", "-&lt;i&gt;"),
                    ("removed", "-c"),
                    ("added", "+a"),
                    ("added", "+&lt;b&gt;`x`"),
                    ("added", "+c"),
                ],
                [("removed", "-&lt;i&gt;")],
                [("removed", "-")],
                [("removed", "-"), ("added", "+new")],
            ]
        assert "src/a.rs?plain=1#L1-L3" in client.get(f"/pr/{REPO}/1").text


def test_each_confidence_shows(client, github, db):
    sure, likely = finding(), finding(title="Other", confidence="medium")
    old = {k: v for k, v in finding().items() if k != "confidence"}
    minor = sure | {"blocking": False}
    for n, findings in enumerate([[sure, likely], [likely, minor], [old], []], 1):
        add_pr(db, n)
        labels = {"by_model": ["crash"], "new": []}
        add_run(db, n, out=output(findings=findings), labels=labels, described=n != 3)
    one, two, three, four = (client.get(f"/pr/{REPO}/{n}").text for n in (1, 2, 3, 4))
    assert f"Possible problems</span> {bars('high')}" in one
    assert f"Possible problems</span> {bars('medium')}" in two
    assert f"Blocking</span> {bars('medium')}" in one
    assert f'<span class="value">AI-written</span>\n<span> {bars("low")}' in one
    # The verdict, 2 findings, the related item, 4 verdicts and the tag.
    assert one.count('class="confidence ') == 9
    names = re.findall(r'class="confidence (\w+)".*?</svg> (\w+) confidence</span>', one)
    assert len(names) == 9 and all(level == name for level, name in names)
    # An older run has no confidence, and "No findings" has none.
    assert "Possible problems</span> <a" in three and 'class="confidence ' not in three
    assert "No findings</span> <a" in four
    log_in(client, github)
    assert f"Security</span> {bars('low')}" in client.get(f"/pr/{REPO}/1").text


def test_related_items_show_the_state_of_a_closed_pr(client, db):
    add_pr(db, 1)
    add_run(db, 1, described=True)
    ref = f'<span class="pr-ref">{NAME}#9</span>'
    body = client.get(f"/pr/{REPO}/1").text
    # An issue or a PR with no page here has only the link to GitHub.
    url = f"https://github.com/{REPO}/issues/9"
    assert f'blocked by</span> {ref}&nbsp;<a class="github" href="{url}"' in body
    add_pr(db, 9, state="merged")
    body = client.get(f"/pr/{REPO}/1").text
    link = f'<a class="pr-link" href="/pr/{REPO}/9">{ref}</a>&nbsp;<a class="github" '
    assert f"blocked by</span> {link}" in body and '<span class="badge">merged</span>' in body


def test_label_origins_on_the_maintainer_page(client, github, db):
    human = [
        {"name": "type: bug", "by": "x", "human": True},
        {"name": "ci", "by": "b", "human": False},
        {"name": "Area: CI", "by": "x", "human": True},
    ]
    add_pr(db, 1, labels=human)
    labels = {
        "by_path": ["area: ci", "area: core"],
        "by_model": ["crash", "type: bug"],
        "dropped": ["area: ci"],
        "new": ["area: core", "crash"],
    }
    add_run(db, 1, text=MARK, labels=labels)
    public = client.get(f"/pr/{REPO}/1").text
    assert '<span class="chip">area: core</span><span class="chip">crash</span>' in public
    # The prompt of this run said that the reasons are private.
    assert f"{MARK}tag" not in public and f"{MARK}drop" not in public
    index = client.get("/").text
    assert "area: core" in index and "area: ci" not in index
    log_in(client, github)
    page = client.get(f"/pr/{REPO}/1").text
    table = re.search(r'<table class="cards labels".*?</table>', page, re.S)[0]
    rows = re.findall(r'<td role="cell" class="head">(.*?)</tr>', table, re.S)
    cells = ["|".join(filter(None, (t.strip() for t in re.split("<[^>]+>", r)))) for r in rows]
    # The run labels, then each other label on GitHub. Each status is fixed words. A dropped
    # label stays on GitHub.
    assert cells == [
        f"area: ci|path|dropped by model, on GitHub (human)|{MARK}drop",
        "area: core|path|new",
        f"crash|medium confidence|model|new|{MARK}tag",
        "type: bug|model|on GitHub (human)",
        "ci|not human|on GitHub",
    ]
    assert '<span class="chip dropped">area: ci</span>' in table
    assert table.count("chip dropped") == 1


def test_a_label_of_the_pr_replaces_the_field_tag_of_the_run(client, github, db):
    labels = {"by_model": ["crash", "type: bug", "impact: native"], "new": ["crash", "type: bug"]}
    add_pr(db, 1, labels=[{"name": "Type: Enhancement", "by": "x", "human": True}])
    run_id = add_run(db, 1, labels=labels)

    def shown(path):
        page = client.get(path).text
        table = re.search(r'<table class="cards labels".*?</table>', page, re.S)[0]
        return re.findall(r'<span class="chip[^>]*>([^<]+)</span>', table)

    on_page = ["crash", "impact: native", "Type: Enhancement"]
    assert shown(f"/pr/{REPO}/1") == on_page
    log_in(client, github)
    assert shown(f"/pr/{REPO}/1") == on_page
    # The run page shows what the run said.
    assert shown(f"/run/{run_id}") == ["crash", "impact: native", "type: bug"]


def test_label_table_without_a_run():
    got = views.run_labels(None, [{"name": "bug", "by": "x", "human": True}])
    row = {
        "label": "bug",
        "origin": "human",
        "reason": None,
        "human": True,
        "status": ["on GitHub"],
    }
    assert got == {
        "run_id": None,
        "labels": [row | dict.fromkeys(views.MARKS, False)],
        "withheld": False,
    }


def test_label_chips_have_the_color_of_github(client, github, db):
    add_pr(db, 1)
    labels = {"by_path": ["area: core"], "by_model": ["crash"], "new": []}
    run_id = add_run(db, 1, labels=labels)
    # Names compare with case and runs of spaces ignored.
    db.execute(
        "INSERT INTO label (repo, name, color)"
        " VALUES (?, 'Area:  Core', 'd4c5f9'), ('o/s', 'crash', '000000')",
        (REPO,),
    )
    core = '<span class="chip" data-color="d4c5f9">area: core</span>'
    # A label of another repository gives no color.
    crash = '<span class="chip">crash</span>'
    for url in ("/", f"/pr/{REPO}/1"):
        page = client.get(url).text
        assert core in page and crash in page, url
    log_in(client, github)
    for url in (f"/pr/{REPO}/1", f"/run/{run_id}"):
        assert '<span class="chip" data-color="d4c5f9">' in client.get(url).text, url


def test_native_repository_pages(client, github, cfg, db):
    tags = [t for t in cfg.repos[0].tags if not (t.field or "").startswith("webgpu.")]
    cfg.repos.append(Repo("o/n", tags=tags, impact="native"))
    human = [{"name": "type: enhancement", "by": "x", "human": True}]
    add_pr(db, 1, repo="o/n", labels=human)
    out = output()
    del out["webgpu"]
    add_run(db, 1, out=out, repo="o/n")
    pr = views.find_pr(db, "o/n", 1)
    run = store.classification(db, "o/n", 1)
    entry = views.weigh(db, cfg, pr, run, assigner.settings(db), store.now())
    view = views.public_pr(pr, run, entry, cfg)
    assert (view["impact"], view["category"]) == ("native", "native enhancement")
    assert (
        '<h2>Priority <span class="count">native enhancement</span></h2>'
        in client.get("/pr/o/n/1").text
    )
    assert ">n#1<" in client.get("/").text


def test_a_repository_not_in_the_config_is_not_listed(client, github, cfg, db):
    add_pr(db, 1, repo="o/gone")
    add_run(db, 1, repo="o/gone")
    add_pr(db, 2, repo="o/gone")
    add_run(db, 2, repo="o/gone", out=output(injection={"verdict": True, "quote": "q"}))
    assert assigner.pool(db, cfg, store.now()) == []
    log_in(client, github)
    for path in ["/", "/security", "/needs-look"]:
        assert "o/gone" not in client.get(path).text, path
    assert client.get("/pr/o/gone/1").status_code == 404


def test_environment_sets_the_base_url_and_the_client_id(cfg, db, github):
    env = ENV | {"TRIAGE_BASE_URL": "http://127.0.0.1:8000", "TRIAGE_OAUTH_CLIENT_ID": "local"}
    app = create_app(cfg, env=env, http=github)
    with TestClient(app, base_url="https://testserver") as client:
        query = log_in(client, github)
        # The cookie is `Secure` only for an https base URL.
        cookie = client.get("/login", follow_redirects=False).headers["set-cookie"].lower()
        assert "httponly" in cookie and "secure" not in cookie
    callback = "http://127.0.0.1:8000/auth/callback"
    assert query["client_id"] == ["local"] and query["redirect_uri"] == [callback]
    data = github.calls[0][3]
    assert (data["client_id"], data["redirect_uri"]) == ("local", callback)


def test_model_text_is_escaped(client, github, db):
    evil = '<script>alert(1)</script><a href="javascript:alert(2)">x</a>\u202e'
    add_pr(db, 1, title="<img src=x onerror=alert(3)>", url="javascript:alert(4)")
    findings = [finding(path=evil, title=evil, text=evil)]
    out = output(evil, tags=[{"label": "crash", "reason": evil}], findings=findings)
    run_id = add_run(db, 1, out=out, text=evil)
    for login in ("mallory", "alice"):
        log_in(client, github, login)
        for path in ["/", f"/pr/{REPO}/1", f"/run/{run_id}", "/security", "/needs-look"]:
            body = client.get(path).text
            assert "<script>" not in body and "<img src=x" not in body, path
            assert 'href="javascript' not in body, path
            assert "\u202e" not in body, path
    body = client.get(f"/run/{run_id}").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "\\u{202e}" in body
    assert f'href="https://github.com/{REPO}/pull/1"' in client.get(f"/pr/{REPO}/1").text


def test_headers(client, github, db):
    add_pr(db, 1)
    add_run(db, 1)
    responses = [
        client.get("/"),
        client.get("/static/style.css"),
        client.get("/nope"),
        client.get("/queue"),
        client.post("/logout"),
        client.put("/"),
        client.get("/login", follow_redirects=False),
    ]
    log_in(client, github)
    responses.append(client.get("/queue"))
    for r in responses:
        assert r.headers["content-security-policy"] == (
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'"
            " https://avatars.githubusercontent.com; connect-src 'self'; form-action 'self';"
            " base-uri 'none'; frame-ancestors 'none'"
        ), r.url
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "same-origin"
        assert r.headers["x-robots-tag"] == "noindex"
    assert responses[-1].headers["cache-control"] == "no-store"
    # A file with its version stays in the browser; another version has another URL.
    links = re.findall(r'"(/static/[^"]+)"', responses[-1].text)
    assert len(links) == 4 and all("?v=" in x for x in links)
    kept = {links[0]: "max-age=31536000, immutable", "/static/github.svg": "max-age=86400"}
    for url, value in kept.items():
        assert client.get(url).headers["cache-control"] == value
    assert client.get("/static/nope.css?v=1").headers["cache-control"] == "no-store"
    scripts = re.findall(r"<script.*?</script>", responses[-1].text)
    assert scripts == [f'<script src="{web.static("app.js")}" defer></script>']
    cookie = client.get("/login", follow_redirects=False).headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie


WEBHOOK_SECRET = "It's a Secret to Everybody, also to a test"


def webhook_payload(number=1, state="open", repo=REPO, at="2026-12-17T11:00:00Z") -> dict:
    return {
        "action": "submitted",
        "repository": {"full_name": repo},
        "pull_request": {"number": number, "state": state, "updated_at": at},
    }


def send_webhook(client, payload, event="pull_request_review", secret=WEBHOOK_SECRET, sign=None):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {"X-GitHub-Event": event, "X-Hub-Signature-256": sign or f"sha256={digest}"}
    return client.post("/webhook", content=body, headers=headers).status_code


@pytest.fixture
def hooked(cfg, db):
    app = create_app(cfg, env=ENV | {"TRIAGE_WEBHOOK_SECRET": WEBHOOK_SECRET})
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def events(db) -> list[tuple]:
    query = "SELECT repo, number, updated_at FROM pr_event ORDER BY id"
    return [tuple(r) for r in db.execute(query)]


def test_the_signature_of_a_webhook():
    # The example of the GitHub docs.
    digest = "757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"
    secret = "It's a Secret to Everybody"
    assert web.signed(secret, b"Hello, World!", f"sha256={digest}")
    for bad in ("", digest, f"sha1={digest}", f"sha256={digest[:-1]}8", "sha256=é"):
        assert not web.signed(secret, b"Hello, World!", bad)
    assert not web.signed(secret, b"Hello, World?", f"sha256={digest}")


def test_only_a_signed_webhook_is_taken(hooked, client, cfg, db):
    assert send_webhook(hooked, webhook_payload(), secret="x" * 40) == 401
    assert send_webhook(hooked, webhook_payload(), sign="sha256=") == 401
    assert hooked.post("/webhook", json=webhook_payload()).status_code == 401
    # With no secret, no signature is valid, also not that of an empty one.
    for secret in ("", WEBHOOK_SECRET):
        assert send_webhook(client, webhook_payload(), secret=secret) == 401
    assert send_webhook(hooked, b"x" * (web.MAX_WEBHOOK_BYTES + 1)) == 413
    assert events(db) == []
    with pytest.raises(SystemExit, match="TRIAGE_WEBHOOK_SECRET"):
        create_app(cfg, env=ENV | {"TRIAGE_WEBHOOK_SECRET": "short"})


def test_a_webhook_that_does_not_arrive_is_dropped(hooked, db, monkeypatch):
    def send(receive):
        headers = [(b"x-hub-signature-256", b"sha256=0")]
        scope = {"type": "http", "method": "POST", "headers": headers, "app": hooked.app.app}
        return asyncio.run(web.webhook(web.Request(scope, receive))).status_code

    async def gone():
        return {"type": "http.disconnect"}

    async def slow():
        await asyncio.sleep(60)

    monkeypatch.setattr(web, "WEBHOOK_SECONDS", 0.01)
    assert send(gone) == 400 and send(slow) == 400
    assert events(db) == []


def test_a_webhook_asks_for_a_read_of_its_pr(hooked, db):
    add_pr(db, 2)
    assert send_webhook(hooked, webhook_payload(1)) == 204
    assert send_webhook(hooked, webhook_payload(2, "closed"), "pull_request") == 204
    # Each event of a PR gives its row a new id. The newest time counts, not the last one to arrive.
    assert send_webhook(hooked, webhook_payload(1, at="2026-12-17T11:00:05Z")) == 204
    assert send_webhook(hooked, webhook_payload(1, at="2026-12-17T11:00:04Z")) == 204
    assert events(db) == [
        (REPO, 2, "2026-12-17T11:00:00Z"),
        (REPO, 1, "2026-12-17T11:00:05Z"),
    ]
    db.execute("DELETE FROM pr_event")
    # A closed PR with no row, a repository out of the config, and other events.
    assert send_webhook(hooked, webhook_payload(3, "closed")) == 204
    assert send_webhook(hooked, webhook_payload(repo="o/other")) == 204
    assert send_webhook(hooked, {"zen": "x"}, "ping") == 204
    assert send_webhook(hooked, webhook_payload(), "issue_comment") == 204
    for bad in (b"", b"[]", b"payload=%7B%7D", webhook_payload("x"), webhook_payload(at="now")):
        assert send_webhook(hooked, bad) == 400
    assert events(db) == []


def test_changes_tells_of_each_change(client, github, db):
    add_pr(db, 1)
    assert client.get("/changes").status_code == 404
    log_in(client, github)

    def now() -> str:
        answer = client.get("/changes")
        assert answer.headers["content-type"].startswith("text/event-stream")
        [found] = re.fullmatch(r"data: (.+)\n\n", answer.text).groups()
        return found

    seen = [now()]
    assert f'<body data-changes="{seen[0]}">' in client.get("/").text

    def changed() -> bool:
        seen.append(now())
        return seen[-1] not in seen[:-1]

    db.execute("UPDATE pr SET seen_at = '2026-12-17T12:00:01Z'")
    assert changed()
    add_pr(db, 2)
    assert changed()
    run_id = add_run(db, 1, status="running")
    assert changed()
    db.execute("UPDATE run SET status = 'ok' WHERE id = ?", (run_id,))
    assert changed()
    add_assignment(db, 1, "alice")
    assigner.set_settings(db, {"dispatch_hour": 5}, "alice")
    assert changed()
    assert not changed()


def test_the_stream_of_changes(client, db, monkeypatch):
    monkeypatch.setattr(web, "CHANGES_END", 60)
    monkeypatch.setattr(web, "CHANGES_SECONDS", 0.001)
    state = client.app.app.state

    async def read():
        stream = web._changes(state)
        first = await anext(stream)
        add_pr(db, 1)
        second = await anext(stream)
        monkeypatch.setattr(web, "CHANGES_PING", 0)
        ping = await anext(stream)
        state.stop.set()
        return first, second, ping, [x async for x in stream]

    first, second, ping, rest = asyncio.run(read())
    assert first.startswith("data: 0-") and second.startswith("data: 1-")
    assert ping == ":\n\n" and rest == []


def test_a_page_has_the_state_from_before_its_data(client, cfg, github, db, monkeypatch):
    log_in(client, github)
    before = store.changes(db)
    index = web.views.index

    def change_after_the_read(*args):
        data = index(*args)
        with contextlib.closing(store.connect(store.path(cfg))) as other:
            add_pr(other, 1)
        return data

    monkeypatch.setattr(web.views, "index", change_after_the_read)
    # Else the page does not show the change and does not hear of it either.
    assert f'<body data-changes="{before}">' in client.get("/").text
    assert store.changes(db) != before


def test_post_without_csrf_fails(client, github, db):
    add_pr(db, 1)
    add_run(db, 1)
    log_in(client, github)
    token = csrf(client)
    header = {"X-CSRF-Token": token}
    assert client.post("/queue/fill", json={}).status_code == 403
    assert post(client, "/queue/fill", token="wrong").status_code == 403
    # Only a JSON object of text values, of at most 64 KiB, passes.
    assert client.post("/queue/fill", data={"csrf": token}, headers=header).status_code == 403
    text = header | {"Content-Type": "text/plain"}
    assert client.post("/queue/fill", content=b"{}", headers=text).status_code == 403
    for body in ([], {"size_half": 5}, {"size_half": "5", "x": "1" * 65_536}):
        assert client.post("/settings", json=body, headers=header).status_code == 403, body
    assert client.post("/logout", json={}).status_code == 403
    # A deep body is refused, also with the token, and the server does not fail.
    deep = {"Content-Type": "application/json"}
    assert client.post("/logout", content=b"[" * 16_000, headers=deep).status_code == 403
    assert client.post("/settings", content=b"[" * 16_000, headers=deep | header).status_code == 403
    assert db.execute("SELECT count(*) FROM dispatch").fetchone()[0] == 0
    assert assigner.settings(db)["size_half"] == 400
    r = post(client, "/logout", token=token)
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert "Log in with GitHub" in client.get("/").text


@pytest.mark.parametrize("method,path", [(m, p) for m, p, who in paths() if who == "maintainer"])
def test_maintainer_routes_refuse_others(client, github, db, monkeypatch, method, path):
    # No refresh loop runs here.
    monkeypatch.setattr(web, "REFRESH_SECONDS", 0)
    seed_private(db)
    assert client.request(method, path).status_code == 404

    def send():
        return post(client, path) if method == "POST" else client.get(path)

    log_in(client, github, "mallory")
    assert send().status_code == 404
    log_in(client, github, "ALICE")
    assert send().status_code != 404


def test_removed_maintainer_loses_access(client, github, cfg, db):
    log_in(client, github)
    assert client.get("/queue").status_code == 200
    cfg.reviewers = [r for r in cfg.reviewers if r.login != "alice"]
    assert client.get("/queue").status_code == 404
    assert 'href="/queue"' not in client.get("/").text


def test_a_maintainer_is_an_account_id(client, github, db):
    github.ids = {"mallory": 7, "alice": 99, "alice-new": 1, "none": None}
    # Another user took the login of a maintainer.
    log_in(client, github, "alice")
    assert client.get("/queue").status_code == 404
    # The maintainer renamed the account, and acts as the login of the config.
    log_in(client, github, "alice-new")
    assert client.get("/queue").status_code == 200
    assert "<h1>" + user("alice") in client.get("/me").text
    r = client.get("/login", follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    github.login = "none"
    r = client.get("/auth/callback", params={"code": "c", "state": state})
    assert r.status_code == 400 and "account ID" in r.text


def test_a_session_with_no_id_ends():
    session = {"login": "alice", "since": int(auth.time.time())}
    assert auth.session_user(session, 12) == (None, None) and session == {}


def test_oauth_flow(client, github):
    query = log_in(client, github)
    assert query["client_id"] == ["client-id"]
    assert query["redirect_uri"] == ["https://triage.test/auth/callback"]
    assert query["code_challenge_method"] == ["S256"]
    assert "scope" not in query
    (_, url, _, data), (_, user_url, _, _) = github.calls
    assert url == auth.TOKEN_URL and user_url == auth.USER_URL
    assert data["client_secret"] == "client-secret"
    assert auth.challenge(data["code_verifier"]) == query["code_challenge"][0]
    assert data["redirect_uri"] == "https://triage.test/auth/callback"
    # The session holds these only, never the user token.
    assert set(session(client)) == {"login", "id", "since", "csrf"}
    assert TOKEN not in client.cookies["session"]
    assert TOKEN not in json.dumps(session(client))
    assert "alice" in client.get("/").text


@pytest.mark.parametrize(
    ("login", "page"),
    [("alice", "/queue"), ("mallory", "/"), ("carol", "/contributor/carol"), ("dora", "/")],
)
def test_the_first_page_after_the_login(client, github, db, login, page):
    github.ids |= {"mallory": 7, "dora": 8}
    owned(db, [1])
    # Another account has the login of the author now.
    add_pr(db, 2, author="mallory", author_id=6)
    add_pr(db, 3, author="dora", author_id=8, state="closed")
    r = client.get("/login", follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    github.login = login
    r = client.get("/auth/callback", params={"code": "c", "state": state}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == page


@pytest.mark.parametrize(
    ("after", "page"),
    [
        ("/contributor/carol", "/contributor/carol"),
        ("/pr/a/b/1?x=%2F#y", "/pr/a/b/1?x=%2F#y"),
        # The first page of the user.
        ("/", "/queue"),
        ("", "/queue"),
        # No page of this site.
        ("https://e.x", "/queue"),
        ("//e.x", "/queue"),
        ("/\\e.x", "/queue"),
        ("/\t/e.x", "/queue"),
        ("/a\r\nSet-Cookie: b=c", "/queue"),
        ("/" + "a" * 5000, "/queue"),
        # These start or end a login.
        ("/login", "/queue"),
        ("/auth/callback?code=c", "/queue"),
    ],
)
def test_the_login_goes_back_to_its_page(client, github, after, page):
    # The page of an earlier login that did not end.
    client.get("/login", params={"next": "/runs"}, follow_redirects=False)
    r = client.get("/login", params={"next": after}, follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    r = client.get("/auth/callback", params={"code": "c", "state": state}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == page
    assert "next" not in session(client)


def test_login_page_keeps_the_login(client, github):
    log_in(client, github)
    assert client.get("/login", follow_redirects=False).status_code == 303
    assert client.get("/queue").status_code == 200


def test_session_lifetime_is_absolute(client, github, cfg, monkeypatch):
    log_in(client, github)
    since = session(client)["since"]
    hours = cfg.web.session_hours
    clock = type("Clock", (), {})()
    monkeypatch.setattr(auth, "time", clock)
    # Each request signs the cookie again, but the login time stays.
    clock.time = lambda: since + hours * 3600 - 1
    assert client.get("/queue").status_code == 200
    clock.time = lambda: since + hours * 3600
    assert client.get("/queue").status_code == 404
    assert "Log in with GitHub" in client.get("/").text


def test_oauth_refusals(client, github):
    # No login started.
    assert client.get("/auth/callback", params={"code": "c", "state": "s"}).status_code == 400
    r = client.get("/login", follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    # A state that does not match ends the login; the state is not usable again.
    assert client.get("/auth/callback", params={"code": "c", "state": "x"}).status_code == 400
    assert client.get("/auth/callback", params={"code": "c", "state": state}).status_code == 400
    assert github.calls == []
    for login, fail in [("<b>x</b>", False), ("alice", True)]:
        github.login, github.fail = login, fail
        r = client.get("/login", follow_redirects=False)
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        r = client.get("/auth/callback", params={"code": "c", "state": state})
        assert r.status_code == 400
        assert "<b>" not in r.text
    assert "Log in with GitHub" in client.get("/").text


def test_client_key():
    assert web.client_key("1.2.3.4") == "1.2.3.4"
    assert web.client_key("testclient") == "testclient"
    assert web.client_key("2001:db8::1") == web.client_key("2001:db8::ffff:1:2:3")
    assert web.client_key("2001:db8::1") == "2001:db8::/64"
    assert web.client_key("2001:db8:0:1::1") != web.client_key("2001:db8::1")
    assert web.client_key("::ffff:1.2.3.4") != web.client_key("::ffff:1.2.3.5")


def test_rate_limits(cfg, db, github):
    cfg.web.public_per_ip_per_minute = 3
    cfg.web.login_per_ip_per_minute = 2
    app = create_app(cfg, env=ENV, http=github)
    with TestClient(app, base_url="https://testserver") as client:
        assert [client.get("/").status_code for _ in range(4)] == [200, 200, 200, 429]
        log_in(client, github)
        assert client.get("/login").status_code == 429
        # A maintainer has no limit on pages.
        assert all(client.get("/").status_code == 200 for _ in range(5))


def test_settings_validation(client, github, db):
    log_in(client, github)
    token = csrf(client)
    bad = [
        ("size_half", "abc", "must be a number"),
        ("size_half", "-1", "must be a number"),
        ("size_half", "0", "Lines for halfway must be above 0"),
        ("dispatch_hour", "24", "Dispatch hour must be an integer 0 to 23"),
        ("expire_days", "1.5", "Days to take back must be an integer 0 to 3650"),
        ("max_session_percent", "0", "Session limit (%) must be an integer 1 to 100"),
        ("max_weekly_percent", "101", "Weekly limit (%) must be an integer 1 to 100"),
        ("bogus", "1", "unknown setting bogus"),
    ]
    before = assigner.settings(db)
    rows = db.execute("SELECT count(*) FROM audit").fetchone()[0]
    for key, value, message in bad:
        # A good value in the same save is not saved either.
        r = post(client, "/settings", {"wait_cap": "2", key: value}, token)
        assert r.status_code == 422 and message in r.json()["errors"][key], (key, value)
    assert assigner.settings(db) == before
    assert db.execute("SELECT count(*) FROM audit").fetchone()[0] == rows
    body = {"share_native_bug": "0", "size_half": "400", "wait_cap": "2.5"}
    r = post(client, "/settings", body, token)
    assert r.json() == {"ok": True, "changed": ["share_native_bug", "wait_cap"]}
    s = assigner.settings(db)
    assert (s["share_native_bug"], s["size_half"], s["wait_cap"]) == (0, 400, 2.5)
    audit = db.execute("SELECT subject FROM audit WHERE actor = 'alice' ORDER BY id").fetchall()
    assert [a["subject"] for a in audit] == ["share_native_bug", "wait_cap"]
    assert '<span class="fields">2</span>' in client.get("/audit").text
    page = client.get("/settings").text
    assert 'name="dispatch_hour" type="number" value="3" min="0" max="23" step="1"' in page
    assert 'name="wait_cap" type="number" value="2.5" min="0" step="any"' in page
    assert 'name="author_floor" type="number" value="0.5" min="0" max="1" step="any"' in page
    assert 'name="max_weekly_percent" type="number" value="90" min="1" max="100" step="1"' in page
    # A setting that is on or off is a switch.
    assert 'name="auto_reviews" type="checkbox" value="1">' in page
    assert post(client, "/settings", {"auto_reviews": "1"}).json()["changed"] == ["auto_reviews"]
    page = client.get("/settings").text
    assert 'name="auto_reviews" type="checkbox" value="1" checked>' in page
    assert post(client, "/settings", {"auto_reviews": "0"}).status_code == 200
    assert '<label for="s-share_native_enhancement">Native enhancement</label>' in page


GONE = json.dumps([{"name": "area: core", "at": "2026-12-10T12:00:00Z"}])


def seed_writes(db):
    """Two PRs with labels to send, one whose labels went on, and a repository with no `docs`."""

    def label(name):
        return {"name": name, "at": "2026-12-10T12:00:00Z", "human": True}

    names = {"crash": "Old.", "type: bug": "A fix.", "area: core": None}
    for name, description in names.items():
        db.execute("INSERT INTO label VALUES (?, ?, 'd73a4a', ?)", (REPO, name, description))
    new = ["crash", "docs", "type: bug", "area: core", "merge"]
    add_pr(db, 1, labels=[label("Crash")], unlabeled="[]")
    old = label("type: enhancement") | {"human": False, "own": True}
    add_pr(db, 2, labels=[old], unlabeled=GONE)
    add_pr(db, 3, labels=[label("type: bug"), label("impact: native")])
    for number in (1, 2, 3):
        labels = {"by_model": ["type: bug", "impact: native"], "new": new, "withheld": False}
        labels["applied"] = number == 3
        add_run(db, number, labels=labels)


def confirm(client, key: str, **over):
    """Confirm the changes that the page of the setting `key` shows."""
    page = client.get(f"/settings/{key}").text
    version, text = re.search(r'data-version="([^"]+)" data-text="([^"]+)"', page).groups()
    return post(client, f"/settings/{key}", {"version": version, "text": text} | over)


def test_the_general_settings_do_not_turn_on_a_github_write(client, github, db):
    log_in(client, github)
    client.app.app.state.can_write = True
    before = assigner.settings(db)
    for key in WRITES:
        assert f'name="{key}"' not in client.get("/settings").text
        for value in ("0", "1"):
            r = post(client, "/settings", {"wait_cap": "2", key: value})
            assert r.status_code == 422
            assert r.json() == {"errors": {key: f"{views.LABELS[key]} has its own page"}}
    assert assigner.settings(db) == before


def test_a_github_write_goes_on_only_for_the_changes_that_the_page_shows(client, github, db):
    log_in(client, github)
    seed_writes(db)
    path = "/settings/write_labels"
    assert "No GitHub App" in client.get("/settings").text
    page = client.get(path).text
    assert "No GitHub App" in page and '<button class="btn danger"' not in page
    assert re.findall(r'Removes</span> <span class="chips"><span [^>]*>([^<]+)<', page) == [
        "type: enhancement"
    ]
    r = confirm(client, "write_labels")
    assert r.status_code == 422 and "no GitHub App" in r.json()["errors"]["write"]
    client.app.app.state.can_write = True
    assert "No GitHub App" not in client.get("/settings").text
    bad = [
        ({"version": "0"}, "the list of changes is different now"),
        ({"text": "add 1 label"}, "the text is not “add 8 labels and remove 1 label”"),
        ({"text": ""}, "the text is not “add 8 labels and remove 1 label”"),
    ]
    for over, error in bad:
        r = confirm(client, "write_labels", **over)
        assert r.status_code == 422 and error in r.json()["errors"]["write"], over
    assert post(client, path).status_code == 422

    # The changes are other ones between the view and the confirmation, with the same count.
    seen = views.write_changes(db, client.app.app.state.cfg, "write_labels")
    db.execute("UPDATE pr SET labels = replace(labels, 'Crash', 'area: core') WHERE number = 1")
    r = post(client, path, {"version": seen["version"], "text": seen["text"]})
    assert (
        r.status_code == 422
        and "the list of changes is different now" in r.json()["errors"]["write"]
    )
    assert [assigner.settings(db)[key] for key in WRITES] == [0, 0]

    for key in WRITES:
        changed = {"ok": True, "changed": [key]}
        assert confirm(client, key).json() == changed
        assert assigner.settings(db)[key] == 1
        assert f'data-act="/settings/{key}/off"' in client.get("/settings").text
        assert "To confirm" not in client.get(f"/settings/{key}").text
        assert post(client, f"/settings/{key}/off").json() == changed
        assert f'href="/settings/{key}"' in client.get("/settings").text
    rows = db.execute("SELECT actor, subject, new FROM audit ORDER BY id DESC LIMIT 4").fetchall()
    assert {r["actor"] for r in rows} == {"alice"}
    assert sorted((r["subject"], float(r["new"])) for r in rows) == sorted(
        (key, on) for key in WRITES for on in (0, 1)
    )
    for path in ("/settings/size_half", "/settings/bogus"):
        assert client.get(path).status_code == 404
        assert post(client, path, {"text": "", "version": ""}).status_code == 404
        assert post(client, f"{path}/off").status_code == 404


def test_the_page_of_a_github_write_shows_what_the_daemon_writes(cfg, db, monkeypatch):
    seed_writes(db)
    shown = {key: views.write_changes(db, cfg, key) for key in WRITES}
    labels = {f"PR_{r['number']}": r["labels"] for r in shown["write_labels"]["rows"]}
    assert labels == {
        "PR_1": ["docs", "area: core", "type: bug", "impact: native"],
        "PR_2": ["crash", "docs", "type: bug", "impact: native"],
    }
    assert [r["off"] for r in shown["write_labels"]["rows"]] == [[], ["type: enhancement"]]
    assert shown["write_labels"]["text"] == "add 8 labels and remove 1 label"
    assert shown["write_labels"]["create"] == {REPO: ["docs", "impact: native"]}
    described = {r["label"]: r["new"] for r in shown["write_label_descriptions"]["rows"]}
    assert described == {"crash": "A crash."}
    assert shown["write_label_descriptions"]["text"] == "set 1 description and create 4 labels"

    # GitHub has what the facts have.
    on_github = {
        r["node_id"]: (
            [x | {"id": x["name"]} for x in json.loads(r["labels"])],
            json.loads(r["unlabeled"]),
        )
        for r in db.execute("SELECT * FROM pr WHERE number < 3")
    }
    names = [dict(r) | {"id": r["name"]} for r in db.execute("SELECT * FROM label")]
    monkeypatch.setattr(github_api, "pr_labels", lambda client, node_id: on_github[node_id])
    monkeypatch.setattr(github_api, "labels", lambda client, slug: names)
    sent, removed, set_to, created = {}, {}, {}, []

    class Writer:
        def on(self, db, key):
            return True

        def add_labels(self, db, client, slug, node_id, labels):
            sent[node_id] = list(labels)

        def remove_labels(self, db, node_id, ids):
            removed[node_id] = ids

        def describe_label(self, db, label_id, description):
            set_to[label_id] = description

        def create_label(self, db, setting, slug, label, description):
            created.append(label)

    daemon.apply_stored(db, cfg, None, Writer())
    daemon.describe_labels(db, cfg, None, Writer())
    assert sent == labels and set_to == described
    assert removed == {"PR_1": [], "PR_2": ["type: enhancement"]}
    assert {REPO: sorted(created)} == shown["write_label_descriptions"]["create"]


def test_the_description_page_with_only_new_labels(client, github, db, cfg):
    log_in(client, github)
    for tag in cfg.repos[0].tags[1:]:
        db.execute(
            "INSERT INTO label VALUES (?, ?, 'd73a4a', ?)", (REPO, tag.label, tag.description)
        )
    page = client.get("/settings/write_label_descriptions").text
    assert "Creates in r" in page and "No change." not in page
    first = cfg.repos[0].tags[0]
    db.execute(
        "INSERT INTO label VALUES (?, ?, 'd73a4a', ?)", (REPO, first.label, first.description)
    )
    page = client.get("/settings/write_label_descriptions").text
    assert "Creates in" not in page and "No change." in page


def test_the_page_of_a_github_write_says_what_no_poll_read(client, github, db):
    log_in(client, github)
    add_pr(db, 1)
    add_run(db, 1, labels={"by_model": [], "new": ["crash"], "withheld": False, "applied": False})
    page = client.get("/settings/write_labels").text
    assert "Labels of r not read yet" in page and "Removed labels not read yet" in page
    # With labels that no poll has read, the page cannot show all changes.
    assert "<form" not in page.split('<section class="write">')[1]
    client.app.app.state.can_write = True
    seen = views.write_changes(db, client.app.app.state.cfg, "write_labels")
    body = {"version": seen["version"], "text": seen["text"]}
    r = post(client, "/settings/write_labels", body)
    assert r.status_code == 422 and "are not read yet" in r.json()["errors"]["write"]
    assert assigner.settings(db)["write_labels"] == 0
    db.execute("INSERT INTO label VALUES (?, 'crash', 'd73a4a', NULL)", (REPO,))
    page = client.get("/settings/write_label_descriptions").text
    assert "Labels of r not read yet" not in page and "Not read yet" in page


def test_the_switch_of_each_reviewer(client, github, db, cfg):
    log_in(client, github, "bob")
    boxes = {
        "/me": '<input type="checkbox" name="apply_to_github" value="1"',
        "/reviewers": '<input name="Bob.apply_to_github" type="checkbox" value="1"',
    }
    for path, box in boxes.items():
        page = client.get(path).text
        assert "No GitHub App" in page and f"{box} disabled" in page, path
    client.app.app.state.can_write = True
    assert post(client, "/me", {"apply_to_github": "1"}).json() == {"ok": True}
    on = [r["login"] for r in assigner.reviewers(db, cfg) if r["apply_to_github"]]
    assert on == ["Bob"]
    for path, box in boxes.items():
        page = client.get(path).text
        assert "No GitHub App" not in page and f"{box} checked" in page, path
        assert "disabled" not in page.split(box)[1].split(">")[0], path


def test_one_field_saves(client, github, db, cfg):
    log_in(client, github, "bob")
    token = csrf(client)
    script = client.get("/static/app.js")
    assert script.status_code == 200 and "javascript" in script.headers["content-type"]

    def save(path, body):
        r = post(client, path, body, token)
        assert r.headers["content-type"] == "application/json", r.text
        return r.status_code, r.json()

    def audit():
        return db.execute("SELECT subject, old, new FROM audit ORDER BY id").fetchall()

    rows = len(audit())
    assert save("/settings", {"size_half": "300"}) == (200, {"ok": True, "changed": ["size_half"]})
    assert [tuple(a) for a in audit()[rows:]] == [("size_half", "400.0", "300.0")]
    assert save("/settings", {"size_half": "300"}) == (200, {"ok": True, "changed": []})
    error = {"errors": {"size_half": "Lines for halfway must be above 0"}}
    assert save("/settings", {"size_half": "0"}) == (422, error)
    assert save("/settings", {"size_half": "x"})[0] == 422
    assert assigner.settings(db)["size_half"] == 300 and len(audit()) == rows + 1

    # `/me` saves one field and keeps the others, also `paused`.
    assigner.set_reviewer(
        db, cfg, "Bob", queue_limit=3, timezone="Asia/Tokyo", paused=True, actor="test"
    )
    rows = len(audit())
    assert save("/me", {"queue_limit": "5"}) == (200, {"ok": True})
    assert save("/me", {"queue_limit": "5"}) == (200, {"ok": True})
    error = {"errors": {"timezone": "Mars/Base is not an IANA time zone"}}
    assert save("/me", {"timezone": "Mars/Base"}) == (422, error)
    error = {"errors": {"queue_limit": "Queue limit must be an integer 0 to 50"}}
    assert save("/me", {"queue_limit": "51"}) == (422, error)
    row = db.execute("SELECT * FROM reviewer WHERE login = 'Bob'").fetchone()
    assert (row["queue_limit"], row["timezone"], row["paused"]) == (5, "Asia/Tokyo", 1)
    assert [a["subject"] for a in audit()[rows:]] == ["Bob"]
    for paused in (0, 1):
        assert save("/me", {"paused": str(paused)}) == (200, {"ok": True})
        assert db.execute("SELECT paused FROM reviewer WHERE login = 'Bob'").fetchone()[0] == paused


def test_audit_values():
    assert web.fields('{"queue_limit": 3.0, "timezone": "UTC", "paused": false}') == (
        "queue_limit: 3\ntimezone: UTC\npaused: false"
    )
    assert web.fields('{"weight": 0.92201}') == "weight: 0.92"
    assert web.fields("400.0") == "400" and web.fields("0.5") == "0.5" and web.fields("x") == "x"
    rows = [{"old": None, "new": "1", "reason": None}, {"old": "2", "new": "3", "reason": ""}]
    assert views.audit_columns(rows) == ["old", "new"]


def test_setting_groups_hold_each_setting_once(db):
    groups = (*views.SETTING_GROUPS.values(), WRITES, ("prompt_paused",))
    keys = [key for keys in groups for key in keys]
    assert sorted(keys) == sorted(assigner.settings(db))
    assert set(keys) <= set(views.LABELS)


def test_me_validation(client, github, db, cfg):
    log_in(client, github, "bob")
    token = csrf(client)
    bad = [
        ({"queue_limit": "51", "timezone": "UTC"}, "Queue limit must be an integer 0 to 50"),
        ({"queue_limit": "x", "timezone": "UTC"}, "The value must be a number"),
        ({"queue_limit": "1e1", "timezone": "UTC"}, "The value must be a number"),
        ({"queue_limit": "3.5", "timezone": "UTC"}, "Queue limit must be an integer"),
        ({"queue_limit": "3", "timezone": "Mars/Base"}, "Mars/Base is not an IANA time zone"),
        ({"queue_limit": "3", "timezone": "UTC", "paused": "yes"}, "Paused must be 0 or 1"),
        ({"queue_limit": "3", "nope": "1"}, "nope is not a field"),
    ]
    for body, message in bad:
        r = post(client, "/me", body, token)
        assert r.status_code == 422 and message in "\n".join(r.json()["errors"].values()), body
    body = {
        "queue_limit": "7",
        "timezone": "Europe/Berlin",
        "schedule": "weekly",
        "paused": "1",
    }
    assert post(client, "/me", body, token).json() == {"ok": True}
    row = db.execute("SELECT * FROM reviewer WHERE login = 'Bob'").fetchone()
    assert {k: str(row[k]) for k in body} == body
    page = client.get("/me").text
    assert '<option value="Europe/Berlin" selected>' in page
    assert '<option value="weekly" selected>' in page
    assert '<optgroup label="Europe">' in page
    assert 'name="queue_limit" type="number" value="7" min="0" max="50" step="1"' in page
    assert 'name="paused" value="1" checked' in page
    # Each other reviewer stays as it was.
    alice = db.execute("SELECT * FROM reviewer WHERE login = 'alice'").fetchone()
    assert (alice["queue_limit"], alice["paused"]) == (3, 0)


def test_dispatch_buttons_dispatch_for_the_session_login(client, github, db, monkeypatch):
    for n in range(1, 6):
        add_pr(db, n)
        add_run(db, n)
    log_in(client, github, "ALICE")
    token = csrf(client)

    def picks(dispatch_id: int) -> list:
        return json.loads(
            db.execute("SELECT picks FROM dispatch WHERE id = ?", (dispatch_id,)).fetchone()[0]
        )

    def titled(dispatch_id: int) -> list:
        return [
            p | {"ref": f"{NAME}#{p['number']}", "title": f"PR {p['number']}"}
            for p in picks(dispatch_id)
        ]

    r = post(client, "/queue/one-more", {"reviewer": "Bob"}, token)
    assert r.json() == {"ok": True, "dispatch": 1, "picks": titled(1)} and len(picks(1)) == 1
    r = post(client, "/queue/fill", {"reviewer": "Bob"}, token)
    assert r.json() == {"ok": True, "dispatch": 2, "picks": titled(2)}
    rows = db.execute("SELECT reviewer, actor, kind, wanted FROM dispatch ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [
        ("alice", "alice", "one_more", 1),
        ("alice", "alice", "fill", 2),
    ]
    page = client.get("/dispatches/2").text
    assert "gives the stored picks" in page
    assert "size_half: 400\n" in page
    assert re.search(r'<h2>Pool</h2>\s+<details class="block">\n<summary>\d+ PRs?</summary>', page)
    queue = client.get("/queue").text
    picked = picks(1) + picks(2)
    assert len(picked) == 3
    # A full queue has nothing to fill.
    assert 'data-dispatch="/queue/fill" disabled>Fill<' in queue
    assert 'data-dispatch="/queues/alice/fill" disabled>Fill<' in client.get("/queues").text
    for p in picked:
        assert f'href="https://github.com/{p["repo"]}/pull/{p["number"]}"' in queue
        assert f'href="/pr/{REPO}/{p["number"]}"><span class="pr-title">PR ' in queue
    assert queue.count('source <span class="diff">') == 0 and queue.count("source 400") == 3
    # The text of the model is on the page of the PR.
    assert "summary</p>" not in queue and "finding" not in queue and "Security</span>" not in queue

    def fail(*args):
        raise ValueError("no PR")

    monkeypatch.setattr(web.assigner, "dispatch", fail)
    r = post(client, "/queue/one-more")
    assert r.status_code == 422 and r.json() == {"errors": {"dispatch": "no PR"}}


def test_a_dispatch_starts_with_a_sync(client, github, db, cfg):
    assigner.set_reviewer(db, cfg, "Bob", inherit_assignments=True, actor="a")
    human = {"login": "Bob", "by": "carol", "at": "2026-12-15T00:00:00Z", "human": True}
    add_pr(db, 1, assignees=[human])
    add_run(db, 1)
    log_in(client, github, "alice")
    assert post(client, "/queue/one-more").json()["picks"] == []
    rows = db.execute("SELECT reviewer, source FROM assignment").fetchall()
    assert [tuple(r) for r in rows] == [("Bob", "human")]


def test_fill_for_a_reviewer(client, github, db, cfg):
    for n in range(1, 4):
        add_pr(db, n)
        add_run(db, n)
    log_in(client, github, "alice")
    token = csrf(client)
    page = client.get("/queues").text
    assert 'data-dispatch="/queues/Bob/fill">Fill (' in page
    r = post(client, "/queues/bob/fill", {}, token)
    assert r.status_code == 200 and r.json()["dispatch"] == 1
    row = db.execute("SELECT reviewer, actor, kind FROM dispatch").fetchone()
    assert tuple(row) == ("Bob", "alice", "fill")
    r = post(client, "/queues/nobody/fill", {}, token)
    assert r.status_code == 422 and "not a reviewer" in r.json()["errors"]["dispatch"]
    assigner.set_reviewer(db, cfg, "Bob", paused=True, actor="test")
    r = post(client, "/queues/Bob/fill", {}, token)
    assert r.status_code == 422 and r.json() == {"errors": {"dispatch": "Bob is paused"}}
    assert 'data-dispatch="/queues/Bob/fill"' not in client.get("/queues").text


def test_fill_all(client, github, db, cfg):
    for n in range(1, 6):
        add_pr(db, n)
        add_run(db, n)
    assigner.set_reviewer(db, cfg, "Bob", paused=True, actor="test")
    # The sync runs first: it ends the assignment of a login that is not a reviewer.
    gone = add_assignment(db, 1, "gone")
    log_in(client, github, "alice")
    assert 'data-dispatch="/queues/fill-all"' in client.get("/queues").text
    r = post(client, "/queues/fill-all", {}, csrf(client))
    row = db.execute("SELECT state, end_reason FROM assignment WHERE id = ?", (gone,)).fetchone()
    assert tuple(row) == ("ended", "removed")
    got = r.json()["dispatches"]
    rows = db.execute("SELECT id, reviewer, actor, kind FROM dispatch").fetchall()
    assert {d["reviewer"] for d in got} == {r["reviewer"] for r in rows} == {"alice", "dan"}
    assert {(r["actor"], r["kind"]) for r in rows} == {("alice", "fill")}
    assert all(d["picks"] == views.picks(db, cfg, d["dispatch"]) for d in got)
    assert all(p["title"] == f"PR {p['number']}" for d in got for p in d["picks"])


def test_reviewer_fields_of_someone_else(client, github, db, cfg):
    log_in(client, github, "alice")
    token = csrf(client)
    page = client.get("/reviewers").text
    assert 'name="Bob.queue_limit"' in page and 'name="Bob.paused"' in page
    assert 'name="Bob.' not in client.get("/queues").text
    # `dan` has no write access.
    assert page.count("no write access") == 1
    row = "SELECT * FROM reviewer WHERE login = 'Bob'"
    before = dict(db.execute(row).fetchone())
    changes = {"queue_limit": "7", "schedule": "weekly", "paused": "1", "timezone": "Europe/Paris"}
    changes["apply_to_github"] = "1"
    for field, value in changes.items():
        assert post(client, "/reviewers", {f"Bob.{field}": value}, token).status_code == 200
    page = client.get("/reviewers").text.split('name="Bob.timezone"')[1].split("</tr>")[0]
    assert re.findall(r'value="([^"]+)" selected', page) == ["Europe/Paris", "weekly"]
    assert 'name="Bob.paused" type="checkbox" value="1" checked' in page
    bob = dict(db.execute(row).fetchone())
    new = {"queue_limit": 7, "schedule": "weekly", "paused": 1, "timezone": "Europe/Paris"}
    new["apply_to_github"] = 1
    assert bob == before | new
    audit = db.execute(
        "SELECT actor, subject FROM audit WHERE kind = 'reviewer' AND actor != 'config'"
    ).fetchall()
    assert [tuple(r) for r in audit] == [("alice", "Bob")] * 5
    for key, value, message in [
        ("bob.queue_limit", "2.5", "Queue limit must be an integer"),
        ("bob.queue_limit", "51", "integer 0 to 50"),
        ("bob.queue_limit", "x", "must be a number"),
        ("bob.timezone", "Mars/Base", "is not an IANA time zone"),
        ("bob.schedule", "hourly", "Refill must be one of daily"),
        ("bob.paused", "yes", "Paused must be 0 or 1"),
        ("bob.apply_to_github", "yes", "Apply assignments to GitHub must be 0 or 1"),
        ("bob.theme", "dark", "theme is not a field"),
        ("bob", "3", "bob is not a field"),
        ("eve.queue_limit", "3", "eve is not a reviewer"),
    ]:
        r = post(client, "/reviewers", {key: value}, token)
        assert r.status_code == 422 and message in r.json()["errors"][key], key
    assert dict(db.execute(row).fetchone()) == bob


def test_refresh(cfg, client, github, db, monkeypatch):
    monkeypatch.setattr(service, "WATCH_SECONDS", 0.01)
    add_pr(db, 1)
    log_in(client, github, "alice")
    token = csrf(client)
    pages = ("/queue", f"/pr/{REPO}/1")
    assert all('data-act="/refresh"' in client.get(path).text for path in pages)
    failures = [facts.Outage("x")]

    def refresh(db, cfg, client, now):
        assert client == "client"
        if failures:
            raise failures.pop()

    monkeypatch.setattr(facts, "refresh", refresh)
    loop = threading.Thread(target=service.run_refresh, args=(cfg, "client", threading.Event()))
    loop.start()
    try:
        r = post(client, "/refresh", token=token)
        assert r.status_code == 422 and "The refresh failed" in r.text
        assert post(client, "/refresh", token=token).json() == {"ok": True}
    finally:
        claude.STOP.set()
        loop.join()
    assert db.execute("SELECT count(*) FROM refresh_request").fetchone()[0] == 0


def test_a_refresh_with_no_worker_ends(client, github, db, monkeypatch):
    log_in(client, github, "alice")
    token = csrf(client)
    monkeypatch.setattr(web, "REFRESH_SECONDS", 0)
    r = post(client, "/refresh", token=token)
    assert r.status_code == 422 and "No answer from the worker" in r.text
    monkeypatch.setattr(web, "REFRESH_SECONDS", 60)
    client.app.app.state.stop.set()
    r = post(client, "/refresh", token=token)
    assert r.status_code == 422 and "The service stops" in r.text
    assert db.execute("SELECT count(*) FROM refresh_request").fetchone()[0] == 0


def test_huge_ids_give_404(client, github):
    log_in(client, github)
    big = "9" * 19
    for path in [f"/pr/{REPO}/{big}", f"/run/{big}", f"/dispatches/{big}"]:
        assert client.get(path).status_code == 404, path
    assert client.get(f"/pr/{REPO}/{'9' * 18}").status_code == 404


def test_no_slash_redirect(client):
    r = client.get("/queue/", headers={"Host": "evil.example"}, follow_redirects=False)
    assert r.status_code == 404 and "location" not in r.headers


def test_index_groups(client, github, db, cfg):
    # A classified draft and each PR with no public classification go to the second group, newest
    # first over all repositories.
    cfg.repos.append(Repo("o/other"))
    add_pr(db, 1, title="LIGHT", size=5000)
    add_run(db, 1)
    add_pr(db, 2, title="HEAVY")
    add_run(db, 2, described=True)
    add_pr(db, 3, draft=1, title="DRAFTPR", ready_at="2026-12-15T00:00:00Z")
    add_run(db, 3)
    add_pr(db, 4, title="FAILEDPR", ready_at="2026-12-11T00:00:00Z")
    add_run(db, 4, status="failed", text="first line\n")
    add_pr(db, 5, title="NEWPR", ready_at="2026-12-12T00:00:00Z")
    out = output(injection={"verdict": True, "quote": "q"})
    add_pr(db, 6, title="INJECTEDPR")
    add_run(db, 6, out=out)
    add_pr(db, 1, repo="o/other", title="OTHERPR", ready_at="2026-12-13T00:00:00Z")
    add_pr(db, 7, state="closed", title="CLOSEDPR")
    add_pr(db, 8, title="ENHANCEMENT", size=0)
    add_run(db, 8, out=output(type={"value": "enhancement", "confidence": "high", "reason": "r"}))
    assigner.set_settings(db, {"max_concurrent_runs": 1}, "alice")
    body = client.get("/").text
    top, bottom = body.split("<h2>Not classified</h2>")
    # By category, then by weight: 8 has the highest weight.
    assert re.findall(r"HEAVY|LIGHT|ENHANCEMENT", top) == ["HEAVY", "LIGHT", "ENHANCEMENT"]

    # Each category with a PR has its own table, closed, with its share and its statistics.
    def summaries() -> dict[str, str]:
        found = re.findall(
            r'<details class="category" id="([^"]+)"[^>]*>\n<summary>(.*?)</summary>',
            client.get("/").text,
            re.S,
        )
        return {name: " ".join(re.sub("<[^>]+>", "", text).split()) for name, text in found}

    assert summaries() == {
        "webgpu-bug": "WebGPU bug 17% of picks 2 PRs 2 No reviewer 7 days longest wait",
        "webgpu-enhancement": "WebGPU enhancement 8% of picks 1 PR 1 No reviewer"
        " 7 days longest wait",
        "not-classified": "Not classified 5 PRs 1 draft",
    }
    assert top.count("<tbody") == 2 and "AI-written" not in body
    add_assignment(db, 1, "Bob")
    # The assignment of a PR with an injection verdict is not in the statistics.
    add_assignment(db, 6, "Bob")
    texts = summaries()
    assert "2 PRs 1 No reviewer 1 Review requested 7 days" in texts["webgpu-bug"]
    assert texts["not-classified"] == "Not classified 5 PRs 1 draft"
    titles = re.findall(r"[A-Z]+PR\b", bottom)
    assert titles == ["DRAFTPR", "OTHERPR", "NEWPR", "FAILEDPR", "INJECTEDPR"]
    assert "(draft)" in bottom and "CLOSEDPR" not in body
    states = re.findall('data-label="State">(.*?)</td>', bottom)
    # The draft and the PR with an injection verdict have no place.
    place = "AI review: position {} in the queue, starts {}"
    places = [(2, "in about 5 min"), (1, "soon"), (3, "in about 10 min")]
    assert states == ["Not classified", *(place.format(*x) for x in places), "Not classified"]
    assert "run " not in bottom and "first line" not in bottom
    # A maintainer sees the reason and the run.
    log_in(client, github)
    bottom = client.get("/").text.split("<h2>Not classified</h2>")[1]
    for text in [
        "injection verdict",
        "position 3 in the queue",
        'href="/run/4"',
        'href="/run/5"',
        "first line",
        "draft</td>",
    ]:
        assert text in bottom, text
    assert "Not classified</td>" not in bottom


@pytest.mark.parametrize("findings", [[finding()], []])
def test_security_flag_is_invisible_on_public_pages(client, db, findings):
    for number, author in [(101, "carol"), (202, "erin")]:
        add_pr(db, number, author=author, title="Same title")
    for number, verdict in [(101, True), (202, False)]:
        security = {"verdict": verdict, "confidence": "high", "reason": f"{verdict}."}
        out = output(findings=findings, security=security)
        add_run(db, number, out=out, described=True)

    def normal(body: str) -> str:
        for old in ("101", "202"):
            body = body.replace(old, "N")
        body = re.sub(r'(/run/|run |"run_id":)[12]\b', r"\1N", body)
        return body.replace("carol", "A").replace("erin", "A")

    one, two = (client.get(f"/pr/{REPO}/{n}").text for n in (101, 202))
    assert "Same title" in one and ("Finding title" in one) == bool(findings) and one != two
    assert normal(one) == normal(two)
    one, two = (client.get(f"/api/pr/{REPO}/{n}").text for n in (101, 202))
    assert "Same title" in one and normal(one) == normal(two)
    one, two = (json.dumps(x) for x in client.get("/api/prs").json()["prs"])
    assert "Same title" in one and normal(one) == normal(two)
    rows = re.findall(r"<tr role=\"row\"[^>]*>\n<td.*?</tr>", client.get("/").text, re.S)
    assert len(rows) == 2 and rows[0] != rows[1]
    assert normal(rows[0]) == normal(rows[1])
    for n in (101, 202):
        add_assignment(db, n, "alice")
    slots = re.findall(r'<a class="slot.*?</a>', client.get("/queues").text)
    assert len(slots) == 2 and normal(slots[0]) == normal(slots[1])
    slots = client.get("/api/queues").json()["reviewers"][0]["groups"]["First review"]
    assert len(slots) == 2 and normal(json.dumps(slots[0])) == normal(json.dumps(slots[1]))


@pytest.mark.parametrize(
    ("phase", "reviewers", "line"),
    [
        ("No reviewer", [], "Waiting for a reviewer"),
        ("Review requested", [("a", "Review requested")], "Waiting for review by a"),
        (
            "Review requested",
            [("a", "Review requested"), ("b", "Commented"), ("c", "Review requested")],
            "Waiting for review by a and c",
        ),
        (
            "Review requested",
            [(x, "Review requested") for x in "abc"],
            "Waiting for review by a and 2 others",
        ),
        (
            "Waiting for author",
            [("a", "Commented"), ("b", "Changes requested")],
            "Waiting for author: re-request a and b when ready",
        ),
        (
            "Waiting for author",
            [("a", "Commented"), ("b", "Approved")],
            "Waiting for author: re-request a when ready",
        ),
        ("Approved", [("a", "Approved"), ("b", "Commented")], "Approved by a"),
        (views.FINAL, [("a", "Approved")], "Approved by a, needs a final approval"),
    ],
)
def test_the_status_line_says_whose_turn_it_is(phase, reviewers, line):
    people = [{"login": x, "status": status} for x, status in reviewers]
    view = {"draft": False, "classified": True, "ai_queue": None, "phase": phase}
    view["reviewers"] = people
    assert views.status_line(view | {"review": None}) == line


@pytest.mark.parametrize(
    ("blocking", "minor", "outdated", "text"),
    [
        (0, 0, False, "AI review: no findings"),
        (1, 0, False, "AI review: 1 possible problem"),
        (0, 1, False, "AI review: 1 minor problem"),
        (0, 3, False, "AI review: 3 minor problems"),
        (2, 1, True, "AI review of an older commit: 2 possible problems, 1 minor"),
    ],
)
def test_the_status_line_has_the_result_of_the_review(db, cfg, blocking, minor, outdated, text):
    add_pr(db, 1)
    found = [finding(blocking=True)] * blocking + [finding(blocking=False)] * minor
    add_run(db, 1, out=output(findings=found), head="old" if outdated else "h")
    # The run of a new head is not due yet.
    db.execute("UPDATE run SET started_at = '2026-12-17T00:00:00Z'")
    assert status_lines(db, cfg) == [f"Waiting for a reviewer · {text}"]


@pytest.mark.parametrize(
    ("place", "text"),
    [
        ({"running": True, "position": None, "minutes": None}, "AI review in progress"),
        ({"position": 1, "minutes": 0}, "AI review: position 1 in the queue, starts soon"),
        ({"minutes": 55}, "AI review: position 2 in the queue, starts in about 55 min"),
        ({"minutes": 130}, "AI review: position 2 in the queue, starts in about 2 h"),
        # The limits hold all runs.
        ({"minutes": None}, "AI review: position 2 in the queue"),
    ],
)
def test_the_status_line_has_the_place_in_the_run_queue(db, cfg, place, text):
    add_pr(db, 1)
    place = {"running": False, "position": 2, "trigger": MARK} | place
    view = views.public_pr(views.find_pr(db, REPO, 1), None, None, cfg, place=place)
    assert views.status_line(view) == text and MARK not in str(view)
    classified = view | {"classified": True, "phase": "No reviewer", "review": None}
    assert views.status_line(classified) == f"Waiting for a reviewer · New {text}"
    draft = {"draft": 1} | {
        k: v for k, v in dict(views.find_pr(db, REPO, 1)).items() if k != "draft"
    }
    assert views.public_pr(draft, None, None, cfg, place=place)["ai_queue"] is None


def status_lines(db, cfg) -> list[str]:
    settings = assigner.settings(db)
    found = views.index(db, cfg, settings, store.now(), detail=True)
    return [views.status_line(v) for v in found[0] + found[1]]


def test_the_status_line_has_only_public_values(db, cfg):
    """A PR with an injection verdict has the line of one with too many failed runs."""
    for n in (1, 2, 3):
        add_pr(db, n, draft=int(n == 3))
        add_assignment(db, n, "alice")
    injection = {"verdict": True, "quote": MARK}
    add_run(db, 1, out=output(MARK, injection=injection))
    for _ in range(cfg.max_failures):
        add_run(db, 2, status="failed", text=MARK)
    add_run(db, 3, out=output(MARK))
    lines = [
        views.NO_REVIEW,
        views.NO_REVIEW,
        "Draft: ready the PR to enter the review queue",
    ]
    assert sorted(status_lines(db, cfg)) == sorted(lines)


def test_the_names_of_the_repositories(client, db, cfg):
    cfg.repos += [Repo("o/r-native"), Repo("o/same"), Repo("p/same")]

    def short(text):
        return views.short_repos(cfg, text)

    assert short("Read o/r and o/r-native.") == "Read r and r-native."
    # Two repositories have the name, or the config has none of the slug.
    for text in ("o/same#1", "p/same", "x/r#1", "o/r-other", "o/r/x", "https://github.com/o/r/x"):
        assert short(text) == text
    assert short(None) is None
    add_pr(db, 1)
    assert "o/r" not in re.sub("<[^>]+>", "", client.get(f"/pr/{REPO}/1").text)


def test_freshness(client, db, cfg):
    cfg.repos.append(Repo("o/other"))
    body = client.get("/").text
    assert '<span>r: not read yet <span class="stale">(stale)</span></span>' in body
    # 3 poll intervals of 10 minutes: 30 minutes is fresh, 31 is stale.
    db.execute("INSERT INTO refresh (repo, at) VALUES ('o/r', '2026-12-17T11:30:00Z')")
    db.execute("INSERT INTO refresh (repo, at) VALUES ('o/other', '2026-12-17T11:29:00Z')")
    body = client.get("/").text
    time = '<time class="ago" datetime="2026-12-17T11:30:00Z" title="2026-12-17 11:30 UTC">'
    assert f"<span>r: read {time}30 min ago</time></span>" in body
    assert '31 min ago</time> <span class="stale">(stale)</span></span>' in body
    assert body.count("(stale)") == 1


def test_reason_is_invisible_on_public_pages(client, github, db):
    """PRs of the second group that differ only in private state give the same public pages: those
    that wait for a run, less their position, and those with no public result."""
    waiting, hidden = [101, 202, 505], [303, 404]
    numbers = waiting + hidden
    for n in numbers:
        add_pr(db, n, title="Same title")
    add_run(db, 202, status="failed", text=MARK)
    add_run(db, 303, out=output(MARK, injection={"verdict": True, "quote": "q"}), text=MARK)
    for _ in range(3):
        add_run(db, 404, status="failed", text=MARK)
    db.execute("INSERT INTO request VALUES (?, 505, 'alice', '2026-12-17T00:00:00Z')", (REPO,))
    # A dispatch gave PR 303 before its injection verdict.
    add_assignment(db, 303, "Bob")

    def normal(body: str) -> str:
        for n in numbers:
            body = body.replace(str(n), "N")
        body = re.sub(r"position \d in the queue, starts (soon|in about \d+ min)", "place", body)
        return re.sub(r'"position":\d,"minutes":\d+', "place", body)

    def check():
        for group in (waiting, hidden):
            pages = {normal(client.get(f"/pr/{REPO}/{n}").text) for n in group}
            assert len(pages) == 1 and MARK not in pages.pop()
            answers = {normal(client.get(f"/api/pr/{REPO}/{n}").text) for n in group}
            assert len(answers) == 1 and MARK not in answers.pop()
        body = client.get("/").text
        rows = re.findall(r"<tr role=\"row\"[^>]*>\n<td.*?</tr>", body, re.S)
        assert len(rows) == 5 and len({normal(r) for r in rows}) == 2
        assert MARK not in body
        found = client.get("/api/prs").json()["prs"]
        assert len(found) == 5
        found = {re.sub(r'"minutes": \d+', "", normal(json.dumps(x))) for x in found}
        assert len({re.sub(r'"position": \d', "", x) for x in found}) == 2
        body = client.get("/api/queues").text
        assert "303" not in body and '"active":0' in body and '"active":1' not in body
        # The version of a static file can contain the digits.
        body = re.sub(r"\?v=\w+", "", client.get("/queues").text)
        assert "303" not in body and "<b>0</b>/3" in body and "<b>1</b>" not in body

    check()
    log_in(client, github, "mallory")
    check()


def test_drafts_are_not_classified_on_public_pages(client, db):
    """A classified draft gives the same public pages as a draft with no run."""
    for n in (101, 202):
        add_pr(db, n, draft=1, title="Same title")
    add_run(db, 101)
    one, two = (client.get(f"/pr/{REPO}/{n}").text for n in (101, 202))
    assert one.replace("101", "N") == two.replace("202", "N")
    assert "<h2>Priority" not in one
    body = client.get("/").text
    assert body.count('data-label="State">Not classified</td>') == 2


def test_maintainer_pages(client, github, db):
    seed_private(db)
    log_in(client, github)
    page = client.get(f"/pr/{REPO}/1").text
    for text in ["Triage now", 'href="/queue/Bob">Bob</a>', f"{MARK}audit"]:
        assert text in page, text
    page = client.get("/run/2").text
    for field in [
        "system prompt",
        "input",
        "schema",
        "raw",
        "note",
        "toolinput",
        "result",
        "toolerror",
    ]:
        assert f"{MARK}{field}" in page, field
    assert "· 5 input</p>" in page
    assert f"{MARK}injection" in client.get("/needs-look").text
    assert "PR 3" in client.get("/needs-look").text
    assert f"{MARK}security" in client.get("/security").text
    assert "Bob" in client.get("/queues").text
    assert client.get("/dispatches").status_code == 200
    assert f"{MARK}excluded" in client.get("/dispatches/1").text
    assert client.get("/run/99").status_code == 404
    assert client.get(f"/pr/{REPO}/99").status_code == 404


def nav(client):
    """The path and the name of each item of the header."""
    items = re.search(r"<nav[^>]*>(.*?)</nav>", client.get("/").text, re.S)[1]
    return re.findall(r'<a href="([^"]+)"[^>]*>([^<]+)</a>', items)


def test_header(client, github, db):
    public = [("/", "PRs"), ("/queues", "Queues")]
    assert nav(client) == public
    log_in(client, github, "mallory")
    assert nav(client) == public
    log_in(client, github)
    mine = [("/", "PRs"), ("/queue", "My queue"), ("/queues", "Queues"), ("/security", "Security")]
    assert nav(client) == [*mine, ("/status", "Service")]
    # PR 2 has an injection, and PR 3 has three failed runs.
    seed_private(db)
    assert nav(client) == [*mine, ("/needs-look", "Needs a look (2)"), ("/status", "Service")]


def test_the_queries_of_a_page_do_not_grow_with_the_prs(client, github, db, monkeypatch):
    queries = []
    connect = store.connect

    def traced(path):
        found = connect(path)
        found.set_trace_callback(queries.append)
        return found

    monkeypatch.setattr(store, "connect", traced)

    def count(path: str) -> int:
        queries.clear()
        assert client.get(path).status_code == 200
        return len(queries)

    def counts() -> list[int]:
        pages = ("/", "/queues", "/contributor/carol", "/api/prs", "/api/queues")
        public = [count(p) for p in pages]
        log_in(client, github)
        pages = ("/", "/status", "/security", "/needs-look", "/activity")
        pages += ("/api/prs", "/api/queues", "/api/status", "/api/security", "/api/needs-look")
        private = [count(p) for p in pages]
        client.cookies.clear()
        return public + private

    # PRs with a classification, drafts, PRs with no run, and PRs with an injection.
    hostile = output(injection={"verdict": True, "quote": "q"})
    for n in range(1, 25):
        add_pr(db, n, draft=int(n % 4 == 1))
        if n % 4 != 2:
            add_run(db, n, out=hostile if n % 4 == 3 else None)
        if n == 8:
            few = counts()
    assert counts() == few


def test_each_service_page_has_the_tabs(client, github, db):
    log_in(client, github)
    seed_private(db)
    details = {"/run/1": "/runs", "/dispatches/1": "/dispatches"}
    for path, tab in {t: t for t in web.TABS}.items() | details.items():
        page = client.get(path)
        assert page.status_code == 200 and page.text.count("<h1>Service</h1>") == 1, path
        tabs = re.search(r'<nav class="tabs".*?</nav>', page.text, re.S)[0]
        assert re.findall(r'href="([^"]+)"', tabs) == list(web.TABS)
        current = "page" if path == tab else "true"
        assert re.findall(r'href="([^"]+)"[^>]*aria-current="(\w+)"', tabs) == [(tab, current)]
        assert re.search(r'aria-current="\w+">Service</a>', page.text)
    assert 'class="tabs"' not in client.get("/security").text


def test_curves(db):
    s = assigner.settings(db) | {"author_floor": 0.5, "author_half": 3, "wait_days": 100}
    for title in ("Size", "Author", "Concurrency", "Wait"):
        points = views.curve(title, s)["points"]
        assert (points[0]["x"], points[-1]["x"]) == (5, 95)
        assert all(25 <= p["y"] <= 110 for p in points)
    author = {p["at"]: p["value"] for p in views.curve("Author", s)["points"] if p["label"]}
    assert author == pytest.approx({0: 0.5, 1: 0.625, 2: 0.7, 3: 0.75, 5: 0.8125, 10: 23 / 26})
    # The top of the chart is the highest value, or 1.
    wait = views.curve("Wait", s | {"wait_cap": 4})
    assert wait["one"] == pytest.approx(110 - 85 / 4) and wait["points"][-1]["y"] == 25
    assert views.curve("Wait", s | {"wait_cap": 0.5})["one"] == 25
    assert views.curve("Shares", s) is None


def test_shares(client, github, db, cfg):
    s = assigner.settings(db)
    keys = views.SETTING_GROUPS["Shares"]
    got = views.shares(s | dict(zip(keys, (4, 2, 1, 0, 1), strict=True)))
    assert [(x["name"], x["x"], x["percent"]) for x in got] == [
        ("maintainer", 0, 50),
        ("WebGPU bug", 50, 25),
        ("native bug", 75, 12.5),
        ("WebGPU enhancement", 87.5, 0),
        ("native enhancement", 87.5, 12.5),
    ]
    assert [x["percent"] for x in views.shares(s | dict.fromkeys(keys, 0))] == [0] * 5
    small = views.shares(s | dict(zip(keys, (300, 300, 1, 1, 0), strict=True)))
    macros = web.templates(cfg).get_template("macros.html.jinja").module
    bars = macros.share_bars(small)
    assert "native bug <b>&lt;1%</b>" in bars and "native enhancement <b>0%</b>" in bars
    log_in(client, github)
    values = dict(zip(keys, ("4", "3", "1", "0", "0"), strict=True))
    values |= {"size_floor": "0.5", "size_half": "400", "author_floor": "0.5", "author_half": "3"}
    values |= {"concurrency_half": "2", "wait_cap": "1.5", "wait_days": "180"}
    assert post(client, "/settings", values).json()["ok"]
    page = client.get("/settings").text
    names = ["Shares", "Size", "Author", "Concurrency", "Wait", "writes"]
    assert re.findall(r'data-live="([^"]+)"', page) == names
    for formula in (
        "weight = size × author × concurrency × wait",
        "0.5 + 0.5 / (1 + lines / 400)",
        "0.5 + 0.5 × merged / (merged + 3)",
        "1 / (1 + (rank − 1) / 2)",
        "min(1.5, 1 + days / 180)",
    ):
        assert f"<code>{formula}</code>" in page
    # A visitor sees no curve; test_index_groups has the shares on `/`.
    post(client, "/logout")
    visitor = client.get("/").text
    bar = '<rect class="share_native_bug" x="87.5%" width="12.5%" height="100%" rx="4">'
    assert bar in page and "native bug <b>12%</b>" in page
    assert "Log in with GitHub" in visitor and 'class="curve"' not in visitor


def test_theme(client, github, db):
    def scheme(path):
        return re.search(r'<meta name="color-scheme" content="([^"]*)">', client.get(path).text)[1]

    add_pr(db, 1)
    assert scheme("/") == "light dark"
    log_in(client, github)
    token = csrf(client)
    for theme, content in (("dark", "dark"), ("light", "light"), ("system", "light dark")):
        assert post(client, "/me", {"theme": theme}, token).json() == {"ok": True}
        assert f'<option value="{theme}" selected>' in client.get("/me").text
        for path in ("/", "/me", f"/pr/{REPO}/1", f"/pr/{REPO}/99"):
            assert scheme(path) == content, path
    r = post(client, "/me", {"theme": "blue"}, token)
    assert (r.status_code, r.json()["errors"]) == (
        422,
        {"theme": "Theme must be system, light or dark"},
    )


def test_the_api_gives_the_private_part_to_a_maintainer_only(client, github, db, cfg):
    seed_private(db)
    url = f"/api/pr/{REPO}/1"

    def get(token=None, path=url):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        answer = client.get(path, headers=headers)
        return answer.status_code, answer.json()

    status, public = get()
    assert status == 200 and public["private"] is None and public["review"]["findings"]
    assert public["url"] == f"https://github.com/{REPO}/pull/1" and public["head_sha"] == "h"
    assert (public["refreshed_at"], public["stale"]) == (None, True)
    alice = cfg.reviewer("alice")
    old, token = auth.new_api_token(db, alice), auth.new_api_token(db, alice)
    status, value = get(token)
    private = value["private"]
    assert (status, value | {"private": None, "post": None}) == (200, public)
    assert private["output"]["security"]["verdict"] is True and private["priority"]
    assert private["runs"][0]["id"] == private["run_id"] and "input" not in private["runs"][0]
    # PR 2 has no public text.
    _, other = get(token, f"/api/pr/{REPO}/2")
    [related] = other["private"]["related"]
    assert "text" not in other and related["href"] == f"https://github.com/{REPO}/issues/9"
    # A wrong token does not become a visitor.
    invalid = (401, {"error": "The token is not valid."})
    assert get(old) == get("x") == invalid
    # The token opens no other route.
    header = {"Authorization": f"Bearer {token}"}
    assert client.get("/runs", headers=header).status_code == 404
    assert client.post("/queue/fill", json={}, headers=header).status_code == 404
    assert get(path=f"/api/pr/{REPO}/99") == get(path="/api/x") == (404, {"error": "Not found."})
    # The session of a maintainer also gives it, but not that of another user.
    log_in(client, github, "mallory")
    assert get()[1] == public
    log_in(client, github)
    assert get()[1] == value and get("x") == invalid
    cfg.reviewers = [r for r in cfg.reviewers if r.id != 1]
    assert get(token) == invalid
    assert token not in "".join(db.iterdump())


def test_a_reviewer_makes_and_deletes_an_api_token(client, github, db, cfg):
    seed_private(db)

    def private(token):
        answer = client.get(f"/api/pr/{REPO}/1", headers={"Authorization": f"Bearer {token}"})
        return answer.status_code == 200 and bool(answer.json()["private"])

    log_in(client, github, "mallory")
    for path in ("/me/token", "/me/token/delete"):
        assert post(client, path).status_code == 404
    log_in(client, github)
    assert client.post("/me/token", json={}).status_code == 403
    assert not db.execute("SELECT 1 FROM api_token").fetchone()
    assert "/me/token/delete" not in client.get("/me").text
    old = post(client, "/me/token").json()["token"]
    assert private(old)
    page = client.get("/me").text
    assert "/me/token/delete" in page and old not in page
    token = post(client, "/me/token").json()["token"]
    assert private(token) and not private(old)
    # The delete of no token writes no audit row.
    for _ in range(2):
        assert post(client, "/me/token/delete").json() == {"ok": True}
    assert not private(token)
    rows = db.execute("SELECT * FROM audit WHERE new LIKE '%api_token%'").fetchall()
    assert all(store.parse(r["at"]) for r in rows)
    assert [(r["actor"], r["subject"], r["new"]) for r in rows] == [
        ("alice", "alice", f'{{"api_token": "{change}"}}') for change in ("new", "new", "deleted")
    ]
    assert token not in "".join(db.iterdump())


def strict(schema):
    """The schema with no other field allowed in each object with named fields."""
    if isinstance(schema, list):
        return [strict(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: strict(v) for k, v in schema.items()}
    return out | {"additionalProperties": False} if "required" in schema else out


def bearer(db, cfg) -> dict:
    """The header with a new token of alice."""
    token = auth.new_api_token(db, cfg.reviewer("alice"))
    return {"Authorization": f"Bearer {token}"}


def check_schema(document: dict, method: str, template: str, answer) -> None:
    """Check the body of `answer` against the schema of its status in the OpenAPI document."""
    operation = document["paths"][template.replace(":int", "")][method.lower()]
    content = operation["responses"][str(answer.status_code)]["content"]
    schema = strict({"allOf": [content["application/json"]["schema"]]})
    schema["components"] = strict(document["components"])
    errors = jsonschema.Draft202012Validator(schema).iter_errors(answer.json())
    assert not [f"{template} {e.json_path}: {e.message}" for e in errors]


def seed_service(db, cfg):
    """`seed_private`, and rows for the other parts of the answers."""
    cfg.repos[0].path_labels.append(PathLabel("area: ci", ["ci/**"]))
    seed_private(db)
    add_pr(db, 4, draft=1)
    add_pr(db, 5, assignees=[{"login": "x", "by": "x", "at": "2026-12-16T00:00:00Z", "human": 1}])
    review = {"by": "dan", "at": "2026-12-17T00:00:00Z", "state": "APPROVED", "head": "h"}
    add_pr(db, 6, reviews=[review])
    findings = [finding(start_line=1, line=2, suggestion="x\n"), finding(), finding()]
    run_id = add_run(db, 6, out=output(findings=findings))
    add_pr(db, 7)
    add_run(db, 7, status="running")
    add_assignment(db, 6, "alice")
    end = (
        "UPDATE assignment SET state = 'ended', end_reason = 'given_back', ended_at = active_since"
    )
    db.execute(f"{end} WHERE id = ?", (add_assignment(db, 5, "alice"),))
    db.execute("INSERT INTO request VALUES (?, 5, 'alice', '2026-12-17T00:00:00Z')", (REPO,))
    db.execute(
        "INSERT INTO pr_order VALUES (?, 'carol', '[7, 6, 5, 3, 2, 1]', 'carol', ?)",
        (REPO, "2026-12-16T00:00:00Z"),
    )
    db.execute("INSERT INTO label VALUES (?, 'crash', 'd73a4a', 'Old.')", (REPO,))
    db.execute("INSERT INTO refresh VALUES (?, '2026-12-17T11:59:00Z')", (REPO,))
    db.execute("INSERT INTO github_limit VALUES ('core', 5000, 4000, '2026-12-17T13:00:00Z')")
    add_daemon(db, "2026-12-17T11:59:00Z", due="2026-12-17T12:10:00Z")
    assigner.dispatch(db, cfg, "alice", "one_more", "alice", store.now())
    assigner.set_settings(db, {"size_half": 300, "auto_reviews": 1}, "alice")
    db.execute("UPDATE pr SET author_id = 99")
    # On PR 6: a post that failed, one that is on GitHub, and a finding with none.
    pr = db.execute("SELECT * FROM pr WHERE number = 6").fetchone()
    for n, status in enumerate(("failed", "posted")):
        who = {"user_id": 1, "maintainer": True, "repos": []}
        posting.queue(db, pr, run_id, {n: None}, "alice", store.now(), **who)
        db.execute(
            "UPDATE post SET status = ?, error = 'Refused.', url = 'https://github.com/x'"
            " WHERE status = 'waiting'",
            (status,),
        )
    loop = activity.Loop("Runs", (REPO, 7), "review", since=1_797_000_000.5)
    db.execute("INSERT INTO activity VALUES (1, ?)", (json.dumps([vars(loop)]),))
    line = {"id": 7, "at": 1_797_000_000.5, "level": "INFO", "loop": "", "text": "x", "trace": ""}
    db.execute("INSERT INTO log VALUES (7, ?)", (json.dumps(line),))


# The fields of the data of the pages that `api.pick` leaves out, by their place in the answer. The
# pages do not show them, they only format a page, or an answer has them in another form or place.
DAEMON = "docs_bytes git_bytes id login"
RUN_ROW = "cuts docs input labels origins output prompt_sha prompt_version schema"
BOARD = "apply_to_github free inherit_assignments local resumed_at schedule slots theme"
TOKENS = "cache_creation_input_tokens cache_read_input_tokens input_tokens output_tokens"
LEFT_OUT = {
    "/prs categories": "x",
    "/pr/{owner}/{name}/{number:int} private": "entry said",
    "/pr/{owner}/{name}/{number:int} private review findings": "diff",
    "/pr/{owner}/{name}/{number:int} review findings": "diff",
    "/pr/{owner}/{name}/{number:int} private runs": f"{RUN_ROW} system_prompt trees number repo",
    "/contributor/{login} repos order": "author numbers repo",
    "/needs-look prs": "url",
    "/queues reviewers": "slots",
    "/queues private reviewers": BOARD,
    "/queue queue": BOARD,
    "/queue/{login} queue": BOARD,
    "/dispatches/{id:int}": "skips write_free",
    "/runs runs": f"{TOKENS} thinking_tokens",
    "/runs waiting": "running start",
    "/run/{id:int}": "cuts error input labels origins output trigger",
    "/run/{id:int} attempts": "errors raw_output run_id tool_calls transcript turns unmatched"
    " usage",
    "/run/{id:int} findings": "anchor diff",
    "/run/{id:int} sections": "id short",
    "/run/{id:int} text": "at findings model",
    "/run/{id:int} usage": "cached read_in",
    "/run/{id:int} private": "run said seconds sections usage",
    "/run/{id:int} private attempts": "cost_usd duration_ms failed run_id tokens turns unmatched"
    " usage",
    "/status": "prompt",
    "/status daemon": DAEMON,
    "/status subscription": "updated_at",
    "/activity daemon": DAEMON,
    "/activity subscription": "updated_at",
    "/me": "free resumed_at",
    "/reviewers reviewers": "free resumed_at theme",
    "/settings categories": "x",
}


def left_out(schema: dict, value, at: str) -> dict[str, set[str]]:
    """The fields of `value` that `api.pick` leaves out, by their place in the answer `at`."""
    schema, out = api.resolve(schema), defaultdict(set)
    if value is None:
        return out
    found = []
    if fields := schema.get("properties"):
        out[at] = value.keys() - fields.keys()
        found = [(fields[k], value[k], f"{at} {k}") for k in fields.keys() & value.keys()]
    elif s := schema.get("additionalProperties"):
        found = [(s, v, at) for v in value.values()]
    elif s := schema.get("items"):
        found = [(s, v, at) for v in value]
    for args in found:
        for place, names in left_out(*args).items():
            out[place] |= names
    return out


def test_each_answer_of_the_api_has_its_schema(client, github, db, cfg, monkeypatch):
    seed_service(db, cfg)
    document = client.get("/api/openapi.json").json()
    found = defaultdict(set)
    pick = api.pick

    def spy(schema, value):
        # `pick` calls itself for the parts of an answer.
        if schema is e.answer:
            for place, names in left_out(schema, value, e.path).items():
                found[place] |= names
        return pick(schema, value)

    monkeypatch.setattr(api, "pick", spy)
    client.app.app.state.can_write = True
    token = bearer(db, cfg)
    ids = {"/api/run/{id:int}": range(1, 9), "/api/dispatches/{id:int}": (1, 2)}
    for e in api.ENDPOINTS:
        if e.method != "GET" or e.answer is None:
            continue
        paths = [
            e.url.replace("{owner}/{name}/{number:int}", f"{REPO}/{n}")
            .replace("{login}", "carol" if "contributor" in e.path else "bob")
            .replace("{id:int}", str(n))
            .replace("{key}", key)
            for n in ids.get(e.url, range(1, 8))
            for key in ("write_labels", "write_label_descriptions")
        ]
        for path in dict.fromkeys(paths):
            public, full = client.get(path), client.get(path, headers=token)
            assert full.status_code == 200, path
            assert public.status_code == 200 or e.who == web.MAINTAINER or "/run/" in path, path
            for answer in (public, full):
                check_schema(document, "GET", e.url, answer)
            if public.status_code == 200 and "private" in public.json():
                # A maintainer gets the public view, the private part and the state of the posts.
                own = {"private": None} | ({"post": None} if "/pr/" in path else {})
                assert public.json() == full.json() | own, path
                assert full.json()["private"], path
                # The input of a run is public.
                inputs = {"system_prompt", "schema", "sections", "trees", "docs"}
                shown = {k: v for k, v in public.json().items() if k not in inputs}
                assert MARK not in json.dumps(shown), path
    assert {k: v for k, v in found.items() if v} == {k: set(v.split()) for k, v in LEFT_OUT.items()}


def test_a_post_with_a_token(client, github, db, cfg, monkeypatch):
    monkeypatch.setattr(web, "REFRESH_SECONDS", 0)
    seed_service(db, cfg)
    document = client.get("/api/openapi.json").json()
    token = bearer(db, cfg)

    def send(path, body=None, headers=token):
        return client.post(f"/api{path}", json=body or {}, headers=headers)

    # Each write reaches its handler with no CSRF token.
    for e in api.ENDPOINTS:
        if e.method == "POST":
            path = e.path.replace("{owner}/{name}/{number:int}", f"{REPO}/1")
            path = path.replace("{owner}/{name}", REPO).replace("{login}", "carol")
            path = path.replace("{id:int}", "1").replace("{key}", "write_labels")
            assert send(path, headers={}).status_code == 404, path
            assert send(path, headers={"Authorization": "Bearer x"}).status_code == 401, path
            answer = send(path)
            assert answer.status_code in (200, 422), path
            check_schema(document, "POST", e.url, answer)
    assert send("/me", {"timezone": "Asia/Tokyo"}).json() == {"ok": True}
    assert client.get("/api/me", headers=token).json()["timezone"] == "Asia/Tokyo"
    answer = send("/settings", {"size_half": "5"})
    check_schema(document, "POST", "/api/settings", answer)
    assert answer.json() == {"ok": True, "changed": ["size_half"]}
    assert send("/settings", {"size_half": "x"}).status_code == 422
    row = db.execute("SELECT actor, subject FROM audit ORDER BY id DESC").fetchone()
    assert tuple(row) == ("alice", "size_half")
    # The body must be JSON with text values, and not too large.
    refused = [send("/settings", {"size_half": 5}), send("/me", {"timezone": "x" * 65_536})]
    text = token | {"Content-Type": "text/plain"}
    refused.append(client.post("/api/settings", content=b"{}", headers=text))
    for answer in refused:
        assert (answer.status_code, answer.json()) == (
            403,
            {"errors": {"request": web.BAD_REQUEST}},
        )
    # A wrong path has a JSON error.
    answer = send("/contributor/carol/x/y/reset")
    assert (answer.status_code, answer.json()) == (404, {"error": "Not found."})


def test_a_post_of_a_session_to_the_api(client, github, db):
    owned(db)
    url = f"/api/contributor/carol/{REPO}/order"
    log_in(client, github, "carol")
    assert client.post(url, json={"order": "3 1 2"}).status_code == 403
    assert post(client, url, {"order": "3 1 2"}).json() == {"ok": True}
    [repo] = client.get("/api/contributor/carol").json()["repos"]
    assert [p["number"] for p in repo["prs"]] == [3, 1, 2] and repo["can_order"]
    assert repo["order"] == {"actor": "carol", "at": "2026-12-17T12:00:00Z"}
    assert post(client, "/api/queue/fill").status_code == 404
    # Another account gets what the page gives it.
    github.ids["mallory"] = 7
    log_in(client, github, "mallory")
    assert post(client, url, {"order": "1 2 3"}).status_code == 404
    assert not client.get("/api/contributor/carol").json()["repos"][0]["can_order"]
    log_in(client, github)
    assert client.post("/api/queue/fill", json={}).status_code == 403
    assert post(client, "/api/queue/fill").json()["ok"]
    post(client, "/public-view/start")
    assert client.get("/api/me").status_code == 404


def test_other_origins_read_the_api_only(cfg, client, github, db):
    add_pr(db, 1)
    origin = {"Origin": "https://example.com"}

    def allowed(c, path, headers=()) -> dict:
        found = c.get(path, headers=origin | dict(headers)).headers
        return {k: v for k, v in found.items() if k.startswith("access-control-")}

    every = {"access-control-allow-origin": "*"}
    paths = ("/api/prs", f"/api/pr/{REPO}/1", "/api/queue", "/api/nope", "/api/openapi.json")
    for path in paths:
        assert allowed(client, path) == every, path
    assert allowed(client, "/api/prs", {"Authorization": "Bearer x"}) == every
    for path in ("/", "/queues", "/changes", "/me", "/static/app.js"):
        assert not allowed(client, path), path
    answer = client.options("/api/queue/fill", headers=origin)
    assert answer.status_code == 204
    assert answer.headers["access-control-allow-headers"] == "Authorization, Content-Type"
    assert answer.headers["access-control-allow-methods"] == "GET, POST"
    assert "access-control-allow-credentials" not in answer.headers
    assert "access-control-allow-origin" not in client.options("/queue/fill").headers
    # With dev login, each request is of a maintainer, so another origin needs a token.
    with dev_client(cfg) as dev:
        assert dev.get("/api/me").status_code == 200 and not allowed(dev, "/api/me")
        assert allowed(dev, "/api/me", bearer(db, cfg)) == every


def test_the_document_of_the_api(client):
    document = client.get("/api/openapi.json").json()
    shapes = document["components"]["schemas"]
    refs = set(re.findall(r'"#/components/schemas/(\w+)"', json.dumps(document)))
    assert refs == set(shapes)
    for name, schema in shapes.items():
        jsonschema.Draft202012Validator.check_schema(schema)
        assert schema["properties"], name
    operations = [o for path in document["paths"].values() for o in path.values()]
    assert len({o["operationId"] for o in operations}) == len(operations) == len(api.ENDPOINTS)
    page = client.get("/api").text
    for e in api.ENDPOINTS:
        assert f"<code>{e.method} {e.url.replace(':int', '')}</code>" in page
    links = set(re.findall(r'href="#(\w+)"', page))
    assert links <= set(re.findall(r'id="(\w+)"', page)) and "PR" in links
    assert '<a href="/api">API</a>' in client.get("/").text


@pytest.mark.parametrize("dev", [False, True])
def test_public_view(cfg, client, github, db, dev):
    seed_private(db)
    pages = ["/", "/queues", f"/pr/{REPO}/1"]
    main = re.compile("<main.*</main>", re.S)
    visitor = [main.search(client.get(path).text)[0] for path in pages]
    if dev:
        client = dev_client(cfg)
    else:
        log_in(client, github)
    assert "Exit public view" not in client.get("/").text
    # Only the settings of the person have the button. It leaves `/me`, which then gives 404.
    assert 'data-act="/public-view/start" data-to="/"' in client.get("/me").text
    assert not any("/public-view/" in client.get(path).text for path in (*pages, "/queue"))
    assert post(client, "/public-view/start").json() == {"ok": True}
    assert [main.search(client.get(path).text)[0] for path in pages] == visitor
    page = client.get("/").text
    assert "Exit public view" in page and "alice" not in page.split("<main")[0]
    assert "Log in with GitHub" not in page and '"/queue"' not in page
    assert all("/public-view/stop" in client.get(path).text for path in (*pages, "/me", "/queue"))
    assert client.get("/queue").status_code == 404
    assert post(client, "/queue/fill").status_code == 404
    assert post(client, "/public-view/stop").json() == {"ok": True}
    assert client.get("/queue").status_code == 200


@pytest.mark.parametrize(
    "env,message",
    [
        ({"TRIAGE_OAUTH_CLIENT_SECRET": "x"}, "TRIAGE_SESSION_SECRET"),
        (ENV | {"TRIAGE_SESSION_SECRET": "s" * 31}, "TRIAGE_SESSION_SECRET"),
        ({"TRIAGE_SESSION_SECRET": "s" * 32}, "TRIAGE_OAUTH_CLIENT_SECRET"),
        (ENV | {"TRIAGE_OAUTH_CLIENT_SECRET": ""}, "TRIAGE_OAUTH_CLIENT_SECRET"),
    ],
)
def test_startup_refusals(cfg, env, message):
    with pytest.raises(SystemExit, match=message):
        create_app(cfg, env=env)


def dev_client(cfg, login="alice") -> TestClient:
    """A client of the app with dev login, from a LAN peer, with no secret set."""
    cfg.web.public_per_ip_per_minute = 10_000
    app = create_app(cfg, env={}, dev_login=login)
    return TestClient(app, base_url="http://192.168.1.20:8000", client=("192.168.1.30", 50000))


def test_dev_login(cfg, db, monkeypatch):
    monkeypatch.setattr(web, "CHANGES_END", 0)
    seed_private(db)
    with dev_client(cfg, "ALICE") as client:
        # Not `Secure`: browsers drop a `Secure` cookie over http.
        cookie = client.get("/").headers["set-cookie"].lower()
        assert "httponly" in cookie and "secure" not in cookie
        for method, path, who in paths():
            if who == "maintainer" and method == "GET" and path not in ("/run/1", "/dispatches/1"):
                assert client.get(path).status_code == 200, path
        assert client.get("/run/1").status_code == 200
        assert f"{MARK}excluded" in client.get("/dispatches/1").text
        assert "Log out" not in client.get("/queue").text
        assert client.get("/login").status_code == 404
        assert client.get("/auth/callback").status_code == 404
        # Dev login does not remove the CSRF check.
        assert client.post("/settings", json={"size_half": "5"}).status_code == 403
        assert assigner.settings(db)["size_half"] == 400


def test_dev_login_startup_refusals(cfg):
    with pytest.raises(SystemExit, match="--dev-login"):
        create_app(cfg, env={}, dev_login="mallory")


def add_assignment(db, number, reviewer, source="dispatch", state="active") -> int:
    return db.execute(
        "INSERT INTO assignment (repo, number, reviewer, source, state, created_at, active_since)"
        " VALUES (?, ?, ?, ?, ?, '2026-12-16T00:00:00Z', '2026-12-16T00:00:00Z')",
        (REPO, number, reviewer, source, state),
    ).lastrowid


def test_queue_slots(client, github, db):
    for n in range(1, 8):
        add_pr(db, n)
    add_run(db, 1)
    db.execute("UPDATE run SET status = 'running', output = NULL")
    for n, source in [(1, "dispatch"), (2, "manual"), (3, "human"), (4, "dispatch")]:
        add_assignment(db, n, "alice", source)
    add_assignment(db, 5, "alice")
    add_assignment(db, 6, "alice", state="reviewed")
    add_assignment(db, 7, "Bob", state="reviewed")
    log_in(client, github)
    page = client.get("/queues").text
    alice, bob, dan = re.split(r'<div class="board[ "]', page)[1:]
    # The limit is 3: the two newest are over it.
    slots = re.findall(r'class="slot( over)?" href="/pr/o/r/(\d)"', alice)
    assert slots == [("", "1"), ("", "2"), ("", "3"), (" over", "4"), (" over", "5")]
    assert 'class="slot free"' not in alice and '<span class="count over"><b>5</b>/3' in alice
    assert f'aria-label="{NAME}#5 PR 5, over the limit"' in alice
    assert re.findall(r'>([^<>]+)</span><a class="slot( ok| warn)" href="/pr/o/r/(\d)"', alice) == [
        ("Waiting for author", " warn", "6")
    ]
    assert bob.count('class="slot free"') == 3 and ">r#7</a>" in bob and "count over" not in bob
    assert "no write access" in dan and "no write access" not in alice
    # The system state: 6 PRs wait for a first run, 1 run is running, the pool is empty.
    stats = re.findall(r"<b>(\d+)</b><span>([^<]+)</span>", client.get("/status").text)
    assert stats == [
        ("0", "PRs in the pool"),
        ("6", "wait for a first run"),
        ("0", "wait for a retry"),
        ("0", "wait for a run of a new head"),
        ("1", "runs in progress"),
    ]
    page = client.get("/queue").text
    groups = re.findall(r'<h2>([^<]+) <span class="count">(\d+)</span></h2>', page)
    assert groups == [("First review", "5"), ("Waiting for author", "1")]
    # A draft uses no slot.
    db.execute("UPDATE pr SET draft = 1 WHERE number = 1")
    alice = re.split(r'<div class="board[ "]', client.get("/queues").text)[1]
    assert alice.count('href="/pr/o/r/') == 6 and ">Draft</span>" in alice
    assert '<h2>Draft <span class="count">1</span></h2>' in client.get("/queue").text


def test_first_review_and_re_review(client, github, db):
    before, after = "2026-12-15T00:00:00Z", "2026-12-17T00:00:00Z"
    reviews = [("Alice", before), ("ALICE", before), ("alice", after), ("Bob", before)]
    for n, (by, at) in enumerate(reviews, 1):
        review = {"by": by, "at": at, "state": "COMMENTED", "head": "h"}
        add_pr(db, n, reviews=[review])
        add_assignment(db, n, "alice")
    log_in(client, github)
    # A review of an earlier round makes a re-review.
    want = {"First review": ["3", "4"], "Re-review": ["1", "2"]}
    page = client.get("/queue").text
    for name, items in want.items():
        part = page.split(f"<h2>{name} ")[1].split("</ul>")[0]
        assert re.findall(r'class="pr-link" href="/pr/o/r/(\d)"', part) == items, name
    alice = re.split(r'<div class="board[ "]', client.get("/queues").text)[1]
    # The two newest are over the limit of 3, in whichever group they are.
    slots = re.findall(r'class="slot( over)?" href="/pr/o/r/(\d)"|"muted">([RF][^<]+)</', alice)
    assert ["".join(x) for x in slots] == ["First review", "3", " over4", "Re-review", "1", "2"]


def test_the_queue_of_another_maintainer(client, github, db, cfg):
    add_pr(db, 1)
    a = add_assignment(db, 1, "Bob")
    log_in(client, github)
    assert reviewer("Bob") in client.get("/queues").text
    page = client.get("/queue/bob").text
    assert "<title>Bob&#39;s queue " in page and "<h1>Bob&#39;s queue " in page
    assert f'data-act="/assignment/{a}/return"' in page
    assert 'data-dispatch="/queues/Bob/fill"' in page and "one-more" not in page
    assigner.set_reviewer(db, cfg, "Bob", paused=True, actor="test")
    page = client.get("/queue/Bob").text
    assert "data-dispatch" not in page and "paused</span>" in page
    # One's own page has both buttons, also when paused and with the login in the path.
    assigner.set_reviewer(db, cfg, "alice", paused=True, actor="test")
    for path in ("/queue", "/queue/alice"):
        page = client.get(path).text
        assert "<h1>My queue " in page
        assert 'data-dispatch="/queue/fill"' in page and "/queue/one-more" in page
    for login in ("eve", "fill", "one-more"):
        assert client.get(f"/queue/{login}").status_code == 404, login
    post(client, "/logout")
    for path in ("/", "/queues", f"/pr/{REPO}/1"):
        assert "/queue/" not in client.get(path).text and '"/queue"' not in client.get(path).text


def test_the_prs_that_need_a_final_approval(client, github, db):
    approved = {"by": "dan", "at": "2026-12-17T00:00:00Z", "state": "APPROVED", "head": "h"}
    for n, at in (
        (1, "2026-12-17T00:00:00Z"),
        (2, "2026-12-16T00:00:00Z"),
        (3, "2026-12-15T00:00:00Z"),
    ):
        add_pr(db, n, reviews=[approved | {"at": at}])
        # The public view does not show that PR 3 has a review: it has an injection verdict.
        add_run(db, n, out=output(injection={"verdict": n == 3, "quote": "q" if n == 3 else None}))

    def listed():
        page = client.get("/queues").text
        if "Needs final approval" not in page:
            return [], page
        part = page.split("Needs final approval")[1].split("</ul>")[0]
        assert part.count("approved by dan") == part.count("<li>")
        return re.findall(r'class="slot ok" href="/pr/o/r/(\d)"', part), part

    numbers, part = listed()
    assert numbers == ["2", "1"] and "<button" not in part
    log_in(client, github, "dan")
    numbers, part = listed()
    assert numbers == ["3", "2", "1"] and "<button" not in part
    log_in(client, github)
    numbers, part = listed()
    assert numbers == ["3", "2", "1"]
    url = f"/pr/{REPO}/2/assign"
    assert f'data-act="{url}" data-reviewer="alice">Take<' in part
    assert post(client, url, {"reviewer": "alice"}).json()["ok"]
    assert listed()[0] == ["3", "1"]
    # The PR screens show it too.
    row = client.get("/").text.split(f'data-key="{REPO}#1"')[1].split("</tr>")[0]
    assert "Needs final approval" in row and "No reviewer" not in row
    assert '<span class="badge ok">Needs final approval</span>' in client.get(f"/pr/{REPO}/1").text
    # A PR with no run is not in the pool, but it is on the list. No "Take" on an own PR.
    add_pr(db, 4, author="alice", reviews=[approved | {"at": "2026-12-18T00:00:00Z"}])
    numbers, part = listed()
    assert numbers == ["3", "1", "4"] and part.count(">Take<") == 2
    again = {"by": "carol", "reviewer": "dan", "at": "2026-12-18T00:00:00Z"}
    db.execute("UPDATE pr SET requests = ? WHERE number = 1", (json.dumps([again]),))
    both = json.dumps([approved, approved | {"by": "alice"}])
    db.execute("UPDATE pr SET reviews = ? WHERE number = 3", (both,))
    assert listed()[0] == ["4"]
    add_run(db, 4)
    badge = '<span class="badge ok">Needs final approval</span>'
    assert badge in client.get(f"/pr/{REPO}/4").text
    for change in ("draft = 1", "draft = 0, state = 'merged'"):
        db.execute(f"UPDATE pr SET {change}")
        assert listed()[0] == [] and badge not in client.get(f"/pr/{REPO}/4").text


def test_public_queues(client, github, db):
    approved = {"by": "alice", "at": "2026-12-17T00:00:00Z", "state": "APPROVED", "head": "h"}
    for n in range(1, 7):
        add_pr(db, n, draft=int(n == 6), reviews=[approved] if n == 3 else [])
    # PR 4 has an injection verdict and PR 5 no run: the public view does not name their reviewer.
    for n in range(1, 5):
        add_run(db, n, out=output(injection={"verdict": n == 4, "quote": "q" if n == 4 else None}))
    for n in range(1, 7):
        add_assignment(db, n, "alice", state="reviewed" if n in (2, 3) else "active")
    page = client.get("/queues").text
    alice = re.split(r'<div class="board[ "]', page)[1]
    assert re.findall(r'class="slot([^"]*)" href="/pr/o/r/(\d)"', alice) == [
        *[("", "1"), (" ok", "3"), (" warn", "2"), ("", "6")]
    ]
    assert alice.count('class="slot free"') == 2 and "<b>1</b>/3" in alice
    # A visitor gets no action, no field, no dispatch and no time zone.
    main = page.split("<main")[1]
    for text in ("<button", "<details", "<input", "ispatch", "clock", "data-live"):
        assert text not in main, text
    log_in(client, github)
    page = client.get("/queues").text
    alice = re.split(r'<div class="board[ "]', page)[1]
    assert "<b>3</b>/3" in alice and "ispatch" in alice and "clock" in alice


def add_other_review(db, state="APPROVED") -> int:
    """PR 1 of alice and Bob, after a review of Bob."""
    review = {"by": "Bob", "at": "2026-12-17T00:00:00Z", "state": state, "head": "old"}
    add_pr(db, 1, reviews=[review])
    add_run(db, 1)
    a = add_assignment(db, 1, "alice")
    db.execute("UPDATE assignment SET other_reviewer = 'Bob' WHERE id = ?", (a,))
    add_assignment(db, 1, "Bob", state="reviewed", source="manual")
    return a


@pytest.mark.parametrize(
    ("state", "status", "tone", "mark", "phase"),
    [
        ("APPROVED", "Approved", "ok", "✓", "Approved"),
        ("CHANGES_REQUESTED", "Changes requested", "bad", "±", "Waiting for author"),
        ("COMMENTED", "Commented", "", "…", "Waiting for author"),
    ],
)
def test_a_review_of_someone_else_on_the_pages(
    client, github, db, state, status, tone, mark, phase
):
    add_other_review(db, state)
    bob = avatar("Bob", status, tone, mark, new=True)
    # The lists show the same avatar, with a link for a maintainer only.
    for path in ("/", "/contributor/carol"):
        assert bob in client.get(path).text, path
    linked = avatar("Bob", status, tone, mark, new=True, link=True)
    page = client.get(f"/pr/{REPO}/1").text
    # The public page shows the login and the status only.
    assert f"<li>{person('Bob', status, tone, mark, new=True)}</li>" in page
    assert "Leave" not in page and "Review requested" not in page
    assert f"<b>1</b> {phase}<" in client.get("/").text
    log_in(client, github)
    for path in ("/", "/contributor/carol", "/queue"):
        assert linked in client.get(path).text, path
    page = client.get(f"/pr/{REPO}/1").text
    assert f"<li>{person('Bob', status, tone, mark, new=True, link=True)}" in page
    assert "<h2>Reviewers</h2>" in page
    queue = client.get("/queue").text
    assert '<h2>Reviewed by someone else <span class="count">1</span></h2>' in queue
    alice = re.split(r'<div class="board[ "]', client.get("/queues").text)[1]
    assert alice.count('class="slot free"') == 3 and ">Reviewed by someone else</span>" in alice


def test_keep_and_leave(client, github, db):
    a = add_other_review(db)
    [bob] = db.execute("SELECT id FROM assignment WHERE reviewer = 'Bob'").fetchone()
    log_in(client, github)
    token = csrf(client)

    def buttons(path) -> list[tuple]:
        html = client.get(path).text
        return re.findall(r'data-act="/assignment/(\d+)/([a-z-]+)"[^>]*>([^<]*)<', html)

    move = ("move", "Reassign")
    alice_side = [("keep", "Keep"), ("leave", "Leave to Bob"), move]
    alice_side = [(str(a), *x) for x in alice_side]
    bob_side = [(str(bob), "leave", "Leave to alice"), (str(bob), *move)]
    assert buttons("/queue") == alice_side and buttons("/queue/Bob") == bob_side
    assert buttons(f"/pr/{REPO}/1") == alice_side + bob_side
    assert 'value="Bob"' not in client.get("/queue").text
    # Keep: both have the PR, each for itself.
    assert post(client, f"/assignment/{a}/keep", {}, token).json() == {"ok": True}
    r = post(client, f"/assignment/{a}/keep", {}, token)
    assert r.status_code == 422 and "no review of someone else" in r.json()["errors"]["assignment"]
    assert buttons("/queue") == alice_side[1:] and buttons("/queue/Bob") == bob_side
    assert post(client, f"/assignment/{bob}/leave", {}, token).json() == {"ok": True}
    rows = db.execute("SELECT reviewer, state, end_reason, other_reviewer FROM assignment")
    assert [tuple(x) for x in rows] == [
        ("alice", "active", None, None),
        ("Bob", "ended", "returned", None),
    ]
    returns = [(str(a), "return", "Return"), (str(a), "block", "Return and block"), (str(a), *move)]
    assert buttons("/queue") == returns and buttons("/queue/Bob") == []
    r = post(client, f"/assignment/{a}/leave", {}, token)
    assert r.status_code == 422 and "nobody else has the PR" in r.json()["errors"]["assignment"]


def test_the_state_and_the_author_of_a_pr(client, db):
    def meta(**over) -> str:
        db.execute("DELETE FROM pr")
        add_pr(db, 1, **over)
        return client.get(f"/pr/{REPO}/1").text.split('<p class="meta')[1]

    for over, name in (
        ({}, "Open"),
        ({"draft": 1}, "Draft"),
        ({"state": "merged"}, "Merged"),
        # GitHub shows a closed draft as closed.
        ({"state": "closed", "draft": 1}, "Closed"),
    ):
        assert f'<span class="pr-state {name.lower()}">{name}</span>' in meta(**over)
        assert (web.HERE / "static" / f"pr-{name.lower()}.svg").is_file()
    for over, note in (
        ({"author_merged": 3}, "contributor, 3 merged"),
        ({"author_merged": 0}, "first-time contributor"),
        ({"author_merged": 0, "author_class": "maintainer"}, "maintainer, 0 merged"),
        ({"author_merged": None, "author_class": "bot"}, "bot"),
    ):
        assert f'<span class="muted">({note})</span>' in meta(**over)


def test_the_queue_shows_the_status_that_its_group_does_not_name(client, github, db):
    review = {"by": "alice", "at": "2026-12-16T00:00:00Z", "head": "h"}
    states = ("APPROVED", "COMMENTED", "CHANGES_REQUESTED")
    for n, state in enumerate(states, 1):
        add_pr(db, n, reviews=[review | {"state": state}])
        add_assignment(db, n, "alice", state="reviewed")
    add_pr(db, 4)
    add_assignment(db, 4, "alice")
    log_in(client, github)
    queue = client.get("/queue").text.split('data-live="assignments"')[1]
    assert re.findall(r'<span class="badge[^>]*>([^<]*)<', queue) == [
        "Commented",
        "Changes requested",
    ]


def test_review_status(db):
    def status(state="reviewed", reviews=(), **over):
        db.execute("DELETE FROM pr")
        rows = [{"by": "Alice", "at": "2026-12-16T00:00:00Z"} | r for r in reviews]
        add_pr(db, 1, reviews=rows, **over)
        pr = views.find_pr(db, REPO, 1)
        a = {"reviewer": "alice", "state": state, "source": "dispatch", "other_reviewer": None}
        got = views.review_status(pr, a)
        return got["status"], got["new_commits"]

    approved, comment = {"state": "APPROVED", "head": "h"}, {"state": "COMMENTED", "head": "h"}
    changes = {"state": "CHANGES_REQUESTED", "head": "old"}
    assert status("active") == ("Review requested", False)
    assert status("active", [changes]) == ("Review requested", False)
    assert status(reviews=[approved], draft=1) == ("Approved", False)
    assert status(reviews=[approved]) == ("Approved", False)
    assert status(reviews=[changes]) == ("Changes requested", True)
    # A comment does not replace a request for changes, but it is a review of the new commits.
    assert status(reviews=[changes, comment]) == ("Changes requested", False)
    assert status(reviews=[comment | {"by": "Bob"}, comment]) == ("Commented", False)
    assert status() == (None, False)
    # A row of an older poll has no head.
    assert status(reviews=[{"state": "APPROVED"}]) == ("Approved", False)


def test_next_dispatch(db, cfg, now):
    alice = assigner.reviewer(db, cfg, "alice")
    # `now` is 12:00 UTC; alice is in UTC with dispatch_hour 3: today's dispatch is due.
    assert views.next_dispatch(db, alice, 3, now) == {"due": True}
    # `now` is a Thursday: a dispatch for Monday is late, and one for Wednesday is not.
    weekly = alice | {"schedule": "weekly"}
    assert views.next_dispatch(db, weekly, 3, now) == {"due": True}
    yesterday = now.replace(day=16)
    assigner.dispatch(db, cfg, "alice", "scheduled", "daemon", yesterday, seed=1)
    got = views.next_dispatch(db, weekly, 3, now)
    assert (got["due"], got["at"].day) == (False, 21)
    later = views.next_dispatch(db, alice, 13, now)
    assert (later["at"].hour, later["hours"]) == (13, 1)
    assigner.dispatch(db, cfg, "alice", "scheduled", "daemon", now, seed=1)
    tomorrow = views.next_dispatch(db, alice, 3, now)
    assert (tomorrow["at"].day, tomorrow["hours"]) == (18, 15)
    assert views.next_dispatch(db, alice | {"paused": True}, 3, now) is None
    for schedule, day in (("weekdays", 18), ("twice a week", 21), ("weekly", 21)):
        assert views.next_dispatch(db, alice | {"schedule": schedule}, 3, now)["at"].day == day
    assert views.next_dispatch(db, alice | {"schedule": "never"}, 3, now) is None
    # 12:00 UTC is 21:00 in Tokyo: the next dispatch at 3 is 6 hours later, local time.
    tokyo = views.next_dispatch(db, alice | {"timezone": "Asia/Tokyo"}, 3, now)
    assert (tokyo["at"].day, tokyo["at"].hour, tokyo["hours"]) == (18, 3, 6)
    # The 17th is done, and it is still the 16th for a zone that the reviewer goes back to.
    samoa = views.next_dispatch(
        db, alice | {"timezone": "Pacific/Pago_Pago"}, 3, now.replace(hour=1)
    )
    assert (samoa["due"], samoa["at"].day) == (False, 18)


def test_board_with_limit_0(db, cfg, now):
    add_pr(db, 1)
    add_assignment(db, 1, "alice")
    alice = assigner.reviewer(db, cfg, "alice") | {"queue_limit": 0}
    b = views.board(db, cfg, alice, now, 3)
    assert (b["empty"], [a["over"] for a in b["slots"]["First review"]]) == (0, [True])


def owned(db, numbers=(1, 2, 3), **over):
    """Open PRs of `carol`, whose account is 99 as that of each unknown login of `FakeGitHub`."""
    for n in numbers:
        add_pr(db, n, **{"author_id": 99, "ready_at": f"2026-12-0{n}T00:00:00Z"} | over)


ORDER = f"/contributor/carol/{REPO}/order"
RESET = f"/contributor/carol/{REPO}/reset"


def shown_order(client, login="carol") -> list[int]:
    return [int(n) for n in re.findall(r'data-number="(\d+)"', page_of(client, login))]


def page_of(client, login="carol") -> str:
    r = client.get(f"/contributor/{login}")
    assert r.status_code == 200
    return r.text


def orders_in_audit(db) -> list[tuple]:
    query = "SELECT actor, new, reason FROM audit WHERE kind = 'order' ORDER BY id"
    return [tuple(r) for r in db.execute(query)]


def test_the_page_of_a_contributor(client, db, cfg):
    cfg.repos.append(Repo("o/other"))
    owned(db)
    add_run(db, 1)
    owned(db, [4], draft=1)
    owned(db, [5], state="merged", author_merged=0)
    add_pr(db, 6, author="dora", title="Of dora")
    page = page_of(client, "CAROL")
    assert "<h1>" + user("carol") in page and "contributor · " in page
    assert 'href="https://github.com/carol"' in page
    assert '<h2>r <span class="count">4 open · 3 merged</span></h2>' in page
    assert "Of dora" not in page and "other" not in page and "PR 5" not in page
    assert shown_order(client) == [1, 2, 3]
    assert 'WebGPU bug · concurrency <span title="1">1.00</span>' in page
    assert page.count("Not classified") == 2
    assert page.index("PR 3") < page.index("Drafts") < page.index("PR 4")
    for word in ("data-act", "btn small drag", "Order set"):
        assert word not in page, word
    assert client.get("/contributor/nobody").status_code == 404
    # A PR that merged after the last read of the count of its author counts.
    db.execute("UPDATE pr SET author_merged = 0")
    assert "1 merged" in page_of(client) and "first-time" not in page_of(client)
    db.execute("DELETE FROM pr WHERE number = 5")
    assert "first-time contributor" in page_of(client)


def test_the_page_of_a_maintainer_or_a_bot_has_no_order(client, github, db):
    log_in(client, github)
    for name, author_class, merged in (("alice", "maintainer", 3), ("renovate", "bot", None)):
        db.execute("DELETE FROM run")
        db.execute("DELETE FROM attempt")
        db.execute("DELETE FROM pr")
        over = {"author": name, "author_class": author_class, "author_merged": merged}
        owned(db, **over)
        page = page_of(client, name)
        assert "PR 3" in page and shown_order(client, name) == []
        for word in ("btn small drag", "concurrency", "ranked"):
            assert word not in page, (name, word)
        assert ("merged" in page) == (merged is not None)
        assert ("https://github.com/renovate" in page) is False
        url = f"/contributor/{name}/{REPO}/order"
        assert post(client, url, {"order": "3 2 1"}).status_code == 422


def test_an_injection_verdict_is_invisible_on_the_page_of_its_author(client, db):
    owned(db)
    page = page_of(client)
    add_run(db, 2, out=output(MARK, injection={"verdict": True, "quote": MARK}), text=MARK)
    assert page_of(client) == page


def test_the_names_of_authors_link_to_their_pages(client, github, db):
    owned(db, [1])
    add_run(db, 1)
    add_assignment(db, 1, "alice")
    link = f'<a class="reviewer" href="/contributor/carol">{user("carol")}</a>'
    assert link in client.get("/").text and link in client.get(f"/pr/{REPO}/1").text
    log_in(client, github)
    assert link in client.get("/queue").text


def test_a_contributor_orders_their_prs(client, github, db, cfg):
    owned(db)
    for n in (1, 2, 3):
        add_run(db, n)
    log_in(client, github, "carol")
    page = page_of(client)
    assert (
        page.count("btn small drag") == page.count("btn small top") == 3
        and f'data-act="{ORDER}"' in page
        and RESET not in page
    )
    assert post(client, ORDER, {"order": "3 1 2"}).json() == {"ok": True}
    assert shown_order(client) == [3, 1, 2]
    page = page_of(client)
    assert f"Order set by {user('carol')}" in page and RESET in page
    # The PR page and the pool have the new ranks.
    assert "rank 1 of the author" in client.get(f"/pr/{REPO}/3").text
    pool = {e["number"]: e["inputs"]["rank"] for e in assigner.pool(db, cfg, store.now())}
    assert pool == {3: 1, 1: 2, 2: 3}
    # The same order again writes nothing.
    assert post(client, ORDER, {"order": "3 1 2"}).json() == {"ok": True}
    # A new PR goes to the bottom, and the old list is refused.
    owned(db, [4], ready_at="2026-12-17T13:00:00Z")
    assert shown_order(client) == [3, 1, 2, 4]
    r = post(client, ORDER, {"order": "1 2 3"})
    assert r.status_code == 422 and "changed" in r.json()["errors"]["order"]
    assert post(client, RESET).json() == {"ok": True}
    assert shown_order(client) == [1, 2, 3, 4] and "Order set by" not in page_of(client)
    assert post(client, RESET).json() == {"ok": True}
    assert orders_in_audit(db) == [
        ("carol", "[3, 1, 2]", "account 99"),
        ("carol", "[1, 2, 3, 4]", "reset, account 99"),
    ]
    assert client.get("/audit").status_code == 404
    post(client, "/logout")
    log_in(client, github)
    page = client.get("/audit").text
    assert 'r · <a class="reviewer" href="/contributor/carol">' in page
    assert "<summary>#1, #2, #3, …</summary>#1, #2, #3, #4</details>" in page


def test_a_maintainer_orders_the_prs_of_others(client, github, db):
    owned(db)
    # The account of a PR is not known until a read of its facts.
    db.execute("UPDATE pr SET author_id = NULL")
    log_in(client, github)
    assert "btn small drag" in page_of(client)
    assert post(client, ORDER, {"order": "2 1 3"}).json() == {"ok": True}
    assert f"Order set by {user('alice')}" in page_of(client)
    post(client, "/public-view/start")
    page = page_of(client)
    assert 'data-act="/contributor' not in page and "btn small drag" not in page
    for url in (ORDER, RESET):
        assert post(client, url, {"order": "1 2 3"}).status_code == 404
    assert orders_in_audit(db) == [("alice", "[2, 1, 3]", None)]


def test_nobody_else_orders_the_prs_of_a_contributor(client, github, db):
    owned(db)
    add_pr(db, 8, author="dora", author_id=8)
    add_pr(db, 9, author="dora", author_id=8)
    github.ids |= {"dora": 8}
    client.app.app.state.user_limits = []

    def refused(status, order="3 2 1", urls=(ORDER, RESET)):
        for url in urls:
            assert post(client, url, {"order": order}).status_code == status, url

    # A visitor has no CSRF token.
    assert client.post(ORDER, json={"order": "3 2 1"}).status_code == 404
    log_in(client, github, "dora")
    assert "btn small drag" not in page_of(client) and "btn small drag" in page_of(client, "dora")
    refused(404)
    other = "/contributor/dora/{}/order"
    refused(404, "9 8", [other.format("o/none")])
    # The list must have each PR of the author once, and no other PR.
    for order in ("9", "9 9", "9 8 1", "1 2", "3 2 1", "", "x", "9  8", "9 -8", "٩ ٨"):
        refused(422, order, [other.format(REPO)])
    assert client.post(other.format(REPO), json={"order": "9 8"}).status_code == 403
    # Another account took the login of `carol` after a rename.
    github.ids["carol"] = 7
    log_in(client, github, "carol")
    assert "btn small drag" not in page_of(client)
    refused(404)
    assert orders_in_audit(db) == [] and not assigner.orders(db)
    # The account of `carol` has another login, and its PRs are still its own.
    github.ids["carol-new"] = 99
    log_in(client, github, "carol-new")
    refused(200)


def test_an_order_with_no_effect_is_not_shown(client, github, db):
    owned(db)
    log_in(client, github, "carol")
    assert post(client, ORDER, {"order": "3 1 2"}).json() == {"ok": True}
    # Each PR became ready again after the save.
    db.execute("UPDATE pr SET ready_at = '2999-01-01T00:00:00Z'")
    page = page_of(client)
    assert shown_order(client) == [1, 2, 3] and "Order set by" not in page and RESET not in page


def test_only_a_pr_of_the_config_gives_an_author_a_page(client, github, db):
    owned(db, repo="x/y")
    assert client.get("/contributor/carol").status_code == 404
    # The account itself always has one, for its choice.
    log_in(client, github, "carol")
    page = page_of(client)
    assert 'name="auto_reviews"' in page and "PR 1" not in page and "first-time" not in page
    assert client.get("/contributor/dora").status_code == 404


CHOICE = "/contributor/carol/reviews"


def chosen(client, login="carol") -> str | None:
    """The selected choice on the page of a contributor, or None if the user cannot change it."""
    form = re.search(r'<select id="auto-reviews".*?</select>', page_of(client, login), re.S)
    return form and re.search(r"selected>(.*?)<", form[0])[1]


def test_all_see_if_the_bot_posts_on_the_prs_of_an_author(client, github, db):
    owned(db)
    add_pr(db, 9, author="renovate", author_class="bot", author_id=5)

    def state(login="carol") -> tuple[str | None, bool]:
        found = re.search(r"Automatic reviews on PRs: <b>(\w+)</b>", page_of(client, login))
        return found and found[1], client.get(f"/api/contributor/{login}").json()["automatic"]

    assert state() == ("Off", False)
    posting.set_choice(db, 99, "carol", True, "carol", own=True)
    assert state() == ("On", True)
    posting.set_choice(db, 99, "carol", None, "carol", own=True)
    assert state() == ("Off", False)
    assigner.set_settings(db, {"auto_reviews": 1}, "alice")
    assert state() == ("On", True) and state("renovate") == (None, False)
    posting.set_choice(db, 99, "carol", False, "carol", own=True)
    github.ids |= {"dora": 8}
    log_in(client, github, "dora")
    # There is no button for a user who cannot change it.
    assert state() == ("Off", False) and "to change</a>" not in page_of(client, "carol")


def test_a_reviewer_has_the_settings_of_an_author_on_the_own_page(client, github, db):
    def me() -> str:
        return re.sub(r"\s+", " ", client.get("/me").text)

    # Also with no PR.
    log_in(client, github)
    assert '<form action="/contributor/alice/reviews" class="settings">' in me()
    assert "Default (off)" in me() and '<a class="btn small" href="/contributor/alice">See' in me()
    assert post(client, "/contributor/alice/reviews", {"auto_reviews": "on"}).is_success
    assert '<option value="on" selected>On</option>' in me()
    for number in (1, 2):
        add_pr(db, number, author="alice", author_id=1)
    assert ">Reorder your PRs</a>" in me()
    db.execute("UPDATE pr SET author_class = 'maintainer'")
    assert ">See your PRs</a>" in me()


def test_the_choice_of_a_contributor(client, github, db):
    owned(db)

    def refused(status, url=CHOICE):
        assert post(client, url, {"auto_reviews": "on"}).status_code == status

    assert chosen(client) is None
    # For the reader of an automatic post.
    login = 'href="/login?next=/contributor/carol">Log in with GitHub to change</a>'
    assert login in page_of(client, "carol")
    log_in(client, github, "carol")
    assert chosen(client) == "Default (off)" and login not in page_of(client, "carol")
    assert client.post(CHOICE, json={"auto_reviews": "on"}).status_code == 403
    for value in ("", "1", "ON"):
        assert post(client, CHOICE, {"auto_reviews": value}).status_code == 422
    assert post(client, CHOICE, {"auto_reviews": "on"}).json() == {"ok": True}
    assert chosen(client) == "On" and posting.choice(db, 99) is True
    # Another account, also one with the login that `carol` had.
    github.ids |= {"dora": 8}
    log_in(client, github, "dora")
    assert chosen(client) is None
    refused(404)
    github.ids["carol"] = 8
    log_in(client, github, "carol")
    assert chosen(client) == "Default (off)"
    assert post(client, CHOICE, {"auto_reviews": "off"}).status_code == 200
    assert (posting.choice(db, 99), posting.choice(db, 8)) == (True, False)
    log_in(client, github)
    assert chosen(client) == "On"
    assert post(client, CHOICE, {"auto_reviews": "default"}).status_code == 200
    assert posting.choice(db, 99) is None
    assigner.set_settings(db, {"auto_reviews": 1}, "alice")
    assert chosen(client) == "Default (on)"
    refused(404, "/contributor/nobody/reviews")
    add_pr(db, 9, author="renovate", author_class="bot", author_id=5)
    assert chosen(client, "renovate") is None
    refused(404, "/contributor/renovate/reviews")
    query = "SELECT actor, subject, old, new, reason FROM audit WHERE kind = 'author' ORDER BY id"
    assert [tuple(r) for r in db.execute(query)] == [
        ("carol", "carol", None, "true", "account 99"),
        ("carol", "carol", None, "false", "account 8"),
        ("alice", "carol", "true", None, None),
    ]


POST = f"/pr/{REPO}/1/post"


@pytest.fixture
def can_post(client, db) -> int:
    """A GitHub App, and a run with 2 findings on the PR 1 of `carol`."""
    client.app.app.state.can_write = True
    owned(db, [1])
    return add_run(db, 1, out=output(findings=[finding(), finding(title="<i> `x`")]))


def posts_in(db) -> list[tuple]:
    query = "SELECT actor, n, text FROM post JOIN post_finding ON post_id = post.id ORDER BY n"
    return [tuple(r) for r in db.execute(query)]


def test_an_author_posts_the_findings_of_an_own_pr(client, github, db, can_post):
    body = {"run": str(can_post), "findings": "0 1"}
    page = f"/pr/{REPO}/1"
    button = 'data-open="post-findings"'
    assert button not in client.get(page).text
    assert client.post(POST, json=body).status_code == 404
    github.ids |= {"dora": 8}
    log_in(client, github, "dora")
    assert button not in client.get(page).text and post(client, POST, body).status_code == 404
    log_in(client, github, "carol")
    text = client.get(page).text
    assert button in text and "<textarea" not in text and text.count('name="finding"') == 2
    assert "data-undo" not in text
    assert client.post(POST, json=body).status_code == 403
    r = post(client, POST, body | {"text-0": "Mine"})
    assert r.status_code == 422 and "Only a maintainer" in r.text
    for bad in ({"findings": ""}, {"findings": "7"}, {"findings": "x"}, {"run": ""}, {"run": "99"}):
        assert post(client, POST, body | bad).status_code == 422, bad
    assert posts_in(db) == []
    assert post(client, POST, body | {"findings": "1"}).json() == {"ok": True}
    assert posts_in(db) == [("carol", 1, None)]
    text = client.get(page).text
    assert text.count("Waiting for GitHub") == 1 and text.count('name="finding"') == 1
    db.execute("UPDATE post SET status = 'failed', error = 'Because <b>.'")
    text = client.get(page).text
    assert "Because &lt;b&gt;." in text and text.count('name="finding"') == 2
    client.cookies.clear()
    assert "Because" not in client.get(page).text and "Not posted" not in client.get(page).text
    db.execute("UPDATE post SET status = 'posted', url = 'https://github.com/x#r'")
    assert client.get(page).text.count('href="https://github.com/x#r"') == 1
    found = client.get(f"/api{page}").json()["review"]["findings"]
    assert [f["comment_url"] for f in found] == [None, "https://github.com/x#r"]


def test_a_front_end_can_post_findings_with_the_api(client, github, db, cfg, can_post, monkeypatch):
    url = f"/api/pr/{REPO}/1"

    def state(**headers) -> dict | None:
        return client.get(url, headers=headers).json()["post"]

    def row(may, text=None, status=None, error=None, url=None) -> dict:
        found = {"can_post": may, "status": status, "error": error, "text": text}
        return found | {"review_url": url}

    texts = ["**Finding title**\n\nFinding text.", "**\\<i> `x`**\n\nFinding text."]
    assert state() is None
    github.ids |= {"dora": 8}
    log_in(client, github, "dora")
    assert state() is None
    # The author selects only, so there is no text to edit.
    log_in(client, github, "carol")
    assert state() == {"run_id": can_post, "findings": [row(True), row(True)]}
    assert post(client, f"/api{POST}", {"run": str(can_post), "findings": "0"}).json()["ok"]
    assert state()["findings"] == [row(False, status="waiting"), row(True)]
    db.execute("UPDATE post SET status = 'sending'")
    assert state()["findings"][0]["status"] == "waiting"
    db.execute("UPDATE post SET status = 'failed', error = 'Refused.'")
    # The token decides, not the session of another user, and a maintainer has no limit.
    monkeypatch.setattr(client.app.app.state, "user_limits", [Window(0, 60)])
    assert post(client, f"/api{CHOICE}", {"auto_reviews": "on"}).status_code == 429
    token = bearer(db, cfg)
    failed = row(True, texts[0], "failed", "Refused.")
    assert state(**token) == {"run_id": can_post, "findings": [failed, row(True, texts[1])]}
    body = {"run": str(can_post), "findings": "0 1", "text-1": "Mine"}
    assert client.post(f"/api{POST}", json=body, headers=token).json() == {"ok": True}
    assert posts_in(db)[1:] == [("alice", 0, None), ("alice", 1, "Mine")]
    # The comment of a finding has a URL of its own.
    db.execute("UPDATE post SET status = 'posted', url = 'https://github.com/x#review'")
    db.execute("UPDATE post_finding SET url = 'https://github.com/x#comment'")
    assert state(**token)["findings"][1] == row(
        False, status="posted", url="https://github.com/x#review"
    )
    assert client.post(f"/api{CHOICE}", json={"auto_reviews": "on"}, headers=token).is_success
    own = "/api/contributor/alice"
    found = client.get(own, headers=token).json()["auto_reviews"]
    assert found == {"choice": "default", "default": False}
    assert client.post(f"{own}/reviews", json={"auto_reviews": "off"}, headers=token).is_success
    assert (posting.choice(db, 99), posting.choice(db, 1)) == (True, False)
    client.cookies.clear()
    assert client.get("/api/contributor/carol").json()["auto_reviews"] is None


def test_a_draft_has_no_findings_to_post_in_the_api(client, github, db, can_post):
    db.execute("UPDATE pr SET draft = 1")
    for login in ("alice", "carol"):
        log_in(client, github, login)
        r = client.get(f"/api/pr/{REPO}/1")
        assert r.status_code == 200 and r.json()["post"] is None, login


def test_a_maintainer_edits_the_findings_before_the_post(client, github, db, can_post):
    log_in(client, github)
    text = client.get(f"/pr/{REPO}/1").text
    assert re.findall(r"<textarea[^>]*>(.*?)</textarea>", text, re.S) == [
        "**Finding title**\n\nFinding text.",
        "**\\&lt;i&gt; `x`**\n\nFinding text.",
    ]
    body = {"run": str(can_post), "findings": "0 1", "text-1": "Mine <b>"}
    assert post(client, POST, body).json() == {"ok": True}
    assert posts_in(db) == [("alice", 0, None), ("alice", 1, "Mine <b>")]
    assert 'data-open="post-findings"' not in client.get(f"/pr/{REPO}/1").text


def test_the_preview_is_the_text_of_the_review(client, github, db, can_post, monkeypatch):
    url, body = f"{POST}/preview", {"run": str(can_post), "findings": "0 1"}
    assert client.post(url, json=body).status_code == 404
    github.ids |= {"dora": 8}
    log_in(client, github, "dora")
    assert post(client, url, body).status_code == 404
    log_in(client, github, "carol")
    # It writes nothing, so it does not count as a write.
    monkeypatch.setattr(client.app.app.state, "user_limits", [Window(0, 60)])
    assert client.post(url, json=body).status_code == 403
    found = post(client, url, body).json()
    assert "I found 2 " in found["text"] and "posted by carol" in found["text"]
    assert "<strong>" in found["html"] and "<sub>AI review of" in found["html"]
    link = f'<a href="https://triage.test/run/{can_post}" target="_blank" rel="noopener">'
    assert link in found["html"]
    # A finding with no place in the diff is in the text.
    assert "&lt;i&gt; <code>x</code>" in found["html"]
    assert "I found 1 " in post(client, url, body | {"findings": "1"}).json()["text"]
    assert post(client, url, body | {"findings": ""}).status_code == 422
    assert post(client, url, body | {"text-0": "Mine"}).status_code == 422
    log_in(client, github)
    text = "Mine <script>x</script> [a](javascript:x)\n\n<div onclick=x>"
    found = post(client, url, body | {"text-0": text}).json()
    assert "edited and posted by alice" in found["text"] and text in found["text"]
    for bad in ("<script", "<div", 'href="javascript'):
        assert bad not in found["html"]
    assert posts_in(db) == []
    assert db.execute("SELECT count(*) FROM audit WHERE kind = 'post'").fetchone()[0] == 0


def test_the_post_button_needs_the_app_and_a_review(client, github, db, can_post):
    log_in(client, github)

    def button() -> bool:
        return 'data-open="post-findings"' in client.get(f"/pr/{REPO}/1").text

    assert button()
    client.app.app.state.can_write = False
    assert not button()
    client.app.app.state.can_write = True
    for change in ("state = 'closed'", "draft = 1"):
        db.execute(f"UPDATE pr SET {change}")
        assert not button()
        db.execute("UPDATE pr SET state = 'open', draft = 0")
    injection = {"verdict": True, "quote": "q"}
    add_run(db, 1, out=output(injection=injection))
    assert not button()


def test_orders_do_not_push_other_rows_out_of_the_audit_log(db, monkeypatch):
    monkeypatch.setattr(views, "LIMIT", 2)
    insert = "INSERT INTO audit (at, actor, kind, subject) VALUES ('', 'a', ?, '')"
    for kind in ("setting", "setting", "setting", "order", "post", "author"):
        db.execute(insert, (kind,))
    assert [r["kind"] for r in views.audit(db)] == ["author", "post", "setting", "setting"]


def test_the_limits_of_a_contributor(client, github, db, monkeypatch):
    owned(db)
    clock = SimpleNamespace(monotonic=lambda: clock.now, now=0.0)
    monkeypatch.setattr("triage.web.limits.time", clock)
    for limit in client.app.app.state.user_limits:
        limit.start = 0.0
    log_in(client, github, "carol")
    token = csrf(client)

    def save(i) -> int:
        order = ("3 2 1", "1 2 3")[i % 2]
        return post(client, ORDER, {"order": order}, token=token).status_code

    minute, day = (n for n, _ in web.USER_LIMITS)
    assert [save(i) for i in range(minute + 1)] == [200] * minute + [429]
    assert client.get("/contributor/carol").status_code == 200
    saved = minute
    while saved < day:
        clock.now += 60
        assert [save(i) for i in range(minute)] == [200] * minute
        saved += minute
    clock.now += 60
    assert save(0) == 429 and len(orders_in_audit(db)) == day
    # Each account has its own limit, and a maintainer has none.
    log_in(client, github)
    token = csrf(client)
    assert {save(i) for i in range(minute + 1)} == {200}


def test_the_link_to_the_own_page(client, github, db):
    owned(db)
    log_in(client, github, "carol")
    link = f'<a href="/contributor/carol">{user("carol")}</a>'
    assert link in client.get("/").text
    # The account has another login, and then no open PR: the page is the one of its login.
    log_in(client, github, "mallory-9")
    assert f'<a href="/contributor/carol">{user("mallory-9")}</a>' in client.get("/").text
    db.execute("UPDATE pr SET state = 'closed'")
    assert f'<a href="/contributor/mallory-9">{user("mallory-9")}</a>' in client.get("/").text


def test_priority_tiles(client, db, cfg):
    # 400 lines, 3 merged PRs, rank 1, ready 7 days ago, a webgpu bug from the model.
    add_pr(db, 1)
    add_run(db, 1)
    pr = views.find_pr(db, REPO, 1)
    run = store.classification(db, REPO, 1)
    entry = views.weigh(db, cfg, pr, run, assigner.settings(db), store.now())
    tiles = views.tiles(entry["factors"], entry["inputs"], assigner.settings(db))
    got = {t["name"]: (t["value"], t["input"], t["pull"], t["bar"]) for t in tiles}
    assert got == {
        "size": (0.5, "400 source lines", "down", 0.5),
        "author": (0.75, "3 merged PRs", "down", 0.75),
        "concurrency": (1, "rank 1 of the author's open PRs", "none", 1),
        "wait": (1.5, "7.0 days since ready", "up", 0.5),
    }
    view = views.public_pr(pr, run, entry, cfg)
    assert views.tiles(view["factors"], view["inputs"], assigner.settings(db)) == tiles
    page = client.get(f"/pr/{REPO}/1").text
    assert page.count('<div class="tile ') == 5 and "400 source lines" in page
    assert '<rect class="fill down" width="50.0" height="10"/>' in page
    rounded = '<span title="0.5625">0.56</span>'
    assert f'<div class="value">{rounded}</div>' in page
    assert f'data-sort="0.5625">{rounded}</td>' in client.get("/").text


def test_short():
    values = {0.06508: "0.07", 1: "1.00", 1.1: "1.10", 123.4: "123.40"}
    assert {v: web.short(v) for v in values} == values


def test_error_pages(client, github):
    for r in [client.get("/nope"), client.put("/"), client.get("/queue")]:
        assert r.headers["content-type"].startswith("text/html"), r.url
        assert f'<link rel="stylesheet" href="{web.static("style.css")}">' in r.text
    assert "Not found." in client.get("/nope").text
    log_in(client, github)
    # A page that is not found shows the login of the session.
    for path in ("/dispatches/9", "/nope"):
        r = client.get(path)
        assert r.status_code == 404 and "alice" in r.text, path
        assert r.headers["cache-control"] == "no-store"


def test_times(client, github, db, cfg):
    seed_private(db)
    when = web.templates(cfg).from_string("{{ t | when }}|{{ t | when('Asia/Tokyo', short=True) }}")
    assert when.render(zone="UTC", t="2026-12-17T00:00:00Z") == (
        '<time datetime="2026-12-17T00:00:00Z">2026-12-17 00:00 UTC</time>|Thu 09:00'
    )
    assert when.render(zone="UTC", t="<b>x") == "&lt;b&gt;x|&lt;b&gt;x"
    log_in(client, github, "alice")
    assert "2026-12-17 00:00 UTC" in client.get("/dispatches").text
    log_in(client, github, "bob")
    assert "2026-12-17 09:00 JST" in client.get("/dispatches").text
    # A row of /queues shows the clock and the next dispatch in the zone of its reviewer.
    assigner.set_settings(db, {"dispatch_hour": 23}, "test")
    yesterday = datetime(2026, 12, 16, 14, tzinfo=UTC)
    assigner.dispatch(db, cfg, "Bob", "scheduled", "daemon", yesterday)
    alice, bob, _ = re.split(r'<div class="board[ "]', client.get("/queues").text)[1:]
    assert 'title="UTC">Thu 12:00<' in alice and "2026-12-17 09:00 JST" in alice
    assert 'title="Asia/Tokyo">Thu 21:00<' in bob and "Next: Thu 23:00, in 2 h." in bob


def test_filter_boxes(client, github, db):
    seed_private(db)
    log_in(client, github)
    pages = {
        "/": 1,
        "/runs": 1,
        "/audit": 1,
        "/dispatches": 1,
        "/dispatches/1": 1,
        "/needs-look": 1,
        "/security": 1,
    }
    pages |= {"/me": 0, "/status": 0, "/queues": 0, "/reviewers": 0, "/settings": 0}
    for path, count in pages.items():
        page = client.get(path).text
        assert page.count(" data-filter=") == count, path
        # Each row has its values for the search.
        rows = re.findall(r'<tr role="row"[^>]*>\s*<td', page)
        assert not count or (rows and all("data-q-" in row for row in rows)), path
    # The weight sorts by its number; `/me` has the time zone button of the script.
    cells = re.findall(r"<td [^>]*>", client.get("/").text)
    assert any('data-label="Weight"' in c and re.search(r'data-sort="[0-9.]+"', c) for c in cells)
    zone = re.search(r"<button [^>]*\bdata-zone\b[^>]*>", client.get("/me").text)
    assert zone and " hidden" in zone[0]


def test_the_qualifiers_of_a_pr(client, db):
    reviews = [{"by": "Bob", "at": "2026-12-16T00:00:00Z", "state": "CHANGES_REQUESTED"}]
    assignees = [{"login": x, "by": "alice", "at": None, "human": True} for x in ("Bob", "erin")]
    add_pr(db, 1, reviews=reviews, assignees=assignees)
    labels = {"by_path": ["area: core"], "by_model": [f"{MARK}label", "crash", "type: bug"]}
    add_run(db, 1, text=MARK, labels=labels | {"new": []})
    add_assignment(db, 1, "Bob", state="reviewed")
    add_pr(db, 2, draft=1, author="erin")
    page = client.get("/").text
    assert re.findall(r'data-q-category="([^"]+)"', page) == ["WebGPU bug", "Not classified"]
    rows = [dict(re.findall(r'data-q-(\w+)="([^"]*)"', row)) for row in re.findall("<tr .*", page)]
    assert [row for row in rows if row] == [
        {
            "author": "carol",
            "label": "area: core|crash",
            "review": "Waiting for author|Changes requested",
            "reviewer": "Bob",
            "assignee": "Bob|erin",
            "repo": REPO.split("/")[1],
            "is": "",
            "pr": "1",
        },
        dict.fromkeys(("label", "review", "reviewer", "assignee"), "")
        | {"author": "erin", "repo": REPO.split("/")[1], "is": "draft", "pr": "2"},
    ]


def test_the_search_for_an_id_finds_an_old_row(client, github, db, cfg, monkeypatch):
    monkeypatch.setattr(web.views, "LIMIT", 2)
    add_pr(db, 1)
    for n in range(1, 5):
        add_run(db, 1)
        assigner.dispatch(db, cfg, "alice", "fill", "alice", store.now())
        assigner.set_settings(db, {"wait_days": n}, "alice")
    log_in(client, github)

    def ids(path: str) -> list[str]:
        return re.findall(r'data-q-id="(\d+)"', client.get(path).text)

    for path in ("/runs", "/dispatches", "/audit"):
        first, second = ids(path)
        assert ids(f"{path}?q=id:1") == [first, second, "1"], path
        assert (
            ids(f"{path}?q=kind:fill+-id:1+pr:1") == ids(f"{path}?q=%221%22") == [first, second]
        ), path
        assert ids(f"{path}?q=1") == [first, second, "1"], path


def test_live_regions_are_on_maintainer_pages_only(client, github, db):
    seed_private(db)
    public = ["/", "/queues", f"/pr/{REPO}/1", f"/pr/{REPO}/2"]
    for login in (None, "mallory"):
        if login:
            log_in(client, github, login)
        for path in public:
            page = client.get(path).text
            for word in ("data-live", "data-rows", "data-key", "data-changes", "activity"):
                assert word not in page, (login, path)
    log_in(client, github)
    live = {
        # Also the categories with no PR, so that a page can show their first one.
        "/": [
            "read",
            *(f"count {x}" for x in web.views.CATEGORIES.values()),
            "count",
        ],
        "/status": ["system", "daemon", "prompt", "subscription", "github", "storage"],
        "/queues": ["boards"],
        "/queue": ["read", "count", "fill", "next", "assignments"],
    }
    live["/queue/Bob"] = live["/queue"]
    live[f"/pr/{REPO}/1"] = [
        *("read", "title", "meta", "summary", "reviewers", "review", "run-state", "runs", "history")
    ]
    for path, names in live.items():
        assert re.findall(r'data-live="([^"]+)"', client.get(path).text) == names, path


def test_the_audit_page_shows_each_field_of_a_reviewer(client, github, db):
    log_in(client, github)
    assert post(client, "/me", {"paused": "1"}).json() == {"ok": True}
    assert (
        "paused: true\ntheme: system\nschedule: daily\napply_to_github: false"
        "\ninherit_assignments: false</span></td>" in client.get("/audit").text
    )


def test_each_page_has_the_time_of_its_data(client, github, db):
    seed_private(db)
    log_in(client, github)
    updated = '<span id="updated"></span>'
    for path in ("/", f"/pr/{REPO}/1", "/queue", "/queues", "/status", "/settings"):
        page = client.get(path).text
        assert page.count(updated) == 1 and "data-live" in page, path
    page = client.get("/").text
    assert page.index('<p class="fresh">') < page.index("<h1>")
    for path in ("/me", "/nope", "/audit"):
        assert 'class="fresh"' not in client.get(path).text, path
    # A PR page has the last read of its repository, also for a visitor.
    db.execute(
        "INSERT OR REPLACE INTO refresh (repo, at) VALUES (?, '2026-12-17T11:57:00Z')", (REPO,)
    )
    assert "3 min ago</time>" in client.get(f"/pr/{REPO}/1").text
    post(client, "/logout")
    for path in (f"/pr/{REPO}/1", "/queues"):
        page = client.get(path).text
        assert f"<span>{NAME}: read " in page and "3 min ago</time>" in page, path
        assert updated not in page, path


def test_input_sections():
    text = (
        "===== triage:facts =====\n"
        '{"a": 1}\n'
        "===== triage:body =====\n"
        "Body ===== triage:body ===== in a line\n"
        '===== triage:review {"at": "t", "author": "eve", "state": "APPROVED"} =====\n'
        '===== triage:thread {"path": "a.rs", "line": 3} =====\n'
        '===== triage:file {"path": "src/x.rs", "class": "source"} =====\n'
        "+x\n"
        "===== triage:end =====\n"
    )
    got = [
        (s["id"], s["kind"], s["title"], s["text"], s["path"]) for s in views.input_sections(text)
    ]
    assert got == [
        ("in-1", "facts", "", '{"a": 1}\n', None),
        ("in-2", "body", "", "Body ===== triage:body ===== in a line\n", None),
        ("in-3", "review", "eve, approved", "", None),
        ("in-4", "thread", "a.rs:3", "", None),
        ("in-5", "file", "src/x.rs", "+x\n", "src/x.rs"),
    ]
    assert views.input_sections("===== triage:file {bad =====\nx\n")[0]["title"] == ""
    assert [s["kind"] for s in views.input_sections("no header\n")] == ["start"]
    assert views.input_sections("") == []
    # Only a "\n" starts a line.
    text = "===== triage:body =====\nx\r===== triage:facts =====\n"
    assert [s["text"] for s in views.input_sections(text)] == ["x\r===== triage:facts =====\n"]


def test_usage():
    attempts = [
        {
            "usage": {
                "input_tokens": 10,
                "cache_read_input_tokens": 30,
                "output_tokens": 5,
                "thinking_tokens": 4,
            },
            "cost_usd": 0.5,
            "duration_ms": 1500,
            "tool_calls": [{}, {}],
        },
        {"usage": {"cache_creation_input_tokens": 60}, "cost_usd": None, "duration_ms": None},
    ]
    attempts[1]["tool_calls"] = []
    got = views.usage(attempts)
    tokens = {"input": 10, "output": 5, "thinking": 4, "cache write": 60, "cache read": 30}
    assert got["tokens"] == tokens
    assert (got["read_in"], got["cached"], got["seconds"], got["tool_calls"]) == (100, 0.3, 1.5, 2)
    assert views.usage([])["cached"] is None


def test_days_and_age(now):
    minute, hour = 1 / 1440, 1 / 24
    values = [None, 29 / 86400, 31 / 86400, 59.4 * minute, 59.7 * minute, 0.5, 47.4 * hour, 1.99]
    got = [web.days(v) for v in values + [2, 10.4]]
    assert got == [
        "",
        "less than 1 min",
        "1 min",
        "59 min",
        "1 h",
        "12 h",
        "47 h",
        "2 days",
        "2 days",
        "10 days",
    ]
    assert web.age("2026-12-16T12:00:00Z") == "24 h" and web.age(None) == ""
    # A time after now, such as from clock skew, gives 0.
    assert web.age("2026-12-18T12:00:00Z") == "less than 1 min"
    assert web.age("2026-12-17T11:56:00Z") == "4 min" and web.age("2026-12-17T11:00:00Z") == "1 h"


def test_index_shows_the_phase_and_the_reviewers(client, github, db):
    add_pr(db, 1, reviews=[{"by": "Bob", "at": "2026-12-16T00:00:00Z", "state": "COMMENTED"}])
    add_run(db, 1)
    add_assignment(db, 1, "Bob", state="reviewed")
    phase = '<span class="badge">Waiting for author</span>'

    def cell():
        return re.search(r'data-label="Review">(.*?)</td>', client.get("/").text)[1]

    bob = avatar("Bob", "Commented", mark="…")
    assert cell() == f'<div>{phase}</div><div class="review-avatars">{bob}</div>'
    page = client.get(f"/pr/{REPO}/1").text
    assert f"{phase}</span>" in page and person("Bob", "Commented", mark="…") in page
    log_in(client, github)
    assert f"{phase}</span>" in client.get(f"/pr/{REPO}/1").text
    assert avatar("Bob", "Commented", mark="…", link=True) in cell()
    page = client.get("/").text
    assert f'<tr role="row" data-key="{REPO}#1" data-q-author=' in page
    assert "<b>1</b> Waiting for author<" in page


def test_queue_groups_put_new_commits_first():
    item = {"draft": False, "other_reviewer": None, "phase": "Waiting for author"}
    items = [item | {"id": n, "new_commits": n == 2} for n in (1, 2, 3)]
    assert [a["id"] for a in views.queue_groups(items)["Waiting for author"]] == [2, 1, 3]


def test_the_phase_of_a_pr(db, cfg, now):
    by_alice = {"by": "alice", "at": "2026-12-16T00:00:00Z", "state": "CHANGES_REQUESTED"}
    add_pr(db, 1)
    add_pr(db, 2, reviews=[by_alice])
    add_pr(db, 3, reviews=[by_alice | {"by": "dan", "state": "APPROVED"}])
    add_assignment(db, 3, "dan", state="reviewed")
    s, held = assigner.settings(db), assigner.all_open(db)
    got = [
        views.review(cfg, views.find_pr(db, REPO, n), held[REPO, n], s, now)["phase"]
        for n in (1, 2, 3)
    ]
    # An approval with no write access does not approve the PR.
    assert got == ["No reviewer", "Waiting for author", "Review requested"]


def test_the_pr_list_uses_the_classification(db, cfg, now):
    def category() -> str:
        [[pr], *_] = views.index(db, cfg, assigner.settings(db), now)
        return pr["category"]

    add_pr(db, 1, head_sha="new")
    enhancement = output(type={"value": "enhancement", "confidence": "high", "reason": ""})
    add_run(db, 1, out=enhancement)
    assert category() == "WebGPU enhancement"
    # A run on the current head goes before a newer run on another head.
    add_run(db, 1, head="new")
    add_run(db, 1, out=enhancement)
    assert category() == "WebGPU bug"


def test_the_end_of_an_assignment_shows(client, github, db, cfg, now):
    add_pr(db, 1)
    a = add_assignment(db, 1, "alice")
    log_in(client, github)
    paths = ("/queue", f"/pr/{REPO}/1")
    assert not any("expires" in client.get(path).text for path in paths)
    # It shows in the last 7 days.
    assigner.set_settings(db, {"expire_days": 9}, "test")
    assert not any("expires" in client.get(path).text for path in paths)
    assigner.set_settings(db, {"expire_days": 8}, "test")
    end = "2026-12-24T00:00:00Z"
    for path in paths:
        assert f'expires <time class="ago" datetime="{end}"' in client.get(path).text, path

    # The sync ends it right after that time.
    def state():
        return db.execute("SELECT state FROM assignment WHERE id = ?", (a,)).fetchone()[0]

    assigner.sync(db, cfg, store.parse(end))
    assert state() == "active"
    # An assignment that the sync does not end has no time.
    row = dict(db.execute("SELECT * FROM assignment").fetchone())
    pr = dict(views.find_pr(db, REPO, 1))
    assert views.expires(row, pr | {"draft": 1}, 8, now) is None
    sources = ({"source": "human"}, {"source": "manual"})
    for over in ({"state": "reviewed"}, *sources, {"other_reviewer": "Bob"}):
        assert views.expires(row | over, pr, 8, now) is None, over
    assigner.sync(db, cfg, store.parse(end) + timedelta(seconds=1))
    assert state() == "ended"


def test_the_assignees_of_github_show(client, github, db):
    assignees = [{"login": x, "by": "alice", "at": None, "human": True} for x in ("Bob", "erin")]
    add_pr(db, 1, assignees=assignees)
    add_run(db, 1)
    cell = re.search(r'data-label="Review">(.*?)</td>', client.get("/").text)[1]
    mark = '<span class="badge">Assignee</span>'
    people = "".join(avatar(x, "Assignee") for x in ("Bob", "erin"))
    assert cell == f'<div class="review-avatars">{people}</div>'
    page = client.get(f"/pr/{REPO}/1").text
    assert all(f"<li>{person(x, 'Assignee')}</li>" in page for x in ("Bob", "erin"))
    # An assignee who is also the reviewer shows once.
    add_assignment(db, 1, "bob")
    for login in (None, "alice"):
        if login:
            log_in(client, github, login)
        people = client.get(f"/pr/{REPO}/1").text.split("<h2>Reviewers</h2>")[1].split("</ul>")[0]
        assert people.count("<li>") == 2 and people.count(mark) == 1, login
        assert person("erin", "Assignee") in people, login
    post(client, "/logout")
    cell = re.search(r'data-label="Review">(.*?)</td>', client.get("/").text)[1]
    assert cell.count("Assignee</span>") == 1 and avatar("erin", "Assignee") in cell
    # The other lists of PRs show them too.
    add_pr(db, 2, assignees=assignees, draft=1)
    for path in ("/", "/contributor/carol"):
        assert client.get(path).text.count(avatar("erin", "Assignee")) == 2, path


def test_a_review_with_no_assignment_shows(client, github, db):
    at = "2026-12-16T00:00:00Z"
    reviews = [
        {"by": "carol", "at": at, "state": "COMMENTED", "head": "h"},
        {"by": "bob", "at": at, "state": "COMMENTED", "head": "old"},
        {"by": "bob", "at": at, "state": "APPROVED", "head": "h"},
        {"by": "stranger", "at": at, "state": "APPROVED", "head": "h"},
    ]
    add_pr(db, 1, reviews=reviews)
    add_pr(db, 2, author="Bob", reviews=reviews[:2])
    for n in (1, 2):
        add_run(db, n)
    approved = ("Bob", "Approved", "ok", "✓")

    def shown(number):
        """The people of the review cell of the list and of the reviewers of the PR page."""
        cell = client.get("/").text.split(f"/pr/{REPO}/{number}")[1].split("</tr>")[0]
        page = client.get(f"/pr/{REPO}/{number}").text
        people = re.findall(r'<ul class="reviewers">(.*?)</ul>', page, re.S)
        return re.search(r'data-label="Review">(.*?)</td>', cell)[1], "".join(people).strip()

    cell, people = shown(1)
    bob = avatar(*approved)
    assert cell == f'<div class="review-avatars">{bob}</div>'
    assert people == f"<li>{person(*approved)}</li>"
    # An author is not a reviewer of the own PR.
    assert shown(2) == ("", "")
    assert re.findall("<b>1</b> ([^<]+)<", client.get("/").text) == ["No reviewer", "Approved"]
    log_in(client, github)
    cell, people = shown(1)
    assert people == f"<li>{person(*approved, link=True)}</li>"
    assert f'data-act="/pr/{REPO}/1/assign"' in client.get(f"/pr/{REPO}/1").text
    # The review stays on the page of a new assignment.
    a = add_assignment(db, 1, "alice")
    page = client.get(f"/pr/{REPO}/1").text
    assert f"/assignment/{a}/return" in page and person(*approved, link=True) in page
    assert "<b>1</b> Review requested<" in client.get("/").text


def test_duration():
    got = [web.duration(v) for v in (None, 1.23, 59.96, 61, 3599.6)]
    assert got == ["", "1.2 s", "1 min 0 s", "1 min 1 s", "1 h 0 min"]


def test_transcript_turns_pairs_uses_results_and_calls():
    transcript = [
        {"kind": "thinking", "text": "plan"},
        # A cut input pairs with no call.
        {
            "kind": "tool_use",
            "id": "d",
            "tool": "mcp__harness__grep",
            "input": '{"pat',
            "cut": True,
        },
        {"kind": "tool_use", "id": "a", "tool": "mcp__harness__grep", "input": '{"pattern": "x"}'},
        {"kind": "tool_use", "id": "b", "tool": "mcp__harness__grep", "input": '{"pattern": "y"}'},
        {"kind": "tool_result", "id": "b", "text": "y\n" * 20, "error": False},
        {"kind": "tool_result", "id": "a", "text": "boom", "error": True},
        {"kind": "tool_result", "id": "z", "text": "lost", "error": False},
        {"kind": "tool_use", "id": "c", "tool": "StructuredOutput", "input": '{"summary": "s"}'},
        {"kind": "cut"},
    ]
    calls = [
        {"tool": "grep", "args": {"pattern": "y", "context": 0}, "chars": 40, "items": []},
        {"tool": "grep", "args": {"pattern": "x", "context": 0}, "chars": 0, "error": "boom"},
        {
            "tool": "search_github",
            "args": {"query": "q"},
            "chars": 9,
            "items": [{"repo": REPO, "number": 5}, {"repo": "x/y", "number": 6}],
        },
    ]
    href = lambda repo, number: f"/pr/{repo}/{number}" if repo == REPO else None  # noqa: E731
    turns, free = views.transcript_turns(transcript, calls, href)
    kinds = ["thinking", "tool", "tool", "tool", "result", "tool", "cut"]
    assert [t["kind"] for t in turns] == kinds
    d, a, b = turns[1:4]
    assert (d["args"], d["call"]) == (None, None)
    assert (a["tool"], a["args"], a["call"]["error"]) == ("grep", [("pattern", "x")], "boom")
    assert (a["result"]["text"], a["result"]["error"], a["result"]["short"]) == ("boom", True, True)
    assert (b["call"]["chars"], b["result"]["lines"], b["result"]["short"]) == (40, 21, False)
    assert turns[4]["result"]["text"] == "lost"
    assert (turns[5]["tool"], turns[5]["args"], turns[5]["result"]) == (
        "StructuredOutput",
        None,
        None,
    )
    assert [i["href"] for i in free[0]["items"]] == [f"/pr/{REPO}/5", None]


def test_transcript_turns_times():
    transcript = [
        {"kind": "thinking", "text": "plan", "at": 20.5},
        {"kind": "tool_use", "id": "a", "tool": "mcp__harness__grep", "input": "{}", "at": 21},
        {"kind": "tool_use", "id": "b", "tool": "mcp__harness__grep", "input": "{}", "at": 21},
        {"kind": "tool_result", "id": "a", "text": "x", "error": False, "at": 21.5},
        {"kind": "text", "text": "done", "at": 81.5},
    ]
    turns, _ = views.transcript_turns(transcript, [], lambda repo, number: None)
    assert [t["seconds"] for t in turns] == [20.5, 0.5, None, 60]
    # Entries with no times.
    old = [{k: v for k, v in e.items() if k != "at"} for e in transcript]
    turns, _ = views.transcript_turns(old, [], lambda repo, number: None)
    assert {t["seconds"] for t in turns} == {None}


def test_model_output_links_only_config_repos(db, cfg):
    add_pr(db, 1)
    add_pr(db, 9)
    out = output(
        related=[
            {"repo": REPO, "number": 9, "relation": "fixes", "reason": "r"},
            {"repo": REPO, "number": 8, "relation": "related", "reason": "r"},
            {"repo": "o/s", "number": 9, "relation": "related", "reason": "r"},
            {"repo": REPO, "number": "9", "relation": "related", "reason": "r"},
            {"repo": REPO, "number": 0, "relation": "related", "reason": "r"},
        ],
        findings=[{"path": "src/x.rs", "line": 2, "text": "t"}],
    )
    run = db.execute("SELECT * FROM run WHERE id = ?", (add_run(db, 1, out=out),)).fetchone()
    said = views.model_said(db, cfg, run, {"src/x.rs": "in-4"})
    hrefs = [f"/pr/{REPO}/9", f"https://github.com/{REPO}/issues/8", None, None, None]
    assert [r["href"] for r in said["related"]] == hrefs
    assert said["findings"][0]["anchor"] == "in-4"
    names = {v["name"]: (v["value"], v["tone"]) for v in said["verdicts"]}
    assert names == {
        "authorship": ("AI-written", "info"),
        "type": ("bug", "info"),
        "impact": ("webgpu", "info"),
        "injection": ("no", ""),
        "security": ("yes", "bad"),
        "serious fix": ("no", ""),
        "trivial": ("no", ""),
    }


def test_run_page(client, github, db):
    evil = "<script>alert(1)</script>‮"
    add_pr(db, 1)
    first = add_run(db, 1, status="failed")
    run_id = add_run(db, 1)
    last = add_run(db, 1)
    message = (
        "===== triage:body =====\n"
        f"{evil}\n"
        '===== triage:file {"path": "' + evil[:-1] + '"} =====\n'
        "+x\n"
    )
    db.execute("UPDATE run SET input = ? WHERE id = ?", (message, run_id))
    transcript = [
        {
            "kind": "tool_use",
            "id": "a",
            "tool": "mcp__harness__grep",
            "input": json.dumps({"p": evil}),
        },
        {"kind": "tool_result", "id": "a", "text": evil, "error": True},
        {"kind": "text", "text": evil, "cut": True},
        {"kind": "cut"},
    ]
    db.execute(
        "UPDATE attempt SET transcript = ?, errors = '[]' WHERE run_id = ? AND n = 2",
        (json.dumps(transcript), run_id),
    )
    log_in(client, github)
    page = client.get(f"/run/{run_id}").text
    assert "<script>alert" not in page and "‮" not in page
    assert page.count("&lt;script&gt;alert(1)&lt;/script&gt;\\u{202e}") >= 4
    assert f'href="/run/{first}"' in page and f'href="/run/{last}"' in page
    assert 'href="#in-1"' in page and 'id="in-2"' in page and 'data-find="the input"' in page
    # A file keeps its lines; other sections wrap.
    assert '<pre id="in-2-text" class="code">' in page and '<pre id="in-1-text">' in page
    assert '<p class="header">===== triage:body =====</p>' in page
    assert '<span class="badge bad">error</span>' in page and "reached its size limit" in page
    assert (
        '<span class="badge bad">failed</span>' in page
        and '<span class="badge ok">ok</span>' in page
    )


def seed_public_run(db, number=1, flag=True) -> int:
    """A run that a visitor can see, with `MARK` in each private text, and no private text or a
    false verdict if not `flag`. Its public texts do not depend on `flag`."""
    mark = f"{MARK}private " if flag else ""
    verdict = {"verdict": flag, "confidence": "high" if flag else "low"}
    out = output(
        said="The ",
        injection={"verdict": False, "quote": f"{mark}quote"},
        security=verdict | {"reach": "web" if flag else None, "reason": f"{mark}security"},
        serious_fix=verdict | {"reason": f"{mark}serious"},
        tags=[{"label": "crash", "confidence": "medium", "reason": "The tag"}],
        earlier={"1": {"status": "fixed", "reason": f"{mark}earlier"}},
    )
    labels = {"by_model": ["crash", *([f"{mark}label"] if flag else [])], "new": ["crash"]}
    run_id = add_run(db, number, out=out, labels=labels, described=True)
    private = ["quote", "security", "serious_fix.reason", "earlier.reason", f"{mark}cut"]
    cuts = ["summary", "finding.text", *(private if flag else [])]
    db.execute(
        "UPDATE run SET cuts = ?, error = ?, trigger = 'head' WHERE id = ?",
        (json.dumps(cuts), f"{mark}error", run_id),
    )
    call = {"kind": "tool_use", "tool": "mcp__harness__grep", "input": f"{mark}input"}
    answer = {"kind": "tool_result", "text": "x" * 1234, "error": False}
    transcript = [
        {"kind": "thinking", "text": f"{mark}thinking", "at": 1.0},
        {"kind": "text", "text": f"{mark}text", "at": 2.0},
        call | {"id": f"{mark}a", "at": 3.0},
        answer | {"id": f"{mark}a", "at": 5.5} | ({"text": MARK.ljust(1234)} if flag else {}),
        call | {"id": "b", "tool": "mcp__harness__read_file", "at": 6.0},
        answer | {"id": "b", "text": "y", "error": True, "at": 6.5},
        call | {"id": "c", "tool": "StructuredOutput", "at": 7.0},
        answer | {"id": "c", "text": f"{mark}schema error", "error": True, "at": 7.5},
        {"kind": "tool_result", "id": "d", "text": f"{mark}lost", "error": False, "at": 8.0},
        {"kind": "cut"},
    ]
    item = {"repo": REPO, "number": 987654}
    calls = [{"tool": "grep", "args": {"p": f"{mark}arg"}, "chars": 7, "items": [item]}] * 3
    db.execute(
        "UPDATE attempt SET transcript = ?, tool_calls = ?, raw_output = ?, errors = ?"
        " WHERE run_id = ?",
        (
            json.dumps(transcript),
            json.dumps([c | {"error": f"{mark}toolerror"} for c in calls]),
            json.dumps({"summary": f"{mark}raw"}),
            json.dumps([f"{mark}schema error"] * (3 if flag else 1)),
            run_id,
        ),
    )
    db.execute("UPDATE attempt SET errors = '[]' WHERE run_id = ? AND n = 2", (run_id,))
    return run_id


def test_a_public_run_page_has_no_private_text(client, github, db, cfg):
    add_pr(db, 1)
    url = f"/run/{seed_public_run(db)}"

    def check():
        r = client.get(url)
        assert r.status_code == 200 and r.headers["X-Robots-Tag"] == "noindex"
        for word in (MARK, "987654", "njection", "ecurity", "erious", "/runs", 'class="tabs"'):
            assert word not in r.text, word
        return r.text

    page = check()
    for text in ("system prompt", "input", "docver", "schema", "The summary", "The tag"):
        assert text in page, text
    assert "<dt>Cuts" not in page and "head run" not in page
    assert page.count("not public</span>") == 3
    shape = re.search(r'<ol class="shape">(.*?)</ol>', page, re.S)[1]
    assert re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", shape)).strip() == (
        "grep 2.5 s · 0:03 read_file error 0.5 s · 0:06 StructuredOutput error 0.5 s · 0:07"
    )
    log_in(client, github, "mallory")
    check()
    log_in(client, github)
    page = client.get(url).text
    for field in ("security", "serious", "raw", "thinking", "text", "input", "schema error"):
        assert f"{MARK}private {field}" in page, field
    post(client, "/public-view/start")
    check()
    assert MARK not in json.dumps(views.public_run(db, cfg, 1))


def test_public_run_is_an_allowlist(db, cfg):
    add_pr(db, 1)
    seed_public_run(db)
    view = views.public_run(db, cfg, 1)
    assert set(view) == {
        *("run", "attempts", "sections", "said", "labels", "usage", "seconds", "before", "after")
    }
    assert set(view["run"]) == {
        *("id", "repo", "number", "status", "model", "effort", "started_at"),
        *("finished_at", "head_sha", "base_sha", "prompt_sha", "trees", "docs"),
        "prompt_version",
        *("cost_usd", "system_prompt", "schema", "input"),
    }
    assert set(view["said"]) == {
        *("model", "at", "summary", "authorship", "verdicts", "findings", "related")
    }
    assert [v["name"] for v in view["said"]["verdicts"]] == list(views.PUBLIC_VERDICTS)
    for a in view["attempts"]:
        assert set(a) == {"n", "failed", "cost_usd", "duration_ms", "tokens", "tools"}
        assert {k for t in a["tools"] for k in t} == {"tool", "at", "seconds", "error"}
    # A run whose prompt did not call the other texts public shows its findings only.
    db.execute("""UPDATE run SET schema = '{"blocking": 1}'""")
    view = views.public_run(db, cfg, 1)
    assert set(view["said"]) == {"model", "at", "findings", "related"}
    assert not view["said"]["related"] and not any(x["reason"] for x in view["labels"]["labels"])


def test_a_flag_is_invisible_on_a_public_run_page(client, db):
    pages, answers = [], []
    for n, flag in ((101, True), (303, False)):
        add_pr(db, n)
        run_id = seed_public_run(db, n, flag)
        page = client.get(f"/run/{run_id}").text.replace(str(n), "N")
        pages.append(re.sub(rf"(/run/|[Rr]un ){run_id}\b", r"\1N", page))
        answers.append(client.get(f"/api/run/{run_id}").json() | {"id": 0, "number": 0})
    assert "Finding title" in pages[0] and pages[0] == pages[1]
    assert answers[0]["findings"] and answers[0] == answers[1]


def test_a_run_that_is_not_public_looks_like_an_unknown_one(client, github, db, cfg):
    hostile = output(injection={"verdict": True, "quote": "q"})
    for n, over in ((1, {}), (2, {}), (3, {}), (4, {"draft": 1}), (5, {"repo": "x/y"})):
        add_pr(db, n, **over)
    first = add_run(db, 1)
    hidden = [
        add_run(db, 1, status="failed"),
        add_run(db, 1, out=hostile),
        add_run(db, 1, status="running"),
        add_run(db, 1, reviewed=False),
    ]
    last = add_run(db, 1)
    # The newest verdict hides the review of the PR, and with it the earlier runs.
    hidden += [add_run(db, 2), add_run(db, 2, out=hostile), add_run(db, 3, status="failed")]
    hidden += [add_run(db, 4), add_run(db, 5, repo="x/y")]
    db.execute("UPDATE run SET trigger = 'retry' WHERE id = ?", (last,))
    for path in ("/run", "/api/run"):
        unknown = client.get(f"{path}/99")
        assert unknown.status_code == 404
        for run_id in hidden:
            r = client.get(f"{path}/{run_id}")
            # The login button has the path of the request.
            text = r.text.replace(f'next={path}/{run_id}"', f'next={path}/99"')
            assert (r.status_code, text) == (404, unknown.text), (path, run_id)
    found = [client.get(f"/api/run/{x}").json() for x in (first, last)]
    assert [(x["before"], x["after"]) for x in found] == [(None, last), (first, None)]
    pages = [client.get(f"/run/{x}").text for x in (first, last)]
    # The links go past the hidden runs, and no trigger tells of one.
    assert [re.findall(r'href="/run/(\d+)"', p) for p in pages] == [[str(last)], [str(first)]]
    assert "retry" not in pages[1]
    links = [re.findall(r"/run/\d+", client.get(f"/pr/{REPO}/{n}").text) for n in (1, 2, 3, 4)]
    assert links == [[f"/run/{last}"], [], [], []]
    log_in(client, github)
    assert client.get(f"/run/{hidden[1]}").status_code == 200


def test_the_runs_page_shows_the_run_queue(client, github, db, cfg):
    log_in(client, github)
    assert "No PR waits for a run." in client.get("/runs").text
    assigner.set_settings(db, {"max_concurrent_runs": 1}, "alice")
    for n in (1, 2, 3):
        add_pr(db, n, ready_at=f"2026-12-0{n}T00:00:00Z")
    add_run(db, 1, status="running")
    assigner.request_run(db, cfg, REPO, 3, "alice", store.now())

    def rows():
        part = client.get("/runs").text.split('data-live="queue"')[1].split("</section>")[0]
        found = re.findall(r'<tr role="row">\n(<td.*?)</tr>', part, re.S)
        return [" ".join(re.sub("<[^>]+>|&nbsp;", " ", x).split()) for x in found]

    assert rows() == [
        f"1 {NAME}#3 PR 3 manual soon",
        f"2 {NAME}#2 PR 2 first in about 5 min",
    ]
    assigner.set_settings(db, {"max_runs_per_day": 0}, "alice")
    assert rows() == [f"1 {NAME}#3 PR 3 manual held", f"2 {NAME}#2 PR 2 first held"]
    assert "Runs held" in client.get("/runs").text


@pytest.mark.parametrize(
    ("pr", "failed", "text"),
    [
        ({}, 0, "AI review: position 1 in the queue, starts soon"),
        ({}, 1, "AI review: position 1 in the queue, starts soon"),
        ({}, 3, "No AI review: 3 runs failed on the current head"),
        ({"draft": 1}, 0, "No AI review while the PR is a draft"),
        ({"state": "closed"}, 0, "No AI review"),
    ],
)
def test_the_pr_page_says_why_there_is_no_review(client, github, db, pr, failed, text):
    add_pr(db, 1, **pr)
    for _ in range(failed):
        add_run(db, 1, status="failed")
    public = client.get(f"/pr/{REPO}/1").text
    assert f'<p class="muted">{views.NO_REVIEW if failed == 3 else text}</p>' in public
    log_in(client, github)
    assert f'<p class="muted">{text}</p>' in client.get(f"/pr/{REPO}/1").text


def test_runs_page(client, github, db):
    seed_private(db)
    db.execute("UPDATE run SET error = ? WHERE id = 1", (f"{MARK}first line\nsecond line",))
    db.execute("UPDATE run SET status = 'running', finished_at = NULL WHERE id = 6")
    assert client.get("/runs").status_code == 404
    log_in(client, github, "mallory")
    assert client.get("/runs").status_code == 404
    log_in(client, github)
    page = client.get("/runs").text
    rows = re.findall(
        r'<tr [^>]*data-q-state="(\w+)"[^>]*>\n<td role="cell" class="head">(.*?)</td>', page
    )
    # Newest first, each with its state and a link to its page.
    got = [(state, re.sub("<[^>]+>", "", link)) for state, link in rows]
    states = ["running", "failed", "failed", "ok", "ok", "failed"]
    assert got == [(state, f"run {6 - i}") for i, state in enumerate(states)]
    assert f"<summary>{MARK}first line</summary>" in page and "second line" in page
    assert (
        f'href="/pr/{REPO}/1"><span class="pr-ref">{NAME}#1</span> <span class="pr-title"' in page
    )
    assert "10 in<br>0 out" in page and "model, medium" in page


def test_maintainer_pr_page(client, github, db):
    seed_private(db)
    log_in(client, github)
    page = client.get(f"/pr/{REPO}/1").text
    heads = [h.strip() for h in re.findall(r"<h2>([^<]+)<", page)]
    assert heads == ["Reviewers", "Priority", "Runs"]
    parts = (
        r'<h2>(\w+)|<details class="block"(?: id="\w+")?( open)?>\s*<summary>([A-Za-z ]+)'
        r'|<p class="(meta|summary)"'
    )
    mine = re.findall(parts, page)
    post(client, "/logout")
    public = re.findall(parts, client.get(f"/pr/{REPO}/1").text)
    # The public page has the same parts in the same order, less those of the maintainers.
    assert public == [x for x in mine if x[0] != "Runs" and not x[2].startswith("History")]
    assert 'id="findings"' in page
    assert [x[2].strip() for x in public if x[1]] == ["Automated review", "Related"]
    assert '<p class="summary">The summary</p>' in page
    assert "Finding title" in page and f"{MARK}error" in page
    assert 'href="/run/1"' in page and 'href="/run/2"' in page
    # The runs are rows that link to the run pages, with no output JSON.
    assert '"summary":' not in page and f"{MARK}raw" not in page


def test_assignment_changes(client, github, db):
    for n in (1, 2):
        add_pr(db, n)
        add_run(db, n)
    a = add_assignment(db, 1, "alice")
    human = add_assignment(db, 2, "Bob", "human")
    log_in(client, github, "Bob")
    token = csrf(client)
    queue = client.get("/queue").text
    assert f'data-act="/assignment/{human}/return"' in queue
    db.execute("UPDATE assignment SET state = 'reviewed' WHERE id = ?", (a,))
    page = client.get(f"/pr/{REPO}/1").text
    assert f'data-act="/assignment/{a}/return"' in page and "/1/assign" not in page
    # app.js sends the select of the `.act` box of a button: the give back box has none.
    [box] = re.findall(r'<div class="act">(?:(?!</div>).)*/return.*?</div>', page, re.S)
    assert "<select" not in box
    # Any maintainer may move any assignment; the audit row has the acting login.
    r = post(client, f"/assignment/{a}/move", {"reviewer": "bob"}, token)
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert f"Reassign {NAME}#1 to" in client.get("/queue").text
    query = "SELECT id FROM assignment WHERE number = 1 AND state != 'ended'"
    [a] = db.execute(query).fetchone()
    post(client, f"/assignment/{a}/move", {"reviewer": "dan"}, token)
    [a] = db.execute(query).fetchone()
    rows = db.execute("SELECT reviewer, source FROM assignment WHERE state != 'ended' ORDER BY id")
    assert [tuple(x) for x in rows] == [("Bob", "human"), ("dan", "dispatch")]
    r = post(client, f"/assignment/{a}/return", {}, token)
    assert r.json() == {"ok": True}
    actors = db.execute("SELECT DISTINCT actor FROM audit WHERE kind = 'assignment'").fetchall()
    assert [x[0] for x in actors] == ["Bob"]
    audit = re.sub("<[^>]+>", "", client.get("/audit").text)
    assert f"{NAME}#1&nbsp; · dan (assignment {a})" in audit
    # The PR has no open assignment: the page offers "Assign to", with the login first chosen.
    page = client.get(f"/pr/{REPO}/1").text
    assert (
        f'data-act="/pr/{REPO}/1/assign"' in page
        and '<option value="Bob" selected>Bob</option>' in page
    )
    r = post(client, f"/pr/{REPO}/1/assign", {"reviewer": "alice"}, token)
    new = r.json()["assignment"]
    assert db.execute("SELECT source FROM assignment WHERE id = ?", (new,)).fetchone()[0] == (
        "manual"
    )
    # Refusals are a 422 with the message.
    for path, body, message in [
        (f"/assignment/{a}/move", {"reviewer": "Bob"}, f"assignment {a} is ended"),
        (f"/assignment/{new}/move", {"reviewer": "eve"}, "eve is not a reviewer"),
        ("/assignment/99/return", {}, "no assignment 99"),
        (f"/pr/{REPO}/1/assign", {"reviewer": "Bob"}, "active assignment of alice"),
    ]:
        r = post(client, path, body, token)
        assert r.status_code == 422 and message in r.json()["errors"]["assignment"], path
    # No CSRF token, no change.
    assert post(client, f"/assignment/{new}/return", {}, "wrong").status_code == 403
    assert db.execute("SELECT state FROM assignment WHERE id = ?", (new,)).fetchone()[0] == (
        "active"
    )


def test_maintainers_see_the_verdict_and_an_outdated_run(client, github, db):
    add_pr(db, 1, author="alice")
    add_run(db, 1, out=output(findings=[finding()]), head="old")
    log_in(client, github)
    page = client.get(f"/pr/{REPO}/1").text
    assert f'<span class="badge bad">Possible problems</span> {bars("high")}' in page
    assert '<p><span class="badge">Outdated</span> <code>old</code></p>' in page
    # The author of the PR is not in the list of reviewers.
    [options] = re.findall(r'<select aria-label="Reviewer">(.*?)</select>', page)
    assert "alice" not in options and "Bob" in options


def test_the_choices_of_a_reviewer(client, github, db, cfg):
    add_pr(db, 1, author="Alice")
    a = add_assignment(db, 1, "dan")
    assigner.set_reviewer(db, cfg, "Bob", paused=True, actor="test")
    log_in(client, github)
    for path in ("/queue/dan", f"/pr/{REPO}/1"):
        # Neither the author nor the reviewer; a paused reviewer has a mark.
        [options] = re.findall(
            r'<select aria-label="Reassign [^>]*>(.*?)</select>', client.get(path).text
        )
        assert options == '<option value="Bob">Bob (paused)</option>', path
    # A blocked reviewer is a choice: the assignment clears the block.
    db.execute("UPDATE pr SET author = 'carol'")
    db.execute(
        "UPDATE assignment SET reviewer = 'alice', state = 'ended', end_reason = 'given_back'"
    )
    page = client.get(f"/pr/{REPO}/1").text
    [options] = re.findall(r'<select aria-label="Reviewer">(.*?)</select>', page)
    assert re.findall('value="([^"]+)"', options) == ["alice", "Bob", "dan"]
    assert options.count("selected") == 1 and 'value="alice" selected' in options
    assert "/unblock/alice" in page and f"/assignment/{a}/" not in page


def test_run_request(client, github, db):
    add_pr(db, 1, draft=1)
    add_pr(db, 2)
    add_run(db, 2)
    add_pr(db, 3)
    add_run(db, 3, status="running")
    add_pr(db, 4, state="closed")
    path = f"/pr/{REPO}/1/triage"
    assert post(client, path, token="").status_code == 404
    log_in(client, github, "Bob")
    token = csrf(client)
    page = client.get(f"/pr/{REPO}/1").text
    assert f'data-act="{path}"' in page and "Triage now" in page
    assert post(client, path, {}, "wrong").status_code == 403
    assert db.execute("SELECT count(*) FROM request").fetchone()[0] == 0
    # A draft and a classified PR take a request; it shows on the PR page and the list.
    for n in (1, 2):
        r = post(client, f"/pr/{REPO}/{n}/triage", {}, token)
        assert r.status_code == 200 and r.json() == {"ok": True}
    rows = db.execute("SELECT repo, number, actor, at FROM request ORDER BY number").fetchall()
    assert [tuple(x) for x in rows] == [
        (REPO, 1, "Bob", "2026-12-17T12:00:00Z"),
        (REPO, 2, "Bob", "2026-12-17T12:00:00Z"),
    ]
    audit = db.execute("SELECT actor, kind, subject FROM audit WHERE kind = 'request'").fetchall()
    assert [tuple(x) for x in audit] == [
        ("Bob", "request", f"{REPO}#1"),
        ("Bob", "request", f"{REPO}#2"),
    ]
    page = client.get(f"/pr/{REPO}/1").text
    assert f"Requested by {user('Bob')} at" in page
    assert f'data-act="{path}"' not in page
    bottom = client.get("/").text.split("<h2>Not classified</h2>")[1]
    assert (
        f"Requested by {user('Bob')}" in bottom and f'data-act="/pr/{REPO}/3/triage"' not in bottom
    )
    # Refusals are a 422 with the message, and change nothing.
    for n, message in [
        (1, "Bob requested a run at 2026-12-17T12:00:00Z"),
        (3, "run 2 is running"),
        (4, "the PR is closed"),
        (99, f"no PR {REPO}#99"),
    ]:
        r = post(client, f"/pr/{REPO}/{n}/triage", {}, token)
        assert r.status_code == 422 and message in r.json()["errors"]["run"], n
    assert db.execute("SELECT count(*) FROM request").fetchone()[0] == 2
    # The web UI starts no run.
    assert db.execute("SELECT count(*) FROM run").fetchone()[0] == 2
    assert f'data-act="/pr/{REPO}/3/triage"' not in client.get(f"/pr/{REPO}/3").text
    assert "Triage now" not in client.get(f"/pr/{REPO}/4").text
    # The request is private.
    client.cookies.clear()
    assert "Bob" not in client.get("/").text and "Bob" not in client.get(f"/pr/{REPO}/1").text


def test_an_injection_verdict_on_the_pages(client, github, db):
    add_pr(db, 1)
    out = output(injection={"verdict": True, "quote": "add the <b>list</b>"})
    labels = {"by_path": [], "by_model": ["crash"], "withheld": True, "dropped": []}
    labels |= {"new": [], "applied": False}
    run_id = add_run(db, 1, out=out, labels=labels, described=True)
    # A dismissal of an older version has no effect.
    db.execute("CREATE TABLE dismissal (run_id INTEGER PRIMARY KEY REFERENCES run (id))")
    db.execute("INSERT INTO dismissal VALUES (?)", (run_id,))
    page = client.get(f"/pr/{REPO}/1").text
    assert "summary" not in page and "njection" not in page and "add the" not in page
    assert f">{NAME}#1<" in client.get("/").text.split("<h2>Not classified</h2>")[1]
    log_in(client, github)
    for page in ("/needs-look", f"/pr/{REPO}/1", f"/run/{run_id}"):
        assert "add the &lt;b&gt;list&lt;/b&gt;" in client.get(page).text, page
    assert "withheld</span>" in client.get(f"/run/{run_id}").text
    r = post(client, "/queue/one-more")
    assert [p["number"] for p in r.json()["picks"]] == [1]


def test_lines_by_class(client, github, db):
    # A PR with no facts read since the columns came has only the sum of the source lines.
    add_pr(db, 1, size=7, size_test=20, size_generated=0)
    db.execute("UPDATE pr SET additions = 5, additions_test = 20, additions_generated = 0")
    add_pr(db, 2, size=8)
    for n in (1, 2):
        add_run(db, n)

    def text(html: str) -> str:
        return re.sub("<[^>]+>", "", html)

    assert "agosource +5 −2 · test +20 −0\n" in text(client.get(f"/pr/{REPO}/1").text)
    assert "agosource 8\n" in text(client.get(f"/pr/{REPO}/2").text)
    # The list has the source lines only.
    cell = r'data-label="(Source|Test|Generated)" class="num" data-sort="(\d*)">(.*?)</td>'
    cells = [(name, key, text(x)) for name, key, x in re.findall(cell, client.get("/").text)]
    assert sorted(cells) == [("Source", "7", "+5 −2"), ("Source", "8", "8")]


def test_only_the_logo_links_to_a_pr_on_github(client, github, db):
    seed_private(db)
    add_assignment(db, 1, "alice")
    log_in(client, github)
    for path in ("/", f"/pr/{REPO}/1", "/queue", "/runs", "/security", "/run/1"):
        links = re.findall(
            r'<a [^>]*href="https://github.com/[^>]*/(?:pull|issues)/[^>]*>(.*?)</a>',
            client.get(path).text,
        )
        # The queue and the page of a PR name GitHub after the logo.
        name = "GitHub" if path in ("/queue", f"/pr/{REPO}/1") else ""
        assert links and set(links) <= {"", name} and links[0] == name, path
        tags = re.findall(r'<a [^>]*href="https://github.com/[^>]*>', client.get(path).text)
        assert all('target="_blank"' in tag for tag in tags), path


def test_label_table_matches_github_labels_as_label_key():
    run = {"id": 1, "labels": json.dumps({"by_path": ["area: Core"]}), "output": "{}"}
    got = views.run_labels(run, [{"name": "area:  core", "by": "x", "human": True}])
    [row] = got["labels"]
    assert row["label"] == "area: Core" and row["human"] is True


def old_prompt(db, *numbers):
    """Make the runs of PRs ones from before the prompt version."""
    for number in numbers:
        db.execute("UPDATE run SET prompt_version = NULL WHERE number = ?", (number,))


def test_the_prompt_backlog(client, github, db):
    log_in(client, github)

    def shown():
        section = client.get("/status").text.split('<section id="prompt"')[1].split("</section>")[0]
        return re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", section.partition(">")[2])).strip()

    assert shown() == "Prompt backlog None"
    for number in (1, 2, 3, 4):
        add_pr(db, number, draft=int(number == 4))
        add_run(db, number)
    assert shown() == "Prompt backlog All 3 PRs on the current prompt"
    old_prompt(db, 1, 2, 4)
    counts = "1 of 3 on the current prompt 0 of 50 Runs a day"
    waiting = f"Prompt backlog Waiting {{}} {counts} Pause"
    assert shown() == waiting.format("The session use is not known")
    add_usage(db)
    assert shown() == f"Prompt backlog {counts} Pause"
    # A new PR gets its run first.
    add_pr(db, 5)
    assert shown() == waiting.format("Other runs go first")
    db.execute("DELETE FROM pr WHERE number = 5")

    rows = db.execute("SELECT count(*) FROM audit").fetchone()[0]
    for path, old, new in (("pause", 0, 1), ("resume", 1, 0)):
        assert f'data-act="/status/{path}"' in client.get("/status").text
        assert post(client, f"/status/{path}").json() == {"ok": True}
        assert post(client, f"/status/{path}").json() == {"ok": True}
        audit = db.execute("SELECT * FROM audit ORDER BY id DESC").fetchone()
        assert (audit["actor"], audit["subject"]) == ("alice", "prompt_paused")
        assert (audit["old"], audit["new"]) == (str(old), str(new))
        paused = f"Prompt backlog Paused {counts} Resume"
        assert shown() == (paused if new else f"Prompt backlog {counts} Pause")
    assert db.execute("SELECT count(*) FROM audit").fetchone()[0] == rows + 2

    run_id = add_run(db, 1, status="running")
    db.execute("UPDATE run SET trigger = 'prompt', started_at = '2026-12-17T11:55:00Z'")
    db.execute("UPDATE run SET trigger = 'first' WHERE id != ?", (run_id,))
    running = f"Running {NAME}#1 &nbsp; · run {run_id} · started 5 min ago"
    assert running in shown() and "1 of 50 Runs a day" in shown()
    # A run in progress ends, also after a pause.
    post(client, "/status/pause")
    assert f"Paused {NAME}#1" in shown()


def test_prs_that_get_no_prompt_run_have_a_reason(client, github, db):
    log_in(client, github)
    add_usage(db)
    for number, head in ((1, "h"), (2, "other")):
        add_pr(db, number)
        add_run(db, number, head=head)
    old_prompt(db, 1, 2)
    db.execute("UPDATE run SET started_at = '2026-12-17T11:00:00Z'")
    for _ in range(3):
        add_run(db, 1, status="failed")
    page = client.get("/status").text
    assert "2 PRs with a new head or too many failed runs" in page and "0 of 2</b>" in page


def test_a_failed_prompt_run_does_not_show_on_a_pr_with_a_review(client, github, db):
    add_pr(db, 1)
    add_run(db, 1, described=True)
    old_prompt(db, 1)
    paths = ("/", f"/pr/{REPO}/1", f"/api/pr/{REPO}/1")
    public = [client.get(path).text for path in paths]
    failed = [add_run(db, 1, status="failed") for _ in range(3)]
    db.execute("UPDATE run SET trigger = 'prompt' WHERE status = 'failed'")
    assert [client.get(path).text for path in paths] == public
    log_in(client, github)
    page = client.get(f"/pr/{REPO}/1").text
    assert "Finding title" in page and f'href="/run/{failed[-1]}"' in page
    assert "Due:" not in page and "Finding title" not in client.get("/needs-look").text
    assert f"{NAME}#1" not in client.get("/needs-look").text


def test_the_label_write_warns_of_reviews_from_an_older_prompt(client, github, db, cfg):
    log_in(client, github)
    seed_writes(db)
    warning = '<span class="badge warn">Older prompt</span>'
    assert warning not in client.get("/settings/write_labels").text
    # The labels of #3 are on GitHub.
    old_prompt(db, 1, 3)
    assert f"{warning} 1 PR</p>" in client.get("/settings/write_labels").text
    cfg.prompt_version = 2
    assert f"{warning} 2 PRs</p>" in client.get("/settings/write_labels").text
    assert warning not in client.get("/settings/write_label_descriptions").text


def test_status_warns_of_old_mac_docs(client, github, db, cfg):
    assert set(views.MAC_DOCS) == {d.name for d in agent_docs.config.load() if d.needs_mac}
    log_in(client, github)
    assert "Mac headers missing" in client.get("/status").text
    for name in views.MAC_DOCS:
        (cfg.var / "docs" / name).mkdir(parents=True)
        (cfg.var / "docs" / name / agent_docs.fetch.STATE).touch()
    assert "Mac headers" not in client.get("/status").text
    old = (store.now() - timedelta(days=91)).timestamp()
    os.utime(cfg.var / "docs" / views.MAC_DOCS[0] / agent_docs.fetch.STATE, (old, old))
    assert "Mac headers old" in client.get("/status").text


def test_status_shows_the_storage(client, github, db, cfg):
    for path, size in [("git/a.git/objects/x", 3_000_000), ("docs/wgsl/y", 5_000)]:
        file = cfg.var / path
        file.parent.mkdir(parents=True)
        file.write_bytes(b"x" * size)
    log_in(client, github)
    assert "<b>–</b><span>Git mirrors</span>" in client.get("/status").text
    add_daemon(db, "2026-12-17T08:00:00Z")
    daemon.measure(db, cfg)
    page = client.get("/status").text
    assert "<b>3.0 MB</b><span>Git mirrors</span>" in page
    assert "<b>5.0 kB</b><span>docs</span>" in page
    assert views.storage(db, cfg)["database"] >= store.path(cfg).stat().st_size > 0


def test_only_users_have_an_avatar(client, github, db):
    log_in(client, github)
    page = client.get("/audit").text
    assert user("alice") in page and 'data-label="Actor">config<' in page
    macros = client.app.app.state.templates.globals
    # The kept result of an escaped text is not that of an equal plain text.
    assert "<b>" in macros["chip"](Markup("<b>x"), None)
    assert "<b>" not in macros["chip"]("<b>x", None)
    macro = macros["user"]
    assert 'src="https://avatars.githubusercontent.com/a%22%3Eb?s=64"' in macro('a">b')
    assert macro(None) == "" and macro("renovate", "bot") == "renovate"


def test_claude_subscription(client, github, db):
    log_in(client, github)
    body = client.get("/status").text
    assert "Limiter off: no usage reading." in body
    assert "<b>0 of 100</b><span>Runs a day</span>" in body
    assert ">Idle</span></button>" not in body and "Daemon not started</span>" in body
    window = {"label": "<b>Fable</b>", "used_percent": 21, "window_minutes": 10080}
    window |= {"resets_at": None, "pace_stage": "behind", "pace_summary": "Lasts until reset"}
    add_usage(db)
    db.execute(
        "UPDATE usage SET data = json_set(data, '$.windows[2]', json(?))", (json.dumps(window),)
    )
    body = client.get("/status").text
    assert "Claude Example · read <time" in body and "10 min ago</time>" in body
    assert "<b>12.5%</b><span>Weekly (7 days)</span>" in body
    assert "<span>Session (5 h)</span>" in body
    assert '<rect class="fill" width="12.5" height="10"/>' in body
    assert 'Resets <time datetime="2026-12-20T11:20:00Z">' in body
    assert "&lt;b&gt;Fable&lt;/b&gt;" in body and "<span>Lasts until reset</span>" in body
    assert "Extra use: 17.5 of 100 USD (Monthly cap)" in body
    panel = client.get("/runs").text.split('data-activity="panel"')[1]
    rows = re.findall(
        r'<b>([^<]+)</b>\n<span class="muted">(.*?)</span>\n<span class="num">([^<]+)<', panel
    )
    assert [(name, used) for name, _, used in rows] == [
        ("Runs a day", "0 of 100"),
        *[("Session", "5%"), ("Weekly", "12.5%"), ("&lt;b&gt;Fable&lt;/b&gt;", "21%")],
    ]
    assert "resets <time" in rows[1][1] and rows[0][1] == rows[3][1] == ""
    add_usage(db, read_at="2026-12-17T11:00:00Z")
    body = client.get("/status").text
    # An old read counts until the reset times.
    assert "1 h ago</time>" in body.split("<main")[0] and "1 h ago</time>" in body.split("<main")[1]
    assert "Limiter off" not in body and "<b>12.5%</b><span>Weekly (7 days)</span>" in body
    window = {"resets_at": "2026-12-17T11:59:59Z", "pace_summary": "Lasts until reset"}
    db.execute(
        "UPDATE usage SET data = json_patch(data, json_object('windows', json_array(json_patch("
        "json_extract(data, '$.windows[1]'), json(?)))))",
        (json.dumps(window),),
    )
    body = client.get("/status").text
    assert "<b>0%</b><span>Weekly (7 days)</span>" in body and "Resets <" not in body
    assert "Lasts until reset" not in body
    log_in(client, github, "mallory")
    assert "Weekly" not in client.get("/").text


def add_daemon(db, at, step="sleep", due=None, failed="{}"):
    db.execute(
        "INSERT OR REPLACE INTO daemon (id, started_at, at, step, due, failed, docs_at)"
        " VALUES (1, '2026-12-17T08:00:00Z', ?, ?, ?, ?, '2026-12-17T08:00:00Z')",
        (at, step, due, failed),
    )


def test_healthz(client, db, cfg):
    def answer():
        r = client.get("/healthz")
        return r.status_code, r.text

    bad = (503, "not healthy")
    assert answer() == bad
    # The time is 12:00.
    late, on_time = "2026-12-17T11:57:59Z", "2026-12-17T12:05:00Z"
    hour, longer = "2026-12-17T11:00:00Z", "2026-12-17T10:59:59Z"
    for due, failed, expected in [
        (on_time, {}, (200, "ok")),
        (late, {}, bad),
        (None, {}, bad),
        (on_time, {"PRs": hour, "runs": hour}, (200, "ok")),
        (on_time, {"PRs": longer}, bad),
        (on_time, {"runs": longer}, bad),
        (on_time, {"docs": longer, "dispatches": longer}, (200, "ok")),
    ]:
        add_daemon(db, "2026-12-17T11:55:00Z", due=due, failed=json.dumps(failed))
        assert answer() == expected, (due, failed)
    mark = store.path(cfg).with_name("backup")
    for at, expected in [("2026-12-17T09:00:00Z", (200, "ok")), ("2026-12-17T08:59:59Z", bad)]:
        mark.touch()
        os.utime(mark, (store.parse(at).timestamp(),) * 2)
        assert answer() == expected, at


def test_the_mark_of_the_backup_is_beside_the_file_that_the_database_links_to(tmp_path):
    cfg = SimpleNamespace(var=tmp_path)
    (tmp_path / "db").mkdir()
    (tmp_path / "triage.sqlite").symlink_to("db/triage.sqlite")
    (tmp_path / "db" / "backup").touch()
    now = datetime.now(UTC)
    assert not views.backup_late(cfg, now)
    assert views.backup_late(cfg, now + timedelta(hours=4))


def test_the_end_of_the_claude_login(client, github, db):
    add_daemon(db, "2026-12-17T11:55:00Z", due="2026-12-17T12:05:00Z")

    def shown(ends, path="/"):
        db.execute("UPDATE daemon SET login_ends = ?", (ends,))
        return re.sub("<[^>]*>", "", client.get(path).text)

    # The time is 12:00.
    soon, later = "2026-12-24T12:00:00Z", "2026-12-24T12:00:01Z"
    assert "Claude login" not in shown(soon)
    log_in(client, github)
    assert "Claude login ends in 7 days" in shown(soon)
    assert "Claude login" not in shown(later) and "Claude login" not in shown(None)
    assert "Claude login ended" in shown("2026-12-17T12:00:00Z")
    assert "Login ends in 7 days" in shown(later, "/status")
    assert "Claude Login ends in 7 days" in shown(soon, "/status")


def test_daemon_status(client, github, db):
    log_in(client, github)
    warning = '<span class="state held">Daemon {}</span>'
    assert warning.format("not started") in client.get("/").text
    # The time is 12:00. A check-in is overdue 2 minutes after it was due.
    for row, status in [
        (("2026-12-17T11:55:00Z", "sleep", "2026-12-17T12:05:00Z"), "Sleeping"),
        (("2026-12-17T11:50:00Z", "runs", "2026-12-17T12:50:00Z"), "Working"),
        (("2026-12-17T11:48:00Z", "sleep", "2026-12-17T11:58:00Z"), "Sleeping"),
        (("2026-12-17T11:47:59Z", "sleep", "2026-12-17T11:57:59Z"), "Overdue"),
        (("2026-12-17T11:00:00Z", "stopped", None), "Stopped"),
    ]:
        add_daemon(db, *row)
        assert views.daemon_status(db, store.now())["status"] == status, row
        shown = warning.format(status.lower()) in client.get("/").text
        assert shown == (status in ("Overdue", "Stopped")), row
    post(client, "/logout")
    assert "aemon" not in client.get("/").text


def test_activity(client, github, db):
    log_in(client, github)

    def daemon(step="sleep", failed="{}"):
        add_daemon(db, "2026-12-17T11:55:00Z", step, "2026-12-17T12:05:00Z", failed)

    def chip(page):
        """Whether a loop works, the warning, and the state."""
        found = page.split('data-activity="chip"')[1].split("</button>")[0].split("<div")[0]
        text = re.findall(r'<span class="(held|state)">(.*)', found.replace("</span>", "\n"))
        text = {name: re.sub("<[^>]*>", "", value) for name, value in text}
        return found.startswith(" data-busy"), text.get("held"), text["state"]

    def get(path):
        activity.publish(db, None)
        return client.get(path).text

    daemon()
    with activity.loop("Poll"):
        page = get("/activity")
        assert chip(page) == (False, None, "Idle") and "in 5 min</time>" in page
        # The panel has the detail, and the same rows whatever the loops do.
        rows = re.findall(r"<li>\n<b>(\w+)</b>", page)
        activity.step("Read <b>", 4)
        activity.advance(1)
        page = get("/activity")
        assert chip(page) == (True, None, "Working") and 'width="25.0"' in page
        assert "Read &lt;b&gt;</span>" in page and "1 of 4 ·" in page
        assert re.findall(r"<li>\n<b>(\w+)</b>", page) == rows == ["Poll", "Refresh", "Push"]
        daemon("PRs")
        assert chip(get("/activity"))[2] == "Reading PRs"
        # More work than expected is not over the end of the bar.
        activity.advance(4)
        page = get("/activity")
        assert "4 of 4" in page and 'width="100"' in page
        activity.step("Model", unit="tool call")
        activity.advance(2)
        assert "2 tool calls ·" in get("/activity")
        # The page itself has the state too, before its script runs.
        assert chip(get("/audit"))[0]
        activity.step("")
        with activity.loop("Refresh"):
            activity.step("Read")
            assert chip(get("/activity"))[2] == "Reading PRs"
        with activity.loop("Run", (REPO, 7)):
            activity.step("Read the PR")
            page = get("/activity")
            assert chip(page) == (True, None, "Reviewing 1") and f'href="/pr/{REPO}/7"' in page
    # The header shows one warning, the worst one.
    daemon(failed='{"PRs": ""}')
    assigner.set_settings(db, {"max_runs_per_day": 0}, "alice")
    assert chip(get("/activity")) == (False, "Read the PRs failed", "Idle")
    daemon(failed='{"PRs": "", "docs": ""}')
    page = get("/activity")
    assert chip(page) == (False, "2 jobs failed", "Idle")
    assert '<span class="badge bad">Read the PRs' in page and "Runs held</span></h2>" in page
    daemon()
    assert chip(get("/activity")) == (False, "Runs held", "Idle")


def test_github_limits(client, github, db):
    log_in(client, github)
    assert "GitHub</a>" not in client.get("/").text
    # The time is 12:00.
    rows = [("core", 5000, 4990, "2026-12-17T12:30:00Z"), ("graphql", 5000, 1, "%s")]
    later, past = "2026-12-17T12:00:01Z", "2026-12-17T12:00:00Z"
    for resets_at, percent, count in ((later, "100", 4999), (past, "0", 0)):
        for r in rows:
            row = (*r[:3], resets_at if r[3] == "%s" else r[3])
            db.execute("INSERT OR REPLACE INTO github_limit VALUES (?, ?, ?, ?)", row)
        page = client.get("/status").text
        assert f"<b>{percent}%</b><span>GraphQL API, {count} of 5000</span>" in page
        assert "<b>0.2%</b><span>REST API, 10 of 5000</span>" in page
        # After the reset, the old value is not true.
        assert (f'Resets <time datetime="{later}">' in page) == (resets_at == later)
        panel = page.split('data-activity="panel"')[1].split("<main")[0]
        assert re.findall(r"<b>(.* API)</b>\n.*\n.*>(.*%)<", panel) == [
            ("GraphQL API", f"{percent}%"),
            ("REST API", "0.2%"),
        ]
    log_in(client, github, "mallory")
    assert "GraphQL" not in client.get("/").text


def test_log(client, github, db):
    log_in(client, github)
    logger = logging.getLogger("triage.test")
    handler = activity.Handler()
    logging.getLogger().addHandler(handler)
    try:
        with activity.loop("Poll"):
            logger.warning("%s<b>", MARK)
            logging.getLogger("uvicorn.access").warning(
                "%s %s %s %s %d", "ip", "GET", "/x", "1.1", 200
            )
        logger.warning("second")
    finally:
        logging.getLogger().removeHandler(handler)
    activity.publish(db, None)
    page = client.get("/log").text
    assert "<title>Daemon log ·" in page and '<h2><a href="/log">Daemon log</a></h2>' in page
    page = page.split("<main")[1]
    assert (
        f'<span class="loop">Poll</span> <span class="text"><b>WARNING</b> {MARK}&lt;b&gt;' in page
    )
    assert "GET /x" not in page and page.index("second") < page.index(MARK)
    newest, first = re.findall(r'data-id="(\d+)"', page)[:2]
    for after, seen in ((first, ["second"]), (newest, []), ("x", ["second", MARK])):
        body = client.get(f"/activity?after={after}").text
        assert [x for x in ("second", MARK) if x in body] == seen, after
    log_in(client, github, "mallory")
    for path in ("/log", "/activity"):
        assert client.get(path).status_code == 404
    assert MARK not in client.get("/").text


def test_daemon_jobs(client, github, db, cfg):
    log_in(client, github)
    # The row of a repository that is not in the config does not count.
    for repo, at in (
        (cfg.repos[0].slug, "11:54:00"),
        ("o/x", "01:00:00"),
    ):
        db.execute("INSERT INTO refresh (repo, at) VALUES (?, ?)", (repo, f"2026-12-17T{at}Z"))
    add_pr(db, 1)

    def jobs():
        now = store.now()
        status, system = views.daemon_status(db, now), views.system(db, cfg, now)
        found = views.daemon_jobs(db, cfg, status, system, views.boards(db, cfg, now), now)
        return {j["step"]: (j["last"], j["next"]) for j in found}

    loop = "2026-12-17T12:05:00Z"
    add_daemon(db, "2026-12-17T11:55:00Z", due=loop, failed='{"runs": ""}')
    # The scheduled dispatches of today are due, and the docs are due a week after the last time.
    assert jobs() == {
        "PRs": ("2026-12-17T11:54:00Z", loop),
        "runs": (None, loop),
        "dispatches": (None, loop),
        "docs": ("2026-12-17T08:00:00Z", "2026-12-24T08:00:00Z"),
    }
    page = client.get("/status").text
    assert 'Daemon <span class="badge ok">Sleeping</span>' in page
    assert 'Model runs <span class="badge bad">failed</span>' in page
    add_daemon(db, "2026-12-17T11:55:00Z", due=loop, failed='{"docs": ""}')
    assert jobs()["docs"][1] == "2026-12-18T08:00:00Z"
    assert ">in 5 min</time>" in page and "1 due" in page
    # The next loop has no time while the daemon works.
    add_daemon(db, "2026-12-17T11:55:00Z", "runs", "2026-12-17T12:55:00Z")
    assert jobs()["PRs"][1] is None and jobs()["runs"][1] is None
    assert '<span class="badge info">now</span>' in client.get("/status").text
    # A limit holds the runs until its reset.
    add_daemon(db, "2026-12-17T11:55:00Z", due=loop)
    window = {"key": "primary", "label": "Session", "used_percent": 99, "window_minutes": 300}
    window |= {"resets_at": "2026-12-17T15:00:00Z", "pace_stage": None, "pace_summary": None}
    add_usage(db, windows=[window])
    assert jobs()["runs"][1] == "2026-12-17T15:00:00Z"
    # The dispatches do not wait for runs that a limit holds.
    assert jobs()["dispatches"][1] == loop
    add_run(db, 1)
    assert jobs()["runs"][1] is None and jobs()["dispatches"][1] == loop
    # A daemon that does not run has no next times.
    for row in (
        ("2026-12-17T09:00:00Z", "stopped"),
        ("2026-12-17T09:00:00Z", "runs", "2026-12-17T10:00:00Z"),
    ):
        add_daemon(db, *row)
        assert [at for _, at in jobs().values()] == [None] * 4


def test_due_runs(client, github, db, cfg):
    def counts():
        system = views.system(db, cfg, store.now())
        return system["waiting"]["first"], system["due"]

    add_pr(db, 1)
    add_pr(db, 2)
    add_run(db, 2)
    assert counts() == (1, 1)
    # A request counts once, and not while its run goes.
    for n in (1, 2):
        db.execute("INSERT INTO request VALUES (?, ?, 'alice', '2026-12-17T11:00:00Z')", (REPO, n))
    assert counts() == (1, 2)
    db.execute("UPDATE run SET status = 'running' WHERE number = 2")
    assert counts() == (1, 1)


def test_usage_limits_show_why_runs_are_held(client, github, db):
    log_in(client, github)
    add_daemon(db, "2026-12-17T11:55:00Z", due="2026-12-17T12:05:00Z")
    assert "Limiter off: no usage reading." in client.get("/status").text
    add_usage(db)
    body = client.get("/status").text
    assert "Runs held" not in body and "Limiter off" not in body
    assigner.set_settings(db, {"max_session_percent": 5}, "alice")
    window = {"key": None, "label": "Fable only", "used_percent": 100, "resets_at": None}
    db.execute(
        "UPDATE usage SET data = json_set(data, '$.windows[2]', json(?))", (json.dumps(window),)
    )
    body = client.get("/status").text
    held = (
        '<p><span class="badge bad">Runs held</span> Session is at 5%, at or over its limit of 5%;'
    )
    assert held + ' it resets <time datetime="2026-12-20T11:20:00Z">' in body
    assert "Fable only is at" not in body
    assert '<span class="held">Runs held</span>' in body.split("</button>")[0]
    # A window with no label has a fixed name.
    db.execute("UPDATE usage SET data = json_set(data, '$.windows[1].label', json('null'))")
    assert "<b>Unnamed window</b>" in client.get("/status").text
    # A past reset time does not hold the runs.
    db.execute(
        "UPDATE usage SET data = json_set(data, '$.windows[0].resets_at', ?)",
        (store.ts(datetime(2026, 12, 17, 11, tzinfo=UTC)),),
    )
    assert "Runs held" not in client.get("/status").text


def test_the_runs_a_day_show_why_runs_are_held(client, github, db, cfg):
    log_in(client, github)
    add_daemon(db, "2026-12-17T11:55:00Z", due="2026-12-17T12:05:00Z")
    add_pr(db, 1)
    add_pr(db, 2)
    for hour in (9, 10, 11):
        run = add_run(db, 1)
        at = f"2026-12-17T{hour:02}:00:00Z"
        db.execute("UPDATE run SET started_at = ? WHERE id = ?", (at, run))
    assigner.set_settings(db, {"max_runs_per_day": 3}, "alice")
    body = client.get("/status").text
    held = (
        "3 runs started in the last 24 hours, at or over the limit of 3; the next can start <time"
    )
    assert (
        f'<span class="badge bad">Runs held</span> {held} datetime="2026-12-18T09:00:00Z">' in body
    )
    assert "<b>3 of 3</b><span>Runs a day</span>" in body
    assert '<span class="held">Runs held</span>' in body.split("</button>")[0]
    now = store.now()
    add_daemon(db, "2026-12-17T11:55:00Z", due="2026-12-17T12:05:00Z")
    status, system = views.daemon_status(db, now), views.system(db, cfg, now)
    [job] = [j for j in views.daemon_jobs(db, cfg, status, system, [], now) if j["step"] == "runs"]
    assert (job["held"], job["next"]) == (True, "2026-12-18T09:00:00Z")
    # With both limits, the runs wait for the last end.
    window = {"key": "primary", "label": "Session", "used_percent": 99, "window_minutes": 300}
    window |= {"resets_at": "2026-12-17T15:00:00Z", "pace_stage": None, "pace_summary": None}
    add_usage(db, windows=[window])
    [job] = [j for j in views.daemon_jobs(db, cfg, status, system, [], now) if j["step"] == "runs"]
    assert job["next"] == "2026-12-18T09:00:00Z"
    assigner.set_settings(db, {"max_runs_per_day": 0}, "alice")
    body = client.get("/status").text
    assert "over the limit of 0." in body and "<b>3 of 0</b>" in body
    assigner.set_settings(db, {"max_runs_per_day": 4, "max_session_percent": 100}, "alice")
    assert "Runs held" not in client.get("/status").text


def test_the_confirmation_names_another_reviewer(client, github, db):
    for n, login in ((1, "alice"), (2, "Bob")):
        add_pr(db, n)
        add_assignment(db, n, login)
    log_in(client, github)

    def confirms(path) -> list[str]:
        found = r'/assignment/[^>]* data-(?:confirm|ask)="([^"]+)"'
        return re.findall(found, client.get(path).text)

    ask = f"Return {NAME}#2 from the queue of Bob"
    others = [f"{ask}?", f"{ask}, and block Bob from it?"]
    assert confirms("/queue") == confirms(f"/pr/{REPO}/1") == ["Confirm", "Confirm"]
    assert confirms("/queue/Bob") == confirms(f"/pr/{REPO}/2") == others


def test_return_and_clear_the_block(client, github, db):
    add_pr(db, 1)
    add_run(db, 1)
    a = add_assignment(db, 1, "alice")
    log_in(client, github, "Bob")
    token = csrf(client)
    page = client.get(f"/pr/{REPO}/1").text
    titles = ("back in the pool", "back in the pool, but not for alice", "to another reviewer")
    assert all(f'{text}">' in page for text in titles)
    assert page.count("/assignment/") == 3  # Return, Return and block, and Reassign.
    assert post(client, f"/assignment/{a}/block", {}, token).json() == {"ok": True}
    page = client.get(f"/pr/{REPO}/1").text
    assert f'{user("alice")}</b> <span class="badge">Blocked</span>' in page
    assert 'data-label="Reason">returned and blocked</td>' in page
    assert f'data-act="/pr/{REPO}/1/unblock/alice"' in page
    assert post(client, f"/pr/{REPO}/1/unblock/alice", {}, token).json() == {"ok": True}
    assert "/unblock/" not in client.get(f"/pr/{REPO}/1").text
    b = add_assignment(db, 1, "alice")
    assert post(client, f"/assignment/{b}/return", {}, token).json() == {"ok": True}
    assert "/unblock/" not in client.get(f"/pr/{REPO}/1").text
    r = post(client, f"/pr/{REPO}/1/unblock/alice", {}, token)
    assert r.status_code == 422 and "alice is not blocked" in r.text
