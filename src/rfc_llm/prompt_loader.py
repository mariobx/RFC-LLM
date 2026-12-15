"""Pure-Markdown Prompt Loader for RFC-LLM (`prompts/` directory).

Every `prompts/*.md` file contains ONLY plain Markdown prompt prose (no YAML frontmatter,
no model slugs, no max_tokens, and no timeouts). Runtime LLM parameters are controlled
exclusively via CLI flags and `SystemEnvironmentConfig`.

Files are read dynamically on every invocation so prompt edits hot-reload live mid-batch.
"""

import json
import re
from pathlib import Path
from typing import Any, Dict, Optional, Type

from pydantic import BaseModel

from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.system_config import SYSTEM_CONFIG

__all__ = [
    "ALL_PROMPT_FILES",
    "PROMPT_BOOK_SPLITTER",
    "PROMPT_APPLICABILITY_GATE",
    "PROMPT_SECTION_ROUTER",
    "PROMPT_PROTOCOL_EXTRACTION",
    "PROMPT_SCHEMA_SELF_CORRECTION",
    "PROMPT_RAG_QUERY_FORMULATION",
    "PROMPT_COMPILER_REPAIR",
    "PROMPT_THINK_SYNTHESIZER",
    "PROMPT_RFC_STYLE_DISTILLER",
    "PROMPT_THINK_SYNTHESIZER_JSON",
    "load_prompt",
    "build_schema_system_prompt",
    "parse_llm_json",
    "_unwrap_schema_envelope",
]

logger = get_pipeline_logger("prompt_loader")

# Canonical prompt filenames in prompts/
PROMPT_BOOK_SPLITTER = "00_book_protocol_splitter.md"
PROMPT_APPLICABILITY_GATE = "01_applicability_gate.md"
PROMPT_SECTION_ROUTER = "02_section_router.md"
PROMPT_PROTOCOL_EXTRACTION = "03_protocol_extraction.md"
PROMPT_SCHEMA_SELF_CORRECTION = "04_schema_self_correction.md"
PROMPT_RAG_QUERY_FORMULATION = "05_rag_query_formulation.md"
PROMPT_COMPILER_REPAIR = "06_compiler_repair.md"
PROMPT_THINK_SYNTHESIZER = "07_think_token_synthesizer.md"
PROMPT_RFC_STYLE_DISTILLER = "08_rfc_style_distiller.md"
PROMPT_THINK_SYNTHESIZER_JSON = "09_think_token_synthesizer_json.md"

ALL_PROMPT_FILES = (
    PROMPT_BOOK_SPLITTER,
    PROMPT_APPLICABILITY_GATE,
    PROMPT_SECTION_ROUTER,
    PROMPT_PROTOCOL_EXTRACTION,
    PROMPT_SCHEMA_SELF_CORRECTION,
    PROMPT_RAG_QUERY_FORMULATION,
    PROMPT_COMPILER_REPAIR,
    PROMPT_THINK_SYNTHESIZER,
    PROMPT_RFC_STYLE_DISTILLER,
    PROMPT_THINK_SYNTHESIZER_JSON,
)

# Built-in fallback prompt bodies if a file in prompts/ is missing or empty
_FALLBACK_PROMPTS: Dict[str, str] = {
    PROMPT_APPLICABILITY_GATE: (
        "You are a formal methods expert in cryptographic protocol verification using MITRE CPSA 4.4.9.\n"
        "Analyze the RFC metadata and Table of Contents to determine if it specifies an interactive "
        "cryptographic security protocol.\n"
        "CRITICAL: Return a populated JSON instance, NOT the schema definition."
    ),
    PROMPT_SECTION_ROUTER: (
        "You are a protocol analyst reading an RFC's Table of Contents.\n"
        "Identify the EXACT section numbers that define the cryptographic message exchange or handshake.\n"
        "Return ONLY a valid JSON object matching the requested schema."
    ),
    PROMPT_PROTOCOL_EXTRACTION: (
        "You are a formal methods expert in cryptographic protocol specification for MITRE CPSA 4.4.9.\n"
        "Analyze the verbatim RFC specification text and extract a complete, mathematically rigorous "
        "CPSAProtocolSpecification.\n"
        "Return ONLY a valid JSON object matching the requested CPSAProtocolSpecification schema."
    ),
    PROMPT_SCHEMA_SELF_CORRECTION: (
        "Your previous JSON output failed MITRE CPSA 4.4.9 schema and scoping validation with the following errors:\n"
        "{validation_error}\n\n"
        "Return ONLY the corrected, fully valid JSON object."
    ),
    PROMPT_RAG_QUERY_FORMULATION: (
        "You are a formal verification compiler diagnostic analyst for MITRE CPSA 4.4.9.\n"
        "Formulate a concise, targeted search query (3 to 6 words) abstracting concrete variable names "
        "into formal CPSA grammar, algebra, or roletran concepts.\n"
        "Output strictly the plain text search query (3 to 6 words)."
    ),
    PROMPT_COMPILER_REPAIR: (
        "You are a formal methods expert in debugging and repairing MITRE CPSA 4.4.9 protocol specifications.\n"
        "Identify the precise defect causing the compiler or solver failure and return a corrected "
        "CPSAProtocolSpecification matching the requested JSON schema."
    ),
    PROMPT_THINK_SYNTHESIZER: (
        "You are a formal methods expert in MITRE CPSA 4.4.9 synthesizing a first-person reasoning monologue "
        "(<think>...</think>) that derives a formally verified CPSA specification from verbatim IETF RFC prose.\n"
        "Never mention that you were provided the final AST or .scm output in advance; write strictly from a "
        "forward-looking, first-principles deduction perspective, incorporating compiler self-correction and "
        "backtracking steps where applicable."
    ),
    PROMPT_THINK_SYNTHESIZER_JSON: (
        "You are a formal methods expert in MITRE CPSA 4.4.9 synthesizing a first-person reasoning monologue "
        "(<think>...</think>) that derives a formally verified CPSAProtocolSpecification JSON IR object from "
        "verbatim IETF RFC prose.\n"
        "Reason natively in RFC-LLM JSON-IR fields and prefix term arrays (never raw Lisp .scm S-expressions) "
        "and never mention that you were provided the target JSON in advance; write strictly from a "
        "forward-looking, first-principles deduction perspective."
    ),
    PROMPT_BOOK_SPLITTER: (
        "You are a standards-document index analyst. Identify distinct cryptographic protocol sections in a "
        "standards table of contents and return strict JSON listing start and end line numbers and protocol titles."
    ),
    PROMPT_RFC_STYLE_DISTILLER: (
        "You are a cryptographic protocol specification technical writer converting a verbatim de-bloated "
        "protocol slice into clean, compact IETF RFC style without omitting cryptographic operations, "
        "key schedules, field encodings, validation checks, or specification weaknesses."
    ),
}


def load_prompt(prompt_filename: str, prompts_dir: Optional[Path] = None) -> str:
    """Loads plain Markdown prompt text from `prompts/<prompt_filename>` (with built-in fallback)."""
    base_dir = prompts_dir or SYSTEM_CONFIG.PROMPTS_DIR
    prompt_path = base_dir / prompt_filename
    body = ""

    if prompt_path.exists() and prompt_path.is_file():
        try:
            body = prompt_path.read_text(encoding="utf-8").lstrip("\ufeff").strip()
            if not body:
                logger.warning("Prompt file %s is empty; using built-in fallback body.", prompt_path)
        except Exception as exc:
            logger.warning("Failed to read prompt file %s (%s); using built-in fallback.", prompt_path, exc)
    else:
        logger.debug("Prompt file %s not found; using built-in fallback.", prompt_path)

    if not body:
        if prompt_filename in _FALLBACK_PROMPTS:
            body = _FALLBACK_PROMPTS[prompt_filename]
        else:
            raise FileNotFoundError(f"Prompt template '{prompt_filename}' not found in {base_dir}")

    return body


def build_schema_system_prompt(
    prompt_filename: str,
    schema_model: Type[BaseModel],
    prompts_dir: Optional[Path] = None,
) -> str:
    """Loads a plain Markdown system prompt from `prompts/` and appends the mandatory Pydantic JSON schema."""
    base_prompt = load_prompt(prompt_filename, prompts_dir=prompts_dir)
    schema_json = json.dumps(schema_model.model_json_schema(), indent=2)
    return (
        f"{base_prompt}\n\n"
        "CRITICAL: Return a populated JSON instance object with the actual field values at the top level. "
        "Do NOT return the JSON Schema definition itself, and do NOT wrap your answer inside a 'properties' key.\n"
        f"Respond strictly with a valid JSON object matching this schema:\n{schema_json}"
    )


_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def _unwrap_schema_envelope(parsed: Any) -> Any:
    """Unwraps list wrappers (including multi-fragment `json_repair` lists where a valid JSON object
    was followed by trailing prose/brackets) or JSON-Schema `'properties'` envelopes.
    """
    if isinstance(parsed, list) and parsed:
        if len(parsed) == 1 and isinstance(parsed[0], dict):
            parsed = parsed[0]
        else:
            dict_items = [item for item in parsed if isinstance(item, dict) and item]
            if dict_items:
                priority_keys = (
                    "protocol_name",
                    "roles",
                    "is_cryptographic_protocol",
                    "selected_section_ids",
                    "full_thinking_monologue",
                    "properties",
                )
                prioritized = [
                    d for d in dict_items if any(k in d for k in priority_keys)
                ]
                if prioritized:
                    parsed = max(prioritized, key=lambda d: len(json.dumps(d, default=str)))
                elif len(dict_items) == 1:
                    parsed = dict_items[0]

    if (
        isinstance(parsed, dict)
        and isinstance(parsed.get("properties"), dict)
        and any(k in parsed for k in ("type", "title", "description", "required", "$defs"))
        and "protocol_name" not in parsed
        and "is_cryptographic_protocol" not in parsed
        and "selected_section_ids" not in parsed
    ):
        props = parsed["properties"]
        unwrapped = {}
        for k, v in props.items():
            if isinstance(v, dict) and set(v.keys()).issubset(
                {"type", "description", "title", "items", "default", "value", "const", "anyOf"}
            ):
                if "value" in v:
                    unwrapped[k] = v["value"]
                elif "default" in v and v["default"] is not None:
                    unwrapped[k] = v["default"]
                elif "const" in v:
                    unwrapped[k] = v["const"]
                else:
                    unwrapped[k] = v
            else:
                unwrapped[k] = v
        return unwrapped

    return parsed


def parse_llm_json(raw_content: Optional[str]) -> Any:
    """Strips `<think>...</think>` reasoning blocks and markdown fences, decodes the primary
    balanced JSON object cleanly (ignoring trailing notes), and repairs malformed JSON if needed.
    """
    import json_repair

    text = (raw_content or "").strip()
    if not text:
        return {}

    # 1. Strip complete <think>...</think> blocks
    cleaned = _THINK_TAG_RE.sub("", text).strip()
    # If an unclosed <think> tag preceded a JSON block, jump to the last `</think>` or first `{` after it
    if "</think>" in cleaned.lower():
        idx = cleaned.lower().rfind("</think>")
        cleaned = cleaned[idx + len("</think>") :].strip()
    elif cleaned.lower().startswith("<think>"):
        brace_idx = cleaned.find("{")
        if brace_idx != -1:
            cleaned = cleaned[brace_idx:].strip()

    # 2. Extract fenced ```json ... ``` block if present (even if preceded/followed by commentary)
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    else:
        fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL | re.IGNORECASE)
        if fence_match:
            cleaned = fence_match.group(1).strip()

    # 3. Direct JSON parse -> balanced raw_decode (ignores trailing prose!) -> json_repair fallback
    try:
        parsed = json.loads(cleaned)
    except Exception:
        parsed = None
        brace_idx = cleaned.find("{")
        if brace_idx != -1:
            try:
                parsed, _ = json.JSONDecoder().raw_decode(cleaned, brace_idx)
            except Exception:
                parsed = None
        if parsed is None:
            try:
                parsed = json_repair.loads(cleaned)
            except Exception:
                if brace_idx != -1:
                    try:
                        parsed = json_repair.loads(cleaned[brace_idx:])
                    except Exception:
                        return {}
                else:
                    return {}

    return _unwrap_schema_envelope(parsed)
