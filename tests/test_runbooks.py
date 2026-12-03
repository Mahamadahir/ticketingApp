"""The Azure Automation runbooks (infra/runbooks) and what ties them to the app and the Bicep.

Static checks always run. The behaviour checks run each built runbook in PowerShell against fake Exchange cmdlets
(tests/runbooks/harness.ps1) and are skipped where `pwsh` is not installed (CI's Ubuntu runners have it). What real
Exchange does is a staging check (docs/azure-setup.md).
"""

import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app import mailbox_executor_azure as azure

ROOT = Path(__file__).resolve().parent.parent
RUNBOOK_DIR = ROOT / "infra" / "runbooks"
HARNESS = ROOT / "tests" / "runbooks" / "harness.ps1"

_spec = importlib.util.spec_from_file_location("build_runbooks", ROOT / "tools" / "build_runbooks.py")
build_runbooks = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_runbooks)

ORG = "contoso.onmicrosoft.com"


def param_names(text: str) -> list[str]:
    block = re.search(r"\bparam\s*\((.*?)\n\)", text, re.S).group(1)
    return re.findall(r"\$([A-Za-z]+)\b", block.replace("[Parameter(Mandatory)]", ""))


# ---- static: names and parameters line up -------------------------------------------------------------------------------


def test_every_runbook_the_app_can_start_exists_and_nothing_else_does():
    names = {p.stem for p in build_runbooks.runbook_files()}
    assert names == set(azure.ALLOWED_RUNBOOKS)


def test_the_bicep_creates_exactly_these_runbooks():
    bicep = (ROOT / "infra" / "modules" / "automation.bicep").read_text(encoding="utf-8")
    listed = set(re.findall(r"^\s+'([A-Za-z]+-[A-Za-z]+)'$", bicep.split("var runbookNames = [")[1].split("]")[0], re.M))
    assert listed == set(azure.ALLOWED_RUNBOOKS)


@pytest.mark.parametrize(("kind", "action"), sorted(azure.RUNBOOKS))
def test_the_job_parameters_are_the_runbooks_parameters(kind, action):
    request = azure.ChangeRequest("7", kind, "owner@contoso.com", "target@contoso.com")
    job = azure.job_request(request, action, ORG)
    text = (RUNBOOK_DIR / f"{job.runbook}.ps1").read_text(encoding="utf-8")
    assert set(job.parameters) == set(param_names(text))


@pytest.mark.parametrize("kind", azure.KINDS)
def test_the_read_job_parameters_are_the_read_runbooks_parameters(kind):
    request = azure.ChangeRequest("7", kind, "owner@contoso.com", "target@contoso.com")
    job = azure.job_request(request, "read", ORG)
    text = (RUNBOOK_DIR / f"{job.runbook}.ps1").read_text(encoding="utf-8")
    assert set(job.parameters) <= set(param_names(text))
    assert ("ChangeId" in job.parameters) == (kind == "forwarding")
    assert "KeepCopy" not in job.parameters and "KeepCopy" not in text


@pytest.mark.parametrize("path", build_runbooks.runbook_files(), ids=lambda p: p.stem)
def test_each_runbook_includes_the_helpers_once_and_builds(path):
    built = build_runbooks.build(path)
    assert "# @include" not in built
    assert "function Invoke-MailboxRunbook" in built
    assert built.index("param(") < built.index("function Invoke-MailboxRunbook")  # param stays the first statement
    assert "Connect-ExchangeOnline -ManagedIdentity -Organization $Organization" in built


@pytest.mark.parametrize("path", sorted(RUNBOOK_DIR.glob("*.ps1")), ids=lambda p: p.stem)
def test_no_runbook_runs_text_it_was_given_or_holds_a_secret(path):
    text = path.read_text(encoding="utf-8")
    for forbidden in ("Invoke-Expression", "iex ", "Add-Type", "Start-Process", "-Credential", "ConvertTo-SecureString", "password", "secret"):
        assert forbidden.lower() not in text.lower(), forbidden


def test_a_runbook_without_the_include_line_is_refused(tmp_path):
    bad = tmp_path / "Bad.ps1"
    bad.write_text("param()\n", encoding="utf-8")
    with pytest.raises(ValueError):
        build_runbooks.build(bad, tmp_path)


# ---- behaviour: the built runbooks against fake Exchange ------------------------------------------------------------------

needs_pwsh = pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell (pwsh) is not installed")


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("runbooks")
    for path in build_runbooks.runbook_files():
        (out / path.name).write_text(build_runbooks.build(path), encoding="utf-8", newline="\n")
    return out


def run(built, tmp_path, runbook, params, **scenario):
    scenario = {"params": {"Organization": ORG, **params}, "mailboxes": {}, "recipients": [], **scenario}
    file = tmp_path / "scenario.json"
    file.write_text(json.dumps(scenario), encoding="utf-8")
    done = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(HARNESS), "-Script", str(built / f"{runbook}.ps1"), "-Scenario", str(file)],
        capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    state = json.loads(lines[-1].removeprefix("STATE "))
    assert lines[-1].startswith("STATE ")
    # The one JSON object is the last thing the runbook wrote, and the only thing besides our STATE line.
    assert len(lines) == 2, done.stdout
    return json.loads(lines[0]), state


OWNER, TARGET = "a@contoso.com", "b@contoso.com"
THIRD = "c@contoso.com"
FWD = {"Mailbox": OWNER, "Target": TARGET, "ChangeId": "42"}
BOXES = {OWNER: {"forwarding": "", "keep_copy": False}}


def rule(name, *to, enabled=True):
    return {"name": name, "redirect_to": list(to), "enabled": enabled}


def rules_of(state, mailbox=OWNER):
    return [(r["name"], r["redirect_to"], r["enabled"]) for r in state["mailboxes"][mailbox]["rules"]]


def with_rules(state, mailbox=OWNER):
    return {mailbox: {"forwarding": "", "keep_copy": False, "rules": state["mailboxes"][mailbox]["rules"]}}


RULE42 = rule("IT Support forwarding #42", TARGET)


@needs_pwsh
def test_set_forwarding_makes_one_inbox_rule_connects_as_the_managed_identity_and_reads_back(built, tmp_path):
    result, state = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=BOXES, recipients=[TARGET])
    assert result["outcome"] == "succeeded"
    assert result["found"]["present"] is True and result["found"]["forwarding_to"] == TARGET
    assert result["found"]["rule_name"] == "IT Support forwarding #42"
    assert rules_of(state) == [("IT Support forwarding #42", [TARGET], True)]
    assert state["mailboxes"][OWNER]["forwarding"] == ""  # Set-Mailbox is never called to forward
    assert "Set-Mailbox" not in state["called"] and "keep_copy" not in result["found"]
    assert state["connect"] == {"managed_identity": True, "organization": ORG}
    assert state["called"][-1] == "Disconnect-ExchangeOnline"


@needs_pwsh
def test_two_changes_on_one_mailbox_make_two_rules_and_removing_one_leaves_the_other(built, tmp_path):
    first, state = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=BOXES, recipients=[TARGET, THIRD])
    assert first["outcome"] == "succeeded"
    second, state = run(built, tmp_path, "Set-MailForwarding", {**FWD, "Target": THIRD, "ChangeId": "43"}, mailboxes=with_rules(state), recipients=[TARGET, THIRD])
    assert second["outcome"] == "succeeded"
    # The newest rule goes in at the top (priority 1).
    assert rules_of(state) == [("IT Support forwarding #43", [THIRD], True), ("IT Support forwarding #42", [TARGET], True)]
    gone, state = run(built, tmp_path, "Clear-MailForwarding", FWD, mailboxes=with_rules(state), recipients=[TARGET, THIRD])
    assert gone["outcome"] == "succeeded" and gone["found"]["rule_exists"] is False
    assert rules_of(state) == [("IT Support forwarding #43", [THIRD], True)]


@needs_pwsh
def test_set_forwarding_already_set_is_success_without_a_write(built, tmp_path):
    boxes = {OWNER: {"forwarding": "", "keep_copy": False, "rules": [RULE42]}}
    result, state = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=boxes, recipients=[TARGET])
    assert result["outcome"] == "succeeded"
    assert "New-InboxRule" not in state["called"] and "Remove-InboxRule" not in state["called"]
    assert rules_of(state) == [("IT Support forwarding #42", [TARGET], True)]


@needs_pwsh
@pytest.mark.parametrize("existing", [rule("IT Support forwarding #42", TARGET, enabled=False), rule("IT Support forwarding #42", THIRD)])
def test_set_forwarding_replaces_a_disabled_or_retargeted_rule_of_the_same_change(built, tmp_path, existing):
    boxes = {OWNER: {"forwarding": "", "keep_copy": False, "rules": [existing]}}
    result, state = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=boxes, recipients=[TARGET, THIRD])
    assert result["outcome"] == "succeeded"
    assert rules_of(state) == [("IT Support forwarding #42", [TARGET], True)]


@needs_pwsh
def test_set_forwarding_leaves_the_persons_own_rules_and_other_changes_alone(built, tmp_path):
    mine = rule("Newsletters to a folder", "someone@contoso.com")
    other = rule("IT Support forwarding #7", THIRD)
    boxes = {OWNER: {"forwarding": "", "keep_copy": False, "rules": [mine, other]}}
    _, state = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=boxes, recipients=[TARGET, THIRD, "someone@contoso.com"])
    assert [r[0] for r in rules_of(state)] == ["IT Support forwarding #42", "Newsletters to a folder", "IT Support forwarding #7"]


@needs_pwsh
def test_set_forwarding_that_exchange_does_not_show_is_a_mismatch(built, tmp_path):
    result, _ = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=BOXES, recipients=[TARGET], ignore=["New-InboxRule"])
    assert result["outcome"] == "mismatch" and result["error_category"] == "mismatch"
    assert result["found"]["present"] is False


@needs_pwsh
@pytest.mark.parametrize(
    ("params", "category"),
    [
        ({**FWD, "Mailbox": "not-an-address"}, "invalid_parameter"),
        ({**FWD, "Target": "x@y.com; Remove-Mailbox -Identity z"}, "invalid_parameter"),
        ({**FWD, "Target": OWNER}, "invalid_parameter"),
        ({**FWD, "ChangeId": "maybe"}, "invalid_parameter"),
        ({**FWD, "ChangeId": "42; Remove-Mailbox"}, "invalid_parameter"),
        ({**FWD, "ChangeId": "-1"}, "invalid_parameter"),
        ({**FWD, "Target": "ghost@contoso.com"}, "not_found"),
    ],
)
def test_bad_parameters_and_unknown_recipients_are_permanent_and_change_nothing(built, tmp_path, params, category):
    result, state = run(built, tmp_path, "Set-MailForwarding", params, mailboxes=BOXES, recipients=[TARGET])
    assert result["outcome"] == "permanent" and result["error_category"] == category
    assert state["mailboxes"][OWNER] == {**BOXES[OWNER], "rules": []}
    assert not [c for c in state["called"] if c in ("Set-Mailbox", "New-InboxRule", "Remove-InboxRule")]


@needs_pwsh
def test_an_organization_that_is_not_an_onmicrosoft_name_is_refused_before_connecting(built, tmp_path):
    result, state = run(built, tmp_path, "Set-MailForwarding", {**FWD, "Organization": "evil.example.com"}, mailboxes=BOXES, recipients=[TARGET])
    assert result["outcome"] == "permanent" and result["error_category"] == "invalid_parameter"
    assert "Connect-ExchangeOnline" not in state["called"]


@needs_pwsh
@pytest.mark.parametrize(
    ("message", "outcome", "category"),
    [
        ("The remote server returned an error: (429) Too Many Requests.", "retryable", "throttled"),
        ("The operation has timed out.", "retryable", "timeout"),
        ("The role assigned to application x isn't supported in this scenario.", "permanent", "access_denied"),
        ("Insufficient permissions to run this command.", "permanent", "access_denied"),
        # Exchange's words for a mailbox outside the role group's recipient write scope (seen on staging, 26 Nov 2026).
        ("The operation on mailbox \"Ticketing scope test\" failed because it's out of the current user's write scope. "
         "'Ticketing scope test' isn't within your current write scopes. Can't perform save operation.", "permanent", "access_denied"),
        ("Something nobody has seen before", "retryable", "unknown"),
    ],
)
def test_errors_are_classified_in_the_runbook(built, tmp_path, message, outcome, category):
    result, _ = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=BOXES, recipients=[TARGET], fail={"New-InboxRule": message})
    assert result["outcome"] == outcome and result["error_category"] == category
    assert result["error"] == message


@needs_pwsh
def test_a_connection_failure_is_classified_too(built, tmp_path):
    result, state = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=BOXES, recipients=[TARGET], fail={"Connect-ExchangeOnline": "Unauthorized"})
    assert result["outcome"] == "permanent" and result["error_category"] == "access_denied"
    assert state["called"][-1] == "Disconnect-ExchangeOnline"


@needs_pwsh
def test_an_unknown_mailbox_is_permanent_not_found(built, tmp_path):
    result, _ = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes={}, recipients=[TARGET])
    assert result["outcome"] == "permanent" and result["error_category"] == "not_found"


@needs_pwsh
def test_clear_forwarding_removes_the_rule_of_that_change_by_name_with_the_mailbox(built, tmp_path):
    boxes = {OWNER: {"forwarding": "", "keep_copy": False, "rules": [RULE42]}}
    result, state = run(built, tmp_path, "Clear-MailForwarding", FWD, mailboxes=boxes, recipients=[TARGET])
    assert result["outcome"] == "succeeded" and result["found"]["rule_exists"] is False
    assert rules_of(state) == [] and "Set-Mailbox" not in state["called"]


@needs_pwsh
def test_clear_forwarding_already_removed_is_success_without_a_write(built, tmp_path):
    result, state = run(built, tmp_path, "Clear-MailForwarding", FWD, mailboxes=BOXES, recipients=[TARGET])
    assert result["outcome"] == "succeeded"
    assert not [c for c in state["called"] if c in ("Set-Mailbox", "Remove-InboxRule")]


@needs_pwsh
def test_a_repeated_apply_then_remove_is_a_no_op_the_second_time(built, tmp_path):
    _, state = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=BOXES, recipients=[TARGET])
    again, state = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=with_rules(state), recipients=[TARGET])
    assert again["outcome"] == "succeeded" and "New-InboxRule" not in state["called"] and len(rules_of(state)) == 1
    _, state = run(built, tmp_path, "Clear-MailForwarding", FWD, mailboxes=with_rules(state), recipients=[TARGET])
    again, state = run(built, tmp_path, "Clear-MailForwarding", FWD, mailboxes=with_rules(state), recipients=[TARGET])
    assert again["outcome"] == "succeeded" and "Remove-InboxRule" not in state["called"]


@needs_pwsh
@pytest.mark.parametrize("changed", [rule("IT Support forwarding #42", THIRD), rule("IT Support forwarding #42", TARGET, THIRD)])
def test_clear_forwarding_leaves_a_rule_retargeted_by_hand_alone(built, tmp_path, changed):
    boxes = {OWNER: {"forwarding": "", "keep_copy": False, "rules": [changed]}}
    result, state = run(built, tmp_path, "Clear-MailForwarding", FWD, mailboxes=boxes, recipients=[TARGET, THIRD])
    assert result["outcome"] == "mismatch" and result["error_category"] == "changed_elsewhere"
    assert rules_of(state) == [("IT Support forwarding #42", changed["redirect_to"], True)]
    assert "Remove-InboxRule" not in state["called"]


@needs_pwsh
def test_a_renamed_rule_is_not_found_by_the_change_so_the_change_counts_as_removed_and_the_rule_stays(built, tmp_path):
    renamed = rule("My own forwarding", TARGET)
    boxes = {OWNER: {"forwarding": "", "keep_copy": False, "rules": [renamed]}}
    result, state = run(built, tmp_path, "Clear-MailForwarding", FWD, mailboxes=boxes, recipients=[TARGET])
    assert result["outcome"] == "succeeded" and rules_of(state) == [("My own forwarding", [TARGET], True)]


@needs_pwsh
def test_clear_forwarding_never_calls_remove_with_a_full_rule_identity(built, tmp_path):
    # The fake refuses -Mailbox together with a full identity (a backslash), as Exchange does; a name alone works.
    boxes = {OWNER: {"forwarding": "", "keep_copy": False, "rules": [RULE42]}}
    result, _ = run(built, tmp_path, "Clear-MailForwarding", FWD, mailboxes=boxes, recipients=[TARGET])
    assert result["outcome"] == "succeeded"
    text = (RUNBOOK_DIR / "Clear-MailForwarding.ps1").read_text(encoding="utf-8")
    assert "Remove-InboxRule -Mailbox $Mailbox -Identity $ruleName" in text and "\\" not in text.split("Remove-InboxRule", 1)[1].split("\n", 1)[0]


@needs_pwsh
def test_clear_forwarding_that_stays_is_a_mismatch(built, tmp_path):
    boxes = {OWNER: {"forwarding": "", "keep_copy": False, "rules": [RULE42]}}
    result, _ = run(built, tmp_path, "Clear-MailForwarding", FWD, mailboxes=boxes, recipients=[TARGET], ignore=["Remove-InboxRule"])
    assert result["outcome"] == "mismatch"


# A change made before the switch to inbox rules was made with ForwardingAddress; clearing it still works (remove with the LEGACY block).
@needs_pwsh
def test_clear_forwarding_clears_an_old_change_made_with_forwarding_address(built, tmp_path):
    boxes = {OWNER: {"forwarding": TARGET, "keep_copy": True}}
    result, state = run(built, tmp_path, "Clear-MailForwarding", FWD, mailboxes=boxes, recipients=[TARGET])
    assert result["outcome"] == "succeeded"
    assert state["mailboxes"][OWNER]["forwarding"] == "" and state["mailboxes"][OWNER]["keep_copy"] is False
    assert "Set-Mailbox" in state["called"]


@needs_pwsh
def test_an_old_change_that_stays_after_clear_is_a_mismatch(built, tmp_path):
    boxes = {OWNER: {"forwarding": TARGET, "keep_copy": True}}
    result, _ = run(built, tmp_path, "Clear-MailForwarding", FWD, mailboxes=boxes, recipients=[TARGET], ignore=["Set-Mailbox"])
    assert result["outcome"] == "mismatch"


@needs_pwsh
def test_clear_forwarding_leaves_forwarding_set_by_hand_to_someone_else_alone(built, tmp_path):
    boxes = {OWNER: {"forwarding": "other@contoso.com", "keep_copy": False}}
    result, state = run(built, tmp_path, "Clear-MailForwarding", FWD, mailboxes=boxes, recipients=[TARGET, "other@contoso.com"])
    assert result["outcome"] == "succeeded"  # not this change's forward: nothing of ours is there
    assert state["mailboxes"][OWNER]["forwarding"] == "other@contoso.com"
    assert "Set-Mailbox" not in state["called"]


ACCESS = [
    ("Grant-FullAccess", "Remove-FullAccess", "full_access", "Add-MailboxPermission", "Remove-MailboxPermission"),
    ("Grant-SendAs", "Remove-SendAs", "send_as", "Add-RecipientPermission", "Remove-RecipientPermission"),
]
TRUSTEE = {"Mailbox": OWNER, "Trustee": TARGET}


@needs_pwsh
@pytest.mark.parametrize(("grant", "remove", "key", "add_cmd", "remove_cmd"), ACCESS)
def test_grant_then_remove_with_read_back_and_idempotence(built, tmp_path, grant, remove, key, add_cmd, remove_cmd):
    result, state = run(built, tmp_path, grant, TRUSTEE, mailboxes=BOXES, recipients=[TARGET])
    assert result["outcome"] == "succeeded" and result["found"]["present"] is True
    assert state[key] == [f"{OWNER}|{TARGET}"] and add_cmd in state["called"]

    again, state = run(built, tmp_path, grant, TRUSTEE, mailboxes=BOXES, recipients=[TARGET], **{key: [[OWNER, TARGET]]})
    assert again["outcome"] == "succeeded" and add_cmd not in state["called"]

    gone, state = run(built, tmp_path, remove, TRUSTEE, mailboxes=BOXES, recipients=[TARGET], **{key: [[OWNER, TARGET]]})
    assert gone["outcome"] == "succeeded" and gone["found"]["present"] is False
    assert state[key] == [] and remove_cmd in state["called"]

    already, state = run(built, tmp_path, remove, TRUSTEE, mailboxes=BOXES, recipients=[TARGET])
    assert already["outcome"] == "succeeded" and remove_cmd not in state["called"]


@needs_pwsh
@pytest.mark.parametrize(("grant", "remove", "key", "add_cmd", "remove_cmd"), ACCESS)
def test_access_that_exchange_does_not_show_is_a_mismatch(built, tmp_path, grant, remove, key, add_cmd, remove_cmd):
    granted, _ = run(built, tmp_path, grant, TRUSTEE, mailboxes=BOXES, recipients=[TARGET], ignore=[add_cmd])
    assert granted["outcome"] == "mismatch"
    kept, _ = run(built, tmp_path, remove, TRUSTEE, mailboxes=BOXES, recipients=[TARGET], ignore=[remove_cmd], **{key: [[OWNER, TARGET]]})
    assert kept["outcome"] == "mismatch" and kept["found"]["present"] is True


@needs_pwsh
@pytest.mark.parametrize(("grant", "remove", "key", "add_cmd", "remove_cmd"), ACCESS)
def test_access_runbooks_check_their_parameters(built, tmp_path, grant, remove, key, add_cmd, remove_cmd):
    for params in ({"Mailbox": OWNER, "Trustee": "nope"}, {"Mailbox": OWNER, "Trustee": OWNER}):  # malformed; to itself
        bad, state = run(built, tmp_path, grant, params, mailboxes=BOXES, recipients=[TARGET])
        assert bad["outcome"] == "permanent" and bad["error_category"] == "invalid_parameter"
        assert add_cmd not in state["called"]
    malformed, state = run(built, tmp_path, remove, {"Mailbox": OWNER, "Trustee": "nope"}, mailboxes=BOXES, recipients=[TARGET])
    assert malformed["outcome"] == "permanent" and malformed["error_category"] == "invalid_parameter"
    assert remove_cmd not in state["called"]
    ghost, _ = run(built, tmp_path, grant, {"Mailbox": OWNER, "Trustee": "ghost@contoso.com"}, mailboxes=BOXES, recipients=[TARGET])
    assert ghost["outcome"] == "permanent" and ghost["error_category"] == "not_found"


@needs_pwsh
@pytest.mark.parametrize(
    ("kind", "mailboxes", "extra", "present"),
    [
        ("forwarding", {OWNER: {"forwarding": "", "keep_copy": False, "rules": [RULE42]}}, {}, True),
        ("forwarding", {OWNER: {"forwarding": "", "keep_copy": False}}, {}, False),
        ("full_access", BOXES, {"full_access": [[OWNER, TARGET]]}, True),
        ("full_access", BOXES, {}, False),
        ("send_as", BOXES, {"send_as": [[OWNER, TARGET]]}, True),
        ("send_as", BOXES, {}, False),
    ],
)
def test_read_says_what_exchange_holds_and_changes_nothing(built, tmp_path, kind, mailboxes, extra, present):
    result, state = run(
        built, tmp_path, "Read-MailboxChange", {"Kind": kind, "Mailbox": OWNER, "Target": TARGET, "ChangeId": "42"}, mailboxes=mailboxes, recipients=[TARGET], **extra
    )
    assert result["outcome"] == "succeeded" and result["found"]["present"] is present
    assert not [c for c in state["called"] if c.startswith(("Set-", "Add-", "Remove-"))]


@needs_pwsh
def test_read_refuses_an_unknown_kind(built, tmp_path):
    result, _ = run(built, tmp_path, "Read-MailboxChange", {"Kind": "calendar", "Mailbox": OWNER, "Target": TARGET}, mailboxes=BOXES, recipients=[TARGET])
    assert result["outcome"] == "permanent" and result["error_category"] == "invalid_parameter"


# ---- review follow-ups: who may be targeted, and removals when the other end has left -------------------------------------


@needs_pwsh
@pytest.mark.parametrize("runbook", ["Set-MailForwarding", "Grant-FullAccess", "Grant-SendAs"])
@pytest.mark.parametrize("kind", ["MailContact", "MailUser", "MailUniversalDistributionGroup"])
def test_only_mailboxes_of_the_organisation_can_be_targeted(built, tmp_path, runbook, kind):
    params = {"Mailbox": OWNER, "Target" if runbook == "Set-MailForwarding" else "Trustee": "c@outside.example.com"}
    if runbook == "Set-MailForwarding":
        params["ChangeId"] = "42"
    result, state = run(
        built, tmp_path, runbook, params, mailboxes=BOXES, recipients=["c@outside.example.com"],
        recipient_types={"c@outside.example.com": kind},
    )
    assert result["outcome"] == "permanent" and result["error_category"] == "invalid_parameter"
    assert not [c for c in state["called"] if c.startswith(("Set-", "Add-", "New-"))]


@needs_pwsh
def test_a_shared_mailbox_can_be_a_forwarding_target(built, tmp_path):
    result, _ = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=BOXES, recipients=[TARGET], recipient_types={TARGET: "SharedMailbox"})
    assert result["outcome"] == "succeeded"


GONE = {"Mailbox": OWNER, "Target": "gone@contoso.com", "ChangeId": "42"}


@needs_pwsh
def test_clear_forwarding_removes_a_stale_rule_when_the_target_has_left(built, tmp_path):
    boxes = {OWNER: {"forwarding": "", "keep_copy": False, "rules": [rule("IT Support forwarding #42", "gone@contoso.com")]}}  # cannot be resolved
    result, state = run(built, tmp_path, "Clear-MailForwarding", GONE, mailboxes=boxes)
    assert result["outcome"] == "succeeded" and result["found"]["rule_exists"] is False
    assert rules_of(state) == []


@needs_pwsh
def test_clear_forwarding_clears_an_old_stale_forward_when_the_target_has_left(built, tmp_path):
    boxes = {OWNER: {"forwarding": "gone@contoso.com", "keep_copy": True}}  # LEGACY: no longer a recipient, so it cannot be resolved
    result, state = run(built, tmp_path, "Clear-MailForwarding", GONE, mailboxes=boxes)
    assert result["outcome"] == "succeeded"
    assert state["mailboxes"][OWNER]["forwarding"] == ""


@needs_pwsh
def test_clear_forwarding_with_a_departed_target_still_leaves_someone_elses_rule_alone(built, tmp_path):
    boxes = {OWNER: {"forwarding": "", "keep_copy": False, "rules": [rule("IT Support forwarding #42", "other@contoso.com")]}}
    result, state = run(built, tmp_path, "Clear-MailForwarding", GONE, mailboxes=boxes, recipients=["other@contoso.com"])
    assert result["outcome"] == "mismatch" and result["error_category"] == "changed_elsewhere"
    assert "Remove-InboxRule" not in state["called"]


@needs_pwsh
def test_clear_forwarding_with_a_departed_target_and_no_forward_is_already_removed(built, tmp_path):
    result, state = run(built, tmp_path, "Clear-MailForwarding", GONE, mailboxes=BOXES)
    assert result["outcome"] == "succeeded"
    assert "Set-Mailbox" not in state["called"]


@needs_pwsh
@pytest.mark.parametrize(
    ("runbook", "remove_cmd"), [("Remove-FullAccess", "Remove-MailboxPermission"), ("Remove-SendAs", "Remove-RecipientPermission")]
)
def test_removing_access_for_someone_who_has_left_is_reported_removed(built, tmp_path, runbook, remove_cmd):
    result, state = run(built, tmp_path, runbook, {"Mailbox": OWNER, "Trustee": "gone@contoso.com"}, mailboxes=BOXES)
    assert result["outcome"] == "succeeded"
    assert result["found"]["present"] is False and result["found"]["trustee_not_found"] is True
    assert remove_cmd not in state["called"]


@needs_pwsh
@pytest.mark.parametrize("kind", azure.KINDS)
def test_read_for_a_target_who_has_left_says_nothing_is_held(built, tmp_path, kind):
    result, _ = run(built, tmp_path, "Read-MailboxChange", {"Kind": kind, "Mailbox": OWNER, "Target": "gone@contoso.com", "ChangeId": "42"}, mailboxes=BOXES)
    assert result["outcome"] == "succeeded" and result["found"]["present"] is False and result["found"]["target_not_found"] is True


@needs_pwsh
def test_status_numbers_inside_other_text_are_not_taken_for_http_errors(built, tmp_path):
    message = "Something is wrong with user503@contoso.com and object 429"
    result, _ = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=BOXES, recipients=[TARGET], fail={"New-InboxRule": message})
    assert result["error_category"] == "unknown"
    gate, _ = run(
        built, tmp_path, "Set-MailForwarding", FWD, mailboxes=BOXES, recipients=[TARGET],
        fail={"New-InboxRule": "The remote server returned an error: (503) Server Unavailable."},
    )
    assert gate["error_category"] == "timeout"




@needs_pwsh
@pytest.mark.parametrize(
    ("rule_present", "enabled", "target_in_rule", "present"),
    [(True, True, TARGET, True), (False, True, TARGET, False), (True, False, TARGET, False), (True, True, THIRD, False)],
    ids=["present", "no rule", "disabled", "retargeted"],
)
def test_read_of_forwarding_is_the_changes_rule_enabled_and_redirecting_to_the_target(built, tmp_path, rule_present, enabled, target_in_rule, present):
    rules = [rule("IT Support forwarding #42", target_in_rule, enabled=enabled)] if rule_present else []
    boxes = {OWNER: {"forwarding": "", "keep_copy": False, "rules": rules}}
    result, state = run(built, tmp_path, "Read-MailboxChange", {"Kind": "forwarding", "Mailbox": OWNER, "Target": TARGET, "ChangeId": "42"}, mailboxes=boxes, recipients=[TARGET, THIRD])
    assert result["outcome"] == "succeeded" and result["found"]["present"] is present
    assert not [c for c in state["called"] if c.startswith(("Set-", "New-", "Remove-"))]


@needs_pwsh
def test_read_of_forwarding_for_a_target_who_has_left_counts_a_rule_that_no_longer_resolves(built, tmp_path):
    boxes = {OWNER: {"forwarding": "", "keep_copy": False, "rules": [rule("IT Support forwarding #42", "gone@contoso.com")]}}
    result, _ = run(built, tmp_path, "Read-MailboxChange", {"Kind": "forwarding", "Mailbox": OWNER, "Target": "gone@contoso.com", "ChangeId": "42"}, mailboxes=boxes)
    assert result["found"]["present"] is True and result["found"]["target_not_found"] is True


@needs_pwsh
def test_read_of_forwarding_needs_the_change_id(built, tmp_path):
    result, _ = run(built, tmp_path, "Read-MailboxChange", {"Kind": "forwarding", "Mailbox": OWNER, "Target": TARGET}, mailboxes=BOXES, recipients=[TARGET])
    assert result["outcome"] == "permanent" and result["error_category"] == "invalid_parameter"


@needs_pwsh
def test_read_of_an_old_change_made_with_forwarding_address_still_says_present(built, tmp_path):
    # LEGACY: so a removal that got no answer is never settled as "removed" while the old forward is still there.
    boxes = {OWNER: {"forwarding": TARGET, "keep_copy": True}}
    result, _ = run(built, tmp_path, "Read-MailboxChange", {"Kind": "forwarding", "Mailbox": OWNER, "Target": TARGET, "ChangeId": "42"}, mailboxes=boxes, recipients=[TARGET])
    assert result["found"]["present"] is True and result["found"]["via"] == "forwarding_address"


# ---- a forwarding loop is refused (#325, #403) ----------------------------------------------------------------------------------


@needs_pwsh
@pytest.mark.parametrize("target_forwards_to", [OWNER, "A@Contoso.com"])
def test_set_forwarding_is_refused_as_a_loop_when_the_target_already_forwards_back_and_nothing_changes(built, tmp_path, target_forwards_to):
    boxes = {OWNER: {"forwarding": "", "keep_copy": False}, TARGET: {"forwarding": target_forwards_to, "keep_copy": True}}
    result, state = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=boxes)
    assert result["outcome"] == "permanent" and result["error_category"] == "loop"
    assert "loop" in result["error"] and TARGET in result["error"] and OWNER in result["error"]
    assert rules_of(state) == [] and "Set-Mailbox" not in state["called"] and "New-InboxRule" not in state["called"]
    assert state["called"][-1] == "Disconnect-ExchangeOnline"


@needs_pwsh
@pytest.mark.parametrize("name", ["IT Support forwarding #9", "Forward everything home"])
def test_set_forwarding_is_refused_as_a_loop_through_one_of_the_targets_inbox_rules(built, tmp_path, name):
    # Ours (another change) or the person's own: both would send the owner's mail straight back.
    boxes = {OWNER: {"forwarding": "", "keep_copy": False}, TARGET: {"forwarding": "", "keep_copy": False, "rules": [rule(name, OWNER)]}}
    result, state = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=boxes)
    assert result["outcome"] == "permanent" and result["error_category"] == "loop"
    assert rules_of(state) == [] and "New-InboxRule" not in state["called"]


@needs_pwsh
def test_a_disabled_rule_on_the_target_is_not_a_loop(built, tmp_path):
    boxes = {OWNER: {"forwarding": "", "keep_copy": False}, TARGET: {"forwarding": "", "keep_copy": False, "rules": [rule("Old", OWNER, enabled=False)]}}
    result, _ = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=boxes)
    assert result["outcome"] == "succeeded"


@needs_pwsh
def test_set_forwarding_allows_a_chain_and_a_target_that_forwards_nowhere(built, tmp_path):
    boxes = {OWNER: {"forwarding": "", "keep_copy": False}, TARGET: {"forwarding": THIRD, "keep_copy": True}}
    result, state = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=boxes, recipients=[THIRD])  # A to B, and B already to C
    assert result["outcome"] == "succeeded" and rules_of(state) == [("IT Support forwarding #42", [TARGET], True)]
    boxes = {OWNER: {"forwarding": "", "keep_copy": False}, TARGET: {"forwarding": "", "keep_copy": False, "rules": [rule("Mine", THIRD)]}}
    result, _ = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=boxes, recipients=[THIRD])
    assert result["outcome"] == "succeeded"


@needs_pwsh
def test_the_loop_check_only_reads_the_target(built, tmp_path):
    boxes = {OWNER: {"forwarding": "", "keep_copy": False}, TARGET: {"forwarding": "", "keep_copy": False}}
    _, state = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=boxes)
    assert state["called"].count("New-InboxRule") == 1  # the one write is the owner's own rule
    assert state["mailboxes"][TARGET] == {"forwarding": "", "keep_copy": False, "rules": []}


@needs_pwsh
def test_the_loop_check_still_reads_the_targets_forwarding_address_when_its_inbox_rules_are_out_of_scope(built, tmp_path):
    # Review of #403: a target outside the robot's write scope may refuse Get-InboxRule. The forward then goes ahead (the rules cannot be
    # checked) but ForwardingAddress is still read, so that loop is still refused.
    boxes = {OWNER: {"forwarding": "", "keep_copy": False}, TARGET: {"forwarding": "", "keep_copy": False}}
    result, state = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=boxes, deny_rules_for=[TARGET])
    assert result["outcome"] == "succeeded" and rules_of(state) == [("IT Support forwarding #42", [TARGET], True)]
    boxes[TARGET]["forwarding"] = OWNER
    result, _ = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=boxes, deny_rules_for=[TARGET])
    assert result["outcome"] == "permanent" and result["error_category"] == "loop"


@needs_pwsh
def test_the_owners_own_inbox_rules_being_refused_is_still_access_denied(built, tmp_path):
    result, _ = run(built, tmp_path, "Set-MailForwarding", FWD, mailboxes=BOXES, recipients=[TARGET], deny_rules_for=[OWNER])
    assert result["outcome"] == "permanent" and result["error_category"] == "access_denied"
