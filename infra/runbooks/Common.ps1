# Shared by every runbook in this folder. It is not a runbook itself: tools/build_runbooks.py puts this text in
# place of each runbook's include line before it is published (Azure Automation cannot dot-source a sibling file).
#
# Contract with the app (app/mailbox_executor_azure.py): a runbook writes exactly one JSON object as the last
# thing on its output stream:
#   { "outcome": "succeeded" | "retryable" | "permanent" | "mismatch",
#     "found": { ... what Exchange holds after the call ... },
#     "error_category": "" | "throttled" | "timeout" | "not_found" | "access_denied" | "invalid_parameter"
#                          | "changed_elsewhere" | "loop" | "unknown",
#     "error": "" | the raw message }
# Nothing here takes a script or a command from the caller: parameters are addresses and a change number, checked again below.

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# After a change Exchange can take a moment to show it. Read back a few times before saying "mismatch".
$ReadBackAttempts = 4
$ReadBackDelaySeconds = 5

$AddressPattern = '^[A-Za-z0-9._%+''-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$'
$OrganizationPattern = '^[A-Za-z0-9-]+\.onmicrosoft\.com$'

function Write-Result {
    param(
        [Parameter(Mandatory)][string]$Outcome,
        [hashtable]$Found = @{},
        [string]$ErrorCategory = '',
        [string]$ErrorText = ''
    )
    $result = [ordered]@{
        outcome        = $Outcome
        found          = $Found
        error_category = $ErrorCategory
        error          = $ErrorText
    }
    Write-Output ($result | ConvertTo-Json -Compress -Depth 5)
}

function Assert-Parameter {
    param([bool]$Condition, [string]$Message)
    if (-not $Condition) { throw [System.ArgumentException]::new($Message) }
}

function Assert-Address {
    param([string]$Value, [string]$Name)
    Assert-Parameter (($Value.Length -le 254) -and ($Value -match $AddressPattern)) "$Name is not a well-formed mail address."
}

# Throttling and timeouts are worth another try; a missing object or a refused call is not.
function Get-ErrorCategory {
    param($ErrorRecord)
    if ($ErrorRecord.Exception -is [System.ArgumentException]) { return 'invalid_parameter' }
    $text = "$($ErrorRecord.Exception.GetType().FullName) $($ErrorRecord.Exception.Message) $($ErrorRecord.FullyQualifiedErrorId)"
    if ($text -match 'ManagementObjectNotFound|couldn''t be found|could not be found|wasn''t found|was not found|doesn''t exist|does not exist|Couldn''t find object') { return 'not_found' }
    if ($text -match 'Unauthorized|Forbidden|access is denied|access denied|insufficient (access|permissions|privileges)|not authorized|isn''t supported in this scenario|AuthorizationFailed|You don''t have permission|write scope') { return 'access_denied' }
    # Status numbers only count in the form Exchange writes them, "(429) Too Many Requests", never as bare digits.
    if ($text -match 'throttl|TooManyRequests|Too many requests|\(429\)|try again later|exceeded the (maximum|allowed)') { return 'throttled' }
    if ($text -match 'timed out|timeout|TaskCanceled|ServiceUnavailable|temporarily unavailable|The server is busy|\((502|503|504)\)|connection (was )?(closed|reset|aborted)|socket|transient') { return 'timeout' }
    return 'unknown'
}

# Unknown errors are retried (the app bounds the attempts and every runbook is safe to run twice).
function Get-OutcomeForCategory {
    param([string]$Category)
    switch ($Category) {
        { $_ -in 'not_found', 'access_denied', 'invalid_parameter', 'loop' } { return 'permanent' }
        default { return 'retryable' }
    }
}

# Runs the body, connects first, disconnects afterwards and turns any error into the one JSON result.
function Invoke-MailboxRunbook {
    param([Parameter(Mandatory)][string]$Organization, [Parameter(Mandatory)][scriptblock]$Body)
    try {
        Assert-Parameter ($Organization -match $OrganizationPattern) 'Organization must be the tenant''s .onmicrosoft.com name.'
        & $Body
    }
    catch {
        $category = Get-ErrorCategory $_
        Write-Result -Outcome (Get-OutcomeForCategory $category) -ErrorCategory $category -ErrorText ($_.Exception.Message)
    }
    finally {
        try { Disconnect-ExchangeOnline -Confirm:$false -ErrorAction SilentlyContinue | Out-Null } catch { }
    }
}

function Connect-Exchange {
    param([string]$Organization)
    $commands = @(
        'Get-Mailbox', 'Set-Mailbox', 'Get-Recipient',
        'New-InboxRule', 'Get-InboxRule', 'Remove-InboxRule',
        'Get-MailboxPermission', 'Add-MailboxPermission', 'Remove-MailboxPermission',
        'Get-RecipientPermission', 'Add-RecipientPermission', 'Remove-RecipientPermission'
    )
    Connect-ExchangeOnline -ManagedIdentity -Organization $Organization -ShowBanner:$false -CommandName $commands | Out-Null
}

# Where mail is forwarded to, or who is given access, must be a real mailbox of this organisation, whatever the caller said.
# Get-Recipient also finds mail contacts and mail users that point outside the tenant; those are refused.
$MailboxTypes = @('UserMailbox', 'SharedMailbox')

function Get-ExistingRecipient {
    param([string]$Address, [string]$Name)
    $recipient = Get-Recipient -Identity $Address -ErrorAction Stop
    if (-not $recipient) { throw "The $Name recipient $Address couldn't be found." }
    if ($MailboxTypes -notcontains [string]$recipient.RecipientTypeDetails) {
        throw [System.ArgumentException]::new("The $Name $Address is a $($recipient.RecipientTypeDetails), not a mailbox of this organisation.")
    }
    return $recipient
}

# For removals and reads: the other end may have left, so a recipient that no longer exists is an answer, not an error.
# Returns its primary address, or $null when it does not exist (any other error is thrown).
function Find-RecipientAddress {
    param([string]$Address)
    try {
        return [string](Get-Recipient -Identity $Address -ErrorAction Stop).PrimarySmtpAddress
    }
    catch {
        if ((Get-ErrorCategory $_) -eq 'not_found') { return $null }
        throw
    }
}

function Get-ExistingMailbox {
    param([string]$Address)
    $mailbox = Get-Mailbox -Identity $Address -ErrorAction Stop
    if (-not $mailbox) { throw "The mailbox $Address couldn't be found." }
    return $mailbox
}

# ---- forwarding as one inbox rule per change ----------------------------------------------------------------------------------------
# Each change owns one rule on the owner's mailbox, found by name, so removing one never touches another or the person's own rules.
# The name is fixed text plus the change number (checked to be digits), never anything the caller wrote.
$ChangeIdPattern = '^[0-9]{1,18}$'
$RuleNamePrefix = 'IT Support forwarding #'

function Get-ForwardingRuleName {
    param([string]$ChangeId)
    Assert-Parameter ($ChangeId -match $ChangeIdPattern) 'ChangeId must be the change number (digits only).'
    return "$RuleNamePrefix$ChangeId"
}

# Exchange reads a rule's recipients back as legacy DNs: "Name" [EX:/o=ExchangeLabs/...]. Get-Recipient takes the part inside the brackets.
# Returns the primary address of each recipient, with $null for one that no longer exists (any other error is thrown).
function Resolve-RuleRecipients {
    param($Recipients)
    $addresses = @()
    foreach ($item in @($Recipients)) {
        if ($null -eq $item) { continue }
        $text = [string]$item
        if ($text -match '\[EX:(.+)\]\s*$') { $text = $Matches[1] }
        $addresses += , (Find-RecipientAddress $text)
    }
    return $addresses   # callers wrap the call in @() so one or none still reads as a list
}

# What the change's rule holds. rule_exists false means no rule of that name. redirect_count and redirect_to say who it redirects to
# (redirect_to is the first; resolved is false when any recipient has left, so cannot be turned into an address).
function Get-ForwardingRuleState {
    param([string]$Mailbox, [string]$ChangeId)
    $name = Get-ForwardingRuleName $ChangeId
    $rule = @(Get-InboxRule -Mailbox $Mailbox -ErrorAction Stop) | Where-Object { $_.Name -ceq $name } | Select-Object -First 1
    $state = @{ kind = 'forwarding'; rule_name = $name; rule_exists = [bool]$rule; enabled = $false; redirect_count = 0; redirect_to = ''; resolved = $true; present = $false; forwarding_to = '' }
    if (-not $rule) { return $state }
    $addresses = @(Resolve-RuleRecipients $rule.RedirectTo)
    $state.enabled = [bool]$rule.Enabled
    $state.redirect_count = $addresses.Count
    $state.resolved = -not (@($addresses | Where-Object { -not $_ }).Count)
    $first = $addresses | Where-Object { $_ } | Select-Object -First 1
    if ($first) { $state.redirect_to = [string]$first; $state.forwarding_to = [string]$first }
    return $state
}

# Is this the rule as we made it: redirecting to exactly the target? (Callers check `enabled` where it matters.) A target that has left ($Wanted is $null) is matched by a
# rule whose one recipient no longer resolves.
function Test-RuleRedirectsTo {
    param($State, $Wanted)
    if ((-not $State.rule_exists) -or ($State.redirect_count -ne 1)) { return $false }
    if ($Wanted) { return $State.resolved -and ($State.redirect_to -ieq $Wanted) }
    return -not $State.resolved
}

# Does this mailbox already send its mail to $Address, through ForwardingAddress or through ANY enabled inbox rule (ours or the person's own)?
function Test-SendsMailTo {
    param([string]$Mailbox, [string]$Address)
    $state = Get-ForwardingState $Mailbox
    if ($state.present -and ($state.forwarding_to -ieq $Address)) { return $true }
    # A target outside the robot's write scope may refuse Get-InboxRule: then only ForwardingAddress (read above) could be checked, and the
    # forward goes ahead rather than failing every forward to such a person. Any other error is thrown (throttling is retried).
    try { $rules = @(Get-InboxRule -Mailbox $Mailbox -ErrorAction Stop) }
    catch {
        if ((Get-ErrorCategory $_) -eq 'access_denied') { return $false }
        throw
    }
    foreach ($rule in $rules) {
        if (-not $rule.Enabled) { continue }
        foreach ($list in @($rule.RedirectTo, $rule.ForwardTo, $rule.ForwardAsAttachmentTo)) {
            if (@(Resolve-RuleRecipients $list) -contains $Address) { return $true }
        }
    }
    return $false
}

# Forwarding set the old way (ForwardingAddress / ForwardingSmtpAddress): by hand on the mailbox, or by this app before it moved to inbox
# rules. Read for the loop check and for clearing a change made the old way.
function Get-ForwardingState {
    param([string]$Mailbox)
    $mb = Get-ExistingMailbox $Mailbox
    $to = ''
    $resolved = $true
    if ($mb.ForwardingAddress) {
        $to = [string]$mb.ForwardingAddress
        # A forward to a recipient that no longer exists cannot be resolved to an address: "resolved" says so.
        try { $to = [string](Get-Recipient -Identity $to -ErrorAction Stop).PrimarySmtpAddress } catch { $resolved = $false }
    }
    elseif ($mb.ForwardingSmtpAddress) {
        $to = ([string]$mb.ForwardingSmtpAddress) -replace '^(?i)smtp:', ''
    }
    return @{
        kind          = 'forwarding'
        present       = [bool]$to
        forwarding_to = $to
        resolved      = $resolved
    }
}

function Test-FullAccess {
    param([string]$Mailbox, [string]$Trustee)
    $entries = @(Get-MailboxPermission -Identity $Mailbox -User $Trustee -ErrorAction Stop)
    return [bool]($entries | Where-Object { (-not $_.Deny) -and ($_.AccessRights -contains 'FullAccess') })
}

function Test-SendAs {
    param([string]$Mailbox, [string]$Trustee)
    $entries = @(Get-RecipientPermission -Identity $Mailbox -Trustee $Trustee -ErrorAction Stop)
    return [bool]($entries | Where-Object { $_.AccessRights -contains 'SendAs' })
}

function Get-AccessState {
    param([string]$Kind, [string]$Mailbox, [string]$Trustee)
    $present = if ($Kind -eq 'full_access') { Test-FullAccess $Mailbox $Trustee } else { Test-SendAs $Mailbox $Trustee }
    return @{ kind = $Kind; present = $present; mailbox = $Mailbox; trustee = $Trustee }
}

# Polls a read-back until it says what we expect or the attempts run out; returns the last state read.
function Wait-ForState {
    param([Parameter(Mandatory)][scriptblock]$Read, [Parameter(Mandatory)][scriptblock]$IsExpected)
    $state = & $Read
    for ($i = 1; ($i -lt $ReadBackAttempts) -and (-not (& $IsExpected $state)); $i++) {
        Start-Sleep -Seconds $ReadBackDelaySeconds
        $state = & $Read
    }
    return $state
}
