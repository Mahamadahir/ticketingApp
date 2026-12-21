"""The text of a Teams message from its HTML copy. Teams puts an emoji in the plain `text` field as "[image]" but keeps the
character in the HTML copy it adds as a `text/html` attachment, so intake reads the text from there when it can. Only the
text is ever kept: no HTML is stored or rendered (#555). Which emoji markup a bot really receives (`<emoji alt>` as Microsoft's
Graph docs show, or `<img itemtype=...Emoji alt>` as bot payloads are reported to) is an Azure-only check; both are handled."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Optional

from app.forms import MAX_MESSAGE_LENGTH

HTML_CONTENT_TYPE = "text/html"
MAX_HTML_LENGTH = 10 * MAX_MESSAGE_LENGTH  # a bigger copy is ignored and the plain text is used

_EMOJI_TAGS = {"emoji", "customemoji"}
_BLOCKS = {"p", "div", "li", "tr", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "pre"}
_SKIP = {"script", "style", "attachment"}
# An alt that is only pictographic characters (an emoji, with its joiners and selectors), for an <img> without the Emoji itemtype.
_EMOJI_ALT = re.compile("^(?:[0-9#*]\ufe0f?\u20e3|[\u200d\ufe0f\u20e3\U0001f1e6-\U0001f1ff\U0001f300-\U0001faff\u2190-\u21ff\u2300-\u23ff\u2600-\u27bf\u2900-\u297f\u2b00-\u2bff\u00a9\u00ae\u203c\u2049\u2122\u2139\u3030\u303d\u3297\u3299])+$")


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skipping = 0
        self.quotes: list[int] = []  # the depth of each open reply quote
        self.depth = 0

    def _new_line(self, always: bool = False) -> None:
        if always or (self.parts and not self.parts[-1].endswith("\n")):
            self.parts.append("\n")

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v or "") for k, v in attrs}
        if tag == "blockquote":
            self.depth += 1
            if "schema.skype.com/reply" in attrs.get("itemtype", "").lower():
                self.quotes.append(self.depth)  # a quoted earlier message is not the person's own words
                self.skipping += 1
                return
        if tag in _SKIP:
            self.skipping += 1
        elif self.skipping:
            return
        elif tag in _EMOJI_TAGS:
            self.parts.append(attrs.get("alt", ""))
        elif tag == "img":
            alt = attrs.get("alt", "").strip()
            if alt and ("schema.skype.com/emoji" in attrs.get("itemtype", "").lower() or _EMOJI_ALT.match(alt)):
                self.parts.append(alt)
        elif tag == "br":
            self._new_line(always=True)
        elif tag in _BLOCKS:
            self._new_line()

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag in _SKIP:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "blockquote" and self.depth:
            if self.quotes and self.quotes[-1] == self.depth:
                self.quotes.pop()
                self.skipping = max(0, self.skipping - 1)
            self.depth -= 1
            if not self.skipping:
                self._new_line()
            return
        if tag in _SKIP:
            self.skipping = max(0, self.skipping - 1)
        elif tag in _BLOCKS and not self.skipping:
            self._new_line()

    def handle_data(self, data):
        if self.skipping or (not data.strip() and (not self.parts or self.parts[-1].endswith("\n"))):
            return
        self.parts.append(re.sub(r"\s+", " ", data))


def html_text(content: str) -> str:
    """Plain text from a message's HTML: emoji as their character, blocks and <br> as line breaks, entities decoded, other tags dropped."""
    parser = _Text()
    parser.feed(content)
    parser.close()
    if parser.skipping:
        return ""  # a tag left open swallowed the rest: not to be trusted, the plain text is used
    text = "".join(parser.parts)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def message_text(activity: dict) -> Optional[str]:
    """The text of the activity's HTML copy, or None (no copy, too big, unreadable or empty) so the caller uses `text`."""
    for item in activity.get("attachments") or []:
        if not isinstance(item, dict) or not str(item.get("contentType") or "").lower().startswith(HTML_CONTENT_TYPE):
            continue
        content = item.get("content")
        if not isinstance(content, str) or len(content) > MAX_HTML_LENGTH:
            continue
        try:
            text = html_text(content)
        except Exception:  # a malformed copy never loses the message
            continue
        if text:
            return text
    return None
