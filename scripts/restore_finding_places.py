"""Restore the place of each stored finding that has none, from the raw output of its run.

Run it once: `uv run python scripts/restore_finding_places.py var/triage.sqlite`. The service can
run at the same time. Another run of it changes nothing.
"""

import json
import sys
from pathlib import Path

from triage import output, store


def restore(db) -> int:
    """Restore the places of the findings of each `ok` run. Return the count of the findings."""
    count = 0
    rows = db.execute(
        "SELECT run.id, run.output, attempt.raw_output FROM run JOIN attempt ON run_id = run.id"
        " WHERE status = 'ok' AND n = (SELECT max(n) FROM attempt WHERE run_id = run.id)"
    ).fetchall()
    with store.write(db):
        for run_id, text, raw in rows:
            value = json.loads(text)
            lost = 0
            # `output.validate` keeps each finding and puts the blocking ones first.
            raw_findings = sorted(json.loads(raw)["findings"], key=lambda f: not f["blocking"])
            for f, old in zip(value["findings"], raw_findings, strict=True):
                output.clean_place(old, [])
                if f["path"] is None and old["path"] is not None:
                    f["path"], f["line"] = old["path"], old["line"]
                    lost += 1
            if lost:
                db.execute(
                    "UPDATE run SET output = ? WHERE id = ?", (store.json_text(value), run_id)
                )
            count += lost
    return count


if __name__ == "__main__":
    path = Path(sys.argv[1])
    if not path.is_file():
        raise SystemExit(f"no database {path}")
    print(f"{store.count(restore(store.connect(path)), 'finding')} restored")
