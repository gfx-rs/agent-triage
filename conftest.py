"""Shared helpers: a git repository, a config, a database, and GitHub and model fakes."""

import json
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from triage import assigner, claude, store
from triage.config import SETTINGS, Config, PathLabel, Repo, Reviewer, Tag, Web
from triage.config import WRITE_SETTINGS as WRITES

SLUG = "o/r"


@pytest.fixture(autouse=True)
def not_stopped(monkeypatch):
    """A new `claude.STOP` for each test: nothing clears it."""
    monkeypatch.setattr(claude, "STOP", threading.Event())


@pytest.fixture(autouse=True)
def no_claude_login(monkeypatch):
    """No test asks the CLI of this machine for its login."""
    monkeypatch.setattr(claude, "login_ends", lambda: None)


def git(cwd: Path, *args: str) -> str:
    # The global config of the user can require signed commits. The test repository does not.
    cmd = ["git", "-C", str(cwd), "-c", "commit.gpgsign=false", *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()


def commit(cwd: Path, message: str) -> str:
    """Commit all changes of the work tree and return the commit id."""
    git(cwd, "add", "-A")
    git(cwd, "commit", "-q", "--allow-empty", "-m", message)
    return git(cwd, "rev-parse", "HEAD")


def init(path: Path) -> Path:
    """Make an empty git repository with a work tree at `path`."""
    path.mkdir()
    git(path, "init", "-q", "-b", "trunk")
    git(path, "config", "user.email", "t@example.com")
    git(path, "config", "user.name", "t")
    return path


@pytest.fixture
def work(tmp_path) -> Path:
    """An empty git repository with a work tree."""
    return init(tmp_path / "work")


def make_repo(**over) -> Repo:
    fields = {
        "slug": SLUG,
        "bots": ["renovate"],
        "test_paths": ["tests/**"],
        "generated_paths": ["**/Cargo.lock"],
        "tags": [
            Tag("bug", "Fixes a bug."),
            Tag("docs", "Docs only."),
            Tag("type: bug", "A fix.", field="type.bug"),
            Tag("type: enhancement", "Not a fix.", field="type.enhancement"),
            Tag("impact: webgpu", "WebGPU.", field="webgpu.true"),
            Tag("impact: native", "Native.", field="webgpu.false"),
        ],
        "path_labels": [
            PathLabel("area: core", ["core/**"]),
            PathLabel("area: ci", [".github/**"]),
        ],
    }
    return Repo(**fields | over)


@pytest.fixture
def cfg(tmp_path) -> Config:
    (tmp_path / "config" / "guidance").mkdir(parents=True)
    (tmp_path / "config" / "prompt.md").write_text("Triage the PR.\n")
    (tmp_path / "config" / "prompt-webgpu.md").write_text("Rule of webgpu.\n")
    (tmp_path / "config" / "guidance" / "o-r.md").write_text("Look for unsafe code.\n")
    repo = make_repo(guidance="o-r.md")
    return Config(
        root=tmp_path,
        repos=[repo],
        readable=[SLUG, "o/s"],
        defaults=dict.fromkeys(SETTINGS, 1.0)
        | {"max_session_percent": 80, "max_weekly_percent": 90, "max_concurrent_runs": 2}
        | {"max_runs_per_day": 100, "retriage_hours": 24}
        | {"prompt_runs_per_day": 50, "prompt_paused": 0}
        | dict.fromkeys((*WRITES, "write_reviews", "auto_reviews"), 0),
        web=Web("https://triage.test", "client"),
        reviewers=[Reviewer("eve", 1), Reviewer("Dan", 2, write=False)],
    )


@pytest.fixture
def db(cfg):
    """The database of `cfg` with the overseer tables."""
    db = store.connect(store.path(cfg))
    store.init(db)
    yield db
    db.close()


NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
HEAD = "h" * 40


def add_pr(db, number=1, **over) -> None:
    """Insert a `pr` row: open, ready, at `HEAD`."""
    row = {
        "repo": SLUG,
        "number": number,
        "node_id": f"PR_{number}",
        "title": "t",
        "url": "u",
        "author": "alice",
        "author_class": "contributor",
        "author_merged": 0,
        "size": 10,
        "state": "open",
        "draft": 0,
        "ready_at": "2026-12-16T02:00:00Z",
        "head_sha": HEAD,
        "base_ref": "trunk",
        "labels": "[]",
        "assignees": "[]",
        "reviews": "[]",
        "requests": "[]",
        "files": "[]",
        "updated_at": "u",
        "seen_at": "s",
    } | over
    store.insert(db, "pr", row)


def add_run(db, number=1, status="ok", head=HEAD, started=NOW, **over) -> int:
    """Insert a `run` row and return its id."""
    row = {
        "repo": SLUG,
        "number": number,
        "head_sha": head,
        "trigger": "first",
        "status": status,
        "started_at": store.ts(started),
        "model": "m",
        "effort": "e",
        "prompt_version": 1,
        "system_prompt": "p",
        "labels": json.dumps({"by_model": [], "withheld": False, "new": [], "applied": False}),
    } | over
    return store.insert(db, "run", row)


def add_usage(
    db, session=10, weekly=10, read_at=NOW, resets_at="2026-12-17T14:00:00Z", more=({}, {})
) -> None:
    """Insert the `usage` row: a session, a weekly and a `Fable only` window at 100%. `more` has
    other values of the first two."""
    window = {"resets_at": resets_at, "window_minutes": 300, "pace_stage": None}
    windows = [
        window | {"key": "primary", "label": "Session", "used_percent": session} | more[0],
        window | {"key": "secondary", "label": "Weekly", "used_percent": weekly} | more[1],
        window | {"key": None, "label": "Fable only", "used_percent": 100},
    ]
    data = {"plan": None, "updated_at": None, "windows": windows, "cost": None}
    db.execute(
        "INSERT OR REPLACE INTO usage (id, read_at, data) VALUES (1, ?, ?)",
        (store.ts(read_at), json.dumps(data)),
    )


def set_writes(db, cfg, *on: str) -> None:
    """Set the settings of `on` to 1 and the others of `WRITES` to 0."""
    assigner.init(db, cfg)
    assigner.set_settings(db, {key: int(key in on) for key in WRITES}, "test")


# The tables that `config/triage.toml` needs.
TABLES = """
[web]
base_url = "https://triage.test"
github_client_id = "client"

[defaults]
""" + "".join(f"{k} = 1\n" for k in SETTINGS)

# The field tags of a repository.
FIELD_TAGS = "".join(
    f'[[repo.tag]]\nlabel = "{f}"\nfield = "{f}"\ndescription = "D"\n'
    for f in ("type.bug", "type.enhancement", "webgpu.true", "webgpu.false")
)


def write_config(tmp_path: Path, text: str) -> Path:
    """Write `text` and then `TABLES` as `config/triage.toml`. Return its path."""
    path = tmp_path / "config" / "triage.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + TABLES)
    return path


def connection(nodes=()) -> dict:
    return {"totalCount": len(nodes), "nodes": list(nodes)}


def pr_node(**over) -> dict:
    """A PR in the shape of `github.PR`."""
    return {
        "id": "PR_1",
        "number": 1,
        "title": "Fix a typo",
        "url": "https://github.com/o/r/pull/1",
        "state": "OPEN",
        "isDraft": False,
        "createdAt": "2026-12-16T01:00:00Z",
        "author": {"login": "alice", "__typename": "User"},
        "baseRefName": "trunk",
        "headRefOid": "h" * 40,
        "body": "Fix.<!-- template help -->",
        "labels": {"nodes": [{"name": "docs"}]},
        "closingIssuesReferences": {
            "nodes": [{"number": 7, "repository": {"nameWithOwner": SLUG}}]
        },
        "timelineItems": {"nodes": [{"createdAt": "2026-12-16T02:00:00Z"}]},
        "reviews": connection(),
        "comments": connection(),
        "reviewThreads": connection(),
        "commits": connection(),
    } | over


def output_value(**over) -> dict:
    """A valid output of the model."""
    return {
        "findings": [],
        "injection": {"verdict": False, "quote": ""},
        "security": {
            "verdict": False,
            "reach": None,
            "confidence": "high",
            "reason": "No unsafe code.",
        },
        "related": [],
        "authorship": {"value": "hand_written", "confidence": "high", "reason": "LLM Use: None."},
        "type": {"value": "bug", "confidence": "high", "reason": "Fixes a typo in an error."},
        "webgpu": {"verdict": False, "confidence": "medium", "reason": "Native only."},
        "trivial": {"verdict": True, "confidence": "high", "reason": "One line."},
        "serious_fix": {"verdict": False, "confidence": "high", "reason": "No listed problem."},
        "tags": [{"label": "bug", "confidence": "high", "reason": "Fixes a typo in an error."}],
        "drop": [],
        "summary": "Fixes a typo.",
    } | over


class FakeClient:
    """A GitHub client that answers each query with the next of `answers` and keeps the calls."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def run(self, query, **variables):
        self.calls.append((query, variables))
        answer = self.answers.pop(0)
        return answer(query, **variables) if callable(answer) else answer
