"""The push of the assignments, the posts of findings and the check runs to GitHub.

See DESIGN.md, "GitHub writes".
"""

import logging
import sqlite3
import threading
from datetime import timedelta
from urllib.parse import quote

import httpx

from triage_mcp import git as mcp_git
from triage_mcp.github import GraphQLError

from . import activity, assigner, claude, document, facts, git, github, patch, posting, store
from .config import Config
from .web import views

log = logging.getLogger(__name__)

# Why a post failed if the answer of GitHub did not come. It is not sent again.
LOST = "GitHub did not answer. The review can be there: look before you post again."
# The seconds after each write of a check run. GitHub allows 80 such writes a minute.
CHECK_PAUSE = 1
# How long the push looks for the comments of a posted review.
COMMENTS_WAIT = timedelta(days=1)


def push(db: sqlite3.Connection, cfg: Config, client: github.Client, writer: github.Writer) -> None:
    """Make each change of `assigner.github_changes` on GitHub, and store it.

    A change that GitHub refuses is logged once and not made again, but the removal of an assignee
    that a person set is tried at each push. An error of one PR that
    `github.stops` does not match is logged, and the next push tries again.
    """
    if writer.token is None:
        return
    prs = store.open_prs(db, cfg)
    activity.step("Apply the assignments to GitHub", len(prs))
    for pr in prs:
        activity.advance()
        repo, number = pr["repo"], pr["number"]
        if not (changes := assigner.github_changes(db, cfg, pr)):
            continue
        with github.of_one_pr(repo, number, "assignment write"):
            now = github.people(client, repo, number)
            if now is None:
                continue
            for c in changes:
                if c.add and now["draft"]:
                    continue
                by_person = now[c.kind].get(c.reviewer.lower())
                # A value that is there stays if the bot needs it, or if it is not of the bot and
                # the reviewer did not give it up.
                if c.add:
                    write = by_person is None
                else:
                    write = by_person is not None and (c.given_up or c.added and not by_person)
                done = write and writer.set_person(db, c)
                if write:
                    text = (repo, number, "add" if c.add else "remove", c.kind, c.reviewer)
                    if done:
                        log.info("%s#%d: %s %s %s", *text)
                    else:
                        log.warning("%s#%d: GitHub refused to %s %s %s", *text)
                assigner.store_change(db, c, done)


def push_posts(
    db: sqlite3.Connection, cfg: Config, client: github.Client, writer: github.Writer
) -> None:
    """Send each post that waits as one review, read the comments of the new reviews, and mark the
    comment of each fixed finding as resolved.

    A post is `sending` before its request. One that is still `sending` at the start of a push has
    no answer: it fails, and is not sent again. While `write_reviews` is off, no post waits.
    """
    db.execute("UPDATE post SET status = 'failed', error = ? WHERE status = 'sending'", (LOST,))
    query = "SELECT * FROM post WHERE status = 'waiting' ORDER BY id"
    waiting = db.execute(query).fetchall()
    if not writer.on(db, "write_reviews"):
        for post in waiting:
            _drop(db, post, "The posts are off.")
        return
    activity.step("Post the reviews", len(waiting))
    for post in waiting:
        activity.advance()
        with github.of_one_pr(post["repo"], post["number"], "post of a review"):
            _post(db, cfg, client, writer, post)
    for post in db.execute("SELECT * FROM post WHERE review_id NOT NULL").fetchall():
        with github.of_one_pr(post["repo"], post["number"], "read of a posted review"):
            _read_comments(db, cfg, client, post)
    old = store.ts(store.now() - COMMENTS_WAIT)
    db.execute("UPDATE post SET review_id = NULL WHERE review_id NOT NULL AND at < ?", (old,))
    fixed = db.execute(
        "SELECT f.*, repo, number FROM post_finding f JOIN post ON post.id = post_id"
        " WHERE state = 'fixed' AND status IN ('posted', 'failed') AND review_id IS NULL"
    ).fetchall()
    for f in fixed:
        with github.of_one_pr(f["repo"], f["number"], "resolve of a comment") as errors:
            if f["comment_id"]:
                writer.resolve_comment(db, f["comment_id"])
        # An error that is not a refusal can go away.
        if not errors or isinstance(errors[0], GraphQLError):
            key = (f["post_id"], f["n"])
            db.execute("UPDATE post_finding SET state = 'done' WHERE post_id = ? AND n = ?", key)


def _drop(db: sqlite3.Connection, post: sqlite3.Row, why: str | bool) -> None:
    """End a post that is not on GitHub. An automatic one goes, so that a later run can post its
    findings."""
    if post["actor"]:
        db.execute("UPDATE post SET status = 'failed', error = ? WHERE id = ?", (why, post["id"]))
        return
    with store.write(db):
        posting.forget(db, [post["id"]])


def _post(db, cfg: Config, client: github.Client, writer: github.Writer, post: sqlite3.Row) -> None:
    """Send a post, or drop it if the PR of now does not take it."""
    repo, number = post["repo"], post["number"]
    if not facts.refresh_pr(db, cfg, client, repo, number):
        return _drop(db, post, "The PR does not exist.")
    pr, run = views.find_pr(db, repo, number), store.classification(db, repo, number)
    why = posting.obstacle(pr, run, post["run_id"])
    if not why and post["actor"] is None:
        # The PR has a new commit, or the author turned the posts off.
        why = run["head_sha"] != pr["head_sha"] or not posting.automatic(db, pr)
    if why:
        return _drop(db, post, why)
    query = "SELECT n, text FROM post_finding WHERE post_id = ? ORDER BY n"
    texts = dict(tuple(r) for r in db.execute(query, (post["id"],)))
    findings, repos = store.loads(run["output"])["findings"], [r.slug for r in cfg.repos]
    base_url = cfg.web.base_url.rstrip("/")
    choice = f"{base_url}/contributor/{quote(pr['author'])}"
    if post["actor"] is None:
        who = f"posted automatically ([turn it off]({choice}))"
    else:
        edited = any(text is not None for text in texts.values())
        who = f"{'edited and posted' if edited else 'posted'} by {post['actor']}"
    hours, on = assigner.settings(db)["retriage_hours"], posting.automatic(db, pr)
    after = posting.next_look(hours, on, f"{base_url}/pr/{repo}/{number}", choice)
    query = "SELECT 1 FROM post WHERE repo = ? AND number = ? AND status = 'posted'"
    again = db.execute(query, (repo, number)).fetchone() is not None
    patches = _patches(cfg, repo, run["id"], db)

    def send(inline: dict[int, tuple[int, int]], head: str | None) -> tuple[dict | None, list[int]]:
        comments = []
        for n, (start, last) in inline.items():
            place = {"path": findings[n]["path"], "line": last, "side": "RIGHT"}
            if start != last:
                place |= {"start_line": start, "start_side": "RIGHT"}
            comments.append(place | {"body": posting.comment(findings[n], texts[n], repos)})
        others = {
            n: posting.in_body(f := findings[n], text, views.code_href(cfg, pr, run, f), repos)
            for n, text in texts.items()
            if n not in inline
        }
        blocking = {n: findings[n]["blocking"] for n in texts}
        body, left = posting.review_text(run, blocking, others, who, after, base_url, again)
        return writer.post_review(db, repo, number, head, body, comments), left

    def end(status: str, error: str | None = None) -> None:
        values = (status, error, post["id"])
        db.execute("UPDATE post SET status = ?, error = ? WHERE id = ?", values)

    places = {
        n: patch.comment_lines(patches.get(findings[n]["path"], ""), findings[n]) for n in texts
    }
    inline = {n: place for n, place in places.items() if place}
    sending = "UPDATE post SET status = 'sending' WHERE id = ? AND status = 'waiting'"
    if not db.execute(sending, (post["id"],)).rowcount:
        # A run ended and deleted it.
        return None
    try:
        answer, left = send(inline, run["head_sha"])
        if answer is None:
            # A line is not in the diff of GitHub, or the commit is not in the PR any more.
            inline = {}
            answer, left = send(inline, None)
    except (httpx.ConnectError, httpx.ConnectTimeout, RuntimeError):
        # No request came to GitHub: no connection, no token, or the setting went off.
        end("waiting")
        raise
    except httpx.HTTPStatusError as e:
        status, headers = e.response.status_code, e.response.headers
        limited = "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0"
        if status in (401, 429) or status == 403 and limited:
            end("waiting")
        elif status < 500:
            _drop(db, post, f"GitHub refused the review ({status}).")
        else:
            end("failed", LOST)
        raise
    except Exception:
        end("failed", LOST)
        raise
    if answer is None:
        return _drop(db, post, "GitHub refused the review (422).")
    with store.write(db):
        db.execute(
            "UPDATE post SET status = 'posted', url = ?, review_id = ? WHERE id = ?",
            (answer["html_url"], answer["node_id"] if inline else None, post["id"]),
        )
        db.executemany(
            "UPDATE post_finding SET inline = 1 WHERE post_id = ? AND n = ?",
            [(post["id"], n) for n in inline],
        )
        db.executemany(
            "DELETE FROM post_finding WHERE post_id = ? AND n = ?", [(post["id"], n) for n in left]
        )
    count = store.count(len(texts) - len(left), "finding")
    log.info("%s#%d: review with %s posted", repo, number, count)


def _patches(cfg: Config, repo: str, run_id: int, db: sqlite3.Connection) -> dict[str, str]:
    """Return the patch of each file of the diff that a run read, by path, or none if the mirror
    does not have its commits."""
    run = db.execute("SELECT base_sha, head_sha FROM run WHERE id = ?", (run_id,)).fetchone()
    mirror, commits = git.mirror(cfg.var, repo), [run["base_sha"], run["head_sha"]]
    if None in commits or not git.has_commits(mirror, commits):
        return {}
    return {f["path"]: f["patch"] for f in document.split_diff(mcp_git.diff(mirror, *commits))}


def _read_comments(
    db: sqlite3.Connection, cfg: Config, client: github.Client, post: sqlite3.Row
) -> None:
    """Store the ID and the URL of each comment of a posted review. GitHub can show them late: then
    the next push reads them."""
    run = db.execute("SELECT output FROM run WHERE id = ?", (post["run_id"],)).fetchone()
    findings = store.loads(run["output"])["findings"]
    query = "SELECT n, text FROM post_finding WHERE post_id = ? AND inline ORDER BY n"
    mine = db.execute(query, (post["id"],)).fetchall()
    found = github.review_comments(client, post["review_id"])
    if len(found) < min(len(mine), 100):
        log.info("%s#%d: the comments are not there yet", post["repo"], post["number"])
        return

    def key(path: str, body: str) -> tuple[str, str]:
        return path, " ".join(body.split())

    repos = [r.slug for r in cfg.repos]
    by_text = {key(c["path"], c["body"]): c for c in found}
    with store.write(db):
        for r in mine:
            f = findings[r["n"]]
            c = by_text.get(key(f["path"], posting.comment(f, r["text"], repos)))
            if c is None:
                log.warning("%s#%d: a comment is not found", post["repo"], post["number"])
                continue
            db.execute(
                "UPDATE post_finding SET comment_id = ?, url = ? WHERE post_id = ? AND n = ?",
                (c["id"], c["url"], post["id"], r["n"]),
            )
        db.execute("UPDATE post SET review_id = NULL WHERE id = ?", (post["id"],))


def push_checks(
    db: sqlite3.Connection, cfg: Config, writer: github.Writer, wake: threading.Event
) -> None:
    """Write the `views.status_line` of each open PR whose check run is of another commit or has
    another line, and store it. Return after a write if `wake` is set: there is newer data to push.

    An error of one PR is as in `push`. After an error, the next push makes a new check run in place
    of a change.
    """
    if not writer.on(db, "write_checks"):
        return
    old = {(r["repo"], r["number"]): r for r in db.execute("SELECT * FROM pr_check")}
    heads = {(p["repo"], p["number"]): p["head_sha"] for p in store.open_prs(db, cfg)}
    classified, others, _ = views.index(
        db, cfg, assigner.settings(db), store.now(), only=heads, detail=True
    )
    activity.step("Write the check runs", len(heads))
    for view in classified + others:
        activity.advance()
        repo, number, line = view["repo"], view["number"], views.status_line(view)
        head, last = heads[repo, number], old.get((repo, number))
        if last is not None and last["head_sha"] != head:
            last = None
        if last and last["line"] == line:
            continue
        url = f"{cfg.web.base_url.rstrip('/')}/pr/{repo}/{number}"
        with github.of_one_pr(repo, number, "check run write"):
            db.execute("DELETE FROM pr_check WHERE repo = ? AND number = ?", (repo, number))
            check = writer.set_check(db, repo, head, last and last["id"], line, url)
            db.execute(
                "INSERT INTO pr_check (repo, number, head_sha, id, line) VALUES (?, ?, ?, ?, ?)",
                (repo, number, head, check, line),
            )
        if claude.STOP.wait(CHECK_PAUSE):
            raise claude.Stopped
        if wake.is_set():
            return
