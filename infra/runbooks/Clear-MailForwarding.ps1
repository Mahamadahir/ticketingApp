<#
.SYNOPSIS
  Remove the forwarding this app made for one change on a mailbox, then read it back.
.DESCRIPTION
  Removes only the inbox rule named for this change ("IT Support forwarding #<ChangeId>", Remove-InboxRule -Mailbox with the rule name, never
  a full rule identity), so other changes' rules and the person's own rules stay. No such rule means it is already removed (success).
  A rule of that name that now redirects to someone else (changed by hand since) is left alone and reported as a mismatch.
  If Target has left the organisation, a rule whose recipient no longer resolves is the stale forward and is removed.

  Changes applied before the switch to inbox rules were made with Set-Mailbox -ForwardingAddress. When no rule of the name exists but
  ForwardingAddress still points at Target, it is cleared the old way.
  REMOVABLE: delete the legacy block (marked below) once no change made the old way is still live (staging checked, then production).
  Forwarding set by hand, to someone else, is not ours and is left alone.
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
    Connect-Exchange $Organization
    $null = Get-ExistingMailbox $Mailbox
    $wanted = Find-RecipientAddress $Target   # $null when the target has left

    $before = Get-ForwardingRuleState $Mailbox $ChangeId
    if ($before.rule_exists) {
        if (-not (Test-RuleRedirectsTo $before $wanted)) {
            Write-Result -Outcome 'mismatch' -Found $before -ErrorCategory 'changed_elsewhere' -ErrorText "The rule $ruleName now redirects to $($before.redirect_to) (or to more than one person), not to $Target. Nothing was changed."
            return
        }
        Remove-InboxRule -Mailbox $Mailbox -Identity $ruleName -Confirm:$false -ErrorAction Stop
    }

    # --- LEGACY (remove once no change made with ForwardingAddress is live) ---
    $legacy = $null
    if (-not $before.rule_exists) {
        $old = Get-ForwardingState $Mailbox
        $oldIsOurs = $old.present -and (
            ($wanted -and ($old.forwarding_to -eq $wanted)) -or
            ((-not $wanted) -and (-not $old.resolved))
        )
        if ($oldIsOurs) {
            Set-Mailbox -Identity $Mailbox -ForwardingAddress $null -ForwardingSmtpAddress $null -DeliverToMailboxAndForward $false -ErrorAction Stop
            $legacy = $old
        }
    }
    # --- end LEGACY ---

    $after = Wait-ForState -Read { Get-ForwardingRuleState $Mailbox $ChangeId } -IsExpected { param($s) -not $s.rule_exists }
    $oldAfter = $null
    if ($legacy) {
        $oldAfter = Wait-ForState -Read { Get-ForwardingState $Mailbox } -IsExpected { param($s) -not $s.present }
    }
    if ((-not $after.rule_exists) -and ((-not $legacy) -or (-not $oldAfter.present))) {
        Write-Result -Outcome 'succeeded' -Found $after
    }
    else {
        Write-Result -Outcome 'mismatch' -Found $after -ErrorCategory 'mismatch' -ErrorText 'Exchange accepted the change but the read-back still shows the forwarding.'
    }
}
