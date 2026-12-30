# agent-triage

`DESIGN.md` is the contract between the code (`packages/*/src`), the prompt and guidance
(`config/`) and the config (`config/triage.toml`). Keep them in step with it.
`README.md` is for the maintainers who use the tool. `DEVELOPMENT.md` tells how to run, change and
test it: read "Working on the code" before you change code. Keep both true.

Two words name the two kinds of values: **config** is `config/triage.toml` in the repository (a PR
changes it), and **settings** are the values in the database (the web UI changes them, and the
audit log keeps each change). Use these words in docs, UI text and comments.

The packages: `triage_mcp` (the MCP server of the model's tools) and `triage` (all other code). The
parts of `triage`: `config`, `store`, `activity` (the progress and the log of the loops),
`run_queue` (the due runs and their places), `triage.assigner` (priority, pool, dispatches,
assignments), `triage.web` (the web UI), and the overseer, which is the other modules (GitHub, the
model, the CLI, the daemon loop, the posts of findings, the push and the service). `triage serve`
runs the web UI and the loops in one process; on a server, `triage web` and `triage work` are two
(`deploy/`). The overseer uses the package `agent-docs` of the wgpu repository to fetch the specs.

## Checks

Run these at the root of the repository.

- Tests: `uv run pytest`. They use fakes and do not touch the network, GitHub or the model.
- Lint: `uv run ruff check`.
- Format: `uv run ruff format`. CI-style check: `uv run ruff format --check`.

## Rules

- The model gets read-only tools only, and only through the MCP server
  (`packages/mcp/src/triage_mcp/server.py`). Do not give it a built-in tool, a shell, a write, a
  free-form query or a path outside the trees and the doc store without a request from the user.
  Any new tool output is hostile input.
- Nothing checks out, builds or runs the code of a PR.
- The MCP server sends GraphQL only through `triage_mcp.github.ReadClient`. `triage_mcp` imports
  no other package.
- The GitHub writes are `add_labels`, `remove_labels`, `create_label`, `describe_label`,
  `set_check`, `post_review`, `resolve_comment` and `set_person` (assignees and review requests) of
  `triage.github.Writer`, the only holder of the token that can write. `set_person` has the switch
  `apply_to_github` of the reviewer, and each other one has a setting. All but `write_checks` are 0
  at the start, and the `Writer` reads them before each write. The bot removes only a label, an
  assignee or a review request that it added, and hides only its own comments. A review is always a
  `COMMENT`. All reads use `github.Client`. Do not add another write without a request from the
  user. Tests and checks must not write to GitHub.
- A new secret in the environment goes into `cli.SECRETS`, so that no child process inherits it.
- A change of a table is a new step in `store.STEPS`. Never change a step that a service has run.
- The tools of `triage work` are in a sandbox (`triage.sandbox`). A new file that they need goes into
  its list; a secret never does.
- `triage.assigner` has no network: no GitHub, no model, the database only.
- `triage.web` starts no model run, reads no PR from GitHub and gets no GitHub token: it can only
  request a run, with a `request` row, a read of the PRs, with a `refresh_request` row, and a read
  of one PR, with a `pr_event` row. It meets the loops only in the database: `service.run_watch`
  wakes them for each new `audit` row and for each run that starts or ends. Of the overseer, it
  imports only `posting` and `patch`, which have no network.
- Long work in a loop names its parts with `activity.step` and counts with `activity.advance`, so
  that the header shows its progress.
- Public pages and public API answers get PR data only through `triage.web.views.public_pr`, runs
  only through `public_run`, and queues only through `public_boards`. The injection, security and
  serious-fix fields, the raw output, and the texts of the transcript go on maintainer pages only.
  Of the transcript, only the tool calls are public: the tool, the times, the size and an error
  mark.
- Each page with data and each write has a twin in `triage.web.api.TABLE`. A field that a page shows
  goes into the schema there too.
- An account that is not a maintainer has three writes: the order of its own PRs, posts of the
  findings on them, with no text of its own, and its choice for the automatic posts. They are `USER`
  routes that compare account IDs, not logins. Do not add another one without a request from the
  user.
- Each new safety moat gets a row in DESIGN.md, "Safety moats", and a test.

## Web UI

The UI does not explain itself. Its readers know GitHub and the wgpu review process. Use the terms of
GitHub, and show state through structure. No intro text, legends or "how this works" sections. If
something needs a sentence to be understood, change the design.
