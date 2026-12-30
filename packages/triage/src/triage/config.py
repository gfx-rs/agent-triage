"""Loading of `config/triage.toml`. See DESIGN.md, "Config"."""

import functools
import tomllib
import zoneinfo
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

# The values of `Tag.field`. Each is on exactly one tag of each repository, less the `webgpu`
# fields in a repository with `impact`.
FIELDS = ("type.bug", "type.enhancement", "webgpu.true", "webgpu.false")
# The allowed values of `Repo.impact`.
IMPACTS = ("native",)
# The keys of `[defaults]`: the start values of the settings.
SETTINGS = (
    "queue_limit",
    "dispatch_hour",
    "expire_days",
    "new_commits_days",
    "share_maintainer",
    "share_webgpu_bug",
    "share_native_bug",
    "share_webgpu_enhancement",
    "share_native_enhancement",
    "size_half",
    "size_floor",
    "author_floor",
    "author_half",
    "concurrency_half",
    "wait_days",
    "wait_cap",
    "max_session_percent",
    "max_weekly_percent",
    "max_runs_per_day",
    "prompt_runs_per_day",
    "prompt_paused",
    "max_concurrent_runs",
    "retriage_hours",
    "relabel_hours",
    "write_labels",
    "write_label_descriptions",
    "write_checks",
    "write_reviews",
    "auto_reviews",
)
# The settings of the model runs. A change of one starts a poll.
RUN_SETTINGS = (
    "max_session_percent",
    "max_weekly_percent",
    "max_runs_per_day",
    "prompt_runs_per_day",
    "max_concurrent_runs",
    "retriage_hours",
)
# The settings of the GitHub writes that go on only after a look at their changes.
WRITE_SETTINGS = ("write_labels", "write_label_descriptions")
# The highest value of the `max_concurrent_runs` setting: the size of the pool of run threads.
MAX_CONCURRENT_RUNS = 16
# The time after a failed refresh of the docs at which the daemon tries again.
DOCS_RETRY = timedelta(days=1)
# Labels that change a CI guard or the merge. The overseer never adds them.
FORBIDDEN_LABELS = (
    "firefox: triaged",
    "changelog: released entry changed",
    "merge: rebase",
    "queue: queued",
    "queue: dequeued",
)

# The most characters of the description of a label on GitHub.
DESCRIPTION_CHARS = 100


@functools.lru_cache(maxsize=4096)
def label_key(label: str) -> str:
    """Return the form of a label for a compare: casefolded, with each run of spaces as one."""
    return " ".join(label.split()).casefold()


@dataclass
class Tag:
    """A label of the system prompt: a free tag, which the model chooses, or a field tag."""

    label: str
    description: str
    """The description for people, also on GitHub."""
    field: str | None = None
    """One of `FIELDS` for a field tag, or None for a free tag."""
    llm_description: str | None = None
    """Replaces `description` in the system prompt."""
    added_llm_description: str | None = None
    """Goes after `description` in the system prompt."""

    @property
    def group(self) -> str | None:
        """The first part of `field`, such as `type`. The tags of a group are the values of it."""
        return self.field and self.field.partition(".")[0]

    @property
    def prompt(self) -> str:
        """The description in the system prompt."""
        if self.llm_description:
            return self.llm_description
        return " ".join(filter(None, (self.description, self.added_llm_description)))


@dataclass
class PathLabel:
    """A label that the overseer adds if a changed file matches one of `paths`."""

    label: str
    paths: list[str]


@dataclass
class Pin:
    """A repository that the base branch pins in `Cargo.lock`. Its tree has the name `name`."""

    name: str
    slug: str
    package: str
    """The package of `Cargo.lock` whose version or commit is the pin."""
    tag: str
    """The tag of a version from a registry, with `{version}` for the version."""


@dataclass
class Repo:
    slug: str
    guidance: str | None = None
    """File in `config/guidance/` that goes into the system prompt."""
    bots: list[str] = field(default_factory=list)
    test_paths: list[str] = field(default_factory=list)
    generated_paths: list[str] = field(default_factory=list)
    tags: list[Tag] = field(default_factory=list)
    path_labels: list[PathLabel] = field(default_factory=list)
    pins: list[Pin] = field(default_factory=list)
    impact: str | None = None
    """The impact of each PR, one of `IMPACTS`. None: the model sets it with the `webgpu` field."""

    @property
    def free_tags(self) -> list[Tag]:
        return [t for t in self.tags if t.field is None]

    @property
    def fields(self) -> tuple[str, ...]:
        """The values of `FIELDS` that the tags of this repository must have."""
        return FIELDS[:2] if self.impact else FIELDS

    def field_tag(self, name: str) -> Tag:
        """Return the tag whose `field` is `name`, one of `FIELDS`."""
        return next(t for t in self.tags if t.field == name)

    def fields_on(self, labels: list[str]) -> set[str]:
        """Return the fields, such as `type`, that a tag in `labels` sets, by `label_key`."""
        keys = {label_key(label) for label in labels}
        return {t.group for t in self.tags if t.group and label_key(t.label) in keys}

    def field_changes(
        self, found: dict, current: list[dict], removed: list[dict], since: str
    ) -> tuple[list[str], list[str]]:
        """Return the field tags that go on a PR, and those that the bot takes off it.

        The arguments are those of `labels_to_send`. A field with no label gets the tag that the
        model selected. A label that the bot added goes if the model selected the other one now, or
        if the PR has a label of the field that is not of the bot. A field does not change while a
        removal in it is later than `since`, or with an injection verdict.
        """
        add, remove = [], []
        chosen = set() if found["withheld"] else {label_key(x) for x in found["by_model"]}
        held = self.fields_on([x["name"] for x in removed if x["at"] > since])
        for tag in self.tags:
            key = label_key(tag.label)
            if not tag.group or key not in chosen or tag.group in held:
                continue
            on = [x for x in current if tag.group in self.fields_on([x["name"]])]
            own = [x["name"] for x in on if x.get("own")]
            old = own if len(own) < len(on) else [x for x in own if label_key(x) != key]
            if len(old) == len(on):
                add.append(tag.label)
            remove += old
        return add, remove

    def labels_to_send(
        self, found: dict, current: list[dict], removed: list[dict], since: str
    ) -> tuple[list[str], list[str], list[str]]:
        """Return the labels that go on a PR, those that the bot takes off it, and those that the
        config does not allow.

        `found` is the `run.labels` of its run, `current` are the labels of the PR, with `own` true
        if the bot added it, and `removed` those that someone else removed from it. A label of `new`
        goes on if it is in neither. The config allows the tags and the path labels, never one of
        `FORBIDDEN_LABELS`. For the field tags, see `field_changes`. Labels compare by `label_key`.
        """
        allowed = {label_key(t.label): t.label for t in self.tags}
        allowed |= {label_key(p.label): p.label for p in self.path_labels}
        for label in FORBIDDEN_LABELS:
            allowed.pop(label_key(label), None)
        out = {label_key(x["name"]) for x in (*current, *removed)}
        out |= {label_key(t.label) for t in self.tags if t.field}
        send = [k for k in dict.fromkeys(map(label_key, found["new"])) if k not in out]
        add, remove = self.field_changes(found, current, removed, since)
        send += [label_key(x) for x in add]
        refused = [label for label in found["new"] if label_key(label) not in allowed]
        return [allowed[k] for k in send if k in allowed], remove, refused

    def description_changes(self, found: Iterable) -> list[tuple[Tag, Mapping | None]]:
        """Return each tag whose description on GitHub is another one.

        `found` are the labels of the repository, each with `name` and `description`. Each tag
        comes with its label of `found`, or None if the repository does not have it.
        """
        by_key = {label_key(x["name"]): x for x in found}
        pairs = [(t, by_key.get(label_key(t.label))) for t in self.tags]
        return [(t, x) for t, x in pairs if x is None or (x["description"] or "") != t.description]


@dataclass
class Reviewer:
    """A maintainer who reviews PRs."""

    login: str
    id: int = 0
    """The GitHub account ID, which the config must give. It decides the access to the web UI: after
    a rename, another user can take the old login."""
    write: bool = True
    """Whether the reviewer has write access. Without it, an approval ends the assignment, and
    the PR needs a final approval of a reviewer with write access."""
    timezone: str = "America/New_York"
    """The time zone that the assigner gives the reviewer when it creates the reviewer's row."""


@dataclass
class Web:
    """The `[web]` config of the web UI."""

    base_url: str
    github_client_id: str
    session_hours: int = 12
    login_per_ip_per_minute: int = 10
    public_per_ip_per_minute: int = 60


@dataclass(kw_only=True)
class Config:
    root: Path
    """The directory that holds `config/triage.toml`. Relative paths resolve against it."""
    repos: list[Repo]
    readable: list[str]
    """The repositories that the GitHub tools of the model can read."""
    defaults: dict[str, float]
    """The start value of each setting, by key of `SETTINGS`."""
    web: Web
    reviewers: list[Reviewer] = field(default_factory=list)
    model: str = "claude-sonnet-5-6"
    effort: str = "medium"
    max_output_tokens: int = 64000
    """`CLAUDE_CODE_MAX_OUTPUT_TOKENS` of the CLI."""
    max_thinking_tokens: int = 32000
    """`MAX_THINKING_TOKENS` of the CLI."""
    prompt_version: int = 1
    """A review from a run of a lower version is from an older prompt."""
    claude_version: str = ""
    """The version of the `claude` CLI that was tested. See `claude.check_version`."""
    hardened: bool = False
    """True in `triage work`, for a server: the tools run in `triage.sandbox`, and another
    `claude_version` is an error. Not in the file."""
    poll_minutes: int = 10
    docs_hours: int = 168
    max_failures: int = 3

    @property
    def var(self) -> Path:
        return self.root / "var"

    def repo(self, slug: str) -> Repo:
        for repo in self.repos:
            if repo.slug == slug:
                return repo
        raise SystemExit(f"unknown repository {slug!r}; known: {[r.slug for r in self.repos]}")

    def reviewer(self, login: str) -> Reviewer | None:
        """Return the `[[reviewer]]` entry of `login`, or None. Case is ignored."""
        return next((r for r in self.reviewers if r.login.casefold() == login.casefold()), None)

    def is_reviewer(self, login: str) -> bool:
        """True if `login` is in `[[reviewer]]`. Case is ignored."""
        return self.reviewer(login) is not None


def find(start: Path | None = None) -> Path:
    """Return the first `config/triage.toml` in `start` or its parents."""
    start = (start or Path.cwd()).resolve()
    for directory in [start, *start.parents]:
        if (directory / "config" / "triage.toml").is_file():
            return directory / "config" / "triage.toml"
    raise SystemExit(f"no config/triage.toml in {start} or its parents")


def _check_repo(repo: Repo) -> None:
    names = ["base", "head", "deps", *(p.name for p in repo.pins)]
    if len(set(names)) != len(names):
        raise SystemExit(f"{repo.slug}: a pin is named base, head, deps or another pin")
    tags = [label_key(t.label) for t in repo.tags]
    paths = [label_key(p.label) for p in repo.path_labels]
    if forbidden := [x for x in FORBIDDEN_LABELS if label_key(x) in tags + paths]:
        raise SystemExit(f"{repo.slug}: the label {forbidden[0]!r} is not allowed")
    if len(set(tags)) != len(tags):
        raise SystemExit(f"{repo.slug}: two tags have the same label")
    if long := [t.label for t in repo.tags if len(t.description) > DESCRIPTION_CHARS]:
        raise SystemExit(
            f"{repo.slug}: the description of {long[0]!r} is over {DESCRIPTION_CHARS} characters"
        )
    if both := [t.label for t in repo.tags if t.llm_description and t.added_llm_description]:
        raise SystemExit(
            f"{repo.slug}: {both[0]!r} has both llm_description and added_llm_description"
        )
    if {label_key(t.label) for t in repo.tags if t.field} & set(paths):
        raise SystemExit(f"{repo.slug}: a path label is the label of a field tag")
    if repo.impact not in (None, *IMPACTS):
        raise SystemExit(f"{repo.slug}: impact must be one of {IMPACTS}")
    fields = [t.field for t in repo.tags if t.field is not None]
    if sorted(fields) != sorted(repo.fields):
        raise SystemExit(f"{repo.slug}: each of {repo.fields} must be the field of exactly one tag")


def _check_reviewers(reviewers: list[Reviewer]) -> None:
    logins = [r.login.casefold() for r in reviewers]
    if len(set(logins)) != len(logins):
        raise SystemExit("two reviewers have the same login")
    for r in reviewers:
        if type(r.id) is not int or r.id < 1:
            raise SystemExit(f"reviewer {r.login}: id must be a positive integer")
        try:
            zoneinfo.ZoneInfo(r.timezone)
        except (ValueError, zoneinfo.ZoneInfoNotFoundError):
            raise SystemExit(f"reviewer {r.login}: unknown time zone {r.timezone!r}") from None
    if len({r.id for r in reviewers}) != len(reviewers):
        raise SystemExit("two reviewers have the same id")


def load(path: Path) -> Config:
    raw = tomllib.loads(path.read_text())
    repos = [
        Repo(
            slug=r["slug"],
            guidance=r.get("guidance"),
            bots=r.get("bots", []),
            test_paths=r.get("test_paths", []),
            generated_paths=r.get("generated_paths", []),
            tags=[Tag(**t) for t in r.get("tag", [])],
            path_labels=[PathLabel(p["label"], p["paths"]) for p in r.get("path_label", [])],
            pins=[Pin(**p) for p in r.get("pin", [])],
            impact=r.get("impact"),
        )
        for r in raw.get("repo", [])
    ]
    for repo in repos:
        _check_repo(repo)
    reviewers = [Reviewer(**r) for r in raw.get("reviewer", [])]
    _check_reviewers(reviewers)
    defaults = raw.get("defaults", {})
    if set(defaults) != set(SETTINGS):
        raise SystemExit(f"[defaults] must have exactly the keys {SETTINGS}")
    if "web" not in raw:
        raise SystemExit("the config has no [web] table")
    keys = (
        "model",
        "effort",
        "max_output_tokens",
        "max_thinking_tokens",
        "prompt_version",
        "claude_version",
        "poll_minutes",
        "docs_hours",
        "max_failures",
    )
    for key in ("max_output_tokens", "max_thinking_tokens", "prompt_version"):
        value = raw.get(key)
        if value is not None and (type(value) is not int or value < 1):
            raise SystemExit(f"{key} must be a positive integer")
    return Config(
        root=path.parent.parent.resolve(),
        repos=repos,
        readable=raw.get("readable", [r.slug for r in repos]),
        defaults=defaults,
        web=Web(**raw["web"]),
        reviewers=reviewers,
        **{k: raw[k] for k in keys if k in raw},
    )
