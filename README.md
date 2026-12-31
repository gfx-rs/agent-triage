# agent-triage

This tool helps the maintainers of [wgpu](https://github.com/gfx-rs/wgpu) and
[wgpu-native](https://github.com/gfx-rs/wgpu-native) review PRs. When your PR is ready for review,
Claude, an AI model, reviews the code and sorts the PR: bug or enhancement, WebGPU or native, and
which labels fit. Later, the tool gives the PR to a maintainer, who does the real review on GitHub.
The check "wgpu triage" on the PR says whose turn it is and what Claude found, or the position of
the PR in the queue for Claude's review with a rough time to its start. It is always gray and never
blocks a merge. When you have answered a review, re-request it on GitHub: that puts your PR back in
the queue of the reviewer. If you have many open PRs, log in with GitHub and put them in the order
in which you want their reviews: the first one gets the best chance, and a new PR goes to the
bottom. Each PR has a public page with Claude's findings, the labels, the priority and the
reviewers, and a link to the prompt and the input of the review. If posts are on, press **Post to
GitHub** there to put findings on your PR as review comments. Under your name in the header, you
choose if the bot posts the findings of each new review by itself. Claude can be wrong, and it
cannot approve, close or merge a PR. A few results, such as a possible security problem, are only
for maintainers.

The rest of this page is for the maintainers. The tool calls you a reviewer. To start, log in with
GitHub, press your name in the header and uncheck **Paused**. To run or change the tool, see
[DEVELOPMENT.md](DEVELOPMENT.md).

## How Claude reviews a PR

![Claude reviews a PR. The findings go to a public page, the labels to GitHub, and the category to the pool.](docs/review.svg)

Claude reviews each open PR that is not a draft. After a push it reviews the PR again, by default at
most once in 24 hours. It reads the diff, the code around it, related issues and PRs, CI logs and
the specs. After its first review, the PR can enter the **pool**: the PRs that wait for a reviewer.

- **Blocking**: Claude thinks that the PR must not merge until this is fixed.
- **Outdated**: the review is of an older commit. Press **Triage now** on the PR page to ask for
  another one.
- **Runs held**, in the header: a usage limit is reached, so Claude's reviews wait.
- **Prompt backlog**, at **Service**: after a change of Claude's instructions, the open PRs get a new
  review in the background, with a limit for each day. The old review stays until then. Press
  **Pause** to stop this.
- **Claude login ends**, or **ended**, in the header: at that time, Claude's reviews stop. The person
  who runs the server must [log in again](deploy/README.md#a-claude-login-that-ends).

### Findings on GitHub

The bot can post findings as a review on the PR.

- **Post to GitHub**, on the PR page, posts the findings that you select, and shows the text of the
  review first. A maintainer can do this on each PR and edit the comments. An author can do it on
  their own PRs, with no edits. The review names who posted it.
- **Automatic reviews on PRs**, on the page of a contributor and on the settings page of a reviewer,
  is the choice of each author: on, off or the default. With it, the bot posts the findings of each
  new review that are not on the PR yet, but not those of a review for the **Prompt backlog**. The
  default is **Automatic by default** in the settings of the tool: off at the start.
- A comment is on the lines of the finding, with a suggested change if Claude has one. The end of it
  says **Major** or **Minor**, and the confidence. Major is **Blocking** on this site: on GitHub, no
  finding of the bot blocks a PR.
- The first review on a PR tells the author what to do with the findings, and when the next review by
  Claude comes: after a push, at most once every 24 hours.
- When a later review by Claude says that a finding is fixed or was wrong, the bot hides its comment
  as resolved.
- A review of the bot never approves a PR or requests changes, and does not count as a review of a
  person.

## How a PR moves

![The states of a PR: pool, review requested, waiting for author, approved. The arrows are the actions that move it between them.](docs/allocation.svg)

You review on GitHub, as always. Your open pages with an "updated" time follow a few
seconds later. If one does not, press **Refresh**.

### A PR is in your queue

**My queue** has 3 slots by default. A PR that waits for your review uses one.

| What you do                   | Where the PR goes         | What brings it back to you                                |
| ----------------------------- | ------------------------- | --------------------------------------------------------- |
| **Request changes** on GitHub | Waiting for author        | A re-request, or new commits after 14 days                |
| **Comment** on GitHub         | Waiting for author        | A re-request                                              |
| **Approve** on GitHub         | Approved                  | A re-request                                              |
| **Return**                    | The pool                  | A later pick from the pool                                |
| **Return and block**          | The pool, but not for you | **Assign**, **Reassign**, or **Unblock** and a later pick |
| **Reassign**                  | The reviewer you select   | **Reassign**, or a later pick from the pool               |
| Nothing for 21 days           | The pool                  | A later pick from the pool                                |

A re-request is a review request on GitHub that a person makes for you, not for a team. The 14 and
the 21 days are defaults: "Days before new commits count" and "Days to take back" in the settings.

- New commits bring a PR back only after **Request changes**, not after a comment or an approval. A
  later comment cancels neither your approval nor your request for changes.
- The 14 days count from your last review or the date of the newest commit, whichever is later, so
  each commit starts them again. The badge **New commits** shows at once.
- Each review that you submit on GitHub counts, even a single comment on a line of the diff. A
  comment in the conversation or a reply in a thread does not.
- A PR that comes back is under **Re-review** and uses a slot, even if your queue is full.
- The 21 days start when you get the PR, when it comes back, or when it leaves draft. In the last 7
  days, your queue shows when it expires. A PR that a person gave you, with **Assign** or as an
  assignee on GitHub, does not expire.
- PRs under **Waiting for author**, **Approved** and **Draft** use no slot, but they stay yours
  until they close. If you are done with one, press **Return**. It enters the pool only when it
  needs a reviewer again.
- Without write access, your approval takes the PR out of your queue. It goes to **Needs final
  approval** on the **Queues** page. A re-request brings it back to you.
- **Unblock**, on the PR page, ends the block of **Return and block**.
- If you approved the PR or requested changes before you get it with **Assign**, **Reassign** or on
  GitHub, that review counts: the PR is under **Approved** or **Waiting for author**. Without write
  access, you do not get a PR that you approved.
- An earlier comment counts only if you assign the PR to yourself and it has no newer commits.

If another maintainer with write access reviews a PR in your queue before you do, it is in both
queues. In yours, it is under **Reviewed by someone else**, where it uses no slot and does not
expire. If nobody presses a button, it stays in both queues.

- **Leave to**, in both queues, takes the PR out of that queue only. It replaces **Return** and
  **Return and block** while another maintainer with write access has the PR too.
- **Keep**, in your queue, is for a PR that you still want to review. It uses a slot again, and the
  21 days start again.

### How a PR gets to you

- **Refill.** On your refill days, the tool fills your free slots from the pool. The default time is
  03:00 in your time zone, or later if Claude is still reviewing PRs.
- **Fill** does the same at once. **One more** gives you one PR, even if your queue is full.
- **Assign**, on the page of a PR with no reviewer, gives it to you or to the reviewer you select.

The pool never gives you your own PR, or one that you are blocked from. The tool sends no messages,
so look at your queue, or turn on **Apply assignments to GitHub** to get a review request there.

### Why you got this one

For each pick, the tool first takes a category at random. By default, half of the picks are PRs by
maintainers, a third are bugs and a sixth are enhancements. Bugs and enhancements are split evenly
between WebGPU and native. A category with no PR in the pool is left out. Then the tool takes a PR
of that category at random. The chance of a PR is its **weight**, which is higher if:

- the PR changes few source lines;
- the author has many merged PRs;
- the PR is high in the order of its author, by default the oldest first;
- the PR has been ready for review for a long time.

A PR that a reviewer without write access approved has no reviewer until someone with write access
gets it. It waits under **Needs final approval** on the **Queues** page. Press **Take** there, or let
the next refill of a reviewer with write access pick it: it goes before all others.

The PR page shows the weight under **Priority**. The link next to your name shows the **dispatch**:
the picks that the tool made for you, and the whole pool at that time. If you do not know why a PR
came back, look at **History**.

The labels of a PR on GitHub decide its category, if its author is not a maintainer:

- `type: bug` or `type: enhancement` (`bug` or `enhancement` in wgpu-native).
- `impact: webgpu impls` or `impact: native` (not in wgpu-native, where each PR is native).

If Claude is wrong, change the label. With both labels of a pair, bug and WebGPU win. If a PR has no
label of a pair, Claude's classification counts.

While a maintainer has label writing turned on, the bot sets these labels:

- It adds the label that Claude selects to each PR that has none of the pair.
- If a later review selects the other one, the bot replaces its own label.
- If you set the other label, yours stays and the bot removes its own.
- If you remove a label and set no other one, Claude's label comes back after 24 hours.

## Search

The filter of each table takes words and the qualifiers of GitHub, such as
`label:"backend: vulkan" -author:kpreid`. A minus excludes. A number finds that PR or that ID only:
put it in quotes to find it in the text. The URL holds the search, so you can share it.

- **PRs**: `category:`, `author:`, `label:`, `review:`, `reviewer:`, `assignee:`, `repo:`, `pr:` and
  `is:draft`.
- **Audit**: `id:`, `actor:`, `kind:`, `reviewer:` and `pr:`. The table has the newest 500 rows of
  what contributors can do too (`order`, `post` and `author`) and the newest 500 other rows. For an
  older one, type its ID and press Enter. This also works for **Runs** and **Dispatches**.

## Your settings

Press your name in the header.

| Setting                         | What it does                                                                                                   |
| ------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| **Queue limit**                 | The number of slots. A lower limit takes no PR away.                                                           |
| **Time zone**                   | The time zone of your refills.                                                                                 |
| **Refill**                      | Every day, Monday to Friday, Monday and Thursday, Monday, or never.                                            |
| **Paused**                      | On at the start. No refills, and nobody else can press **Fill** for you.                                       |
| **Inherit assignments**         | Off at the start. A PR that a person assigns to you on GitHub goes into your queue, even if it is full.        |
| **Apply assignments to GitHub** | Off at the start. The bot of the tool makes you an assignee of the PRs in your queue and requests your review. |

To get fewer PRs, lower the queue limit or select fewer refill days. For a holiday, use **Paused**.
Your PRs still expire and come back in that time, and others can still assign one to you.

To give up a PR, press **Return**. If you only remove yourself on GitHub, the PR stays in your
queue, except for a PR from **Inherit assignments**.

With **Inherit assignments** on, an assignment on GitHub is the same as **Assign**, for one or more
reviewers. With **Apply assignments to GitHub** on too, the tool removes you as an assignee when you
give up the PR, also if a person made you one. To get the PR again, assign it again.

For a front end of your own, make an **API token** there. It can read and do what you can. The link
**API** at the end of each page has the documentation.

The name of an author goes to the page of their PRs, where you can change their order too. The order
has no effect on the PRs of maintainers and bots.

You can also act on the queues of others, and change their settings (**Queues**, then **Reviewers**)
and those of the tool (**Service**, then **Settings**). The audit log shows who changed what.

## What Claude and the tool can do

Claude can only read. It cannot run the code of a PR, write to GitHub, choose a reviewer or see the
queues. It decides if a PR is a bug or an enhancement, WebGPU or native, and most labels.

The text of a PR can try to steer Claude, so check a finding before you rely on it. If Claude sees
such an attempt, its review is not public, but the PR can still enter the pool. **Needs a look**
lists these PRs, and those that Claude failed to review.

The tool writes to GitHub as a bot, never in your name. It shows the state of each PR as a check. It
can also create labels and set their descriptions, add labels, assignees and review requests, and
post findings as reviews. It removes only labels, assignees and requests that it added, and the
assignees with **Inherit assignments** on who gave up the PR. The labels, the assignments and the
automatic posts are off until a person turns them on. To stop the check, turn **Show the state on
each PR** off under **Service**, then **Settings**. The checks that are there stay.

## What is public

| Everyone sees                                                      | Only maintainers see                                                    |
| ------------------------------------------------------------------ | ----------------------------------------------------------------------- |
| Findings, summary, labels and related PRs                          | **Security**: PRs that fix or reveal a security problem                 |
| Category and weight, with the factors of the weight                | **Needs a look**, and the mark "Serious fix" for a fix of a serious bug |
| What the PR says about AI: hand-written, AI-assisted or AI-written | Reviews that failed or that saw an attempt to steer Claude              |
| Prompt, input, tool names, tokens and cost of a review             | What Claude thought, asked its tools and got from them in a review      |
| The reviewers, their queues and limits, and who is paused          | **History**, the dispatches, the audit log and the settings pages       |
| The order of the open PRs of each contributor, and who set it      |                                                                         |
| The position of a PR in the queue for its review by Claude         |                                                                         |

The public page of a draft has no review by Claude. To see the pages as a visitor does, press your
name in the header, then **Enter public view**. **Exit public view**, in the header, ends it.
