"""MCP tools, so an AI agent can search and manage the inventory.

Served by the app at ``/mcp`` (streamable HTTP, mounted in ``app.main``); every request must
carry the household login name and password as HTTP Basic auth (``app.auth.middleware``).
Every tool calls the same repository functions as the web app (validation included).
"""

import functools
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from app.capture import service as captures
from app.config import Settings
from app.db.connection import connect
from app.db.timestamps import utcnow
from app.inventory import categories, items, locations, review, search

MAX_TEXT_CHARS = 2000  # same limit as the web text capture

mcp = FastMCP(
    "wherebox",
    instructions=(
        "Household inventory: items live in a tree of locations. A location is named by its "
        "short code (printed on its QR label, e.g. 'K7QM'); the Inbox holds unsorted items. "
        "Search before adding to avoid duplicates. Deleted and used-up items can be restored."
    ),
)
_settings: Settings | None = None
READ = ToolAnnotations(readOnlyHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False)


def tool(annotations: ToolAnnotations) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register ``fn`` as a tool that runs on a worker thread (FastMCP calls a sync tool on the
    event loop, where a database lock wait would stall the whole app). Returns ``fn``."""

    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        async def threaded(**kwargs: Any) -> Any:
            return await anyio.to_thread.run_sync(functools.partial(fn, **kwargs))

        mcp.tool(annotations=annotations)(threaded)
        return fn

    return register


def use_settings(value: Settings) -> None:
    """The app's settings (one app per process; set by create_app)."""
    global _settings
    _settings = value


def settings() -> Settings:
    assert _settings is not None, "create_app() sets the settings"
    return _settings


def today() -> date:
    """Today in the household's timezone (as the web search uses)."""
    return datetime.now(ZoneInfo(settings().tz)).date()


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    with closing(connect(settings().db_path)) as conn:
        yield conn


def rows(result: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in result]


def location_id(conn: sqlite3.Connection, code: str) -> int:
    state, row = locations.lookup_code(conn, code)
    if state != "live" or row is None:
        raise ValueError(f"No location with code {code!r} ({state}).")
    return row["id"]


def item(conn: sqlite3.Connection, item_id: int) -> dict[str, Any]:
    row = items.get(conn, item_id, include_deleted=True)
    if row is None:
        raise ValueError(f"No item {item_id}.")
    return dict(row)


def item_data(form: dict[str, Any]) -> items.ItemData:
    """Validate like the web form (parse_form), or raise with every field error."""
    data, errors = items.parse_form({k: "" if v is None else str(v) for k, v in form.items()})
    if data is None:
        raise ValueError("; ".join(f"{field}: {message}" for field, message in errors.items()))
    return data


# ---------------------------------------------------------------- read


@tool(READ)
def search_items(
    query: str = "",
    location_code: str | None = None,
    include_sublocations: bool = True,
    category: str | None = None,
    kind: Literal["consumable", "belonging"] | None = None,
    needs_review: bool = False,
    expiring_within_days: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Find live items by words in their name/category/notes/location (prefix match, all
    words required; blank lists everything) and optional filters. Prices are in cents."""
    with db() as conn:
        category_id = categories.find(conn, category) if category else None
        if category and category_id is None:
            return []
        filters = search.Filters(
            loc=location_id(conn, location_code) if location_code else None,
            sub=include_sublocations,
            category=category_id,
            kind=kind,
            review=needs_review,
            expiring_days=expiring_within_days,
        )
        limit = max(1, min(limit, 500))
        return rows(search.search(conn, query, filters, limit=limit, today=today()))


@tool(READ)
def get_item(item_id: int) -> dict[str, Any]:
    """One item with its location path; ``deleted_at``/``deleted_reason`` are set once it
    was used up or deleted."""
    with db() as conn:
        return item(conn, item_id)


@tool(READ)
def list_locations() -> list[dict[str, Any]]:
    """Every location with its code and full path ("Garage › Shelf 2")."""
    with db() as conn:
        return rows(locations.all_with_paths(conn))


@tool(READ)
def get_location(code: str) -> dict[str, Any]:
    """A location: its path, child locations (with item counts) and the items directly in it
    (at most 1000; use search_items with location_code for more)."""
    with db() as conn:
        loc_id = location_id(conn, code)
        return {
            **dict(locations.get(conn, loc_id)),
            "path": locations.path(conn, loc_id),
            "children": rows(locations.children(conn, loc_id)),
            "items": rows(search.search(conn, "", search.Filters(loc=loc_id), limit=1000)),
        }


@tool(READ)
def list_categories() -> list[dict[str, Any]]:
    with db() as conn:
        return rows(categories.list_all(conn))


@tool(READ)
def get_review_queue() -> dict[str, list[dict[str, Any]]]:
    """What needs a decision: failed captures, items flagged for review, and open
    'missing' and 'quantity' proposals (resolve them with resolve_review)."""
    with db() as conn:
        return {
            "failed_captures": rows(review.failed_captures(conn)),
            "flagged_items": rows(review.flagged_items(conn)),
            "missing_proposals": rows(review.open_proposals(conn, "missing")),
            "quantity_proposals": rows(review.open_proposals(conn, "quantity")),
        }


# ---------------------------------------------------------------- items


@tool(WRITE)
def add_item(
    name: str,
    location_code: str | None = None,
    quantity: int = 1,
    kind: Literal["consumable", "belonging"] = "belonging",
    category: str | None = None,
    expiry_date: str | None = None,
    purchase_date: str | None = None,
    price: str | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    """Add an item (to the Inbox when no location is given). Dates are YYYY-MM-DD, price
    like "3.49"."""
    with db() as conn:
        loc_id = location_id(conn, location_code) if location_code else locations.inbox(conn)["id"]
        form = {
            "name": name,
            "location_id": loc_id,
            "quantity": quantity,
            "kind": kind,
            "category": category,
            "expiry_date": expiry_date,
            "purchase_date": purchase_date,
            "price": price,
            "notes": notes,
        }
        return item(conn, items.create(conn, item_data(form)))


@tool(WRITE)
def update_item(
    item_id: int,
    name: str | None = None,
    quantity: int | None = None,
    kind: Literal["consumable", "belonging"] | None = None,
    category: str | None = None,
    expiry_date: str | None = None,
    purchase_date: str | None = None,
    price: str | None = None,
    notes: str | None = None,
    clear_needs_review: bool = False,
) -> dict[str, Any]:
    """Change some fields of a live item; omitted fields keep their value, an empty string
    clears a text field. Use move_item to change its location."""
    given = {
        "name": name,
        "quantity": quantity,
        "kind": kind,
        "category": category,
        "expiry_date": expiry_date,
        "purchase_date": purchase_date,
        "price": price,
        "notes": notes,
    }
    with db() as conn:
        old = items.get(conn, item_id)
        if old is None:
            raise ValueError(f"No live item {item_id}.")
        form = {
            "name": old["name"],
            "quantity": old["quantity"],
            "kind": old["kind"],
            "category": old["category_name"],
            "location_id": old["location_id"],
            "expiry_date": old["expiry_date"],
            "purchase_date": old["purchase_date"],
            "price": items.format_price(old["price_cents"]),
            "notes": old["notes"],
            **{key: value for key, value in given.items() if value is not None},
        }
        items.update(conn, item_id, item_data(form), clear_needs_review)
        return item(conn, item_id)


@tool(WRITE)
def adjust_quantity(item_id: int, delta: int) -> dict[str, Any]:
    """Add (or subtract, with a negative delta) to an item's quantity; it stops at 0."""
    with db() as conn:
        if items.adjust_quantity(conn, item_id, delta) is None:
            raise ValueError(f"No live item {item_id}.")
        return item(conn, item_id)


@tool(WRITE)
def move_item(item_id: int, location_code: str) -> dict[str, Any]:
    with db() as conn:
        if items.get(conn, item_id) is None:
            raise ValueError(f"No live item {item_id}.")
        items.move_item(conn, item_id, location_id(conn, location_code))
        return item(conn, item_id)


@tool(WRITE)
def remove_item(item_id: int, reason: Literal["used_up", "deleted"]) -> dict[str, Any]:
    """Take an item out of the inventory: 'used_up' (consumed/gone) or 'deleted' (it was
    never there, e.g. a wrong AI detection). Undo with restore_item."""
    with db() as conn:
        done = (items.use_up if reason == "used_up" else items.delete_item)(conn, item_id)
        if not done:
            raise ValueError(f"No live item {item_id}.")
        return item(conn, item_id)


@tool(WRITE)
def restore_item(item_id: int) -> dict[str, Any]:
    """Bring back a used-up or deleted item."""
    with db() as conn:
        if not items.undo_use_up(conn, item_id):
            raise ValueError(f"Item {item_id} is not used up or deleted.")
        return item(conn, item_id)


# ---------------------------------------------------------------- locations


@tool(WRITE)
def create_location(name: str, parent_code: str | None = None) -> dict[str, Any]:
    """Create a location, at the top level or inside ``parent_code``."""
    with db() as conn:
        parent = location_id(conn, parent_code) if parent_code else None
        new_id, code = locations.create(conn, name, parent)
        return {"id": new_id, "short_code": code, "path": locations.path(conn, new_id)}


@tool(WRITE)
def rename_location(code: str, name: str) -> dict[str, Any]:
    with db() as conn:
        loc_id = location_id(conn, code)
        locations.rename(conn, loc_id, name)
        return {"short_code": code, "path": locations.path(conn, loc_id)}


@tool(WRITE)
def move_location(code: str, new_parent_code: str | None = None) -> dict[str, Any]:
    """Put a location (with everything in it) inside another one, or at the top level."""
    with db() as conn:
        loc_id = location_id(conn, code)
        parent = location_id(conn, new_parent_code) if new_parent_code else None
        locations.move(conn, loc_id, parent)
        return {"short_code": code, "path": locations.path(conn, loc_id)}


@tool(ToolAnnotations(destructiveHint=True))
def delete_location(code: str) -> dict[str, int]:
    """Delete a location. Its sub-locations and items move up to its parent (items go to the
    Inbox for a top-level location); nothing else is lost. Cannot be undone."""
    with db() as conn:
        counts = locations.delete(conn, location_id(conn, code))
        return {"moved_locations": counts.child_locations, "moved_items": counts.direct_items}


# ---------------------------------------------------------------- AI capture and review


@tool(WRITE)
def capture_text(text: str, location_code: str | None = None) -> dict[str, Any]:
    """Queue a free-text description ("3 cans of beans and a drill in the garage") for the
    app's AI to turn into items, exactly like the app's text capture. It runs in the
    background; poll get_capture for the result. Fails when AI is off or over budget."""
    text = text.strip()
    if not text or len(text) > MAX_TEXT_CHARS:
        raise ValueError(f"Text must be 1-{MAX_TEXT_CHARS} characters.")
    now = utcnow()
    with db() as conn:
        loc_id = location_id(conn, location_code) if location_code else None
        blocked = captures.capture_blocked_reason(conn, settings(), now)
        if blocked:
            raise ValueError(blocked)
        capture_id = captures.create_capture(
            conn, capture_type="text", now=now, location_id=loc_id, input_text=text
        )
        return dict(captures.get(conn, capture_id))


@tool(READ)
def get_capture(capture_id: int) -> dict[str, Any]:
    """A capture's status (queued/processing/done/failed) and, once done, how many items
    landed where."""
    with db() as conn:
        row = captures.get(conn, capture_id)
        if row is None:
            raise ValueError(f"No capture {capture_id}.")
        return {**dict(row), "outcome": rows(captures.outcome(conn, capture_id))}


REVIEW_ACTIONS: dict[str, Callable[[sqlite3.Connection, int], bool]] = {
    "keep_item": review.keep_item,
    "confirm_missing": review.confirm_missing,
    "still_here": review.still_here,
    "accept_quantity": review.accept_quantity,
    "dismiss_quantity": review.dismiss_quantity,
    "retry_capture": lambda conn, capture_id: captures.retry(conn, capture_id, utcnow()),
}


@tool(WRITE)
def resolve_review(
    action: Literal[
        "keep_item",
        "confirm_missing",
        "still_here",
        "accept_quantity",
        "dismiss_quantity",
        "retry_capture",
    ],
    id: int,
) -> str:
    """Resolve one review-queue entry. ``id`` is the item id for keep_item, the capture id
    for retry_capture, otherwise the proposal id. To fix a flagged item instead, use
    update_item with clear_needs_review."""
    with db() as conn:
        if not REVIEW_ACTIONS[action](conn, id):
            raise ValueError(f"Nothing open to {action} for id {id}.")
        return "done"
