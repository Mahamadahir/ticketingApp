"""The route side of a list page's live filters and header sort (#390); the markup side is `_list_macros.html`.
A list page names its sortable columns once (`SORTS`: key -> (label, the direction a first click gives)), calls
`checked_sort` on what the request sent, and asks `wants_results_only` whether to answer with the results partial."""

from typing import Callable, Collection, Mapping, Optional
from urllib.parse import urlencode

from fastapi import HTTPException, Request

from app.templating import is_boosted, is_htmx

DIRECTIONS = ("asc", "desc")


def wants_results_only(request: Request, results_id: str) -> bool:
    """True for a live-filter, header-sort or paging request: htmx, not boosted, aimed at the results wrapper, and not
    a history restore (Back asks for the whole page and swaps it into <body>). Anything else gets the full page."""
    return (
        is_htmx(request)
        and not is_boosted(request)
        and request.headers.get("HX-Target") == results_id
        and "HX-History-Restore-Request" not in request.headers
    )


def wants_fragment(request: Request, fragment_ids: Collection[str]) -> Optional[str]:
    """The id of the page part (a box, the action card) an htmx request wants alone, or None for the full page. The same rule as
    `wants_results_only` (htmx, not boosted, not a history restore) with the target one of `fragment_ids`; a request aimed at
    anything else (the page's <main>, a form post's swap) gets the whole page, as it always did."""
    target = request.headers.get("HX-Target")
    return target if target in fragment_ids and wants_results_only(request, target) else None


def checked_sort(sort: str | None, direction: str | None, sorts: Mapping[str, tuple], default: str = "") -> tuple[str, str]:
    """Validate ?sort and ?dir against a page's whitelist and return both, the direction filled in with the column's
    default. A blank sort is the page's own order: both come back blank, or, when the page's own order is one of its
    columns (`default`, e.g. newest first by Time), that column at its default direction, so its header shows the arrow
    and the first click flips it. An unknown value is a 422."""
    sort, direction = (sort or "").strip(), (direction or "").strip()
    if (sort and sort not in sorts) or direction not in ("", *DIRECTIONS):
        raise HTTPException(status_code=422, detail="Unknown sort or direction")
    if not sort and default:
        return default, direction or sorts[default][1]
    return sort, ((direction or sorts[sort][1]) if sort else "")


def sort_link(path: str, params: Mapping[str, str]) -> Callable[[str, str], str]:
    """The `link` a `sort_header` takes: `link(key, direction)` is the page's address with the current filters kept
    (blank ones dropped), sort and dir replaced and the page number dropped."""
    kept = {k: v for k, v in params.items() if k not in ("sort", "dir", "sorted_by", "page") and v}
    return lambda key, direction: path + "?" + urlencode({**kept, "sort": key, "dir": direction})


def list_context(request: Request, path: str, results_id: str, sorts: Mapping[str, tuple], sort: str, direction: str) -> dict:
    """What every list template needs for the macros: the results wrapper id, the page's address (for paging links), the
    sort in force and the header link builder. The page adds its own rows and filters."""
    return {
        "results_id": results_id,
        "list_path": path,
        "sorts": sorts,
        "sort": sort,
        "direction": direction,
        "header_link": sort_link(path, request.query_params),
    }
