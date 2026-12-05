"""Uploaded request type icons (#436): the sanitiser for an uploaded SVG, and adding, listing and deleting the icons.

An uploaded file is never trusted and never served as a file. `clean_svg` parses it with defusedxml (no DTD, no entities, no
external references), keeps only the shapes `path`, `circle`, `rect`, `line`, `polyline`, `polygon`, `ellipse` and the group `g`,
keeps only their geometry attributes, checks every value against a strict pattern and writes the markup itself (nothing of
the upload's text is copied except those checked values). Scripts, `style`, event attributes, `href`, `foreignObject`, `image`,
`use`, fills and strokes are dropped, because they are not in the lists. The stored markup is drawn inside the app's own `<svg>`
(`_icons.html`) with `fill="none"` and `stroke="var(--accent)"`, so an upload follows the theme like a built-in icon.

A viewBox other than 0 0 24 24 is rescaled: the shapes are wrapped in a `g` that moves and scales them onto the 24x24 box
(centred, aspect kept), and the `g` carries the stroke width divided by the scale so the line looks as thick as a built-in one.
"""

import re
from dataclasses import dataclass
from typing import Optional

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException
from sqlmodel import Session, select
from xml.etree.ElementTree import Element, ParseError  # only the types; parsing is defusedxml's

from app.audit import log_action
from app.models import RequestIcon, RequestType, User
from app.request_icons import custom_icon_name

MAX_BYTES = 20 * 1024  # an icon is a few hundred bytes; 20 KB is generous
MAX_NAME_LENGTH = 40
MAX_ELEMENTS = 200
MAX_DEPTH = 8
MAX_VALUE_LENGTH = 8000  # one attribute (a path's `d`)
STROKE_WIDTH = 1.8  # the width _icons.html draws with

SVG_NS = "http://www.w3.org/2000/svg"

_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_NUMBER_RE = re.compile(rf"^{_NUMBER}$")
_PATH_DATA_RE = re.compile(r"^[MmLlHhVvCcSsQqTtAaZz0-9eE+\-.,\s]*$")
_POINTS_RE = re.compile(r"^[0-9eE+\-.,\s]*$")
# A transform is checked function by function, each with a number list that needs a separator between numbers, so no pattern
# can backtrack exponentially on a crafted value.
_TRANSFORM_FUNCTION_RE = re.compile(r"\s*(?:translate|scale|rotate|skewX|skewY|matrix)\(([^()]*)\)\s*")
_NUMBER_LIST_RE = re.compile(rf"^\s*{_NUMBER}(?:[\s,]+{_NUMBER})*\s*$")

# The shapes that may stay, and for each the attributes that may stay (geometry only) and how each is checked.
_NUMBER_ATTRS = {
    "path": (),
    "circle": ("cx", "cy", "r"),
    "ellipse": ("cx", "cy", "rx", "ry"),
    "rect": ("x", "y", "width", "height", "rx", "ry"),
    "line": ("x1", "y1", "x2", "y2"),
    "polyline": (),
    "polygon": (),
    "g": (),
}
ALLOWED_TAGS = frozenset(_NUMBER_ATTRS)


# Why an upload or a delete is refused. The page is told only the key (`?icon_error=<key>`), never text, and shows the message
# stored here, so a link cannot make the page say anything.
ERRORS = {
    "too_big": f"The file is larger than {MAX_BYTES // 1024} KB.",
    "empty": "The file is empty.",
    "not_svg": "The file is not a plain SVG image. DTDs, entities and external references are not allowed.",
    "no_shapes": "The file has no shapes this app can draw (paths, circles, rectangles, lines, polylines, polygons or ellipses).",
    "too_many": "The icon has too many shapes.",
    "no_name": "Give the icon a name.",
    "name_long": f"The name can be at most {MAX_NAME_LENGTH} characters.",
    "in_use": "A request type still uses this icon. Choose another icon for it first.",
}


class IconError(Exception):
    """The upload cannot be used. `code` is a key of ERRORS; str(error) is its message."""

    def __init__(self, code: str):
        super().__init__(ERRORS[code])
        self.code = code


@dataclass(frozen=True)
class CleanIcon:
    elements: str  # the cleaned markup for inside the <svg>
    shapes: int  # how many drawn shapes (not groups) it holds


def _local(tag: object) -> Optional[str]:
    """The tag without its namespace, or None for a tag in a namespace other than SVG's (a foreign element is dropped)."""
    if not isinstance(tag, str):  # a comment or processing instruction
        return None
    if tag.startswith("{"):
        namespace, _, name = tag[1:].partition("}")
        return name if namespace == SVG_NS else None
    return tag


def _number(value: str) -> Optional[str]:
    text = value.strip()
    return text if _NUMBER_RE.match(text) and len(text) <= 24 else None


def _valid_transform(value: str) -> bool:
    position = 0
    while position < len(value):
        found = _TRANSFORM_FUNCTION_RE.match(value, position)
        if found is None or not _NUMBER_LIST_RE.match(found.group(1)):
            return False
        position = found.end()
    return position > 0


def _clean_attrs(tag: str, element: Element) -> str:
    """The attributes of `element` that may stay, as ` name="value"` text. Anything not listed, or with a value that does not
    match its pattern, is dropped (a path without a valid `d` has nothing to draw and is dropped by the caller)."""
    out = []
    for key, value in element.attrib.items():
        if not isinstance(key, str) or key.startswith("{") or len(value) > MAX_VALUE_LENGTH:
            continue  # a namespaced attribute (xlink:href, xml:space) or an oversize one
        if key == "transform":
            if _valid_transform(value):
                out.append(f' transform="{" ".join(value.split())}"')
        elif tag == "path" and key == "d":
            if _PATH_DATA_RE.match(value):
                out.append(f' d="{" ".join(value.split())}"')
        elif tag in ("polyline", "polygon") and key == "points":
            if _POINTS_RE.match(value):
                out.append(f' points="{" ".join(value.split())}"')
        elif key in _NUMBER_ATTRS[tag]:
            number = _number(value)
            if number is not None:
                out.append(f' {key}="{number}"')
    return "".join(out)


def _clean_element(element: Element, depth: int, budget: list[int]) -> tuple[str, int]:
    """The cleaned markup of one element and the number of shapes in it; ("", 0) when it is not allowed."""
    tag = _local(element.tag)
    if tag is None or tag not in ALLOWED_TAGS or depth > MAX_DEPTH:
        return "", 0
    budget[0] -= 1
    if budget[0] < 0:
        raise IconError("too_many")
    attrs = _clean_attrs(tag, element)
    if tag == "g":
        inner, shapes = "", 0
        for child in element:
            text, count = _clean_element(child, depth + 1, budget)
            inner, shapes = inner + text, shapes + count
        return (f"<g{attrs}>{inner}</g>", shapes) if shapes else ("", 0)
    required = {"path": "d", "polyline": "points", "polygon": "points"}.get(tag)
    if required is not None and f' {required}="' not in attrs:
        return "", 0  # nothing to draw
    if tag == "circle" and ' r="' not in attrs or tag == "ellipse" and (' rx="' not in attrs or ' ry="' not in attrs):
        return "", 0
    if tag == "rect" and (' width="' not in attrs or ' height="' not in attrs):
        return "", 0
    if tag == "line" and not all(f' {a}="' in attrs for a in ("x1", "y1", "x2", "y2")):
        return "", 0
    return f"<{tag}{attrs}/>", 1


def _box(root: Element) -> tuple[float, float, float, float]:
    """The drawing's box (min x, min y, width, height): the viewBox, else width and height, else 24x24."""
    view = (root.attrib.get("viewBox") or "").replace(",", " ").split()
    if len(view) == 4 and all(_number(v) is not None for v in view):
        x, y, w, h = (float(v) for v in view)
        if w > 0 and h > 0 and w <= 100000 and h <= 100000:
            return x, y, w, h
    width, height = _number(root.attrib.get("width", "")), _number(root.attrib.get("height", ""))
    if width and height and float(width) > 0 and float(height) > 0:
        return 0.0, 0.0, float(width), float(height)
    return 0.0, 0.0, 24.0, 24.0


def _fmt(value: float) -> str:
    return f"{value:.4f}".rstrip("0").rstrip(".") or "0"


def clean_svg(data: bytes) -> CleanIcon:
    """The cleaned drawing of an uploaded SVG, or IconError when it cannot be used."""
    if len(data) > MAX_BYTES:
        raise IconError("too_big")
    if not data.strip():
        raise IconError("empty")
    try:
        root = SafeET.fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except (DefusedXmlException, ParseError, ValueError, UnicodeError, RecursionError):
        raise IconError("not_svg")
    if _local(root.tag) != "svg":
        raise IconError("not_svg")
    budget = [MAX_ELEMENTS]
    inner, shapes = "", 0
    for child in root:
        text, count = _clean_element(child, 1, budget)
        inner, shapes = inner + text, shapes + count
    if not shapes:
        raise IconError("no_shapes")
    x, y, w, h = _box(root)
    if (x, y, w, h) != (0.0, 0.0, 24.0, 24.0):
        scale = min(24 / w, 24 / h)
        tx, ty = (24 - w * scale) / 2 - x * scale, (24 - h * scale) / 2 - y * scale
        inner = (f'<g transform="translate({_fmt(tx)} {_fmt(ty)}) scale({_fmt(scale)})" '
                 f'stroke-width="{_fmt(STROKE_WIDTH / scale)}">{inner}</g>')
    return CleanIcon(inner, shapes)


def clean_name(raw: Optional[str], filename: Optional[str] = None) -> str:
    """The name the admin gave, else the file's name without its extension."""
    name = " ".join((raw or "").split())
    if not name and filename:
        name = " ".join(re.sub(r"\.svg$", "", filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1], flags=re.I).replace("_", " ").replace("-", " ").split())
    if not name:
        raise IconError("no_name")
    if len(name) > MAX_NAME_LENGTH:
        raise IconError("name_long")
    return name


def all_icons(session: Session) -> list[RequestIcon]:
    return list(session.exec(select(RequestIcon).order_by(RequestIcon.name, RequestIcon.id)).all())


def custom_markups(session: Session) -> dict[int, str]:
    """Every uploaded icon's cleaned markup by id: what `icon_markup` draws from."""
    return {icon.id: icon.elements for icon in session.exec(select(RequestIcon)).all()}


def add_icon(session: Session, uploader: User, name: Optional[str], filename: Optional[str], data: bytes) -> RequestIcon:
    """Cleans and stores an upload and audits it; the caller commits. Raises IconError."""
    cleaned = clean_svg(data)
    icon = RequestIcon(name=clean_name(name, filename), elements=cleaned.elements, uploaded_by_id=uploader.id)
    session.add(icon)
    session.flush()
    log_action(session, uploader.email, "request_icon", icon.id, "uploaded", icon.name)
    return icon


def types_using(session: Session, icon_id: int) -> list[RequestType]:
    return list(session.exec(select(RequestType).where(RequestType.icon == custom_icon_name(icon_id)).order_by(RequestType.name)).all())


def delete_icon(session: Session, actor: User, icon: RequestIcon) -> None:
    """Removes an uploaded icon and audits it; refused (IconError) while a request type uses it. The caller commits. (There is no
    foreign key from a request type to its icon; a type saved at the very moment its icon is deleted would show the generic icon.)"""
    using = types_using(session, icon.id)
    if using:
        raise IconError("in_use")
    log_action(session, actor.email, "request_icon", icon.id, "deleted", icon.name)
    session.delete(icon)
