"""#506: the shared attach control lets a person remove and rename the files they chose before sending. The browser side
(static/attach-control.js) needs a manual check; the server side is tested here: the names the control sends (`file_names`, one
per file, in order) are cleaned by the rules of an agent's rename (`attachments.chosen_name`), and everything else is as before."""

import io

import pytest
from sqlmodel import select
from starlette.datastructures import UploadFile

from app import reply_files
from app.attachments import chosen_name
from app.main import app
from app.models import Attachment, TicketStatus
from app.settings_store import INBOUND_MAX_ATTACHMENTS, set_setting
from app.storage import LocalStorage, get_storage
from tests.conftest import login_as
from tests.test_portal_request import make
from tests.test_reply_files import ticket_for_email

PDF = b"%PDF-1.7\n" + b"x" * 200


@pytest.fixture
def storage(tmp_path):
    store = LocalStorage(tmp_path)
    app.dependency_overrides[get_storage] = lambda: store
    yield store
    app.dependency_overrides.pop(get_storage, None)


def parts(*items):
    return [("files", (name, data, "application/octet-stream")) for name, data in items]


def fake(name, data=PDF):
    return UploadFile(io.BytesIO(data), filename=name, size=len(data))


# ---- the cleaning of a name ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "original, requested, expected",
    [
        ("scan0001.pdf", "Invoice March", "Invoice March.pdf"),
        ("scan0001.pdf", "Invoice March.pdf", "Invoice March.pdf"),  # what the control sends: stem and extension
        ("scan0001.pdf", "Invoice.exe", "Invoice.exe.pdf"),  # the extension cannot be changed
        ("scan0001.pdf", "Invoice.PDF", "Invoice.pdf"),
        ("scan0001.pdf", "../../etc/passwd", "passwd.pdf"),  # directories dropped, as the agent's rename does
        ("scan0001.pdf", "   ", "scan0001.pdf"),
        ("scan0001.pdf", "", "scan0001.pdf"),
        ("scan0001.pdf", None, "scan0001.pdf"),
        ("scan0001.pdf", "///", "scan0001.pdf"),
        ("scan0001.pdf", ".pdf", "scan0001.pdf"),
        ("scan0001.pdf", "\x00\x01", "scan0001.pdf"),
        ("notes", "my notes", "my notes"),  # no extension to keep
        ("a" * 300 + ".pdf", "b" * 300, None),  # long: only the length is checked below
    ],
)
def test_chosen_name_follows_the_rename_rules(original, requested, expected):
    result = chosen_name(original, requested)
    if expected is None:
        assert result.endswith(".pdf") and len(result) <= 255
    else:
        assert result == expected


# ---- read_uploads --------------------------------------------------------------------------------------------


def test_read_uploads_uses_the_names_in_order(db_session):
    files = reply_files.read_uploads(db_session, [fake("a.pdf"), fake("b.pdf")], ["Second.pdf", "First.pdf"])
    assert [item.filename for item in files] == ["Second.pdf", "First.pdf"]


def test_read_uploads_without_names_keeps_the_original_names(db_session):
    assert [i.filename for i in reply_files.read_uploads(db_session, [fake("a.pdf"), fake("b.pdf")])] == ["a.pdf", "b.pdf"]


def test_a_name_list_that_does_not_match_the_files_is_ignored(db_session):
    files = reply_files.read_uploads(db_session, [fake("a.pdf"), fake("b.pdf")], ["Only one.pdf"])
    assert [item.filename for item in files] == ["a.pdf", "b.pdf"]
    files = reply_files.read_uploads(db_session, [fake("a.pdf")], ["x.pdf", "y.pdf"])
    assert [item.filename for item in files] == ["a.pdf"]


def test_the_empty_file_input_part_does_not_shift_the_names(db_session):
    nameless = UploadFile(io.BytesIO(b""), filename="", size=0)  # what an empty input sends
    assert reply_files.read_uploads(db_session, [nameless], []) == []


def test_a_blank_name_falls_back_to_the_original_not_an_error(db_session):
    files = reply_files.read_uploads(db_session, [fake("scan.pdf")], [""])
    assert [item.filename for item in files] == ["scan.pdf"]


def test_the_limits_apply_to_what_was_submitted(db_session):
    set_setting(db_session, INBOUND_MAX_ATTACHMENTS, "2")
    db_session.commit()
    with pytest.raises(reply_files.FilesRefused):
        reply_files.read_uploads(db_session, [fake("a.pdf"), fake("b.pdf"), fake("c.pdf")], ["a.pdf", "b.pdf", "c.pdf"])
    assert len(reply_files.read_uploads(db_session, [fake("a.pdf"), fake("b.pdf")], ["x.pdf", "y.pdf"])) == 2


def test_a_renamed_file_is_still_checked_as_a_file(db_session):
    with pytest.raises(reply_files.FilesRefused):
        reply_files.read_uploads(db_session, [fake("run.exe", b"MZ\x90\x00")], ["harmless"])


# ---- the routes ----------------------------------------------------------------------------------------------


def test_a_portal_reply_stores_the_chosen_names(client, db_session, storage):
    ticket = make(db_session, TicketStatus.AWAITING_USER)
    login_as(client, "jo@example.com", "Jo Lee")
    response = client.post(
        f"/portal/{ticket.number}/comment",
        data={"body": "Here", "file_names": ["Screenshot of error.pdf", "x.exe"]},
        files=parts(("IMG_0001.pdf", PDF), ("log.pdf", PDF + b"1")),
    )
    assert response.status_code == 200
    names = [a.filename for a in db_session.exec(select(Attachment).order_by(Attachment.id)).all()]
    assert names == ["Screenshot of error.pdf", "x.exe.pdf"]


def test_a_portal_reply_without_names_posts_as_before(client, db_session, storage):
    ticket = make(db_session, TicketStatus.AWAITING_USER)
    login_as(client, "jo@example.com", "Jo Lee")
    assert client.post(f"/portal/{ticket.number}/comment", data={"body": "Here"}, files=parts(("IMG_0001.pdf", PDF))).status_code == 200
    assert [a.filename for a in db_session.exec(select(Attachment)).all()] == ["IMG_0001.pdf"]


def test_an_agent_note_stores_the_chosen_name(client, db_session, storage):
    ticket = ticket_for_email(client, db_session)
    response = client.post(
        f"/tickets/{ticket.number}/note", data={"body": "Checked", "file_names": ["Router log"]}, files=parts(("log.pdf", PDF)),
    )
    assert response.status_code == 200
    assert [a.filename for a in db_session.exec(select(Attachment)).all()] == ["Router log.pdf"]


def test_an_email_preview_holds_the_chosen_names(client, db_session, storage):
    from app.models import ReplyHeldFile

    ticket = ticket_for_email(client, db_session)
    response = client.post(
        f"/tickets/{ticket.number}/email/preview", data={"body": "See attached", "file_names": ["Fix steps"]}, files=parts(("a.pdf", PDF)),
    )
    assert response.status_code == 200 and "Fix steps.pdf" in response.text
    db_session.expire_all()
    assert [row.filename for row in db_session.exec(select(ReplyHeldFile)).all()] == ["Fix steps.pdf"]


# ---- the markup ----------------------------------------------------------------------------------------------


def test_every_page_with_the_control_renders_it_and_loads_the_script_once(client, db_session, storage):
    ticket = make(db_session, TicketStatus.AWAITING_USER)
    login_as(client, "jo@example.com", "Jo Lee")
    pages = [client.get("/portal/new").text, client.get(f"/portal/{ticket.number}").text]
    for page in pages:
        assert page.count("data-attach-input") == 1 and 'name="files"' in page and 'multiple' in page
        assert page.count("attach-control.js") == 1


def test_the_agent_composers_render_the_control(client, db_session, storage):
    ticket = ticket_for_email(client, db_session)
    email = client.get(f"/tickets/{ticket.number}?action=email").text
    note = client.get(f"/tickets/{ticket.number}?action=note").text
    assert email.count("data-attach-input") == 1 and note.count("data-attach-input") == 1
    assert 'id="email-files"' in email and 'id="note-files"' in note
    assert email.count("attach-control.js") == 1 and note.count("attach-control.js") == 1


def test_the_script_is_served_and_the_native_input_remains_without_it(client):
    script = client.get("/static/attach-control.js")
    assert script.status_code == 200 and "DataTransfer" in script.text and "file_names" in script.text
