"""Untrusted XML: one parser refuses any document type; the Expat floor it relies on is checked."""

from __future__ import annotations

from xml.etree import ElementTree

import pytest
from django.core import checks

from angee.integrate import xml as untrusted_xml
from angee.integrate.xml import DtdRefused, check_expat_version, parse_untrusted_xml

LAUGHS = b"""<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]><r>&lol2;</r>"""


def test_a_document_reads_with_namespaced_names() -> None:
    root = parse_untrusted_xml(b'<d:multistatus xmlns:d="DAV:"><d:href>/a</d:href></d:multistatus>')
    assert root.tag == "{DAV:}multistatus"
    assert root.find("{DAV:}href").text == "/a"


LAUGHS_UTF16 = LAUGHS.decode().replace('version="1.0"?>', 'version="1.0" encoding="UTF-16"?>', 1).encode("utf-16")


@pytest.mark.parametrize("body", [LAUGHS, LAUGHS_UTF16])
def test_any_document_type_is_refused_before_it_expands(body: bytes) -> None:
    with pytest.raises(DtdRefused):
        parse_untrusted_xml(body)


def test_a_malformed_document_is_a_parse_error() -> None:
    with pytest.raises(ElementTree.ParseError):
        parse_untrusted_xml(b"<r>")


@pytest.mark.parametrize("version", [(2, 7, 1), (2, 7, 2), (3, 0, 0)])
def test_untrusted_xml_requires_expat_amplification_protections(
    monkeypatch: pytest.MonkeyPatch, version: tuple[int, int, int],
) -> None:
    monkeypatch.setattr(untrusted_xml.pyexpat, "version_info", version)
    errors = check_expat_version()
    if version >= (2, 7, 2):
        assert errors == []
    else:
        [error] = errors
        assert isinstance(error, checks.Error) and error.id == "angee.E035"
        assert ".".join(str(part) for part in version) in error.msg
