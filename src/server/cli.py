"""
MCP plugin for Google Keep integration.
Provides tools for interacting with Google Keep notes through MCP.
"""

import argparse
import os
import re
from datetime import datetime, timezone
from itertools import islice
from typing import Any, Literal

import gkeepapi
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import ConfigDict, StrictBool, StrictInt
from typing_extensions import Required, TypedDict

from .keep_api import (
    KEEP_MCP_LABEL,
    can_modify_note,
    fetch_blob_bytes,
    get_client,
    has_keep_mcp_label,
    is_auto_label_enabled,
    is_unsafe_mode,
    keep_operation,
    media_extension,
    serialize_label,
    serialize_note,
)

mcp = MCPServer("keep")

READ_ONLY = ToolAnnotations(readOnlyHint=True)
ADDITIVE = ToolAnnotations(destructiveHint=False)
DESTRUCTIVE = ToolAnnotations(destructiveHint=True)

Color = Literal[
    "DEFAULT", "RED", "ORANGE", "YELLOW", "GREEN", "TEAL",
    "BLUE", "CERULEAN", "PURPLE", "PINK", "BROWN", "GRAY",
]


class ChecklistItem(TypedDict, total=False):
    text: str
    checked: StrictBool
    indented: StrictBool


class ReplacementChecklistItem(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(extra="forbid")

    text: Required[str]
    checked: StrictBool


def _get_note_or_raise(note_id: str):
    keep = get_client()
    note = keep.get(note_id)
    if not note:
        raise ToolError(f"Note with ID {note_id} not found")
    return keep, note


def _ensure_modifiable(note):
    if not can_modify_note(note):
        raise ToolError(
            f"Note with ID {note.id} cannot be modified "
            "(missing keep-mcp label and UNSAFE_MODE is not enabled)"
        )


def _get_list_or_raise(note_id: str):
    keep, note = _get_note_or_raise(note_id)
    _ensure_modifiable(note)
    if not isinstance(note, gkeepapi.node.List):
        raise ToolError(f"Note with ID {note_id} is not a list")
    return keep, note


def _parse_utc(value: str | None, param: str) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ToolError(
            f"Invalid {param} '{value}': expected ISO 8601, "
            "e.g. 2026-07-29 or 2026-07-29T12:00:00Z"
        ) from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


def _build_time_filter(
    created_after: datetime | None,
    created_before: datetime | None,
    updated_after: datetime | None,
    updated_before: datetime | None,
):
    if not any((created_after, created_before, updated_after, updated_before)):
        return None

    def within(note) -> bool:
        timestamps = getattr(note, "timestamps", None)
        created = _as_utc(getattr(timestamps, "created", None))
        updated = _as_utc(getattr(timestamps, "updated", None))
        if created_after and (created is None or created < created_after):
            return False
        if created_before and (created is None or created >= created_before):
            return False
        if updated_after and (updated is None or updated < updated_after):
            return False
        return not (updated_before and (updated is None or updated >= updated_before))

    return within


@mcp.tool(annotations=READ_ONLY)
@keep_operation
def find(
    query: str = "",
    labels: list[str] | None = None,
    colors: list[Color] | None = None,
    pinned: bool | None = None,
    archived: bool | None = False,
    trashed: bool = False,
    case_sensitive: bool = False,
    created_after: str | None = None,
    created_before: str | None = None,
    updated_after: str | None = None,
    updated_before: str | None = None,
    limit: int | None = 50,
) -> list[dict[str, Any]]:
    """Find notes using text and optional filters.

    query matches title and text, case-insensitively unless case_sensitive
    is true. labels should be label IDs. The date bounds accept ISO 8601 dates or
    datetimes, interpreted as UTC when no timezone is given (e.g. 2026-07-29
    or 2026-07-29T12:00:00Z); after-bounds are inclusive, before-bounds
    exclusive. limit caps the number of returned notes (default 50, null
    returns all).
    """
    keep = get_client()

    search_query: str | re.Pattern = query
    if query and not case_sensitive:
        search_query = re.compile(re.escape(query), re.IGNORECASE)

    time_filter = _build_time_filter(
        _parse_utc(created_after, "created_after"),
        _parse_utc(created_before, "created_before"),
        _parse_utc(updated_after, "updated_after"),
        _parse_utc(updated_before, "updated_before"),
    )

    notes = keep.find(
        query=search_query,
        func=time_filter,
        labels=labels,
        colors=None if colors is None else [gkeepapi.node.ColorValue(color) for color in colors],
        pinned=pinned,
        archived=archived,
        trashed=trashed,
    )
    if limit is not None:
        notes = islice(notes, max(limit, 0))

    notes_data = [serialize_note(note) for note in notes]
    return notes_data


@mcp.tool(annotations=READ_ONLY)
@keep_operation
def get_note(note_id: str) -> dict[str, Any]:
    """Get a note by ID."""
    _, note = _get_note_or_raise(note_id)
    return serialize_note(note)


def _validate_label_names(labels: list[str] | None) -> list[str]:
    names = [name.strip() for name in labels or []]
    if any(not name for name in names):
        raise ToolError("Label names must not be empty")
    return names


def _apply_labels_and_color(keep, note, label_names: list[str], color: Color | None, auto_label: bool):
    for name in [KEEP_MCP_LABEL, *label_names] if auto_label else label_names:
        note.labels.add(keep.findLabel(name) or keep.createLabel(name))
    if color is not None:
        note.color = gkeepapi.node.ColorValue(color)


@mcp.tool(annotations=ADDITIVE)
@keep_operation
def create_note(
    title: str | None = None,
    text: str | None = None,
    labels: list[str] | None = None,
    color: Color | None = None,
) -> dict[str, Any]:
    """Create a new note with title and text.

    labels are label names. Missing labels are created.
    """
    keep = get_client()
    auto_label = is_auto_label_enabled()
    label_names = _validate_label_names(labels)
    note = keep.createNote(title=title, text=text)
    _apply_labels_and_color(keep, note, label_names, color, auto_label)
    keep.sync()

    return serialize_note(note)


@mcp.tool(annotations=ADDITIVE)
@keep_operation
def create_list(
    title: str | None = None,
    items: list[ChecklistItem] | None = None,
    labels: list[str] | None = None,
    color: Color | None = None,
) -> dict[str, Any]:
    """Create a new checklist note. An item's checked defaults to false.

    An indented item is nested under the closest earlier item that isn't indented.
    labels are label names. Missing labels are created.
    """
    keep = get_client()
    auto_label = is_auto_label_enabled()
    label_names = _validate_label_names(labels)
    items = items or []
    if items and items[0].get("indented", False):
        raise ToolError("The first checklist item cannot be indented")

    note = keep.createList(
        title=title,
        items=[(item.get("text", ""), item.get("checked", False)) for item in items],
    )

    parent = None
    for item, node in zip(items, list(note.items)):
        if item.get("indented", False):
            parent.indent(node)
        else:
            parent = node

    _apply_labels_and_color(keep, note, label_names, color, auto_label)

    keep.sync()
    return serialize_note(note)


def _get_parent_item_or_raise(note, parent_item_id: str):
    parent = note.get(parent_item_id)
    if not isinstance(parent, gkeepapi.node.ListItem) or parent.deleted:
        raise ToolError(f"Parent item with ID {parent_item_id} not found")
    if parent.indented:
        raise ToolError("Google Keep supports one level of nesting: the parent item is itself indented")
    return parent


def _set_parent_item(note, item, parent_item_id: str):
    if parent_item_id == "":
        if item.parent_item is not None:
            item.parent_item.dedent(item)
        return
    if parent_item_id == item.id:
        raise ToolError("An item cannot be its own parent")
    parent = _get_parent_item_or_raise(note, parent_item_id)
    if any(not subitem.deleted for subitem in item.subitems):
        raise ToolError("An item with sub-items cannot be indented")
    if item.parent_item is parent:
        return
    for deleted_subitem in item.subitems:
        item.dedent(deleted_subitem, dirty=False)
    if item.parent_item is not None:
        item.parent_item.dedent(item)
    parent.indent(item)


@mcp.tool(annotations=ADDITIVE)
@keep_operation
def add_list_item(
    note_id: str, text: str, checked: bool = False, parent_item_id: str | None = None
) -> dict[str, Any]:
    """Add an item to a checklist note, nested under parent_item_id when given."""
    keep, note = _get_list_or_raise(note_id)

    if parent_item_id is None:
        item = note.add(text=text, checked=checked)
    else:
        item = _get_parent_item_or_raise(note, parent_item_id).add(text=text, checked=checked)
    keep.sync()
    return {"note_id": note.id, "item_id": item.id}


@mcp.tool()
@keep_operation
def update_list_item(
    note_id: str,
    item_id: str,
    text: str | None = None,
    checked: bool | None = None,
    parent_item_id: str | None = None,
) -> dict[str, Any]:
    """Update checklist item text, checked state and/or parent.

    parent_item_id nests the item under another item, "" moves it to the top level.
    """
    keep, note = _get_list_or_raise(note_id)

    item = note.get(item_id)
    if not item:
        raise ToolError(f"List item with ID {item_id} not found")

    if parent_item_id is not None:
        _set_parent_item(note, item, parent_item_id)
    if text is not None:
        item.text = text
    if checked is not None:
        item.checked = checked

    keep.sync()
    return serialize_note(note)


@mcp.tool()
@keep_operation
def delete_list_item(note_id: str, item_id: str) -> dict[str, Any]:
    """Delete a checklist item."""
    keep, note = _get_list_or_raise(note_id)

    item = note.get(item_id)
    if not item:
        raise ToolError(f"List item with ID {item_id} not found")

    item.delete()
    keep.sync()
    return {"message": f"List item {item_id} marked for deletion"}


def _get_flat_list_or_raise(note_id: str):
    keep, note = _get_list_or_raise(note_id)
    items = note.items
    if any(item.parent_item is not None or item.super_list_item_id for item in items):
        raise ToolError("Indented checklists are not supported by ordering or replacement tools")
    return keep, note, items


def _set_list_order(note: gkeepapi.node.List, item_ids: list[str]) -> bool:
    """Apply a validated order, leaving unchanged lists clean."""
    if item_ids == [item.id for item in note.items]:
        return False
    positions = {item_id: index for index, item_id in enumerate(item_ids)}
    note.sort_items(key=lambda item: positions[item.id])
    return True


@mcp.tool(annotations=DESTRUCTIVE)
@keep_operation
def move_list_item(note_id: str, item_id: str, position: StrictInt) -> dict[str, Any]:
    """Move an item to a zero-based final position (0 is first).

    Counts both checked and unchecked items in get_note order. Preserves IDs,
    text and checked states. A move to the current position performs no write.
    Indented checklists are rejected without changes.
    """
    keep, note, items = _get_flat_list_or_raise(note_id)
    item = next((item for item in items if item.id == item_id), None)
    if item is None:
        raise ToolError(f"List item with ID {item_id} not found")
    if not 0 <= position < len(items):
        raise ToolError(f"position must be an integer from 0 to {len(items) - 1}")
    items.remove(item)
    items.insert(position, item)
    if _set_list_order(note, [item.id for item in items]):
        keep.sync()
    return serialize_note(note)


@mcp.tool(annotations=DESTRUCTIVE)
@keep_operation
def reorder_list_items(note_id: str, item_ids: list[str]) -> dict[str, Any]:
    """Bulk reorder a checklist, supplying every live item ID exactly once, first to last.

    Include checked items. Partial orders, duplicate/unknown IDs and indented
    checklists are rejected without changes. Preserves IDs, text and checked
    states. An empty order is valid only for an empty checklist. An unchanged
    order performs no write.
    """
    keep, note, items = _get_flat_list_or_raise(note_id)
    if len(item_ids) != len(set(item_ids)):
        raise ToolError("item_ids must not contain duplicate IDs")
    if set(item_ids) != {item.id for item in items}:
        raise ToolError("item_ids must contain every current checklist item ID exactly once")
    if _set_list_order(note, item_ids):
        keep.sync()
    return serialize_note(note)


@mcp.tool(annotations=DESTRUCTIVE)
@keep_operation
def replace_list_items(note_id: str, items: list[ReplacementChecklistItem]) -> dict[str, Any]:
    """Replace all checklist items in input order; [] clears the checklist.

    Each item requires text; checked defaults to false. Old items are deleted
    and replacements receive new IDs. Note metadata is preserved. Indented
    checklists and unknown item fields are rejected. MCP validates before mutation
    and syncs once after mutation; this is not a server-side atomic transaction.
    """
    keep, note, old_items = _get_flat_list_or_raise(note_id)
    for item in old_items:
        item.delete()
    new_items = [note.add(text=item["text"], checked=item.get("checked", False)) for item in items]
    _set_list_order(note, [item.id for item in new_items])
    keep.sync()
    return serialize_note(note)


@mcp.tool()
@keep_operation
def update_note(note_id: str, title: str | None = None, text: str | None = None) -> dict[str, Any]:
    """Update a note's title and text, or a checklist's title. Use item tools for checklist text."""
    keep, note = _get_note_or_raise(note_id)
    _ensure_modifiable(note)

    if text is not None and isinstance(note, gkeepapi.node.List):
        raise ToolError("Cannot replace checklist text: use the checklist item tools")

    if title is not None:
        note.title = title
    if text is not None:
        note.text = text

    keep.sync()
    return serialize_note(note)


@mcp.tool()
@keep_operation
def set_note_color(note_id: str, color: Color) -> dict[str, Any]:
    """Set a note color. DEFAULT is white, CERULEAN is dark blue."""
    keep, note = _get_note_or_raise(note_id)
    _ensure_modifiable(note)

    note.color = gkeepapi.node.ColorValue(color)

    keep.sync()
    return serialize_note(note)


@mcp.tool()
@keep_operation
def pin_note(note_id: str, pinned: bool = True) -> dict[str, Any]:
    """Pin or unpin a note."""
    keep, note = _get_note_or_raise(note_id)
    _ensure_modifiable(note)

    note.pinned = pinned
    keep.sync()
    return serialize_note(note)


@mcp.tool()
@keep_operation
def archive_note(note_id: str, archived: bool = True) -> dict[str, Any]:
    """Archive or unarchive a note."""
    keep, note = _get_note_or_raise(note_id)
    _ensure_modifiable(note)

    note.archived = archived
    keep.sync()
    return serialize_note(note)


@mcp.tool()
@keep_operation
def trash_note(note_id: str) -> dict[str, Any]:
    """Move a note to trash."""
    keep, note = _get_note_or_raise(note_id)
    _ensure_modifiable(note)

    note.trash()
    keep.sync()
    return serialize_note(note)


@mcp.tool()
@keep_operation
def restore_note(note_id: str) -> dict[str, Any]:
    """Restore a trashed/deleted note."""
    keep, note = _get_note_or_raise(note_id)
    _ensure_modifiable(note)

    note.untrash()
    note.undelete()
    keep.sync()
    return serialize_note(note)


@mcp.tool()
@keep_operation
def delete_note(note_id: str) -> dict[str, Any]:
    """Delete a note (mark for deletion)."""
    keep, note = _get_note_or_raise(note_id)
    _ensure_modifiable(note)

    note.delete()
    keep.sync()
    return {"message": f"Note {note_id} marked for deletion"}


@mcp.tool(annotations=READ_ONLY)
@keep_operation
def list_labels() -> list[dict[str, Any]]:
    """List all labels."""
    keep = get_client()
    return [serialize_label(label) for label in keep.labels()]


@mcp.tool(annotations=ADDITIVE)
@keep_operation
def create_label(name: str) -> dict[str, Any]:
    """Create a label."""
    keep = get_client()
    label = keep.createLabel(name)
    keep.sync()
    return serialize_label(label)


@mcp.tool()
@keep_operation
def delete_label(label_id: str) -> dict[str, Any]:
    """Delete a label by ID."""
    keep = get_client()
    label = keep.getLabel(label_id)
    if not label:
        raise ToolError(f"Label with ID {label_id} not found")
    if not is_unsafe_mode():
        if label.name == KEEP_MCP_LABEL:
            raise ToolError(
                f"Cannot delete the '{KEEP_MCP_LABEL}' label in safe mode: all notes managed "
                "by this server would become permanently unmodifiable. Set UNSAFE_MODE=true to override."
            )
        unmanaged = [
            n for n in keep.all()
            if any(lb.id == label_id for lb in n.labels.all()) and not has_keep_mcp_label(n)
        ]
        if unmanaged:
            raise ToolError(
                f"Cannot delete label '{label.name}' in safe mode: it is attached to "
                f"{len(unmanaged)} unmanaged note(s). Deleting it would silently modify "
                "those notes. Set UNSAFE_MODE=true to override."
            )
    keep.deleteLabel(label_id)
    keep.sync()
    return {"message": f"Label {label_id} marked for deletion"}


@mcp.tool(annotations=ADDITIVE)
@keep_operation
def add_label_to_note(note_id: str, label_id: str) -> dict[str, Any]:
    """Add a label to a note."""
    keep, note = _get_note_or_raise(note_id)
    _ensure_modifiable(note)

    label = keep.getLabel(label_id)
    if not label:
        raise ToolError(f"Label with ID {label_id} not found")

    note.labels.add(label)
    keep.sync()
    return serialize_note(note)


@mcp.tool()
@keep_operation
def remove_label_from_note(note_id: str, label_id: str) -> dict[str, Any]:
    """Remove a label from a note."""
    keep, note = _get_note_or_raise(note_id)
    _ensure_modifiable(note)

    label = keep.getLabel(label_id)
    if not label:
        raise ToolError(f"Label with ID {label_id} not found")
    if label.name == KEEP_MCP_LABEL and not is_unsafe_mode():
        raise ToolError(
            f"Cannot remove the '{KEEP_MCP_LABEL}' label in safe mode: the note would "
            "become permanently unmodifiable. Set UNSAFE_MODE=true to override."
        )

    note.labels.remove(label)
    keep.sync()
    return serialize_note(note)


@mcp.tool(annotations=READ_ONLY)
@keep_operation
def list_note_collaborators(note_id: str) -> list[str]:
    """List collaborator emails for a note."""
    _, note = _get_note_or_raise(note_id)
    return list(note.collaborators.all())


@mcp.tool()
@keep_operation
def add_note_collaborator(note_id: str, email: str) -> dict[str, Any]:
    """Add a collaborator email to a note."""
    keep, note = _get_note_or_raise(note_id)
    _ensure_modifiable(note)

    note.collaborators.add(email)
    keep.sync()
    return serialize_note(note)


@mcp.tool()
@keep_operation
def remove_note_collaborator(note_id: str, email: str) -> dict[str, Any]:
    """Remove a collaborator email from a note."""
    keep, note = _get_note_or_raise(note_id)
    _ensure_modifiable(note)

    note.collaborators.remove(email)
    keep.sync()
    return serialize_note(note)


@mcp.tool(annotations=READ_ONLY)
@keep_operation
def list_note_media(note_id: str) -> list[dict[str, Any]]:
    """List note media blobs and direct media links when available."""
    keep, note = _get_note_or_raise(note_id)

    media = []
    for blob in note.blobs:
        media.append(
            {
                "blob_id": blob.id,
                "type": blob.blob.type.value if blob.blob and blob.blob.type else None,
                "media_link": keep.getMediaLink(blob),
            }
        )

    return media


@mcp.tool()
@keep_operation
def download_media(note_id: str, dest_dir: str, blob_id: str | None = None) -> list[dict[str, Any]]:
    """Download a note's media (images, drawings, audio) to a local directory.

    The links from list_note_media require Google authentication and answer
    403 to plain HTTP clients; this tool downloads through the server's own
    authenticated session instead. Files are written to dest_dir (created if
    missing) as <blob_id><ext>, with the extension derived from the response
    Content-Type. blob_id restricts the download to a single blob. Returns a
    JSON list of {blob_id, type, path, bytes, content_type}.
    """
    keep, note = _get_note_or_raise(note_id)

    blobs = [blob for blob in note.blobs if blob_id is None or blob.id == blob_id]
    if blob_id is not None and not blobs:
        raise ToolError(f"Blob with ID {blob_id} not found on note {note_id}")

    for blob in blobs:
        if os.path.basename(blob.id) != blob.id:
            raise ToolError(f"Blob ID {blob.id!r} is not a plain filename")

    os.makedirs(dest_dir, exist_ok=True)

    saved = []
    for blob in blobs:
        content, content_type = fetch_blob_bytes(keep, blob)
        path = os.path.join(dest_dir, f"{blob.id}{media_extension(content_type)}")
        with open(path, "wb") as fh:
            fh.write(content)
        saved.append(
            {
                "blob_id": blob.id,
                "type": blob.blob.type.value if blob.blob and blob.blob.type else None,
                "path": path,
                "bytes": len(content),
                "content_type": content_type,
            }
        )

    return saved


def main():
    parser = argparse.ArgumentParser(description="Google Keep MCP server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    if args.transport == "stdio":
        mcp.run()
    else:
        mcp.remove_tool("download_media")
        mcp.run(transport="streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
