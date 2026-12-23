"""Team activity decides "agent work" from an allow-list (#270). Every ticket event type must be put on one of the two lists,
so adding one forces the choice (#340)."""

import ast
import importlib
import pathlib
import pkgutil

import app
from app.team_activity import AGENT_ONLY_EVENTS, ROLE_BASED_EVENTS

# Named EVENT_ but not an event type: the reason text a requester's reply gives when it reopens a ticket.
NOT_EVENT_TYPES = {("app.thanks_rules", "EVENT_REOPENED_BY_REPLY")}


def event_types():
    """Every EVENT_* string in the application, by value."""
    found = {}
    for info in pkgutil.walk_packages(app.__path__, "app."):
        for name, value in vars(importlib.import_module(info.name)).items():
            if name.startswith("EVENT_") and isinstance(value, str) and (info.name, name) not in NOT_EVENT_TYPES:
                found[value] = name
    return found


def test_every_event_type_is_classified():
    found = event_types()
    unclassified = {name for value, name in found.items() if value not in AGENT_ONLY_EVENTS + ROLE_BASED_EVENTS}
    assert not unclassified, "Add these to AGENT_ONLY_EVENTS or ROLE_BASED_EVENTS in app/team_activity.py"


def test_the_lists_name_only_real_event_types_once():
    listed = AGENT_ONLY_EVENTS + ROLE_BASED_EVENTS
    assert len(listed) == len(set(listed))
    assert set(listed) <= set(event_types())


def test_no_event_is_recorded_under_a_bare_string():
    """The scan above sees constants only, so a type written straight into the call would never be asked about."""
    bare = []
    for path in pathlib.Path(app.__path__[0]).rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "record_event"):
                continue
            given = node.args[2:3] + [k.value for k in node.keywords if k.arg == "event_type"]
            for arg in given:
                choices = [arg.body, arg.orelse] if isinstance(arg, ast.IfExp) else [arg]
                bare += [f"{path.name}:{node.lineno}" for c in choices if isinstance(c, ast.Constant)]
    assert not bare, "Give the event type an EVENT_* constant"
