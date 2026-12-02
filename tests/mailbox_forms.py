"""Posting the agent's mailbox card in tests (#397). The card posts a block for each change: every field once for each row, in
the same order, and the first send only CHECKS (a page listing the requests it would make and the warnings); the requests are written
when the check page's Confirm is sent. Most tests are about the request, not the two steps, so `portal_post` and `card_post` take the
one-row dict the tests always built and do both steps: the check, then Confirm when the check shows no warning or the test passed the
old confirmation (`confirm_access`, `confirm_no_copy`, `confirmed`). A test of the check page itself passes `check_only=True`, or posts
rows by hand with `rows_data`."""

CARD_FIELDS = (
    "kind", "owner_object_id", "owner_name", "target_object_id", "target_name", "keep_copy", "start_mode", "start_date", "start_time",
    "end_date", "end_time",
)


def rows_data(rows: list[dict], fields=None, **single) -> dict:
    """The posted data for several rows (a dict of fields for each), every field present for every row so they line up by position. `access`
    is added for the portal's access form when a row has it. `single` are the fields that are not per row (request_type_id, note...)."""
    fields = fields or CARD_FIELDS
    data: dict = dict(single)
    names = list(fields) + (["access"] if any("access" in r for r in rows) else [])
    for name in names:
        data[name] = [str(r.get(name, "") if r.get(name) is not None else "") for r in rows]
    return data


def card_post(client, url: str, data: dict, check_only: bool = False, token=None):
    """The agent card, one row, both steps. The Confirm button posts the token the check page showed; `token` is that, when given (the
    default is read from the check page)."""
    import re

    confirmed = bool(data.get("confirmed"))
    body = {k: v for k, v in data.items() if v is not None and k not in ("confirmed", "confirm_token")}
    first = client.post(url, data=body)
    if check_only or first.status_code != 200 or 'id="mb-check"' not in first.text:
        return first
    if 'class="mb-warnings"' in first.text and not confirmed:
        return first
    found = re.search(r'name="confirm_token" value="([0-9a-f]+)"', first.text)
    return client.post(url, data={**body, "confirmed": "1", "confirm_token": token or data.get("confirm_token") or (found.group(1) if found else "")})
