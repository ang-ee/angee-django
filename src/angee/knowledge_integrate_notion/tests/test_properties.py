"""Bounded presentation of Notion's retained property schema and values."""

from uuid import UUID

from angee.knowledge_integrate_notion.properties import MAX_PROPERTIES, PropertyStatus, present_properties


def test_property_presentation_preserves_typed_values_and_marks_incompleteness():
    person = str(UUID(int=501))
    answer, truncated = present_properties({
        "Number": {"id": "number", "type": "number", "number": 0},
        "Checkbox": {"id": "false", "type": "checkbox", "checkbox": False},
        "Null": {"id": "null", "type": "select", "select": None},
        "Blank": {"id": "blank", "type": "rich_text", "rich_text": [{"plain_text": " "}]},
        "Relation": {"id": "rel", "type": "relation", "has_more": True, "relation": [{"id": person}]},
        "People": {"id": "people", "type": "people", "people": [
            {"id": person, "name": "User", "person": {"email": "private"}},
        ]},
        "Files": {"id": "files", "type": "files", "files": [
            {"name": "Hosted", "type": "file", "file": {"url": "https://example.com/secret"}},
            {"name": "External", "type": "external", "external": {"url": "https://example.com/file"}},
        ]},
        "Unsafe": {"id": "unsafe", "type": "url", "url": "javascript:alert(1)"},
        "Date": {"id": "date", "type": "date", "date": {"start": "2026-01-01", "end": "2026-01-04"}},
        "Formula": {"id": "formula", "type": "formula", "formula": {"type": "boolean", "boolean": False}},
        "Rollup": {"id": "rollup", "type": "rollup", "rollup": {"type": "incomplete"}},
        "Unknown": {"id": "unknown", "type": "custom", "custom": 3},
    }, schema=False)
    assert not truncated
    by_id = {entry.id: entry for entry in answer}
    assert {name: by_id[name].values[0].text for name in ("number", "false", "formula", "date", "people")} == {
        "number": "0", "false": "false", "formula": "false", "date": "2026-01-01 – 2026-01-04", "people": "User",
    }
    assert by_id["null"].status == by_id["blank"].status == PropertyStatus.EMPTY
    assert by_id["rel"].status == by_id["rollup"].status == PropertyStatus.INCOMPLETE
    assert by_id["unknown"].status == PropertyStatus.UNSUPPORTED
    assert by_id["rel"].values[0].url == "https://www.notion.so/" + UUID(person).hex
    assert [value.url for value in by_id["files"].values] == [None, "https://example.com/file"]
    assert by_id["unsafe"].status == PropertyStatus.UNSUPPORTED and not by_id["unsafe"].values


def test_property_presentation_caps_schema_and_values():
    fields = {
        str(number): {"id": str(number), "type": "rich_text", "rich_text": [{"plain_text": "x" * 5000}]}
        for number in range(MAX_PROPERTIES + 1)
    }
    schema, schema_truncated = present_properties(fields, schema=True)
    detail, detail_truncated = present_properties(fields, schema=False)
    assert schema_truncated and detail_truncated
    assert len(schema) == len(detail) == MAX_PROPERTIES
    assert all(prop.status == PropertyStatus.SCHEMA and not prop.values for prop in schema)
    assert all(prop.status == PropertyStatus.INCOMPLETE for prop in detail)
    assert len(detail[0].values[0].text) == 4096



def test_property_presentation_bounds_combined_values_and_preserves_labels():
    fields = {
        str(number): {"id": str(number), "type": "url", "url": "https://example.com/" + "x" * 950}
        for number in range(MAX_PROPERTIES)
    }
    properties, truncated = present_properties(fields, schema=False)
    assert not truncated
    assert [item.name for item in properties] == list(fields)
    assert sum(len(value.text) + len(value.url or "") for item in properties for value in item.values) <= 65_536
    assert any(item.status == PropertyStatus.INCOMPLETE and not item.values for item in properties)



def test_property_presentation_keeps_complete_text_and_all_retained_inline_relations():
    text = "x" * 219
    relations = [{"id": str(UUID(int=number))} for number in range(1, 26)]
    properties, truncated = present_properties({
        "Text": {"id": "text", "type": "rich_text", "rich_text": [{"plain_text": text}]},
        "Relations": {"id": "relations", "type": "relation", "relation": relations},
    }, schema=False)
    assert not truncated
    rich_text, relation = properties
    assert rich_text.status == PropertyStatus.VALUE and rich_text.values[0].text == text
    assert relation.status == PropertyStatus.INCOMPLETE
    assert [value.text for value in relation.values] == [item["id"] for item in relations]
