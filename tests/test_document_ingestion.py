"""Unit & Integration Tests for Document Ingestion Subsystem (Stage 1)."""

import pytest
from pathlib import Path

from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.document_ingestion.rfc_header_filter import filter_rfc_header
from rfc_llm.document_ingestion.rfc_toc_parser import parse_table_of_contents
from rfc_llm.document_ingestion.verbatim_section_slicer import slice_verbatim_sections
from rfc_llm.document_ingestion.handshake_section_router import _heuristic_section_router


@pytest.fixture
def tls_rfc_text() -> str:
    path = SYSTEM_CONFIG.RFCS_DIR / "rfc5246.txt"
    if not path.is_file():
        pytest.skip(f"Local RFC corpus file not present in clean checkout: {path}")
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read()


@pytest.fixture
def kerberos_rfc_text() -> str:
    path = SYSTEM_CONFIG.RFCS_DIR / "rfc4120.txt"
    if not path.is_file():
        pytest.skip(f"Local RFC corpus file not present in clean checkout: {path}")
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read()


@pytest.fixture
def mib_rfc_text() -> str:
    path = SYSTEM_CONFIG.RFCS_DIR / "rfc2358.txt"
    if not path.is_file():
        pytest.skip(f"Local RFC corpus file not present in clean checkout: {path}")
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read()


def test_synthetic_rfc_ingestion_without_external_corpus():
    """Self-contained ingestion test that always runs in clean CI checkouts without local RFC corpus."""
    synthetic_mib = (
        "Network Working Group                                        J. Flick\n"
        "Request for Comments: 2358                                  Hewlett-Packard\n"
        "Category: Standards Track                                    June 1998\n\n\n"
        "          Definitions of Managed Objects for the Ethernet-like\n"
        "                            Interface Types\n\n"
        "Abstract\n\n"
        "   This memo defines a portion of the Management Information Base (MIB)\n"
        "   for use with network management protocols in the Internet community.\n\n"
        + "   SNMP MIB object definitions and counters.\n" * 60
    )
    mib_res = filter_rfc_header(synthetic_mib)
    assert mib_res.is_eligible is False
    assert any(term in mib_res.disqualification_reason.lower() for term in ["mib", "managed objects"])

    synthetic_proto = (
        "Network Working Group                                          A. Smith\n"
        "Request for Comments: 9998                                     Example\n"
        "Category: Standards Track                                  October 2026\n\n\n"
        "                    Example Authenticated Key Exchange\n\n"
        "Abstract\n\n"
        "   This document defines an authenticated Diffie-Hellman handshake.\n\n"
        "Table of Contents\n\n"
        "   1. Introduction .................................................... 2\n"
        "   2. Handshake Protocol .............................................. 3\n"
        "   3. Security Considerations ......................................... 4\n\n"
        "1.  Introduction\n\n"
        + "   Background text.\n" * 20
        + "\n2.  Handshake Protocol\n\n"
        + "   Client sends g^x and NonceC. Server replies g^y, NonceS, and SIG_S.\n" * 20
        + "\n3.  Security Considerations\n\n"
        + "   Freshness of g^x and g^y MUST be enforced.\n" * 15
    )
    hdr = filter_rfc_header(synthetic_proto)
    assert hdr.is_eligible is True
    assert hdr.rfc_id == "RFC 9998"
    toc = parse_table_of_contents(synthetic_proto)
    assert [e.section_id for e in toc] == ["1", "2", "3"]
    sliced = slice_verbatim_sections(synthetic_proto, ["2", "3"])
    assert "Client sends g^x" in sliced
    assert "Security Considerations" in sliced


def test_header_filter_accepts_tls(tls_rfc_text: str):
    res = filter_rfc_header(tls_rfc_text)
    assert res.is_eligible is True
    assert res.rfc_id == "RFC 5246"
    assert "Transport Layer Security" in (res.title or "")
    assert res.category == "Standards Track"


def test_header_filter_accepts_kerberos(kerberos_rfc_text: str):
    res = filter_rfc_header(kerberos_rfc_text)
    assert res.is_eligible is True
    assert res.rfc_id == "RFC 4120"
    assert "Kerberos" in (res.title or "")


def test_header_filter_rejects_mib(mib_rfc_text: str):
    res = filter_rfc_header(mib_rfc_text)
    assert res.is_eligible is False
    assert any(term in res.disqualification_reason.lower() for term in ["mib", "managed objects"])


def test_header_filter_rejects_short_stub():
    res = filter_rfc_header("Short administrative stub.\n" * 10)
    assert res.is_eligible is False
    assert "too short" in res.disqualification_reason.lower()


def test_toc_parser_tls5246(tls_rfc_text: str):
    entries = parse_table_of_contents(tls_rfc_text)
    assert len(entries) >= 70
    section_map = {e.section_id: e.title for e in entries}

    assert "7.3" in section_map
    assert "Handshake Protocol Overview" in section_map["7.3"]
    assert "7.4" in section_map
    assert "Handshake Protocol" in section_map["7.4"]


def test_toc_parser_kerberos4120(kerberos_rfc_text: str):
    entries = parse_table_of_contents(kerberos_rfc_text)
    assert len(entries) >= 100
    section_map = {e.section_id: e.title for e in entries}

    assert "3.1" in section_map
    assert "The Authentication Service Exchange" in section_map["3.1"]


def test_verbatim_slicer_tls_handshake(tls_rfc_text: str):
    slice_text = slice_verbatim_sections(tls_rfc_text, ["7.3"])
    lines = slice_text.splitlines()

    # Starts with section header
    assert lines[0].startswith("7.3.  Handshake Protocol Overview")
    # Contains client hello ladder diagram
    assert "ClientHello" in slice_text
    assert "ServerHello" in slice_text
    # Does not contain page break markers
    assert "\x0c" not in slice_text
    assert "[Page 33]" not in slice_text


def test_heuristic_section_router_tls(tls_rfc_text: str):
    entries = parse_table_of_contents(tls_rfc_text)
    selected = _heuristic_section_router(entries)
    assert "7.3" in selected or "7.4" in selected


def test_verbatim_slicer_non_contiguous_sections_excludes_gap():
    synthetic_rfc = (
        "1.  Introduction\n"
        "Intro text line 1.\n"
        "Intro text line 2.\n\n"
        "2.  Unrelated Huge Appendix Stuff\n"
        "Unrelated middle text that must NOT be included.\n\n"
        "3.  Security Protocol Specification\n"
        "Alice sends N_A to Bob.\n\n"
        "4.  IANA Considerations\n"
        "None.\n"
    )
    sliced = slice_verbatim_sections(synthetic_rfc, ["1", "3"])
    assert "1.  Introduction" in sliced
    assert "3.  Security Protocol Specification" in sliced
    assert "Unrelated middle text that must NOT be included." not in sliced
    assert "4.  IANA Considerations" not in sliced

