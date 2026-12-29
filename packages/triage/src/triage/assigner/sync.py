"""The sync of the assignments with the PR facts."""

import json
import sqlite3
from datetime import datetime, timedelta

from .. import store
from .pool import decisions, human_requests, new_commits
from .tables import (
    assignment,
    audit,
    find_pr_row,
    find_reviewer_row,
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
        query = "SELECT id FROM assignment WHERE state != 'ended' ORDER BY id"
        ids = [r[0] for r in db.execute(query)]
        for assignment_id in ids:
            apply_rules(db, cfg, assignment_id, s, now, at)
        _human_assignees(db, cfg, s, now, at)
        _unassigned(db, at)


def apply_rules(db, cfg, assignment_id: int, s: dict, now: datetime, at: str) -> None:
    """The `removed` rule and rules 1 to 5 for one assignment.

    Each rule sees the changes of the rules before it.
    """
    a = assignment(db, assignment_id)
    if a["state"] == "ended":
        return
    if cfg.reviewer(a["reviewer"]) is None:
        end(db, a, "removed", f"removed: {a['reviewer']} is not in [[reviewer]]", at)
        return
    if a["repo"] not in {r.slug for r in cfg.repos}:
        end(db, a, "removed", f"removed: {a['repo']} is not in [[repo]]", at)
        return
    pr = find_pr_row(db, a["repo"], a["number"])
    if pr is None:
        return
    if pr["state"] in ("closed", "merged"):
        end(db, a, pr["state"], f"rule 1: PR is {pr['state']}", at)
        return
    # The time of the newest review of each login, and of the newest request of a person for it.
    reviewed = {x["by"].lower(): x["at"] for x in json.loads(pr["reviews"])}
    asked = {q["reviewer"].lower(): q["at"] for q in human_requests(pr)}
    me = a["reviewer"].lower()
    review_at, ask_at = reviewed.get(me, ""), asked.get(me, "")
    state, since = a["state"], a["active_since"]
    if state == "active" and review_at > since:
        state = "reviewed"
        new = {"state": state} | no_other(a)
        change(db, a, new, f"rule 2: review of {a['reviewer']} at {review_at}", at)
    if state == "reviewed":
        after = review_at or since
        if ask_at > after:
            state, since = "active", ask_at
            reason = (
                f"rule 3: review request for {a['reviewer']} at {since} after review at {after}"
            )
            change(db, a, {"state": state, "active_since": since}, reason, at)
        elif _changes_made(pr, cfg, me, s, now):
            # A review that the facts do not have yet is after this time, so rule 2 finds it.
            state, since = "active", max(pr["seen_at"], after)
            reason = f"rule 3: new commits after the review of {a['reviewer']} at {after}"
            change(db, a, {"state": state, "active_since": since}, reason, at)
    if state == "active" and a["source"] != "human":
        if a["other_reviewer"] and ask_at > reviewed.get(a["other_reviewer"].lower(), ""):
            reason = f"rule 4: review request for {a['reviewer']} at {ask_at}"
            new = {"other_reviewer": None, "active_since": max(since, ask_at)}
            change(db, a, new, reason, at)
        _share(db, cfg, pr, a, max(a["active_since"], ask_at), s, now, at)
        since = a["active_since"]
    days = s["expire_days"]
    since = max(since, pr["ready_at"])
    expired = days > 0 and not pr["draft"] and now - store.parse(since) > timedelta(days=days)
    if state == "active" and a["source"] not in BY_A_PERSON and not a["other_reviewer"] and expired:
        end(db, a, "expired", f"rule 5: active and ready since {since}, over {days} days", at)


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


def newest_review_at(pr, login: str) -> str:
    """The time of the newest review of `login`, or an empty string."""
    return max(
        (x["at"] for x in json.loads(pr["reviews"]) if x["by"].lower() == login.lower()), default=""
    )


def _share(db, cfg, pr, a: dict, since: str, s: dict, now: datetime, at: str) -> None:
    """Give the PR of `a` also to each write reviewer that reviewed it after `since`, did not write
    it and has no open assignment of it. The newest of them becomes the `other_reviewer` of `a`, and
    of each other active assignment of the PR that is not `human` and waits since before the review.
    """
    held = open_assignments(db, pr["repo"], pr["number"])
    not_new = {pr["author"].lower(), *(h["reviewer"].lower() for h in held)}
    writers = [r.login for r in cfg.reviewers if r.write and r.login.lower() not in not_new]
    found = sorted((newest_review_at(pr, x), x) for x in writers if newest_review_at(pr, x) > since)
    if not found:
        return
    asked = {q["reviewer"].lower(): q["at"] for q in human_requests(pr)}
    new_ids = []
    for time, login in found:
        new_id = insert_assignment(db, pr, login, "manual", at, active_since=since)
        reason = f"rule 4: review of {login} at {time}, who had no assignment of the PR"
        audit(db, at, ACTOR, "assignment", new_id, None, assignment(db, new_id), reason)
        new_ids.append(new_id)
    time, other = found[-1]
    reason = f"rule 4: review of {other} at {time}, who also has the PR now"
    for h in (a, *(dict(h) for h in held if h["id"] != a["id"])):
        waits_since = max(h["active_since"], asked.get(h["reviewer"].lower(), ""))
        if h["state"] == "active" and h["source"] != "human" and waits_since < time:
            change(db, h, {"other_reviewer": other}, reason, at)
    for new_id in new_ids:
        apply_rules(db, cfg, new_id, s, now, at)


def alone(db, a: dict, pr, reason: str, at: str, actor: str = ACTOR) -> None:
    """Clear the `other_reviewer` of an active assignment, and start its time again.

    `active_since` becomes the time of the PR facts. So the reviews that they have do not count
    again, and a review that they do not have yet counts.
    """
    since = max(a["active_since"], pr["seen_at"], newest_review_at(pr, a["other_reviewer"] or ""))
    change(db, a, {"other_reviewer": None, "active_since": since}, reason, at, actor)


def shared_with(db, a) -> str | None:
    """The reviewer that has the PR of an open assignment too, after a review by one of the two: its
    `other_reviewer`, or the reviewer of the assignment whose `other_reviewer` it is."""
    if a["other_reviewer"]:
        return a["other_reviewer"]
    for h in open_assignments(db, a["repo"], a["number"]):
        if (h["other_reviewer"] or "").lower() == a["reviewer"].lower():
            return h["reviewer"]
    return None


def release(db, a: dict, reason: str, at: str, actor: str = ACTOR) -> None:
    """The reviewer of `a` no longer has the PR. If it is open, its reviews that the facts have do
    not count for the other active assignments, so that sync does not give it the PR again."""
    pr = find_pr_row(db, a["repo"], a["number"])
    if pr is None or pr["state"] != "open":
        return
    me = a["reviewer"].lower()
    for h in open_assignments(db, a["repo"], a["number"]):
        if h["id"] == a["id"] or h["state"] != "active":
            continue
        if (h["other_reviewer"] or "").lower() == me:
            alone(db, dict(h), pr, reason, at, actor)
        elif newest_review_at(pr, me) > h["active_since"]:
            change(db, dict(h), {"active_since": newest_review_at(pr, me)}, reason, at, actor)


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


def end(db, a: dict, end_reason: str, reason: str, at: str, actor: str = ACTOR) -> None:
    """End an assignment, and `release` the PR."""
    new = {"state": "ended", "ended_at": at, "end_reason": end_reason} | no_other(a)
    change(db, a, new, reason, at, actor)
    release(db, a, f"{a['reviewer']} no longer has the PR", at, actor)


def _human_assignees(db, cfg, s: dict, now: datetime, at: str) -> None:
    """Rule 6: a `human` assignment for each human assignee that is a reviewer of the config and
    inherits assignments.

    The author of the PR gets none. The rules apply to the assignment, and again to the other
    assignments of the PR.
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
            new_id = insert_assignment(db, pr, r.login, "human", at, active_since=x["at"] or at)
            if x["at"]:
                reason = f"rule 6: GitHub assignee, set by {x['by']} at {x['at']}"
            else:
                reason = "rule 6: GitHub assignee, the assign event is unknown"
            audit(db, at, ACTOR, "assignment", new_id, None, assignment(db, new_id), reason)
            for assignment_id in (new_id, *(a["id"] for a in held)):
                apply_rules(db, cfg, assignment_id, s, now, at)


def _unassigned(db, at: str) -> None:
    """Rule 7: end each `human` assignment whose reviewer is no longer an assignee of the PR, or no
    longer inherits assignments."""
    rows = db.execute(
        "SELECT * FROM assignment WHERE source = 'human' AND state != 'ended' ORDER BY id"
    ).fetchall()
    for a in rows:
        if not find_reviewer_row(db, a["reviewer"])["inherit_assignments"]:
            reason = f"rule 7: {a['reviewer']} does not inherit assignments"
            end(db, dict(a), "unassigned", reason, at)
            continue
        pr = find_pr_row(db, a["repo"], a["number"])
        if pr is None:
            continue
        logins = {x["login"].lower() for x in json.loads(pr["assignees"])}
        if a["reviewer"].lower() not in logins:
            reason = f"rule 7: {a['reviewer']} is not an assignee of the PR"
            end(db, dict(a), "unassigned", reason, at)
