import gkeepapi

from server import keep_api

UNKNOWN = {"id": "a1", "futureFeature": {"value": 1}}


def raw_note(annotations):
    note = gkeepapi.node.Note()
    note.title = "Title"
    raw = note.save()
    raw["annotationsGroup"] = {"kind": "notes#annotationsGroup", "annotations": annotations}
    return raw


def test_note_with_unknown_annotation_loads_and_saves_it_unchanged():
    note = gkeepapi.node.from_json(raw_note([UNKNOWN]))

    assert isinstance(note.annotations.all()[0], keep_api.UnknownAnnotation)
    assert note.annotations.save()["annotations"] == [UNKNOWN]


def test_unknown_annotations_without_ids_are_all_kept():
    first, second = {"futureFeature": {"value": 1}}, {"futureFeature": {"value": 2}}
    note = gkeepapi.node.from_json(raw_note([first, second]))

    assert note.annotations.save()["annotations"] == [first, second]


def test_unknown_entry_inside_context_annotation_is_kept():
    context = {"id": "c1", "context": {"futureFeature": {"value": 1}}}
    note = gkeepapi.node.from_json(raw_note([context]))

    assert note.annotations.save()["annotations"] == [context]


def test_known_annotations_still_parse_as_their_type():
    link = {"id": "w1", "webLink": {"url": "https://example.com", "provenanceUrl": "https://example.com"}}
    note = gkeepapi.node.from_json(raw_note([link, UNKNOWN]))

    assert [type(a) for a in note.annotations.all()] == [
        gkeepapi.node.WebLink,
        keep_api.UnknownAnnotation,
    ]


def test_unknown_annotation_survives_dump_and_restore():
    keep = gkeepapi.Keep()
    keep._parseNodes([raw_note([UNKNOWN])])
    restored = gkeepapi.Keep()
    restored.restore(keep.dump())

    note = next(iter(restored.all()))
    assert note.annotations.save()["annotations"] == [UNKNOWN]
