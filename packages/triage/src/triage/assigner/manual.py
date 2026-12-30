"""The changes that a maintainer makes: return, block, keep, leave, move, assign, unblock and
clear, and the run requests.

Each function runs in one `BEGIN IMMEDIATE` transaction and writes an `audit` row with the login of
the maintainer for each change. It raises `ValueError` with a message for the user if it refuses,
and then changes nothing.
"""

import sqlite3
from datetime import datetime

from .. import store
from .pool import approvals
from .sync import alone, clear_block, end, shared_with, still_counts
from .tables import (
    assignment,
    audit,
    find_pr_row,
    insert_assignment,
    open_assignments,
    settings,
)


def return_pr(db: sqlite3.Connection, cfg, assignment_id: int, actor: str, now: datetime) -> None:
    """End an assignment as `returned`, with no block for the reviewer."""
    at = store.ts(now)
    with store.write(db):
        end(db, cfg, _open(db, assignment_id), "returned", f"returned by {actor}", at, actor)


def block(db: sqlite3.Connection, cfg, assignment_id: int, actor: str, now: datetime) -> None:
    """End an assignment as `given_back`, which blocks the reviewer from the PR until `unblock`."""
    at = store.ts(now)
    with store.write(db):
        a = _open(db, assignment_id)
        end(db, cfg, a, "given_back", f"returned and blocked by {actor}", at, actor)


def keep(db: sqlite3.Connection, assignment_id: int, actor: str, now: datetime) -> None:
    """Keep an assignment that has an `other_reviewer`: it uses a slot again, and its time starts
    again. The other reviewer keeps the PR too.
    """
    at = store.ts(now)
    with store.write(db):
        a = _open(db, assignment_id)
        if not a["other_reviewer"]:
            raise ValueError(f"assignment {assignment_id} has no review of someone else")
        reason = f"kept by {actor} after the review of {a['other_reviewer']}"
        pr = find_pr_row(db, a["repo"], a["number"])
        alone(db, a, pr, reason, at, actor)


def leave(db: sqlite3.Connection, cfg, assignment_id: int, actor: str, now: datetime) -> None:
    """End an assignment of a PR that another reviewer has too, with no block for the reviewer."""
    at = store.ts(now)
    with store.write(db):
        a = _open(db, assignment_id)
        other = shared_with(db, cfg, a)
        if not other:
            raise ValueError(f"nobody else has the PR of assignment {assignment_id}")
        end(db, cfg, a, "returned", f"left to {other} by {actor}", at, actor)


def unblock(db: sqlite3.Connection, repo: str, number: int, login: str, actor: str, now) -> None:
    """End the block of the reviewer `login` from a PR: its `given_back` assignments of the PR
    become `returned`.
    """
    at = store.ts(now)
    with store.write(db):
        pr = {"repo": repo, "number": number}
        if not clear_block(db, pr, login, f"block cleared by {actor}", at, actor):
            raise ValueError(f"{login} is not blocked from {repo}#{number}")


def clear(db: sqlite3.Connection, cfg, actor: str, now: datetime) -> int:
    """End each assignment that is not ended and not `human` as `returned`. Returns the count.

    The PRs go back to the pool, with no block for a reviewer. A `human` assignment stays, because
    sync makes it again from the GitHub assignees.
    """
    at = store.ts(now)
    with store.write(db):
        rows = db.execute(
            "SELECT id FROM assignment WHERE state != 'ended' AND source != 'human' ORDER BY id"
        ).fetchall()
        for a in rows:
            end(db, cfg, assignment(db, a["id"]), "returned", f"cleared by {actor}", at, actor)
    return len(rows)


def move(
    db: sqlite3.Connection, cfg, assignment_id: int, login: str, actor: str, now: datetime
) -> int:
    """End an assignment, and give one of the same source to the reviewer `login`, also over its
    limit. Returns the id of the new one.

    A block of `login` from the PR ends. An assignment of a repository that is not in the config
    does not move.
    """
    at = store.ts(now)
    with store.write(db):
        a = _open(db, assignment_id)
        if a["repo"] not in {r.slug for r in cfg.repos}:
            raise ValueError(f"{a['repo']} is not a repository of the config")
        pr = find_pr_row(db, a["repo"], a["number"])
        to = _target(db, cfg, pr, login)
        clear_block(db, pr, to.login, f"block cleared: given to {to.login} by {actor}", at, actor)
        reason = f"moved by {actor} from {a['reviewer']} to {to.login}"
        end(db, cfg, a, "returned", reason, at, actor)
        cols = {"dispatch_id": a["dispatch_id"], "weight": a["weight"]}
        new_id = _give(db, cfg, pr, to.login, a["source"], reason, actor, now, **cols)
    return new_id


def assign(
    db: sqlite3.Connection, cfg, repo: str, number: int, login: str, actor: str, now: datetime
) -> int:
    """Give an open non-draft PR with no assignment that is not ended to the reviewer `login`.

    The new assignment has `source = 'manual'`. A block of `login` from the PR ends. Returns the id
    of the new assignment.
    """
    at = store.ts(now)
    with store.write(db):
        pr = find_pr_row(db, repo, number)
        if pr is None or repo not in {r.slug for r in cfg.repos}:
            raise ValueError(f"no PR {repo}#{number}")
        if pr["state"] != "open":
            raise ValueError(f"the PR is {pr['state']}")
        if pr["draft"]:
            raise ValueError("the PR is a draft")
        held = open_assignments(db, repo, number)
        if held:
            raise ValueError(f"the PR has a {held[0]['state']} assignment of {held[0]['reviewer']}")
        to = _target(db, cfg, pr, login)
        clear_block(db, pr, to.login, f"block cleared: assigned by {actor}", at, actor)
        new_id = _give(db, cfg, pr, to.login, "manual", f"assigned by {actor}", actor, now)
    return new_id


def request_run(
    db: sqlite3.Connection, cfg, repo: str, number: int, actor: str, now: datetime
) -> None:
    """Ask for a `manual` run of an open PR of the config, whatever its other state.

    The daemon makes the run. A PR with a `running` run or a request is refused.
    """
    at = store.ts(now)
    with store.write(db):
        pr = find_pr_row(db, repo, number)
        if pr is None or repo not in {r.slug for r in cfg.repos}:
            raise ValueError(f"no PR {repo}#{number}")
        if pr["state"] != "open":
            raise ValueError(f"the PR is {pr['state']}")
        running = db.execute(
            "SELECT id FROM run WHERE repo = ? AND number = ? AND status = 'running'",
            (repo, number),
        ).fetchone()
        if running:
            raise ValueError(f"run {running['id']} is running")
        old = db.execute(
            "SELECT actor, at FROM request WHERE repo = ? AND number = ?", (repo, number)
        ).fetchone()
        if old:
            raise ValueError(f"{old['actor']} requested a run at {old['at']}")
        db.execute(
            "INSERT INTO request (repo, number, actor, at) VALUES (?, ?, ?, ?)",
            (repo, number, actor, at),
        )
        audit(db, at, actor, "request", f"{repo}#{number}", None, None, f"run requested by {actor}")


def _give(db, cfg, pr, login: str, source: str, reason: str, actor: str, now, **cols) -> int:
    """Insert an assignment of `pr` for `login` and return its id. It is `reviewed` if an earlier
    review of `login` `still_counts`, and refused if that is an approval with no write access.

    `active_since` is the time of the PR facts, so a review that they do not have yet counts too.
    """
    at = store.ts(now)
    known = [pr["seen_at"], *(x["at"] for x in store.loads(pr["reviews"]))]
    cols["active_since"] = min(at, max(known))
    if still_counts(pr, cfg, login, actor, settings(db), now):
        if login.lower() in approvals(pr, cfg):
            raise ValueError(f"{login} approved the PR already, and has no write access")
        cols["state"] = "reviewed"
        reason += f"; the review of {login} counts"
    new_id = insert_assignment(db, pr, login, source, at, **cols)
    audit(db, at, actor, "assignment", new_id, None, assignment(db, new_id), reason)
    return new_id


def _open(db, assignment_id: int) -> dict:
    """The assignment `assignment_id`, not ended, that does not come from a GitHub assignee."""
    row = db.execute("SELECT * FROM assignment WHERE id = ?", (assignment_id,)).fetchone()
    if row is None:
        raise ValueError(f"no assignment {assignment_id}")
    if row["state"] == "ended":
        raise ValueError(f"assignment {assignment_id} is ended")
    if row["source"] == "human":
        raise ValueError(
            f"assignment {assignment_id} comes from a GitHub assignee; change it on GitHub"
        )
    return dict(row)


def _target(db, cfg, pr, login: str):
    """The `[[reviewer]]` entry of `login`, if it may get the PR."""
    r = cfg.reviewer(login)
    if r is None:
        raise ValueError(f"{login} is not a reviewer of the config")
    if r.login.lower() == pr["author"].lower():
        raise ValueError(f"{r.login} wrote the PR")
    held = open_assignments(db, pr["repo"], pr["number"])
    if any(a["reviewer"].lower() == r.login.lower() for a in held):
        raise ValueError(f"{r.login} already has an assignment of the PR")
    return r
