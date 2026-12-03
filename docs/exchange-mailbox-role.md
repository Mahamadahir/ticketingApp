# Exchange rights for mailbox changes: the least-privilege setup

The Automation account's managed identity (the "robot" that runs the mailbox runbooks, `infra/README.md`, "Mailbox
changes") needs rights in Exchange Online. This page sets up the **smallest** rights that let the seven runbooks work: a
custom Exchange role that allows only the commands and parameters they use, limited to a set of mailboxes, and **no Entra
directory role at all**.

Status: **not done; owner to do by hand later.** On staging, the robot may change only mailboxes in a group that holds
**test accounts only**. Production's scope is still to be decided (see the end).

Why not a built-in role: Exchange Administrator can change almost anything in Exchange. Exchange Recipient Administrator
is smaller but can still create, change and delete any recipient in the tenant. The app needs twelve commands.

Source: Microsoft, "App-only authentication for unattended scripts", step 5, option 2 ("Assign custom role groups to the
application using service principals", recommended to "restrict the available commands" and "limit which recipients can
be modified"): https://learn.microsoft.com/powershell/exchange/app-only-auth-powershell-v2#step-5-assign-role-permissions-to-the-application

## Who can do what

| Step | Needs |
|---|---|
| 1. `Exchange.ManageAsApp` for the robot (admin consent) | A privileged Entra admin: Global Administrator or Privileged Role Administrator (confirm whether Cloud Application Administrator is enough in your tenant) |
| 2 to 7. The role, scope, role group and service principal in Exchange | Exchange Administrator (Organization Management in Exchange). No Entra directory role is assigned to the robot. |

## What the runbooks call (keep this list in step with `infra/runbooks/*.ps1`)

| Command | Parameters used |
|---|---|
| `Get-Recipient` | `Identity` |
| `Get-Mailbox` | `Identity` |
| `Set-Mailbox` | `Identity`, `ForwardingAddress`, `ForwardingSmtpAddress`, `DeliverToMailboxAndForward` (only to clear a forward made the old way, see below) |
| `New-InboxRule` | `Mailbox`, `Name`, `RedirectTo`, `StopProcessingRules`, `Force` |
| `Get-InboxRule` | `Mailbox`, `Identity` |
| `Remove-InboxRule` | `Mailbox`, `Identity`, `Confirm` |
| `Get-MailboxPermission` | `Identity`, `User` |
| `Add-MailboxPermission` / `Remove-MailboxPermission` | `Identity`, `User`, `AccessRights`, `InheritanceType` |
| `Get-RecipientPermission` | `Identity`, `Trustee` |
| `Add-RecipientPermission` / `Remove-RecipientPermission` | `Identity`, `Trustee`, `AccessRights` |

Every call also passes `-ErrorAction`, and the add and remove calls pass `-Confirm`. If a runbook changes, update this
table and the role (step 4).

## Steps

Placeholders: `<robot>` is the Automation account's managed identity (deployment output
`mailboxAutomationIdentityPrincipalId`, and its application id from Entra, Enterprise applications, filter "Managed
identities"). Names below use "staging"; use your own.

### 1. Let the robot sign in to Exchange Online (privileged Entra admin)

From Microsoft's managed identity page (https://learn.microsoft.com/powershell/exchange/connect-exo-powershell-managed-identity):

```powershell
Connect-MgGraph -Scopes AppRoleAssignment.ReadWrite.All,Application.Read.All
$MI_ID = '<mailboxAutomationIdentityPrincipalId>'
$exo = Get-MgServicePrincipal -Filter "AppId eq '00000002-0000-0ff1-ce00-000000000000'"   # Office 365 Exchange Online
New-MgServicePrincipalAppRoleAssignment -ServicePrincipalId $MI_ID -PrincipalId $MI_ID `
  -AppRoleId 'dc50a0fb-09a3-484d-be87-e023b12c6440' -ResourceId $exo.Id                   # Exchange.ManageAsApp
```

**Do not** run the directory role assignment shown in `infra/README.md` (Exchange Administrator) when using this page.

### 2. Connect as an Exchange admin and check the parent role

```powershell
Connect-ExchangeOnline -UserPrincipalName <your admin account>
$cmds = 'Get-Recipient','Get-Mailbox','Set-Mailbox','New-InboxRule','Get-InboxRule','Remove-InboxRule',
        'Get-MailboxPermission','Add-MailboxPermission',
        'Remove-MailboxPermission','Get-RecipientPermission','Add-RecipientPermission','Remove-RecipientPermission'
foreach ($c in $cmds) { Get-ManagementRole -Cmdlet $c | Select-Object @{n='Cmdlet';e={$c}}, Name }
```

Expected: one built-in role, very likely **Mail Recipients**, holds all twelve. If they are split across roles, make one
custom role per parent (steps 3 to 5 for each) and put them all in the role group in step 7.

### 3. Create the custom role

```powershell
New-ManagementRole -Name 'Ticketing Mailbox Changes' -Parent 'Mail Recipients'
```

### 4. Remove every command the runbooks do not use

```powershell
Get-ManagementRoleEntry 'Ticketing Mailbox Changes\*' |
  Where-Object { $cmds -notcontains $_.Name } |
  ForEach-Object { Remove-ManagementRoleEntry -Identity "$($_.Role)\$($_.Name)" -Confirm:$false }
Get-ManagementRoleEntry 'Ticketing Mailbox Changes\*' | Select-Object Name   # should list exactly the twelve
```

### 5. Trim the parameters

`Set-ManagementRoleEntry -Parameters` replaces the whole list, so include the common parameters the runbooks pass
(`ErrorAction`, `Confirm`; keep `WarningAction`, `Verbose` and `Debug` too, they are harmless). Check that each name exists
on the entry first (`(Get-ManagementRoleEntry 'Ticketing Mailbox Changes\Set-Mailbox').Parameters`).

```powershell
$common = 'ErrorAction','WarningAction','Confirm','Verbose','Debug'
# The three inbox rule entries: the parent entries have no Debug or Verbose (and Get-InboxRule no Confirm), so their lists are written out in full.
$explicit = @{
  'New-InboxRule'    = @('Mailbox','Name','RedirectTo','StopProcessingRules','Force','ErrorAction','WarningAction','Confirm')
  'Get-InboxRule'    = @('Mailbox','Identity','ErrorAction','WarningAction')
  'Remove-InboxRule' = @('Mailbox','Identity','Confirm','ErrorAction','WarningAction')
}
$params = @{
  'Get-Recipient'              = @('Identity')
  'Get-Mailbox'                = @('Identity')
  'Set-Mailbox'                = @('Identity','ForwardingAddress','ForwardingSmtpAddress','DeliverToMailboxAndForward')
  'Get-MailboxPermission'      = @('Identity','User')
  'Add-MailboxPermission'      = @('Identity','User','AccessRights','InheritanceType')
  'Remove-MailboxPermission'   = @('Identity','User','AccessRights','InheritanceType')
  'Get-RecipientPermission'    = @('Identity','Trustee')
  'Add-RecipientPermission'    = @('Identity','Trustee','AccessRights')
  'Remove-RecipientPermission' = @('Identity','Trustee','AccessRights')
}
foreach ($c in ($params.Keys + $explicit.Keys)) {
  $list = if ($explicit.ContainsKey($c)) { $explicit[$c] } else { $params[$c] + $common }
  Set-ManagementRoleEntry "Ticketing Mailbox Changes\$c" -Parameters $list
}
```

The important ones are `Set-Mailbox` and `New-InboxRule`: with these lists the robot can change forwarding and nothing else on a mailbox. Forwarding is made with one **inbox rule for each change** (`New-InboxRule -RedirectTo`, named "IT Support forwarding #<change id>", at the top, never deleting mail), so several forwards on one mailbox work and removing one touches no other; the person sees the rule in Outlook's Rules. `Set-Mailbox` stays only to clear a forward made the old way (before inbox rules): see "Roles that already exist" below.

### 6. Limit which mailboxes it can change (the write scope)

**Staging:** a mail-enabled security group (or distribution group) containing **only test accounts**, for example
`Ticketing staging test mailboxes`. Membership is direct only (nested groups are not followed).

```powershell
$dn = (Get-Group 'Ticketing staging test mailboxes').DistinguishedName
New-ManagementScope -Name 'Ticketing staging test mailboxes' -RecipientRestrictionFilter "MemberOfGroup -eq '$dn'"
```

The scope limits the mailbox being **changed** (`Identity`). Put every test account that may be a target or a trustee in
the group as well, so staging tests never touch a real person.

### 7. The role group, and the robot as its member

```powershell
New-RoleGroup -Name 'Ticketing Mailbox Changes (staging)' -Roles 'Ticketing Mailbox Changes' `
  -CustomRecipientWriteScope 'Ticketing staging test mailboxes' `
  -Description 'The ticketing app''s Automation identity: mailbox forwarding, full access and Send As only, test mailboxes only.'

New-ServicePrincipal -AppId '<robot application id>' -ObjectId '<mailboxAutomationIdentityPrincipalId>' `
  -DisplayName 'Ticketing mailbox automation (staging)'
Add-RoleGroupMember -Identity 'Ticketing Mailbox Changes (staging)' -Member '<mailboxAutomationIdentityPrincipalId>'
```

## Roles that already exist (staging, since 26 Nov 2026): add the three inbox rule commands

The custom role was created before forwarding moved to inbox rules (#403) and holds only the nine older commands, so the new
ones go in with `Add-ManagementRoleEntry` (the entry must already exist in the role's parent role, Mail Recipients, and the parameters can only be a subset of the parent's entry;
`-Parameters` gives the trimmed list directly, as in step 5). Tested by hand on the tenant on 3 Dec 2026 with an admin account, not the robot:
`Get-ManagementRole -Cmdlet` puts all three in **Mail Recipients**, the custom role's parent.

`-Parameters` is the whole list. These exact lines were run on the staging tenant on 3 Dec 2026 and are what the staging role
holds now. The Mail Recipients parent entries have no `Debug` or `Verbose` (and `Get-InboxRule` has no `Confirm`), so those are
not in the lists, and a name listed twice is refused (`Remove-InboxRule` already lists `Confirm`):

```powershell
Add-ManagementRoleEntry 'Ticketing Mailbox Changes\New-InboxRule'    -Parameters 'Mailbox','Name','RedirectTo','StopProcessingRules','Force','ErrorAction','WarningAction','Confirm'
Add-ManagementRoleEntry 'Ticketing Mailbox Changes\Get-InboxRule'    -Parameters 'Mailbox','Identity','ErrorAction','WarningAction'
Add-ManagementRoleEntry 'Ticketing Mailbox Changes\Remove-InboxRule' -Parameters 'Mailbox','Identity','Confirm','ErrorAction','WarningAction'
```

Keep `Set-Mailbox` (the forwarding parameters) for now: `Clear-MailForwarding` still uses it
to clear a forward that was made the old way, until none is live; then it can be removed from the role and the runbook.

Forwarding set by hand on a mailbox (`ForwardingAddress` / `ForwardingSmtpAddress`) is left alone by the app, except that
the loop check reads it.

## Check it

1. `Get-ManagementRoleEntry 'Ticketing Mailbox Changes\*' | Format-Table Name, Parameters` shows the twelve commands and
   their trimmed parameters.
2. Run each runbook from the Automation account (or through the app with the switch on) against two test accounts:
   set and clear forwarding (two forwards on one mailbox at once, then remove one), grant and remove full access, grant and remove Send As, and a read.
   Each should report succeeded and read back correctly.
3. Try a change on a mailbox **outside** the group: it must fail as access denied (the app records it as permanent).
4. Permission changes in Exchange are not instant. If a runbook fails with access denied straight after setup, wait and
   try again before changing anything.

## If the managed identity will not take a custom role group

Microsoft documents custom role groups for an app registration with a certificate. The managed identity page shows only
directory roles. A managed identity is a service principal, so this should work, **but it is not documented: this is the
first thing to test on staging.** If `Connect-ExchangeOnline -ManagedIdentity` fails or the runbooks get no commands:

- short term: give the robot **Exchange Recipient Administrator** (smaller than Exchange Administrator) and keep the
  app's own limits (only the seven runbooks can be started);
- long term: an app registration with a certificate in Key Vault, which this custom role group is documented for.

Record what happened in `docs/azure-setup.md` (step 9).

## Production (to decide)

Which mailboxes the robot may change in production: everyone, or everyone except a list (break-glass, service, executive
mailboxes), via a scope such as `RecipientRestrictionFilter` on a group or a custom attribute. Create a separate role group
and scope for production; never reuse the staging test group.
