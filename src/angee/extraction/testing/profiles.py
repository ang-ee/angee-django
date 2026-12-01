"""Evidence layout used by extraction contract tests."""

from angee.extraction.profiles import EvidenceLayout, ExtractionProfile


class NotesProfile(ExtractionProfile):
    """Declare document and line locations independently of their values."""

    key = "retention_notes"
    evidence_layout = EvidenceLayout(document_collection="/documents", line_collection="/lines")
