"""The action chips of the agent ticket page (#254): which actions the header offers for a ticket in its present state, and
which card each one opens.

This decides only what to DRAW. Whether a person may really do an action is decided where it always was (app/visibility.py,
app/permissions.py and each service's own check, which the route runs again when the form is posted); the page passes the
answers in as plain booleans so the rules for the row can be read, and tested, in one place:

- Reply to user (only once triaged) and Add note come first.
- An untriaged ticket offers Triage in place of Re-assign and Escalate; a triaged one offers Re-assign and Escalate.
- A ticket at the MSP offers Take back in place of Send to MSP.
- Link and Split only when the agent may do them.
- Record a review (#424) on a triaged, unfinished problem the agent works, after Link and Split.
- Set up mailbox change (#364) after them, on a triaged Service Request with no live mailbox change (`agent_mailbox.card_offered`).
- Resolve is the one primary button; once the ticket is resolved it is Reopen (or Reclose).
- Backdate, Merge into... (#381) and Close sit under the small more button.
- A ticket whose scheduled mailbox change failed for good (#307) offers Try again, Done by hand and (only after a failed start)
  Cancel change, right after the composers, to whoever can work it.

A chip is a link to `?action=<key>` (so it works without scripts); with htmx it opens the same card in place. The key is
also the name of the card, so a stale or invented `?action=` opens nothing."""

from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class Chip:
    key: str
    label: str
    primary: bool = False
    post: bool = False  # a plain button that acts at once (Assign to me), not a link to a card


@dataclass
class Chips:
    row: list[Chip] = field(default_factory=list)  # left to right, Reply to user and Add note first
    primary: Optional[Chip] = None  # Resolve, Reopen or Reclose (Triage is the primary chip of an untriaged ticket)
    more: list[Chip] = field(default_factory=list)  # under the small more button

    def keys(self) -> list[str]:
        """Every card this ticket may open, in the order drawn."""
        keys = [c.key for c in self.row if not c.post]
        if self.primary is not None:
            keys.append(self.primary.key)
        return keys + [c.key for c in self.more]


# The card's heading and the name the presence strip shows while it is open ("Bob is re-assigning"). The composers (email,
# note) have no name: they only count once something is typed (app/static/ticket-presence.js).
CARDS: dict[str, tuple[str, str]] = {
    "email": ("Reply to the requester", ""),
    "note": ("Add a note", ""),
    "triage": ("Triage", "triaging it"),
    "assign": ("Assign without triaging", "assigning"),
    "reassign": ("Re-assign", "re-assigning"),
    "escalate": ("Escalate", "escalating"),
    "msp": ("Send to the MSP", "sending to the MSP"),
    "takeback": ("Take back from the MSP", "taking it back from the MSP"),
    "link": ("Link under a major incident or problem", "linking it"),
    "split": ("Split ticket", "splitting it"),
    "backdate": ("Backdate (log after the fact)", "backdating it"),
    "merge": ("Merge into another ticket", "merging it"),
    "close": ("Close", "closing it"),
    "resolve": ("Resolve", "resolving"),
    "reopen": ("Reopen", "reopening"),
    "reclose": ("Reclose", "reclosing"),
    # A scheduled mailbox change that failed for good (app/mailbox_changes.py, #307)
    "mbx_retry": ("Try the mailbox change again", "retrying the mailbox change"),
    "mbx_done": ("Mailbox change done by hand", "settling the mailbox change by hand"),
    "mbx_cancel": ("Cancel the mailbox change", "cancelling the mailbox change"),
    # An agent ends a change that is on, or drops one that has not started (#517)
    "mbx_stop": ("Stop the mailbox change now", "stopping the mailbox change"),
    "mbx_drop": ("Cancel the scheduled mailbox change", "cancelling the scheduled mailbox change"),
    # Setting one up for a request that arrived by email or Teams (app/agent_mailbox.py, #364)
    "mailbox": ("Set up mailbox change", "setting up a mailbox change"),
    # A problem's Next review (app/problem_reviews.py, #424)
    "review": ("Record a review", "recording a review"),
}


def action_chips(
    *,
    can_work: bool,
    can_note: bool,
    triaged: bool,  # triaged_at is set
    triaged_actions: bool,  # triaged and not waiting for approval: Resolve, Reopen, Reclose and Close are about this
    can_triage: bool,
    is_super_admin: bool,
    can_self_assign: bool,
    assigned: bool,
    can_reassign: bool,
    with_msp: bool,
    can_take_back: bool,
    can_link: bool,
    can_split: bool,
    can_resolve: bool,
    can_reopen: bool,
    can_reclose: bool,
    can_close: bool,
    can_backdate: bool,
    can_merge: bool = False,  # an open ticket the agent works that has not been merged (#381); the card says if it cannot be merged
    mailbox_phase: Optional[str] = None,  # "start" or "removal" when a scheduled mailbox change on this ticket failed for good
    can_mailbox: bool = False,  # a triaged Service Request with no live mailbox change (app/agent_mailbox.py card_offered)
    can_review: bool = False,  # a triaged, unfinished problem (app/problem_reviews.py review_offered)
    mailbox_can_stop: bool = False,  # a mailbox change on this ticket is on (#517)
    mailbox_can_drop: bool = False,  # a mailbox change on this ticket is scheduled and has not started (#517)
) -> Chips:
    chips = Chips()
    if can_work and triaged:  # email to the requester is unavailable before triage (app/messages.py)
        chips.row.append(Chip("email", "Reply to user"))
    if can_note:
        chips.row.append(Chip("note", "Add note"))
    if can_work and mailbox_phase:
        # Settling a failed mailbox change comes right after the composers: it is what the ticket is waiting for. Cancel only
        # when nothing was ever made (after a failed removal Exchange may still hold the change).
        chips.row.append(Chip("mbx_retry", "Try again"))
        chips.row.append(Chip("mbx_done", "Done by hand"))
        if mailbox_phase == "start":
            chips.row.append(Chip("mbx_cancel", "Cancel change"))
    if can_work and mailbox_can_stop:
        chips.row.append(Chip("mbx_stop", "Stop mailbox change"))
    if can_work and mailbox_can_drop:
        chips.row.append(Chip("mbx_drop", "Cancel mailbox change"))
    if not can_work:
        if can_triage:
            # Any agent can triage an untriaged ticket they can see (visibility.may_triage), without working it.
            chips.row.append(Chip("triage", "Triage", primary=True))
        return chips  # otherwise read-only: a note while the ticket is untriaged, and nothing else

    if not assigned and can_self_assign:
        chips.row.append(Chip("assign_me", "Assign to me", post=True))
    if can_triage:
        # An untriaged ticket has no Resolve, so the one thing to do next is the primary button.
        chips.row.append(Chip("triage", "Triage", primary=True))
        if is_super_admin:
            chips.row.append(Chip("assign", "Assign"))
    else:
        if can_reassign:
            chips.row.append(Chip("reassign", "Re-assign" if assigned else "Assign"))
        if triaged:
            chips.row.append(Chip("escalate", "Escalate"))

    if with_msp:
        if can_take_back:
            chips.row.append(Chip("takeback", "Take back"))
    else:
        chips.row.append(Chip("msp", "Send to MSP"))
    if can_link:
        chips.row.append(Chip("link", "Link"))
    if can_split:
        chips.row.append(Chip("split", "Split"))
    if can_review:
        chips.row.append(Chip("review", "Record a review"))
    if can_mailbox:
        chips.row.append(Chip("mailbox", "Set up mailbox change"))

    if triaged_actions and can_resolve:
        chips.primary = Chip("resolve", "Resolve", primary=True)
    elif triaged_actions and can_reopen:
        chips.primary = Chip("reopen", "Reopen", primary=True)
    elif triaged_actions and can_reclose:
        chips.primary = Chip("reclose", "Reclose", primary=True)
    if triaged_actions and can_reclose and (chips.primary is None or chips.primary.key != "reclose"):
        chips.row.append(Chip("reclose", "Reclose"))  # a reopened ticket that is open again can be closed again as well as resolved

    if can_backdate:
        chips.more.append(Chip("backdate", "Backdate"))
    if can_merge:
        chips.more.append(Chip("merge", "Merge into..."))
    if triaged_actions and can_close:
        chips.more.append(Chip("close", "Close"))
    return chips
