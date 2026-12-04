"""Storage-backed and typed evidence for extraction contract tests."""

import pytest
from django.apps import apps
from rebac import actor_context, system_context

from angee.extraction.contracts import DocumentPart, ExtractionPartKind, Result, Source
from angee.extraction.testing.profiles import NotesProfile

SCHEMA = {
    "$id": "urn:test:extraction:notes",
    "type": "object",
    "required": ["documents"],
    "properties": {
        "documents": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["title", "lines"],
                "properties": {
                    "title": {"type": "string"},
                    "optional": {"type": ["string", "null"]},
                    "lines": {
                        "type": "array",
                        "items": {"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}},
                    },
                },
            },
        },
    },
}


@pytest.fixture
def evidence(drive):
    """Retain real storage-backed evidence."""

    File = apps.get_model("storage", "File")
    Extraction = apps.get_model("extraction", "Extraction")
    content = b"Note\nFirst line\nSecond line"
    with system_context(reason="catalogue the extraction fixture's native text"):
        apps.get_model("storage", "MimeType").objects.get_or_create(
            mime_type="text/plain", defaults={"category": "document", "label": "Plain text"},
        )
    with actor_context(drive.alice):
        source, _created = File.objects.ingest_bytes(content, filename="note.txt", drive_id=str(drive.sqid))
    document_source = Source(0, source.content_hash, "text/plain", content, file=source)
    part = DocumentPart(
        0,
        0,
        "text/plain",
        ExtractionPartKind.NATIVE_TEXT,
        content.decode(),
        "native",
        source.content_hash,
    )
    result = Result(
        value={
            "documents": [
                {
                    "title": "Note",
                    "optional": None,
                    "lines": [{"text": "First line"}, {"text": "Second line"}],
                }
            ]
        },
        parts=(part,),
        claims={"/documents/0/title": [{"part_position": 0, "start": 0, "end": 4}]},
    )
    defaults = {
        "sources": (document_source,),
        "result": result,
        "target": source,
        "actor": drive.alice,
        "profile": NotesProfile.key,
        "profile_config": {},
        "schema": SCHEMA,
        "request_key": "first",
    }

    def retain(**changes):
        values = {**defaults, **changes}
        with actor_context(values["actor"]):
            return Extraction.objects.retain_result(**values)

    with actor_context(drive.alice):
        yield retain, defaults
