from unittest.mock import Mock

import gkeepapi
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from server import cli

CREATE = [
    lambda: cli.create_note("Title", "Text"),
    lambda: cli.create_list("Title", [{"text": "Item"}]),
]


@pytest.fixture
def keep(monkeypatch):
    keep = gkeepapi.Keep()
    monkeypatch.setattr(keep, "sync", Mock())
    monkeypatch.setattr(cli, "get_client", lambda: keep)
    monkeypatch.delenv("AUTO_LABEL", raising=False)
    monkeypatch.delenv("UNSAFE_MODE", raising=False)
    return keep


@pytest.mark.parametrize("create", CREATE)
@pytest.mark.parametrize("auto_label", [None, "true"])
def test_new_notes_get_the_keep_mcp_label_by_default(keep, monkeypatch, create, auto_label):
    if auto_label is not None:
        monkeypatch.setenv("AUTO_LABEL", auto_label)

    result = create()

    assert [label["name"] for label in result["labels"]] == ["keep-mcp"]


@pytest.mark.parametrize("create", CREATE)
@pytest.mark.parametrize("auto_label", ["false", "FALSE"])
def test_auto_label_false_in_unsafe_mode_creates_unlabeled_notes(keep, monkeypatch, create, auto_label):
    monkeypatch.setenv("AUTO_LABEL", auto_label)
    monkeypatch.setenv("UNSAFE_MODE", "true")

    result = create()

    assert result["labels"] == []
    assert list(keep.labels()) == []
    keep.sync.assert_called_once_with()


@pytest.mark.parametrize("create", CREATE)
def test_auto_label_false_in_safe_mode_is_rejected_before_creating_anything(keep, monkeypatch, create):
    monkeypatch.setenv("AUTO_LABEL", "false")

    with pytest.raises(ToolError, match="AUTO_LABEL=false requires UNSAFE_MODE=true"):
        create()

    assert list(keep.all()) == []
    assert list(keep.labels()) == []
    keep.sync.assert_not_called()


@pytest.mark.parametrize(
    "create",
    [
        lambda: cli.create_note("Title", "Text", labels=["Errands"]),
        lambda: cli.create_list("Title", [{"text": "Item"}], labels=["Errands"]),
    ],
)
def test_auto_label_false_still_applies_requested_labels(keep, monkeypatch, create):
    monkeypatch.setenv("AUTO_LABEL", "false")
    monkeypatch.setenv("UNSAFE_MODE", "true")

    result = create()

    assert [label["name"] for label in result["labels"]] == ["Errands"]
