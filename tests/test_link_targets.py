"""A plain link inside an element with hx-target inherits that target (htmx passes hx-target down), so
under hx-boost a full page gets drawn inside part of the page (#509). Every such link must say where
it goes: its own hx-target, hx-get, hx-post or hx-boost="false"."""

from html.parser import HTMLParser
from pathlib import Path

import pytest

TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "templates"
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

# (template file name, href) -> reason. Keep empty unless a link deliberately inherits a target.
ALLOWED: dict[tuple[str, str], str] = {
    # Temporary: PR #501 adds hx-target="body" to this link. Remove this entry once #501 is merged.
    ("portal_approvals.html", "/portal/{{ ticket.number }}"): "fixed by #501; remove after it merges",
}


class Scan(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack: list[tuple[str, bool]] = []  # (tag, has an hx-target other than body)
        self.bad: list[tuple[int, str]] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and "href" in a:
            own = any(k in a for k in ("hx-target", "hx-get", "hx-post")) or a.get("hx-boost") == "false"
            if not own and any(t for _, t in self.stack):
                self.bad.append((self.getpos()[0], a["href"] or ""))
        if tag not in VOID:
            self.stack.append((tag, a.get("hx-target") not in (None, "body")))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return


def inherited_target_links(html: str) -> list[tuple[int, str]]:
    scan = Scan()
    scan.feed(html)
    return scan.bad


def test_no_template_has_a_link_that_inherits_an_hx_target():
    found = []
    for path in sorted(TEMPLATES.rglob("*.html")):
        for line, href in inherited_target_links(path.read_text(encoding="utf-8")):
            if (path.name, href) not in ALLOWED:
                found.append(f"{path.relative_to(TEMPLATES)}:{line} <a href={href!r}>")
    assert not found, "links inside an hx-target element need their own hx-target (e.g. \"body\"):\n" + "\n".join(found)


@pytest.mark.parametrize("html,expected", [
    ('<form hx-target="main"><a href="/x">x</a></form>', 1),
    ('<form hx-target="main"><div><a href="/x">x</a></div></form>', 1),
    ('<form hx-target="main"><input name="q"><a href="/x">x</a></form>', 1),
    ('<form hx-target="main"><a href="/x" hx-target="body">x</a></form>', 0),
    ('<form hx-target="body"><a href="/x">x</a></form>', 0),
    ('<form hx-target="main"><a href="/x" hx-boost="false">x</a></form>', 0),
    ('<form hx-target="main"><a href="/x" hx-get="/y">x</a></form>', 0),
    ('<form hx-target="main"></form><a href="/x">x</a>', 0),
    ('<form hx-post="/y"><a href="/x">x</a></form>', 0),
])
def test_the_scan_finds_the_pattern(html, expected):
    assert len(inherited_target_links(html)) == expected
