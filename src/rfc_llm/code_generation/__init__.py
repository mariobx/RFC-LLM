"""Code Generation package for Stage 3 CPSA JSON serialization and Scheme S-expression emission."""

from rfc_llm.code_generation.cpsa_json_serializer import (
    serialize_to_cpsa_json,
    serialize_to_cpsa_json_string,
)
from rfc_llm.code_generation.cpsa_scheme_emitter import (
    CPSAJsonCompilationError,
    emit_cpsa_scheme,
    sanitize_protocol_stem,
)

__all__ = [
    "serialize_to_cpsa_json",
    "serialize_to_cpsa_json_string",
    "CPSAJsonCompilationError",
    "emit_cpsa_scheme",
    "sanitize_protocol_stem",
]
