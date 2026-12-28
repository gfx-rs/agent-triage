import json
import runpy
from pathlib import Path

from conftest import add_pr, add_run, output_value
from triage import store

SCRIPT = Path(__file__).parents[3] / "scripts" / "restore_finding_places.py"


def finding(path, line, blocking=False) -> dict:
    return {"path": path, "line": line, "title": f"{path}", "blocking": blocking}


def test_restore_gives_each_lost_place_back_once(db):
    restore = runpy.run_path(str(SCRIPT))["restore"]
    add_pr(db)
    # The model gave the blocking finding last; the stored output has it first.
    raw = [finding("a.rs", 1), finding(None, None), finding("b.rs", 2, True)]
    stored = [finding(None, None, True), finding("a.rs", 1), finding(None, None)]
    run = add_run(db, output=json.dumps(output_value(findings=stored)))
    for n, findings in ((1, []), (2, raw)):
        row = {"run_id": run, "n": n, "raw_output": json.dumps({"findings": findings})}
        store.insert(db, "attempt", row | {"errors": "[]", "transcript": "[]", "tool_calls": "[]"})
    assert restore(db) == 1
    value = json.loads(db.execute("SELECT output FROM run").fetchone()["output"])
    assert [(f["path"], f["line"]) for f in value.pop("findings")] == [
        ("b.rs", 2),
        ("a.rs", 1),
        (None, None),
    ]
    assert value == {k: v for k, v in output_value().items() if k != "findings"}
    assert restore(db) == 0
