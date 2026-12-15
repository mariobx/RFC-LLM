"""MITRE CPSA 4.4.9 Extended Binary Toolchain Wrappers.

Provides clean, timeout-protected, zero-leak Python wrappers around the extended
MITRE CPSA 4.4.9 utility binaries:
- `cpsa4pp`   : Canonical S-expression pretty-printing (`-m`) and AST JSON parsing (`--json`)
- `cpsa4diff` : Structural S-expression semantic diffing (`-i <keyword>`)
- `cpsa4prot` : Macro expansion (`-e -m <margin>`) prior to `cpsa4roletran`
- `cpsa4sas`  : First-order coherent-logic Shape Analysis Sentence (`(defgoal ...)`) extraction
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple

from pydantic import BaseModel, Field

from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.system_config import SYSTEM_CONFIG

logger = get_pipeline_logger("mitre_toolchain_extras")

__all__ = [
    "CPSADiffResult",
    "SASFormula",
    "ShapeAnalysisSentencesReport",
    "detect_algebra_from_cpsa_text",
    "canonicalize_cpsa_scm",
    "parse_cpsa_scm_to_json",
    "semantic_cpsa_diff",
    "expand_cpsa_macros",
    "extract_shape_analysis_sentences",
]

ConclusionKind = Literal[
    "false_secrecy_or_impossible",
    "single_shape_exists",
    "disjunctive_or",
    "other",
]


class CPSADiffResult(BaseModel):
    """Structured result of a semantic S-expression comparison via `cpsa4diff`."""

    has_structural_diff: bool = Field(
        ..., description="True if structural S-expression differences exist modulo ignored keywords"
    )
    used_binary: bool = Field(
        ..., description="True if MITRE `cpsa4diff` binary was executed (False on text fallback)"
    )
    diff_output: str = Field(
        default="", description="Raw diff output from `cpsa4diff` or normalized fallback comparison"
    )
    diff_sexprs_count: int = Field(
        default=0, description="Number of differing top-level S-expressions detected"
    )
    ignored_keywords: List[str] = Field(
        default_factory=list, description="S-expression head keywords ignored during comparison"
    )
    duration_ms: float = Field(
        default=0.0, description="Wall-clock execution time in milliseconds"
    )
    error: Optional[str] = Field(
        default=None, description="Diagnostic error message if diff execution failed or degraded"
    )


class SASFormula(BaseModel):
    """Parsed coherent-logic `(defgoal ...)` Shape Analysis Sentence from `cpsa4sas`."""

    protocol_name: str = Field(..., description="Protocol name declared in `(defgoal <protocol> ...)`")
    formula_index: int = Field(..., description="0-based index of this formula in the `cpsa4sas` output")
    goal_sexpr: str = Field(..., description="Complete `(defgoal ...)` coherent-logic S-expression")
    conclusion_kind: ConclusionKind = Field(
        ...,
        description="Logical conclusion kind: false_secrecy_or_impossible | single_shape_exists | disjunctive_or | other",
    )
    forall_vars: List[str] = Field(
        default_factory=list, description="Universally quantified variable names declared in `(forall ...)`"
    )
    premise_roles: List[str] = Field(
        default_factory=list,
        description="Distinct non-empty participant role names appearing in premise `(p \"<role>\" ...)` atoms",
    )
    has_listener_premise: bool = Field(
        default=False,
        description="True if premise includes an adversary listener strand atom `(p \"\" ...)`",
    )
    summary: str = Field(..., description="Concise human-readable summary of the Shape Analysis Sentence")


class ShapeAnalysisSentencesReport(BaseModel):
    """Structured report emitted by running MITRE `cpsa4sas` on a `<stem>.txt` solver trace."""

    executed: bool = Field(default=False, description="True if `cpsa4sas` completed cleanly")
    algebra: str = Field(default="basic", description="Algebra flag passed to `cpsa4sas -a <algebra>`")
    sas_txt_path: Optional[str] = Field(
        default=None, description="Filesystem path of written `<stem>_sas.txt`, if requested"
    )
    formulas_count: int = Field(default=0, description="Total number of parsed `(defgoal ...)` SAS formulas")
    formulas: List[SASFormula] = Field(
        default_factory=list, description="Parsed Shape Analysis Sentence entries"
    )
    raw_sas_text: str = Field(default="", description="Complete raw stdout returned by `cpsa4sas`")
    duration_ms: float = Field(default=0.0, description="Wall-clock execution time in milliseconds")
    error: Optional[str] = Field(default=None, description="Diagnostic error message if extraction failed")


# ---------------------------------------------------------------------------
# Internal S-Expression & Text Helpers (zero circular imports)
# ---------------------------------------------------------------------------


def _strip_scm_comments_and_strings(scm_text: str) -> str:
    """Strips `;...` line comments and `\"...\"` literals while preserving newlines."""
    out: List[str] = []
    in_comment = False
    in_string = False
    escape = False

    for ch in scm_text:
        if in_comment:
            if ch == "\n":
                in_comment = False
                out.append("\n")
            continue
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
                out.append(" ")
            elif ch == "\n":
                out.append("\n")
            continue
        if ch == ";":
            in_comment = True
            continue
        if ch == '"':
            in_string = True
            out.append(" ")
            continue
        out.append(ch)
    return "".join(out)


def _split_top_level_sexprs(content: str) -> List[str]:
    """Splits CPSA Scheme/text output into balanced top-level S-expression strings."""
    blocks: List[str] = []
    depth = 0
    in_string = False
    escape = False
    in_comment = False
    start_idx: Optional[int] = None

    for idx, ch in enumerate(content):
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
            if depth > 0:
                depth -= 1
                if depth == 0 and start_idx is not None:
                    blocks.append(content[start_idx : idx + 1])
                    start_idx = None
    return blocks


def _split_sexpr_items(inner: str) -> List[str]:
    """Splits the interior of an S-expression into balanced child tokens and sub-lists."""
    items: List[str] = []
    n = len(inner)
    i = 0
    while i < n:
        ch = inner[i]
        if ch.isspace():
            i += 1
            continue
        if ch == ";":
            while i < n and inner[i] != "\n":
                i += 1
            continue
        if ch == '"':
            start = i
            i += 1
            esc = False
            while i < n:
                if esc:
                    esc = False
                elif inner[i] == "\\":
                    esc = True
                elif inner[i] == '"':
                    i += 1
                    break
                i += 1
            items.append(inner[start:i])
            continue
        if ch == "(":
            start = i
            depth = 0
            in_str = False
            esc = False
            while i < n:
                c = inner[i]
                if in_str:
                    if esc:
                        esc = False
                    elif c == "\\":
                        esc = True
                    elif c == '"':
                        in_str = False
                else:
                    if c == '"':
                        in_str = True
                    elif c == ";":
                        while i < n and inner[i] != "\n":
                            i += 1
                        continue
                    elif c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                        if depth == 0:
                            i += 1
                            break
                i += 1
            items.append(inner[start:i])
            continue
        start = i
        while i < n and not inner[i].isspace() and inner[i] not in '();\"':
            i += 1
        items.append(inner[start:i])
    return items


def _unwrap_sexpr(sexpr: str) -> List[str]:
    """Unwraps one level of parentheses into child S-expression strings."""
    s = sexpr.strip()
    if s.startswith("(") and s.endswith(")"):
        return _split_sexpr_items(s[1:-1])
    return [s] if s else []


def _unquote_scheme_string(token: str) -> str:
    """Strips surrounding Scheme double quotes if present."""
    t = token.strip()
    if len(t) >= 2 and t[0] == '"' and t[-1] == '"':
        return t[1:-1]
    return t


def detect_algebra_from_cpsa_text(text: str) -> str:
    """Detects the CPSA algebra (`diffie-hellman` or `basic`) declared in a `.scm` or `.txt` file."""
    if not text:
        return "basic"
    code_only = _strip_scm_comments_and_strings(text)
    if re.search(
        r"\(\s*algebra\s+diffie-hellman\s*\)|\(\s*defprotocol\s+\S+\s+diffie-hellman\b",
        code_only,
    ):
        return "diffie-hellman"
    return "basic"


def _strip_ignored_keywords_from_json(node: Any, ignored: Set[str]) -> Any:
    """Recursively removes JSON S-expression lists whose head token is in `ignored`."""
    if not isinstance(node, list):
        return node
    if node and isinstance(node[0], str) and node[0] in ignored:
        return None
    cleaned_list: List[Any] = []
    for item in node:
        cleaned_item = _strip_ignored_keywords_from_json(item, ignored)
        if cleaned_item is not None:
            cleaned_list.append(cleaned_item)
    return cleaned_list


def _normalize_sexpr_text_fallback(scm_text: str, ignored: Set[str]) -> str:
    """Fallback normalization when `cpsa4diff` binary is unavailable."""
    code = _strip_scm_comments_and_strings(scm_text)
    blocks = _split_top_level_sexprs(scm_text)
    if not blocks:
        return " ".join(code.split())

    def _filter_sexpr(sexpr: str) -> Optional[str]:
        s = sexpr.strip()
        if not (s.startswith("(") and s.endswith(")")):
            return s
        items = _unwrap_sexpr(s)
        if not items:
            return "()"
        if items[0] in ignored:
            return None
        kept = [items[0]]
        for child in items[1:]:
            if child.startswith("("):
                f_child = _filter_sexpr(child)
                if f_child is not None:
                    kept.append(f_child)
            else:
                kept.append(child)
        return "(" + " ".join(kept) + ")"

    filtered_blocks: List[str] = []
    for blk in blocks:
        fb = _filter_sexpr(blk)
        if fb is not None:
            filtered_blocks.append(" ".join(fb.split()))
    return "\n".join(filtered_blocks)


# ---------------------------------------------------------------------------
# 1. `cpsa4pp`: Canonical Formatting & JSON AST Parsing
# ---------------------------------------------------------------------------


def canonicalize_cpsa_scm(
    scm_text: str,
    *,
    preserve_header_banner: bool = False,
    margin: int = 72,
    timeout_seconds: float = 10.0,
) -> Tuple[str, bool]:
    """Pretty-prints a CPSA `.scm` specification through MITRE `cpsa4pp -m <margin>`.

    When `preserve_header_banner=True`, leading `;;; [RFC-ID:` style metadata banner lines
    are preserved verbatim above the canonicalized Scheme body.

    Returns `(canonical_scm, used_binary)`. Degrades cleanly to `(scm_text, False)` if
    `cpsa4pp` is unavailable, times out, or rejects unparseable Scheme input.
    """
    start_ts = time.monotonic()
    input_bytes = len(scm_text.encode("utf-8", errors="replace")) if scm_text else 0
    if not scm_text or not scm_text.strip():
        logger.debug("canonicalize_cpsa_scm skipped: empty input (bytes=%d)", input_bytes)
        return scm_text, False

    banner_prefix = ""
    body_text = scm_text
    if preserve_header_banner:
        lines = scm_text.splitlines(keepends=True)
        idx = 0
        saw_banner = False
        while idx < len(lines):
            stripped = lines[idx].lstrip()
            if stripped.startswith(";;; ["):
                saw_banner = True
                idx += 1
            elif saw_banner and stripped == "":
                idx += 1
                break
            else:
                break
        if saw_banner:
            banner_prefix = "".join(lines[:idx])
            if not banner_prefix.endswith("\n"):
                banner_prefix += "\n"
            body_text = "".join(lines[idx:])
            if not body_text.strip():
                logger.debug("canonicalize_cpsa_scm: banner-only input; returning unchanged")
                return scm_text, False

    pp_bin = SYSTEM_CONFIG.resolve_mitre_binary("cpsa4pp")
    if pp_bin is None:
        logger.warning(
            "canonicalize_cpsa_scm fallback: cpsa4pp binary not found (input_bytes=%d)",
            input_bytes,
        )
        return scm_text, False

    try:
        with tempfile.TemporaryDirectory(prefix="cpsa4pp_") as tmpdir:
            in_path = Path(tmpdir) / "input.scm"
            in_path.write_text(body_text, encoding="utf-8")
            proc = subprocess.run(
                [str(pp_bin), "-m", str(int(margin)), str(in_path)],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        stderr_clean = (proc.stderr or "").strip()
        stdout_clean = (proc.stdout or "").strip()

        # Note: MITRE cpsa4pp exits with rc=0 on syntax errors while writing diagnostics to stderr
        # and leaving stdout empty. Treat non-zero rc, non-empty stderr, or empty stdout as failure.
        if proc.returncode != 0 or stderr_clean or not stdout_clean:
            logger.warning(
                "cpsa4pp canonicalization failed (bin=%s, rc=%d, duration_ms=%.2f, input_bytes=%d, stderr=%s); keeping raw text",
                pp_bin,
                proc.returncode,
                elapsed_ms,
                input_bytes,
                stderr_clean[:200] or "<empty stdout>",
            )
            return scm_text, False

        canonical_body = proc.stdout.rstrip() + "\n"
        result = f"{banner_prefix}{canonical_body.lstrip()}" if banner_prefix else canonical_body
        output_bytes = len(result.encode("utf-8", errors="replace"))
        logger.debug(
            "cpsa4pp canonicalized .scm cleanly (bin=%s, margin=%d, preserve_banner=%s, bytes=%d->%d, duration_ms=%.2f)",
            pp_bin,
            int(margin),
            preserve_header_banner,
            input_bytes,
            output_bytes,
            elapsed_ms,
        )
        return result, True
    except subprocess.TimeoutExpired:
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        logger.warning(
            "cpsa4pp timed out after %.1fs (bin=%s, input_bytes=%d, duration_ms=%.2f); keeping raw text",
            timeout_seconds,
            pp_bin,
            input_bytes,
            elapsed_ms,
        )
        return scm_text, False
    except Exception as exc:
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        logger.warning(
            "cpsa4pp unexpected failure (bin=%s, duration_ms=%.2f): %s; keeping raw text",
            pp_bin,
            elapsed_ms,
            exc,
        )
        return scm_text, False


def parse_cpsa_scm_to_json(
    scm_text: str,
    *,
    timeout_seconds: float = 10.0,
) -> Optional[Any]:
    """Parses a CPSA `.scm` specification into JSON AST forms via MITRE `cpsa4pp --json`.

    MITRE `cpsa4pp --json` emits a stream of top-level JSON arrays (one per S-expression).
    This function decodes the full stream into a Python `List[Any]`, returning `None` cleanly
    if `cpsa4pp` is unavailable or the Scheme input cannot be parsed.
    """
    start_ts = time.monotonic()
    input_bytes = len(scm_text.encode("utf-8", errors="replace")) if scm_text else 0
    if not scm_text or not scm_text.strip():
        logger.debug("parse_cpsa_scm_to_json skipped: empty input")
        return None

    pp_bin = SYSTEM_CONFIG.resolve_mitre_binary("cpsa4pp")
    if pp_bin is None:
        logger.warning("parse_cpsa_scm_to_json failed: cpsa4pp binary not found")
        return None

    try:
        with tempfile.TemporaryDirectory(prefix="cpsa4pp_json_") as tmpdir:
            in_path = Path(tmpdir) / "input.scm"
            in_path.write_text(scm_text, encoding="utf-8")
            proc = subprocess.run(
                [str(pp_bin), "--json", str(in_path)],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        stderr_clean = (proc.stderr or "").strip()
        raw_out = (proc.stdout or "").strip()

        if proc.returncode != 0 or stderr_clean or not raw_out:
            logger.debug(
                "cpsa4pp --json failed (bin=%s, rc=%d, duration_ms=%.2f, stderr=%s)",
                pp_bin,
                proc.returncode,
                elapsed_ms,
                stderr_clean[:200] or "<empty stdout>",
            )
            return None

        decoder = json.JSONDecoder()
        forms: List[Any] = []
        pos = 0
        length = len(raw_out)
        while pos < length:
            while pos < length and raw_out[pos].isspace():
                pos += 1
            if pos >= length:
                break
            obj, next_pos = decoder.raw_decode(raw_out, pos)
            forms.append(obj)
            pos = next_pos

        if not forms:
            logger.debug("cpsa4pp --json decoded 0 forms (duration_ms=%.2f)", elapsed_ms)
            return None

        logger.debug(
            "cpsa4pp --json parsed %d top-level form(s) (bin=%s, input_bytes=%d, output_bytes=%d, duration_ms=%.2f)",
            len(forms),
            pp_bin,
            input_bytes,
            len(raw_out.encode("utf-8", errors="replace")),
            elapsed_ms,
        )
        return forms
    except subprocess.TimeoutExpired:
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        logger.warning(
            "cpsa4pp --json timed out after %.1fs (bin=%s, duration_ms=%.2f)",
            timeout_seconds,
            pp_bin,
            elapsed_ms,
        )
        return None
    except Exception as exc:
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        logger.warning(
            "cpsa4pp --json parse error (bin=%s, duration_ms=%.2f): %s",
            pp_bin,
            elapsed_ms,
            exc,
        )
        return None


# ---------------------------------------------------------------------------
# 2. `cpsa4diff`: Structural Semantic Diffing
# ---------------------------------------------------------------------------


def _count_json_structural_diffs(
    old_scm: str,
    new_scm: str,
    ignored_set: Set[str],
    timeout_seconds: float,
) -> Optional[Tuple[int, str]]:
    """Compares ALL top-level S-expressions via `cpsa4pp --json` modulo `ignored_set`.

    MITRE `cpsa4diff` only inspects `(defskeleton ...)` top-level forms. This helper complements
    `cpsa4diff` so structural mutations inside `(defprotocol ...)`, `(defmacro ...)`, `(defgoal ...)`,
    or `(herald ...)` are also detected accurately.
    """
    old_json = parse_cpsa_scm_to_json(old_scm, timeout_seconds=timeout_seconds)
    new_json = parse_cpsa_scm_to_json(new_scm, timeout_seconds=timeout_seconds)
    if not isinstance(old_json, list) or not isinstance(new_json, list):
        return None

    old_clean = [
        c for c in (_strip_ignored_keywords_from_json(f, ignored_set) for f in old_json)
        if c is not None
    ]
    new_clean = [
        c for c in (_strip_ignored_keywords_from_json(f, ignored_set) for f in new_json)
        if c is not None
    ]

    old_raw_blocks = [
        blk for blk in _split_top_level_sexprs(old_scm)
        if not (_unwrap_sexpr(blk) and _unwrap_sexpr(blk)[0] in ignored_set)
    ]
    new_raw_blocks = [
        blk for blk in _split_top_level_sexprs(new_scm)
        if not (_unwrap_sexpr(blk) and _unwrap_sexpr(blk)[0] in ignored_set)
    ]

    max_len = max(len(old_clean), len(new_clean))
    diff_count = 0
    diff_chunks: List[str] = []
    for idx in range(max_len):
        o_form = old_clean[idx] if idx < len(old_clean) else None
        n_form = new_clean[idx] if idx < len(new_clean) else None
        if o_form != n_form:
            diff_count += 1
            if len(diff_chunks) < 3:
                o_txt = old_raw_blocks[idx] if idx < len(old_raw_blocks) else json.dumps(o_form)
                n_txt = new_raw_blocks[idx] if idx < len(new_raw_blocks) else json.dumps(n_form)
                chunk_parts: List[str] = []
                if o_form is not None:
                    chunk_parts.append(f"<<< old.scm [form #{idx}]\n{o_txt}\n<<<")
                if n_form is not None:
                    chunk_parts.append(f">>> new.scm [form #{idx}]\n{n_txt}\n>>>")
                diff_chunks.append("\n".join(chunk_parts))

    return diff_count, "\n".join(diff_chunks)


def semantic_cpsa_diff(
    old_scm: str,
    new_scm: str,
    *,
    ignore_keywords: Tuple[str, ...] = ("comment",),
    timeout_seconds: float = 10.0,
) -> CPSADiffResult:
    """Performs structural S-expression diffing using MITRE `cpsa4diff` (`-i <kw>`).

    Empirical notes on MITRE CPSA 4.4.9 `cpsa4diff`:
    - Returns exit code `0` and empty stdout when all `(defskeleton ...)` forms match modulo `-i`.
    - Returns exit code `1` and prints `<<< old ... <<<\\n>>> new ... >>>` for the first differing `(defskeleton ...)`.
    - Returns exit code `0` with diagnostics on `stderr` and empty `stdout` on syntax errors.
    - Ignores non-`defskeleton` forms (`defprotocol`, `defmacro`, `defgoal`), so when `cpsa4diff`
      reports 0 skeleton differences, we also cross-check non-skeleton forms via `cpsa4pp --json`
      modulo `ignore_keywords`.
    - Falls back to normalized text comparison ONLY when the `cpsa4diff` binary is unavailable.
    """
    start_ts = time.monotonic()
    ignored_list = [kw for kw in ignore_keywords if kw and str(kw).strip()]
    ignored_set = set(ignored_list)
    diff_bin = SYSTEM_CONFIG.resolve_mitre_binary("cpsa4diff")

    if diff_bin is None:
        norm_old = _normalize_sexpr_text_fallback(old_scm or "", ignored_set)
        norm_new = _normalize_sexpr_text_fallback(new_scm or "", ignored_set)
        has_diff = norm_old != norm_new
        old_lines = norm_old.splitlines()
        new_lines = norm_new.splitlines()
        diff_cnt = 0
        if has_diff:
            diff_cnt = sum(
                1
                for i in range(max(len(old_lines), len(new_lines)))
                if (old_lines[i] if i < len(old_lines) else None)
                != (new_lines[i] if i < len(new_lines) else None)
            ) or 1
        diff_text = f"<<< old\n{norm_old}\n<<<\n>>> new\n{norm_new}\n>>>" if has_diff else ""
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        logger.warning(
            "cpsa4diff binary unavailable; used normalized text fallback (has_diff=%s, diff_sexprs=%d, duration_ms=%.2f)",
            has_diff,
            diff_cnt,
            elapsed_ms,
        )
        return CPSADiffResult(
            has_structural_diff=has_diff,
            used_binary=False,
            diff_output=diff_text,
            diff_sexprs_count=diff_cnt,
            ignored_keywords=ignored_list,
            duration_ms=elapsed_ms,
            error="cpsa4diff binary unavailable; fell back to normalized text comparison",
        )

    try:
        with tempfile.TemporaryDirectory(prefix="cpsa4diff_") as tmpdir:
            td = Path(tmpdir)
            old_path = td / "old.scm"
            new_path = td / "new.scm"
            old_path.write_text(old_scm or "", encoding="utf-8")
            new_path.write_text(new_scm or "", encoding="utf-8")

            cmd: List[str] = [str(diff_bin)]
            for kw in ignored_list:
                cmd.extend(["-i", kw])
            cmd.extend([str(old_path), str(new_path)])

            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )

        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        stderr_clean = (proc.stderr or "").strip()
        stdout_clean = (proc.stdout or "").strip()

        # Syntax / parse error reported on stderr (note: cpsa4diff still exits rc=0 on parse errors!)
        if stderr_clean:
            has_raw_diff = (old_scm or "").strip() != (new_scm or "").strip()
            logger.warning(
                "cpsa4diff reported parse error on stderr (bin=%s, rc=%d, duration_ms=%.2f, stderr=%s)",
                diff_bin,
                proc.returncode,
                elapsed_ms,
                stderr_clean[:240],
            )
            return CPSADiffResult(
                has_structural_diff=has_raw_diff,
                used_binary=True,
                diff_output=stdout_clean or stderr_clean,
                diff_sexprs_count=1 if has_raw_diff else 0,
                ignored_keywords=ignored_list,
                duration_ms=elapsed_ms,
                error=stderr_clean,
            )

        # Case A: cpsa4diff found a differing (defskeleton ...) form (rc=1 or non-empty stdout)
        if proc.returncode != 0 or stdout_clean:
            # Count exact differing top-level S-expressions using cpsa4pp --json when available
            json_diff = _count_json_structural_diffs(
                old_scm or "", new_scm or "", ignored_set, timeout_seconds=timeout_seconds
            )
            if json_diff is not None:
                diff_cnt = max(1, json_diff[0])
            else:
                left_markers = len(re.findall(r"^<<<\s+", stdout_clean, flags=re.MULTILINE))
                right_markers = len(re.findall(r"^>>>\s+", stdout_clean, flags=re.MULTILINE))
                diff_cnt = max(1, left_markers, right_markers)

            elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
            logger.debug(
                "cpsa4diff detected structural skeleton diff (bin=%s, rc=%d, diff_sexprs=%d, ignored=%s, duration_ms=%.2f)",
                diff_bin,
                proc.returncode,
                diff_cnt,
                ignored_list,
                elapsed_ms,
            )
            return CPSADiffResult(
                has_structural_diff=True,
                used_binary=True,
                diff_output=proc.stdout,
                diff_sexprs_count=diff_cnt,
                ignored_keywords=ignored_list,
                duration_ms=elapsed_ms,
            )

        # Case B: cpsa4diff rc=0 & empty stdout -> all defskeleton forms match.
        # Cross-check non-defskeleton top-level forms (defprotocol, defmacro, defgoal, herald)
        # via MITRE cpsa4pp --json modulo ignore_keywords so protocol-level mutations are caught.
        json_diff = _count_json_structural_diffs(
            old_scm or "", new_scm or "", ignored_set, timeout_seconds=timeout_seconds
        )
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        if json_diff is not None and json_diff[0] > 0:
            diff_cnt, diff_summary = json_diff
            logger.debug(
                "cpsa4diff matched defskeletons (rc=0) while cpsa4pp --json found %d non-skeleton diff(s) (ignored=%s, duration_ms=%.2f)",
                diff_cnt,
                ignored_list,
                elapsed_ms,
            )
            return CPSADiffResult(
                has_structural_diff=True,
                used_binary=True,
                diff_output=diff_summary,
                diff_sexprs_count=diff_cnt,
                ignored_keywords=ignored_list,
                duration_ms=elapsed_ms,
            )

        logger.debug(
            "cpsa4diff confirmed zero structural diffs (bin=%s, rc=0, ignored=%s, duration_ms=%.2f)",
            diff_bin,
            ignored_list,
            elapsed_ms,
        )
        return CPSADiffResult(
            has_structural_diff=False,
            used_binary=True,
            diff_output="",
            diff_sexprs_count=0,
            ignored_keywords=ignored_list,
            duration_ms=elapsed_ms,
        )
    except subprocess.TimeoutExpired:
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        logger.warning(
            "cpsa4diff timed out after %.1fs (bin=%s, duration_ms=%.2f)",
            timeout_seconds,
            diff_bin,
            elapsed_ms,
        )
        has_raw_diff = (old_scm or "").strip() != (new_scm or "").strip()
        return CPSADiffResult(
            has_structural_diff=has_raw_diff,
            used_binary=True,
            diff_output="",
            diff_sexprs_count=1 if has_raw_diff else 0,
            ignored_keywords=ignored_list,
            duration_ms=elapsed_ms,
            error=f"cpsa4diff timed out after {timeout_seconds:.1f}s",
        )
    except Exception as exc:
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        logger.error("cpsa4diff unexpected error (bin=%s, duration_ms=%.2f): %s", diff_bin, elapsed_ms, exc)
        has_raw_diff = (old_scm or "").strip() != (new_scm or "").strip()
        return CPSADiffResult(
            has_structural_diff=has_raw_diff,
            used_binary=False,
            diff_output="",
            diff_sexprs_count=1 if has_raw_diff else 0,
            ignored_keywords=ignored_list,
            duration_ms=elapsed_ms,
            error=str(exc),
        )


# ---------------------------------------------------------------------------
# 3. `cpsa4prot -e`: Macro Expansion for `cpsa4roletran` Compatibility
# ---------------------------------------------------------------------------


def expand_cpsa_macros(
    scm_text: str,
    *,
    margin: int = 72,
    timeout_seconds: float = 10.0,
) -> Tuple[str, bool]:
    """Expands `(defmacro ...)` forms using MITRE `cpsa4prot -e -m <margin>`.

    Empirical ground truth: `cpsa4roletran` rejects `(defmacro ...)` directly with
    `Keyword <macro> unknown`, whereas piping through `cpsa4prot -e` cleanly expands
    all macros into standard CPSA terms so `cpsa4roletran` verifies the roles cleanly.

    Returns `(expanded_scm, expanded_flag)`. When no `(defmacro` is present, returns
    `(scm_text, False)` immediately with zero subprocess overhead.
    """
    start_ts = time.monotonic()
    if not scm_text or not scm_text.strip():
        return scm_text, False

    code_only = _strip_scm_comments_and_strings(scm_text)
    if not re.search(r"\(\s*defmacro\b", code_only):
        logger.debug("expand_cpsa_macros: no (defmacro ...) forms found; skipping cpsa4prot")
        return scm_text, False

    prot_bin = SYSTEM_CONFIG.resolve_mitre_binary("cpsa4prot")
    if prot_bin is None:
        logger.warning(
            "expand_cpsa_macros: (defmacro ...) present but cpsa4prot binary not found; returning unexpanded .scm"
        )
        return scm_text, False

    input_bytes = len(scm_text.encode("utf-8", errors="replace"))
    try:
        with tempfile.TemporaryDirectory(prefix="cpsa4prot_") as tmpdir:
            in_path = Path(tmpdir) / "macro_input.scm"
            in_path.write_text(scm_text, encoding="utf-8")
            proc = subprocess.run(
                [str(prot_bin), "-e", "-m", str(int(margin)), str(in_path)],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        stderr_clean = (proc.stderr or "").strip()
        stdout_clean = (proc.stdout or "").strip()

        if proc.returncode != 0 or stderr_clean or not stdout_clean:
            logger.warning(
                "cpsa4prot -e macro expansion failed (bin=%s, rc=%d, duration_ms=%.2f, stderr=%s); returning unexpanded .scm",
                prot_bin,
                proc.returncode,
                elapsed_ms,
                stderr_clean[:240] or "<empty stdout>",
            )
            return scm_text, False

        output_bytes = len(proc.stdout.encode("utf-8", errors="replace"))
        logger.info(
            "Expanded CPSA macros via cpsa4prot -e (bin=%s, bytes=%d->%d, duration_ms=%.2f)",
            prot_bin,
            input_bytes,
            output_bytes,
            elapsed_ms,
        )
        return proc.stdout, True
    except subprocess.TimeoutExpired:
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        logger.warning(
            "cpsa4prot -e timed out after %.1fs (bin=%s, duration_ms=%.2f); returning unexpanded .scm",
            timeout_seconds,
            prot_bin,
            elapsed_ms,
        )
        return scm_text, False
    except Exception as exc:
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        logger.warning(
            "cpsa4prot -e unexpected error (bin=%s, duration_ms=%.2f): %s; returning unexpanded .scm",
            prot_bin,
            elapsed_ms,
            exc,
        )
        return scm_text, False


# ---------------------------------------------------------------------------
# 4. `cpsa4sas`: Shape Analysis Sentences Extraction & Coherent-Logic Parsing
# ---------------------------------------------------------------------------


def _extract_p_roles_from_expr(expr: str) -> Tuple[List[str], bool]:
    """Extracts distinct participant roles from `(p \"<role>\" ...)` atoms and detects listener `(p \"\" ...)`."""
    roles: List[str] = []
    has_listener = False

    def _walk(node: str) -> None:
        nonlocal has_listener
        s = node.strip()
        if not (s.startswith("(") and s.endswith(")")):
            return
        parts = _unwrap_sexpr(s)
        if not parts:
            return
        head = parts[0]
        if head == "p" and len(parts) >= 2:
            raw_role = parts[1].strip()
            if raw_role.startswith('"') and raw_role.endswith('"'):
                role_name = _unquote_scheme_string(raw_role)
                if role_name == "":
                    has_listener = True
                elif role_name not in roles:
                    roles.append(role_name)
            return
        for sub in parts[1:]:
            if sub.startswith("("):
                _walk(sub)

    _walk(expr)
    return roles, has_listener


def _parse_forall_vars(decls_sexpr: str) -> List[str]:
    """Parses `((n1 n2 text) (a b name) (z strd))` into `['n1', 'n2', 'a', 'b', 'z']`."""
    vars_list: List[str] = []
    for group in _unwrap_sexpr(decls_sexpr):
        toks = _unwrap_sexpr(group)
        if len(toks) >= 2:
            for v in toks[:-1]:
                if v not in vars_list:
                    vars_list.append(v)
    return vars_list


def _parse_sas_defgoal(goal_sexpr: str, formula_index: int) -> SASFormula:
    """Parses a single top-level `(defgoal <proto> (forall ... (implies <prem> <conc>)))` S-expression."""
    items = _unwrap_sexpr(goal_sexpr)
    protocol_name = items[1] if len(items) >= 2 else "unknown"
    body = items[2] if len(items) >= 3 else ""

    forall_vars: List[str] = []
    implication_expr = body

    body_items = _unwrap_sexpr(body)
    if body_items and body_items[0] == "forall" and len(body_items) >= 3:
        forall_vars = _parse_forall_vars(body_items[1])
        implication_expr = body_items[2]

    premise_expr = ""
    conclusion_expr = ""
    imp_items = _unwrap_sexpr(implication_expr)
    if imp_items and imp_items[0] == "implies" and len(imp_items) >= 3:
        premise_expr = imp_items[1]
        conclusion_expr = imp_items[2]
    else:
        conclusion_expr = implication_expr

    premise_roles, has_listener_premise = _extract_p_roles_from_expr(premise_expr)

    conc_items = _unwrap_sexpr(conclusion_expr)
    conc_head = conc_items[0] if conc_items else ""
    roles_label = ", ".join(premise_roles) if premise_roles else "none"

    if conc_head == "false":
        conclusion_kind: ConclusionKind = "false_secrecy_or_impossible"
        if has_listener_premise:
            summary = (
                f"{protocol_name}: Listener secrecy / unreachability proved for POV [{roles_label}] => (false)"
            )
        else:
            summary = (
                f"{protocol_name}: Impossibility / unrealized POV for [{roles_label}] => (false)"
            )
    elif conc_head == "exists":
        conclusion_kind = "single_shape_exists"
        conc_roles, _ = _extract_p_roles_from_expr(conclusion_expr)
        if conc_roles:
            summary = (
                f"{protocol_name}: POV [{roles_label}] implies unique shape (exists ...) with [{', '.join(conc_roles)}]"
            )
        else:
            summary = f"{protocol_name}: POV [{roles_label}] implies unique shape (exists ...)"
    elif conc_head == "or":
        conclusion_kind = "disjunctive_or"
        branch_count = max(0, len(conc_items) - 1)
        summary = (
            f"{protocol_name}: POV [{roles_label}] implies {branch_count} disjunctive shape branches (or ...)"
        )
    else:
        conclusion_kind = "other"
        summary = (
            f"{protocol_name}: POV [{roles_label}] implies ({conc_head or 'formula'})"
        )

    return SASFormula(
        protocol_name=protocol_name,
        formula_index=formula_index,
        goal_sexpr=goal_sexpr,
        conclusion_kind=conclusion_kind,
        forall_vars=forall_vars,
        premise_roles=premise_roles,
        has_listener_premise=has_listener_premise,
        summary=summary,
    )


def extract_shape_analysis_sentences(
    trace_txt_path: Path,
    *,
    algebra: Optional[str] = None,
    output_path: Optional[Path] = None,
    timeout_seconds: float = 15.0,
) -> ShapeAnalysisSentencesReport:
    """Runs MITRE `cpsa4sas -a <algebra>` on a solver `<stem>.txt` trace file and parses
    all emitted coherent-logic `(defgoal ...)` Shape Analysis Sentences.

    Auto-detects `diffie-hellman` vs `basic` algebra from `trace_txt_path` whenever
    `algebra` is `None` or empty. Writes raw SAS output to `output_path` when provided.
    """
    start_ts = time.monotonic()
    trace_path = Path(trace_txt_path) if trace_txt_path is not None else None
    requested_algebra = (algebra or "").strip()

    if trace_path is None or not trace_path.exists():
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        err_msg = f"Trace file does not exist: {trace_txt_path}"
        logger.warning("extract_shape_analysis_sentences skipped: %s", err_msg)
        return ShapeAnalysisSentencesReport(
            executed=False,
            algebra=requested_algebra or "basic",
            duration_ms=elapsed_ms,
            error=err_msg,
        )

    try:
        trace_content = trace_path.read_text(encoding="utf-8", errors="replace")
    except Exception as read_exc:
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        logger.error("Failed reading trace file %s: %s", trace_path, read_exc)
        return ShapeAnalysisSentencesReport(
            executed=False,
            algebra=requested_algebra or "basic",
            duration_ms=elapsed_ms,
            error=f"Could not read trace file: {read_exc}",
        )

    effective_algebra = requested_algebra or detect_algebra_from_cpsa_text(trace_content)
    sas_bin = SYSTEM_CONFIG.resolve_mitre_binary("cpsa4sas")
    if sas_bin is None:
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        logger.warning(
            "extract_shape_analysis_sentences skipped: cpsa4sas binary not found (trace=%s, algebra=%s)",
            trace_path,
            effective_algebra,
        )
        return ShapeAnalysisSentencesReport(
            executed=False,
            algebra=effective_algebra,
            duration_ms=elapsed_ms,
            error="cpsa4sas binary not found",
        )

    try:
        proc = subprocess.run(
            [str(sas_bin), "-a", effective_algebra, str(trace_path)],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        stderr_clean = (proc.stderr or "").strip()
        raw_stdout = proc.stdout or ""

        if proc.returncode != 0:
            logger.warning(
                "cpsa4sas failed (bin=%s, algebra=%s, trace=%s, rc=%d, duration_ms=%.2f, stderr=%s)",
                sas_bin,
                effective_algebra,
                trace_path.name,
                proc.returncode,
                elapsed_ms,
                stderr_clean[:240],
            )
            return ShapeAnalysisSentencesReport(
                executed=False,
                algebra=effective_algebra,
                raw_sas_text=raw_stdout,
                duration_ms=elapsed_ms,
                error=stderr_clean or f"cpsa4sas exited with code {proc.returncode}",
            )

        written_path_str: Optional[str] = None
        if output_path is not None:
            out_file = Path(output_path)
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text(raw_stdout, encoding="utf-8")
            written_path_str = str(out_file)

        formulas: List[SASFormula] = []
        for block in _split_top_level_sexprs(raw_stdout):
            if re.match(r"^\(\s*defgoal\b", block):
                formulas.append(_parse_sas_defgoal(block, formula_index=len(formulas)))

        logger.info(
            "cpsa4sas extracted %d SAS formula(s) from %s (bin=%s, algebra=%s, output_bytes=%d, duration_ms=%.2f)",
            len(formulas),
            trace_path.name,
            sas_bin,
            effective_algebra,
            len(raw_stdout.encode("utf-8", errors="replace")),
            elapsed_ms,
        )
        return ShapeAnalysisSentencesReport(
            executed=True,
            algebra=effective_algebra,
            sas_txt_path=written_path_str,
            formulas_count=len(formulas),
            formulas=formulas,
            raw_sas_text=raw_stdout,
            duration_ms=elapsed_ms,
        )
    except subprocess.TimeoutExpired:
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        logger.warning(
            "cpsa4sas timed out after %.1fs (bin=%s, algebra=%s, trace=%s, duration_ms=%.2f)",
            timeout_seconds,
            sas_bin,
            effective_algebra,
            trace_path.name,
            elapsed_ms,
        )
        return ShapeAnalysisSentencesReport(
            executed=False,
            algebra=effective_algebra,
            duration_ms=elapsed_ms,
            error=f"cpsa4sas timed out after {timeout_seconds:.1f}s",
        )
    except Exception as exc:
        elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
        logger.error(
            "cpsa4sas unexpected failure (bin=%s, algebra=%s, trace=%s, duration_ms=%.2f): %s",
            sas_bin,
            effective_algebra,
            trace_path.name,
            elapsed_ms,
            exc,
        )
        return ShapeAnalysisSentencesReport(
            executed=False,
            algebra=effective_algebra,
            duration_ms=elapsed_ms,
            error=str(exc),
        )
