"""The pool of PRs that a dispatch can give, and the "needs a human look" list."""

import json
import sqlite3
from datetime import datetime, timedelta

from .. import store
from .priority import priority
from .tables import find_pr_row, open_assignments, settings

# How long an open review request of a person keeps a PR out of the pool.
REQUEST_AGE = timedelta(days=21)
# The age at which new commits count as a request for a new review.
COMMITS_AGE = timedelta(days=3)


def rank(db: sqlite3.Connection, pr) -> int:
    """The rank of a PR among the open non-draft PRs of its author in its repository, from 1.

    The order is by `ready_at`, oldest first, then by number.
    """
    (before,) = db.execute(
        "SELECT count(*) FROM pr WHERE repo = ? AND lower(author) = lower(?) AND state = 'open'"
        " AND draft = 0 AND (ready_at < ? OR (ready_at = ? AND number < ?))",
        (pr["repo"], pr["author"], pr["ready_at"], pr["ready_at"], pr["number"]),
    ).fetchone()
    return before + 1


def human_requests(pr) -> list[dict]:
    """The review requests of the PR that a person made, oldest first. An entry with no `human` flag
    is of a person."""
    return [q for q in json.loads(pr["requests"]) if q.get("human", True)]


def decisions(pr, cfg) -> list[tuple]:
    """Each reviewer of the config, less the author, that has a review of the PR other than a
    `COMMENTED` one, with the newest such review."""
    newest = {x["by"].lower(): x for x in json.loads(pr["reviews"]) if x["state"] != "COMMENTED"}
    newest.pop(pr["author"].lower(), None)
    return [(r, newest[r.login.lower()]) for r in cfg.reviewers if r.login.lower() in newest]


def approvals(pr, cfg) -> dict[str, str]:
    """The time of the approval of each reviewer with no write access, by login in lower case, less
    the ones before a review of a reviewer with write access."""
    writers = {r.login.lower() for r in cfg.reviewers if r.write} - {pr["author"].lower()}
    times = [x["at"] for x in json.loads(pr["reviews"]) if x["by"].lower() in writers]
    return {
        r.login.lower(): x["at"]
        for r, x in decisions(pr, cfg)
        if not r.write and x["state"] == "APPROVED" and x["at"] > max(times, default="")
    }


def waits_on_author(pr, cfg, now: datetime) -> str | None:
    """Why the PR waits on its author, or None.

    It waits if one of the `decisions` requests changes, no later request of a person asks that
    reviewer again, and the PR has no newer head of the age `COMMITS_AGE`.
    """
    at = pr["committed_at"]
    old = at is not None and now - store.parse(at) >= COMMITS_AGE
    asked = {q["reviewer"].lower(): q["at"] for q in human_requests(pr)}
    for r, x in decisions(pr, cfg):
        if x["state"] != "CHANGES_REQUESTED" or asked.get(r.login.lower(), "") > x["at"]:
            continue
        if not old or x.get("head") in (None, pr["head_sha"]):
            return f"waits on its author: changes requested by {x['by']} at {x['at']}"
    return None


def check(db: sqlite3.Connection, cfg, pr, s: dict, now: datetime) -> tuple:
    """`(reason, None)` for the first pool rule that the PR fails, else `(None, entry)`."""
    if pr["state"] != "open":
        return f"PR is {pr['state']}", None
    if pr["draft"]:
        return "PR is a draft", None
    run = store.classification(db, pr["repo"], pr["number"])
    if run is None:
        return "no ok run", None
    approved = approvals(pr, cfg)
    held = [
        a
        for a in open_assignments(db, pr["repo"], pr["number"])
        if a["state"] != "reviewed" or a["reviewer"].lower() not in approved
    ]
    if held:
        return f"{held[0]['state']} assignment of {held[0]['reviewer']}", None
    assignees = [x["login"] for x in json.loads(pr["assignees"]) if x["human"]]
    assignees = [x for x in assignees if x.lower() != pr["author"].lower()]
    if assignees:
        return f"GitHub assignee {', '.join(assignees)}", None
    for r, x in decisions(pr, cfg):
        if r.write and x["state"] == "APPROVED":
            return f"approved by {r.login} at {x['at']}", None
    reason = waits_on_author(pr, cfg, now)
    if reason:
        return reason, None
    for q in human_requests(pr):
        new = now - store.parse(q["at"]) < REQUEST_AGE
        if q.get("open") and new and cfg.is_reviewer(q["reviewer"]):
            return f"review requested from {q['reviewer']} at {q['at']}", None
    entry = priority(pr, run, s, now, rank(db, pr), cfg)
    if s[f"share_{entry['category']}"] <= 0:
        return "the share of its category is 0", None
    if approved:
        entry["approved_at"] = min(approved.values())
    return None, entry


def is_blocked(db: sqlite3.Connection, pr, login: str) -> bool:
    """Whether an assignment of `login` on the PR ended as `given_back`."""
    row = db.execute(
        "SELECT 1 FROM assignment WHERE repo = ? AND number = ? AND reviewer = ?"
        " AND end_reason = 'given_back'",
        (pr["repo"], pr["number"], login),
    ).fetchone()
    return row is not None


def scan(db: sqlite3.Connection, cfg, now: datetime, reviewer: str | None = None) -> tuple:
    """`(entries, excluded)` for the open non-draft PRs, each sorted by `(repo, number)`.

    `entries` is the pool, less the PRs that `reviewer` wrote, is blocked from or, with no write
    access, that have `approvals`. The entry of a PR with `approvals` has `approved_at`, the time of
    the oldest one. `excluded` holds `{"repo", "number", "reason"}` for each other PR.
    """
    s = settings(db)
    write = reviewer is None or cfg.reviewer(reviewer).write
    entries, excluded = [], []
    for pr in (p for p in store.open_prs(db, cfg) if not p["draft"]):
        reason, entry = check(db, cfg, pr, s, now)
        if reason is None and reviewer is not None and pr["author"].lower() == reviewer.lower():
            reason = "own PR"
        if reason is None and reviewer is not None and is_blocked(db, pr, reviewer):
            reason = "blocked"
        if reason is None and not write and "approved_at" in entry:
            reason = "approved with no write access"
        if reason is None:
            entries.append(entry)
        else:
            excluded.append({"repo": pr["repo"], "number": pr["number"], "reason": reason})
    return entries, excluded


def pool(db: sqlite3.Connection, cfg, now: datetime) -> list[dict]:
    """The pool entries, sorted by `(repo, number)`."""
    return scan(db, cfg, now)[0]


def pool_reason(db: sqlite3.Connection, cfg, repo: str, number: int, now: datetime) -> str | None:
    """The first pool rule that the PR fails, as a short text, or None if it is in the pool."""
    pr = find_pr_row(db, repo, number)
    if pr is None:
        return "no PR facts"
    return check(db, cfg, pr, settings(db), now)[0]


def needs_look(db: sqlite3.Connection, cfg, now: datetime) -> list[dict]:
    """Open PRs with an injection verdict on the current head, or that failed too often.

    Each item has `repo`, `number`, `title`, `url`, `kind` (`injection` or `failures`), `run_id`
    and `text`: the quote, or the error of the last failed run. A failed run counts if
    `triage.store.is_failure` counts it at `now`.
    """
    out = []
    for pr in store.open_prs(db, cfg):
        item = {"repo": pr["repo"], "number": pr["number"], "title": pr["title"], "url": pr["url"]}
        run = store.classification(db, pr["repo"], pr["number"])
        if run is not None and run["head_sha"] == pr["head_sha"]:
            injection = json.loads(run["output"])["injection"]
            if injection["verdict"]:
                text = injection["quote"]
                out.append(item | {"kind": "injection", "run_id": run["id"], "text": text})
                continue
        runs = store.runs(db, pr["repo"], pr["number"])
        on_head = [r for r in runs if r["head_sha"] == pr["head_sha"]]
        failed = [r for r in on_head if store.is_failure(r, cfg, now)]
        if len(failed) >= cfg.max_failures and not any(r["status"] == "ok" for r in on_head):
            last = failed[-1]
            out.append(item | {"kind": "failures", "run_id": last["id"], "text": last["error"]})
    return out
