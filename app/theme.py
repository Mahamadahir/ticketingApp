"""The colour theme (9A): a per-person setting. System (the default, stored as None) follows the browser's
`prefers-color-scheme`; Light and Dark are fixed. The server writes the choice as a class on <html> (base.html), so
the page never flashes the wrong theme on load; System needs no script, a CSS media query does it."""

from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

from app.models import User

SYSTEM, LIGHT, DARK = "system", "light", "dark"
THEMES = (SYSTEM, LIGHT, DARK)
LABELS = {SYSTEM: "System", LIGHT: "Light", DARK: "Dark"}
# The top-bar button steps through them in this order.
_NEXT = {SYSTEM: LIGHT, LIGHT: DARK, DARK: SYSTEM}

DEFAULT_RETURN = "/settings/notifications"


def theme_for(user: Optional[User]) -> str:
    """The person's theme: system, light or dark. Anyone not signed in, or with nothing stored, gets System."""
    stored = getattr(user, "theme", None)
    return stored if stored in (LIGHT, DARK) else SYSTEM


def next_theme(current: str) -> str:
    return _NEXT.get(current, SYSTEM)


def set_theme(user: User, value: str) -> bool:
    """Saves the choice; False (nothing changed) for a value that is not one of THEMES. System is stored as None."""
    if value not in THEMES:
        return False
    user.theme = None if value == SYSTEM else value
    return True


# The query keys kept when the theme button sends the person back to the page they were on. Only keys that never hold a
# person's search or name: a free-text filter (q, requester, assignee, ...) is dropped. `saved` is the notice My settings
# shows after saving. Declared once, here.
RETURN_QUERY_KEYS = frozenset({
    "tab", "view", "status", "page", "sort", "dir", "team_id", "source", "mine", "untriaged", "saved", "aliases",
})


def safe_return(path: str, default: str = DEFAULT_RETURN) -> str:
    """Where to go after a change: only a path on this site (never another site, a scheme or a protocol-relative link).
    The query keeps only RETURN_QUERY_KEYS."""
    if not path.startswith("/") or path.startswith("//") or "\\" in path or any(ord(c) < 32 for c in path):
        return default
    parts = urlsplit(path)
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k in RETURN_QUERY_KEYS]
    return f"{parts.path}?{urlencode(kept)}" if kept else parts.path


def back_to(return_to: str, default: str, **added: str) -> str:
    """Where a form that redirects goes: the page it was on (`return_to`, a hidden field the page sets with return_here), else
    `default`, with `added` (a notice such as ?cleared=3) appended."""
    target = safe_return(return_to, default) if return_to else default
    return f"{target}{'&' if '?' in target else '?'}{urlencode(added)}" if added else target


def return_target(path: str, query: str = "") -> str:
    """The page the theme button was pressed on: its path and the allow-listed part of its query."""
    return safe_return(f"{path}?{query}" if query else path)
