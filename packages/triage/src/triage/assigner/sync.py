"""The sync of the assignments with the PR facts."""

import json
import sqlite3
from datetime import datetime, timedelta

from .. import store
from .pool import approvals, decisions, human_requests, new_commits
from .tables import (
    assignment,
    audit,
    find_pr_row,
    find_reviewer_row,
    gave_up,
    insert_assignment,
    open_assignments,
    reviewers,
    settings,
)

ACTOR = "daemon"

# The sources of the assignments that do not expire: a GitHub assignee and "Assign".
BY_A_PERSON = ("human", "manual")


def sync(db: sqlite3.Connection, cfg, now: datetime) -> None:
    """Apply the `removed` rule and the sync rules to the assignments, in one transaction."""
    at = store.ts(now)
    with store.write(db):
        s = settings(db)
        query = "SELECT repo, number FROM assignment WHERE state != 'ended' GROUP BY 1, 2"
        for repo, number in db.execute(query).fetchall():
            _apply_rules(db, cfg, repo, number, s, now, at)
        _asked_again(db, cfg, at)
        _human_assignees(db, cfg, s, now, at)
        _unassigned(db, cfg, at)


def _apply_rules(db, cfg, repo: str, number: int, s: dict, now: datetime, at: str) -> None:
    """The `removed` rule and rules 1 to 5 for the open assignments of a PR.

    Each rule sees the changes of the rules before it.
    """
    pr = find_pr_row(db, repo, number)
    for a in open_assignments(db, repo, number):
        _review_rules(db, cfg, pr, assignment(db, a["id"]), s, now, at)
    if pr is None:
        return
    for new_id in _share(db, cfg, pr, at):
        _review_rules(db, cfg, pr, assignment(db, new_id), s, now, at)
    days = s["expire_days"]
    for a in map(dict, open_assignments(db, repo, number)):
        since = max(a["active_since"], pr["ready_at"])
        expired = days > 0 and not pr["draft"] and now - store.parse(since) > timedelta(days=days)
        waits = a["state"] == "active" and not a["other_reviewer"]
        if waits and a["source"] not in BY_A_PERSON and expired:
            end(
                db,
                cfg,
                a,
                "expired",
                f"rule 5: active and ready since {since}, over {days} days",
                at,
            )


def _review_rules(db, cfg, pr, a: dict, s: dict, now: datetime, at: str) -> None:
    """The `removed` rule and rules 1 to 3 for one open assignment. `pr` can be None."""
    if cfg.reviewer(a["reviewer"]) is None:
        end(db, cfg, a, "removed", f"removed: {a['reviewer']} is not in [[reviewer]]", at)
        return
    if a["repo"] not in {r.slug for r in cfg.repos}:
        end(db, cfg, a, "removed", f"removed: {a['repo']} is not in [[repo]]", at)
        return
    if pr is None:
        return
    if pr["state"] in ("closed", "merged"):
        end(db, cfg, a, pr["state"], f"rule 1: PR is {pr['state']}", at)
        return
    me = a["reviewer"].lower()
    review_at, ask_at = _newest_review_at(pr, me), _asked_at(pr, me)
    if a["state"] == "active" and review_at > a["active_since"]:
        new = {"state": "reviewed"} | no_other(a)
        change(db, a, new, f"rule 2: review of {a['reviewer']} at {review_at}", at)
    if a["state"] == "reviewed":
        after = review_at or a["active_since"]
        if ask_at > after:
            reason = (
                f"rule 3: review request for {a['reviewer']} at {ask_at} after review at {after}"
            )
            change(db, a, {"state": "active", "active_since": ask_at}, reason, at)
        elif _changes_made(pr, cfg, me, s, now):
            # A review that the facts do not have yet is after this time, so rule 2 finds it.
            since = max(pr["seen_at"], after)
            reason = f"rule 3: new commits after the review of {a['reviewer']} at {after}"
            change(db, a, {"state": "active", "active_since": since}, reason, at)
    if a["state"] == "reviewed" and me in approvals(pr, cfg):
        reason = f"rule 2: approval of {a['reviewer']}, who has no write access"
        end(db, cfg, a, "approved", reason, at)


def _asked_again(db, cfg, at: str) -> None:
    """Rule 3 for the assignments that ended as `approved`: a new one of the same source, if a
    person requests a review after the newest one. For a `human` one, it is `manual`: the reviewer
    is possibly not an assignee now."""
    rows = db.execute(
        "SELECT *, max(id) FROM assignment GROUP BY repo, number, reviewer"
        " HAVING end_reason = 'approved' ORDER BY id"
    ).fetchall()
    repos = {r.slug for r in cfg.repos}
    for a in rows:
        pr = find_pr_row(db, a["repo"], a["number"])
        if pr is None or pr["state"] != "open":
            continue
        if a["repo"] not in repos or cfg.reviewer(a["reviewer"]) is None:
            continue
        ask_at, review_at = _asked_at(pr, a["reviewer"]), _newest_review_at(pr, a["reviewer"])
        if ask_at <= review_at:
            continue
        reason = (
            f"rule 3: review request for {a['reviewer']} at {ask_at} after review at {review_at}"
        )
        cols = {"active_since": ask_at, "dispatch_id": a["dispatch_id"], "weight": a["weight"]}
        source = "manual" if a["source"] == "human" else a["source"]
        new_id = insert_assignment(db, pr, a["reviewer"], source, at, **cols)
        audit(db, at, ACTOR, "assignment", new_id, None, assignment(db, new_id), reason)


def _newest_review_at(pr, login: str) -> str:
    """The time of the newest review of `login`, or an empty string."""
    times = (x["at"] for x in json.loads(pr["reviews"]) if x["by"].lower() == login.lower())
    return max(times, default="")


def _asked_at(pr, login: str) -> str:
    """The time of the newest request of a person for `login`, or an empty string."""
    times = (q["at"] for q in human_requests(pr) if q["reviewer"].lower() == login.lower())
    return max(times, default="")


def _changes_made(pr, cfg, login: str, s: dict, now: datetime) -> bool:
    """Whether the reviewer `login` requested changes, and the PR has `new_commits` after the newest
    review of the reviewer."""
    if not any(
        r.login.lower() == login and x["state"] == "CHANGES_REQUESTED"
        for r, x in decisions(pr, cfg)
    ):
        return False
    newest = [x for x in json.loads(pr["reviews"]) if x["by"].lower() == login][-1]
    return new_commits(pr, newest, s, now)


def still_counts(pr, cfg, login: str, by: str, s: dict, now: datetime) -> bool:
    """Whether an earlier review of the reviewer `login` answers an assignment that `by` makes.

    An approval or a request for changes does, unless it is dismissed or rule 3 asks for another
    review. A comment on the current head does only if the reviewer takes the PR.
    """
    me = login.lower()
    mine = [x for x in json.loads(pr["reviews"]) if x["by"].lower() == me]
    if not mine or _asked_at(pr, me) > mine[-1]["at"]:
        return False
    if any(r.login.lower() == me and x["state"] != "DISMISSED" for r, x in decisions(pr, cfg)):
        return not _changes_made(pr, cfg, me, s, now)
    comment = mine[-1]["state"] == "COMMENTED" and mine[-1].get("head") == pr["head_sha"]
    return comment and by.lower() == me


def _share(db, cfg, pr, at: str) -> list[int]:
    """Rule 4: give the PR also to each write reviewer that reviewed it, and make the newest one the
    `other_reviewer` of the active assignments. Returns the ids of the new assignments.
    """
    held = [dict(a) for a in open_assignments(db, pr["repo"], pr["number"])]
    waiting = [a for a in held if a["state"] == "active"]
    for a in waiting:
        ask_at = _asked_at(pr, a["reviewer"])
        if a["other_reviewer"] and ask_at > _newest_review_at(pr, a["other_reviewer"]):
            new = {"other_reviewer": None, "active_since": max(a["active_since"], ask_at)}
            change(db, a, new, f"rule 4: review request for {a['reviewer']} at {ask_at}", at)
    since = {a["id"]: max(a["active_since"], _asked_at(pr, a["reviewer"])) for a in waiting}
    not_new = {pr["author"].lower(), *(a["reviewer"].lower() for a in held)}
    new_ids = []
    for r in cfg.reviewers:
        time = _newest_review_at(pr, r.login)
        if not r.write or r.login.lower() in not_new or time <= _ended_at(db, pr, r.login):
            continue
        before = [a for a in waiting if since[a["id"]] < time]
        if not before:
            continue
        reason = f"rule 4: review of {r.login} at {time}, who had no assignment of the PR"
        clear_block(db, pr, r.login, reason, at, ACTOR)
        first = min(since[a["id"]] for a in before)
        new_id = insert_assignment(db, pr, r.login, "manual", at, active_since=first)
        audit(db, at, ACTOR, "assignment", new_id, None, assignment(db, new_id), reason)
        new_ids.append(new_id)
        for a in before:
            if time > _newest_review_at(pr, a["other_reviewer"] or ""):
                reason = f"rule 4: review of {r.login} at {time}, who also has the PR now"
                change(db, a, {"other_reviewer": r.login}, reason, at)
    return new_ids


def _ended_at(db, pr, login: str) -> str:
    """The time when the last assignment of `login` on the PR ended, or an empty string."""
    query = "SELECT max(ended_at) FROM assignment WHERE repo = ? AND number = ? AND reviewer = ?"
    return db.execute(query, (pr["repo"], pr["number"], login)).fetchone()[0] or ""


def alone(db, a: dict, pr, reason: str, at: str, actor: str = ACTOR) -> None:
    """Clear the `other_reviewer` of an active assignment, and start its time again.

    `active_since` becomes the time of the PR facts, so a review of the reviewer that they do not
    have yet counts. It stays if they have one that sync did not see.
    """
    new = {"other_reviewer": None}
    if _newest_review_at(pr, a["reviewer"]) <= a["active_since"]:
        new["active_since"] = max(a["active_since"], pr["seen_at"])
    change(db, a, new, reason, at, actor)


def _other_writers(db, cfg, a) -> list[dict]:
    """The open assignments of the other write reviewers of the PR of `a`."""
    held = open_assignments(db, a["repo"], a["number"])
    writers = {r.login for r in cfg.reviewers if r.write}
    return [dict(h) for h in held if h["id"] != a["id"] and h["reviewer"] in writers]


def shared_with(db, cfg, a) -> str | None:
    """Another write reviewer that has the PR of an open assignment: its `other_reviewer`, else one
    whose assignment is `active`, else any."""
    others = _other_writers(db, cfg, a)
    others.sort(key=lambda h: (h["reviewer"] != a["other_reviewer"], h["state"] != "active"))
    return others[0]["reviewer"] if others else None


def _release(db, cfg, a: dict, at: str, actor: str) -> None:
    """The reviewer of `a` no longer has the PR. An assignment that has it as the `other_reviewer`
    gets the next one whose review counts, or is `alone`."""
    pr = find_pr_row(db, a["repo"], a["number"])
    if pr is None or pr["state"] != "open":
        return
    reason = f"{a['reviewer']} no longer has the PR"
    for h in map(dict, open_assignments(db, a["repo"], a["number"])):
        if h["other_reviewer"] != a["reviewer"]:
            continue
        others = [x["reviewer"] for x in _other_writers(db, cfg, h)]
        other = max(others, key=lambda x: _newest_review_at(pr, x), default="")
        if _newest_review_at(pr, other) > h["active_since"]:
            change(db, h, {"other_reviewer": other}, reason, at, actor)
        else:
            alone(db, h, pr, reason, at, actor)


def clear_block(db, pr, login: str, reason: str, at: str, actor: str) -> int:
    """Set the `given_back` assignments of `login` on `pr` to `returned`. Returns the count."""
    rows = db.execute(
        "SELECT * FROM assignment WHERE repo = ? AND number = ? AND reviewer = ?"
        " AND end_reason = 'given_back'",
        (pr["repo"], pr["number"], login),
    ).fetchall()
    for a in rows:
        change(db, dict(a), {"end_reason": "returned"}, reason, at, actor)
    return len(rows)


def no_other(a) -> dict:
    """The change that clears `other_reviewer` of an assignment, if it is set."""
    return {"other_reviewer": None} if a["other_reviewer"] else {}


def change(db, a: dict, new: dict, reason: str, at: str, actor: str = ACTOR) -> None:
    """Set columns of an assignment and write the audit row."""
    old = {k: a[k] for k in new}
    sets = ", ".join(f"{k} = ?" for k in new)
    db.execute(f"UPDATE assignment SET {sets} WHERE id = ?", (*new.values(), a["id"]))
    audit(db, at, actor, "assignment", a["id"], old, new, reason)
    a.update(new)


def end(db, cfg, a: dict, end_reason: str, reason: str, at: str, actor: str = ACTOR) -> None:
    """End an assignment, and `_release` the PR."""
    new = {"state": "ended", "ended_at": at, "end_reason": end_reason} | no_other(a)
    change(db, a, new, reason, at, actor)
    _release(db, cfg, a, at, actor)


def _human_assignees(db, cfg, s: dict, now: datetime, at: str) -> None:
    """Rule 6: a `human` assignment for each human assignee that is a reviewer of the config and
    inherits assignments, as "Assign" makes one. Not for the author of the PR, nor for a reviewer
    who `gave_up` the PR after that. The rules apply again to all assignments of the PR.
    """
    inherit = {r["login"].lower() for r in reviewers(db, cfg) if r["inherit_assignments"]}
    for pr in (p for p in store.open_prs(db, cfg) if not p["draft"]):
        for x in json.loads(pr["assignees"]):
            r = cfg.reviewer(x["login"])
            if not x["human"] or x["login"].lower() not in inherit - {pr["author"].lower()}:
                continue
            held = open_assignments(db, pr["repo"], pr["number"])
            if any(a["reviewer"].lower() == r.login.lower() for a in held):
                continue
            if gave_up(db, pr, r.login, x["at"]):
                continue
            block = f"block cleared: assigned on GitHub by {x['by']}"
            clear_block(db, pr, r.login, block, at, ACTOR)
            state = (
                "reviewed" if still_counts(pr, cfg, r.login, x["by"] or "", s, now) else "active"
            )
            cols = {"active_since": x["at"] or at, "state": state}
            new_id = insert_assignment(db, pr, r.login, "human", at, **cols)
            if x["at"]:
                reason = f"rule 6: GitHub assignee, set by {x['by']} at {x['at']}"
            else:
                reason = "rule 6: GitHub assignee, the assign event is unknown"
            if state == "reviewed":
                reason += f"; the review of {r.login} counts"
            audit(db, at, ACTOR, "assignment", new_id, None, assignment(db, new_id), reason)
            _apply_rules(db, cfg, pr["repo"], pr["number"], s, now, at)


def _unassigned(db, cfg, at: str) -> None:
    """Rule 7: end each `human` assignment whose reviewer is no longer an assignee of the PR, or no
    longer inherits assignments."""
    rows = db.execute(
        "SELECT * FROM assignment WHERE source = 'human' AND state != 'ended' ORDER BY id"
    ).fetchall()
    for a in rows:
        if not find_reviewer_row(db, a["reviewer"])["inherit_assignments"]:
            reason = f"rule 7: {a['reviewer']} does not inherit assignments"
            end(db, cfg, dict(a), "unassigned", reason, at)
            continue
        pr = find_pr_row(db, a["repo"], a["number"])
        if pr is None:
            continue
        logins = {x["login"].lower() for x in json.loads(pr["assignees"])}
        if a["reviewer"].lower() not in logins:
            reason = f"rule 7: {a['reviewer']} is not an assignee of the PR"
            end(db, cfg, dict(a), "unassigned", reason, at)
