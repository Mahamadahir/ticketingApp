<#
.SYNOPSIS
  Forward a mailbox's mail to another recipient of this organisation with one inbox rule for this change, then read it back.
.DESCRIPTION
  New-InboxRule -RedirectTo: the rule keeps the original sender (no "FW:"), does not stop other rules, goes in at the top and is
  named "IT Support forwarding #<ChangeId>", so it can be found again and removed on its own. The person keeps a copy (no rule here
  deletes anything) and sees the rule in Outlook's Rules. Several changes on one mailbox are several rules. This does not call Set-Mailbox.
  Already there, enabled and pointing at the target means success. Parameters are fixed: addresses and the change number, never a script
  or a command.
  A loop is refused before anything changes: when the TARGET already sends its mail to this mailbox (ForwardingAddress, or any enabled
  inbox rule of the target, ours or the person's own), each would send the other's mail back, so the result is a permanent error with
  category 'loop'. Both ends are compared as primary SMTP addresses.
#>
param(
    [Parameter(Mandatory)][string]$Organization,
    [Parameter(Mandatory)][string]$Mailbox,
    [Parameter(Mandatory)][string]$Target,
    [Parameter(Mandatory)][string]$ChangeId
)
# @include Common.ps1

Invoke-MailboxRunbook -Organization $Organization -Body {
    Assert-Address $Mailbox 'Mailbox'
    Assert-Address $Target 'Target'
    $ruleName = Get-ForwardingRuleName $ChangeId
    Assert-Parameter ($Mailbox -ne $Target) 'A mailbox cannot forward to itself.'
    Connect-Exchange $Organization
    $null = Get-ExistingMailbox $Mailbox
    $recipient = Get-ExistingRecipient $Target 'Target'
    $wanted = [string]$recipient.PrimarySmtpAddress

    # Read only: does the target already send its mail to this mailbox?
    $ownerAddress = Find-RecipientAddress $Mailbox
    if ($ownerAddress -and (Test-SendsMailTo $wanted $ownerAddress)) {
        Write-Result -Outcome 'permanent' -ErrorCategory 'loop' -ErrorText "$wanted already forwards its mail to $ownerAddress, so forwarding $ownerAddress to $wanted would create a loop. Nothing was changed."
        return
    }

    $before = Get-ForwardingRuleState $Mailbox $ChangeId
    $alreadySet = $before.enabled -and (Test-RuleRedirectsTo $before $wanted)
    if (-not $alreadySet) {
        # A rule of this change's name that is disabled or points elsewhere is replaced: the name belongs to this change alone.
        if ($before.rule_exists) { Remove-InboxRule -Mailbox $Mailbox -Identity $ruleName -Confirm:$false -ErrorAction Stop }
        New-InboxRule -Mailbox $Mailbox -Name $ruleName -RedirectTo $wanted -StopProcessingRules $false -Force -ErrorAction Stop | Out-Null
    }

    $isSet = { param($s) $s.enabled -and (Test-RuleRedirectsTo $s $wanted) }
    $after = Wait-ForState -Read { Get-ForwardingRuleState $Mailbox $ChangeId } -IsExpected $isSet
    if (& $isSet $after) {
        $after.present = $true
        Write-Result -Outcome 'succeeded' -Found $after
    }
    else {
        Write-Result -Outcome 'mismatch' -Found $after -ErrorCategory 'mismatch' -ErrorText 'Exchange accepted the change but the read-back does not show the rule.'
    }
}
