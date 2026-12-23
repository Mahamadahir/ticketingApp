# Teams: setup and testing guide

For the owner. How to switch on the Teams features on staging (then production) and how to test each one once it is live.

**Everything here is an Azure-only check.** None of it can be proved on a laptop: it needs a public HTTPS address, a real
Teams tenant and Microsoft's services. Local tests cover the handler logic with simulated payloads only. The staging
checklist is in `docs/azure-setup.md` (step 7 and the checklist at the end) and `docs/build-plan.md`; this guide does not
repeat it and does not replace it.

**Where Microsoft's own screens are involved** (the Teams admin center, Workflows, Entra), the steps below are general
and are marked "check against Microsoft's current documentation". Menu names and limits change and the repo does not
record them, so none are given here.

Sources: `infra/README.md` ("Teams and out-of-office", "Teams bot", "Role assignments"), `docs/plan.md`,
`docs/build-plan.md` (8A to 8H), `app/teams_*.py`, `app/bot_*.py`, `app/reply_channel.py`, `teams-app/`,
`app/settings_store.py`.

## 1. What Teams does in this app

Two separate things, switched on separately.

**A. Channel post (Workflows webhook), phase 2.** No bot and no app package.

- `TEAMS_NEW_TICKET_ENABLED`: a card in an IT-only channel for each new ticket.
- `TEAMS_NOTIFICATIONS_ENABLED`: an unread notification is also posted to the channel (an @mention) after the person's delay.
- Both are sent by the worker, from an outbox, through one webhook URL.

**B. The Teams bot, phase 8** (`TEAMS_BOT_ENABLED`, off by default; with it off the route answers 404). People install the
app and chat with the bot in their personal chat.

| Part | What it does | Where |
|---|---|---|
| 8A foundation | `POST /api/teams/messages` on the public app; checks the Bot Framework token and the tenant; stores the person's conversation when they install the app | `app/teams_bot.py`, `app/teams_bot_auth.py`, `app/bot_connector.py`, `app/teams_conversations.py` |
| 8B direct messages | A notification's Teams copy goes to the person as a direct message from the bot if they have installed it; else to the channel as an @mention if `TEAMS_NOTIFICATIONS_ENABLED` is on; else it is dropped | `teams.route_for`, `app/bot_cards.py` |
| 8C approvals | The "waiting for your approval" card has Approve and Decline buttons and a comment box. The vote follows the existing approval rules and is recorded "via Teams" | `app/teams_approvals.py` |
| 8D intake | A person messages the bot: a ticket is raised (`source=teams`) or the message is added to one of their open tickets | `app/teams_intake.py`, `app/intake.py` |
| 8G reactions | A reaction to a bot message is recorded; soft effects only (rating, acknowledgement); it never closes a ticket | `app/reactions.py`, `app/teams_reactions.py` |
| Mailbox changes | Typing `mailbox` or `forward` (or pressing "Set up a mailbox change" on the help card) starts the same flow as the portal's, with Cancel and Stop cards. Offered only while a request type with a mailbox action is on offer | `app/teams_mailbox.py`, `app/bot_mailbox_cards.py` |
| Log as ticket (message action) | An agent picks More actions > Log as ticket on any Teams message (personal chat, group chat or channel post). A dialog shows the author and the text, with an editable Subject and an optional Note for IT. Log it makes a `source=teams` ticket in New with the message's **author** as requester (matched by Entra object id), the agent as follower (not for their own message) and the note as an internal note; the author gets the normal acknowledgement (Teams if they have the app, otherwise email). Agents only; refused for guests, other tenants, apps and never-follow authors. An agent's own message is allowed: they are the requester and are not also added as follower; one ticket per message; text only, attachments are not copied. Needs the app package version raised (the manifest has a `composeExtensions` command `logAsTicket`) | `app/teams_log_message.py`, `teams-app/manifest.template.json` |
| Replies back to Teams | An agent's reply or an automatic notice goes by the channel the requester last wrote in (`ticket.last_requester_channel`). On a Teams ticket it is a message in their chat, plus an email if they chose "Teams and email" in My settings or the message copies followers | `app/reply_channel.py` |
| Fallback to email | When the bot gives up on a Teams message (app removed, refused, retries ran out), the email is queued then, so a reply is not lost | `reply_channel.email_instead` |

**Live (PR #502, issue #496, merged):** a Teams reply that keeps failing retries after 1, 2, 4, 8 minutes and so on, then goes by email once
the next wait would pass the setting `teams_reply_email_fallback_minutes` (default 15, 1 to 240, Teams group). A refused request
(the app was removed) goes by email at once. Also open: #495 (the ticket thread showing both channels for a reply sent by Teams and email).

**Does a personal install make Log as ticket appear in every chat and channel?** Microsoft Learn does not say so, and the pages
I read suggest it may not, so treat it as unproven and test it (row "Log as ticket" in section 3). What the documentation does say
(read 18 Dec 2026; Microsoft changes these pages, so check the current text):

- Message extensions support the personal, channel, chat and meeting scopes (`concepts/design/app-structure`).
- On "Designing your message extension": a message extension added in a channel, chat or meeting is usable only by the person who added it, in that
  context (`messaging-extensions/design/messaging-extension-design`).
- The command's `context: ["message"]` makes it appear in a message's More actions menu; message actions of organisation-made apps are
  not shown directly, only after More actions, and the menu keeps the three most recent (`.../action-commands/define-action-command`).
- Our manifest declares the bot with scope `personal` only. The page "Understand how message extensions work" says a message extension is a
  bot-based service and that you must register your web service as a bot; it does not say which scope a command needs.
- Teams does not support message extension options in group chats with external users (`messaging-extensions/what-are-messaging-extensions`).
  A Microsoft Q&A answer (not reference documentation) says bots and message extensions do not work in private or shared channels.

If the action is missing in group chats or channels after a personal install, the likely fix (not tried) is to add `team` and `groupChat` to
`bots[].scopes` in `teams-app/manifest.template.json` and add the app to that chat or team. The `message` handler already ignores anything but
personal chats, so widening the scopes does not make the bot answer in groups. Verify on staging before telling agents it works everywhere.

Admin settings for Teams (Admin > Settings, Teams group unless noted; defaults from `app/settings_store.py`):

- `teams_unread_minutes`: how long a notification stays unread before it is also sent to Teams (each person can set their own).
- `teams_hold_while_active_minutes` (default 5, 0 is off): a due Teams copy waits while the person was active in the web app.
- `teams_pending_choice_hours` (default 24): how long the "which request?" question waits before it and its files are dropped.
- `teams_offer_resolved_days` (default 2, 0 = never): with nothing open, the bot offers only Resolved requests resolved within this many days (from the time they were resolved), capped by Auto-close's days (`auto_close_after_days`) when Auto-close is on. Older ones are not offered and a new request is raised; a message that names the request (`INC-1042: ...`) still goes to it.
- `teams_max_per_person_hour` (default 30, a placeholder until the real limit is agreed): most tickets and replies from one person in an hour.
- `teams_reply_email_fallback_minutes` (default 15, 1 to 240): how long a failing Teams reply is retried before it goes by email.

## 2. Setup, step by step

Azure-only. The owner has Owner on `rg-ticketing-staging` (conditional: no privileged roles). The Deploy workflow's identity
has Contributor only and deploys with `ASSIGN_ROLES=false`, so role assignments are written by hand (`infra/README.md`,
"Role assignments"). Staging progress is tracked in `docs/azure-setup.md`. The platform deploy that adds the registry,
storage and Key Vault comes first, and no app has been deployed there yet (as of the last notes in `CLAUDE.md`).

### 2.1 The channel post (part A)

1. In the support channel, add a Workflows webhook ("Post to a channel when a webhook request is received"). Check against
   Microsoft's current documentation for where this is in Teams. Keep the channel IT-only: cards show ticket subjects.
2. Copy the URL. It is a credential: anyone holding it can post.
3. Put it in the GitHub `staging` environment as the secret `TEAMS_NEW_TICKET_WEBHOOK_URL`. The deploy stores it in Key Vault
   as `teams-new-ticket-webhook-url`; only the worker identity may read it. Never put it in a file, a parameter file or a
   chat. Supply it on every deploy once set, or the new revision loses it.
4. Set the GitHub Environment variables `TEAMS_NEW_TICKET_ENABLED=true` and, if wanted, `TEAMS_NOTIFICATIONS_ENABLED=true`,
   and `PUBLIC_BASE_URL` so cards link to tickets (`docs/azure-setup.md`, step 7).
5. The worker must be deployed (`deployWorker` true). With it off, posts queue and nothing sends them.
6. Under `ASSIGN_ROLES=false` the worker's read access to the webhook secret is one of the role assignments written by hand;
   see `infra/README.md`, "Role assignments", for what applies.

The Deploy workflow refuses a switch that is on without the webhook secret, or a value other than `true` or `false`.

### 2.2 The bot (part B)

GitHub `staging` environment, names exactly as in `infra/README.md`:

| Kind | Name | Notes |
|---|---|---|
| Variable | `TEAMS_BOT_ENABLED` | `true` switches the bot on; needs `DEPLOY_PUBLIC_APP=true` |
| Variable | `TEAMS_BOT_IDENTITY` | `managedIdentity` (default) or `clientSecret` |
| Variable | `TEAMS_BOT_APP_ID` | only for `clientSecret` |
| Variable | `TEAMS_BOT_TENANT_ID` | defaults to the subscription's tenant |
| Secret | `TEAMS_BOT_CLIENT_SECRET` | only for `clientSecret`; supply on every deploy once set |

1. **Pick the identity.**
   - `managedIdentity` (the default): the template makes the user-assigned identity `id-ticketing-<env>-bot`, attaches it to
     the public app and the worker, and registers the bot as it. No app registration and no secret.
   - `clientSecret`: make an Entra app registration by hand (single tenant, no redirect URI, no API permissions), set its
     client id as `TEAMS_BOT_APP_ID` and its secret as `TEAMS_BOT_CLIENT_SECRET` (stored in Key Vault as
     `teams-bot-client-secret`; only the public app and worker identities may read it). Check the Entra steps against
     Microsoft's current documentation.
2. **Run the platform deploy** with the variables set. The template makes the Azure Bot (F0, single tenant) with the Teams
   channel on and the messaging endpoint `<public app>/api/teams/messages` (`infra/modules/teams-bot.bicep`). The Deploy
   workflow refuses the switch on without the public app, or `clientSecret` without its id and secret.
3. **Take the application id** from the deployment outputs: `teamsBotAppId` (with a managed identity, the identity's client
   id). It is an identifier, not a secret.
4. **Write any role assignments by hand** that the deploy skipped (`ASSIGN_ROLES=false`). `infra/README.md` says the owner
   writes them when an identity or a secret is added. Confirm the bot identity or secret reaches the public app and the worker.
5. **Build the app package:**

   ```
   python teams-app/build_package.py --environment staging --bot-app-id <teamsBotAppId> \
       --public-base-url https://<public app> --developer-name "Vardags IT"
   ```

   - `--environment` (required): `staging` or `production`. The names shown in Teams differ ("IT Support (staging)" and "IT Support").
   - `--bot-app-id` (required): a GUID.
   - `--public-base-url`: an https address. The website, privacy and terms addresses default to `<base>/portal`,
     `<base>/legal/privacy` and `<base>/legal/terms`; each can be set by hand with `--website-url`, `--privacy-url` and
     `--terms-url` (then the base URL is not needed for it).
   - `--developer-name`: default "IT Support"; the publisher shown in Teams.
   - `--version` (default `1.0.0`): raise it each time the package changes, or Teams keeps the old one. Uploaded so far on
     staging: `1.0.0`, then `1.1.0` (the Log as ticket action). **The package that lets people attach files (#540,
     `supportsFiles` is now true) is another change: upload it as `1.2.0`** (or higher than the one installed), or the paperclip
     stays missing.
   - `--file-permission`: adds the permission `File.ReadSelected.User` (RSC, type Application, with `webApplicationInfo.id` the
     bot's application id). Microsoft requires it of a bot that downloads files **from 15 January 2027**, and **before that date
     Teams does not accept it**: the app cannot be installed or updated ("Requested permission is not recognized."). So leave it
     off until 15 January 2027, then build a new version with it and publish it worldwide by **1 March 2027**. Users or admins may
     be asked to approve the permission on update. Source: Microsoft Learn, "Send and receive files" (bots-filesv4), Known issues.
   - `--out` (default `dist`): the zip is `it-support-<environment>-<version>.zip` (manifest, colour and outline icons). Personal scope only.
   - The privacy and terms pages are the templates `legal_privacy` and `legal_terms` under Admin > Email templates. A
     placeholder says when they are not written yet: write them before go-live.
6. **Upload in the Teams admin center** (Manage apps, upload a new app). Check against Microsoft's current documentation,
   including whether the app needs approving or publishing before people can see it.
7. **Install it for a test user first.** The install stores their conversation (audit entry `teams_bot_installed`).
8. **Then for everyone, if wanted:** an admin app setup policy can install it for people. Check against Microsoft's current
   documentation. `infra/README.md` records Microsoft's behaviour that an app installed that way cannot be uninstalled by
   the person. If someone removes it themselves, the next message to them is refused (403 or 404) and the bot falls back to
   the channel mention where that is switched on; a reply to a requester is emailed.
9. **Check the worker is running.** It sends the messages to people.

## 3. Testing checklist

Azure-only. Use a test user who has installed the app and, for the agent side, a second account that is an agent. Where to
look when something does not happen: the app logs (Application Insights or the Container Apps log stream), Admin >
Scheduled jobs (the `teams-posts` job runs every 15 seconds; Run now prompts it), the ticket's events and the Audit log.
Failed sends are retried with backoff (2, 4, 8, 16, 32, 60 minutes) and a refused request is given up on.

| Feature | Do this | Expect | If not, look at |
|---|---|---|---|
| Install | Install the app for the test user | Audit log entry `teams_bot_installed` | Public app log for the POST to `/api/teams/messages`: a 401 is a token failure, a 403 is another channel or tenant (`TEAMS_BOT_TENANT_ID`) |
| Help | Send `help` or `?` | The help text, with a "Set up a mailbox change" button while that is on offer | Public app log |
| Uninstall | Remove the app | Audit entry `teams_bot_uninstalled` | as Install |
| Channel post | Raise a ticket in the portal | A card in the channel | Scheduled jobs (`teams-posts`); the worker's warning about a missing webhook; the secret and its role assignment |
| Notification copy to the channel | Assign a ticket to a user who has not installed the app; leave the bell unread past their delay | An @mention post in the channel (needs `TEAMS_NOTIFICATIONS_ENABLED`) | `teams_unread_minutes` and the person's own delay; `teams_hold_while_active_minutes` holds it while they are active in the web app |
| Notification as a direct message | The same, with the app installed | A direct message from the bot after the delay | The person's notification settings (Teams on for that event); outbox backoff |
| Approvals | Raise a request that needs approval; the approver has the app | The card shows request type, who asked, their answers and the vote needed; Approve or Decline with a comment records the vote and the event reads "via Teams: comment" | The approval's votes and the ticket events; a vote that is not theirs is refused |
| New ticket | Message the bot with some text | A new ticket in New for triage, `source=teams`, "Raised in Teams by"; the acknowledgement text is the answer | The queue; the hourly limit; the Audit log |
| Reply to the one open ticket | With one open ticket, send a message | Added to it; a card names the ticket with "Not this one? Start a new request"; the assignee is told | The ticket thread |
| Not this one | Press "Not this one? Start a new request" | The message and its files move to a new ticket | Both tickets' threads |
| Choice card | With several open tickets, send a message | A card lists them (reference, subject, category, date opened, status; five to a page with Show more) and "a new request"; the press answers in place | `teams_pending_choice_hours`; only tickets where the person is the requester are listed; Resolved ones only if resolved within `teams_offer_resolved_days` |
| `new:` | Start a message with `new:` | Always a new ticket, even with open ones | |
| Ticket reference | Start with `INC-1042:` for a ticket of theirs, then for someone else's | The first goes straight to that ticket; the second says it is not theirs, with no details | |
| Files | Attach files to a message (the paperclip needs a package version newer than the one installed before #540, with `supportsFiles` true: see 2.2 step 5) | Checked at once within email's limits (how many, how large, not empty, not a blocked type); what is refused leaves an event and is named in the answer. The bot runs on the public app, which has no storage role, so the files that pass wait in the database (`pending_attachment`) and the worker's `pending-files` job stores them on the ticket within about 15 seconds (a failed try backs off, and after 6 failures or 24 hours the ticket gets an event "could not be stored"; the message is never lost). Where storage is available but a save fails (a Blob error), the same queue is used, for Teams and for mail intake, instead of dropping the file; the file is named as not kept only if queuing fails too. An email about the message waits up to 10 minutes for its files. With the choice card the files wait and the press queues them. A picture pasted into the chat works too. With `TEAMS_BOT_IDENTITY=clientSecret` an attached file is not kept and the answer says the bot cannot download files | Ticket events; the worker's `pending-files` runs; no `AuthorizationPermissionMismatch` in the public app's log |
| Thanks to a Resolved ticket | With none open but one resolved within `teams_offer_resolved_days`, send "thanks" | Added to the latest such ticket, which stays resolved. Other text asks first, since adding to a Resolved ticket reopens it. With the ticket resolved longer ago (or the setting at 0), either message raises a new request, and `INC-1042: ...` still goes to the named ticket | Admin > Thanks rules; Admin > Settings > Teams |
| Closed ticket | Message after the ticket is Closed | A new ticket; a Closed one is never added to | |
| Never follow | Message from an address on the never-follow list | Ignored and audited (`ignored_never_follow`) | Audit log; Admin > Never follow |
| Rate limits | Send more than `teams_max_per_person_hour` in an hour; then a burst in a minute | Further messages make nothing; the bot says so once a minute at most | Teams settings |
| Repeated activity | Hard to force: Teams resends an activity after a slow answer | Nothing is made twice (one `TeamsIntake` row per message) | Duplicate tickets would be a bug: report it |
| Mailbox flow | Type `mailbox` or `forward` | The menu card, then the form; the portal's checks; a refusal keeps what was typed; Full access and Send As ask for confirmation; Cancel and Stop now work | The mailbox automation must be switched on with a request type that has a mailbox action (`infra/README.md`, "Mailbox changes") |
| Log as ticket | In a chat or channel, open More options (...) > More actions > Log as ticket on a colleague's message (the app package must be the new version, uploaded again and updated; fully quit and reopen Teams if the action is missing). As an agent: the dialog shows the author and the text; change the Subject, add a note, press Log it | A ticket in New, `source=teams`, requester = the **author** (not you), you as follower, the note as an internal note, event "Logged from a Teams message by <you>"; the author gets the acknowledgement in Teams if they have the app, otherwise by email; you see the reference with Open ticket. Logging the same message again shows the same ticket. As a non-agent: "Only IT agents can log a message as a ticket". Also try: a guest's message, a bot's message, a never-follow author (each refused), your own message (works: you are the requester and not also a follower), a group chat and a channel post (works), a message with a file (text only; the dialog says attachments are not copied). Also check the logged text is readable (mentions, line breaks) | The public app log for the `composeExtension/fetchTask` and `submitAction` invokes (a 401 or 403 is the token or tenant); the ticket's events and Audit log (`logged_from_teams_message`); the answer must reach Teams within about 5 seconds; an author with no account yet is looked up in the directory by object id via Graph, not through the chat. The public app has no Graph secret, so it reads the directory as its own managed identity (`GRAPH_DIRECTORY_IDENTITY=managedIdentity`, set by the Bicep with the bot on), which needs the Graph application permission `User.Read.All` granted by hand (`infra/README.md`, "Directory reads for Log as ticket"). A missing grant shows as "I could not look the author up in the directory just now" and a `people lookup failed ... 403` warning in the public app log; the scopes note in section 1 (a personal install may not be enough) |
| Reactions | React to a bot message about a ticket | Recorded with soft effects only (acknowledgement, rating); the ticket never closes | The ticket thread, Team activity |
| Agent reply back to Teams | An agent replies (Reply to user) on a Teams-raised ticket | A message in the requester's chat within about 15 seconds, as tidy chat text: a bold **INC-36 · Subject** line, the agent's words as typed (no markdown from them, line breaks kept, no greeting or signature) and an "Open in the portal" link (feedback and reopen links are short working links too); with files, a "Files: a.pdf. Open them in the portal" line instead. Check on a real client: no stray backslashes before full stops, hyphens or underscores, line breaks show, and the links are clickable (#549). And an email too if they chose "Teams and email" or the reply copies followers | `app/reply_channel.py` rules; Admin > Outbound mail; the `teams-posts` job |
| Reply follows the last channel | Requester emails, then messages the bot, then an agent replies | The reply goes by Teams, the last channel they wrote in | `ticket.last_requester_channel` |
| Uninstall and fallback | The person removes the app themselves; an agent replies | The Teams message is refused (403 or 404) and the email goes instead. The wait is the `teams_reply_email_fallback_minutes` setting (#502, merged) | Admin > Outbound mail; the `teams-posts` job |
| Legal pages | Open `<public app>/legal/privacy` and `/legal/terms` | The admin-written text | Admin > Email templates |

Add to the staging checklist anything here that fails.

### Files: what Microsoft requires of the bot (#540)

Source: Microsoft Learn, "Send and receive files" (`microsoftteams/platform/bots/how-to/bots-filesv4`), "Authenticate bot file requests". Check
the page again when you roll out; Microsoft updated it on 20 November 2026.

- A download sends the bot's own app-only token for the host of the download address (`https://<host>/.default`), requested for
  the tenant Teams gives with the file. The app does this in `bot_connector.FILE_TOKENS`.
- The token must come from a managed identity, certificate or federated credential. **A client secret does not work** for it, and from
  1 March 2027 a secret-based file request gets HTTP 401. This app has only the managed identity, so with
  `TEAMS_BOT_IDENTITY=clientSecret` the bot has no file token: until 1 March 2027 it still downloads through the `tempauth`
  parameter on the address (Microsoft's fallback); after that, or without it, the file is not kept and the answer says the bot cannot
  download files. Use `managedIdentity` if people are to send files.
- A managed identity gets tokens only for its own tenant, so a file from another tenant is not kept.
- Pictures pasted into the chat are different: they come from the Bot Connector address and use the Bot Connector token, as before.

## 4. What Teams does not do, compared with email

- Forwards and their rules (an agent forwarding to the shared mailbox) are an email feature; Teams' equivalent for logging a colleague's message is Log as ticket (section 1). It does not read forward rules (`Resolved - <category>`, followers from the chain), copy files or join an earlier ticket: it makes one new ticket per message.
- `Resolved - <category>` logging of a finished job (`app/logged_resolved.py`, #415) is an email forward only.

Nothing is designed here. Further gaps belong in the issue tracker. A ticket logged by a `Resolved - <category>` forward sends the
requester and followers no "was resolved" or "was closed" Teams message or bell entry until they reply or reopen it (#418). If this list matters for a decision, confirm it against `app/inbound.py` and `app/teams_intake.py`.

## 5. Rollback

Azure-only, unproved.

- **Bot off:** set `TEAMS_BOT_ENABLED` to `false` (or unset it) and redeploy. The route answers 404. Notification copies then
  go to the channel mention if `TEAMS_NOTIFICATIONS_ENABLED` is on, else they are dropped; replies to requesters go by email.
  The deploy does not delete the Azure Bot or the identity (incremental deployments never delete; `infra/README.md`);
  remove them by hand if wanted.
- **Package:** remove the app from the Teams admin center, and from any setup policy that installs it. Check against
  Microsoft's current documentation.
- **Channel post off:** set `TEAMS_NEW_TICKET_ENABLED` and `TEAMS_NOTIFICATIONS_ENABLED` to `false`. To remove the webhook,
  delete the Key Vault secret `teams-new-ticket-webhook-url` and the worker's role assignment on it by hand: deploying with it
  empty only stops wiring it.
- **Stored conversations** (`teams_conversation`) stay until the person uninstalls, or anonymisation deletes them.
