"""Document Ingestion package for Stage 1 RFC filtering, TOC parsing, section routing, de-bloating, and slicing."""

from rfc_llm.document_ingestion.handshake_section_router import (
    SectionRoutingDecision,
    route_handshake_sections,
)
from rfc_llm.document_ingestion.pdf_and_book_splitter import (
    SUPPORTED_BOOK_EXTENSIONS,
    extract_text_from_any_document,
    split_books_directory,
)
from rfc_llm.document_ingestion.programmatic_debloater import debloat_protocol_slice
from rfc_llm.document_ingestion.protocol_applicability_gate import (
    ProtocolApplicabilityReport,
    evaluate_protocol_applicability,
)
from rfc_llm.document_ingestion.rfc_header_filter import (
    HeaderFilterResult,
    filter_rfc_header,
)
from rfc_llm.document_ingestion.rfc_style_distiller import (
    compute_text_sha256,
    get_paired_slices_dir,
    sanitize_paired_stem,
    synthesize_or_load_rfc_style_slice,
)
from rfc_llm.document_ingestion.rfc_toc_parser import (
    TOCSectionEntry,
    parse_table_of_contents,
)
from rfc_llm.document_ingestion.verbatim_section_slicer import slice_verbatim_sections

__all__ = [
    "HeaderFilterResult",
    "filter_rfc_header",
    "TOCSectionEntry",
    "parse_table_of_contents",
    "ProtocolApplicabilityReport",
    "evaluate_protocol_applicability",
    "SectionRoutingDecision",
    "route_handshake_sections",
    "slice_verbatim_sections",
    "debloat_protocol_slice",
    "compute_text_sha256",
    "get_paired_slices_dir",
    "sanitize_paired_stem",
    "synthesize_or_load_rfc_style_slice",
    "SUPPORTED_BOOK_EXTENSIONS",
    "extract_text_from_any_document",
    "split_books_directory",
]
