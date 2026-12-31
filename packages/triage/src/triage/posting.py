"""The findings that go to GitHub: which ones, who can post them, and their Markdown.

It reads and writes the database only. `push.push_posts` sends the posts. See DESIGN.md, "Posts of
findings".
"""

import re
import sqlite3
from collections.abc import Collection
from datetime import datetime

from . import assigner, patch, store
from .assigner.tables import audit

# It keeps GitHub from making a mention, an emoji or a link of the text around it.
BREAK = "&#8203;"
# Each place of a text that GitHub can read as Markdown, HTML, a mention, a link, an emoji or math.
SPECIAL = re.compile(
    r"""
    [`~$]
    | (?<!\s)\* | \*(?!\s)
    | _+
    | \\(?=[!-/:-@\[-`{-~]|$)
    | <(?=[A-Za-z/!?])
    | &(?=\#?\w+;)
    | \](?=[(\[:])
    | @(?=\w)
    | :(?=//|[a-z0-9_+-]+:)
    | (?i:www)(?=\.)
    | (?<=[\w.-])\#(?=\d)                                     # owner/name#1
    | (?<![0-9A-Za-z])(?i:gh)-(?=\d)                         # GH-1
    | (?<![0-9A-Za-z])(?=[0-9]*[a-f])[0-9a-f]{7,40}(?![0-9A-Za-z])  # a commit
    """,
    re.X,
)
# A quote, a heading, a list or a rule at the start of a line, or the line under a heading.
START = re.compile(r"(?=>|[-+](?:[ -]|$)|=+$|\#{1,6}(?: |$))|(?<=\d)(?=[.)](?: |$))")
CODE = re.compile(r"(`[^`]+`)")
FENCE = re.compile(r"\s*(`{3,})\s*([\w+#-]*)\s*")
# The languages of a code block that GitHub only colors. `suggestion` and `mermaid` do more.
LANGUAGES = {
    "c",
    "cpp",
    "diff",
    "glsl",
    "hlsl",
    "js",
    "json",
    "metal",
    "rust",
    "sh",
    "toml",
    "wgsl",
}
SEPARATOR = "\n\n---\n\n"
# The most characters of a review and of a text of a maintainer. GitHub takes 65,536.
REVIEW_CAP = 65_000
TEXT_CAP = 40_000


def escape(text: str, repos: Collection[str] = ()) -> str:
    """Return model text as one line of Markdown in which only the code spans have an effect, and
    `#1`, also after the name of one of `repos`."""

    def inert(m: re.Match) -> str:
        c, before, after = m[0], m.string[: m.start()], m.string[m.end() :]
        if c == "$":
            return "<span>$</span>"
        if c[0] == "_":
            # Between two letters, it is a part of a name.
            return c if before[-1:].isalnum() and after[:1].isalnum() else "\\_" * len(c)
        if c == "#":
            repo = re.search(r"[\w./-]+$", before)[0].lower()
            return c if repo in {r.lower() for r in repos} else c + BREAK
        if len(c) > 6:
            # GitHub needs 7 characters of a commit.
            return BREAK.join(re.findall(".{1,6}", c))
        return c + BREAK if c in "@:" or len(c) > 1 else "\\" + c

    parts = CODE.split(" ".join(text.split()))
    # The odd parts are the code spans.
    parts[::2] = [SPECIAL.sub(inert, x) for x in parts[::2]]
    line = "".join(parts)
    start = re.match(r"\d{0,9}", line).end()
    if m := START.match(line, start):
        line = line[: m.start()] + "\\" + line[m.start() :]
    return line


def blocks(text: str) -> list[tuple[str, list[str], str]]:
    """Return the blocks of the text of a finding, each with its kind, its lines and its language.

    The kinds are `code`, `list`, with one line for each item, and `text`. Only `code` has a
    language, one of `LANGUAGES` or "".
    """
    out, fence = [], None
    for line in text.split("\n"):
        m = FENCE.fullmatch(line)
        if fence:
            if m and len(m[1]) >= len(fence) and not m[2]:
                fence = None
                out.append(("", [], ""))
            else:
                out[-1][1].append(line)
        elif m:
            fence = m[1]
            out.append(("code", [], m[2].lower() if m[2].lower() in LANGUAGES else ""))
        else:
            line = line.strip()
            item = line.startswith(("- ", "* "))
            kind = "list" if item else "text" if line else ""
            if not out or out[-1][0] != kind:
                out.append((kind, [], ""))
            out[-1][1].append(line[2:].strip() if item else line)
    return [b for b in out if b[0]]


def fenced(lines: list[str], language: str) -> str:
    """Return lines of code as a code block."""
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", "\n".join(lines))), default=0))
    return "\n".join([fence + language, *lines, fence])


def prose(text: str, repos: Collection[str] = ()) -> str:
    """Return the text of a finding as Markdown in which only its `blocks`, and what `escape` keeps
    in a line, have an effect."""
    parts = []
    for kind, lines, language in blocks(text):
        if kind == "code":
            parts.append(fenced(lines, language))
        else:
            mark = "- " if kind == "list" else ""
            parts.append("\n".join(mark + escape(line, repos) for line in lines))
    return "\n\n".join(parts)


def code_span(text: str) -> str:
    """Return a text on one line as a code span."""
    text = " ".join(text.split())
    ticks = "`" * (1 + max(map(len, re.findall("`+", text)), default=0))
    pad = " " if "`" in (text[:1], text[-1:]) else ""
    return f"{ticks}{pad}{text}{pad}{ticks}"


def markdown(finding: dict, repos: Collection[str] = ()) -> str:
    """Return a finding as the Markdown of its comment, with no footer: the text that a maintainer
    can edit. `repos` is that of `escape`."""
    parts = [f"**{escape(finding['title'], repos)}**"] if finding["title"] else []
    if finding["text"]:
        parts.append(prose(finding["text"], repos))
    if (new := finding.get("suggestion")) is not None:
        parts.append(fenced(patch.new_lines(new), "suggestion"))
    return "\n\n".join(parts)


def comment(finding: dict, text: str | None, repos: Collection[str] = ()) -> str:
    """Return the comment of a finding: `text`, or its `markdown` if that is None, and the
    footer."""
    parts = [severity(finding["blocking"]).capitalize()]
    if sure := finding.get("confidence"):
        parts.append(f"{sure.capitalize()} confidence")
    text = markdown(finding, repos) if text is None else text
    return f"{text}\n\n<sub>{' · '.join(parts)}</sub>"


def in_body(finding: dict, text: str | None, href: str | None, repos: Collection[str] = ()) -> str:
    """Return the `comment` of a finding for the text of the review, with a link to its code."""
    # GitHub can apply a suggestion only from a comment on a line.
    body = re.sub(r"^(`{3,})suggestion\b", r"\1", comment(finding, text, repos), flags=re.M)
    if not finding["path"]:
        return body
    lines = [str(n) for n in (finding.get("start_line"), finding["line"]) if n]
    place = code_span(":".join([finding["path"], "-".join(lines)]) if lines else finding["path"])
    # Markdown can read a `]` at the start of a line as the end of a link definition.
    if href and "]" not in place:
        place = f"[{place}]({href})"
    return f"{place}\n\n{body}"


def severity(blocking: bool) -> str:
    """Return the word for a finding on GitHub. "Blocking" reads as an order there."""
    return "major" if blocking else "minor"


def next_look(hours: int, automatic: bool, page: str, choice: str) -> str:
    """Return what the author can expect after a push. `hours` is `retriage_hours`, `automatic` is
    whether the bot posts new findings by itself, `page` is the URL of the PR, and `choice` that of
    the page on which its author can change `automatic`."""
    look = (
        f"After you push, I'll take another look, at most once every {store.count(hours, 'hour')}."
        " I'll hide the comments you've fixed"
    )
    if automatic:
        return f"{look} and post anything new I find here."
    return (
        f"{look}. Anything new I find goes on [the triage page]({page}), and a maintainer decides"
        " if it gets posted here. If you'd rather have me post it right away, you can"
        f" [turn on automatic reviews]({choice})."
    )


def review_text(
    run: sqlite3.Row,
    blocking: dict[int, bool],
    texts: dict[int, str],
    who: str,
    after: str,
    base_url: str,
    again: bool,
) -> tuple[str, list[int]]:
    """Return the text of a review, and the indexes of the findings that do not fit in it.

    `blocking` has each finding of the review, by its index, and `texts` those with no place in the
    diff. `after` is the `next_look`, and `who` says who posted the review: they go in the small
    print. The text is shorter if the PR has a review of the bot already (`again`).
    """
    # The room for the text around the findings.
    size = 1000 + len(base_url) + len(who) + len(after)
    parts, left = [], []
    for n, text in texts.items():
        if size + len(text) + len(SEPARATOR) > REVIEW_CAP:
            left.append(n)
            continue
        size += len(text) + len(SEPARATOR)
        parts.append(text)
    words = [severity(b) for n, b in blocking.items() if n not in left]
    one, more = len(words) == 1, "more " if again else ""
    if len(set(words)) == 1:
        found = f"{len(words)} {more}{words[0]} thing{'' if one else 's'}"
    else:
        counts = f"{words.count('major')} major, {words.count('minor')} minor"
        found = f"{len(words)} {more}things: {counts}"
    hello = "it's the wgpu review bot again" if again else "I'm the wgpu review bot"
    first = f"**\N{ROBOT FACE} Beep boop, {hello}! I found {found}.**"
    if not again:
        what = (
            "Fix it if it makes sense to you. If it's wrong"
            if one
            else "Fix the ones that make sense to you. If one's wrong"
        )
        first += (
            f"\n\n{what} or not worth it, just say so and move on. A maintainer will still review"
            " this and has the final say."
        )
    last = f"AI review of {run['head_sha'][:10]}, {who} · [Full review]({base_url}/run/{run['id']})"
    if left:
        last += f" with {len(left)} more"
    small = "\n\n".join(f"<sub>{x}</sub>" for x in ([last] if again else [after, last]))
    return SEPARATOR.join([first, *parts, small]), left


def is_public(run: sqlite3.Row | None) -> bool:
    """Whether a run is an `ok` one with public findings, and no injection verdict."""
    if run is None or not run["output"] or not run["reviewed"]:
        return False
    return store.loads(run["output"])["injection"]["verdict"] is False


def can_post(pr: sqlite3.Row, user_id: int | None, maintainer: bool) -> bool:
    """Whether an account can post findings on a PR: a maintainer, or the author of the PR."""
    return maintainer or assigner.is_author([pr], user_id)


def obstacle(pr: sqlite3.Row, run: sqlite3.Row | None, run_id: int) -> str | None:
    """Return why the findings of the run `run_id` cannot go on a PR, or None. `run` is the
    classification of the PR."""
    if pr["state"] != "open":
        return "The PR is not open."
    if pr["draft"]:
        return "The PR is a draft."
    if not is_public(run) or run["id"] != run_id:
        return "The PR has another review."
    return None


def posts(db: sqlite3.Connection, run: sqlite3.Row) -> list[dict | None]:
    """Return the newest post of each finding of a run, `{status, error, url, review_url}`, or None.

    `url` is the comment if it is known, else the review. The post of an earlier finding that a
    finding repeats is its post too.
    """
    rows = db.execute(
        "SELECT origin, status, error, coalesce(f.url, post.url) AS url,"
        " post.url AS review_url"
        " FROM post JOIN post_finding f ON post_id = post.id"
        " WHERE repo = ? AND number = ? ORDER BY post.id",
        (run["repo"], run["number"]),
    )
    keys = ("status", "error", "url", "review_url")
    found = {r["origin"]: {k: r[k] for k in keys} for r in rows}
    return [found.get(origin) for origin in store.origins(run)]


def _insert(db, run, actor: str | None, at: str, texts: dict[int, str | None]) -> None:
    post = db.execute(
        "INSERT INTO post (repo, number, run_id, actor, at, status)"
        " VALUES (?, ?, ?, ?, ?, 'waiting')",
        (run["repo"], run["number"], run["id"], actor, at),
    ).lastrowid
    origins = store.origins(run)
    db.executemany(
        "INSERT INTO post_finding (post_id, n, origin, text) VALUES (?, ?, ?, ?)",
        [(post, n, origins[n], text) for n, text in sorted(texts.items())],
    )


def check(
    db: sqlite3.Connection,
    pr: sqlite3.Row,
    run_id: int,
    texts: dict[int, str | None],
    *,
    user_id: int | None,
    maintainer: bool,
    repos: Collection[str],
) -> tuple[sqlite3.Row, dict[int, str | None]]:
    """Return the run, and `texts` as `queue` stores them. `texts` has the index of each finding to
    post, with its Markdown or None for the one of the finding.

    Raise `PermissionError` if the account `user_id` is neither a `maintainer` nor the author of the
    PR. Raise `ValueError` if the text of an author is not None, or if a finding cannot be posted.
    `repos` is that of `escape`.
    """
    if not can_post(pr, user_id, maintainer):
        raise PermissionError
    run = store.classification(db, pr["repo"], pr["number"])
    if error := obstacle(pr, run, run_id):
        raise ValueError(f"{error} Load the page again.")
    if not maintainer and any(text is not None for text in texts.values()):
        raise ValueError("Only a maintainer can change a text.")
    findings, old = store.loads(run["output"])["findings"], posts(db, run)
    if not texts or not set(texts) <= set(range(len(findings))):
        raise ValueError("Select a finding.")
    if any(old[n] and old[n]["status"] != "failed" for n in texts):
        raise ValueError("A finding is posted already. Load the page again.")
    for n, text in texts.items():
        if text is None:
            continue
        # A form sends each line break as CR LF.
        text = text.replace("\r\n", "\n").strip()
        if not text:
            raise ValueError("A comment needs a text.")
        if len(text) > TEXT_CAP:
            raise ValueError("A comment is too long.")
        same = text == markdown(findings[n], repos)
        texts = texts | {n: None if same else store.clean(text)}
    return run, texts


def queue(
    db: sqlite3.Connection,
    pr: sqlite3.Row,
    run_id: int,
    texts: dict[int, str | None],
    actor: str,
    now: datetime,
    *,
    user_id: int | None,
    maintainer: bool,
    repos: Collection[str],
) -> None:
    """Store a post of findings by `actor`, who has the account `user_id`. For the others, and what
    it raises, see `check`."""
    with store.write(db):
        who = {"user_id": user_id, "maintainer": maintainer, "repos": repos}
        run, texts = check(db, pr, run_id, texts, **who)
        at = store.ts(now)
        _insert(db, run, actor, at, texts)
        new = {"run": run_id, "findings": sorted(texts)}
        if edited := sorted(n for n, text in texts.items() if text is not None):
            new["edited"] = edited
        reason = None if maintainer else f"account {user_id}"
        audit(db, at, actor, "post", f"{pr['repo']}#{pr['number']}", None, new, reason)


def automatic(db: sqlite3.Connection, pr: sqlite3.Row) -> bool:
    """Whether the bot posts the findings on a PR by itself: the choice of its author, or
    `auto_reviews`. Never for a bot, or for an author with no known account."""
    if pr["author_class"] == "bot" or pr["author_id"] is None:
        return False
    on = choice(db, pr["author_id"])
    return assigner.settings(db)["auto_reviews"] == 1 if on is None else on


def forget(db: sqlite3.Connection, ids: list[int]) -> None:
    """Delete posts that are not on GitHub, so that a later run can post their findings."""
    rows = [(i,) for i in ids]
    db.executemany("DELETE FROM post_finding WHERE post_id = ?", rows)
    db.executemany("DELETE FROM post WHERE id = ?", rows)


def run_ended(db: sqlite3.Connection, run_id: int, earlier: dict[str, bool], write: bool) -> None:
    """Take over the answers of an `ok` run, and queue its automatic post. The caller has the
    transaction in which the run ends.

    `earlier` has whether each earlier finding is gone (fixed, or withdrawn as wrong), by its
    origin. `write` is whether there is a GitHub App. The post has the findings with no post of the
    same problem. A `prompt` run queues none: else each change of the prompt posts on all open PRs.
    """
    run = db.execute(f"SELECT *, {store.PUBLIC} FROM run WHERE id = ?", (run_id,)).fetchone()
    if not is_public(run):
        return
    key = (run["repo"], run["number"])
    db.executemany(
        "UPDATE post_finding SET state = ? WHERE origin = ? AND state != 'done'"
        " AND post_id IN (SELECT id FROM post WHERE repo = ? AND number = ?)",
        [("fixed" if gone else "open", origin, *key) for origin, gone in earlier.items()],
    )
    # Only the findings of the newest run can go out.
    waiting = "SELECT id FROM post WHERE repo = ? AND number = ? AND actor IS NULL"
    waiting += " AND status = 'waiting'"
    forget(db, [r["id"] for r in db.execute(waiting, key).fetchall()])
    pr = db.execute("SELECT * FROM pr WHERE repo = ? AND number = ?", key).fetchone()
    current = store.classification(db, *key)
    if not write or run["trigger"] == "prompt" or run["head_sha"] != pr["head_sha"]:
        return
    if obstacle(pr, current, run_id):
        return
    if (new := [n for n, post in enumerate(posts(db, run)) if post is None]) and automatic(db, pr):
        _insert(db, run, None, store.ts(store.now()), dict.fromkeys(new))


def choice(db: sqlite3.Connection, user_id: int) -> bool | None:
    """Return the choice of an account for the automatic posts, or None if it made none."""
    row = db.execute("SELECT auto_reviews FROM author WHERE id = ?", (user_id,)).fetchone()
    return None if row is None else bool(row["auto_reviews"])


def set_choice(
    db: sqlite3.Connection, user_id: int, login: str, value: bool | None, actor: str, own: bool
) -> None:
    """Store the choice of the account `user_id`, or delete it if `value` is None. `own` is whether
    `actor` is not a maintainer. With no change, write nothing."""
    with store.write(db):
        old = choice(db, user_id)
        if old == value:
            return
        db.execute("DELETE FROM author WHERE id = ?", (user_id,))
        if value is not None:
            db.execute("INSERT INTO author (id, auto_reviews) VALUES (?, ?)", (user_id, value))
        at, reason = store.ts(store.now()), f"account {user_id}"
        audit(db, at, actor, "author", login, old, value, reason if own else None)
