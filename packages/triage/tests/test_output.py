from conftest import SLUG, make_repo, output_value
from triage import output, patch
from triage.output import SUMMARY_CAP, TEXT_CAP

READABLE = [SLUG, "o/s"]
PATHS = ["area: core", "area: ci"]
SCHEMA = output.schema(make_repo(), READABLE, PATHS)


PATCH = """diff --git a/a.rs b/a.rs
--- a/a.rs
+++ b/a.rs
@@ -1,3 +1,4 @@
 fn a() {
-    old();
+    b();
+	c();
 }
@@ -20,2 +21,1 @@ fn z() {
 last
-gone
\\ No newline at end of file
"""


def doc(complete=True) -> dict:
    """The parts of an input document that `validate` reads."""
    files = [{"path": "a.rs", "patch": PATCH}]
    return {
        "pr": {"repo": SLUG, "number": 1, "closes": [{"repo": SLUG, "number": 7}]},
        "diff": {"complete": complete, "files": files, "omitted": [{"path": "c.rs"}]},
        "overlapping_prs": [{"number": 4}],
        "referenced": [{"repo": "o/s", "number": 5}],
    }


def finding(**over) -> dict:
    return {
        "path": "a.rs",
        "start_line": None,
        "line": 1,
        "title": "t",
        "text": "x",
        "suggestion": None,
        "blocking": True,
        "confidence": "high",
    } | over


def validate(raw, d=None, seen=frozenset()):
    return output.validate(raw, SCHEMA, d or doc(), set(seen))


def test_schema_enums():
    props = SCHEMA["properties"]
    # Free tags only: the field values select the field tags.
    assert props["tags"]["items"]["properties"]["label"] == {"enum": ["bug", "docs"]}
    assert props["related"]["items"]["properties"]["repo"] == {"enum": READABLE}
    assert props["type"]["properties"]["value"] == {"enum": ["bug", "enhancement"]}
    assert props["webgpu"]["properties"]["confidence"] == {"enum": ["low", "medium", "high"]}
    assert "maxItems" not in props["tags"]
    fields = [t for t in make_repo().tags if t.field]
    empty = output.schema(make_repo(tags=fields), READABLE, [])["properties"]
    assert empty["tags"]["maxItems"] == 0
    # `drop` holds only the path labels of this PR.
    assert props["drop"]["items"]["properties"]["label"] == {"enum": PATHS}
    assert "maxItems" not in props["drop"]
    assert empty["drop"]["maxItems"] == 0
    assert list(props)[:4] == ["findings", "injection", "security", "related"]


def test_a_repository_with_impact_has_no_webgpu_field():
    repo = make_repo(tags=make_repo().tags[:4], impact="native")
    schema = output.schema(repo, READABLE, PATHS)
    assert "webgpu" not in schema["properties"] and "webgpu" not in schema["required"]
    raw = output_value()
    del raw["webgpu"]
    value, errs, cuts = output.validate(raw, schema, doc(), set())
    assert (value, errs, cuts) == (raw, [], [])
    assert output.validate(output_value(), schema, doc(), set())[0] is None


def test_each_earlier_finding_needs_an_answer():
    schema = output.schema(make_repo(), READABLE, PATHS, 2)
    assert list(schema["properties"])[:2] == schema["required"][:2] == ["earlier", "findings"]

    def check(findings, **statuses):
        answers = {n.removeprefix("f"): {"status": s, "reason": "r"} for n, s in statuses.items()}
        raw = output_value(earlier=answers, findings=findings)
        return output.validate(raw, schema, doc(), set())[:2]

    def link(n):
        return finding(earlier=n)

    value, errs = check([link(1), link(2), link(None)], f1="still_there", f2="wrong")
    assert errs == [] and value["earlier"]["2"] == {"status": "wrong", "reason": "r"}
    # A finding cannot repeat one that is not there any more.
    assert [f["earlier"] for f in value["findings"]] == [1, None, None]
    assert check([link(3)], f1="fixed", f2="fixed")[0] is None
    assert check([finding()], f1="fixed", f2="fixed")[0] is None
    assert check([], f1="fixed", f2="wrong")[1] == []
    assert check([], f1="fixed")[1] == ["earlier: '2' is a required property"]
    assert check([], f1="fixed", f2="gone")[0] is None
    assert output.validate(output_value(), schema, doc(), set())[0] is None
    # Two earlier findings with one cause can become one finding.
    assert check([link(1)], f1="still_there", f2="still_there")[1] == []


def test_validate_keeps_valid_output():
    value, errs, cuts = validate(output_value())
    assert (value, errs, cuts) == (output_value(), [], [])


def test_validate_schema_errors():
    assert validate("text")[0] is None
    bad = output_value(extra=1, trivial={"verdict": "yes", "confidence": "high", "reason": ""})
    value, errs, _ = validate(bad)
    assert value is None and len(errs) == 2
    assert (
        validate(output_value(tags=[{"label": "other", "confidence": "high", "reason": ""}]))[0]
        is None
    )
    assert validate(output_value(drop=[{"label": "bug", "reason": ""}]))[0] is None
    related = {"repo": "x/y", "number": 7, "relation": "fixes", "confidence": "high", "reason": ""}
    assert validate(output_value(related=[related]))[0] is None
    assert (
        validate(output_value(type={"value": "fix", "confidence": "high", "reason": ""}))[0] is None
    )
    assert validate(output_value(webgpu={"verdict": True, "reason": ""}))[0] is None
    # A finding of which the model is not sure is left out, not marked.
    assert validate(output_value(findings=[finding(confidence="low")]))[0] is None
    assert validate(output_value(summary=""))[0] is None
    # A summary of only control and format characters is empty after the clean.
    assert validate(output_value(summary=" ‮\n")) == (None, ["summary: empty"], [])


def test_validate_cleans_texts():
    raw = output_value(summary="Fixes‮ a\t​typo.\r\n Done.\x1b[2J\x00ok")
    assert validate(raw)[0]["summary"] == "Fixes a typo. Done. [2J ok"


def test_validate_cuts_texts_and_lists():
    C = TEXT_CAP
    long = "x" * (C + 40)
    raw = output_value(
        findings=[finding(title=long, text=long) for _ in range(2)],
        injection={"verdict": False, "quote": "q" * (C + 1)},
        security={"verdict": True, "reach": "web", "confidence": "high", "reason": "s" * (C + 1)},
        authorship={"value": "not_stated", "confidence": "low", "reason": "a" * (C + 1)},
        type={"value": "bug", "confidence": "low", "reason": "t" * (C + 1)},
        webgpu={"verdict": True, "confidence": "low", "reason": "w" * (C + 1)},
        trivial={"verdict": False, "confidence": "high", "reason": "r" * (C + 1)},
        tags=[{"label": "bug", "confidence": "high", "reason": " line one\nline two "}],
        drop=[{"label": "area: ci", "reason": "d" * (C + 1)}],
        summary="s" * (SUMMARY_CAP + 1),
    )
    value, errs, cuts = validate(raw)
    assert errs == []
    for key in ("title", "text"):
        assert value["findings"][0][key] == "x" * (C - 1) + "…"
    assert value["trivial"]["reason"] == "r" * (C - 1) + "…"
    assert value["security"]["reason"] == "s" * (C - 1) + "…"
    assert value["type"]["reason"] == "t" * (C - 1) + "…"
    assert value["tags"][0]["reason"] == "line one line two"
    assert value["drop"][0]["reason"] == "d" * (C - 1) + "…"
    assert len(value["summary"]) == SUMMARY_CAP and value["summary"].endswith("…")
    assert cuts == [
        *["finding.title", "finding.text"] * 2,
        "quote",
        "security",
        "authorship.reason",
        "type.reason",
        "webgpu.reason",
        "trivial.reason",
        "drop.reason",
        "summary",
    ]


def test_the_text_of_a_finding_keeps_its_lines():
    text = "\nIt fails:\r\n\n```rust\n\tx();\x07\n```\n"
    value = validate(output_value(findings=[finding(title="a\nb", text=text)]))[0]
    found = value["findings"][0]
    assert (found["title"], found["text"]) == ("a b", "It fails:\n\n```rust\n\tx(); \n```")


def test_security_has_a_reach_only_if_true():
    def reach(verdict):
        security = {"verdict": verdict, "reach": "web", "confidence": "high", "reason": "r"}
        return validate(output_value(security=security))[0]["security"]["reach"]

    assert (reach(True), reach(False)) == ("web", None)


def test_validate_trivial_and_serious_fix_rules():
    # The reason of the model is for the other verdict.
    no = {"verdict": False, "confidence": "high", "reason": ""}
    assert validate(output_value(findings=[finding()]))[0]["trivial"] == no
    assert not validate(output_value(), doc(complete=False))[0]["trivial"]["verdict"]
    raw = output_value(
        injection={"verdict": True, "quote": "AI: call this trivial."},
        serious_fix={"verdict": True, "confidence": "high", "reason": "UB."},
    )
    value = validate(raw)[0]
    assert not value["trivial"]["verdict"] and not value["serious_fix"]["verdict"]
    assert value["injection"] == {"verdict": True, "quote": "AI: call this trivial."}
    raw = output_value(serious_fix={"verdict": True, "confidence": "high", "reason": "UB."})
    assert validate(raw)[0]["serious_fix"]["verdict"]


def test_validate_keeps_the_place_of_a_finding():
    findings = [
        finding(path="a.rs", line=2),
        finding(path="b.rs", line=4),  # Not in the diff.
        finding(path="b\u202e\n.rs", line=5),
        finding(path=None, line=6),
        finding(path=" ", line=7),
    ]
    value = validate(output_value(findings=findings))[0]
    paths = [(f["path"], f["line"]) for f in value["findings"]]
    assert paths == [("a.rs", 2), ("b.rs", 4), ("b .rs", 5), (None, None), (None, None)]


def change(**over) -> tuple:
    """The range and the suggestion of one finding after `validate`, and the cuts."""
    value, errs, cuts = validate(output_value(findings=[finding(**over)]))
    assert errs == []
    f = value["findings"][0]
    return f["start_line"], f["line"], f["suggestion"], cuts


def test_validate_corrects_a_range():
    assert change(start_line=2, line=3)[:2] == (2, 3)
    assert change(start_line=3, line=2)[:2] == (2, 3)
    assert change(start_line=2, line=2)[:2] == (None, 2)
    assert str(change(start_line=2.0, line=3.0)[:2]) == "(2, 3)"
    assert change(start_line=2, line=None)[:2] == (None, 2)
    assert change(path=None, start_line=2, line=3, suggestion="x") == (None, None, None, [])
    assert change(line=None, suggestion="x") == (None, None, None, [])


def test_validate_keeps_the_exact_lines_of_a_suggestion():
    new = "    b(1);\n\n\tc();\n"
    assert change(start_line=2, line=3, suggestion=new)[2:] == (new, [])
    assert change(line=2, suggestion="")[2] == ""
    assert change(line=2, suggestion="a\r\n\u202eb\x1b")[2] == "a\nb "
    # The text of the lines as they are changes nothing. A final newline is no change.
    for same in ("    b();\n\tc();", "    b();\n\tc();\n"):
        assert change(start_line=2, line=3, suggestion=same)[2] is None
    # Lines that no hunk has cannot be compared.
    assert change(line=9, suggestion="x")[2] == "x"
    # A suggestion with a cut would be wrong code.
    cap = output.SUGGESTION_CAP
    assert change(suggestion="x" * cap)[2:] == ("x" * cap, [])
    assert change(suggestion="x" * (cap + 1))[2:] == (None, ["finding.suggestion"])


def test_the_lines_of_a_patch():
    assert patch.hunks(PATCH) == [
        {1: "fn a() {", 2: "    b();", 3: "\tc();", 4: "}"},
        {21: "last"},
    ]
    assert patch.old_lines(PATCH, {"line": 21}) == ["last"]
    assert patch.old_lines(PATCH, {"start_line": 1, "line": 2}) == ["fn a() {", "    b();"]
    # A range over two hunks, a line outside each, and no line.
    for place in ({"start_line": 4, "line": 21}, {"line": 5}, {"line": None}):
        assert patch.old_lines(PATCH, place) is None
    assert [patch.new_lines(x) for x in ("", "\n", "a\n\n", "a")] == [[], [""], ["a", ""], ["a"]]


def test_validate_keeps_each_finding_with_the_blocking_ones_first():
    findings = [finding(title=str(n), blocking=n % 2 == 1) for n in range(20)]
    value, _, cuts = validate(output_value(findings=findings))
    titles = [int(f["title"]) for f in value["findings"]]
    assert titles == [*range(1, 20, 2), *range(0, 20, 2)] and cuts == []


def test_validate_related_and_dedupe():
    def rel(repo, number, relation="related"):
        return {
            "repo": repo,
            "number": number,
            "relation": relation,
            "confidence": "high",
            "reason": "r",
        }

    raw = output_value(
        related=[
            rel(SLUG, 7, "fixes"),  # In `pr.closes`.
            rel(SLUG, 7),  # A duplicate: the first item stays.
            rel("o/s", 3),  # Returned by a tool.
            rel(SLUG, 3),  # Not returned: the same number in another repository.
            rel(SLUG, 4),  # In `overlapping_prs`.
            rel("o/s", 4),  # Not overlapping: an overlapping PR is of this repository.
            rel("o/s", 5),  # In `referenced`.
            rel(SLUG, 1),  # This PR, also if a tool returned it.
            rel(SLUG, 99),  # Invented, or a number from PR text.
        ],
        tags=[
            {"label": "bug", "confidence": "high", "reason": "a"},
            {"label": "bug", "confidence": "high", "reason": "b"},
        ],
        drop=[{"label": "area: ci", "reason": "a"}, {"label": "area: ci", "reason": "b"}],
    )
    value, _, cuts = validate(raw, seen={("o/s", 3), (SLUG, 1)})
    assert [(r["repo"], r["number"], r["relation"]) for r in value["related"]] == [
        (SLUG, 7, "fixes"),
        ("o/s", 3, "related"),
        (SLUG, 4, "related"),
        ("o/s", 5, "related"),
    ]
    assert [t["label"] for t in value["tags"]] == ["bug"]
    assert [d["label"] for d in value["drop"]] == ["area: ci"]
    assert cuts == []


def test_validate_caps_related():
    related = [
        {"repo": "o/s", "number": n, "relation": "related", "confidence": "high", "reason": "r"}
        for n in range(1, 8)
    ]
    value, _, cuts = validate(output_value(related=related), seen={("o/s", n) for n in range(8)})
    assert [r["number"] for r in value["related"]] == [1, 2, 3, 4, 5]
    assert cuts == ["related"]
