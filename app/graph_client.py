"""Microsoft Graph client for the shared IT support mailbox.

Mimecast sits in front of Exchange Online as a mail gateway, so it never
enters this integration directly: by the time a message reaches the shared
mailbox, Graph API is the only interface this app needs. Auth is app-only
client-credentials against an Entra ID app registration with Mail.Read and
Mail.Send permissions (admin-consented) scoped to the shared mailbox.

Everything below is stubbed pending the actual app registration. Fill in
GRAPH_* values in .env and flesh out the TODOs when that's ready.
"""

import base64
import html
import re
import threading
import time
from datetime import datetime, timezone
from typing import NamedTuple, Optional
from urllib.parse import quote

import httpx

from app.config import settings

GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
PRESENCE_BATCH = 650  # the most ids getPresencesByUserId accepts in one request
# Outlook keeps the reactions to a message as MAPI extended properties (undocumented by Microsoft; issue #299).
REACTION_PROPERTY_SET = "{41F28F13-83F4-4114-A584-EEDB5A6B0BFF}"
REACTIONS_COUNT_ID = f"Integer {REACTION_PROPERTY_SET} Name ReactionsCount"
REACTIONS_BLOB_ID = f"Binary {REACTION_PROPERTY_SET} Name MapiReactionsBlob"
SENT_ITEMS_SELECT = "id,subject,internetMessageId,sentDateTime,lastModifiedDateTime,toRecipients,ccRecipients"
REACTION_EXPAND = f"singleValueExtendedProperties($filter=id eq '{REACTIONS_COUNT_ID}' or id eq '{REACTIONS_BLOB_ID}')"
USER_SELECT = "id,displayName,mail,jobTitle,department,accountEnabled,userType"
# The ticket page's End user box (#250, app/requester_profile.py). Never mobilePhone.
PROFILE_SELECT = "id,mail,userPrincipalName,jobTitle,department,officeLocation,businessPhones,accountEnabled,userType"
TOKEN_URL_TEMPLATE = "https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"


def _graph_time(moment: datetime) -> str:
    """Graph wants an ISO 8601 UTC time ("2026-10-27T10:00:00Z")."""
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    return moment.replace(microsecond=0, tzinfo=None).isoformat() + "Z"


URL_IN_TEXT = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
URL_TRAILING_PUNCTUATION = ".,;:!?)]}"


def _trim_url(url: str) -> str:
    """Drops trailing punctuation from a URL found in prose, and a closing bracket only when it has no opening one in the URL."""
    while url and url[-1] in URL_TRAILING_PUNCTUATION:
        closer = url[-1]
        opener = {")": "(", "]": "[", "}": "{"}.get(closer)
        if opener and url.count(opener) >= url.count(closer):
            break
        url = url[:-1]
    return url


def end_with_blank_line(body: str) -> str:
    """Exchange adds its compliance disclaimer straight after the last line, so every email ends with a blank line (not doubled)."""
    return body.rstrip("\n") + "\n\n"


def _keep_spaces(escaped: str, at_line_start: bool) -> str:
    """Runs of spaces stay readable in HTML: leading spaces on a line and every space after the first in a run become &nbsp;."""
    escaped = escaped.replace("\t", "    ")
    if at_line_start:
        stripped = escaped.lstrip(" ")
        escaped = "&nbsp;" * (len(escaped) - len(stripped)) + stripped
    return re.sub(r" {2,}", lambda run: " " + "&nbsp;" * (len(run.group()) - 1), escaped)


def plain_to_html(text: str) -> str:
    """Our plain-text email as safe HTML for a reply's `comment` (Exchange puts it in an HTML body, where plain line breaks
    collapse). Everything is escaped, each line break is a <br> (a blank line stays visible), spaces keep their shape, and only
    http and https URLs become links. Used for replies only; fresh sends stay plain text."""
    lines = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        parts, position = [], 0
        for found in URL_IN_TEXT.finditer(line):
            url = _trim_url(found.group())
            parts.append(_keep_spaces(html.escape(line[position:found.start()]), position == 0))
            address = html.escape(url)
            parts.append(f'<a href="{address}">{address}</a>')
            position = found.start() + len(url)
        parts.append(_keep_spaces(html.escape(line[position:]), position == 0))
        lines.append("".join(parts))
    return "<div>" + "<br>".join(lines) + "</div>"


class AccountDetails(NamedTuple):
    """What the nightly Entra check reads of one person: the account switch and the job title ("" when Entra has none, None when the answer lacked the field)."""

    enabled: bool
    job_title: Optional[str]  # None: Graph did not send the field, so nothing is known (a blank title is "")


GRAPH_SCOPE = "https://graph.microsoft.com/.default"
TOKEN_EARLY_SECONDS = 60


_identity_credential = None  # one credential, which also keeps its own token cache
_credential_lock = threading.Lock()
_identity_lock = threading.Lock()  # guards GraphClient's cached identity token


def managed_identity_token() -> tuple[str, float]:
    """(token, expiry as epoch seconds) for Graph from the app's user-assigned managed identity (AZURE_CLIENT_ID). Used only
    for directory reads (`GraphClient._directory_headers`), never for mail or anything else (#547)."""
    from azure.identity import ManagedIdentityCredential

    global _identity_credential
    with _credential_lock:
        if _identity_credential is None:
            _identity_credential = ManagedIdentityCredential(client_id=settings.azure_client_id or None)
        credential = _identity_credential
    token = credential.get_token(GRAPH_SCOPE)
    return token.token, float(token.expires_on)


class GraphClient:
    def __init__(self) -> None:
        self._access_token: str | None = None
        self._token_expires_at: float = 0.0
        self._identity_token: str | None = None
        self._identity_expires_at: float = 0.0

    def _directory_headers(self) -> dict[str, str]:
        """The Authorization header for a directory read. The client secret when there is one (web, worker); otherwise, with
        GRAPH_DIRECTORY_IDENTITY=managedIdentity, the managed identity's token. Only `get_user` and `search_users` call this:
        every other call goes through `_get_access_token`, which needs the secret."""
        if settings.graph_configured or not settings.graph_directory_by_identity:
            return self._authorized()  # as before: the secret's token (people_directory only asks when one of the two is set up)
        with _identity_lock:
            if self._identity_token is None or time.time() >= self._identity_expires_at - TOKEN_EARLY_SECONDS:
                self._identity_token, self._identity_expires_at = managed_identity_token()
            return {"Authorization": f"Bearer {self._identity_token}"}

    def _directory_get(
        self, url: str, params: dict, extra_headers: dict[str, str] | None = None, timeout: float = 15
    ) -> httpx.Response:
        """GET for a directory read. A token fetched before the User.Read.All grant was made carries no roles and stays valid for
        hours, so on a 401 or 403 in identity mode the cached token is dropped and the call is made once more with a fresh one."""
        def attempt() -> httpx.Response:
            return httpx.get(url, params=params, headers={**self._directory_headers(), **(extra_headers or {})}, timeout=timeout)

        response = attempt()
        if settings.graph_directory_by_identity and not settings.graph_configured and response.status_code in (401, 403):
            global _identity_credential
            with _identity_lock:
                self._identity_token, self._identity_expires_at = None, 0.0
            with _credential_lock:
                _identity_credential = None  # best effort: the identity endpoint may still serve its own cached, role-less token (see infra/README.md)
            response = attempt()
        return response

    def _get_access_token(self) -> str:
        if self._access_token and time.time() < self._token_expires_at:
            return self._access_token

        token_url = TOKEN_URL_TEMPLATE.format(tenant_id=settings.graph_tenant_id)
        response = httpx.post(
            token_url,
            data={
                "client_id": settings.graph_client_id,
                "client_secret": settings.graph_client_secret,
                "scope": "https://graph.microsoft.com/.default",
                "grant_type": "client_credentials",
            },
        )
        response.raise_for_status()
        payload = response.json()
        self._access_token = payload["access_token"]
        self._token_expires_at = time.time() + payload["expires_in"] - 60
        return self._access_token

    def object_id_for(self, email: str) -> str | None:
        """The person's Entra object id (what the presence API wants), or None if the directory has
        no such user. GET /users/{email}?$select=id treats the email as the user principal name, the
        usual case; anyone whose sign-in name differs is not found and so never marked out of office.
        Needs User.Read.All (application)."""
        response = httpx.get(
            f"{GRAPH_BASE_URL}/users/{quote(email, safe='')}",
            params={"$select": "id"},
            headers={"Authorization": f"Bearer {self._get_access_token()}"},
            timeout=15,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json().get("id")

    def account_enabled(self, object_id: str) -> bool | None:
        """Whether the person's Entra account is enabled; None when the directory has no such user (see account_details)."""
        details = self.account_details(object_id)
        return None if details is None else details.enabled

    def account_details(self, object_id: str) -> "AccountDetails | None":
        """Whether the person's Entra account is enabled, and their job title (GET /users/{oid}?$select=accountEnabled,jobTitle;
        needs User.Read.All, application). None when the directory has no such user (404). Any other failure raises,
        and the nightly check then leaves that person alone (app/entra_check.py)."""
        response = httpx.get(
            f"{GRAPH_BASE_URL}/users/{quote(object_id, safe='')}",
            params={"$select": "accountEnabled,jobTitle"},
            headers={"Authorization": f"Bearer {self._get_access_token()}"},
            timeout=15,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        body = response.json()
        value = body.get("accountEnabled")
        if not isinstance(value, bool):
            raise ValueError("Graph did not say whether the account is enabled")
        title = body.get("jobTitle")
        return AccountDetails(enabled=value, job_title=(title or "").strip() if "jobTitle" in body else None)

    def mailbox_time_zone(self, email: str) -> str | None:
        """The time zone set on the person's Outlook mailbox, as Graph names it (a Windows name such as
        "GMT Standard Time"; app/time_zones.py turns it into an IANA name), or None when Graph has no such
        mailbox (an external sender, a user without Exchange). GET /users/{email}/mailboxSettings, which
        needs MailboxSettings.Read (application, admin consent). Any other failure raises."""
        response = httpx.get(
            f"{GRAPH_BASE_URL}/users/{quote(email, safe='')}/mailboxSettings",
            params={"$select": "timeZone"},
            headers={"Authorization": f"Bearer {self._get_access_token()}"},
            timeout=15,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json().get("timeZone") or None

    def search_users(self, text: str, limit: int = 25, timeout: float = 15) -> list[dict]:
        """People whose name or address matches `text` (GET /users with `$search`, which needs the `ConsistencyLevel: eventual`
        header), for the portal's people picker (#309). Asks Graph for enabled accounts only (guests and the rest are refused in code, `userType` can be null) and the caller checks the
        answer again (app/people_directory.py), since this is a hint, not the rule. Each row is Graph's own: id, displayName,
        mail, jobTitle, department, accountEnabled, userType. Needs User.Read.All (application). Raises on a failed call.
        $search with $filter is documented (Microsoft Learn, "Use the $search query parameter": the results are the AND of both). UNPROVED until staging: the exact $search/$filter combination is checked there (docs/build-plan.md, Azure-only list)."""
        term = " ".join(text.replace('"', " ").replace("\\", " ").split())[:80]
        if not term:
            return []
        response = self._directory_get(
            f"{GRAPH_BASE_URL}/users",
            {
                "$search": f'"displayName:{term}" OR "mail:{term}"',
                "$filter": "accountEnabled eq true",  # userType is checked in code: `userType eq 'Member'` hides accounts where it is null
                "$select": USER_SELECT,
                "$top": str(limit),
                "$count": "true",
            },
            {"ConsistencyLevel": "eventual"},
            timeout,
        )
        response.raise_for_status()
        return list(response.json().get("value", []))

    def get_user(self, object_id: str) -> dict | None:
        """One person by Entra object id (GET /users/{oid}) with the fields the picker's re-check reads, or None when the
        directory has no such user (404). Needs User.Read.All (application). Any other failure raises."""
        response = self._directory_get(f"{GRAPH_BASE_URL}/users/{quote(object_id, safe='')}", {"$select": USER_SELECT})
        if response.status_code in (400, 404):  # 400: not even an id Graph can read
            return None
        response.raise_for_status()
        return response.json()

    def user_profile(self, object_id: str, timeout: float) -> dict | None:
        """One person's job title, department, office and work phones by object id (GET /users/{oid}, PROFILE_SELECT), for the ticket
        page's End user box (#250), or None when the directory has no such user. Needs User.Read.All (application). Raises on any
        other failure. The answer is shown and cached in memory only: never stored or logged."""
        response = self._directory_get(
            f"{GRAPH_BASE_URL}/users/{quote(object_id, safe='')}", {"$select": PROFILE_SELECT}, timeout=timeout
        )
        if response.status_code in (400, 404):
            return None
        response.raise_for_status()
        return response.json()

    def presences(self, object_ids: list[str]) -> list[dict]:
        """POST /communications/getPresencesByUserId: one reading per id, up to 650 ids a request
        (Presence.Read.All, application). Each reading carries outOfOfficeSettings.isOutOfOffice, which
        covers Outlook automatic replies, Teams scheduled out of office and calendar events marked
        out of office."""
        readings: list[dict] = []
        for start in range(0, len(object_ids), PRESENCE_BATCH):
            response = httpx.post(
                f"{GRAPH_BASE_URL}/communications/getPresencesByUserId",
                json={"ids": object_ids[start : start + PRESENCE_BATCH]},
                headers={"Authorization": f"Bearer {self._get_access_token()}"},
                timeout=30,
            )
            response.raise_for_status()
            readings.extend(response.json().get("value", []))
        return readings

    def send_mail(
        self,
        to_address: str,
        subject: str,
        body: str,
        cc: list[str] | None = None,
        headers: dict[str, str] | None = None,
        attachments: list[tuple[str, str, bytes]] | None = None,
    ) -> None:
        """Sends a plain-text email from the shared mailbox: POST /users/{mailbox}/sendMail (Mail.Send,
        application, limited to that mailbox). Graph answers 202 and the message goes to Sent Items.
        Raises on any failure; the exception text can hold the address, so callers record
        describe_failure() and never str() of it. Graph accepts only X- headers here, and threading
        rests on the ticket reference in the subject, which the inbound side matches on."""
        message = self._mail_message(to_address, subject, cc, headers, attachments)
        message["body"] = {"contentType": "Text", "content": end_with_blank_line(body)}
        response = httpx.post(
            f"{GRAPH_BASE_URL}/users/{quote(settings.graph_shared_mailbox, safe='@')}/sendMail",
            json={"message": message, "saveToSentItems": True},
            headers={"Authorization": f"Bearer {self._get_access_token()}"},
            timeout=30,
        )
        response.raise_for_status()

    @staticmethod
    def _mail_message(
        to_address: str, subject: str, cc: list[str] | None, headers: dict[str, str] | None,
        attachments: list[tuple[str, str, bytes]] | None,
    ) -> dict:
        """The parts of a Graph message that sendMail and reply share: subject, explicit recipients, X- headers, files."""
        message: dict = {
            "subject": subject,
            "toRecipients": [{"emailAddress": {"address": to_address}}],
            "ccRecipients": [{"emailAddress": {"address": address}} for address in (cc or [])],
        }
        if attachments:
            # (name, content type, bytes), sent inline: a request is limited to about 4 MB and base64 adds a third (app/msp.py keeps within it).
            message["attachments"] = [
                {
                    "@odata.type": "#microsoft.graph.fileAttachment", "name": name, "contentType": content_type,
                    "contentBytes": base64.b64encode(data).decode("ascii"),
                }
                for name, content_type, data in attachments
            ]
        if headers:
            message["internetMessageHeaders"] = [{"name": name, "value": value} for name, value in headers.items()]
        return message

    def reply_to_message(
        self,
        message_id: str,
        to_address: str,
        subject: str,
        comment: str,
        cc: list[str] | None = None,
        headers: dict[str, str] | None = None,
        attachments: list[tuple[str, str, bytes]] | None = None,
    ) -> None:
        """Sends an email as a reply in an existing conversation: POST /users/{mailbox}/messages/{id}/reply (Mail.Send, application,
        limited to that mailbox; never createReply, whose draft needs Mail.ReadWrite). The new text goes in `comment` as HTML (plain_to_html; Exchange makes it an HTML body, ending in an empty line
        for the disclaimer), so Exchange quotes the replied-to message and its history below it (Graph rejects `comment` together with `message.body`). The
        recipients are set explicitly in `message`, never Graph's default reply recipients. Graph answers 202, saves the reply to
        Sent Items and returns no id. Raises on any failure; a 404 means the replied-to message is gone."""
        message = self._mail_message(to_address, subject, cc, headers, attachments)
        response = httpx.post(
            f"{GRAPH_BASE_URL}/users/{quote(settings.graph_shared_mailbox, safe='@')}/messages/{quote(message_id, safe='')}/reply",
            json={"message": message, "comment": plain_to_html(comment.rstrip("\n")) + "<div><br></div>"},
            headers={"Authorization": f"Bearer {self._get_access_token()}"},
            timeout=30,
        )
        response.raise_for_status()

    def recent_sent_items(self, limit: int = 15) -> list[dict]:
        """The newest messages in Sent Items (GET .../mailFolders/sentitems/messages, newest first: Mail.Read, limited to the mailbox),
        with the fields that match one to an outbox row. Used right after a send to learn the id of the copy Graph saved."""
        response = self._mail_get(
            "mailFolders/sentitems/messages", params={"$select": SENT_ITEMS_SELECT, "$orderby": "sentDateTime desc", "$top": limit}
        )
        response.raise_for_status()
        return response.json().get("value", [])

    def _authorized(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._get_access_token()}"}

    def list_subscriptions(self) -> list[dict]:
        """GET /subscriptions: every subscription this app registration holds (following pages)."""
        subscriptions: list[dict] = []
        url: str | None = f"{GRAPH_BASE_URL}/subscriptions"
        while url:
            body = self._get_json(url)
            subscriptions.extend(body.get("value", []))
            url = body.get("@odata.nextLink")
        return subscriptions

    def create_subscription(
        self, resource: str, notification_url: str, lifecycle_url: str, client_state: str, expires_at: datetime
    ) -> dict:
        """POST /subscriptions for new mail. Graph calls notification_url back (validationToken) before it
        answers, so the public app must be reachable. lifecycleNotificationUrl can only be set here.
        The reply carries the subscription id and the expiry Graph actually granted."""
        response = httpx.post(
            f"{GRAPH_BASE_URL}/subscriptions",
            json={
                "changeType": "created",
                "notificationUrl": notification_url,
                "lifecycleNotificationUrl": lifecycle_url,
                "resource": resource,
                "expirationDateTime": _graph_time(expires_at),
                "clientState": client_state,
            },
            headers=self._authorized(),
            timeout=30,
        )
        response.raise_for_status()
        return response.json()

    def renew_subscription(self, subscription_id: str, expires_at: datetime) -> dict:
        """PATCH /subscriptions/{id}: the new expiry. 404 means the subscription is gone."""
        response = httpx.patch(
            f"{GRAPH_BASE_URL}/subscriptions/{quote(subscription_id, safe='')}",
            json={"expirationDateTime": _graph_time(expires_at)},
            headers=self._authorized(),
            timeout=30,
        )
        response.raise_for_status()
        return response.json()

    def delete_subscription(self, subscription_id: str) -> None:
        """DELETE /subscriptions/{id}. Already gone counts as done."""
        response = httpx.delete(
            f"{GRAPH_BASE_URL}/subscriptions/{quote(subscription_id, safe='')}",
            headers=self._authorized(),
            timeout=30,
        )
        if response.status_code != 404:
            response.raise_for_status()

    def inbox_delta_page(self, link: str | None, since: datetime | None = None) -> dict:
        """One page of the inbox delta query (GET .../mailFolders/inbox/messages/delta). With no link it
        starts a fresh sync of mail received since `since`; with a link (a nextLink or the deltaLink of
        an earlier run) it carries on from there. The reply holds `value` and either `@odata.nextLink`
        or `@odata.deltaLink`. Only ids are asked for: the mail itself is fetched by inbound processing.
        Needs Mail.Read, limited to the mailbox."""
        if link is None:
            mailbox = quote(settings.graph_shared_mailbox, safe="@")
            params = {"$select": "id,receivedDateTime"}
            if since is not None:
                params["$filter"] = f"receivedDateTime ge {_graph_time(since)}"
            return self._get_json(f"{GRAPH_BASE_URL}/users/{mailbox}/mailFolders/inbox/messages/delta", params=params)
        return self._get_json(link)

    def sent_items_delta_page(self, link: str | None, since: datetime | None = None, expand: bool = True) -> dict:
        """One page of the Sent Items delta query (GET .../mailFolders/sentitems/messages/delta), like inbox_delta_page,
        for the Outlook reactions job (#299). It asks for what is needed to match a message to its ticket and for the two
        extended properties Outlook keeps reactions in (REACTIONS_COUNT_ID, REACTIONS_BLOB_ID). A message with no reaction
        comes back without `singleValueExtendedProperties`. `expand=False` leaves the properties out (the job falls back to it when Graph refuses
        `$expand` on a delta query). Needs Mail.Read, limited to the mailbox."""
        if link is None:
            mailbox = quote(settings.graph_shared_mailbox, safe="@")
            params = {"$select": SENT_ITEMS_SELECT}
            if expand:
                params["$expand"] = REACTION_EXPAND
            if since is not None:
                params["$filter"] = f"receivedDateTime ge {_graph_time(since)}"
            return self._get_json(f"{GRAPH_BASE_URL}/users/{mailbox}/mailFolders/sentitems/messages/delta", params=params)
        return self._get_json(link)

    def get_sent_message_reactions(self, message_id: str) -> dict | None:
        """One sent message with the reaction properties, for a changed message whose delta entry came without them (a
        delta query may not expand extended properties; the job then reads the message itself). None if it is gone."""
        response = self._mail_get(
            f"messages/{quote(message_id, safe='')}", params={"$select": SENT_ITEMS_SELECT, "$expand": REACTION_EXPAND}
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def _get_json(self, url: str, params: dict | None = None) -> dict:
        # A stored or server-supplied link is only ever followed on Graph itself, so the token is
        # never sent anywhere else.
        if not url.startswith(GRAPH_BASE_URL + "/"):
            raise ValueError("Refusing to send a Graph token to a link outside Graph")
        response = httpx.get(
            url, params=params, headers={**self._authorized(), "Prefer": "odata.maxpagesize=50"}, timeout=30
        )
        response.raise_for_status()
        return response.json()

    def _mail_get(
        self, path: str, params: dict | None = None, headers: dict | None = None, timeout: int = 30
    ) -> httpx.Response:
        return httpx.get(
            f"{GRAPH_BASE_URL}/users/{quote(settings.graph_shared_mailbox, safe='@')}/{path}",
            params=params,
            headers={"Authorization": f"Bearer {self._get_access_token()}", **(headers or {})},
            timeout=timeout,
        )

    def get_message(self, message_id: str) -> dict | None:
        """One message of the shared mailbox, or None if it is gone (moved or deleted since Graph told us):
        GET /users/{mailbox}/messages/{id} (Mail.Read, application, limited to that mailbox). A change
        notification carries only ids, so this is where the mail itself is read. uniqueBody is the new text
        of a reply without the quoted thread, and the Prefer header makes Graph give it as plain text, so no
        HTML is parsed here. internetMessageHeaders carries Auto-Submitted and the other headers the auto-reply
        filter reads. Raises on any other failure (the caller retries)."""
        response = self._mail_get(
            f"messages/{quote(message_id, safe='')}",
            params={
                "$select": "id,internetMessageId,conversationId,subject,from,sender,toRecipients,ccRecipients,"
                "uniqueBody,body,internetMessageHeaders,hasAttachments,receivedDateTime,isDraft"
            },
            headers={"Prefer": 'outlook.body-content-type="text"'},
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def get_attachments(self, message_id: str) -> list[dict]:
        """What is attached to a message (GET .../messages/{id}/attachments): id, name, contentType, size, isInline
        and @odata.type for each, without the bytes, so a file over the size limit is never downloaded. Item and
        reference attachments (an attached email, a link) come back too, with another @odata.type, for the
        caller to skip. The bytes of a file come from get_attachment_bytes."""
        response = self._mail_get(
            f"messages/{quote(message_id, safe='')}/attachments",
            params={"$select": "id,name,contentType,size,isInline"},
        )
        if response.status_code == 404:
            return []
        response.raise_for_status()
        return response.json().get("value", [])

    def get_attachment_bytes(self, message_id: str, attachment_id: str) -> bytes | None:
        """The raw bytes of one attachment: GET .../attachments/{id}/$value. None if it is gone."""
        response = self._mail_get(f"messages/{quote(message_id, safe='')}/attachments/{quote(attachment_id, safe='')}/$value", timeout=120)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.content


graph_client = GraphClient()
