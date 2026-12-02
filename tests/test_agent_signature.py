"""#400: emails an agent sends under their own name end with their text signature (the "Agent signature" template, the
job title stored on the user). Automatic emails carry none; the message kept on the ticket never does."""

import httpx
from sqlmodel import select

from app import email_templates, mail, outbox
from app.closing import close_ticket
from app.config import settings
from app.graph_client import GraphClient
from app.messages import preview_email, requester_visible_messages
from app.models import Message, User
from app.resolution import resolve_ticket
from tests.conftest import create_team
from tests.test_email_header import agent_of, edit, fresh
from tests.test_email_preview import preview, ticket_for_email
from tests.test_msp import mail_on, message, msp_mail, send, set_msp, triaged  # noqa: F401  (mail_on is a fixture)
from tests import test_msp_actions as actions
from tests.test_outbound_mail import dev_mail, email, reply_row, rows  # noqa: F401  (dev_mail is a fixture)

SIGNATURE = (
    "Agent Ann\n{title}\n\nTel: +44 (0)207 404 9390\nFax: +44 (0)207 404 8995\n"
    "Web: vardags.com (https://vardags.com/?utm_source=sig)"
)


def set_title(db_session, title):
    agent = agent_of(db_session)
    agent.job_title = title
    db_session.add(agent)
    db_session.commit()


def test_the_default_template_is_the_vardags_signature():
    body = email_templates.definition("agent_signature").body_default
    assert body == (
        "{agent_name}\n{job_title}\n\nTel: +44 (0)207 404 9390\nFax: +44 (0)207 404 8995\n"
        "Web: vardags.com (https://vardags.com/?utm_source=sig)"
    )


def test_an_email_user_message_ends_with_the_signature_then_a_blank_line(client, db_session, dev_mail):
    ticket = ticket_for_email(client, db_session)
    set_title(db_session, "IT Support Analyst")
    email(client, ticket, body="Please restart it")

    built = mail.build_message_mail(db_session, reply_row(db_session, ticket))

    assert built.body.endswith("Please restart it\n\n" + SIGNATURE.format(title="IT Support Analyst"))
    assert built.record == built.body  # the row keeps the email as sent
    from app.graph_client import end_with_blank_line

    assert end_with_blank_line(built.body).endswith("utm_source=sig)\n\n")


def test_a_blank_job_title_leaves_no_empty_line(client, db_session, dev_mail):
    ticket = ticket_for_email(client, db_session)
    set_title(db_session, None)
    email(client, ticket, body="Please restart it")

    built = mail.build_message_mail(db_session, reply_row(db_session, ticket))

    assert built.body.endswith("Please restart it\n\nAgent Ann\n\nTel: +44 (0)207 404 9390\nFax: +44 (0)207 404 8995\nWeb: vardags.com (https://vardags.com/?utm_source=sig)")


def test_an_edited_template_is_used_and_an_emptied_one_means_no_signature(client, db_session, dev_mail):
    ticket = ticket_for_email(client, db_session)
    set_title(db_session, "IT Support Analyst")
    email(client, ticket, body="Please restart it")
    edit(db_session, "agent_signature", "Regards,\n{agent_name} ({job_title})")
    built = mail.build_message_mail(db_session, reply_row(db_session, ticket))
    assert built.body.endswith("Please restart it\n\nRegards,\nAgent Ann (IT Support Analyst)")
    edit(db_session, "agent_signature", "")
    built = mail.build_message_mail(db_session, reply_row(db_session, ticket))
    assert built.body.endswith("Please restart it")


def test_the_preview_shows_the_signature_as_it_will_be_sent_and_still_posts_the_plain_body(client, db_session, dev_mail):
    ticket = ticket_for_email(client, db_session)
    set_title(db_session, "IT Support Analyst")
    shown = preview_email(db_session, fresh(db_session, ticket), "Please restart it", author=agent_of(db_session))
    email(client, ticket, body="Please restart it")
    built = mail.build_message_mail(db_session, reply_row(db_session, ticket))
    assert shown.header + shown.body_as_sent == built.body

    page = preview(client, ticket, body="Please restart it")
    assert "Tel: +44 (0)207 404 9390" in page.text and "IT Support Analyst" in page.text
    hidden = page.text.split('<textarea name="body" hidden>')[1].split("</textarea>")[0]
    assert hidden.strip() == "Please restart it"


def test_the_resolution_and_closing_emails_carry_it_and_so_do_their_previews(client, db_session, dev_mail):
    ticket = fresh(db_session, ticket_for_email(client, db_session))
    set_title(db_session, "IT Support Analyst")
    shown = preview_email(db_session, ticket, "Replaced the roller", author=agent_of(db_session))
    assert "Tel: +44 (0)207 404 9390" in shown.body_as_sent
    resolve_ticket(db_session, ticket, agent_of(db_session), "Replaced the roller")
    db_session.commit()
    built = mail.build_message_mail(db_session, reply_row(db_session, ticket))
    assert "Replaced the roller" in built.body and built.body.endswith(SIGNATURE.format(title="IT Support Analyst"))


def test_the_closing_email_carries_it(client, db_session, dev_mail):
    ticket = fresh(db_session, ticket_for_email(client, db_session))
    set_title(db_session, "IT Support Analyst")
    close_ticket(db_session, ticket, agent_of(db_session), "All done")
    db_session.commit()
    built = mail.build_message_mail(db_session, reply_row(db_session, ticket))
    assert "All done" in built.body and built.body.endswith(SIGNATURE.format(title="IT Support Analyst"))


def test_the_ticket_thread_and_the_portal_keep_the_message_without_the_signature(client, db_session, dev_mail):
    ticket = ticket_for_email(client, db_session)
    set_title(db_session, "IT Support Analyst")
    email(client, ticket, body="Please restart it")
    stored = db_session.exec(select(Message).where(Message.ticket_id == ticket.id, Message.body == "Please restart it")).one()
    assert "Tel:" not in stored.body and "Agent Ann" not in stored.body
    visible = [m.body for m in requester_visible_messages(db_session, fresh(db_session, ticket))]
    assert "Please restart it" in visible and not any("Tel:" in text for text in visible)


def test_an_automatic_notice_carries_no_signature(client, db_session, dev_mail):
    from app.messages import record_notice

    ticket = fresh(db_session, ticket_for_email(client, db_session))
    set_title(db_session, "IT Support Analyst")
    record_notice(db_session, ticket, "Your request has been approved.")
    db_session.commit()
    [row] = rows(db_session, outbox.NOTICE)
    built = mail.build_message_mail(db_session, row)
    assert built.body.endswith("Your request has been approved.") and "Tel:" not in built.body


def test_a_threaded_reply_has_the_signature_in_html_with_the_web_link_clickable(monkeypatch, db_session):
    monkeypatch.setattr(settings, "graph_shared_mailbox", "it-support@example.org")
    client = GraphClient()
    monkeypatch.setattr(client, "_get_access_token", lambda: "token")
    seen = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.update(json=json)
        return httpx.Response(202, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    from app.messages import agent_signature, with_signature

    text = with_signature("Please restart it", agent_signature(db_session, "Agent Ann", "IT Support Analyst"))
    client.reply_to_message("msg-1", "walkin@example.com", "[INC-1] Printer", text)

    comment = seen["json"]["comment"]
    assert '<a href="https://vardags.com/?utm_source=sig">https://vardags.com/?utm_source=sig</a>' in comment
    assert "Agent Ann<br>IT Support Analyst<br><br>Tel: +44 (0)207 404 9390" in comment
    assert comment.endswith("<div><br></div>")


def test_an_agents_email_to_the_msp_carries_the_signature_but_the_automatic_handoff_does_not(client, db_session, mail_on):
    from tests.test_msp import agent_in

    set_msp(db_session)
    team = create_team(db_session, "Support")
    agent_id = agent_in(client, db_session, member_of=[team])
    agent = db_session.get(User, agent_id)
    agent.job_title = "IT Support Analyst"
    db_session.add(agent)
    db_session.commit()
    ticket = triaged(db_session, team, assigned_agent_id=agent_id, priority="p2")
    message(db_session, ticket, "The printer is jammed", direction_inbound(), sender="requester@example.com")

    assert send(client, ticket).status_code == 200

    [row] = msp_mail(db_session)
    assert row.body.endswith(f"\n\n{agent.display_name}\nIT Support Analyst\n\nTel: +44 (0)207 404 9390\nFax: +44 (0)207 404 8995\nWeb: vardags.com (https://vardags.com/?utm_source=sig)")


def direction_inbound():
    from app.models import MessageDirection

    return MessageDirection.INBOUND


def test_the_automatic_msp_handoff_has_no_signature(db_session, mail_on):
    from app.msp import compose
    from tests.test_msp import included_team

    set_msp(db_session)
    team = included_team(db_session)
    ticket = triaged(db_session, team, priority="p2")
    preview_for_job = compose(db_session, ticket, scope="thread", reason="automatic", actor=None)
    assert "Tel:" not in preview_for_job.body


def test_the_msp_no_longer_needed_email_an_agent_sends_carries_the_signature(client, db_session, monkeypatch):
    from tests.test_visibility import agent_in

    monkeypatch.setattr(settings, "mail_sending", "dev")
    actions.set_msp(db_session)
    team = create_team(db_session, "Support")
    agent_id = agent_in(client, db_session, member_of=[team])
    agent = db_session.get(User, agent_id)
    agent.job_title = "IT Support Analyst"
    db_session.add(agent)
    db_session.commit()
    ticket = actions.with_msp(client, db_session, team, msp_ticket_number="7000237")

    shown = client.post(f"/tickets/{ticket.number}/resolve/preview", data={"resolution_notes": "Fixed it"}).text
    assert "IT Support Analyst" in shown

    assert actions.resolve(client, ticket, tell_msp="1").status_code == 200
    (release,) = actions.mail_of(db_session, "msp_release")
    assert release.body.endswith(
        f"{agent.display_name}\nIT Support Analyst\n\nTel: +44 (0)207 404 9390\nFax: +44 (0)207 404 8995\n"
        "Web: vardags.com (https://vardags.com/?utm_source=sig)"
    )
