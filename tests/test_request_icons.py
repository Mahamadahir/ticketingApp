"""Request type icons (#436): the larger built-in set, the SVG upload and its sanitiser (a security boundary), using an
uploaded icon on a request type, and the visual picker."""

import re

import pytest
from sqlmodel import select

from app.icon_upload import MAX_BYTES, IconError, clean_svg
from app.models import AuditLog, RequestIcon, RequestType, UserRole
from app.request_icons import ICONS, icon_markup
from app.request_types import RequestTypeError, update_request_type
from tests.conftest import login_as, set_role
from tests.test_canned import admin
from tests.test_request_types import make

# The 13 icons chosen in #206, as they were: the keys and their drawings must not change (stored choices use the keys).
OLD_ICONS = {
    "chat": "M4 5h16v11H8l-4 4z",
    "alert": "M12 9v4M12 17h.01M10.3 3.9L2 18a2 2 0 001.7 3h16.6a2 2 0 001.7-3L13.7 3.9a2 2 0 00-3.4 0z",
    "mail": "M4 6h16v12H4zM4 7l8 6 8-6",
    "user-plus": "M16 21v-2a4 4 0 00-4-4H6a4 4 0 00-4 4v2M9 11a4 4 0 100-8 4 4 0 000 8zM19 8v6M22 11h-6",
    "monitor": "M3 5h18v11H3zM8 21h8M12 16v5",
    "laptop": "M4 5h16v11H4zM2 20h20",
    "phone": "M7 3h10v18H7zM11 18h2",
    "printer": "M6 9V3h12v6M6 18H4v-7h16v7h-2M6 14h12v7H6z",
    "key": "M21 2l-2 2m-7.6 7.6a5.5 5.5 0 11-7.8 7.8 5.5 5.5 0 017.8-7.8zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4",
    "shield": "M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z",
    "file": "M6 3h8l4 4v14H6zM14 3v4h4M9 13h6M9 17h6",
    "wifi": "M2 9a15 15 0 0120 0M5 12.5a10 10 0 0114 0M8.5 16a5 5 0 017 0M12 19.5h.01",
    "box": "M21 8l-9-5-9 5v8l9 5 9-5zM3 8l9 5 9-5M12 13v8",
}

CLEAN = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M4 4h16v16H4z"/><circle cx="12" cy="12" r="3"/></svg>'


def svg(inner: str, attrs: str = 'viewBox="0 0 24 24"') -> bytes:
    return f'<svg xmlns="http://www.w3.org/2000/svg" {attrs}>{inner}</svg>'.encode()


def upload(client, data=CLEAN, name="Badge", filename="badge.svg", **extra):
    return client.post("/admin/request-icons", data={"name": name, **extra}, files={"file": (filename, data, "image/svg+xml")}, follow_redirects=False)


# ---- the built-in set ------------------------------------------------------------------------------------------------


def test_the_old_icons_keep_their_keys_and_drawings():
    for key, path in OLD_ICONS.items():
        assert ICONS[key][1] == f'<path d="{path}"/>'


def test_there_are_about_fifty_new_builtin_icons_and_each_is_clean_drawable_markup():
    assert len(ICONS) - len(OLD_ICONS) >= 40
    for key, (label, markup) in ICONS.items():
        assert label and markup.startswith("<")
        assert clean_svg(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">{markup}</svg>'.encode()).shapes > 0, key
    for key in ("headset", "keyboard", "mouse", "camera", "tablet", "scanner", "lock", "user", "users", "user-minus", "badge", "app-window",
                "download", "package", "cloud", "database", "message-square", "calendar", "video", "phone-call", "building", "desk",
                "plane", "folder", "clipboard", "signature", "globe", "vpn", "wrench", "settings", "question", "star", "dock"):
        assert key in ICONS, key


def test_every_builtin_icon_renders_on_the_new_request_page_and_in_the_picker(client, db_session):
    admin(client, db_session)
    editor = client.get("/admin/request-types?new=1").text
    for key, (label, markup) in ICONS.items():
        value = "" if key == "chat" else key
        assert f'name="icon" value="{value}"' in editor
        assert markup in editor
    assert editor.count('name="icon"') == len(ICONS)


# ---- the sanitiser -----------------------------------------------------------------------------------------------------


def test_a_clean_svg_keeps_its_shapes():
    cleaned = clean_svg(CLEAN)
    assert cleaned.elements == '<path d="M4 4h16v16H4z"/><circle cx="12" cy="12" r="3"/>' and cleaned.shapes == 2


def test_fills_strokes_and_styles_are_removed_from_shapes():
    cleaned = clean_svg(svg('<path d="M1 1h5" fill="red" stroke="blue" style="fill:red" class="x" id="y" onclick="x()" stroke-width="9"/>'))
    assert cleaned.elements == '<path d="M1 1h5"/>'


@pytest.mark.parametrize("hostile", [
    '<script>alert(1)</script><path d="M1 1h5"/>',
    '<path d="M1 1h5" onload="alert(1)" onclick="alert(1)" onmouseover="alert(1)"/>',
    '<path d="M1 1h5" href="javascript:alert(1)" xlink:href="javascript:alert(1)"/>',
    '<a href="javascript:alert(1)"><path d="M9 9h5"/></a><path d="M1 1h5"/>',
    '<foreignObject width="10" height="10"><div xmlns="http://www.w3.org/1999/xhtml">hi</div></foreignObject><path d="M1 1h5"/>',
    '<image href="https://evil.example/x.png" width="10" height="10"/><path d="M1 1h5"/>',
    '<use href="#a"/><use xlink:href="https://evil.example/a.svg#a"/><path d="M1 1h5"/>',
    '<style>path{fill:red}</style><defs><linearGradient id="a"/></defs><path d="M1 1h5"/>',
    '<set attributeName="onload" to="alert(1)"/><animate attributeName="href" values="javascript:alert(1)"/><path d="M1 1h5"/>',
    '<g onload="alert(1)"><path d="M1 1h5" transform="javascript:alert(1)"/></g>',
])
def test_hostile_content_is_dropped_and_what_is_stored_has_no_script_or_reference(hostile):
    data = svg(hostile, 'viewBox="0 0 24 24" xmlns:xlink="http://www.w3.org/1999/xlink" onload="alert(1)"')
    cleaned = clean_svg(data).elements
    for forbidden in ("script", "onload", "onclick", "onmouseover", "href", "javascript", "style", "image", "foreign", "use", "animate", "<a", "evil"):
        assert forbidden not in cleaned
    assert "<path" in cleaned


def test_path_data_and_transforms_must_look_like_path_data_and_transforms():
    cleaned = clean_svg(svg('<path d="M1 1 L 5 5&quot; onload=&quot;x"/><path d="M2 2h3" transform="rotate(45) url(#a)"/><circle cx="1" cy="1" r="2" transform="rotate(45 12 12)"/>')).elements
    assert 'onload' not in cleaned and "url(" not in cleaned
    assert '<circle cx="1" cy="1" r="2" transform="rotate(45 12 12)"/>' in cleaned
    assert '<path d="M2 2h3"/>' in cleaned  # the bad transform is dropped, the path stays


def test_a_crafted_transform_cannot_make_the_check_slow():
    import time
    started = time.monotonic()
    cleaned = clean_svg(svg('<path d="M1 1h5" transform="translate(' + "1" * 5000 + 'x)"/><path d="M2 2h3" transform="' + "translate(1 " * 300 + '"/>')).elements
    assert time.monotonic() - started < 2 and cleaned == '<path d="M1 1h5"/><path d="M2 2h3"/>'
    ok = clean_svg(svg('<path d="M1 1h5" transform="translate(1, 2) rotate(45 12 12) scale(.5)"/>')).elements
    assert 'transform="translate(1, 2) rotate(45 12 12) scale(.5)"' in ok


def test_a_huge_icon_id_is_a_validation_error_not_a_server_error(client, db_session):
    admin(client, db_session)
    kind = make(db_session, "Laptop")
    form = {"name": "Laptop", "description": "", "approval_group_id": kind.approval_group_id, "pass_percent": 51, "is_active": "on"}
    assert client.post(f"/admin/request-types/{kind.id}", data={**form, "icon": "custom:" + "9" * 30}).status_code == 400


def test_a_dtd_or_an_entity_is_refused():
    with pytest.raises(IconError) as caught:
        clean_svg(b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY a "boom">]><svg xmlns="http://www.w3.org/2000/svg"><path d="M1 1h5"/><title>&a;</title></svg>')
    assert caught.value.code == "not_svg"
    with pytest.raises(IconError):  # an external entity (file read, SSRF)
        clean_svg(b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY x SYSTEM "file:///etc/passwd">]><svg xmlns="http://www.w3.org/2000/svg"><path d="M1 1h5"/><text>&x;</text></svg>')
    with pytest.raises(IconError):  # a DTD alone, even with no entity
        clean_svg(b'<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd"><svg xmlns="http://www.w3.org/2000/svg"><path d="M1 1h5"/></svg>')
    with pytest.raises(IconError):  # billion laughs
        clean_svg(b'<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]><svg xmlns="http://www.w3.org/2000/svg"><path d="M1 1h5"/><t>&lol2;</t></svg>')


@pytest.mark.parametrize("data, code", [
    (b"", "empty"),
    (b"   \n", "empty"),
    (b"not xml at all", "not_svg"),
    (b"<html><body>hi</body></html>", "not_svg"),
    (b"\x89PNG\r\n\x1a\n\x00\x00", "not_svg"),
    (b"<svg xmlns='http://www.w3.org/2000/svg'>", "not_svg"),
    (b'<svg xmlns="http://www.w3.org/2000/svg"></svg>', "no_shapes"),
    (svg('<script>alert(1)</script><image href="a.png"/>'), "no_shapes"),
    (svg('<path/><circle cx="1"/><rect width="5"/><path d="M1 1h&quot;onload"/>'), "no_shapes"),
    (b'<svg xmlns="http://www.example.com/other"><path d="M1 1h5"/></svg>', "not_svg"),
    (b"<x:svg xmlns:x='http://www.w3.org/2000/svg'><y:path xmlns:y='http://www.example.com/o' d='M1 1h5'/></x:svg>", "no_shapes"),
])
def test_a_file_that_is_not_an_svg_or_has_nothing_drawable_is_refused(data, code):
    with pytest.raises(IconError) as caught:
        clean_svg(data)
    assert caught.value.code == code


def test_an_oversize_file_is_refused():
    with pytest.raises(IconError) as caught:
        clean_svg(svg("<path d='M1 1h5'/>" + " " * MAX_BYTES))
    assert caught.value.code == "too_big"


def test_too_many_shapes_are_refused():
    with pytest.raises(IconError) as caught:
        clean_svg(svg('<path d="M1 1h5"/>' * 300))
    assert caught.value.code == "too_many"


def test_deeply_nested_groups_are_cut_off():
    nested = "<g>" * 20 + '<path d="M1 1h5"/>' + "</g>" * 20
    with pytest.raises(IconError):
        clean_svg(svg(nested))  # beyond the depth limit nothing is left to draw


def test_another_viewbox_is_rescaled_onto_24_by_24_with_the_stroke_width_kept():
    cleaned = clean_svg(svg('<path d="M0 0h512v512H0z"/>', 'viewBox="0 0 512 512"')).elements
    assert cleaned.startswith('<g transform="translate(0 0) scale(0.0469)" stroke-width="38.4">') and cleaned.endswith("</g>")
    wide = clean_svg(svg('<path d="M0 0h48v24H0z"/>', 'viewBox="0 0 48 24"')).elements  # centred, aspect kept
    assert 'translate(0 6) scale(0.5)' in wide
    assert clean_svg(svg('<path d="M0 0h5"/>', 'width="48" height="48"')).elements.startswith('<g transform="translate(0 0) scale(0.5)"')
    assert clean_svg(svg('<path d="M0 0h5"/>', 'viewBox="0 0 0 0"')).elements == '<path d="M0 0h5"/>'  # a nonsense box is ignored


# ---- uploading, using and deleting -----------------------------------------------------------------------------------


def test_an_admin_uploads_an_icon_and_the_editor_marks_it_selected(client, db_session):
    admin(client, db_session)
    kind = make(db_session, "Laptop")
    response = upload(client, back_type=str(kind.id))
    icon = db_session.exec(select(RequestIcon)).one()
    assert response.status_code == 303 and response.headers["location"] == f"/admin/request-types?type={kind.id}&icon=custom:{icon.id}"
    assert icon.name == "Badge" and icon.elements == '<path d="M4 4h16v16H4z"/><circle cx="12" cy="12" r="3"/>' and icon.uploaded_by_id is not None
    editor = client.get(response.headers["location"]).text
    assert "Your icons" in editor
    assert re.search(rf'<input type="radio" name="icon" value="custom:{icon.id}" checked />', editor)
    assert len(re.findall(r'name="icon" value="[^"]*" checked', editor)) == 1
    assert icon.elements in editor and 'stroke="var(--accent)"' in editor
    audit = db_session.exec(select(AuditLog).where(AuditLog.entity_type == "request_icon")).one()
    assert (audit.action, audit.detail, audit.entity_id) == ("uploaded", "Badge", icon.id)


def test_an_upload_from_the_new_request_type_page_returns_there(client, db_session):
    admin(client, db_session)
    response = upload(client, back_type="")
    icon = db_session.exec(select(RequestIcon)).one()
    assert response.headers["location"] == f"/admin/request-types?new=1&icon=custom:{icon.id}"


def test_the_name_defaults_to_the_files_name(client, db_session):
    admin(client, db_session)
    upload(client, name="", filename="C:\\icons\\new-starter_badge.svg")
    assert db_session.exec(select(RequestIcon)).one().name == "new starter badge"


def test_a_refused_upload_stores_nothing_and_shows_a_fixed_message(client, db_session):
    admin(client, db_session)
    for data, code in ((b"<html></html>", "not_svg"), (svg("<script>alert(1)</script>"), "no_shapes"), (b"x" * (MAX_BYTES + 1), "too_big")):
        response = upload(client, data=data)
        assert response.status_code == 303 and response.headers["location"].endswith(f"&icon_error={code}")
    assert db_session.exec(select(RequestIcon)).all() == []
    assert upload(client, name="n" * 41).headers["location"].endswith("icon_error=name_long")
    page = client.get("/admin/request-types?new=1&icon_error=not_svg").text
    assert "The file is not a plain SVG image" in page
    assert "boom" not in client.get("/admin/request-types?new=1&icon_error=boom").text  # only known keys show anything


def test_a_request_type_can_use_an_uploaded_icon_and_every_place_draws_it(client, db_session):
    admin(client, db_session)
    kind = make(db_session, "Laptop", "A new laptop")
    upload(client)
    icon = db_session.exec(select(RequestIcon)).one()
    form = {"name": "Laptop", "description": "A new laptop", "approval_group_id": kind.approval_group_id, "pass_percent": 51, "is_active": "on", "is_featured": "on"}
    assert client.post(f"/admin/request-types/{kind.id}", data={**form, "icon": f"custom:{icon.id}"}).status_code == 200
    db_session.expire_all()
    assert db_session.get(RequestType, kind.id).icon == f"custom:{icon.id}"
    drawn = re.compile(rf'<svg[^>]*fill="none" stroke="var\(--accent\)"[^>]*>{re.escape(icon.elements)}</svg>')
    assert drawn.search(client.get("/portal").text)  # the tile
    assert drawn.search(client.get("/portal/new").text)  # the card
    assert drawn.search(client.get("/admin/request-types").text)  # the list
    assert client.post(f"/admin/request-types/{kind.id}", data={**form, "icon": "custom:99999"}).status_code == 400
    assert client.post(f"/admin/request-types/{kind.id}", data={**form, "icon": "custom:abc"}).status_code == 400


def test_icon_markup_falls_back_to_the_generic_icon():
    assert icon_markup("custom:5") == icon_markup(None) == icon_markup("nonsense") == ICONS["chat"][1]
    assert icon_markup("custom:5", {5: "<path d='M1 1'/>"}) == "<path d='M1 1'/>"


def test_choosing_an_icon_that_does_not_exist_is_refused(db_session):
    kind = make(db_session, "Laptop")
    with pytest.raises(RequestTypeError, match="icon"):
        update_request_type(db_session, kind, "Laptop", "", kind.approval_group_id, 51, True, icon="custom:1", set_icon=True)


def test_a_deleted_icon_in_use_is_refused_and_an_unused_one_is_deleted_and_audited(client, db_session):
    admin(client, db_session)
    kind = make(db_session, "Laptop")
    upload(client)
    icon_id = db_session.exec(select(RequestIcon)).one().id
    update_request_type(db_session, kind, "Laptop", "", kind.approval_group_id, 51, True, icon=f"custom:{icon_id}", set_icon=True)
    db_session.commit()
    refused = client.post(f"/admin/request-icons/{icon_id}/delete", data={"back_type": str(kind.id)}, follow_redirects=False)
    assert refused.headers["location"] == f"/admin/request-types?type={kind.id}&icon_error=in_use"
    assert db_session.get(RequestIcon, icon_id) is not None
    update_request_type(db_session, kind, "Laptop", "", kind.approval_group_id, 51, True, icon="", set_icon=True)
    db_session.commit()
    done = client.post(f"/admin/request-icons/{icon_id}/delete", data={"back_type": ""}, follow_redirects=False)
    assert done.headers["location"] == "/admin/request-types?new=1"
    db_session.expire_all()
    assert db_session.get(RequestIcon, icon_id) is None
    actions = [(a.action, a.detail) for a in db_session.exec(select(AuditLog).where(AuditLog.entity_type == "request_icon").order_by(AuditLog.id)).all()]
    assert actions == [("uploaded", "Badge"), ("deleted", "Badge")]
    assert client.post("/admin/request-icons/424242/delete", follow_redirects=False).status_code == 404


def test_only_those_who_may_edit_request_types_can_upload_or_delete(client, db_session):
    admin(client, db_session)
    upload(client)
    icon = db_session.exec(select(RequestIcon)).one()
    client.post("/auth/logout")
    for role, email in ((UserRole.AGENT, "agent@example.com"), (UserRole.END_USER, "user@example.com")):
        set_role(db_session, login_as(client, email), role)
        assert upload(client, name="Mine").status_code == 403
        assert client.post(f"/admin/request-icons/{icon.id}/delete", follow_redirects=False).status_code == 403
        client.post("/auth/logout")
    assert upload(client, name="Anon").status_code in (303, 307, 401, 403)  # signed out
    assert [i.name for i in db_session.exec(select(RequestIcon)).all()] == ["Badge"]


# ---- the picker -----------------------------------------------------------------------------------------------------


def test_the_picker_is_a_grid_of_radio_tiles_marking_the_chosen_one_and_works_without_scripts(client, db_session):
    admin(client, db_session)
    kind = make(db_session, "Laptop")
    update_request_type(db_session, kind, "Laptop", "", kind.approval_group_id, 51, True, icon="printer", set_icon=True)
    db_session.commit()
    editor = client.get(f"/admin/request-types?type={kind.id}").text
    assert "<select name=\"icon\"" not in editor
    assert '<input type="radio" name="icon" value="printer" checked />' in editor
    assert len(re.findall(r'name="icon" value="[^"]*" checked', editor)) == 1
    assert '<label class="icon-tile" title="Printing"' in editor and '<span class="sr-only">Printing</span>' in editor
    assert 'data-icon-search hidden' in editor  # shown by the script only
    for key, (label, _markup) in ICONS.items():  # without scripts every icon is listed
        assert f'title="{label}"' in editor
    assert 'form="icon-upload"' in editor and '<form id="icon-upload" method="post" action="/admin/request-icons" enctype="multipart/form-data" hidden>' in editor
    assert "colours and fills are removed" in editor
    assert 'src="/static/icon-picker.js' in editor
    general = client.get("/admin/request-types?new=1").text
    assert '<input type="radio" name="icon" value="" checked />' in general  # General is the default


def test_the_request_types_list_shows_the_icon_not_its_name(client, db_session):
    admin(client, db_session)
    kind = make(db_session, "Laptop")
    update_request_type(db_session, kind, "Laptop", "", kind.approval_group_id, 51, True, icon="printer", set_icon=True)
    db_session.commit()
    html = client.get("/admin/request-types").text
    row = re.search(r"<tr>\s*<td><a class=\"person-cell\".*?</tr>", html, re.S).group(0)
    assert ICONS["printer"][1] in row and 'class="kind-icon"' in row and '<span class="sr-only">Printing</span>' in row
    assert "<td class=\"users-teams\">Printing</td>" not in row


def test_an_uploaded_icons_name_cannot_inject_markup(client, db_session):
    admin(client, db_session)
    upload(client, name='"><script>alert(1)</script>')
    page = client.get("/admin/request-types?new=1").text
    assert "<script>alert(1)" not in page and "&lt;script&gt;" in page
