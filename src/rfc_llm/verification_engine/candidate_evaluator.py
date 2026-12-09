"""Reusable CPSA 4.4.9 Candidate Extraction, AST Checking, and Formal Verification Evaluator.

Provides strict, leak-free evaluation of raw LLM candidate outputs (both Scheme `.scm`
and `CPSAProtocolSpecification` JSON) with:
- Strict `<think>...</think>` separation (never scanning inside unclosed `<think>` blocks)
- Markdown fence and trailing-prose stripping over balanced outer forms
- Degenerate greedy repetition-loop detection
- Comment/string-aware Scheme AST & cryptographic primitive verification
- End-to-end `cpsa4roletran` + MITRE `cpsa4` execution and formal shapes/security grading
  that strictly counts realized shapes on `participant_pov` skeletons (never counting
  `SECRECY_LEAKED_SHAPE_FOUND` listener leaks as passing authentication shapes).
"""

import contextlib
import json
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterator, List, Literal, Optional, Set, Tuple

from pydantic import BaseModel, Field

from rfc_llm.code_generation.cpsa_scheme_emitter import (
    CPSAJsonCompilationError,
    emit_cpsa_scheme,
)
from rfc_llm.intermediate_representation.cpsa_grammar import CPSA_TOP_LEVEL_KEYWORDS
from rfc_llm.intermediate_representation.protocol_syntax_tree import CPSAProtocolSpecification
from rfc_llm.verification_engine.mitre_build_orchestrator import (
    CPSABuildError,
    execute_mitre_make_build,
)
from rfc_llm.verification_engine.roletran_executability_gate import (
    _strip_scm_comments_and_strings,
    verify_role_executability,
)
from rfc_llm.verification_engine.trajectory_metadata_exporter import (
    analyze_shapes_txt,
    compute_security_findings,
    split_top_level_sexprs,
)

__all__ = [
    "CandidateExtractionResult",
    "CandidateEvaluationResult",
    "extract_think_and_candidate",
    "detect_repetition_loop",
    "check_scm_cryptographic_primitives",
    "check_scm_non_trivial_ast",
    "evaluate_cpsa_candidate",
]

_THINK_OPEN_RE = re.compile(r"<think>", flags=re.IGNORECASE)
_THINK_CLOSE_RE = re.compile(r"</think>", flags=re.IGNORECASE)
_FENCE_BLOCK_RE = re.compile(r"```([a-zA-Z0-9_+-]*)[ \t]*\r?\n(.*?)```", flags=re.DOTALL)
_UNCLOSED_FENCE_RE = re.compile(r"```[a-zA-Z0-9_+-]*[ \t]*\r?\n", flags=re.DOTALL)

_SCM_TOP_LEVEL_HEADS: Set[str] = set(CPSA_TOP_LEVEL_KEYWORDS) | {"include"}
_SCM_CRYPTO_OP_RE = re.compile(
    r"\(\s*(?:enc|hash|exp|gen|mul|rec|ltk|pubk|privk|invk|bltk)\b"
)
_NESTED_SCM_OP_LOOP_RE = re.compile(
    r"\(\s*([a-zA-Z][a-zA-Z0-9_-]*)(?:\s+\(\s*\1){3,}\b"
)
_NESTED_JSON_OP_LOOP_RE = re.compile(
    r'\[\s*"([a-zA-Z][a-zA-Z0-9_-]*)"\s*(?:,\s*\[\s*"\1"\s*){3,}'
)


class CandidateExtractionResult(BaseModel):
    """Structured result of separating `<think>...</think>` reasoning from a candidate output."""

    target_format: Literal["scm", "json"] = Field(default="scm")
    think_opened: bool = Field(default=False)
    think_closed: bool = Field(default=False)
    think_text: str = Field(default="")
    candidate_text: str = Field(default="")
    extraction_error: Optional[str] = Field(default=None)
    had_markdown_fence: bool = Field(default=False)
    stripped_trailing_prose: bool = Field(default=False)


class CandidateEvaluationResult(BaseModel):
    """Complete verification telemetry for a single CPSA candidate output."""

    target_format: Literal["scm", "json"] = Field(default="scm")
    think_opened: bool = Field(default=False)
    think_closed: bool = Field(default=False)
    think_text: str = Field(default="")
    candidate_text: str = Field(default="")
    scm_text: str = Field(default="")
    extraction_error: Optional[str] = Field(default=None)
    had_markdown_fence: bool = Field(default=False)
    stripped_trailing_prose: bool = Field(default=False)
    repetition_loop_detected: bool = Field(default=False)
    repetition_diagnostic: Optional[str] = Field(default=None)
    json_schema_valid: Optional[bool] = Field(default=None)
    ast_non_trivial: bool = Field(default=False)
    ast_check: Dict[str, Any] = Field(default_factory=dict)
    has_crypto_primitives: bool = Field(default=False)
    roletran_passed: bool = Field(default=False)
    roletran_validator: Optional[str] = Field(default=None)
    roletran_error: Optional[str] = Field(default=None)
    build_successful: bool = Field(default=False)
    cpsa4_passed: bool = Field(default=False)
    cpsa4_error: Optional[str] = Field(default=None)
    auth_realized_shapes: int = Field(default=0)
    total_realized_shapes: int = Field(default=0)
    secrecy_status: str = Field(default="NOT_EVALUATED")
    proved_secrecy_listeners: int = Field(default=0)
    leaked_secrecy_listeners: int = Field(default=0)
    verified_pass: bool = Field(default=False)
    strict_crypto_pass: bool = Field(default=False)
    failure_stage: Optional[str] = Field(default=None)
    error_message: Optional[str] = Field(default=None)
    shapes_analysis: Dict[str, Any] = Field(default_factory=dict)
    security_findings: Dict[str, Any] = Field(default_factory=dict)


def _scan_scm_top_level_spans(text: str) -> Tuple[List[Tuple[int, int, str]], bool, bool]:
    """Scans top-level Scheme S-expression spans while honoring `;` comments and `\"...\"` strings.

    Returns:
        (spans, has_unbalanced_parens, has_unclosed_string)
        where each span is `(start_idx, end_idx_exclusive, head_symbol)`.
    """
    spans: List[Tuple[int, int, str]] = []
    depth = 0
    in_comment = False
    in_string = False
    escape = False
    start_idx: Optional[int] = None
    unbalanced = False

    for idx, ch in enumerate(text):
        if in_comment:
            if ch == "\n":
                in_comment = False
            continue

        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue

        if ch == ";":
            in_comment = True
            continue
        if ch == '"':
            in_string = True
            continue

        if ch == "(":
            if depth == 0:
                start_idx = idx
            depth += 1
        elif ch == ")":
            if depth == 0:
                unbalanced = True
            else:
                depth -= 1
                if depth == 0 and start_idx is not None:
                    form_text = text[start_idx : idx + 1]
                    head_m = re.match(r"^\(\s*([^\s\(\)\";]+)", form_text)
                    head_sym = head_m.group(1) if head_m else ""
                    spans.append((start_idx, idx + 1, head_sym))
                    start_idx = None

    if depth != 0:
        unbalanced = True
    return spans, unbalanced, in_string


def _trim_scm_leading_and_trailing_prose(text: str) -> Tuple[str, bool]:
    """Trims leading/trailing prose outside balanced CPSA top-level S-expressions.

    Preserves truncated/unbalanced CPSA forms intact so downstream AST checks
    report `parens_balanced=False` rather than silently discarding a truncated tail.
    """
    cleaned = text.strip()
    if not cleaned:
        return "", False

    stripped_trailing = False

    # Strip leading non-comment prose before the first top-level CPSA keyword form
    first_form_m = re.search(
        r"\(\s*(?:herald|defprotocol|defskeleton|defmacro|defrule|defgenrule|defgoal|deflemma)\b",
        cleaned,
    )
    if first_form_m and first_form_m.start() > 0:
        prefix = cleaned[: first_form_m.start()]
        prefix_lines = prefix.splitlines()
        has_non_comment_prose = any(
            line.strip() and not line.lstrip().startswith(";") for line in prefix_lines
        )
        if has_non_comment_prose:
            # Retain any contiguous `;` comment header immediately preceding the first form
            comment_start_line = len(prefix_lines)
            for idx in range(len(prefix_lines) - 1, -1, -1):
                stripped_line = prefix_lines[idx].strip()
                if not stripped_line or stripped_line.startswith(";"):
                    comment_start_line = idx
                else:
                    break
            kept_prefix = "\n".join(prefix_lines[comment_start_line:]).lstrip()
            cleaned = (kept_prefix + "\n" if kept_prefix else "") + cleaned[first_form_m.start() :]

    spans, unbalanced, unclosed_string = _scan_scm_top_level_spans(cleaned)
    if unbalanced or unclosed_string or not spans:
        return cleaned.strip(), stripped_trailing

    valid_cpsa_spans = [sp for sp in spans if sp[2] in _SCM_TOP_LEVEL_HEADS]
    if not valid_cpsa_spans:
        return cleaned.strip(), stripped_trailing

    last_valid_end = valid_cpsa_spans[-1][1]
    tail = cleaned[last_valid_end:]
    tail_non_comment = _strip_scm_comments_and_strings(tail).strip()
    if tail_non_comment or any(
        line.strip() and not line.lstrip().startswith(";") for line in tail.splitlines()
    ):
        cleaned = cleaned[:last_valid_end].rstrip()
        stripped_trailing = True

    return cleaned.strip(), stripped_trailing


def _trim_json_outer_value(text: str) -> Tuple[str, bool]:
    """Extracts the balanced outer JSON object/array, stripping leading and trailing prose."""
    cleaned = text.strip()
    if not cleaned:
        return "", False

    brace_idx = cleaned.find("{")
    bracket_idx = cleaned.find("[")
    if brace_idx == -1 and bracket_idx == -1:
        return cleaned, False

    if brace_idx != -1 and (bracket_idx == -1 or brace_idx < bracket_idx):
        start_idx = brace_idx
    else:
        start_idx = bracket_idx

    decoder = json.JSONDecoder()
    try:
        _, end_idx = decoder.raw_decode(cleaned, start_idx)
    except json.JSONDecodeError:
        # Preserve malformed/truncated JSON from the opening delimiter for honest diagnostics
        return cleaned[start_idx:].strip(), False

    trailing = cleaned[end_idx:].strip()
    return cleaned[start_idx:end_idx].strip(), bool(trailing)


def _select_markdown_fence(body: str, fmt: Literal["scm", "json"]) -> Tuple[Optional[str], bool]:
    """Selects the best complete fenced code block from `body` and reports trailing prose."""
    matches = list(_FENCE_BLOCK_RE.finditer(body))
    if not matches:
        return None, False

    preferred_langs = {"scheme", "scm", "lisp", "cpsa"} if fmt == "scm" else {"json"}

    def _score(match: re.Match[str]) -> Tuple[int, int, int]:
        lang = (match.group(1) or "").strip().lower()
        content = match.group(2).strip()
        if fmt == "scm":
            has_core = int("(defprotocol" in content or "(herald" in content)
        else:
            has_core = int(content.startswith("{") and ("protocol_name" in content or "roles" in content))
        lang_ok = int(lang in preferred_langs)
        return (has_core, lang_ok, len(content))

    best = max(matches, key=_score)
    trailing_after_fence = body[best.end() :].strip()
    return best.group(2).strip(), bool(trailing_after_fence)


def extract_think_and_candidate(
    raw_output: str,
    target_format: str = "scm",
) -> CandidateExtractionResult:
    """Separates `<think>...</think>` reasoning from the final candidate output.

    CRITICAL INVARIANT: If `<think>` is opened without a matching closing `</think>`,
    this function NEVER falls back to scanning inside `<think>` for `(herald`,
    `(defprotocol`, or `{`; it immediately returns `extraction_error="unclosed_think_truncation"`.
    """
    fmt_raw = (target_format or "scm").strip().lower()
    if fmt_raw not in ("scm", "json"):
        raise ValueError(f"Unsupported target_format {target_format!r}; expected 'scm' or 'json'.")
    fmt: Literal["scm", "json"] = "scm" if fmt_raw == "scm" else "json"

    if not raw_output or not raw_output.strip():
        return CandidateExtractionResult(
            target_format=fmt,
            extraction_error="empty_output",
        )

    open_matches = list(_THINK_OPEN_RE.finditer(raw_output))
    close_matches = list(_THINK_CLOSE_RE.finditer(raw_output))

    think_opened = False
    think_closed = False
    think_text = ""

    if open_matches:
        think_opened = True
        last_open = open_matches[-1]
        last_close = close_matches[-1] if close_matches else None
        if last_close is None or last_close.start() < last_open.end():
            return CandidateExtractionResult(
                target_format=fmt,
                think_opened=True,
                think_closed=False,
                think_text=raw_output[open_matches[0].end() :].strip(),
                candidate_text="",
                extraction_error="unclosed_think_truncation",
            )
        think_closed = True
        think_text = raw_output[open_matches[0].end() : last_close.start()].strip()
        body = raw_output[last_close.end() :].strip()
    elif close_matches:
        # Handle chat templates that prime `<think>` in the prompt prefix
        think_opened = True
        think_closed = True
        last_close = close_matches[-1]
        think_text = raw_output[: last_close.start()].strip()
        body = raw_output[last_close.end() :].strip()
    else:
        body = raw_output.strip()

    if not body:
        return CandidateExtractionResult(
            target_format=fmt,
            think_opened=think_opened,
            think_closed=think_closed,
            think_text=think_text,
            candidate_text="",
            extraction_error="empty_candidate_after_think",
        )

    had_markdown_fence = False
    stripped_trailing_prose = False

    fenced_content, fence_had_trailing = _select_markdown_fence(body, fmt)
    if fenced_content is not None:
        had_markdown_fence = True
        stripped_trailing_prose = fence_had_trailing
        candidate = fenced_content
    else:
        unclosed_m = _UNCLOSED_FENCE_RE.search(body)
        if unclosed_m:
            had_markdown_fence = True
            candidate = body[unclosed_m.end() :].strip()
        else:
            candidate = body

    if fmt == "scm":
        candidate, trimmed_tail = _trim_scm_leading_and_trailing_prose(candidate)
    else:
        candidate, trimmed_tail = _trim_json_outer_value(candidate)

    stripped_trailing_prose = stripped_trailing_prose or trimmed_tail

    return CandidateExtractionResult(
        target_format=fmt,
        think_opened=think_opened,
        think_closed=think_closed,
        think_text=think_text,
        candidate_text=candidate,
        extraction_error=None if candidate else "empty_candidate",
        had_markdown_fence=had_markdown_fence,
        stripped_trailing_prose=stripped_trailing_prose,
    )


def detect_repetition_loop(text: str) -> Optional[str]:
    """Detects degenerate greedy decoding repetition loops in candidate text.

    Catches:
    1. 4+ consecutive identical non-trivial lines.
    2. 4+ nested repeated operators (e.g. `(hash (hash (hash (hash` or JSON array equivalents).
    3. 4+ consecutive repeated substrings of length >= 20 characters.
    """
    if not text:
        return None

    # 1. 4+ consecutive identical non-trivial lines
    prev_line: Optional[str] = None
    run_len = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if len(line) < 4 or not any(ch.isalnum() for ch in line):
            prev_line = None
            run_len = 0
            continue
        if line == prev_line:
            run_len += 1
            if run_len >= 4:
                return f"consecutive_identical_lines (x{run_len}): {line[:80]!r}"
        else:
            prev_line = line
            run_len = 1

    # 2. 4+ nested repeated operators
    scm_op_m = _NESTED_SCM_OP_LOOP_RE.search(text)
    if scm_op_m:
        return f"nested_repeated_operator: ({scm_op_m.group(1)} ...) x4+"

    json_op_m = _NESTED_JSON_OP_LOOP_RE.search(text)
    if json_op_m:
        return f'nested_repeated_operator: ["{json_op_m.group(1)}", ...] x4+'

    # 3. 4+ consecutive repeated substrings of length >= 20 chars (linear-time anchored scan)
    min_len = 20
    repeats_required = 4
    probe_len = 10
    step = 10
    max_period = 4000
    n = len(text)
    if n >= min_len * repeats_required:
        for i in range(0, n - min_len * repeats_required + 1, step):
            probe = text[i : i + probe_len]
            if not any(ch.isalnum() for ch in probe):
                continue
            window_end = min(n, i + max_period)
            j = text.find(probe, i + min_len, window_end)
            while j != -1:
                period = j - i
                # Walk backwards up to `step` chars to align with the true start of the repeat
                start = i
                back_limit = max(0, i - step)
                while start > back_limit and text[start - 1] == text[start - 1 + period]:
                    start -= 1
                end_4 = start + period * repeats_required
                if end_4 <= n and text[start : start + period * (repeats_required - 1)] == text[
                    start + period : end_4
                ]:
                    unit = text[start : start + period]
                    if len(set(unit.strip())) >= 3 and any(ch.isalnum() for ch in unit):
                        preview = " ".join(unit.split())[:80]
                        return f"repeated_substring_loop (len={period}, x4+): {preview!r}"
                j = text.find(probe, j + 1, window_end)

    return None


def _extract_clause_atoms(clause_block: str) -> List[str]:
    """Extracts atomic identifiers from a flat clause like `(conf ch1 ch2)` or `(auth ch)`."""
    inner = clause_block.strip()
    if inner.startswith("(") and inner.endswith(")"):
        inner = inner[1:-1].strip()
    tokens = inner.split()
    return [tok for tok in tokens[1:] if tok and not tok.startswith("(") and not tok.endswith(")")]


def _extract_trace_channels(trace_block: str) -> Set[str]:
    """Extracts channel identifiers referenced by `(send <ch> <msg>)` or `(recv <ch> <msg>)` events."""
    channels: Set[str] = set()
    stripped = trace_block.strip()
    inner = stripped[1:-1] if stripped.startswith("(") and stripped.endswith(")") else stripped
    for event_block in split_top_level_sexprs(inner):
        ev_inner = event_block[1:-1].strip()
        if not re.match(r"^(?:send|recv)\b", ev_inner):
            continue
        rest = re.sub(r"^(?:send|recv)\s+", "", ev_inner, count=1).strip()
        if not rest or rest.startswith("("):
            continue
        # Two-argument form `(send ch term)` has a channel atom followed by a term
        parts = rest.split(None, 1)
        if len(parts) == 2 and parts[1].strip():
            channels.add(parts[0].strip())
    return channels


def check_scm_cryptographic_primitives(scm_text: str) -> bool:
    """Returns True iff `(trace ...)` bodies use real CPSA crypto ops or declared `auth`/`conf` channels.

    Ignores `;...` comments, `"..."` string literals, unused variable sorts (`skey`/`akey`),
    and unused `(non-orig ...)` declarations outside role traces.
    """
    code_only = _strip_scm_comments_and_strings(scm_text)
    top_blocks = split_top_level_sexprs(code_only)

    role_blocks: List[str] = []
    skeleton_blocks: List[str] = []
    loose_traces: List[str] = []

    for block in top_blocks:
        if re.match(r"^\(\s*defprotocol\b", block):
            inner = block[1:-1]
            for child in split_top_level_sexprs(inner):
                if re.match(r"^\(\s*defrole\b", child):
                    role_blocks.append(child)
        elif re.match(r"^\(\s*defrole\b", block):
            role_blocks.append(block)
        elif re.match(r"^\(\s*defskeleton\b", block):
            skeleton_blocks.append(block)
        elif re.match(r"^\(\s*trace\b", block):
            loose_traces.append(block)

    role_trace_channels: Dict[str, Set[str]] = {}
    all_trace_channels: Set[str] = set()

    for role_block in role_blocks:
        role_name_m = re.match(r"^\(\s*defrole\s+([^\s\(\)]+)", role_block)
        role_name = role_name_m.group(1) if role_name_m else ""
        role_inner = role_block[1:-1]
        role_secure_channels: Set[str] = set()
        this_role_traces: List[str] = []

        for child in split_top_level_sexprs(role_inner):
            if re.match(r"^\(\s*trace\b", child):
                this_role_traces.append(child)
            elif re.match(r"^\(\s*(?:conf|auth)\b", child):
                role_secure_channels.update(_extract_clause_atoms(child))

        this_role_channels: Set[str] = set()
        for trace_block in this_role_traces:
            if _SCM_CRYPTO_OP_RE.search(trace_block):
                return True
            chans = _extract_trace_channels(trace_block)
            this_role_channels.update(chans)
            all_trace_channels.update(chans)

        if role_secure_channels & this_role_channels:
            return True
        if role_name:
            role_trace_channels[role_name] = this_role_channels

    for trace_block in loose_traces:
        if _SCM_CRYPTO_OP_RE.search(trace_block):
            return True

    # Also recognize skeleton-level `(conf ch)` / `(auth ch)` when bound to a role's trace channel
    for skel_block in skeleton_blocks:
        skel_inner = skel_block[1:-1]
        skel_secure_channels: Set[str] = set()
        strand_bound_channels: Set[str] = set()
        for child in split_top_level_sexprs(skel_inner):
            if re.match(r"^\(\s*(?:conf|auth)\b", child):
                skel_secure_channels.update(_extract_clause_atoms(child))
            elif re.match(r"^\(\s*defstrand(?:max)?\b", child):
                sm = re.match(r"^\(\s*defstrand(?:max)?\s+([^\s\(\)]+)(?:\s+\d+)?(.*)\)$", child, flags=re.DOTALL)
                if sm:
                    r_name = sm.group(1)
                    r_chans = role_trace_channels.get(r_name, set())
                    for mp in split_top_level_sexprs(sm.group(2) or ""):
                        parts = mp[1:-1].split()
                        if len(parts) == 2 and parts[0] in r_chans:
                            strand_bound_channels.add(parts[1])
        if skel_secure_channels & (strand_bound_channels | all_trace_channels):
            return True

    return False


def check_scm_non_trivial_ast(scm_text: str) -> Dict[str, Any]:
    """Performs structural AST checks on CPSA Scheme source (ignoring comments and strings)."""
    _, unbalanced, unclosed_string = _scan_scm_top_level_spans(scm_text)
    code_only = _strip_scm_comments_and_strings(scm_text)
    has_any_sexpr = "(" in code_only
    parens_balanced = (not unbalanced) and (not unclosed_string) and has_any_sexpr

    defprotocol_count = len(re.findall(r"\(\s*defprotocol\b", code_only))
    defrole_count = len(re.findall(r"\(\s*defrole\b", code_only))
    send_count = len(re.findall(r"\(\s*send\b", code_only))
    recv_count = len(re.findall(r"\(\s*recv\b", code_only))
    defskeleton_count = len(re.findall(r"\(\s*defskeleton\b", code_only))

    top_blocks = split_top_level_sexprs(code_only)
    has_herald = any(bool(re.match(r"^\(\s*herald\b", b)) for b in top_blocks)
    has_dh_protocol = bool(re.search(r"\(\s*defprotocol\s+\S+\s+diffie-hellman\b", code_only))
    has_dh_herald = any(
        bool(re.match(r"^\(\s*herald\b", b))
        and bool(re.search(r"\(\s*algebra\s+diffie-hellman\s*\)", b))
        for b in top_blocks
    )
    has_crypto_primitives = check_scm_cryptographic_primitives(scm_text)

    issues: List[str] = []
    if not parens_balanced:
        issues.append("unbalanced_parentheses" if not unclosed_string else "unclosed_string_literal")
    if defprotocol_count < 1:
        issues.append("missing_defprotocol")
    if defrole_count < 1:
        issues.append("missing_defrole")
    if send_count < 1:
        issues.append("missing_send_event")
    if recv_count < 1:
        issues.append("missing_recv_event")
    if defskeleton_count < 1:
        issues.append("missing_defskeleton")

    is_non_trivial = (
        parens_balanced
        and defprotocol_count >= 1
        and defrole_count >= 1
        and send_count >= 1
        and recv_count >= 1
        and defskeleton_count >= 1
    )

    return {
        "is_non_trivial": is_non_trivial,
        "parens_balanced": parens_balanced,
        "has_herald": has_herald,
        "defprotocol_count": defprotocol_count,
        "defrole_count": defrole_count,
        "send_count": send_count,
        "recv_count": recv_count,
        "defskeleton_count": defskeleton_count,
        "has_crypto_primitives": has_crypto_primitives,
        "has_dh_protocol": has_dh_protocol,
        "has_dh_herald": has_dh_herald,
        "issues": issues,
    }


@contextlib.contextmanager
def _evaluation_directory(work_dir: Optional[Path]) -> Iterator[Path]:
    if work_dir is not None:
        target = Path(work_dir)
        target.mkdir(parents=True, exist_ok=True)
        yield target
    else:
        with tempfile.TemporaryDirectory(prefix="cpsa_cand_eval_") as tmp_dir:
            yield Path(tmp_dir)


def evaluate_cpsa_candidate(
    raw_output: str,
    target_format: str = "scm",
    require_crypto: bool = True,
    work_dir: Optional[Path] = None,
    cpsa_timeout: Optional[int] = None,
    roletran_timeout: Optional[int] = None,
) -> CandidateEvaluationResult:
    """Evaluates a raw LLM candidate output end-to-end against MITRE CPSA 4.4.9.

    Pipeline:
    1. `<think>` separation & fence/prose extraction (`extract_think_and_candidate`)
    2. Degenerate repetition-loop detection (`detect_repetition_loop`)
    3. Strict JSON validation & `cpsa4json` compilation (when `target_format == "json"`)
    4. Comment/string-aware AST & cryptographic-primitive checks (`check_scm_non_trivial_ast`)
    5. `cpsa4roletran` / `cpsa4 -l 1` executability gate (`verify_role_executability`)
    6. MITRE `make` + `cpsa4` + `cpsa4shapes` build (`execute_mitre_make_build`)
    7. Formal shapes & security parsing (`analyze_shapes_txt` + `compute_security_findings`)
    """
    extraction = extract_think_and_candidate(raw_output, target_format=target_format)
    base_fields: Dict[str, Any] = {
        "target_format": extraction.target_format,
        "think_opened": extraction.think_opened,
        "think_closed": extraction.think_closed,
        "think_text": extraction.think_text,
        "candidate_text": extraction.candidate_text,
        "extraction_error": extraction.extraction_error,
        "had_markdown_fence": extraction.had_markdown_fence,
        "stripped_trailing_prose": extraction.stripped_trailing_prose,
    }

    if extraction.extraction_error or not extraction.candidate_text.strip():
        err = extraction.extraction_error or "empty_candidate"
        return CandidateEvaluationResult(
            **base_fields,
            failure_stage="extraction",
            error_message=err,
        )

    rep_diag = detect_repetition_loop(extraction.candidate_text)
    if rep_diag is not None:
        return CandidateEvaluationResult(
            **base_fields,
            repetition_loop_detected=True,
            repetition_diagnostic=rep_diag,
            failure_stage="repetition_loop",
            error_message=f"Degenerate repetition loop detected: {rep_diag}",
        )

    with _evaluation_directory(work_dir) as eval_dir:
        auth_only_rationale: Optional[str] = None
        json_schema_valid: Optional[bool] = None

        if extraction.target_format == "json":
            try:
                parsed = json.loads(extraction.candidate_text)
                if not isinstance(parsed, dict):
                    raise ValueError(f"Expected JSON object for CPSAProtocolSpecification, got {type(parsed).__name__}")
                spec = CPSAProtocolSpecification.model_validate(parsed)
                json_schema_valid = True
                auth_only_rationale = spec.auth_only_rationale
                scm_path = emit_cpsa_scheme(spec, eval_dir, filename_prefix="candidate")
                scm_text = scm_path.read_text(encoding="utf-8")
            except (json.JSONDecodeError, ValueError, CPSAJsonCompilationError, Exception) as exc:
                return CandidateEvaluationResult(
                    **base_fields,
                    json_schema_valid=False,
                    failure_stage="json_compilation",
                    error_message=str(exc),
                )
        else:
            scm_text = extraction.candidate_text
            scm_path = eval_dir / "candidate.scm"
            scm_path.write_text(scm_text, encoding="utf-8")

        ast_info = check_scm_non_trivial_ast(scm_text)
        has_crypto = bool(ast_info["has_crypto_primitives"])
        if not ast_info["is_non_trivial"]:
            return CandidateEvaluationResult(
                **base_fields,
                scm_text=scm_text,
                json_schema_valid=json_schema_valid,
                ast_non_trivial=False,
                ast_check=ast_info,
                has_crypto_primitives=has_crypto,
                failure_stage="ast_check",
                error_message=f"AST check failed: {', '.join(ast_info['issues'])}",
            )

        rt_res = verify_role_executability(scm_path, timeout_seconds=roletran_timeout)
        roletran_passed = bool(rt_res.is_executable)
        roletran_validator = rt_res.validator_binary
        roletran_error = rt_res.error_diagnostic

        build_successful = False
        cpsa4_error: Optional[str] = None
        shapes_analysis: Dict[str, Any] = {}
        security_findings: Dict[str, Any] = {}
        auth_realized_shapes = 0
        total_realized_shapes = 0
        proved_secrecy_listeners = 0
        leaked_secrecy_listeners = 0
        secrecy_status = "NOT_EVALUATED"

        try:
            artifacts = execute_mitre_make_build(
                scm_path=scm_path,
                output_directory=eval_dir,
                build_full_graph=False,
                timeout_seconds=cpsa_timeout,
            )
            build_successful = True
            shapes_analysis = analyze_shapes_txt(artifacts.shapes_txt_path)
            security_findings = compute_security_findings(
                shapes_analysis=shapes_analysis,
                auth_only_rationale=auth_only_rationale,
            )

            outcomes = shapes_analysis.get("per_preskeleton_outcomes", [])
            participant_povs = [o for o in outcomes if o.get("skeleton_type") == "participant_pov"]
            listener_povs = [o for o in outcomes if o.get("skeleton_type") == "secrecy_listener_pov"]

            # CRITICAL: Count realized shapes strictly on participant_pov skeletons,
            # NEVER counting SECRECY_LEAKED_SHAPE_FOUND on (deflistener ...) as a passing shape.
            auth_realized_shapes = sum(int(o.get("realized_shapes_count", 0)) for o in participant_povs)
            total_realized_shapes = int(shapes_analysis.get("total_realized_shapes", 0))
            proved_secrecy_listeners = sum(
                1 for o in listener_povs if o.get("verdict") == "SECRECY_PROVED_UNREALIZED"
            )
            leaked_secrecy_listeners = sum(
                1 for o in listener_povs if o.get("verdict") == "SECRECY_LEAKED_SHAPE_FOUND"
            )
            secrecy_status = str(security_findings.get("secrecy_status") or "NOT_EVALUATED")
        except (CPSABuildError, Exception) as exc:
            build_successful = False
            cpsa4_error = str(exc)

        cpsa4_passed = build_successful and auth_realized_shapes > 0
        verified_pass = cpsa4_passed and roletran_passed and (not require_crypto or has_crypto)
        strict_crypto_pass = verified_pass and leaked_secrecy_listeners == 0

        failure_stage: Optional[str] = None
        error_message: Optional[str] = None
        if not verified_pass:
            if not build_successful:
                failure_stage = "cpsa4_build"
                error_message = cpsa4_error
            elif auth_realized_shapes == 0:
                failure_stage = "cpsa4_no_auth_shapes"
                error_message = (
                    "No realized shapes found on any participant_pov skeleton "
                    "(all participant POVs unrealized or only listener leak shapes realized)."
                )
            elif not roletran_passed:
                failure_stage = "roletran"
                error_message = roletran_error
            elif require_crypto and not has_crypto:
                failure_stage = "no_crypto_primitives"
                error_message = "Specification contains no cryptographic operators or secure channels in role traces."

        return CandidateEvaluationResult(
            **base_fields,
            scm_text=scm_text,
            json_schema_valid=json_schema_valid,
            ast_non_trivial=True,
            ast_check=ast_info,
            has_crypto_primitives=has_crypto,
            roletran_passed=roletran_passed,
            roletran_validator=roletran_validator,
            roletran_error=roletran_error,
            build_successful=build_successful,
            cpsa4_passed=cpsa4_passed,
            cpsa4_error=cpsa4_error,
            auth_realized_shapes=auth_realized_shapes,
            total_realized_shapes=total_realized_shapes,
            secrecy_status=secrecy_status,
            proved_secrecy_listeners=proved_secrecy_listeners,
            leaked_secrecy_listeners=leaked_secrecy_listeners,
            verified_pass=verified_pass,
            strict_crypto_pass=strict_crypto_pass,
            failure_stage=failure_stage,
            error_message=error_message,
            shapes_analysis=shapes_analysis,
            security_findings=security_findings,
        )
