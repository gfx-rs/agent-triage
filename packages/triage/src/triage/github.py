"""The GitHub client of the overseer, its GitHub reads, and `Writer`, which has its GitHub writes.

The tools do not get this module. Each query is fixed: GitHub data goes only into its variables.
"""

import contextlib
import logging
import os
import re
import sqlite3
import subprocess
from collections.abc import Callable

import httpx

from triage_mcp.github import URL, GraphQLError, RateLimited, ReadClient, data

from . import activity, assigner, claude
from .config import label_key
from .github_app import API, AppError

log = logging.getLogger(__name__)

# The HTTP status codes of GitHub that stop a poll: they are not of one PR.
STOP_STATUS = {401, 403, 429}
# The name of the check run of a PR.
CHECK_NAME = "wgpu triage"
# The color of a new label, which is the one that GitHub gives. Maintainers can change it there.
LABEL_COLOR = "ededed"

# The conversation of a PR, as `document.conversation` reads it.
CONVERSATION = """
reviews(last: 100) { totalCount nodes {
  author { login __typename } state body submittedAt
} }
comments(last: 100) { totalCount nodes {
  author { login __typename } body createdAt isMinimized
} }
reviewThreads(last: 100) { totalCount nodes {
  isResolved isOutdated path line originalLine
  comments(first: 30) { totalCount nodes {
    author { login __typename } body createdAt isMinimized
  } }
} }
"""

# One page of the checks of a commit, in `contexts`.
CHECK_PAGE = """
  pageInfo { hasNextPage endCursor }
  nodes {
    __typename
    ... on CheckRun { name status conclusion databaseId checkSuite { app { slug } } }
    ... on StatusContext { context state }
  }
"""

PR = (
    """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    id number title url state isDraft createdAt
    author { login __typename }
    baseRefName headRefOid body
    labels(first: 100) { nodes { name } }
    closingIssuesReferences(first: 10) { nodes { number repository { nameWithOwner } } }
    commits(last: 1) { nodes { commit { oid statusCheckRollup { state contexts(first: 100) {
"""
    + CHECK_PAGE
    + "} } } } }"
    + CONVERSATION
    + "} } }"
)

# The next page of the checks of the PR head, after the first page of `PR`.
CHECKS = (
    """
query($owner: String!, $name: String!, $number: Int!, $after: String!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    commits(last: 1) { nodes { commit { oid statusCheckRollup {
      contexts(first: 100, after: $after) {
"""
    + CHECK_PAGE
    + "} } } } } } } }"
)

# The open PRs of a repository.
OPEN_PRS = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { id number isDraft updatedAt }
    }
  }
}
"""

# The labels of a repository.
LABELS = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    labels(first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { id name color description }
    }
  }
}
"""

# One page of the changed files of a PR, in `files`.
FILE_PAGE = "pageInfo { hasNextPage endCursor } nodes { path additions deletions }"

# The label changes of a PR, as `own_labels` and `removed_labels` read them.
LABEL_EVENTS = """
    labeled: timelineItems(itemTypes: [LABELED_EVENT], last: 100) { nodes {
      ... on LabeledEvent { createdAt actor { login __typename } label { name } }
    } }
    unlabeled: timelineItems(itemTypes: [UNLABELED_EVENT], last: 100) { nodes {
      ... on UnlabeledEvent { createdAt actor { login __typename } label { name } }
    } }
"""

# The facts of a PR. See DESIGN.md, "PR facts".
FACT_FIELDS = (
    """
    id number title url state isDraft createdAt updatedAt
    author { login __typename ... on User { databaseId } }
    headRefOid baseRefName
    commits(last: 1) { nodes { commit { committedDate } } }
    labels(first: 100) { nodes { name } }
    assignees(first: 100) { nodes { login } }
    reviewRequests(first: 100) { nodes { requestedReviewer { ... on User { login } } } }
    reviews(last: 100) { nodes {
      author { login __typename } state submittedAt body commit { oid }
      comments(first: 20) { nodes { replyTo { id } } }
    } }
    """
    + LABEL_EVENTS
    + """
    assigned: timelineItems(itemTypes: [ASSIGNED_EVENT], last: 100) { nodes {
      ... on AssignedEvent {
        createdAt actor { login __typename } assignee { ... on User { login } }
      }
    } }
    requested: timelineItems(itemTypes: [REVIEW_REQUESTED_EVENT], last: 100) { nodes {
      ... on ReviewRequestedEvent {
        createdAt actor { login __typename }
        requestedReviewer { __typename ... on User { login } }
      }
    } }
    ready: timelineItems(itemTypes: [READY_FOR_REVIEW_EVENT], last: 1) { nodes {
      ... on ReadyForReviewEvent { createdAt }
    } }
    files(first: 100) { """
    + FILE_PAGE
    + "}"
)

# The facts of one PR.
FACTS = (
    """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {"""
    + FACT_FIELDS
    + "} } }"
)

# The most PRs of one `FACTS_BY_ID` request.
FACTS_BATCH = 25

# The facts of at most `FACTS_BATCH` PRs, by node id.
FACTS_BY_ID = (
    "query($ids: [ID!]!) { nodes(ids: $ids) { ... on PullRequest {" + FACT_FIELDS + "} } }"
)

# The next page of the changed files of a PR, after the first page of `FACTS`.
FILES = (
    """
query($owner: String!, $name: String!, $number: Int!, $after: String!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    files(first: 100, after: $after) { """
    + FILE_PAGE
    + "} } } }"
)

STATE = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) { state } }
}
"""

# The assignees and the requested reviewers of a PR, and who set them.
PEOPLE = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    state isDraft
    assignees(first: 100) { nodes { login } }
    reviewRequests(first: 100) { nodes { requestedReviewer { ... on User { login } } } }
    assigned: timelineItems(itemTypes: [ASSIGNED_EVENT], last: 100) { nodes {
      ... on AssignedEvent { actor { __typename } user: assignee { ... on User { login } } }
    } }
    requested: timelineItems(itemTypes: [REVIEW_REQUESTED_EVENT], last: 100) { nodes {
      ... on ReviewRequestedEvent {
        actor { __typename } user: requestedReviewer { ... on User { login } }
      }
    } }
  } }
}
"""

# The comments of a review.
REVIEW_COMMENTS = """
query($id: ID!) {
  node(id: $id) { ... on PullRequestReview {
    comments(first: 100) { nodes { id url path body } }
  } }
}
"""

# The most PRs of one `STATES` request: the limit of `nodes`.
STATE_BATCH = 100

# The states of at most `STATE_BATCH` PRs, by node id.
STATES = "query($ids: [ID!]!) { nodes(ids: $ids) { ... on PullRequest { state } } }"

# The most authors of one `COUNTS` request.
COUNT_BATCH = 20

# The search `q<i>` gives the count `c<i>` if `u<i>` is true. The text depends on no data.
COUNTS = (
    "query("
    + ", ".join(f'$q{i}: String = "", $u{i}: Boolean = false' for i in range(COUNT_BATCH))
    + ") { "
    + " ".join(
        f"c{i}: search(query: $q{i}, type: ISSUE, first: 1) @include(if: $u{i}) {{ issueCount }}"
        for i in range(COUNT_BATCH)
    )
    + " }"
)

# Keeps the rate limit of each response.
LIMIT_HOOK = {"response": [lambda response: activity.note_limit(response.headers)]}

VIEWER = "query { viewer { login } }"

# The fields of one issue or PR of `referenced`.
REFERENCE_FIELDS = (
    "__typename ... on Issue { title issueState: state }"
    " ... on PullRequest { title prState: state isDraft }"
)


def token() -> str:
    """Return the token from `GH_TOKEN`, `GITHUB_TOKEN`, or `gh auth token`."""
    for var in ("GH_TOKEN", "GITHUB_TOKEN"):
        if value := os.environ.get(var):
            return value
    try:
        out = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, check=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise SystemExit(f"no GitHub token: set GH_TOKEN or log in with gh ({e})") from e
    return out.stdout.strip()


def stops(error: Exception) -> bool:
    """True if `error` stops the poll: a network error, auth, a rate limit or a missing program."""
    if isinstance(error, httpx.TransportError | RateLimited | AppError | FileNotFoundError):
        return True
    # A 5xx can be of one PR: GitHub can time out on a PR with a very long conversation.
    return isinstance(error, httpx.HTTPStatusError) and error.response.status_code in STOP_STATUS


@contextlib.contextmanager
def of_one_pr(slug: str, number: int, what: str):
    """Log an error of the block that `stops` does not match as a failed `what` of one PR.

    Yield a list. After a logged error, the list holds the error.
    """
    errors = []
    try:
        yield errors
    except Exception as e:
        if stops(e):
            raise
        log.warning("%s#%d: %s failed: %r", slug, number, what, e)
        errors.append(e)


class Client(ReadClient):
    """A `ReadClient` that calls `token` for each request. Threads can share it."""

    def __init__(self, token: Callable[[], str]):
        super().__init__("")
        self.http.auth = _sign(token)
        self.http.event_hooks = LIMIT_HOOK

    def run(self, query: str, **variables) -> dict:
        """Run a query and return its `data`. Raise `claude.Stopped` if `claude.STOP` is set, so
        that a refresh stops at its next read."""
        if claude.STOP.is_set():
            raise claude.Stopped
        return super().run(query, **variables)


def _sign(token: Callable[[], str]):
    """An `httpx` auth that calls `token` for each request."""

    def sign(request: httpx.Request) -> httpx.Request:
        request.headers["Authorization"] = f"bearer {token()}"
        return request

    return sign


class Writer:
    """The GitHub writes. It is the only holder of the token that can write.

    Each write has a setting of the database, or the switch of a reviewer. While it is 0, the write
    raises and asks for no token.
    """

    # For each kind of `assigner.Change`: the path, the key of the body and the key of the answer.
    PERSON = {
        "assignee": ("issues/{}/assignees", "assignees", "assignees"),
        "review_request": ("pulls/{}/requested_reviewers", "reviewers", "requested_reviewers"),
    }

    def __init__(self, token: Callable[[], str] | None):
        """`token` gives the token that can write, or is None with no GitHub App: no write is on."""
        self.token = token
        self.http = httpx.Client(
            headers={"User-Agent": "triage-harness"}, timeout=60, event_hooks=LIMIT_HOOK
        )

    def on(self, db: sqlite3.Connection, setting: str) -> bool:
        """True if there is a GitHub App and `setting` is 1."""
        return self.token is not None and assigner.settings(db)[setting] == 1

    def add_labels(
        self, db: sqlite3.Connection, client: Client, slug: str, pr_id: str, new: dict[str, str]
    ) -> None:
        """Add the labels `new`, each with its description, to the PR. Create each one that the
        repository does not have, by `label_key`. The setting is `write_labels`."""
        if not new:
            return
        has = {label_key(x["name"]): x["id"] for x in labels(client, slug)}
        ids = [
            has.get(label_key(label)) or self.create_label(db, "write_labels", slug, label, text)
            for label, text in new.items()
        ]
        self._run(
            db,
            "write_labels",
            "mutation($id: ID!, $labels: [ID!]!) {"
            " addLabelsToLabelable(input: { labelableId: $id, labelIds: $labels }) {"
            " clientMutationId } }",
            id=pr_id,
            labels=ids,
        )

    def remove_labels(self, db: sqlite3.Connection, pr_id: str, ids: list[str]) -> None:
        """Remove the labels with these node ids from the PR. The setting is `write_labels`."""
        if ids:
            self._run(
                db,
                "write_labels",
                "mutation($id: ID!, $labels: [ID!]!) {"
                " removeLabelsFromLabelable(input: { labelableId: $id, labelIds: $labels }) {"
                " clientMutationId } }",
                id=pr_id,
                labels=ids,
            )

    def create_label(
        self, db: sqlite3.Connection, setting: str, slug: str, label: str, description: str
    ) -> str:
        """Create a label in a repository, and return its node id. `setting` is the setting of the
        write that needs the label."""
        self._need(db, setting)
        resp = self.http.post(
            f"{API}/repos/{slug}/labels",
            json={"name": label, "description": description, "color": LABEL_COLOR},
            auth=_sign(self.token),
        )
        resp.raise_for_status()
        log.info("%s: label %s created", slug, label)
        return resp.json()["node_id"]

    def describe_label(self, db: sqlite3.Connection, label_id: str, description: str) -> None:
        """Set the description of a label of a repository. The setting is
        `write_label_descriptions`."""
        self._run(
            db,
            "write_label_descriptions",
            "mutation($id: ID!, $description: String!) {"
            " updateLabel(input: { id: $id, description: $description }) { clientMutationId } }",
            id=label_id,
            description=description,
        )

    def set_person(self, db: sqlite3.Connection, change: assigner.Change) -> bool:
        """Add or remove an assignee or a review request. Return False if GitHub refused it: with a
        422, or with an answer that does not show the change. The switch is `apply_to_github` of
        the reviewer."""
        login = change.reviewer
        if self.token is None or not assigner.applies_to_github(db, login):
            raise RuntimeError(f"apply_to_github of {login} is off")
        path, key, found = self.PERSON[change.kind]
        # Do not try the request again: it can be done on GitHub.
        resp = self.http.request(
            "POST" if change.add else "DELETE",
            f"{API}/repos/{change.repo}/{path.format(change.number)}",
            json={key: [login]},
            auth=_sign(self.token),
        )
        if resp.status_code == 422:
            return False
        resp.raise_for_status()
        there = login.lower() in {user["login"].lower() for user in resp.json()[found]}
        return there == change.add

    def set_check(
        self, db: sqlite3.Connection, slug: str, head: str, check: int | None, line: str, url: str
    ) -> int:
        """Show `line`, with a link to `url`, as a neutral check run of the commit `head`.

        `check` is the ID of the check run to change, or None for a new one. Return the ID. The
        setting is `write_checks`.
        """
        self._need(db, "write_checks")
        body = {
            "status": "completed",
            "conclusion": "neutral",
            "details_url": url,
            "output": {
                "title": line,
                "summary": f"[See the full review and the queue state]({url}). This check never"
                " fails and does not block a merge.",
            },
        }
        path = f"{API}/repos/{slug}/check-runs"
        if check is None:
            method, body = "POST", body | {"name": CHECK_NAME, "head_sha": head}
        else:
            method, path = "PATCH", f"{path}/{check}"
        resp = self.http.request(method, path, json=body, auth=_sign(self.token))
        resp.raise_for_status()
        return resp.json()["id"]

    def post_review(
        self,
        db: sqlite3.Connection,
        slug: str,
        number: int,
        head: str | None,
        body: str,
        comments: list[dict],
    ) -> dict | None:
        """Post one review of the commit `head`, or of the head of the PR if it is None. It
        approves and refuses nothing. Return its answer, or None if GitHub refused it with a 422.
        It has no setting."""
        self._need(db, None)
        review = {"event": "COMMENT", "body": body, "comments": comments}
        if head:
            review["commit_id"] = head
        # Do not try the request again: it can be done on GitHub.
        resp = self.http.post(
            f"{API}/repos/{slug}/pulls/{number}/reviews", json=review, auth=_sign(self.token)
        )
        if resp.status_code == 422:
            # It has the fields `message` and `errors`.
            log.warning("%s#%d: GitHub refused a review: %r", slug, number, resp.text[:1000])
            return None
        resp.raise_for_status()
        return resp.json()

    def resolve_comment(self, db: sqlite3.Connection, comment_id: str) -> None:
        """Hide a comment of the bot as resolved. It has no setting."""
        # `resolveReviewThread` needs the permission to write the code of the repository.
        self._run(
            db,
            None,
            "mutation($id: ID!) {"
            " minimizeComment(input: { subjectId: $id, classifier: RESOLVED }) {"
            " clientMutationId } }",
            id=comment_id,
        )

    def _need(self, db: sqlite3.Connection, setting: str | None) -> None:
        """Raise `RuntimeError` if there is no GitHub App, or if `setting` is off."""
        if setting and not self.on(db, setting):
            raise RuntimeError(f"{setting} is off")
        if self.token is None:
            raise RuntimeError("there is no GitHub App")

    def _run(self, db: sqlite3.Connection, setting: str | None, mutation: str, **variables) -> None:
        self._need(db, setting)
        body = {"query": mutation, "variables": variables}
        # Do not try a mutation again: it can be done on GitHub.
        data(self.http.post(URL, json=body, auth=_sign(self.token)))


def pull_request(client: Client, slug: str, number: int) -> dict | None:
    """Return the PR, with each page of the checks of its head, or None if it does not exist."""
    owner, name = slug.split("/")
    pr = client.run(PR, owner=owner, name=name, number=number)["repository"]["pullRequest"]
    commits = pr["commits"]["nodes"] if pr else []
    checks = commits[0]["commit"]["statusCheckRollup"] if commits else None
    while checks and checks["contexts"]["pageInfo"]["hasNextPage"]:
        after = checks["contexts"]["pageInfo"]["endCursor"]
        answer = client.run(CHECKS, owner=owner, name=name, number=number, after=after)
        commit = answer["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]
        if commit["oid"] != commits[0]["commit"]["oid"]:
            raise GraphQLError("the head of the PR changed during the read of its checks")
        page = commit["statusCheckRollup"]["contexts"]
        checks["contexts"] = page | {"nodes": checks["contexts"]["nodes"] + page["nodes"]}
    return pr


def rollup(pr: dict) -> dict | None:
    """Return the check rollup of the PR head, or None if GitHub has none for that commit."""
    commits = pr["commits"]["nodes"]
    commit = commits[0]["commit"] if commits else None
    return commit["statusCheckRollup"] if commit and commit["oid"] == pr["headRefOid"] else None


def open_prs(client: Client, slug: str) -> list[dict]:
    """Return `{number, isDraft, updatedAt}` of each open PR."""
    owner, name = slug.split("/")
    out, after = [], None
    while True:
        page = client.run(OPEN_PRS, owner=owner, name=name, after=after)
        page = page["repository"]["pullRequests"]
        out += page["nodes"]
        activity.advance(len(page["nodes"]))
        if not page["pageInfo"]["hasNextPage"]:
            return out
        after = page["pageInfo"]["endCursor"]


def labels(client: Client, slug: str) -> list[dict]:
    """Return `{id, name, color, description}` of each label of a repository."""
    owner, name = slug.split("/")
    out, after = [], None
    while True:
        page = client.run(LABELS, owner=owner, name=name, after=after)["repository"]["labels"]
        out += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return out
        after = page["pageInfo"]["endCursor"]


def _all_files(client: Client, slug: str, pr: dict) -> dict:
    """Add each next page of the files of the `FACTS` node `pr` to it, and return it."""
    owner, name = slug.split("/")
    files = pr["files"]
    while files and files["pageInfo"]["hasNextPage"]:
        after = files["pageInfo"]["endCursor"]
        answer = client.run(FILES, owner=owner, name=name, number=pr["number"], after=after)
        page = answer["repository"]["pullRequest"]["files"]
        files = page | {"nodes": files["nodes"] + page["nodes"]}
        pr["files"] = files
    return pr


def pr_facts(client: Client, slug: str, number: int) -> dict | None:
    """Return the `FACTS` node of a PR with each page of its files, or None if it does not exist."""
    owner, name = slug.split("/")
    pr = client.run(FACTS, owner=owner, name=name, number=number)["repository"]["pullRequest"]
    return pr and _all_files(client, slug, pr)


def prs_facts(client: Client, slug: str, ids: list[str]) -> list[dict | None]:
    """Return the `FACTS` node of each PR of `ids` with each page of its files.

    A PR that does not exist is None. `ids` has at most `FACTS_BATCH` node ids of PRs of `slug`.
    """
    nodes = client.run(FACTS_BY_ID, ids=ids)["nodes"]
    return [node and _all_files(client, slug, node) for node in nodes]


def pr_state(client: Client, slug: str, number: int) -> str:
    """Return `open`, `closed` or `merged`. A PR that does not exist is `closed`."""
    owner, name = slug.split("/")
    pr = client.run(STATE, owner=owner, name=name, number=number)["repository"]["pullRequest"]
    return pr["state"].lower() if pr else "closed"


def people(client: Client, slug: str, number: int) -> dict | None:
    """Return `{draft, assignee, review_request}` of a PR, or None if it is not open. The last two
    map each login, in lower case, to whether a person set it last, and not an app."""
    owner, name = slug.split("/")
    pr = client.run(PEOPLE, owner=owner, name=name, number=number)["repository"]["pullRequest"]
    if pr is None or pr["state"] != "OPEN":
        return None

    def by_person(users: list, events: list) -> dict[str, bool]:
        # A team and a deleted user have no login.
        last = {(e["user"] or {}).get("login", "").lower(): e["actor"] or {} for e in events if e}
        logins = [user["login"].lower() for user in users if user and "login" in user]
        return {x: last.get(x, {}).get("__typename") == "User" for x in logins}

    asked = [n["requestedReviewer"] for n in pr["reviewRequests"]["nodes"]]
    return {
        "draft": pr["isDraft"],
        "assignee": by_person(pr["assignees"]["nodes"], pr["assigned"]["nodes"]),
        "review_request": by_person(asked, pr["requested"]["nodes"]),
    }


def review_comments(client: Client, review_id: str) -> list[dict]:
    """Return `{id, url, path, body}` of each comment of a review, at most 100. A review that does
    not exist has none."""
    node = client.run(REVIEW_COMMENTS, id=review_id)["node"]
    return node["comments"]["nodes"] if node else []


def pr_states(client: Client, ids: list[str]) -> list[str]:
    """Return the `pr_state` of each PR of `ids`, at most `STATE_BATCH` node ids."""
    nodes = client.run(STATES, ids=ids)["nodes"]
    return [node["state"].lower() if node else "closed" for node in nodes]


def merged_counts(client: Client, slug: str, authors: list[str]) -> list[int | None]:
    """Return the count of merged PRs in `slug` of each author, at most `COUNT_BATCH` logins.

    A login that is not a plain login does not go into the search and has None.
    """
    if len(authors) > COUNT_BATCH:
        raise ValueError(f"more than {COUNT_BATCH} authors")
    plain = {i: a for i, a in enumerate(authors) if re.fullmatch(r"[A-Za-z0-9-]+", a)}
    if not plain:
        return [None] * len(authors)
    variables = {}
    for i, a in plain.items():
        variables |= {f"q{i}": f"repo:{slug} is:pr is:merged author:{a}", f"u{i}": True}
    found = client.run(COUNTS, **variables)
    return [found[f"c{i}"]["issueCount"] if i in plain else None for i in range(len(authors))]


def referenced(client: Client, refs: list[tuple[str, int]]) -> list[dict]:
    """Return `{repo, number, kind, state, draft, title}` of each issue or PR of `refs`, in order.

    One request reads the items of each repository. An item that does not exist is left out.
    `draft` is only on a PR.
    """
    found = {}
    for slug in dict.fromkeys(repo for repo, _ in refs):
        numbers = [n for repo, n in refs if repo == slug]
        owner, name = slug.split("/")
        aliases = " ".join(
            f"i{i}: issueOrPullRequest(number: $n{i}) {{ {REFERENCE_FIELDS} }}"
            for i in range(len(numbers))
        )
        params = "".join(f", $n{i}: Int!" for i in range(len(numbers)))
        query = (
            f"query($owner: String!, $name: String!{params}) {{"
            f" repository(owner: $owner, name: $name) {{ {aliases} }} }}"
        )
        variables = {f"n{i}": n for i, n in enumerate(numbers)}
        items = client.run(query, owner=owner, name=name, **variables)["repository"] or {}
        for i, n in enumerate(numbers):
            if node := items.get(f"i{i}"):
                found[slug, n] = node
    out = []
    for slug, n in refs:
        if (node := found.get((slug, n))) is None:
            continue
        pr = node["__typename"] == "PullRequest"
        entry = {"repo": slug, "number": n, "kind": "pr" if pr else "issue"}
        entry["state"] = (node.get("prState") or node.get("issueState")).lower()
        out.append(entry | ({"draft": node["isDraft"]} if pr else {}) | {"title": node["title"]})
    return out


def viewer(client: Client) -> str:
    """Return the login of the token."""
    return client.run(VIEWER)["viewer"]["login"]


PR_LABELS = (
    """
query($id: ID!) {
  viewer { login }
  node(id: $id) { ... on PullRequest {
    labels(first: 100) { nodes { id name } }"""
    + LABEL_EVENTS
    + "} } }"
)


def is_app(actor: dict | None, viewer: str) -> bool:
    """True if the actor of an event is the app whose login is `viewer`."""
    # An event names an app without the suffix.
    app = {"__typename": "Bot", "login": viewer.removesuffix("[bot]")}
    return actor is not None and app.items() <= actor.items()


def own_labels(pr: dict, viewer: str) -> set[str]:
    """Return the labels of a PR with the `LABEL_EVENTS` that the app `viewer` added last."""
    last = {e["label"]["name"]: e["actor"] for e in pr["labeled"]["nodes"] if e}
    return {name for name, actor in last.items() if is_app(actor, viewer)}


def removed_labels(pr: dict, viewer: str) -> list[dict]:
    """Return `{name, at}` of the last removal of each label of a PR with the `LABEL_EVENTS`, if
    the app `viewer` did not make it."""
    last = {e["label"]["name"]: e for e in pr["unlabeled"]["nodes"] if e}
    return [
        {"name": name, "at": e["createdAt"]}
        for name, e in last.items()
        if not is_app(e["actor"], viewer)
    ]


def pr_labels(client: Client, pr_id: str) -> tuple[list[dict], list[dict]]:
    """Return `{id, name, own}` of each label of the PR, at most 100, and its `removed_labels`."""
    answer = client.run(PR_LABELS, id=pr_id)
    if not (node := answer["node"]):
        return [], []
    viewer = answer["viewer"]["login"]
    own = own_labels(node, viewer)
    current = [x | {"own": x["name"] in own} for x in node["labels"]["nodes"]]
    return current, removed_labels(node, viewer)
