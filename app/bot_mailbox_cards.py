"""The Adaptive Cards of the Teams mailbox change flow (#454; tracker #305): what the bot shows a person who sets up a mailbox change
in their chat. Built here, shaped by `app.bot_cards.card_shell`; the answers to their buttons are app/teams_mailbox.py.

The cards, in the order a person meets them:

- `menu_card` "What do you need?": Forward my mail, Give someone access to my mailbox, Someone else's mailbox (only the kinds a request type
  offers); `other_card` is the second step of the last one (forward their mail, or give access to it).
- `form_card`: the form, the fields the portal has: the people (Teams people picker, `choices.data` with a `Data.Query` on
  `graph.microsoft.com/users`), whose mailbox (someone else's only), which access (access only), Start (Now or a date and a quarter hour) and End.
  A refusal comes back on the same card with an error line and what was typed kept.
- `warning_card`: Full access and Send As only; the portal's red words (`portal_mailbox.access_warning`), an "I understand" tick box and Confirm.
- `confirmation_card`: the reference, what was set up in plain words (`portal_mailbox.view`), with Cancel while a change has not started
  and Stop now while it is on. `stopped_card`/`note_card` replace a card once a press has been answered.
- `started_card`: the "it has started" notice in the chat, with Stop now.

Every word a person typed or a directory gave (a name, a subject) goes through `app.teams.plain`. The people in a card are object ids the person
picked: the server fetches them again on submit, so the card's data only ever says what was typed, never who anyone is (app/teams_mailbox.py).
"""

from typing import Optional

from app.bot_cards import (
    VERB_MBX_BACK, VERB_MBX_CANCEL, VERB_MBX_CONFIRM, VERB_MBX_MENU, VERB_MBX_START, VERB_MBX_STOP, VERB_MBX_SUBMIT,
    card_shell, portal_action,
)
from app.models import Ticket
from app.portal_mailbox import MAX_PEOPLE, QUARTER_TIMES, ChangeView
from app.teams import plain

PEOPLE_DATASET = "graph.microsoft.com/users"  # the Teams people picker: the choice values are the people's Entra object ids
NO_ONE = "none"  # the value of the placeholder choice shown before anyone is picked; the server ignores it
FORM_FIELDS = ("people", "owner", "what", "start_mode", "start_date", "start_time", "end_date", "end_time")  # the input ids of the form card

ACCESS_CHOICES = [
    {"title": "Full access (read all the mail in the mailbox)", "value": "full_access"},
    {"title": "Send As (send email that appears to come from the mailbox)", "value": "send_as"},
    {"title": "Both", "value": "both"},
]

def _text(text: str, **fields) -> dict:
    return {"type": "TextBlock", "text": text, "wrap": True, **fields}


def wide(card: dict) -> dict:
    """Version 1.5 and the full width Teams gives a card with a form: the people picker needs both."""
    card["version"] = "1.5"
    card["msteams"] = {"width": "Full"}
    return card


def help_card(text: str) -> dict:
    """The bot's welcome (what it answers to "help" and to an empty message) with the way in to a mailbox change."""
    return card_shell([_text(text)], [{"type": "Action.Execute", "title": "Set up a mailbox change", "verb": VERB_MBX_MENU, "data": {}}])


def menu_card(forward: bool, access: bool, other: bool) -> dict:
    """Card 1, "What do you need?": a button for each kind that is on offer."""
    actions = []
    if forward:
        actions.append({"type": "Action.Execute", "title": "Forward my mail", "verb": VERB_MBX_START, "data": {"k": "forwarding", "w": "mine"}})
    if access:
        actions.append({"type": "Action.Execute", "title": "Give someone access to my mailbox", "verb": VERB_MBX_START, "data": {"k": "access", "w": "mine"}})
    if other:
        actions.append({"type": "Action.Execute", "title": "Someone else's mailbox", "verb": VERB_MBX_START, "data": {"k": "other"}})
    return card_shell([_text("What do you need?", weight="Bolder")], actions)


def other_card(forward: bool, access: bool) -> dict:
    """The second step of "Someone else's mailbox": what is wanted of it. These need approval from the mailbox owner or IT."""
    actions = []
    if forward:
        actions.append({"type": "Action.Execute", "title": "Forward their mail", "verb": VERB_MBX_START, "data": {"k": "forwarding", "w": "other"}})
    if access:
        actions.append({"type": "Action.Execute", "title": "Give access to their mailbox", "verb": VERB_MBX_START, "data": {"k": "access", "w": "other"}})
    actions.append({"type": "Action.Execute", "title": "Back", "verb": VERB_MBX_MENU, "data": {}})
    body = [
        _text("Someone else's mailbox", weight="Bolder"),
        _text("This needs approval from the owner of the mailbox or from IT Support.", isSubtle=True),
    ]
    return card_shell(body, actions)


def _people_input(id: str, label: str, oids: list[str], names: dict[str, str], multi: bool) -> list:
    choices = [{"title": plain(names.get(oid) or oid), "value": oid} for oid in oids] or [{"title": "Start typing a name", "value": NO_ONE}]
    field = {
        "type": "Input.ChoiceSet", "id": id, "label": label, "isMultiSelect": multi, "style": "filtered", "choices": choices,
        "choices.data": {"type": "Data.Query", "dataset": PEOPLE_DATASET},
        "placeholder": "Search for a person",
    }
    if oids:
        field["value"] = ",".join(oids)
    return [field]


def form_card(
    kind: str, whose: str, *, zone: str, max_days: int, values: dict, names: dict[str, str], owner_name: str = "", error: str = "",
) -> dict:
    """The form for one kind ("forwarding" or "access") and whose mailbox ("mine" or "other"). `values` is what was typed (the input ids of
    FORM_FIELDS; a list of object ids for "people"), shown again after a refusal; `names` says what to call each object id."""
    forwarding = kind == "forwarding"
    mine = whose == "mine"
    if forwarding:
        title = "Forward my mail" if mine else "Forward someone else's mail"
    else:
        title = "Give someone access to my mailbox" if mine else "Give access to someone else's mailbox"
    body: list = [_text(title, weight="Bolder", size="Medium")]
    if error:
        body.append({"type": "Container", "style": "attention", "items": [_text(plain_long(error), weight="Bolder")]})
    if not mine:
        owner = values.get("owner") or ""
        body += _people_input("owner", "Whose mailbox is it?", [owner] if owner else [], {owner: owner_name} if owner and owner_name else {}, False)
    people = list(values.get("people") or [])
    if mine:
        label = f"Who should get a copy of your mail? (up to {MAX_PEOPLE})" if forwarding else f"Who should have access? (up to {MAX_PEOPLE})"
    else:
        label = f"{'Forward their mail to' if forwarding else 'Give access to'} (up to {MAX_PEOPLE}; leave empty for yourself)"
    body += _people_input("people", label, people, names, True)
    if not forwarding:
        body.append({
            "type": "Input.ChoiceSet", "id": "what", "label": "What can they do?", "style": "expanded", "choices": ACCESS_CHOICES,
            "value": values.get("what") if values.get("what") in ("full_access", "send_as", "both") else "full_access",
        })
    start_time = values.get("start_time") if values.get("start_time") in QUARTER_TIMES else "09:00"
    end_time = values.get("end_time") if values.get("end_time") in QUARTER_TIMES else "17:00"
    times = [{"title": t, "value": t} for t in QUARTER_TIMES]
    body += [
        {
            "type": "Input.ChoiceSet", "id": "start_mode", "label": "Start", "style": "expanded",
            "choices": [{"title": "Now", "value": "now"}, {"title": "On a date and time", "value": "later"}],
            "value": "later" if values.get("start_mode") == "later" else "now",
        },
        {"type": "Input.Date", "id": "start_date", "label": "Start date (only if not Now)", "value": values.get("start_date") or ""},
        {"type": "Input.ChoiceSet", "id": "start_time", "label": "Start time", "style": "compact", "choices": times, "value": start_time},
        {"type": "Input.Date", "id": "end_date", "label": "End date (required)", "value": values.get("end_date") or ""},
        {"type": "Input.ChoiceSet", "id": "end_time", "label": "End time", "style": "compact", "choices": times, "value": end_time},
        _text(f"Times are in your time zone, {plain(zone)}. It can last at most {max_days} days.", isSubtle=True),
    ]
    actions = [
        {"type": "Action.Execute", "title": "Set it up" if forwarding else "Continue", "verb": VERB_MBX_SUBMIT, "data": {"k": kind, "w": whose}, "style": "positive"},
        {"type": "Action.Execute", "title": "Back", "verb": VERB_MBX_MENU, "data": {}, "associatedInputs": "none"},
    ]
    return wide(card_shell(body, actions))


def warning_card(words: str, data: dict, error: str = "") -> dict:
    """The warning for Full access and Send As, in the portal's words, before anything is raised. Confirm carries the form as it was
    typed (`data`, a dict of strings); the tick box is read by the server, which refuses Confirm without it. Back returns to the form."""
    body: list = [
        {"type": "Container", "style": "attention", "items": [
            _text("Before you continue", weight="Bolder"),
            _text(plain_long(words)),
        ]},
    ]
    if error:
        body.append(_text(plain_long(error), weight="Bolder", color="Attention"))
    body.append({"type": "Input.Toggle", "id": "understand", "title": "I understand", "valueOn": "1", "valueOff": "0", "value": "0",
        "isRequired": True, "errorMessage": "Tick the box to confirm",
    })
    actions = [
        {"type": "Action.Execute", "title": "Confirm", "verb": VERB_MBX_CONFIRM, "data": data, "style": "positive"},
        {"type": "Action.Execute", "title": "Change something", "verb": VERB_MBX_BACK, "data": data, "associatedInputs": "none"},
    ]
    return wide(card_shell(body, actions))


def plain_long(text: str) -> str:
    """Words made by the app (with names in them) for a card: the markdown that could make a link is escaped, the length is not cut."""
    return text.replace("[", "\\[").replace("]", "\\]")


def confirmation_card(ticket: Ticket, views: list[ChangeView], approval_note: str = "", note: str = "") -> dict:
    """What the bot answers when a request has been raised (or when a button on it is pressed): the reference, what was set up in plain
    words, and the buttons that still apply (Cancel while a change has not started, Stop now while it is on). `note` is why a press did
    nothing, or what it did."""
    body: list = [_text(f"{ticket.reference} {plain(ticket.subject)}", weight="Bolder")]
    if note:
        body.append(_text(plain_long(note), weight="Bolder"))
    for view in views:
        facts = [{"title": plain(title), "value": plain(value)} for title, value in view.rows] + [{"title": "Status", "value": plain(view.state)}]
        body.append({
            "type": "Container", "separator": True,
            "items": [_text(plain(view.heading), weight="Bolder"), {"type": "FactSet", "facts": facts}, _text(plain_long(view.line), isSubtle=True)],
        })
    if approval_note:
        body.append(_text(plain_long(approval_note), isSubtle=True))
    data = {"t": ticket.number}
    actions = []
    if any(v.can_cancel for v in views):
        actions.append({"type": "Action.Execute", "title": "Cancel this request", "verb": VERB_MBX_CANCEL, "data": data, "style": "destructive"})
    if any(v.can_stop for v in views):
        actions.append({"type": "Action.Execute", "title": "Stop now", "verb": VERB_MBX_STOP, "data": data, "style": "destructive"})
    return card_shell(body, [*actions, *portal_action(ticket)])


def note_card(text: str, ticket: Optional[Ticket] = None) -> dict:
    """What replaces a card once a press has been answered, with no buttons, so a second press does nothing."""
    return card_shell([_text(plain_long(text))], portal_action(ticket) if ticket is not None else None)


def started_card(text: str, ticket: Ticket) -> dict:
    """The "it has started" notice as a card: the same words as the email, with Stop now while the change is on."""
    data = {"t": ticket.number}
    actions = [{"type": "Action.Execute", "title": "Stop now", "verb": VERB_MBX_STOP, "data": data, "style": "destructive"}, *portal_action(ticket)]
    return card_shell([_text(plain_long(text))], actions)
