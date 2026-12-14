from unittest.mock import Mock

import anyio
import gkeepapi
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from server import cli


@pytest.fixture
def keep(monkeypatch):
    keep = gkeepapi.Keep()
    monkeypatch.setattr(keep, "sync", Mock())
    monkeypatch.setattr(cli, "get_client", lambda: keep)
    return keep


def restored(keep, note_id):
    restored = gkeepapi.Keep()
    restored.restore(keep.dump())
    return restored.get(note_id)


@pytest.mark.parametrize("create", [
    lambda **kwargs: cli.create_note("Title", "Text", **kwargs),
    lambda **kwargs: cli.create_list("Title", [{"text": "Item"}], **kwargs),
])
def test_create_sets_labels_by_name_and_color(keep, create):
    existing = keep.createLabel("Shopping")

    result = create(labels=["shopping", "Errands"], color="GREEN")

    assert sorted(label["name"] for label in result["labels"]) == ["Errands", "Shopping", "keep-mcp"]
    assert result["color"] == "GREEN"
    assert sorted(label.name for label in keep.labels()) == ["Errands", "Shopping", "keep-mcp"]
    note = restored(keep, result["id"])
    assert existing.id in {label.id for label in note.labels.all()}
    assert note.color == gkeepapi.node.ColorValue.Green
    keep.sync.assert_called_once_with()


def test_create_without_labels_or_color_keeps_the_defaults(keep):
    result = cli.create_note("Title", "Text")

    assert [label["name"] for label in result["labels"]] == ["keep-mcp"]
    assert result["color"] == "DEFAULT"


@pytest.mark.parametrize("labels", [[""], ["Errands", "  "]])
def test_create_rejects_empty_label_names_before_creating_anything(keep, labels):
    with pytest.raises(ToolError, match="must not be empty"):
        cli.create_note("Title", "Text", labels=labels)

    assert list(keep.all()) == []
    assert list(keep.labels()) == []
    keep.sync.assert_not_called()


def test_labels_and_color_are_in_the_create_tool_schemas():
    tools = {tool.name: tool for tool in anyio.run(cli.mcp.list_tools)}

    for name in ("create_note", "create_list"):
        properties = tools[name].input_schema["properties"]
        assert properties["labels"]["anyOf"][0] == {"items": {"type": "string"}, "type": "array"}
        assert "GREEN" in properties["color"]["anyOf"][0]["enum"]
