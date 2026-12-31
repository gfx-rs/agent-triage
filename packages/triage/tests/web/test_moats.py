"""The moat tests of the web UI. See DESIGN.md, "Safety moats"."""

import re
from pathlib import Path

from triage.web import app as web


def test_scripts_come_only_from_the_static_file():
    root = Path(web.__file__).parent
    for path in (root / "templates").glob("*.jinja"):
        text = path.read_text()
        # The only script tag loads the static file and has no body.
        tags = re.findall(r"<script\b.*?</script>", text, re.S | re.I)
        assert set(tags) <= {"""<script src="{{ static('app.js') }}" defer></script>"""}, path
        assert text.lower().count("<script") == len(tags), path
        assert not re.search(r"\son\w+\s*=", text, re.I), path
        assert "javascript:" not in text.lower(), path
    # The script puts server text into the page only as text.
    script = (root / "static" / "app.js").read_text()
    for word in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "eval",
        "Function(",
        "document.write",
    ):
        assert word not in script, word
    # The one HTML parse is for `load`, which gets the same page or the activity, and for the
    # preview of a review. Each other fetch is a POST of `post` to a URL of the page.
    assert script.count("new DOMParser(") == 1
    assert re.findall(r"(?<!function )\binert\((.*)\)", script) == [
        "await answer.text()",
        "(await answer.json()).html).body.childNodes",
    ]
    assert re.findall(r"\bfetch\(([^,)]*)", script) == ["url", "url"]
    loads = set(re.findall(r"\bload\(([^)]*)\)", script))
    assert loads == {"url", "location.href", "`/activity?after=${after}`"}
    assert re.findall(r"\bEventSource\(([^)]*)", script) == ['"/changes"']
    posts = set(re.findall(r"\bpost\(([^,)]*)", script))
    assert posts == {
        "url",
        "form.action",
        "`${form.action}/preview`",
        "button.dataset.dispatch",
        '"/logout"',
    }
    changes = set(re.findall(r"\bchange\(button, error, ([^,)]*)", script))
    assert changes == {"url", "button.dataset.act", "form.action"}
