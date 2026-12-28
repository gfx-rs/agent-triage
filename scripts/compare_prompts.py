"""Replay the stored input of runs with the current prompt, and compare the findings and the cost.

`uv run python scripts/compare_prompts.py var/triage.sqlite new.sqlite 257 301 --at-once 4`. It only
reads the first database, and the mirrors and the docs beside it. The new runs go to the second one,
which must not exist, with the ids of the old runs. The prompt, the model and the effort come from
the config of the working directory. No label goes to GitHub.

The GitHub tools read GitHub as it is now. The CI logs are there only if the PR has the same head.
An input with earlier findings keeps them. An input with none is a first review again; with
`--earlier`, it gets the findings of its own run, so the replay is the next run on an equal PR.
"""

import argparse
import contextlib
import json
import os
import signal
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from triage import classify, claude, config, docs, document, git, github, output, store
from triage_mcp.server import Context, Tree


def context(cfg: config.Config, var: Path, client: github.Client, run: sqlite3.Row) -> Context:
    """What the tools of `run` could read, from the mirrors and the docs of `var`."""
    slug, number = run["repo"], run["number"]
    mirrors = {p.name: git.mirror(var, p.slug) for p in cfg.repo(slug).pins}
    mirrors["deps"] = var / "git" / "crates.git"
    trees = {
        name: Tree(mirrors.get(name, git.mirror(var, slug)), commit)
        for name, commit in json.loads(run["trees"]).items()
    }
    if gone := [n for n, t in trees.items() if not git.has_commits(t.git_dir, [t.commit])]:
        raise RuntimeError(f"no commit of the trees {gone}")
    pr = github.pull_request(client, slug, number)
    same = pr is not None and pr["headRefOid"] == run["head_sha"]
    checks = document.checks(pr) if same else []
    return Context(
        slug=slug,
        number=number,
        readable=cfg.readable,
        trees=trees,
        checks={c["name"]: c["job"] for c in checks if c["job"] is not None},
        store=str(docs.store_path(var)),
        docs=list(docs.stored(var)),
    )


def replay(
    cfg: config.Config, var: Path, new: Path, token: str, run: sqlite3.Row, earlier: bool
) -> sqlite3.Row:
    """Make the run `run` again and store it in the database `new`. Return its row there."""
    text, section = run["input"], f"{document.MARKER}earlier-finding "
    if earlier and section not in text:
        findings = json.loads(run["output"])["findings"]
        findings = document.earlier_findings([f | {"head": run["head_sha"]} for f in findings])
        text = text.removesuffix(document.END) + findings + document.END
    # The facts have each value that `output.validate` reads.
    facts = text.removeprefix(f"{document.MARKER}facts =====\n").partition(f"\n{document.MARKER}")
    doc = json.loads(facts[0])
    repo = cfg.repo(run["repo"])
    labels = doc["pr"]["path_labels"]
    schema = output.schema(repo, cfg.readable, labels, text.count(section))
    system = classify.system_prompt(cfg, repo)
    tools = context(cfg, var, github.Client(lambda: token), run)
    kept = ("id", "repo", "number", "head_sha", "base_sha", "trigger", "trees")
    row = {k: run[k] for k in kept} | {
        "status": "running",
        "started_at": store.ts(store.now()),
        "model": cfg.model,
        "effort": cfg.effort,
        "system_prompt": store.pack(system),
        "input": store.pack(text),
        "schema": json.dumps(schema),
    }
    with contextlib.closing(store.connect(new)) as db:
        store.insert(db, "run", row)
        try:
            model, value, _ = classify.ask(
                db, cfg, run["id"], tools, doc, system, text, schema, token
            )
        except Exception as e:
            classify.finish(db, run["id"], {"status": "failed", "error": store.clean(str(e))})
            raise
        end = {"status": "ok", "model": model, "output": store.json_text(value)}
        classify.finish(db, run["id"], end)
        return db.execute("SELECT * FROM run WHERE id = ?", (run["id"],)).fetchone()


def counts(run: sqlite3.Row) -> tuple[int, int, float]:
    """The count of the findings and of the blocking ones, and the cost."""
    findings = json.loads(run["output"])["findings"]
    return len(findings), sum(f["blocking"] for f in findings), run["cost_usd"] or 0


def line(name: str, old, new) -> str:
    """A line of the table, from the `counts` of the old and the new run."""
    pairs = zip(old, new, strict=True)
    found, blocking, cost = (f"{a:.4g} -> {b:.4g}" for a, b in pairs)
    return f"{name:34} {found:>12} {blocking:>12} {cost:>18}"


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    p.add_argument("old", type=Path, help="the database of the runs")
    p.add_argument("new", type=Path, help="the database to make")
    p.add_argument("runs", type=int, nargs="+", help="the ids of `ok` runs")
    p.add_argument("--at-once", type=int, default=2, help="the model runs at one time")
    p.add_argument("--earlier", action="store_true", help="give each run its own findings")
    args = p.parse_args(argv)
    if args.new.exists():
        raise SystemExit(f"{args.new} exists")
    if (source := store.read_only(args.old.resolve())) is None:
        raise SystemExit(f"no database {args.old}")
    cfg = config.load(config.find())
    ids = sorted(set(args.runs))
    query = f"SELECT *, {store.PUBLIC} FROM run WHERE id = ? AND status = 'ok' AND reviewed"
    runs = [source.execute(query, (n,)).fetchone() for n in ids]
    if None in runs:
        raise SystemExit(f"run {ids[runs.index(None)]} is not an ok run that reviewed a PR")
    if not (token := os.environ.get("GH_READ_TOKEN")):
        print("GH_READ_TOKEN is not set, so the tools get a token that can possibly write")
        token = github.token()
    with contextlib.closing(store.connect(args.new)) as db:
        store.init(db)
        for slug, number in {(r["repo"], r["number"]) for r in runs}:
            query = "SELECT * FROM pr WHERE repo = ? AND number = ?"
            store.insert(db, "pr", dict(source.execute(query, (slug, number)).fetchone()))
    # As Ctrl-C, so that no `claude` process stays.
    for s in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, signal.default_int_handler)
    done = []
    print(f"{'run':34} {'findings':>12} {'blocking':>12} {'cost in $':>18}")
    with ThreadPoolExecutor(args.at_once) as pool:
        try:
            var = args.old.resolve().parent
            jobs = {
                pool.submit(replay, cfg, var, args.new, token, r, args.earlier): r for r in runs
            }
            for job in as_completed(jobs):
                run = jobs[job]
                name = f"{run['repo']}#{run['number']} run {run['id']}"
                if error := job.exception():
                    print(f"{name:34} failed: {error!r}", flush=True)
                    continue
                done.append((counts(run), counts(job.result())))
                print(line(name, *done[-1]), flush=True)
        except BaseException:
            claude.STOP.set()
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    totals = [[sum(x) for x in zip(*side, strict=True)] for side in zip(*done, strict=True)]
    if done:
        print(line(f"{len(done)} runs", *totals))


if __name__ == "__main__":
    main()
