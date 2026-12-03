<#
.SYNOPSIS
  Say what Exchange holds for one change, without changing anything.
.DESCRIPTION
  Kind is forwarding, full_access or send_as. For forwarding, Target is who the mail would go to and ChangeId is the change: found.present is
  true when the change's inbox rule ("IT Support forwarding #<ChangeId>") exists, is enabled and redirects to that address. For the other
  two, Target is the trustee. A target that has left the organisation holds nothing (found.present is false, found.target_not_found is true),
  except that a rule (or old-style forwarding) to a recipient that no longer resolves counts as forwarding to it.

  LEGACY (remove with the legacy block in Clear-MailForwarding): a change made before the switch to inbox rules has no rule, only
  ForwardingAddress. With no rule of the name, ForwardingAddress pointing at Target counts as present (found.via is forwarding_address), so a
  read after a removal that got no answer never says "removed" while the old forward is still there.
#>
param(
    [Parameter(Mandatory)][string]$Organization,
    [Parameter(Mandatory)][string]$Kind,
    [Parameter(Mandatory)][string]$Mailbox,
    [Parameter(Mandatory)][string]$Target,
    [string]$ChangeId = ''
)
# @include Common.ps1

Invoke-MailboxRunbook -Organization $Organization -Body {
    Assert-Parameter ($Kind -in 'forwarding', 'full_access', 'send_as') 'Kind must be forwarding, full_access or send_as.'
    Assert-Address $Mailbox 'Mailbox'
    Assert-Address $Target 'Target'
    if ($Kind -eq 'forwarding') { $null = Get-ForwardingRuleName $ChangeId }   # a forwarding read needs the change number
    Connect-Exchange $Organization
    $null = Get-ExistingMailbox $Mailbox
    $who = Find-RecipientAddress $Target   # $null when the target has left

    if ($Kind -eq 'forwarding') {
        $state = Get-ForwardingRuleState $Mailbox $ChangeId
        $state.via = 'rule'
        $state.present = $state.enabled -and (Test-RuleRedirectsTo $state $who)
        if (-not $state.rule_exists) {
            # --- LEGACY (remove once no change made with ForwardingAddress is live) ---
            $old = Get-ForwardingState $Mailbox
            if ($old.present -and (($who -and ($old.forwarding_to -eq $who)) -or ((-not $who) -and (-not $old.resolved)))) {
                $state.present = $true
                $state.via = 'forwarding_address'
                $state.forwarding_to = $old.forwarding_to
            }
            # --- end LEGACY ---
        }
        if (-not $who) { $state.target_not_found = $true }
        Write-Result -Outcome 'succeeded' -Found $state
    }
    elseif (-not $who) {
        Write-Result -Outcome 'succeeded' -Found @{ kind = $Kind; present = $false; mailbox = $Mailbox; trustee = $Target; target_not_found = $true }
    }
    else {
        Write-Result -Outcome 'succeeded' -Found (Get-AccessState $Kind $Mailbox $who)
    }
}
