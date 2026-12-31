"""The HTML of Markdown that goes to GitHub, for a preview.

The text can come from a model, so the HTML has only the tags of Markdown and `TAGS`.
"""

from markdown_it import MarkdownIt
from markupsafe import escape

# The HTML tags of `posting` that have an effect. Another one shows as text.
TAGS = {f"<{end}{name}>" for name in ("sub", "span") for end in ("", "/")}


def _tag(_, tokens, i, options, env) -> str:
    text = tokens[i].content
    return text if text in TAGS else str(escape(text))


def _link(self, tokens, i, options, env) -> str:
    tokens[i].attrSet("target", "_blank")
    tokens[i].attrSet("rel", "noopener")
    return self.renderToken(tokens, i, options, env)


# GitHub shows a line break of a comment as one.
MARKDOWN = MarkdownIt("commonmark", {"breaks": True}).enable(["table", "strikethrough"])
MARKDOWN.add_render_rule("html_inline", _tag)
MARKDOWN.add_render_rule("html_block", _tag)
MARKDOWN.add_render_rule("link_open", _link)


def html(text: str) -> str:
    """Return the HTML of a Markdown text. It is safe to put in a page."""
    return MARKDOWN.render(text)
