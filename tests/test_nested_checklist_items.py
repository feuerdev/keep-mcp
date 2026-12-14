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
    monkeypatch.setenv("UNSAFE_MODE", "false")
    return keep


@pytest.fixture
def checklist(keep):
    result = cli.create_list("Groceries", [{"text": "Fruit"}, {"text": "Bread"}])
    keep.sync.reset_mock()
    return keep.get(result["id"])


def restored_items(keep, note):
    restored = gkeepapi.Keep()
    restored.restore(keep.dump())
    return [
        (item.text, item.parent_item.text if item.parent_item else None)
        for item in restored.get(note.id).items
    ]


def item_id(note, text):
    return next(item.id for item in note.items if item.text == text)


def test_create_list_nests_indented_items_under_the_previous_top_level_item(keep):
    result = cli.create_list("Groceries", [
        {"text": "Fruit"},
        {"text": "Apples", "indented": True},
        {"text": "Pears", "indented": True, "checked": True},
        {"text": "Bread"},
        {"text": "Rye", "indented": True},
    ])

    by_text = {item["text"]: item for item in result["items"]}
    assert [item["text"] for item in result["items"]] == ["Fruit", "Apples", "Pears", "Bread", "Rye"]
    assert by_text["Apples"]["parent_item_id"] == by_text["Fruit"]["id"]
    assert by_text["Pears"]["parent_item_id"] == by_text["Fruit"]["id"]
    assert by_text["Pears"]["checked"] is True
    assert by_text["Rye"]["parent_item_id"] == by_text["Bread"]["id"]
    assert by_text["Bread"]["parent_item_id"] is None
    assert restored_items(keep, keep.get(result["id"])) == [
        ("Fruit", None), ("Apples", "Fruit"), ("Pears", "Fruit"), ("Bread", None), ("Rye", "Bread"),
    ]


def test_create_list_rejects_an_indented_first_item_before_creating_anything(keep):
    with pytest.raises(ToolError, match="first checklist item"):
        cli.create_list("Groceries", [{"text": "Apples", "indented": True}])
    assert list(keep.all()) == []


def test_add_list_item_nests_under_parent(keep, checklist):
    fruit = item_id(checklist, "Fruit")
    result = cli.add_list_item(checklist.id, "Apples", parent_item_id=fruit)

    assert checklist.get(result["item_id"]).parent_item.id == fruit
    assert ("Apples", "Fruit") in restored_items(keep, checklist)


@pytest.mark.parametrize("parent_item_id", ["missing", ""])
def test_add_list_item_rejects_unknown_parent(keep, checklist, parent_item_id):
    with pytest.raises(ToolError, match="not found"):
        cli.add_list_item(checklist.id, "Apples", parent_item_id=parent_item_id)
    assert [item.text for item in checklist.items] == ["Fruit", "Bread"]
    keep.sync.assert_not_called()


def test_add_list_item_rejects_an_indented_parent(keep, checklist):
    apples = cli.add_list_item(checklist.id, "Apples", parent_item_id=item_id(checklist, "Fruit"))
    keep.sync.reset_mock()

    with pytest.raises(ToolError, match="one level"):
        cli.add_list_item(checklist.id, "Green apples", parent_item_id=apples["item_id"])
    keep.sync.assert_not_called()


def test_update_list_item_moves_an_item_between_parents_and_back_to_top_level(keep, checklist):
    fruit, bread = item_id(checklist, "Fruit"), item_id(checklist, "Bread")
    apples = cli.add_list_item(checklist.id, "Apples", parent_item_id=fruit)["item_id"]

    result = cli.update_list_item(checklist.id, apples, parent_item_id=bread)
    assert next(i for i in result["items"] if i["id"] == apples)["parent_item_id"] == bread
    assert checklist.get(fruit).subitems == []
    assert ("Apples", "Bread") in restored_items(keep, checklist)

    result = cli.update_list_item(checklist.id, apples, parent_item_id="")
    assert next(i for i in result["items"] if i["id"] == apples)["parent_item_id"] is None
    assert checklist.get(bread).subitems == []
    assert ("Apples", None) in restored_items(keep, checklist)


def test_update_list_item_changes_text_and_parent_together(keep, checklist):
    bread = item_id(checklist, "Bread")
    result = cli.update_list_item(checklist.id, bread, text="Rye", parent_item_id=item_id(checklist, "Fruit"))

    assert ("Rye", "Fruit") in [(i["text"], "Fruit" if i["parent_item_id"] else None) for i in result["items"]]


def test_update_list_item_indents_an_item_whose_sub_items_were_deleted(keep, checklist):
    fruit, bread = item_id(checklist, "Fruit"), item_id(checklist, "Bread")
    apples = cli.add_list_item(checklist.id, "Apples", parent_item_id=fruit)["item_id"]
    cli.delete_list_item(checklist.id, apples)

    cli.update_list_item(checklist.id, fruit, parent_item_id=bread)

    assert ("Fruit", "Bread") in restored_items(keep, checklist)


@pytest.mark.parametrize("case,match", [
    ("self", "own parent"),
    ("indented_parent", "one level"),
    ("has_subitems", "sub-items"),
])
def test_update_list_item_rejects_invalid_nesting_without_changes(keep, checklist, case, match):
    fruit, bread = item_id(checklist, "Fruit"), item_id(checklist, "Bread")
    apples = cli.add_list_item(checklist.id, "Apples", parent_item_id=fruit)["item_id"]
    keep.sync.reset_mock()
    before = restored_items(keep, checklist)

    item, parent = {
        "self": (bread, bread),
        "indented_parent": (bread, apples),
        "has_subitems": (fruit, bread),
    }[case]
    with pytest.raises(ToolError, match=match):
        cli.update_list_item(checklist.id, item, text="changed", parent_item_id=parent)

    assert restored_items(keep, checklist) == before
    keep.sync.assert_not_called()


def test_nesting_parameters_are_in_the_tool_schemas():
    tools = {tool.name: tool for tool in anyio.run(cli.mcp.list_tools)}

    item_schema = tools["create_list"].input_schema["$defs"]["ChecklistItem"]["properties"]
    assert item_schema["indented"]["type"] == "boolean"
    assert "parent_item_id" in tools["add_list_item"].input_schema["properties"]
    assert "parent_item_id" in tools["update_list_item"].input_schema["properties"]
