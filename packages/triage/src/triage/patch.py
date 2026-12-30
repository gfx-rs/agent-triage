"""The lines of a patch, and the lines that a suggestion of a finding puts there."""

import functools
import re

HUNK = re.compile(r"@@ -\S+ \+(\d+)")


# A review can have many findings in one file.
@functools.lru_cache(maxsize=32)
def hunks(patch: str) -> list[dict[int, str]]:
    """Return the lines of each hunk of the patch of one file as they are after it, by number.

    The callers share the result, so do not change it.
    """
    out = []
    for line in patch.split("\n"):
        if m := HUNK.match(line):
            out.append({})
            n = int(m[1])
        elif out and line[:1] in ("+", " ") and line:
            out[-1][n] = line[1:]
            n += 1
    return out


def old_lines(patch: str, finding: dict) -> list[str] | None:
    """Return the lines `start_line` to `line` of a finding, if one hunk of the patch has all."""
    last = finding["line"]
    if last is None:
        return None
    wanted = range(finding.get("start_line") or last, last + 1)
    for hunk in hunks(patch):
        if wanted[0] in hunk and last in hunk:
            return [hunk[n] for n in wanted]
    return None


def comment_lines(patch: str, finding: dict) -> tuple[int, int] | None:
    """Return the first and the last line of the comment of a finding, or None if GitHub takes no
    comment there. Both are in one hunk of the patch.

    The range of a finding with no suggestion starts at the first line of the hunk, if it starts
    above it.
    """
    last = finding["line"]
    start = finding.get("start_line") or last
    for hunk in hunks(patch):
        if last in hunk:
            if start not in hunk and finding.get("suggestion") is None:
                start = next(iter(hunk))
            return (start, last) if start in hunk else None
    return None


def new_lines(suggestion: str) -> list[str]:
    """Return the lines of a suggestion. A newline at its end adds no line, and "" has no line."""
    return suggestion.removesuffix("\n").split("\n") if suggestion else []
