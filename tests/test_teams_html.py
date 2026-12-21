"""#555: the text of a Teams message is read from its HTML copy, so an emoji arrives as its character, not as "[image]".
Plain text only is stored."""

import pytest

from app import teams_html
from tests.test_teams_bot import bot, connector, metadata, public  # noqa: F401  (fixtures)
from tests.test_teams_intake import ann, isolate, last_text, messages_of, say, tickets  # noqa: F401  (fixtures)


def html(content, kind="text/html"):
    return [{"contentType": kind, "content": content}]


def stored(db_session):
    [ticket] = tickets(db_session)
    return messages_of(db_session, ticket)[0].body


def test_an_emoji_tag_becomes_its_character(public, db_session, ann):
    say(public, "I'm away 28 to 31 December [image]", attachments=html(
        '<p>I\'m away 28 to 31 December <emoji id="xmastree" alt="\U0001f384" title="Xmas tree"></emoji></p>'))
    assert stored(db_session) == "I'm away 28 to 31 December \U0001f384"


def test_the_img_form_of_an_emoji_becomes_its_character(public, db_session, ann):
    say(public, "Thanks [image]", attachments=html(
        '<p>Thanks <img itemscope itemtype="http://schema.skype.com/Emoji" itemid="smile" alt="\U0001f600" src="https://x/e.png" '
        'title="Smile" style="width:16px"></p>'))
    assert stored(db_session) == "Thanks \U0001f600"


def test_an_img_whose_alt_is_an_emoji_is_one_and_another_img_leaves_nothing(public, db_session, ann):
    say(public, "a [image] b [image]", attachments=html('<p>a <img alt="\U0001f44d"> b <img alt="screenshot" src="x"></p>'))
    assert stored(db_session) == "a \U0001f44d b"


def test_a_custom_emoji_gives_its_alt(public, db_session, ann):
    say(public, "Nice [image]", attachments=html('<p>Nice <customemoji alt="party-parrot" id="x"></customemoji></p>'))
    assert stored(db_session) == "Nice party-parrot"


def test_several_emoji_and_an_emoji_only_message(public, db_session, ann):
    say(public, "test [image][image]", attachments=html('<p>test <emoji alt="\U0001f384"></emoji><emoji alt="\U0001f600"></emoji></p>'))
    assert stored(db_session) == "test \U0001f384\U0001f600"


def test_an_emoji_only_message_is_not_empty(public, db_session, ann, connector):
    say(public, "[image]", attachments=html('<p><emoji alt="\U0001f600"></emoji></p>'))
    assert stored(db_session) == "\U0001f600"


def test_blocks_and_breaks_are_line_breaks_and_entities_are_decoded(public, db_session, ann):
    say(public, "x", attachments=html("<div>Printer &amp; scanner</div><p>one<br>two</p><p></p><p></p><div>three &lt;ok&gt;</div>"))
    assert stored(db_session) == "Printer & scanner\none\ntwo\nthree <ok>"


def test_markup_is_never_stored(public, db_session, ann):
    say(public, "x", attachments=html('<p><b>bold</b> <a href="http://e.example">link</a><script>alert(1)</script></p><style>p{}</style>'))
    body = stored(db_session)
    assert body == "bold link"
    assert "<" not in body and "alert" not in body


def test_a_mention_keeps_its_text(public, db_session, ann):
    say(public, "IT Support help", attachments=html("<p><at>IT Support</at> help</p>"))
    assert stored(db_session) == "IT Support help"


@pytest.mark.parametrize("attachments", [
    None,
    [],
    html(""),
    html("<p> </p>"),
    html("<img src='x'>"),
    html("<p>x</p>", kind="application/json"),
    [{"contentType": "text/html"}],
    [{"contentType": "text/html", "content": {"not": "a string"}}],
    ["not a dict"],
])
def test_without_a_usable_html_copy_the_plain_text_is_used(public, db_session, ann, attachments):
    fields = {} if attachments is None else {"attachments": attachments}
    say(public, "My printer is jammed", **fields)
    assert stored(db_session) == "My printer is jammed"


def test_an_oversized_copy_is_ignored(public, db_session, ann):
    say(public, "plain words", attachments=html("<p>" + "z" * (teams_html.MAX_HTML_LENGTH + 1) + "</p>"))
    assert stored(db_session) == "plain words"


def test_help_sent_as_html_still_gives_the_help(public, db_session, ann, connector):
    say(public, "help", attachments=html("<p>help</p>"))
    assert tickets(db_session) == []
    assert last_text(connector).startswith("Message me what you need")


def test_a_reply_to_an_open_ticket_gets_the_same_treatment(public, db_session, ann):
    say(public, "My printer is jammed")
    say(public, "Still jammed [image]", attachments=html('<p>Still jammed <emoji alt="\U0001f620"></emoji></p>'))
    [ticket] = tickets(db_session)
    assert [m.body for m in messages_of(db_session, ticket)] == ["My printer is jammed", "Still jammed \U0001f620"]


def test_html_text_unit():
    assert teams_html.html_text("<p>a</p><p>b</p>") == "a\nb"
    assert teams_html.message_text({"attachments": html("<p>a</p>")}) == "a"
    assert teams_html.message_text({}) is None


def test_a_quoted_reply_is_left_out_and_a_keycap_emoji_is_kept(public, db_session, ann):
    say(public, "x", attachments=html(
        '<blockquote itemscope itemtype="http://schema.skype.com/Reply"><p>Bob: the old text</p></blockquote><p>Option 1\ufe0f\u20e3 <img alt="1\ufe0f\u20e3"> ok</p>'))
    assert stored(db_session) == "Option 1\ufe0f\u20e3 1\ufe0f\u20e3 ok"


def test_an_unclosed_script_falls_back_to_the_plain_text(public, db_session, ann):
    say(public, "plain words", attachments=html("<p>before</p><script>after"))
    assert stored(db_session) == "plain words"
