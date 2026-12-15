"""Text, Herald, AST-JSON, Diagnostic, and Monologue Hygiene Utilities for Phase 3."""

import copy
import difflib
import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Set, Tuple

import json_repair

from rfc_llm.generate_think.think_schema import SynthesizedReasoningSteps
from rfc_llm.intermediate_representation.protocol_syntax_tree import CPSAProtocolSpecification
from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.prompt_loader import _unwrap_schema_envelope
from rfc_llm.verification_engine.mitre_toolchain_extras import (
    canonicalize_cpsa_scm,
    semantic_cpsa_diff,
)

__all__ = [
    "VALID_TARGET_FORMATS",
    "VALID_JSON_SYSTEM_PROMPT_MODES",
    "DEFAULT_JSON_SYSTEM_PROMPT_MODE",
    "compute_spec_body_sha256",
    "compute_functional_body_sha256",
    "classify_compiler_error",
    "detect_repetition_loop",
    "audit_think_for_dpo_leakage",
    "verify_dpo_structural_diff",
    "_normalize_target_format",
    "_normalize_json_system_prompt_mode",
    "_format_sexpr",
    "_format_json_term",
    "_clean_rfc_title",
    "_clean_spec_slice",
    "_strip_archival_scm_headers",
    "_strip_scm_line_comments_and_strings",
    "_extract_herald_form",
    "_ensure_dh_herald_consistency",
    "_strip_snowball_herald_options",
    "_strip_repair_meta_comments_scm",
    "_strip_repair_meta_comments_ast",
    "_strip_all_scm_comments",
    "_normalize_dpo_scm_pair",
    "_clean_herald_comment",
    "_clean_scm_herald_repair_logs",
    "_strip_empty_and_gatekeeper_fields",
    "_serialize_protocol_ast_json",
    "_clean_compiler_diagnostic",
    "_humanize_compiler_diagnostic",
    "_sanitize_hindsight_leakage",
    "_compose_comprehensive_monologue",
    "_parse_think_synthesizer_json",
    "_artifact_filenames",
]

logger = get_pipeline_logger("think_synthesizer")
hygiene_logger = get_pipeline_logger("dataset_hygiene")

VALID_TARGET_FORMATS = ("scm", "json")
VALID_JSON_SYSTEM_PROMPT_MODES = ("compact", "schema", "stage2")
DEFAULT_JSON_SYSTEM_PROMPT_MODE = "compact"

_HERALD_REPAIR_REGEX = re.compile(
    r"snowball\s+repair|repair\s+attempt\s*#|repair\s+note\s*:|repair\s*:|repair\s+for\s+|"
    r"tier-\d+\s+repair|remaining\s+open\s+issue|primary_secrecy_goals",
    re.IGNORECASE,
)

_REPAIR_META_COMMENT_RE = re.compile(
    r"repair\s*:|repair\s+note|repair\s+attempt|repaired\s+from|to\s+satisfy|"
    r"cpsa4roletran|receivable\s+check|well-formed|previous\s+attempt|"
    r"snowball|tier-\d+|added\s+to\s+inputs|for\s+roletran|fixed\s+by|attempt\s*#\d+",
    re.IGNORECASE,
)

_SNOWBALL_HERALD_OPTIONS = ("try-old-strands", "check-nonces", "reverse-nodes")

_DEFPROTOCOL_DH_RE = re.compile(r"\(\s*defprotocol\s+[^\s()\"]+\s+diffie-hellman(?:\s|\)|$)")
_HERALD_ALGEBRA_DH_RE = re.compile(r"\(\s*algebra\s+diffie-hellman\s*\)")

_STAGE2_GATEKEEPER_KEYS = frozenset({"is_verifiable_protocol", "ineligibility_reason", "auth_only_rationale"})

_RAW_LISP_LEAK_RE = re.compile(
    r"\(\s*(?:defprotocol|defrole|defskeleton|defstrandmax|defstrand|deflistener|herald)\b"
)

_CPSA_KEYWORDS_AND_SCHEMA_KEYS = frozenset(
    {
        # CPSA 4.4.9 keywords, operators, options, and sorts
        "herald",
        "algebra",
        "basic",
        "diffie-hellman",
        "defprotocol",
        "defrole",
        "defskeleton",
        "defstrand",
        "defstrandmax",
        "deflistener",
        "defrule",
        "defgoal",
        "defmacro",
        "vars",
        "trace",
        "send",
        "recv",
        "load",
        "stor",
        "cat",
        "enc",
        "hash",
        "pubk",
        "privk",
        "invk",
        "ltk",
        "bltk",
        "exp",
        "gen",
        "mul",
        "rec",
        "one",
        "uniq-orig",
        "uniq-gen",
        "non-orig",
        "pen-non-orig",
        "inputs",
        "outputs",
        "conf",
        "auth",
        "gen-st",
        "facts",
        "precedes",
        "leadsto",
        "priority",
        "comment",
        "neq",
        "try-old-strands",
        "check-nonces",
        "reverse-nodes",
        "name",
        "text",
        "data",
        "skey",
        "akey",
        "rndx",
        "expt",
        "base",
        "chan",
        "locn",
        "mesg",
        "strd",
        "indx",
        "fact",
        # JSON-IR schema field names & literals
        "protocol_name",
        "message_algebra",
        "roles",
        "role_name",
        "description",
        "variables",
        "sort",
        "rfc_field",
        "direction",
        "channel",
        "location",
        "message_term",
        "unique_originating",
        "unique_generated",
        "non_originating",
        "pen_non_originating",
        "confidential_channels",
        "authenticated_channels",
        "primary_secrecy_goals",
        "skeletons",
        "strands",
        "trace_length",
        "variable_bindings",
        "listeners",
        "herald_comment",
        "herald_options",
        "true",
        "false",
        "null",
    }
)


def _normalize_target_format(target_format: Optional[str]) -> str:
    fmt = (target_format or "scm").strip().lower()
    if fmt not in VALID_TARGET_FORMATS:
        raise ValueError(f"Unsupported target_format {target_format!r}; expected one of {VALID_TARGET_FORMATS}")
    return fmt


def _normalize_json_system_prompt_mode(mode: Optional[str]) -> str:
    val = (mode or DEFAULT_JSON_SYSTEM_PROMPT_MODE).strip().lower()
    if val not in VALID_JSON_SYSTEM_PROMPT_MODES:
        raise ValueError(
            f"Unsupported json_system_prompt_mode {mode!r}; expected one of {VALID_JSON_SYSTEM_PROMPT_MODES}"
        )
    return val


def _format_sexpr(term: Any) -> str:
    """Renders a Python list/str term into a compact CPSA S-expression string."""
    if isinstance(term, list):
        return "(" + " ".join(_format_sexpr(t) for t in term) + ")"
    return str(term)


def _format_json_term(term: Any) -> str:
    """Renders a CPSA term into its exact JSON-IR representation (string or prefix array)."""
    return json.dumps(term, ensure_ascii=False)


def _clean_rfc_title(raw_title: Optional[str]) -> str:
    """Strips internal scraper prefixes (`Protocol-Title:`, `(normative):`, `Source-Sections:`) and `#` headings."""
    text = str(raw_title or "").strip()
    if not text:
        return "Unknown Protocol"
    text = re.sub(r"(?i)^protocol-title:\s*", "", text)
    text = re.sub(r"(?i)\s+source-sections:.*$", "", text)
    text = re.sub(r"(?i)^\(normative\):\s*", "", text)
    text = re.sub(r"^#+\s*", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or "Unknown Protocol"


def _clean_spec_slice(raw_slice: Optional[str]) -> str:
    """Removes internal corpus harvest and distiller provenance header lines (`Document-ID:`,
    `Source-File: refrences/...`, `Verbatim-Companion:`, `Verbatim-SHA256:`, `====...====`, etc.)
    from the top of a specification slice before embedding it into SFT prompts.
    """
    text = str(raw_slice or "")
    if not text.strip():
        return ""
    lines = text.splitlines()
    header_key_re = re.compile(
        r"^(?:Document-ID|Protocol-Title|Source-File|Source-Sections|Standards-Body|Distiller-Model|"
        r"Paired-Stem|Verbatim-Companion|Debloated-Companion|Verbatim-SHA256)\s*:",
        re.IGNORECASE,
    )
    divider_re = re.compile(r"^={16,}\s*$")
    idx = 0
    # Strip contiguous leading metadata header block (within first 20 lines)
    while idx < min(len(lines), 20):
        stripped = lines[idx].strip()
        if not stripped:
            idx += 1
            continue
        if header_key_re.match(stripped) or divider_re.match(stripped):
            idx += 1
            continue
        break
    cleaned = "\n".join(lines[idx:]).lstrip("\n")
    return cleaned if cleaned.strip() else text.strip()


def _strip_archival_scm_headers(scm_text: Optional[str]) -> str:
    """Strips post-hoc `;;; [...]` archival telemetry headers (`QUALITY-TIER`, `REALIZED-SHAPES`,
    `SECRECY`, etc.) from `.scm` text used as SFT/DPO targets so the model never trains on oracle leakage.
    """
    text = str(scm_text or "").strip()
    if not text:
        return ""
    lines = text.splitlines()
    idx = 0
    archival_re = re.compile(r"^\s*;;;\s*\[.*\]\s*$")
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped or archival_re.match(lines[idx]):
            idx += 1
            continue
        break
    cleaned = "\n".join(lines[idx:]).strip()
    return cleaned or text


def _strip_scm_line_comments_and_strings(scm_text: str) -> str:
    """Character-state scanner stripping Scheme `;` line comments and `\"...\"` string contents
    for safe structural S-expression analysis.
    """
    text = str(scm_text or "")
    out: List[str] = []
    i = 0
    n = len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
                out.append('"')
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append('"')
            i += 1
            continue
        if ch == ";":
            while i < n and text[i] != "\n":
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _line_has_scm_comment(line: str) -> bool:
    """Returns True if `line` contains a Scheme `;` comment outside quoted string literals."""
    in_str = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            i += 1
            continue
        if ch == ";":
            return True
        i += 1
    return False


def _find_sexpr_spans(
    scm_text: str,
    head_symbol: str,
    top_level_only: bool = False,
) -> List[Tuple[int, int]]:
    """Finds non-overlapping `(start, end)` spans of balanced `(<head_symbol> ...)` S-expressions
    while safely skipping Scheme quoted strings and `;` line comments.
    """
    text = str(scm_text or "")
    n = len(text)
    spans: List[Tuple[int, int]] = []
    depth = 0
    in_str = False
    active_start: Optional[int] = None
    active_target_depth = -1
    head_len = len(head_symbol)
    i = 0

    while i < n:
        ch = text[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue

        if ch == '"':
            in_str = True
            i += 1
            continue

        if ch == ";":
            while i < n and text[i] != "\n":
                i += 1
            continue

        if ch == "(":
            if active_start is None and (not top_level_only or depth == 0):
                j = i + 1
                while j < n and text[j].isspace():
                    j += 1
                if text.startswith(head_symbol, j):
                    k = j + head_len
                    if k >= n or text[k].isspace() or text[k] in '();"':
                        active_start = i
                        active_target_depth = depth
            depth += 1
            i += 1
            continue

        if ch == ")":
            depth = max(0, depth - 1)
            if active_start is not None and depth == active_target_depth:
                spans.append((active_start, i + 1))
                active_start = None
                active_target_depth = -1
            i += 1
            continue

        i += 1

    return spans


def _collapse_excess_blank_lines_scm(scm_text: str) -> str:
    """Collapses 3+ consecutive newlines outside Scheme string literals down to at most one blank line."""
    lines = scm_text.splitlines()
    out: List[str] = []
    in_str = False
    blank_run = 0

    for line in lines:
        if not in_str and not line.strip():
            blank_run += 1
            if blank_run <= 1:
                out.append("")
        else:
            blank_run = 0
            out.append(line)
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            if in_str:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == '"':
                    in_str = False
                i += 1
                continue
            if ch == '"':
                in_str = True
                i += 1
                continue
            if ch == ";":
                break
            i += 1

    return "\n".join(out).strip()


def _remove_sexpr_spans_cleanly(scm_text: str, spans: List[Tuple[int, int]]) -> str:
    """Deletes non-overlapping S-expression spans without breaking surrounding parens,
    comment lines, or leaving ugly blank-line gaps.
    """
    if not spans:
        return scm_text
    text = scm_text
    for start, end in reversed(sorted(spans)):
        line_start = text.rfind("\n", 0, start) + 1
        nl_after = text.find("\n", end)
        line_end = nl_after if nl_after != -1 else len(text)
        prefix_on_line = text[line_start:start]
        suffix_on_line = text[end:line_end]

        if not prefix_on_line.strip() and not suffix_on_line.strip():
            # Whole-line form: remove the entire line cleanly
            if nl_after != -1:
                text = text[:line_start] + text[nl_after + 1 :]
            elif line_start > 0:
                text = text[: line_start - 1]
            else:
                text = ""
        elif not prefix_on_line.strip():
            # Form starts the line, followed by closing parens or another form on the same line
            ws_after = end
            while ws_after < line_end and text[ws_after] in " \t":
                ws_after += 1
            if ws_after < line_end and text[ws_after] == ")":
                prev_line_end = line_start - 1
                if prev_line_end >= 0:
                    prev_line_start = text.rfind("\n", 0, prev_line_end) + 1
                    prev_line = text[prev_line_start:prev_line_end]
                else:
                    prev_line = ""
                if prev_line_end >= 0 and prev_line.strip() and not _line_has_scm_comment(prev_line):
                    trim_prev_end = prev_line_end
                    while trim_prev_end > 0 and text[trim_prev_end - 1] in " \t":
                        trim_prev_end -= 1
                    text = text[:trim_prev_end] + text[ws_after:]
                else:
                    text = text[:start] + text[ws_after:]
            else:
                text = text[:start] + text[ws_after:]
        else:
            # Inline form following tokens on the same line
            ws_before = start
            while ws_before > line_start and text[ws_before - 1] in " \t":
                ws_before -= 1
            ws_after = end
            while ws_after < line_end and text[ws_after] in " \t":
                ws_after += 1
            prev_ch = text[ws_before - 1] if ws_before > 0 else ""
            next_ch = text[ws_after] if ws_after < len(text) else ""
            if next_ch in ("", "\n", ")"):
                text = text[:ws_before] + text[ws_after:]
            elif prev_ch == "(":
                text = text[:start] + text[ws_after:]
            else:
                text = text[:ws_before] + " " + text[ws_after:]

    return _collapse_excess_blank_lines_scm(text)


def _extract_herald_form(scm_text: str) -> Optional[Tuple[int, int, str]]:
    """Finds the exact `(start, end, text)` span of the top-level `(herald ...)` form
    using balanced parenthesis scanning.
    """
    text = str(scm_text or "")
    spans = _find_sexpr_spans(text, "herald", top_level_only=True)
    if not spans:
        return None
    start, end = spans[0]
    return (start, end, text[start:end])


def _extract_first_quoted_string_span(text: str) -> Optional[Tuple[int, int]]:
    """Finds `(start, end)` of the first Scheme quoted string `\"...\"` outside `;` comments."""
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == ";":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == '"':
            q_start = i
            i += 1
            while i < n:
                c2 = text[i]
                if c2 == "\\" and i + 1 < n:
                    i += 2
                    continue
                if c2 == '"':
                    return (q_start, i + 1)
                i += 1
            return None
        i += 1
    return None


def _ensure_dh_herald_consistency(scm_text: str) -> str:
    """Ensures every `(defprotocol <name> diffie-hellman ...)` specification declares
    `(algebra diffie-hellman)` inside its top-level `(herald ...)` form.
    """
    text = str(scm_text or "")
    if not text.strip():
        return text
    stripped = _strip_scm_line_comments_and_strings(text)
    if not _DEFPROTOCOL_DH_RE.search(stripped):
        return text
    herald_span = _extract_herald_form(text)
    if herald_span is None:
        return text
    h_start, h_end, h_text = herald_span
    h_stripped = _strip_scm_line_comments_and_strings(h_text)
    if _HERALD_ALGEBRA_DH_RE.search(h_stripped):
        return text

    alg_spans = _find_sexpr_spans(h_text, "algebra", top_level_only=False)
    if alg_spans:
        a_start, a_end = alg_spans[0]
        new_herald = h_text[:a_start] + "(algebra diffie-hellman)" + h_text[a_end:]
    else:
        inner = h_text[:-1].rstrip()
        last_line = inner.rsplit("\n", 1)[-1]
        if _line_has_scm_comment(last_line):
            new_herald = f"{inner}\n  (algebra diffie-hellman))"
        else:
            new_herald = f"{inner} (algebra diffie-hellman))"
    return text[:h_start] + new_herald + text[h_end:]


def _collapse_herald_whitespace(herald_text: str) -> str:
    """Collapses extra whitespace inside a `(herald ...)` form without altering quoted strings."""
    out: List[str] = []
    i = 0
    n = len(herald_text)
    in_str = False
    while i < n:
        ch = herald_text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(herald_text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == ";":
            while i < n and herald_text[i] != "\n":
                out.append(herald_text[i])
                i += 1
            continue
        if ch in " \t":
            j = i
            while j < n and herald_text[j] in " \t":
                j += 1
            prev_ch = out[-1] if out else ""
            next_ch = herald_text[j] if j < n else ""
            if prev_ch in ("", "(", "\n") or next_ch in ("", ")", "\n"):
                pass
            else:
                out.append(" ")
            i = j
            continue
        if ch == "\n":
            # Drop blank lines and trailing whitespace before closing `)` (unless preceded by `;` comment)
            j = i + 1
            while j < n and herald_text[j] in " \t\r\n":
                j += 1
            prev_line = "".join(out).rsplit("\n", 1)[-1]
            if j < n and herald_text[j] == ")" and not _line_has_scm_comment(prev_line):
                i = j
                continue
            # Preserve a single newline plus indentation before the next non-blank form
            k = i + 1
            while k < n and herald_text[k] in " \t":
                k += 1
            if k < n and herald_text[k] == "\n":
                i = k
                continue
            out.append("\n")
            while i + 1 < n and herald_text[i + 1] in " \t":
                out.append(herald_text[i + 1])
                i += 1
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_snowball_herald_options(scm_text: str) -> str:
    """Removes `(try-old-strands)`, `(check-nonces)`, and `(reverse-nodes)` from `(herald ...)`
    cleanly while collapsing extra whitespace inside `(herald ...)`.
    """
    text = str(scm_text or "")
    herald_span = _extract_herald_form(text)
    if herald_span is None:
        return text
    h_start, h_end, h_text = herald_span
    opt_spans: List[Tuple[int, int]] = []
    for opt in _SNOWBALL_HERALD_OPTIONS:
        opt_spans.extend(_find_sexpr_spans(h_text, opt, top_level_only=False))
    if not opt_spans:
        return text
    opt_spans.sort()
    updated_herald = h_text
    for s, e in reversed(opt_spans):
        updated_herald = updated_herald[:s] + updated_herald[e:]
    updated_herald = _collapse_herald_whitespace(updated_herald)
    return text[:h_start] + updated_herald + text[h_end:]


def _strip_repair_meta_comments_scm(scm_text: str) -> str:
    """Removes repair-loop meta-commentary `(comment \"...\")` forms anywhere in a `.scm` file
    using a balanced S-expression scanner while preserving genuine domain-descriptive comments.
    """
    text = str(scm_text or "")
    if not text.strip():
        return text
    comment_spans = _find_sexpr_spans(text, "comment", top_level_only=False)
    if not comment_spans:
        return text
    bad_spans = [
        (s, e)
        for s, e in comment_spans
        if _REPAIR_META_COMMENT_RE.search(text[s:e]) or _HERALD_REPAIR_REGEX.search(text[s:e])
    ]
    if not bad_spans:
        return text
    return _remove_sexpr_spans_cleanly(text, bad_spans)


def _strip_repair_meta_comments_ast(ast_obj: Any) -> Any:
    """Deep-copies a `CPSAProtocolSpecification` dict and strips repair-loop meta-commentary from
    `herald_comment` and any role/skeleton `comment` fields while preserving domain-descriptive text.
    """
    work = copy.deepcopy(ast_obj)
    if not isinstance(work, dict):
        return work

    def _is_repair_meta(val: Any) -> bool:
        return isinstance(val, str) and bool(
            _REPAIR_META_COMMENT_RE.search(val) or _HERALD_REPAIR_REGEX.search(val)
        )

    if _is_repair_meta(work.get("herald_comment")):
        work.pop("herald_comment", None)

    for section_key in ("roles", "skeletons"):
        items = work.get(section_key)
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, dict) and _is_repair_meta(entry.get("comment")):
                    entry.pop("comment", None)

    return work


def _strip_all_scm_comments(scm_text: str) -> str:
    """Removes ALL `(comment ...)` S-expressions and `;...` line comments cleanly so functional
    CPSA code can be hashed and diffed without comment noise.
    """
    text = str(scm_text or "")
    if not text.strip():
        return ""
    comment_spans = _find_sexpr_spans(text, "comment", top_level_only=False)
    if comment_spans:
        text = _remove_sexpr_spans_cleanly(text, comment_spans)

    out_lines: List[str] = []
    in_str = False
    for raw_line in text.splitlines():
        semi_idx: Optional[int] = None
        i = 0
        n = len(raw_line)
        while i < n:
            ch = raw_line[i]
            if in_str:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == '"':
                    in_str = False
                i += 1
                continue
            if ch == '"':
                in_str = True
                i += 1
                continue
            if ch == ";":
                semi_idx = i
                break
            i += 1
        if semi_idx is not None:
            before = raw_line[:semi_idx].rstrip(" \t")
            if before:
                out_lines.append(before)
        else:
            out_lines.append(raw_line.rstrip(" \t"))

    return _collapse_excess_blank_lines_scm("\n".join(out_lines))


def _normalize_scm_whitespace_for_hash(scm_text: str) -> str:
    """Normalizes Scheme whitespace outside quoted strings for deterministic functional hashing."""
    out: List[str] = []
    i = 0
    n = len(scm_text)
    in_str = False
    while i < n:
        ch = scm_text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(scm_text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch.isspace():
            j = i
            while j < n and scm_text[j].isspace():
                j += 1
            prev_ch = out[-1] if out else ""
            next_ch = scm_text[j] if j < n else ""
            if prev_ch not in ("", "(") and next_ch not in ("", ")"):
                out.append(" ")
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out).strip()


def _strip_json_comment_and_herald_fields(obj: Any) -> Any:
    """Recursively removes non-functional prose fields (`herald_comment`, `comment`, `description`,
    `rfc_field`) from a JSON object while PRESERVING executable `herald_options` intact.
    """
    if isinstance(obj, dict):
        return {
            k: _strip_json_comment_and_herald_fields(v)
            for k, v in obj.items()
            if k not in ("herald_comment", "comment", "description", "rfc_field")
        }
    if isinstance(obj, list):
        return [_strip_json_comment_and_herald_fields(item) for item in obj]
    return obj


def compute_functional_body_sha256(target_text: str, target_format: str = "scm") -> str:
    """Computes a comment-invariant and herald-title-invariant SHA-256 digest of the functional
    CPSA specification body, PRESERVING executable herald directives (`(algebra ...)`,
    `(try-old-strands)`, `(check-nonces)`, `(reverse-nodes)`, `(bound ...)`, `(limit ...)`).

    Used to reject comment-only / herald-title-only DPO diffs and deduplicate functionally identical
    rejected attempts across repair iterations while treating real herald options as executable code.
    """
    fmt = _normalize_target_format(target_format)
    text = (target_text or "").strip()
    if not text:
        return ""
    if fmt == "json":
        try:
            obj = json.loads(text)
            cleaned = _strip_json_comment_and_herald_fields(obj)
            canonical = json.dumps(cleaned, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        except Exception:
            canonical = re.sub(r"\s+", " ", text)
            return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    body = _strip_archival_scm_headers(text)
    body = _strip_all_scm_comments(body)
    herald_span = _extract_herald_form(body)
    if herald_span is not None:
        h_start, h_end, h_text = herald_span
        q_span = _extract_first_quoted_string_span(h_text)
        if q_span is not None:
            masked_herald = h_text[: q_span[0]] + '""' + h_text[q_span[1] :]
            body = body[:h_start] + masked_herald + body[h_end:]
    canonical = _normalize_scm_whitespace_for_hash(body)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def classify_compiler_error(diagnostic: str, stage: str = "") -> str:
    """Maps a CPSA compiler or solver diagnostic into a clean normalized error category bucket."""
    diag = (diagnostic or "").strip().lower()
    if not diag:
        return "other"

    if (
        "expecting terms in algebra" in diag
        or "algebra mismatch" in diag
        or "expecting algebra" in diag
        or "inconsistent algebra" in diag
        or ("herald" in diag and "algebra" in diag)
        or "protocol algebra" in diag
    ):
        return "dh_herald"

    if any(
        tok in diag
        for tok in (
            "timeout",
            "timed out",
            "snowball",
            "step limit",
            "state explosion",
            "bound exceeded",
            "strand bound",
            "limit exceeded",
            "out of memory",
        )
    ):
        return "timeout_snowball"

    if any(
        tok in diag
        for tok in (
            "destructur",
            "not receivable",
            "receivable check",
            "cannot receive",
            "received term",
            "undecryptable",
            "cannot decrypt",
        )
    ):
        return "roletran_destruct"

    if any(
        tok in diag
        for tok in (
            "cannot be built",
            "cannot build",
            "not buildable",
            "cannot construct",
            "cannot send",
            "sent term",
            "not an input",
            "not in inputs",
            "missing input",
            "input variable",
            "inputs must",
            "overlaps with inputs",
            "overlap inputs",
            "cannot synthesize",
            "not bound before",
            "added to inputs",
        )
    ) or (
        "input" in diag and any(tok in diag for tok in ("uniq-orig", "uniq-gen", "roletran", "output"))
    ):
        return "roletran_build"

    if any(
        tok in diag
        for tok in (
            "undeclared",
            "unbound variable",
            "unbound identifier",
            "unknown variable",
            "unknown identifier",
            "not declared",
        )
    ):
        return "undeclared_var"

    if any(
        tok in diag
        for tok in (
            "sort",
            "rndx",
            "expt",
            "malformed base",
            "base are now deprecated",
            "equation 10.1",
            "encryption key",
            "mesg",
            "expecting akey",
            "expecting skey",
            "expecting name",
            "expecting chan",
            "expecting locn",
            "expecting text",
            "type mismatch",
            "bad key",
            "invalid key",
            "mkvar",
            "algebra",
        )
    ):
        return "sort_algebra"

    if any(
        tok in diag
        for tok in (
            "well-formed",
            "well formed",
            "skeleton",
            "preskeleton",
            "deflistener",
            "defstrand",
            "non-orig",
            "uniq-orig",
            "uniq-gen",
            "precedes",
            "leadsto",
            "origination",
            "dead branch",
            "not realized",
            "unrealized",
            "cannot unify",
        )
    ):
        return "skeleton_wellformed"

    if any(tok in diag for tok in ("not in trace", "does not occur", "not mentioned in", "not found in role")):
        return "undeclared_var"

    if any(
        tok in diag
        for tok in (
            "syntax",
            "parse error",
            "unexpected",
            "unmatched",
            "unclosed",
            "malformed",
            "invalid s-expression",
            "sexpr",
            "bad form",
            "expecting list",
            "expecting symbol",
            "expecting string",
            "invalid form",
            "unknown keyword",
            "extra token",
            "end of input",
        )
    ):
        return "syntax"

    if "roletran" in diag or (stage == "stage5_roletran" and "role" in diag and "executable" in diag):
        return "roletran_build"

    return "other"


def _total_scm_comment_chars(scm_text: str) -> int:
    """Returns total character length of all `(comment ...)` S-expressions in `scm_text`."""
    if not scm_text:
        return 0
    return sum(end - start for start, end in _find_sexpr_spans(scm_text, "comment", top_level_only=False))


def verify_dpo_structural_diff(rejected_scm: str, chosen_scm: str) -> Tuple[bool, str]:
    """Verifies a genuine structural S-expression difference via MITRE `cpsa4diff -i comment`.

    Returns `(has_structural_diff, diff_summary)`. Logs at `WARNING` when a pair has zero
    structural diff modulo comments so no-op / formatting-only pairs can be filtered out.
    """
    diff_res = semantic_cpsa_diff(
        rejected_scm,
        chosen_scm,
        ignore_keywords=("comment",),
    )
    if not diff_res.has_structural_diff:
        hygiene_logger.warning(
            "DPO pair has ZERO structural diff via cpsa4diff -i comment "
            "(used_binary=%s, duration_ms=%.2f, error=%s)",
            diff_res.used_binary,
            diff_res.duration_ms,
            diff_res.error,
        )
        return False, (diff_res.diff_output or diff_res.error or "No structural diff (cpsa4diff -i comment)")

    hygiene_logger.debug(
        "Verified structural DPO diff via cpsa4diff -i comment "
        "(used_binary=%s, diff_sexprs=%d, parse_error=%s, duration_ms=%.2f)",
        diff_res.used_binary,
        diff_res.diff_sexprs_count,
        bool(diff_res.error),
        diff_res.duration_ms,
    )
    return True, (diff_res.diff_output or "")


def _normalize_dpo_scm_pair(
    chosen_scm: str,
    rejected_scm: str,
    rfc_title: str = "",
    protocol_name: str = "",
    compiler_diagnostic: str = "",
    canonicalize: bool = True,
) -> Tuple[str, str, Dict[str, Any]]:
    """Symmetrically cleans and harmonizes a `(chosen_scm, rejected_scm)` DPO pair while ALWAYS
    keeping executable `(herald ...)` forms intact:
    - Non-functional `(comment ...)` forms and `;` line comments are stripped identically from both
      sides so `comment_delta_chars == 0` (zero comment-length reward-hacking shortcut).
    - On `dh_herald` and `timeout_snowball` errors, harmonizes ONLY the quoted herald title string
      while preserving the real executable herald option diff (`(algebra diffie-hellman)` / search flags).
    - On all other errors, mirrors `chosen`'s exact `(herald ...)` onto `rejected` so BOTH sides
      retain the executable herald intact with zero herald asymmetry (`herald_identical == True`).
    - When `canonicalize=True`, canonicalizes BOTH sides through MITRE `cpsa4pp` ONLY when BOTH
      sides parse cleanly, eliminating whitespace/indentation bias without dropping syntax mutants.
    """
    err_cat = classify_compiler_error(compiler_diagnostic)
    preserve_herald_option_diff = err_cat in ("dh_herald", "timeout_snowball")
    is_alg_herald_err = err_cat == "dh_herald"

    def _clean_one(raw: str, ensure_dh: bool) -> str:
        if not raw or not str(raw).strip():
            return ""
        out = _strip_archival_scm_headers(raw)
        out = _clean_scm_herald_repair_logs(out, rfc_title=rfc_title, protocol_name=protocol_name)
        out = _strip_all_scm_comments(out)
        if ensure_dh:
            out = _ensure_dh_herald_consistency(out)
        return out.strip()

    chosen_clean = _clean_one(chosen_scm, ensure_dh=True)
    rejected_clean = _clean_one(rejected_scm, ensure_dh=not is_alg_herald_err)

    if chosen_clean and rejected_clean:
        c_herald = _extract_herald_form(chosen_clean)
        r_herald = _extract_herald_form(rejected_clean)
        if not preserve_herald_option_diff:
            # Mirror chosen's exact executable herald onto rejected (keeps herald intact AND symmetric!)
            if c_herald is not None and r_herald is not None:
                rejected_clean = (
                    rejected_clean[: r_herald[0]] + c_herald[2] + rejected_clean[r_herald[1] :]
                ).strip()
            elif c_herald is not None and r_herald is None and rejected_clean.lstrip().startswith("("):
                rejected_clean = f"{c_herald[2]}\n{rejected_clean}".strip()
            elif c_herald is None and r_herald is not None:
                rejected_clean = _remove_sexpr_spans_cleanly(
                    rejected_clean, [(r_herald[0], r_herald[1])]
                ).strip()
        elif c_herald is not None and r_herald is not None:
            # On dh_herald / timeout_snowball errors, harmonize ONLY the quoted herald title string
            # so the sole herald signal is the real executable algebra / search-order directive diff.
            c_q = _extract_first_quoted_string_span(c_herald[2])
            r_q = _extract_first_quoted_string_span(r_herald[2])
            if c_q is not None and r_q is not None:
                c_title_quoted = c_herald[2][c_q[0] : c_q[1]]
                new_r_herald = r_herald[2][: r_q[0]] + c_title_quoted + r_herald[2][r_q[1] :]
                rejected_clean = (
                    rejected_clean[: r_herald[0]] + new_r_herald + rejected_clean[r_herald[1] :]
                ).strip()

    cpsa4pp_canonicalized = False
    if canonicalize and chosen_clean and rejected_clean:
        chosen_canon, chosen_pp_ok = canonicalize_cpsa_scm(
            chosen_clean,
            preserve_header_banner=False,
        )
        rejected_canon, rejected_pp_ok = canonicalize_cpsa_scm(
            rejected_clean,
            preserve_header_banner=False,
        )
        if chosen_pp_ok and rejected_pp_ok:
            chosen_clean = chosen_canon.strip()
            rejected_clean = rejected_canon.strip()
            cpsa4pp_canonicalized = True
            hygiene_logger.debug(
                "Canonicalized DPO .scm pair via cpsa4pp (protocol=%s, err_cat=%s)",
                protocol_name or rfc_title or "unknown",
                err_cat,
            )
        else:
            hygiene_logger.debug(
                "Retained raw formatting for DPO .scm pair (protocol=%s, err_cat=%s, chosen_pp_ok=%s, rejected_pp_ok=%s)",
                protocol_name or rfc_title or "unknown",
                err_cat,
                chosen_pp_ok,
                rejected_pp_ok,
            )

    c_herald_final = _extract_herald_form(chosen_clean) if chosen_clean else None
    r_herald_final = _extract_herald_form(rejected_clean) if rejected_clean else None
    herald_identical = (c_herald_final[2] if c_herald_final else "") == (
        r_herald_final[2] if r_herald_final else ""
    )
    comment_delta_chars = _total_scm_comment_chars(chosen_clean) - _total_scm_comment_chars(rejected_clean)
    chosen_nc = [ln.rstrip() for ln in _strip_all_scm_comments(chosen_clean).splitlines() if ln.strip()]
    rejected_nc = [ln.rstrip() for ln in _strip_all_scm_comments(rejected_clean).splitlines() if ln.strip()]
    code_diff_lines = sum(
        1 for ln in difflib.ndiff(rejected_nc, chosen_nc) if ln.startswith("+ ") or ln.startswith("- ")
    )
    stripped_chosen = _strip_scm_line_comments_and_strings(chosen_clean)
    is_dh = bool(_DEFPROTOCOL_DH_RE.search(stripped_chosen) or _HERALD_ALGEBRA_DH_RE.search(stripped_chosen))

    metrics: Dict[str, Any] = {
        "herald_identical": herald_identical,
        "comment_delta_chars": comment_delta_chars,
        "code_diff_lines": code_diff_lines,
        "is_dh": is_dh,
        "cpsa4pp_canonicalized": cpsa4pp_canonicalized,
    }
    hygiene_logger.debug(
        "Normalized DPO .scm pair (protocol=%s, err_cat=%s, herald_identical=%s, "
        "comment_delta_chars=%d, code_diff_lines=%d, cpsa4pp_canonicalized=%s)",
        protocol_name or rfc_title or "unknown",
        err_cat,
        herald_identical,
        comment_delta_chars,
        code_diff_lines,
        cpsa4pp_canonicalized,
    )
    return chosen_clean, rejected_clean, metrics


def detect_repetition_loop(text: str) -> Optional[str]:
    """Detects degenerate repetition loops in generated reasoning or CPSA code:
    - 4+ nested/chained operator repetitions (e.g. `(hash (hash (hash (hash` or JSON prefix arrays)
    - 4+ consecutive identical non-trivial lines or 4+ repeated >=20-char lines
    - 4+ contiguous repetitions of any >=20-char clause
    Returns a concise diagnostic string if detected, else None.
    """
    raw = str(text or "")
    if not raw.strip():
        return None

    # 1. Nested Scheme / JSON operator loops: (hash (hash (hash (hash ...
    nested_scm = re.search(r"(\([A-Za-z0-9_-]{1,24}[ \t]+)\1{3,}", raw)
    if nested_scm:
        return f"repeated_nested_op: {nested_scm.group(1).strip()}"

    nested_json = re.search(r'(\["[A-Za-z0-9_-]{1,24}",[ \t]*)\1{3,}', raw)
    if nested_json:
        return f"repeated_nested_op: {nested_json.group(1).strip()}"

    # 2. Repeated lines (4+ consecutive lines len >= 12, or 4+ total occurrences len >= 20)
    line_counts: Dict[str, int] = {}
    prev_line = ""
    consec_count = 0
    for raw_ln in raw.splitlines():
        ln = re.sub(r"\s+", " ", raw_ln).strip()
        if not ln:
            continue
        if ln == prev_line:
            consec_count += 1
            if len(ln) >= 12 and consec_count >= 4:
                return f"repeated_consecutive_lines({consec_count}): {ln[:80]}"
        else:
            prev_line = ln
            consec_count = 1
        if len(ln) >= 20:
            line_counts[ln] = line_counts.get(ln, 0) + 1
            if line_counts[ln] >= 4:
                return f"repeated_line({line_counts[ln]}): {ln[:80]}"

    # 3. Repeated >=20-char clauses (sentence/delimiter split + O(N) contiguous period scan)
    prev_clause = ""
    clause_consec = 0
    for raw_clause in re.split(r"[\n.!?;]+", raw):
        clause = re.sub(r"\s+", " ", raw_clause).strip()
        if len(clause) < 20:
            prev_clause = ""
            clause_consec = 0
            continue
        if clause == prev_clause:
            clause_consec += 1
            if clause_consec >= 4:
                return f"repeated_clause({clause_consec}): {clause[:80]}"
        else:
            prev_clause = clause
            clause_consec = 1

    norm = re.sub(r"\s+", " ", raw).strip()
    if len(norm) >= 80:
        scan_text = norm[:200_000]
        k = 20
        positions: Dict[str, List[int]] = {}
        for idx in range(0, len(scan_text) - k + 1):
            kmer = scan_text[idx : idx + k]
            pos_list = positions.get(kmer)
            if pos_list is None:
                positions[kmer] = [idx]
            else:
                pos_list.append(idx)
                if len(pos_list) >= 4:
                    p0, p1, p2, p3 = pos_list[-4], pos_list[-3], pos_list[-2], pos_list[-1]
                    period = p1 - p0
                    if period >= 20 and (p2 - p1) == period and (p3 - p2) == period:
                        chunk = scan_text[p0:p1].rstrip()
                        if len(chunk) >= 20:
                            c_len = len(chunk)
                            if (
                                scan_text[p1 : p1 + c_len] == chunk
                                and scan_text[p2 : p2 + c_len] == chunk
                                and scan_text[p3 : p3 + c_len] == chunk
                            ):
                                return f"repeated_clause(4+): {chunk[:80]}"

    return None


def _extract_target_identifiers(target_text: str, target_format: str = "scm") -> Set[str]:
    """Extracts protocol/role/variable identifiers from a `.scm` or JSON-IR specification,
    excluding CPSA keywords, sorts, operators, and JSON schema field names.
    """
    fmt = _normalize_target_format(target_format)
    text = (target_text or "").strip()
    if not text:
        return set()

    ident_re = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")

    if fmt == "json":
        ids: Set[str] = set()
        _prose_keys = frozenset({"description", "rfc_field", "herald_comment", "comment", "herald_options"})

        def _walk_json(node: Any) -> None:
            if isinstance(node, dict):
                for k, v in node.items():
                    if k in _prose_keys:
                        continue
                    if k == "variable_bindings" and isinstance(v, dict):
                        for bk, bv in v.items():
                            for tok in ident_re.findall(str(bk)):
                                if tok.lower() not in _CPSA_KEYWORDS_AND_SCHEMA_KEYS:
                                    ids.add(tok)
                            _walk_json(bv)
                    else:
                        _walk_json(v)
            elif isinstance(node, list):
                for item in node:
                    _walk_json(item)
            elif isinstance(node, str):
                # Skip quoted tag literals like '"TAG"' unless they look like identifiers? Extract cleanly
                stripped = node.strip()
                if stripped.startswith('"') and stripped.endswith('"'):
                    return
                for tok in ident_re.findall(stripped):
                    if tok.lower() not in _CPSA_KEYWORDS_AND_SCHEMA_KEYS:
                        ids.add(tok)

        try:
            _walk_json(json.loads(text))
            return ids
        except Exception:
            pass

    body = _strip_all_scm_comments(_strip_archival_scm_headers(text))
    herald_span = _extract_herald_form(body)
    if herald_span is not None:
        body = body[: herald_span[0]] + " " + body[herald_span[1] :]
    code_only = _strip_scm_line_comments_and_strings(body)
    return {
        tok
        for tok in ident_re.findall(code_only)
        if tok.lower() not in _CPSA_KEYWORDS_AND_SCHEMA_KEYS
    }


def audit_think_for_dpo_leakage(
    thinking_block: str,
    chosen_target: str,
    rejected_target: str,
    target_format: str = "scm",
) -> Dict[str, Any]:
    """Audits a `<think>` block against `(chosen_target, rejected_target)` for identifier leakage
    bias toward the chosen completion, verbosity/token budget, and repetition loops.
    """
    raw_think = str(thinking_block or "")
    inner = re.sub(r"^\s*<think>\s*", "", raw_think, flags=re.IGNORECASE)
    inner = re.sub(r"\s*</think>\s*$", "", inner, flags=re.IGNORECASE)
    think_char_count = len(inner)
    think_est_tokens = think_char_count // 4

    chosen_ids = _extract_target_identifiers(chosen_target, target_format=target_format)
    rejected_ids = _extract_target_identifiers(rejected_target, target_format=target_format)
    chosen_only_ids = chosen_ids - rejected_ids
    rejected_only_ids = rejected_ids - chosen_ids

    think_tokens = set(re.findall(r"[A-Za-z][A-Za-z0-9_-]*", inner))
    code_single_chars: Set[str] = set()
    for m in re.finditer(r"`([A-Za-z])`|\"([A-Za-z])\"|(?:\(|,\s*|\[)([A-Za-z])(?:\s|\)|,|\])", inner):
        ch = m.group(1) or m.group(2) or m.group(3)
        if ch:
            code_single_chars.add(ch)

    def _present_in_think(ident: str) -> bool:
        if len(ident) >= 2:
            return ident in think_tokens
        return ident in code_single_chars

    chosen_only_id_hits = sum(1 for ident in chosen_only_ids if _present_in_think(ident))
    rejected_only_id_hits = sum(1 for ident in rejected_only_ids if _present_in_think(ident))

    return {
        "think_char_count": think_char_count,
        "think_est_tokens": think_est_tokens,
        "chosen_only_id_hits": chosen_only_id_hits,
        "rejected_only_id_hits": rejected_only_id_hits,
        "think_chosen_bias": chosen_only_id_hits - rejected_only_id_hits,
        "repetition_loop": detect_repetition_loop(inner),
    }


def _clean_herald_comment(
    raw_herald: Optional[str],
    rfc_title: str = "",
    protocol_name: str = "",
    replace_with_title: bool = True,
) -> Optional[str]:
    """Handles pipeline repair-log text in `herald_comment` / `(herald ...)` while preserving
    any clean natural protocol title untouched.

    When `replace_with_title=True` (required for `.scm` `(herald "...")` syntax), dirty repair logs
    are replaced with a clean protocol title. When `replace_with_title=False` (JSON IR), dirty repair
    logs are dropped (`None`) so the IR compiler emits its clean default title and DPO pairs never
    diverge on repair-only herald strings.
    """
    if raw_herald is None:
        return None
    text = str(raw_herald).strip()
    if not text:
        return None
    if _HERALD_REPAIR_REGEX.search(text) or _REPAIR_META_COMMENT_RE.search(text):
        if not replace_with_title:
            return None
        base_label = _clean_rfc_title(rfc_title) if rfc_title else ""
        if not base_label or base_label == "Unknown Protocol":
            base_label = (protocol_name or "Protocol").strip()
        base_label = re.sub(r'[\r\n"]+', " ", base_label)
        base_label = re.sub(r"\s+", " ", base_label).strip()
        if len(base_label) > 110:
            base_label = base_label[:107].rstrip() + "..."
        return f"{base_label} Protocol Verification Suite"
    return text


def _clean_scm_herald_repair_logs(
    scm_text: str,
    rfc_title: str = "",
    protocol_name: str = "",
) -> str:
    """Replaces pipeline repair-log text inside `(herald \"...\" ...)` using a Scheme string parser
    while preserving clean natural herald titles and any `(algebra ...)` / search options untouched.
    """
    text = str(scm_text or "")
    m = re.search(r'\(herald\s+"', text)
    if not m:
        return text
    q_start = m.end() - 1
    i = q_start + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == '"':
            break
        i += 1
    if i < n and text[i] == '"':
        raw_title = text[q_start + 1 : i]
        cleaned_title = _clean_herald_comment(raw_title, rfc_title=rfc_title, protocol_name=protocol_name)
        if cleaned_title and cleaned_title != raw_title:
            safe_title = cleaned_title.replace("\\", "/").replace('"', "'")
            return text[: q_start + 1] + safe_title + text[i:]
    return text


def compute_spec_body_sha256(target_text: str, target_format: str = "scm") -> str:
    """Computes a herald-invariant SHA-256 digest of the protocol body (excluding herald title text)
    so exact protocol repeats can be detected across models regardless of each model's herald string.
    """
    fmt = _normalize_target_format(target_format)
    text = (target_text or "").strip()
    if not text:
        return ""
    if fmt == "json":
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                body_obj = {k: v for k, v in obj.items() if k != "herald_comment"}
                canonical = json.dumps(body_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        except Exception:
            pass
        canonical = re.sub(r"\s+", " ", text)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    # For .scm, strip archival headers and mask only the quoted title inside `(herald "..." ...)`
    body = _strip_archival_scm_headers(text)
    m = re.search(r'\(herald\s+"', body)
    if m:
        q_start = m.end() - 1
        i = q_start + 1
        n = len(body)
        while i < n:
            ch = body[i]
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                break
            i += 1
        if i < n and body[i] == '"':
            body = body[: q_start + 1] + body[i:]
    canonical = re.sub(r"\s+", " ", body).strip()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _strip_empty_and_gatekeeper_fields(obj: Any, is_top_level: bool = False) -> Any:
    """Fallback normalizer matching `model_dump(exclude_none=True, exclude_defaults=True)` when
    an invalid `rejected_ast` cannot pass strict Pydantic validation.
    """
    if isinstance(obj, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            if is_top_level and k in _STAGE2_GATEKEEPER_KEYS:
                continue
            if v is None:
                continue
            sub = _strip_empty_and_gatekeeper_fields(v, is_top_level=False)
            if sub in ([], {}) and k not in ("roles", "skeletons", "variables", "trace", "strands"):
                continue
            cleaned[k] = sub
        return cleaned
    if isinstance(obj, list):
        return [_strip_empty_and_gatekeeper_fields(item, is_top_level=False) for item in obj]
    return obj


def _serialize_protocol_ast_json(
    ast_obj: Any,
    validate: bool = True,
    rfc_title: str = "",
    protocol_name: str = "",
    for_dpo: bool = False,
) -> str:
    """Serializes a CPSAProtocolSpecification dict into compact, clean pretty-printed JSON
    (`exclude_none=True, exclude_defaults=True`, keeping `message_algebra`, executable `herald_options`,
    and `send`/`recv` `channel` explicit, stripping Stage-3 repair logs from `herald_comment` and
    role/skeleton `comment` fields). When `for_dpo=True`, strips non-functional prose fields
    (`comment`, `description`, `rfc_field`) symmetrically so DPO pairs never diverge on verbosity,
    while ALWAYS keeping executable `herald_options` intact.
    """
    if not isinstance(ast_obj, dict) or not ast_obj:
        return ""
    work = _strip_repair_meta_comments_ast(ast_obj)
    if "herald_comment" in work:
        cleaned_herald = _clean_herald_comment(
            work.get("herald_comment"),
            rfc_title=rfc_title,
            protocol_name=protocol_name or str(work.get("protocol_name") or ""),
            replace_with_title=False,
        )
        if cleaned_herald is None:
            work.pop("herald_comment", None)
        else:
            work["herald_comment"] = cleaned_herald

    payload: Dict[str, Any]
    if validate:
        try:
            validated = CPSAProtocolSpecification.model_validate(work)
            payload = validated.model_dump(exclude_none=True, exclude_defaults=True)
            # Keep message_algebra explicit for both basic and diffie-hellman protocols
            payload["message_algebra"] = validated.message_algebra
            # Keep channel explicit on send/recv trace events even when it matches default "ch"
            for raw_role, out_role in zip(validated.roles, payload.get("roles", [])):
                for raw_ev, out_ev in zip(raw_role.trace, out_role.get("trace", [])):
                    if raw_ev.direction in ("send", "recv") and raw_ev.channel:
                        out_ev["channel"] = raw_ev.channel
        except Exception as exc:
            logger.debug("Using fallback normalized AST dict after CPSAProtocolSpecification validation error: %s", exc)
            payload = _strip_empty_and_gatekeeper_fields(work, is_top_level=True)
    else:
        payload = _strip_empty_and_gatekeeper_fields(work, is_top_level=True)
    if for_dpo:
        # Strip non-functional prose fields (`comment`, `description`, `rfc_field`) so DPO pairs
        # have 0 prose/comment length delta while keeping `herald_comment` and `herald_options` intact.
        def _strip_prose_keep_herald(node: Any) -> Any:
            if isinstance(node, dict):
                return {
                    k: _strip_prose_keep_herald(v)
                    for k, v in node.items()
                    if k not in ("comment", "description", "rfc_field")
                }
            if isinstance(node, list):
                return [_strip_prose_keep_herald(item) for item in node]
            return node

        payload = _strip_prose_keep_herald(payload)
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _artifact_filenames(stem: str, target_format: str, in_place: bool) -> Dict[str, str]:
    """Resolves per-protocol and consolidated filenames for `scm` vs `json` target modes.

    In-place JSON mode uses suffixed filenames (`<stem>_think_json.json`, `sft_train_json.jsonl`,
    `dpo_pairs_json.jsonl`) so existing `.scm` artifacts are never clobbered. Dedicated bundle
    directories (`--bundle-dir` / `--output-name`) use clean standard filenames tagged with
    `target_format="json"`.
    """
    fmt = _normalize_target_format(target_format)
    if fmt == "json" and in_place:
        return {
            "think": f"{stem}_think_json.json",
            "train": f"{stem}_json_train.txt",
            "sft": f"{stem}_json_sft.jsonl",
            "spec_json": f"{stem}_spec.json",
            "consolidated_sft": "sft_train_json.jsonl",
            "consolidated_dpo": "dpo_pairs_json.jsonl",
        }
    return {
        "think": f"{stem}_think.json",
        "train": f"{stem}_train.txt",
        "sft": f"{stem}_sft.jsonl",
        "spec_json": f"{stem}_spec.json",
        "consolidated_sft": "sft_train.jsonl",
        "consolidated_dpo": "dpo_pairs.jsonl",
    }


def _clean_compiler_diagnostic(diag: Optional[str], fallback: str = "compiler diagnostic") -> str:
    """Extracts the first meaningful line of a compiler diagnostic and strips absolute host paths."""
    if not diag:
        return fallback
    first_line = next((ln.strip() for ln in str(diag).splitlines() if ln.strip()), "")
    if not first_line:
        return fallback
    cleaned = re.sub(r"^/[^\s:]+?\.(?:scm|txt|lsp|json)(?::\d+)*:\s*", "", first_line).strip()
    cleaned = re.sub(r"^:\d+:\d+:\s*", "", cleaned).strip()
    return cleaned or fallback


def _humanize_compiler_diagnostic(diag: Optional[str], fallback: str = "CPSA invariant violation") -> str:
    """Translates raw MITRE CPSA Haskell stderr strings (e.g. `[G (fromList [(Id (10,"x"),(Expt,1))])]`,
    `mkVar:`, `Id (9,"y")`) into clean, human-readable CPSA domain descriptions free of compiler internals.
    """
    cleaned = _clean_compiler_diagnostic(diag, fallback=fallback)
    # Extract any variable names referenced inside Haskell `[G (fromList [(Id (10,"var"),...)])]` before stripping
    g_vars = re.findall(r'Id\s*\(\d+,\s*"([^"]+)"\)', cleaned)
    cleaned = re.sub(r"\[G\s*\(fromList\s*\[.*?\]\)\]\s*", "", cleaned)
    cleaned = re.sub(r'Id\s*\(\d+,\s*"([^"]+)"\)', r"`\1`", cleaned)
    cleaned = re.sub(r"\bmkVar:\s*", "", cleaned)
    cleaned = re.sub(r"\bcpsa4\s+-l\s+\d+\b", "cpsa4", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if g_vars and not any(v in cleaned for v in g_vars):
        cleaned = f"{cleaned} (for {', '.join(f'`{v}`' for v in dict.fromkeys(g_vars))})"
    return cleaned or fallback


def _sanitize_hindsight_leakage(text: str) -> str:
    """Removes any accidental references to pre-supplied AST/JSON/trajectory artifacts or raw Haskell compiler dumps."""
    banned_patterns = [
        (
            r"(?i)\bin the (?:provided|given|supplied|target|verified) "
            r"(?:final_ast|initial_ast|final_scm|initial_scm|ast|scm|trajectory|scaffold|"
            r"json(?:\s+ir)?|cpsaprotocolspecification(?:\s+json(?:\s+ir)?)?)\b",
            "in our CPSA model",
        ),
        (
            r"(?i)\blooking at the (?:provided|given|supplied|target|verified) "
            r"(?:final_ast|initial_ast|final_scm|initial_scm|ast|scm|code|solution|"
            r"json(?:\s+ir)?|cpsaprotocolspecification(?:\s+json(?:\s+ir)?)?)\b",
            "analyzing the protocol structure",
        ),
        (
            r"(?i)\b(?:matches|matching|follow|following|replicate|replicating)\s+the\s+"
            r"(?:target|provided|given|supplied|verified)\s+"
            r"(?:json(?:\s+ir)?|ast|\.?scm|cpsaprotocolspecification(?:\s+json(?:\s+ir)?)?)\b",
            "consistent with our CPSA specification",
        ),
        (
            r"(?i)\b(?:target|ground-truth|reference|provided|given|supplied)\s+"
            r"(?:scaffold|json\s+ir|cpsaprotocolspecification\s+json(?:\s+ir)?)\b",
            "CPSA specification",
        ),
        (r"(?i)\bthe\s+(?:provided|given|supplied|target)\s+json\b", "our JSON specification"),
        (r"(?i)\baccording to the trajectory metadata\b", "by CPSA's strand-space semantics"),
        (r"(?i)\bthe compiler backtracking history (?:indicates|shows) that\b", "Wait, let me verify CPSA's compiler invariants:"),
        (r"(?i)\bthe preskeleton verdicts confirm that\b", "To verify our security goals in CPSA,"),
        (r"\[G\s*\(fromList\s*\[.*?\]\)\]\s*", ""),
        (r'Id\s*\(\d+,\s*"([^"]+)"\)', r"`\1`"),
        (r"\bmkVar:\s*", ""),
        (r"\bcpsa4\s+-l\s+\d+\b", "cpsa4"),
    ]
    cleaned = text.strip()
    for pat, repl in banned_patterns:
        cleaned = re.sub(pat, repl, cleaned)
    # Strip any outer <think> or </think> tags if the model included them inside full_thinking_monologue
    cleaned = re.sub(r"^\s*<think>\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*</think>\s*$", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def _compose_comprehensive_monologue(
    steps: SynthesizedReasoningSteps,
    target_format: str = "scm",
) -> str:
    """Ensures full_thinking_monologue preserves complete variable mappings, sorts, and literal
    protocol terms (`(send ...)`/`(recv ...)` in scm mode, or JSON-IR fields/prefix arrays in json mode)
    without degrading into a paraphrased summary.
    """
    fmt = _normalize_target_format(target_format)
    parts = [
        steps.step1_protocol_and_algebra.strip(),
        steps.step2_principals_and_variables.strip(),
        steps.step3_message_flow_and_terms.strip(),
        steps.step4_compiler_backtracking_and_invariants.strip(),
        steps.step5_preskeleton_verdicts_and_goals.strip(),
    ]
    steps_sum = sum(len(p) for p in parts)
    monologue = steps.full_thinking_monologue.strip()
    if fmt == "json":
        has_json_ir = any(
            tok in monologue
            for tok in ('["enc"', '["cat"', '["exp"', '["hash"', '"message_term"', '"variables"', '"skeletons"', "message_algebra", "unique_originating", "non_originating")
        )
        step3_has_trace = any(tok in steps.step3_message_flow_and_terms for tok in ('"send"', '"recv"', "message_term"))
        mono_has_trace = any(tok in monologue for tok in ('"send"', '"recv"', '"load"', "message_term", "trace"))
        mono_has_lisp = bool(_RAW_LISP_LEAK_RE.search(monologue))
        joined_parts = "\n\n".join(p for p in parts if p)
        parts_have_lisp = bool(_RAW_LISP_LEAK_RE.search(joined_parts))
        if mono_has_lisp:
            logger.warning("Detected raw Lisp S-expression leakage inside JSON-mode <think> monologue.")
            if not parts_have_lisp and joined_parts:
                return joined_parts
        if has_json_ir and (mono_has_trace or not step3_has_trace) and len(monologue) >= max(300, int(0.55 * steps_sum)):
            return monologue
        return joined_parts

    has_sexpr = any(
        tok in monologue
        for tok in ("(cat", "(enc", "(exp", "(hash", "(send", "(recv", "(vars", "(defrole")
    )
    step3_has_trace = "(send " in steps.step3_message_flow_and_terms or "(recv " in steps.step3_message_flow_and_terms
    mono_has_trace = "(send " in monologue or "(recv " in monologue or "(load " in monologue
    if has_sexpr and (mono_has_trace or not step3_has_trace) and len(monologue) >= max(300, int(0.55 * steps_sum)):
        return monologue
    return "\n\n".join(p for p in parts if p)


def _parse_think_synthesizer_json(raw_content: Optional[str]) -> Any:
    """Safely parses JSON output from `<think>` synthesis LLMs without truncating when JSON
    string fields themselves mention `<think>` or `</think>`.

    Only strips a leading `<think>...</think>` prefix if the model emitted native reasoning
    BEFORE the opening `{` (e.g., DeepSeek R1/V4 native reasoning preambles).
    """
    text = (raw_content or "").strip()
    if not text:
        return {}

    # Strip leading native <think>...</think> block ONLY if it precedes the JSON object
    if text.lower().startswith("<think>"):
        stripped_lead = re.sub(
            r"\A\s*<think>.*?</think>\s*",
            "",
            text,
            count=1,
            flags=re.DOTALL | re.IGNORECASE,
        ).strip()
        if stripped_lead:
            text = stripped_lead
        else:
            brace_idx = text.find("{")
            if brace_idx != -1:
                text = text[brace_idx:].strip()

    # Strip outer markdown ```json ... ``` fences if present
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()

    try:
        return _unwrap_schema_envelope(json.loads(text))
    except Exception:
        first_brace = text.find("{")
        last_brace = text.rfind("}")
        if first_brace != -1 and last_brace > first_brace:
            candidate = text[first_brace : last_brace + 1]
            try:
                return _unwrap_schema_envelope(json.loads(candidate))
            except Exception:
                return _unwrap_schema_envelope(json_repair.loads(candidate))
        return _unwrap_schema_envelope(json_repair.loads(text))
