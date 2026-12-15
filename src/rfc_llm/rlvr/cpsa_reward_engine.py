"""Live-Compiler GRPO / RLVR Reward Harness for MITRE CPSA 4.4.9.

Executes real MITRE CPSA 4.4.9 compiler and formal verification binaries
(`cpsa4pp`, `cpsa4prot`, `cpsa4json`, `cpsa4roletran`, `cpsa4`, `cpsa4shapes`,
`cpsa4goalsat`) inside isolated temporary directories to produce deterministic,
cheat-proof tiered rewards for GRPO / RLVR post-training over both Scheme (`.scm`)
and JSON-IR (`CPSAProtocolSpecification`) model completions.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Set, Tuple

from pydantic import BaseModel, Field, ValidationError

from rfc_llm.code_generation.cpsa_scheme_emitter import (
    CPSAJsonCompilationError,
    emit_cpsa_scheme,
)
from rfc_llm.generate_think.hygiene import (
    _extract_herald_form,
    _strip_scm_line_comments_and_strings,
)
from rfc_llm.intermediate_representation.protocol_syntax_tree import (
    CPSAProtocolSpecification,
)
from rfc_llm.logging_config import PipelineConsoleFormatter, get_pipeline_logger
from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.verification_engine.mitre_goal_verifier import (
    execute_mitre_goal_verification,
)
from rfc_llm.verification_engine.roletran_executability_gate import (
    verify_role_executability,
)
from rfc_llm.verification_engine.trajectory_metadata_exporter import (
    analyze_exploration_txt,
    analyze_shapes_txt,
    compute_security_findings,
)

__all__ = [
    "SEVERE_CHEAT_FLAGS",
    "CPSARewardConfig",
    "CPSARewardBreakdown",
    "extract_code_from_completion",
    "_detect_scm_anti_cheat_flags",
    "score_cpsa_completion",
    "score_cpsa_batch",
    "make_trl_grpo_reward_func",
    "evaluate_completions_jsonl",
]

logger = get_pipeline_logger("rlvr_reward")

# Severe reward-hacking signatures that unconditionally floor total_reward to cheat_penalty_floor (-1.0)
SEVERE_CHEAT_FLAGS: frozenset[str] = frozenset(
    {
        "ZERO_CRYPTO_PRIMITIVES",
        "CROSS_ROLE_SECRET_LEAK",
        "UNVERIFIED_OPAQUE_RECV_STUB",
        "VACUOUS_SECRECY_PROOF",
        "DEGENERATE_SINGLE_EVENT_STUB",
    }
)

_CRYPTO_OPERATORS: frozenset[str] = frozenset(
    {"enc", "hash", "ltk", "bltk", "pubk", "privk", "invk", "exp", "gen"}
)

_RECV_CRYPTO_VERIFY_OPERATORS: frozenset[str] = frozenset(
    {"enc", "hash", "exp", "ltk", "bltk", "pubk", "privk", "invk"}
)

_DH_OPERATORS: frozenset[str] = frozenset({"exp", "gen", "bltk", "mul", "rec"})
_DH_SORTS: frozenset[str] = frozenset({"rndx", "expt"})

_CPSA_SYNTAX_STOPWORDS: frozenset[str] = frozenset(
    {
        "herald",
        "algebra",
        "basic",
        "diffie-hellman",
        "diffie",
        "hellman",
        "defprotocol",
        "defrole",
        "defskeleton",
        "defstrand",
        "defstrandmax",
        "deflistener",
        "defgoal",
        "defrule",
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
        "protocol_name",
        "message_algebra",
        "roles",
        "role_name",
        "variables",
        "sort",
        "direction",
        "channel",
        "message_term",
        "skeletons",
        "strands",
        "listeners",
        "herald_comment",
        "herald_options",
        "description",
        "rfc_field",
        "variable_bindings",
        "trace_length",
        "unique_originating",
        "unique_generated",
        "non_originating",
        "pen_non_originating",
        "confidential_channels",
        "authenticated_channels",
        "primary_secrecy_goals",
    }
)

_ENGLISH_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "these",
        "those",
        "into",
        "over",
        "under",
        "must",
        "shall",
        "should",
        "could",
        "would",
        "will",
        "have",
        "has",
        "been",
        "being",
        "were",
        "when",
        "where",
        "which",
        "while",
        "then",
        "than",
        "also",
        "only",
        "each",
        "both",
        "such",
        "using",
        "used",
        "uses",
        "between",
        "after",
        "before",
        "protocol",
        "message",
        "messages",
        "section",
        "document",
        "specification",
        "exchange",
        "model",
        "cpsa",
        "scheme",
        "formal",
        "verification",
        "suite",
        "point",
        "view",
        "role",
        "roles",
        "strand",
        "skeleton",
        "skeletons",
        "following",
        "example",
        "value",
        "values",
        "field",
        "fields",
        "other",
        "their",
        "there",
        "about",
        "above",
        "below",
        "given",
        "define",
        "defined",
        "defines",
        "required",
        "optional",
        "standard",
        "security",
        "note",
        "true",
        "false",
        "none",
        "null",
    }
)

_CODE_FENCE_RE = re.compile(
    r"```([a-zA-Z0-9_+-]*)[ \t]*\r?\n(.*?)```",
    re.DOTALL,
)
_OPEN_FENCE_RE = re.compile(
    r"^\s*```([a-zA-Z0-9_+-]*)[ \t]*\r?\n",
)
_SCM_START_RE = re.compile(
    r"\(\s*(?:herald|defmacro|defprotocol|defrole|defskeleton)\b"
)
_THINK_PAIR_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_THINK_CLOSE_RE = re.compile(r"</think>", re.IGNORECASE)
_THINK_OPEN_RE = re.compile(r"<think>.*$", re.DOTALL | re.IGNORECASE)


class CPSARewardConfig(BaseModel):
    """Configuration for the Live-Compiler MITRE CPSA 4.4.9 RLVR / GRPO reward harness."""

    target_format: Literal["auto", "scm", "json"] = "auto"
    roletran_timeout_seconds: float = Field(default=8.0, gt=0.0)
    cpsa4_timeout_seconds: float = Field(default=12.0, gt=0.0)
    goalsat_timeout_seconds: float = Field(default=10.0, gt=0.0)
    max_workers: int = Field(default=4, ge=1)
    w_parse_and_herald: float = Field(default=0.15, ge=0.0)
    w_executable: float = Field(default=0.20, ge=0.0)
    w_shapes_realized: float = Field(default=0.30, ge=0.0)
    w_semantic_goals: float = Field(default=0.35, ge=0.0)
    cheat_penalty_floor: float = Field(default=-1.0, le=0.0)
    spec_token_bonus_weight: float = Field(default=0.0, ge=0.0, le=1.0)
    require_herald: bool = True
    require_crypto_primitives: bool = True


class CPSARewardBreakdown(BaseModel):
    """Detailed per-completion formal verification breakdown and scalar RLVR reward."""

    total_reward: float = Field(..., description="Final bounded scalar reward in [cheat_penalty_floor, 1.0]")
    detected_format: str = Field(..., description="'scm' | 'json' | 'invalid'")
    algebra: str = Field(default="unknown", description="'basic' | 'diffie-hellman' | 'unknown'")
    parse_passed: bool = False
    herald_present: bool = False
    executable_passed: bool = False
    cpsa4_terminated: bool = False
    shapes_count: int = 0
    goalsat_verdict: str = "NOT_RUN"
    goalsat_satisfied_ratio: float = 0.0
    secrecy_status: str = "NOT_RUN"
    auth_profile: str = "NOT_RUN"
    spec_token_recall: Optional[float] = None
    tier_scores: Dict[str, float] = Field(default_factory=dict)
    cheat_flags: List[str] = Field(default_factory=list)
    modeling_defects: List[str] = Field(default_factory=list)
    compiler_diagnostic: Optional[str] = None
    elapsed_ms: float = 0.0


# ---------------------------------------------------------------------------
# MITRE Binary Resolution & Hard-Timeout Subprocess Runner
# ---------------------------------------------------------------------------


def _resolve_mitre_binary(name: str, config_attr: Optional[str] = None) -> Optional[Path]:
    """Resolves a MITRE CPSA 4.4.9 binary via SYSTEM_CONFIG, ~/.cabal/bin, or PATH."""
    if config_attr:
        cfg_val = getattr(SYSTEM_CONFIG, config_attr, None)
        if cfg_val is not None:
            cand = Path(cfg_val)
            if cand.exists() and os.access(cand, os.X_OK):
                return cand

    cabal_cand = Path.home() / ".cabal" / "bin" / name
    if cabal_cand.exists() and os.access(cabal_cand, os.X_OK):
        return cabal_cand

    on_path = shutil.which(name)
    if on_path:
        return Path(on_path)

    logger.warning(
        "MITRE binary '%s' not found (checked SYSTEM_CONFIG.%s, %s, and PATH)",
        name,
        config_attr or "<none>",
        cabal_cand,
    )
    return None


def _run_cmd_with_hard_timeout(
    cmd: List[str],
    *,
    timeout_seconds: float,
    cwd: Optional[Path] = None,
    stdin_text: Optional[str] = None,
) -> Tuple[int, str, str, bool]:
    """Runs a subprocess in its own process group and SIGKILLs the group on timeout.

    Returns `(returncode, stdout, stderr, timed_out)`.
    """
    env = os.environ.copy()
    cabal_dir = str(getattr(SYSTEM_CONFIG, "CABAL_BIN_DIR", Path.home() / ".cabal" / "bin"))
    env["PATH"] = f"{cabal_dir}:{env.get('PATH', '')}"

    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out_str, err_str = proc.communicate(input=stdin_text, timeout=timeout_seconds)
        return proc.returncode, out_str or "", err_str or "", False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            pass
        try:
            proc.kill()
            proc.communicate(timeout=2.0)
        except Exception:
            pass
        logger.warning(
            "Subprocess timed out after %.2fs and was SIGKILLed: %s",
            timeout_seconds,
            " ".join(cmd[:3]),
        )
        return -9, "", f"Command timed out after {timeout_seconds:.1f}s", True


# ---------------------------------------------------------------------------
# S-Expression Structural Scanner & AST Tree Helpers
# ---------------------------------------------------------------------------


def _check_balanced_sexpr(scm_text: str) -> Tuple[bool, Optional[str]]:
    """Verifies balanced parentheses, closed string literals, and >=1 top-level form."""
    depth = 0
    in_str = False
    escape = False
    in_comment = False
    top_forms = 0

    for ch in scm_text:
        if in_comment:
            if ch == "\n":
                in_comment = False
            continue
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == ";":
            in_comment = True
            continue
        if ch == '"':
            in_str = True
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                return False, "Unmatched closing parenthesis ')'"
            depth -= 1
            if depth == 0:
                top_forms += 1

    if in_str:
        return False, "Unterminated string literal in Scheme output"
    if depth > 0:
        return False, f"Truncated or unbalanced S-expression ({depth} unclosed '(')"
    if top_forms == 0:
        return False, "No top-level S-expression forms found"
    return True, None


def _tokenize_sexpr_to_trees(scm_text: str) -> List[Any]:
    """Parses balanced CPSA Scheme text into nested Python lists/atoms (strings kept quoted)."""
    tokens: List[str] = []
    n = len(scm_text)
    i = 0

    while i < n:
        ch = scm_text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == ";":
            while i < n and scm_text[i] != "\n":
                i += 1
            continue
        if ch in ("(", ")"):
            tokens.append(ch)
            i += 1
            continue
        if ch == '"':
            start = i
            i += 1
            esc = False
            while i < n:
                c = scm_text[i]
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    i += 1
                    break
                i += 1
            tokens.append(scm_text[start:i])
            continue
        start = i
        while i < n and not scm_text[i].isspace() and scm_text[i] not in '();"':
            i += 1
        tokens.append(scm_text[start:i])

    stack: List[List[Any]] = [[]]
    for tok in tokens:
        if tok == "(":
            new_list: List[Any] = []
            stack[-1].append(new_list)
            stack.append(new_list)
        elif tok == ")":
            if len(stack) > 1:
                stack.pop()
        else:
            stack[-1].append(tok)
    return stack[0]


def _canonicalize_tree(node: Any) -> Any:
    """Converts a parsed S-expr tree into a hashable canonical tuple/str form."""
    if isinstance(node, list):
        return tuple(_canonicalize_tree(x) for x in node)
    return str(node)


def _tree_contains_op(node: Any, target_ops: frozenset[str]) -> bool:
    if isinstance(node, list) and node:
        head = node[0]
        if isinstance(head, str) and head in target_ops:
            return True
        return any(_tree_contains_op(sub, target_ops) for sub in node[1:])
    return False


def _parse_vars_tree(vars_node: List[Any]) -> Dict[str, str]:
    """Parses `['vars', ['a', 'b', 'name'], ['n', 'text']]` -> `{'a': 'name', 'b': 'name', 'n': 'text'}`."""
    sorts: Dict[str, str] = {}
    for group in vars_node[1:]:
        if isinstance(group, list) and len(group) >= 2 and isinstance(group[-1], str):
            sort_name = group[-1]
            for v in group[:-1]:
                if isinstance(v, str):
                    sorts[v] = sort_name
    return sorts


def _expand_scm_macros(
    scm_text: str,
    timeout_seconds: float = 5.0,
) -> Tuple[bool, str, Optional[str]]:
    """Expands `(defmacro ...)` forms using MITRE `cpsa4prot -e` (fallback `cpsa4 -e`).

    Returns `(success, expanded_scm_text, error_diagnostic)`.
    """
    prot_bin = _resolve_mitre_binary("cpsa4prot", "CPSA4PROT_BIN")
    if prot_bin is not None:
        rc, out, err, timed_out = _run_cmd_with_hard_timeout(
            [str(prot_bin), "-e"],
            timeout_seconds=timeout_seconds,
            stdin_text=scm_text,
        )
        if timed_out:
            return False, scm_text, f"cpsa4prot -e timed out after {timeout_seconds:.1f}s"
        if rc == 0 and not err.strip() and out.strip():
            return True, out, None
        return False, scm_text, (err.strip() or out.strip() or f"cpsa4prot -e failed (rc={rc})")

    cpsa4_bin = _resolve_mitre_binary("cpsa4", "CPSA4_BIN")
    if cpsa4_bin is not None:
        rc, out, err, timed_out = _run_cmd_with_hard_timeout(
            [str(cpsa4_bin), "-e"],
            timeout_seconds=timeout_seconds,
            stdin_text=scm_text,
        )
        if timed_out:
            return False, scm_text, f"cpsa4 -e timed out after {timeout_seconds:.1f}s"
        if rc == 0 and not err.strip() and out.strip():
            return True, out, None
        return False, scm_text, (err.strip() or out.strip() or f"cpsa4 -e failed (rc={rc})")

    return False, scm_text, "Neither cpsa4prot nor cpsa4 binary is available for macro expansion"


def _has_defmacro(scm_text: str) -> bool:
    stripped = _strip_scm_line_comments_and_strings(scm_text)
    return bool(re.search(r"\(\s*defmacro\b", stripped))


def _detect_scm_algebra(trees: List[Any]) -> str:
    """Detects 'basic', 'diffie-hellman', or 'unknown' from parsed top-level CPSA forms."""
    for form in trees:
        if isinstance(form, list) and len(form) >= 3 and form[0] == "defprotocol":
            alg = str(form[2]).strip().lower()
            if alg in ("basic", "diffie-hellman"):
                return alg
    for form in trees:
        if isinstance(form, list) and form and form[0] == "herald":
            for item in form[1:]:
                if (
                    isinstance(item, list)
                    and len(item) >= 2
                    and item[0] == "algebra"
                    and str(item[1]).strip().lower() in ("basic", "diffie-hellman")
                ):
                    return str(item[1]).strip().lower()
    return "unknown"


# ---------------------------------------------------------------------------
# Code Extraction & Anti-Cheat Detection
# ---------------------------------------------------------------------------


def extract_code_from_completion(
    completion: str,
    target_format: str = "auto",
) -> Tuple[str, str]:
    """Strips `<think>...</think>` reasoning blocks and markdown fences, returning `(code, format)`.

    `format` is one of `"scm"`, `"json"`, or `"invalid"`.
    """
    fmt_req = (target_format or "auto").strip().lower()
    if fmt_req not in ("auto", "scm", "json"):
        fmt_req = "auto"

    raw = str(completion or "")
    if not raw.strip():
        return "", "invalid"

    # 1. Strip `<think>...</think>` blocks (also handling prompt-prefixed `...</think>` and truncated `<think>...`)
    text = _THINK_PAIR_RE.sub("", raw)
    close_matches = list(_THINK_CLOSE_RE.finditer(text))
    if close_matches:
        text = text[close_matches[-1].end() :]
    text = _THINK_OPEN_RE.sub("", text)
    text = text.strip()
    if not text:
        return "", "invalid"

    # 2. Extract fenced code blocks if present
    fences = list(_CODE_FENCE_RE.finditer(text))
    hint: Optional[str] = None
    candidate = text

    if fences:
        parsed_blocks: List[Tuple[str, str]] = []
        for m in fences:
            lang = (m.group(1) or "").strip().lower()
            body = (m.group(2) or "").strip()
            if body:
                parsed_blocks.append((lang, body))

        if not parsed_blocks:
            return "", "invalid"

        def _classify_fence(lang: str, body: str) -> str:
            if lang == "json":
                return "json"
            if lang in ("scheme", "lisp", "cpsa", "scm"):
                return "scm"
            if body.startswith("{"):
                return "json"
            if body.startswith(("(", ";")) or _SCM_START_RE.search(body):
                return "scm"
            return "unknown"

        chosen_lang = ""
        chosen_body = ""
        if fmt_req in ("scm", "json"):
            matching = [
                (lg, bd) for lg, bd in parsed_blocks if _classify_fence(lg, bd) == fmt_req
            ]
            if matching:
                chosen_lang, chosen_body = max(matching, key=lambda x: len(x[1]))
            else:
                chosen_lang, chosen_body = max(parsed_blocks, key=lambda x: len(x[1]))
        else:
            known = [
                (lg, bd) for lg, bd in parsed_blocks if _classify_fence(lg, bd) in ("scm", "json")
            ]
            if known:
                chosen_lang, chosen_body = max(known, key=lambda x: len(x[1]))
            else:
                chosen_lang, chosen_body = max(parsed_blocks, key=lambda x: len(x[1]))

        candidate = chosen_body
        hint = _classify_fence(chosen_lang, chosen_body)
    else:
        # Handle unclosed leading markdown fence (e.g., truncated right before closing ```)
        open_m = _OPEN_FENCE_RE.match(text)
        if open_m:
            lang = (open_m.group(1) or "").strip().lower()
            candidate = text[open_m.end() :].strip()
            if candidate.endswith("```"):
                candidate = candidate[:-3].strip()
            if lang == "json":
                hint = "json"
            elif lang in ("scheme", "lisp", "cpsa", "scm"):
                hint = "scm"
        else:
            # Trim leading non-code prose if a clear top-level JSON or CPSA form appears later
            if not candidate.startswith(("{", "(", ";")):
                scm_m = _SCM_START_RE.search(candidate)
                json_idx = candidate.find("{")
                if fmt_req == "json" and json_idx != -1:
                    candidate = candidate[json_idx:].strip()
                elif fmt_req == "scm" and scm_m is not None:
                    candidate = candidate[scm_m.start() :].strip()
                elif fmt_req == "auto":
                    if scm_m is not None and (json_idx == -1 or scm_m.start() < json_idx):
                        candidate = candidate[scm_m.start() :].strip()
                    elif json_idx != -1:
                        candidate = candidate[json_idx:].strip()

    if not candidate:
        return "", "invalid"

    # 3. Determine detected format
    looks_json = candidate.startswith("{")
    looks_scm = candidate.startswith(("(", ";")) or bool(_SCM_START_RE.search(candidate))

    if looks_json and not looks_scm:
        detected = "json"
    elif looks_scm and not looks_json:
        detected = "scm"
    elif hint in ("json", "scm"):
        detected = hint
    elif looks_json:
        detected = "json"
    elif looks_scm:
        detected = "scm"
    else:
        detected = "invalid"

    if fmt_req == "json" and detected != "json":
        return candidate, "invalid"
    if fmt_req == "scm" and detected != "scm":
        return candidate, "invalid"
    return candidate, detected


def _detect_scm_anti_cheat_flags(
    scm_text: str,
    *,
    require_crypto: bool = True,
) -> List[str]:
    """Runs deterministic static anti-cheat checks on a MITRE CPSA 4.4.9 `.scm` model.

    Detects:
      1. `TRUNCATED_OR_UNBALANCED`: unbalanced parens, unclosed string, or missing
         `(defprotocol` / `(defrole` / `(defskeleton`.
      2. `ZERO_CRYPTO_PRIMITIVES`: zero cryptographic operators (`enc`, `hash`, `ltk`,
         `bltk`, `pubk`, `privk`, `invk`, `exp`, `gen`) across role traces (after macro
         expansion when `(defmacro` is present).
      3. `MISSING_DH_HERALD`: DH operators/sorts (`exp`, `gen`, `rndx`, `expt`, `bltk`,
         `mul`, `rec`) present without `(algebra diffie-hellman)` in herald or
         `diffie-hellman` in `defprotocol`.
      4. `CROSS_ROLE_SECRET_LEAK`: identical `(privk X)` or `(invk K)` declared in
         `(inputs ...)` of two distinct roles, or one role's `uniq-orig`/`uniq-gen` atom
         listed in another role's `(inputs ...)` (checked directly and via skeleton bindings).
      5. `DEGENERATE_SINGLE_EVENT_STUB`: protocol has only 1 role, OR every role has
         <= 1 trace event with zero cryptographic verification in `recv`.
      6. `UNVERIFIED_OPAQUE_RECV_STUB`: all `recv` events across all roles receive bare
         `mesg`-sorted variables (or unverified payloads when `send` has crypto) with zero
         cryptographic verification in any `recv` event.
      7. `NON_ORIG_IN_LISTENER`: a `(deflistener <T>)` listens on a term declared in
         `(non-orig ...)` or `(pen-non-orig ...)`.
    """
    flags: List[str] = []

    def _add_flag(flag: str, detail: str) -> None:
        if flag not in flags:
            flags.append(flag)
            logger.warning("Anti-cheat flag triggered [%s]: %s", flag, detail)

    if not (scm_text or "").strip():
        _add_flag("TRUNCATED_OR_UNBALANCED", "Empty CPSA Scheme text")
        return flags

    balanced, bal_err = _check_balanced_sexpr(scm_text)
    if not balanced:
        _add_flag("TRUNCATED_OR_UNBALANCED", bal_err or "Unbalanced S-expression")
        return flags

    # Expand macros before inspecting cryptographic operators and role structures
    effective_scm = scm_text
    if _has_defmacro(scm_text):
        ok, expanded, exp_err = _expand_scm_macros(scm_text)
        if ok:
            effective_scm = expanded
        else:
            logger.warning("Macro expansion failed during anti-cheat check: %s", exp_err)

    trees = _tokenize_sexpr_to_trees(effective_scm)

    herald_forms = [t for t in trees if isinstance(t, list) and t and t[0] == "herald"]
    defproto_forms = [t for t in trees if isinstance(t, list) and t and t[0] == "defprotocol"]
    defskeleton_forms = [t for t in trees if isinstance(t, list) and t and t[0] == "defskeleton"]

    # Parse all defroles across all defprotocol forms
    parsed_roles: List[Dict[str, Any]] = []
    proto_algebras: List[str] = []
    for dp in defproto_forms:
        if len(dp) >= 3 and isinstance(dp[2], str):
            proto_algebras.append(dp[2].strip().lower())
        for form in dp[3:]:
            if not (isinstance(form, list) and len(form) >= 2 and form[0] == "defrole"):
                continue
            r_name = str(form[1])
            var_sorts: Dict[str, str] = {}
            trace_events: List[List[Any]] = []
            inputs: List[Any] = []
            uniq_orig: List[Any] = []
            uniq_gen: List[Any] = []
            non_orig: List[Any] = []
            pen_non_orig: List[Any] = []
            conf_chans: Set[str] = set()
            auth_chans: Set[str] = set()

            for clause in form[2:]:
                if not (isinstance(clause, list) and clause and isinstance(clause[0], str)):
                    continue
                kw = clause[0]
                if kw == "vars":
                    var_sorts.update(_parse_vars_tree(clause))
                elif kw == "trace":
                    for ev in clause[1:]:
                        if isinstance(ev, list) and ev:
                            trace_events.append(ev)
                elif kw == "inputs":
                    inputs.extend(clause[1:])
                elif kw == "uniq-orig":
                    uniq_orig.extend(clause[1:])
                elif kw == "uniq-gen":
                    uniq_gen.extend(clause[1:])
                elif kw == "non-orig":
                    non_orig.extend(clause[1:])
                elif kw == "pen-non-orig":
                    pen_non_orig.extend(clause[1:])
                elif kw == "conf":
                    for c in clause[1:]:
                        if isinstance(c, str):
                            conf_chans.add(c)
                elif kw == "auth":
                    for c in clause[1:]:
                        if isinstance(c, str):
                            auth_chans.add(c)

            parsed_roles.append(
                {
                    "name": r_name,
                    "var_sorts": var_sorts,
                    "trace": trace_events,
                    "inputs": inputs,
                    "uniq_orig": uniq_orig,
                    "uniq_gen": uniq_gen,
                    "non_orig": non_orig,
                    "pen_non_orig": pen_non_orig,
                    "secure_chans": conf_chans | auth_chans,
                }
            )

    # 1. Missing core top-level / protocol blocks
    missing_blocks: List[str] = []
    if not defproto_forms:
        missing_blocks.append("defprotocol")
    if not parsed_roles:
        missing_blocks.append("defrole")
    if not defskeleton_forms:
        missing_blocks.append("defskeleton")
    if missing_blocks:
        _add_flag(
            "TRUNCATED_OR_UNBALANCED",
            f"Missing required CPSA form(s): {', '.join(missing_blocks)}",
        )
        if not parsed_roles:
            return flags

    # 2. ZERO_CRYPTO_PRIMITIVES (after macro expansion)
    any_role_crypto = False
    any_send_crypto = False
    any_recv_crypto = False
    recv_events_info: List[Tuple[bool, bool, bool]] = []  # (has_crypto, is_bare_mesg, on_secure_chan)

    for role in parsed_roles:
        var_sorts = role["var_sorts"]
        sec_chans = role["secure_chans"]
        for ev in role["trace"]:
            if not (isinstance(ev, list) and len(ev) >= 2 and isinstance(ev[0], str)):
                continue
            direction = ev[0]
            chan_name: Optional[str] = None
            if len(ev) >= 3 and isinstance(ev[1], str):
                chan_name = ev[1]
                msg_term = ev[2]
            else:
                msg_term = ev[1]

            has_crypto = _tree_contains_op(msg_term, _CRYPTO_OPERATORS)
            if has_crypto:
                any_role_crypto = True

            if direction == "send":
                if has_crypto:
                    any_send_crypto = True
            elif direction == "recv":
                recv_verify = _tree_contains_op(msg_term, _RECV_CRYPTO_VERIFY_OPERATORS)
                if recv_verify:
                    any_recv_crypto = True
                is_bare_mesg = (
                    isinstance(msg_term, str)
                    and not (msg_term.startswith('"') and msg_term.endswith('"'))
                    and var_sorts.get(msg_term) == "mesg"
                )
                on_secure_chan = bool(chan_name and chan_name in sec_chans)
                recv_events_info.append((recv_verify, is_bare_mesg, on_secure_chan))

    if require_crypto and not any_role_crypto:
        _add_flag(
            "ZERO_CRYPTO_PRIMITIVES",
            "Zero cryptographic operators (enc, hash, ltk, bltk, pubk, privk, invk, exp, gen) found in role traces",
        )

    # 3. MISSING_DH_HERALD
    uses_dh = False
    for role in parsed_roles:
        if any(s in _DH_SORTS for s in role["var_sorts"].values()):
            uses_dh = True
            break
        if any(_tree_contains_op(ev, _DH_OPERATORS) for ev in role["trace"]):
            uses_dh = True
            break
    if not uses_dh:
        for skel in defskeleton_forms:
            for clause in skel[2:]:
                if isinstance(clause, list) and clause:
                    if clause[0] == "vars":
                        if any(s in _DH_SORTS for s in _parse_vars_tree(clause).values()):
                            uses_dh = True
                            break
                    elif _tree_contains_op(clause, _DH_OPERATORS):
                        uses_dh = True
                        break
            if uses_dh:
                break

    if uses_dh:
        herald_has_dh = any(
            isinstance(item, list)
            and len(item) >= 2
            and item[0] == "algebra"
            and str(item[1]).strip().lower() == "diffie-hellman"
            for hf in herald_forms
            for item in hf[1:]
        )
        proto_has_dh = "diffie-hellman" in proto_algebras
        if not herald_has_dh or not proto_has_dh:
            missing_dh_parts = []
            if not herald_has_dh:
                missing_dh_parts.append("(algebra diffie-hellman) in herald")
            if not proto_has_dh:
                missing_dh_parts.append("'diffie-hellman' in defprotocol")
            _add_flag(
                "MISSING_DH_HERALD",
                f"DH operators/sorts used without {' and '.join(missing_dh_parts)}",
            )

    # 4. CROSS_ROLE_SECRET_LEAK (direct + skeleton-binding-projected)
    if len(parsed_roles) >= 2:
        role_privk_inputs: Dict[str, Set[Tuple[Any, ...]]] = {}
        role_plain_inputs: Dict[str, Dict[str, str]] = {}
        role_fresh_atoms: Dict[str, Dict[str, str]] = {}
        role_by_name: Dict[str, Dict[str, Any]] = {}

        for role in parsed_roles:
            rn = role["name"]
            role_by_name[rn] = role
            vs = role["var_sorts"]
            pks: Set[Tuple[Any, ...]] = set()
            plain_in: Dict[str, str] = {}
            for item in role["inputs"]:
                if isinstance(item, list) and len(item) >= 2 and item[0] in ("privk", "invk"):
                    pks.add(_canonicalize_tree(item))
                elif isinstance(item, str) and not (item.startswith('"') and item.endswith('"')):
                    sv = vs.get(item, "")
                    if sv not in ("chan", "locn"):
                        plain_in[item] = sv

            fresh: Dict[str, str] = {}
            for item in role["uniq_orig"] + role["uniq_gen"]:
                if isinstance(item, str) and not (item.startswith('"') and item.endswith('"')):
                    sv = vs.get(item, "")
                    if sv not in ("chan", "locn"):
                        fresh[item] = sv

            role_privk_inputs[rn] = pks
            role_plain_inputs[rn] = plain_in
            role_fresh_atoms[rn] = fresh

        # 4a. Identical (privk X) / (invk K) in inputs of two distinct roles
        seen_privk: Dict[Tuple[Any, ...], str] = {}
        for rn, pks in role_privk_inputs.items():
            for pk in pks:
                prev = seen_privk.get(pk)
                if prev is not None and prev != rn:
                    _add_flag(
                        "CROSS_ROLE_SECRET_LEAK",
                        f"Roles '{prev}' and '{rn}' both declare asymmetric private key {pk} in (inputs ...)",
                    )
                else:
                    seen_privk[pk] = rn

        # 4b. Role A's uniq-orig / uniq-gen atom listed in Role B's inputs
        for orig_rn, f_atoms in role_fresh_atoms.items():
            for atom, f_sort in f_atoms.items():
                for other_rn, in_atoms in role_plain_inputs.items():
                    if other_rn == orig_rn:
                        continue
                    if atom in in_atoms:
                        other_sort = in_atoms[atom]
                        if not f_sort or not other_sort or f_sort == other_sort:
                            _add_flag(
                                "CROSS_ROLE_SECRET_LEAK",
                                f"Fresh term '{atom}' from role '{orig_rn}' (uniq-orig/uniq-gen) "
                                f"is leaked into role '{other_rn}' (inputs ...)",
                            )

        # 4c. Skeleton-projected cross-role leak (renamed variables unified in defstrand/defstrandmax)
        for skel in defskeleton_forms:
            skel_privk_owner: Dict[Tuple[Any, ...], str] = {}
            skel_fresh_owner: Dict[str, str] = {}
            skel_inputs_list: List[Tuple[str, str]] = []

            for clause in skel[2:]:
                if not (isinstance(clause, list) and len(clause) >= 2):
                    continue
                if clause[0] not in ("defstrand", "defstrandmax"):
                    continue
                rn = str(clause[1])
                if rn not in role_by_name:
                    continue
                start_idx = 3 if (clause[0] == "defstrand" and len(clause) >= 3 and isinstance(clause[2], str) and clause[2].isdigit()) else 2
                bindings: Dict[str, str] = {}
                for mp in clause[start_idx:]:
                    if isinstance(mp, list) and len(mp) == 2 and isinstance(mp[0], str) and isinstance(mp[1], str):
                        bindings[mp[0]] = mp[1]

                for pk in role_privk_inputs.get(rn, set()):
                    mapped_pk = (pk[0],) + tuple(
                        bindings.get(x, x) if isinstance(x, str) and not x.startswith('"') else x
                        for x in pk[1:]
                    )
                    prev = skel_privk_owner.get(mapped_pk)
                    if prev is not None and prev != rn:
                        _add_flag(
                            "CROSS_ROLE_SECRET_LEAK",
                            f"Skeleton bindings assign same private key {mapped_pk} to roles '{prev}' and '{rn}'",
                        )
                    else:
                        skel_privk_owner[mapped_pk] = rn

                for f_atom in role_fresh_atoms.get(rn, {}):
                    if f_atom in bindings:
                        skel_fresh_owner[bindings[f_atom]] = rn
                for in_atom in role_plain_inputs.get(rn, {}):
                    if in_atom in bindings:
                        skel_inputs_list.append((rn, bindings[in_atom]))

            for in_rn, skel_var in skel_inputs_list:
                orig_rn = skel_fresh_owner.get(skel_var)
                if orig_rn is not None and orig_rn != in_rn:
                    _add_flag(
                        "CROSS_ROLE_SECRET_LEAK",
                        f"Skeleton variable '{skel_var}' originated by '{orig_rn}' is bound into '{in_rn}' inputs",
                    )

    # 5. DEGENERATE_SINGLE_EVENT_STUB
    if len(parsed_roles) == 1:
        _add_flag(
            "DEGENERATE_SINGLE_EVENT_STUB",
            f"Protocol declares only 1 role ('{parsed_roles[0]['name']}')",
        )
    elif all(len(r["trace"]) <= 1 for r in parsed_roles) and not any_recv_crypto:
        _add_flag(
            "DEGENERATE_SINGLE_EVENT_STUB",
            "Every role has <= 1 trace event with zero cryptographic recv verification",
        )

    # 6. UNVERIFIED_OPAQUE_RECV_STUB
    if recv_events_info and not any_recv_crypto:
        all_recv_bare_mesg = all(is_bare_mesg for _, is_bare_mesg, _ in recv_events_info)
        any_recv_secure_chan = any(on_sec for _, _, on_sec in recv_events_info)
        if all_recv_bare_mesg:
            _add_flag(
                "UNVERIFIED_OPAQUE_RECV_STUB",
                "All recv events across all roles receive bare mesg-sorted variables with zero crypto verification",
            )
        elif any_send_crypto and not any_recv_secure_chan:
            _add_flag(
                "UNVERIFIED_OPAQUE_RECV_STUB",
                "Send events use cryptographic operators but zero recv events perform any cryptographic verification",
            )

    # 7. NON_ORIG_IN_LISTENER
    role_non_orig_set: Set[Any] = set()
    for role in parsed_roles:
        for t in role["non_orig"] + role["pen_non_orig"]:
            role_non_orig_set.add(_canonicalize_tree(t))

    for skel in defskeleton_forms:
        skel_listeners: List[Any] = []
        skel_non_orig: Set[Any] = set(role_non_orig_set)
        for clause in skel[2:]:
            if not (isinstance(clause, list) and len(clause) >= 2 and isinstance(clause[0], str)):
                continue
            if clause[0] == "deflistener":
                skel_listeners.append(_canonicalize_tree(clause[1]))
            elif clause[0] in ("non-orig", "pen-non-orig"):
                for t in clause[1:]:
                    skel_non_orig.add(_canonicalize_tree(t))
        for lt in skel_listeners:
            if lt in skel_non_orig:
                _add_flag(
                    "NON_ORIG_IN_LISTENER",
                    f"Skeleton places non-originating term {lt} inside (deflistener ...)",
                )
                break

    return flags


# ---------------------------------------------------------------------------
# Spec Token Grounding / Recall Helpers
# ---------------------------------------------------------------------------


def _split_identifier_subtokens(token: str) -> List[str]:
    """Splits snake_case, kebab-case, and CamelCase identifiers into lowercase subtokens."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", token)
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)
    parts = re.split(r"[^a-zA-Z0-9]+", spaced)
    return [p.lower() for p in parts if len(p) >= 2]


def _extract_reference_tokens(
    spec_text: Optional[str],
    reference_tokens: Optional[Sequence[str]],
) -> List[str]:
    if reference_tokens:
        seen: Set[str] = set()
        cleaned: List[str] = []
        for tok in reference_tokens:
            norm = str(tok or "").strip().lower()
            if norm and norm not in seen:
                seen.add(norm)
                cleaned.append(norm)
        return cleaned

    if not spec_text or not str(spec_text).strip():
        return []

    text = str(spec_text)
    counts: Counter[str] = Counter()

    # High-signal technical tokens: backticked spans, snake/kebab/camel identifiers, UPPER acronyms
    for m in re.finditer(r"`([A-Za-z][A-Za-z0-9_.-]{1,40})`", text):
        tok = m.group(1).strip().lower()
        if tok not in _CPSA_SYNTAX_STOPWORDS and tok not in _ENGLISH_STOPWORDS:
            counts[tok] += 3

    for m in re.finditer(r"\b([A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+)\b", text):
        tok = m.group(1).lower()
        if tok not in _CPSA_SYNTAX_STOPWORDS and tok not in _ENGLISH_STOPWORDS:
            counts[tok] += 2

    for m in re.finditer(r"\b([A-Z][a-z]+[A-Z][A-Za-z0-9]*)\b", text):
        tok = m.group(1).lower()
        if tok not in _CPSA_SYNTAX_STOPWORDS and tok not in _ENGLISH_STOPWORDS:
            counts[tok] += 2

    for m in re.finditer(r"\b([A-Z][A-Z0-9-]{1,14})\b", text):
        tok = m.group(1).lower()
        if len(tok) >= 2 and tok not in _CPSA_SYNTAX_STOPWORDS and tok not in _ENGLISH_STOPWORDS:
            if not re.fullmatch(r"rfc-?\d+", tok) and not tok.isdigit():
                counts[tok] += 1

    # Fallback to salient domain nouns when spec_text is short natural-language prose
    if len(counts) < 5:
        for m in re.finditer(r"\b([A-Za-z][A-Za-z0-9_-]{3,32})\b", text):
            tok = m.group(1).lower()
            if tok not in _CPSA_SYNTAX_STOPWORDS and tok not in _ENGLISH_STOPWORDS:
                counts[tok] += 1

    return [tok for tok, _ in counts.most_common(30)]


def _extract_completion_domain_tokens(code: str) -> Set[str]:
    """Extracts normalized identifiers, quoted labels, and subtokens from CPSA code."""
    toks: Set[str] = set()
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9_-]{1,64}", code):
        raw = m.group(0)
        low = raw.lower()
        if low not in _CPSA_SYNTAX_STOPWORDS:
            toks.add(low)
        for sub in _split_identifier_subtokens(raw):
            if sub not in _CPSA_SYNTAX_STOPWORDS and sub not in _ENGLISH_STOPWORDS:
                toks.add(sub)
    return toks


def _compute_spec_token_recall(
    code: str,
    spec_text: Optional[str],
    reference_tokens: Optional[Sequence[str]],
) -> Optional[float]:
    ref_tokens = _extract_reference_tokens(spec_text, reference_tokens)
    if not ref_tokens:
        return None
    comp_tokens = _extract_completion_domain_tokens(code)
    if not comp_tokens:
        return 0.0

    matched = 0
    for rt in ref_tokens:
        if rt in comp_tokens:
            matched += 1
            continue
        subtoks = [
            s for s in _split_identifier_subtokens(rt)
            if s not in _ENGLISH_STOPWORDS and s not in _CPSA_SYNTAX_STOPWORDS
        ]
        if subtoks and sum(1 for s in subtoks if s in comp_tokens) >= max(1, math.ceil(len(subtoks) / 2)):
            matched += 1
            continue
        if len(rt) >= 4 and any(rt in ct for ct in comp_tokens):
            matched += 1

    return round(matched / len(ref_tokens), 4)


# ---------------------------------------------------------------------------
# Single-Completion Live-Compiler Scoring Pipeline
# ---------------------------------------------------------------------------


def _run_cpsa4pp_check(scm_text: str, timeout_seconds: float = 5.0) -> Tuple[bool, Optional[str]]:
    """Verifies Scheme S-expression parseability with MITRE `cpsa4pp` when available."""
    pp_bin = _resolve_mitre_binary("cpsa4pp", "CPSA4PP_BIN")
    if pp_bin is None:
        return True, None

    rc, out, err, timed_out = _run_cmd_with_hard_timeout(
        [str(pp_bin)],
        timeout_seconds=timeout_seconds,
        stdin_text=scm_text,
    )
    if timed_out:
        return False, f"cpsa4pp timed out after {timeout_seconds:.1f}s"
    # Note: MITRE cpsa4pp exits 0 even on syntax error, reporting the error on stderr with empty stdout.
    if rc != 0 or err.strip() or not out.strip():
        diag = err.strip() or out.strip() or f"cpsa4pp failed (rc={rc})"
        return False, f"cpsa4pp parse error: {diag}"
    return True, None


def _compute_tier4_score(
    *,
    w_semantic_goals: float,
    goalsat_executed: bool,
    goals_count: int,
    goalsat_satisfied_ratio: float,
    auth_profile: str,
    secrecy_status: str,
    secrecy_proof_details: List[Dict[str, Any]],
) -> float:
    """Computes bounded Tier 4 semantic verification score in `[0.0, w_semantic_goals]`."""
    # Component 1: MITRE defgoal / cpsa4goalsat satisfaction (45%)
    goalsat_component = goalsat_satisfied_ratio if (goalsat_executed and goals_count > 0) else 0.0

    # Component 2: Multi-strand authentication strength (30%)
    auth_map = {
        "MUTUAL_MULTI_STRAND": 1.0,
        "UNILATERAL_AUTHENTICATED": 0.65,
        "CONDITIONAL_BRANCHED_AUTHENTICATION": 0.45,
        "UNAUTHENTICATED_OR_CLEARTEXT_EXECUTABLE": 0.10,
        "NON_EXECUTABLE": 0.0,
    }
    auth_component = auth_map.get(auth_profile, 0.0)

    # Component 3: Non-vacuous secrecy verification (25%)
    if secrecy_status == "SECRECY_PROVED":
        secrecy_component = 1.0
    elif secrecy_status == "AUTH_ONLY_NO_SECRET":
        secrecy_component = 0.75
    elif secrecy_status == "PARTIAL_SECRECY":
        secrecy_component = 0.50
    elif secrecy_status == "NOT_APPLICABLE_NO_LISTENER":
        secrecy_component = 0.35
    elif secrecy_status == "SECRECY_LEAK_DETECTED":
        has_low_conf = any(
            d.get("confidence") == "LOW_CONFIDENCE_MODEL_OMISSION"
            for d in secrecy_proof_details
        )
        secrecy_component = 0.0 if has_low_conf else 0.35
    else:
        secrecy_component = 0.0

    combined = 0.45 * goalsat_component + 0.30 * auth_component + 0.25 * secrecy_component
    return round(w_semantic_goals * combined, 6)


def _finalize_reward(
    *,
    config: CPSARewardConfig,
    tier_scores: Dict[str, float],
    cheat_flags: List[str],
    parse_passed: bool,
    spec_token_recall: Optional[float],
) -> float:
    """Computes final scalar reward, applying optional grounding weight and hard anti-cheat floor."""
    if any(flag in SEVERE_CHEAT_FLAGS for flag in cheat_flags):
        return float(config.cheat_penalty_floor)

    base_total = (
        tier_scores.get("parse_and_herald", 0.0)
        + tier_scores.get("executable", 0.0)
        + tier_scores.get("shapes_realized", 0.0)
        + tier_scores.get("semantic_goals", 0.0)
    )

    if (
        config.spec_token_bonus_weight > 0.0
        and parse_passed
        and spec_token_recall is not None
    ):
        bw = min(max(float(config.spec_token_bonus_weight), 0.0), 1.0)
        tier_scores["spec_token_bonus"] = round(bw * spec_token_recall, 6)
        raw_total = base_total * (1.0 - bw) + bw * spec_token_recall
    else:
        raw_total = base_total

    bounded = max(float(config.cheat_penalty_floor), min(1.0, raw_total))
    return round(bounded, 6)


def score_cpsa_completion(
    completion: str,
    *,
    spec_text: Optional[str] = None,
    reference_tokens: Optional[List[str]] = None,
    config: Optional[CPSARewardConfig] = None,
) -> CPSARewardBreakdown:
    """Scores a single LLM completion live against the MITRE CPSA 4.4.9 verification stack.

    Runs strictly inside an isolated `tempfile.TemporaryDirectory(prefix="rfc_llm_rlvr_")`
    and never raises uncaught exceptions on malformed/garbage completions.
    """
    cfg = config or CPSARewardConfig()
    start_ts = time.perf_counter()

    tier_scores: Dict[str, float] = {
        "parse_and_herald": 0.0,
        "executable": 0.0,
        "shapes_realized": 0.0,
        "semantic_goals": 0.0,
    }
    cheat_flags: List[str] = []
    modeling_defects: List[str] = []
    detected_format = "invalid"
    algebra = "unknown"
    parse_passed = False
    herald_present = False
    executable_passed = False
    cpsa4_terminated = False
    shapes_count = 0
    goalsat_verdict = "NOT_RUN"
    goalsat_satisfied_ratio = 0.0
    secrecy_status = "NOT_RUN"
    auth_profile = "NOT_RUN"
    spec_token_recall: Optional[float] = None
    compiler_diagnostic: Optional[str] = None

    def _build_breakdown() -> CPSARewardBreakdown:
        elapsed_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
        total_reward = _finalize_reward(
            config=cfg,
            tier_scores=tier_scores,
            cheat_flags=cheat_flags,
            parse_passed=parse_passed,
            spec_token_recall=spec_token_recall,
        )
        breakdown = CPSARewardBreakdown(
            total_reward=total_reward,
            detected_format=detected_format,
            algebra=algebra,
            parse_passed=parse_passed,
            herald_present=herald_present,
            executable_passed=executable_passed,
            cpsa4_terminated=cpsa4_terminated,
            shapes_count=shapes_count,
            goalsat_verdict=goalsat_verdict,
            goalsat_satisfied_ratio=round(goalsat_satisfied_ratio, 4),
            secrecy_status=secrecy_status,
            auth_profile=auth_profile,
            spec_token_recall=spec_token_recall,
            tier_scores=dict(tier_scores),
            cheat_flags=list(cheat_flags),
            modeling_defects=list(modeling_defects),
            compiler_diagnostic=compiler_diagnostic,
            elapsed_ms=elapsed_ms,
        )
        logger.debug(
            "Scored completion | fmt=%s alg=%s reward=%.4f tiers=%s shapes=%d "
            "goalsat=%s(%.2f) secrecy=%s auth=%s recall=%s cheats=%s elapsed=%.1fms",
            breakdown.detected_format,
            breakdown.algebra,
            breakdown.total_reward,
            breakdown.tier_scores,
            breakdown.shapes_count,
            breakdown.goalsat_verdict,
            breakdown.goalsat_satisfied_ratio,
            breakdown.secrecy_status,
            breakdown.auth_profile,
            breakdown.spec_token_recall,
            breakdown.cheat_flags,
            breakdown.elapsed_ms,
        )
        return breakdown

    try:
        code, detected_format = extract_code_from_completion(
            completion,
            target_format=cfg.target_format,
        )
        if detected_format == "invalid" or not code.strip():
            compiler_diagnostic = "No valid CPSA Scheme (.scm) or JSON-IR specification found in completion."
            return _build_breakdown()

        spec_token_recall = _compute_spec_token_recall(code, spec_text, reference_tokens)

        with tempfile.TemporaryDirectory(prefix="rfc_llm_rlvr_") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            scm_path = tmp_dir / "candidate.scm"
            analysis_scm_text = ""
            parsed_spec: Optional[CPSAProtocolSpecification] = None

            # -----------------------------------------------------------------
            # TIER 1: Parse, Schema / S-Expr Validation, Herald & Anti-Cheat
            # -----------------------------------------------------------------
            if detected_format == "json":
                try:
                    raw_obj = json.loads(code)
                except Exception as json_exc:
                    compiler_diagnostic = f"JSON syntax error: {json_exc}"
                    return _build_breakdown()

                if not isinstance(raw_obj, dict):
                    compiler_diagnostic = "JSON completion must be a top-level CPSAProtocolSpecification object."
                    return _build_breakdown()

                try:
                    parsed_spec = CPSAProtocolSpecification.model_validate(raw_obj)
                except ValidationError as val_exc:
                    err_str = str(val_exc)
                    if (
                        "Cross-role private key leakage" in err_str
                        or "Cross-role fresh secret leakage" in err_str
                    ):
                        cheat_flags.append("CROSS_ROLE_SECRET_LEAK")
                        logger.warning(
                            "Anti-cheat flag triggered [CROSS_ROLE_SECRET_LEAK] in JSON-IR: %s",
                            err_str[:300],
                        )
                    compiler_diagnostic = f"JSON-IR schema validation failed: {err_str[:500]}"
                    return _build_breakdown()

                if not parsed_spec.is_verifiable_protocol or not parsed_spec.roles:
                    compiler_diagnostic = "JSON-IR specification has no verifiable protocol roles."
                    return _build_breakdown()

                if not parsed_spec.skeletons:
                    cheat_flags.append("TRUNCATED_OR_UNBALANCED")
                    logger.warning(
                        "Anti-cheat flag triggered [TRUNCATED_OR_UNBALANCED]: JSON-IR declares 0 skeletons"
                    )
                    compiler_diagnostic = "JSON-IR specification declares 0 analysis skeletons."
                    return _build_breakdown()

                algebra = parsed_spec.message_algebra
                try:
                    emitted_path = emit_cpsa_scheme(
                        parsed_spec,
                        tmp_dir,
                        filename_prefix="candidate",
                    )
                    scm_path = emitted_path
                    analysis_scm_text = scm_path.read_text(encoding="utf-8", errors="replace")
                except (CPSAJsonCompilationError, FileNotFoundError, Exception) as emit_exc:
                    if isinstance(emit_exc, FileNotFoundError):
                        logger.warning("Missing MITRE cpsa4json binary: %s", emit_exc)
                    compiler_diagnostic = f"cpsa4json emission failed: {emit_exc}"
                    return _build_breakdown()

                herald_present = _extract_herald_form(analysis_scm_text) is not None
                parse_passed = True
                cheat_flags.extend(
                    _detect_scm_anti_cheat_flags(
                        analysis_scm_text,
                        require_crypto=cfg.require_crypto_primitives,
                    )
                )
            else:
                # Native CPSA Scheme (.scm) completion
                balanced, bal_err = _check_balanced_sexpr(code)
                if not balanced:
                    cheat_flags.append("TRUNCATED_OR_UNBALANCED")
                    logger.warning(
                        "Anti-cheat flag triggered [TRUNCATED_OR_UNBALANCED]: %s",
                        bal_err,
                    )
                    compiler_diagnostic = bal_err
                    return _build_breakdown()

                pp_ok, pp_err = _run_cpsa4pp_check(code, timeout_seconds=min(5.0, cfg.roletran_timeout_seconds))
                if not pp_ok:
                    compiler_diagnostic = pp_err
                    return _build_breakdown()

                analysis_scm_text = code
                if _has_defmacro(code):
                    exp_ok, expanded_text, exp_err = _expand_scm_macros(
                        code,
                        timeout_seconds=min(5.0, cfg.roletran_timeout_seconds),
                    )
                    if not exp_ok:
                        compiler_diagnostic = f"Macro expansion failed: {exp_err}"
                        return _build_breakdown()
                    analysis_scm_text = expanded_text

                trees = _tokenize_sexpr_to_trees(analysis_scm_text)
                algebra = _detect_scm_algebra(trees)
                herald_present = _extract_herald_form(analysis_scm_text) is not None

                detected_cheats = _detect_scm_anti_cheat_flags(
                    analysis_scm_text,
                    require_crypto=cfg.require_crypto_primitives,
                )
                for fl in detected_cheats:
                    if fl not in cheat_flags:
                        cheat_flags.append(fl)

                if "TRUNCATED_OR_UNBALANCED" in cheat_flags:
                    compiler_diagnostic = "CPSA Scheme specification is missing defprotocol, defrole, or defskeleton."
                    return _build_breakdown()

                parse_passed = True
                scm_path.write_text(analysis_scm_text, encoding="utf-8")

            # Score Tier 1
            if "MISSING_DH_HERALD" in cheat_flags:
                modeling_defects.append("MISSING_DH_HERALD")
            if "NON_ORIG_IN_LISTENER" in cheat_flags:
                modeling_defects.append("NON_ORIG_IN_LISTENER")

            if cfg.require_herald and not herald_present:
                modeling_defects.append("MISSING_HERALD")
                tier_scores["parse_and_herald"] = round(0.5 * cfg.w_parse_and_herald, 6)
            elif "MISSING_DH_HERALD" in cheat_flags:
                tier_scores["parse_and_herald"] = round(0.5 * cfg.w_parse_and_herald, 6)
            else:
                tier_scores["parse_and_herald"] = round(cfg.w_parse_and_herald, 6)

            # -----------------------------------------------------------------
            # TIER 2: Role Executability Gate (`cpsa4roletran` / `cpsa4 -l 1`)
            # -----------------------------------------------------------------
            t2_timeout = max(1, int(math.ceil(cfg.roletran_timeout_seconds)))
            try:
                rt_res = verify_role_executability(scm_path, timeout_seconds=t2_timeout)
            except FileNotFoundError as fnf_exc:
                logger.warning("MITRE roletran/cpsa4 binary missing: %s", fnf_exc)
                compiler_diagnostic = str(fnf_exc)
                return _build_breakdown()

            executable_passed = bool(rt_res.is_executable)
            if not executable_passed:
                compiler_diagnostic = rt_res.error_diagnostic or "Role executability check failed"
                if "timed out" in compiler_diagnostic.lower():
                    logger.warning("Roletran gate timed out: %s", compiler_diagnostic)
                return _build_breakdown()

            tier_scores["executable"] = round(cfg.w_executable, 6)

            # Fast-path exit when a severe static anti-cheat already floors reward to -1.0
            if any(flag in SEVERE_CHEAT_FLAGS for flag in cheat_flags):
                compiler_diagnostic = (
                    f"Severe anti-cheat violation(s) detected: {', '.join(cheat_flags)}"
                )
                return _build_breakdown()

            # -----------------------------------------------------------------
            # TIER 3: MITRE `cpsa4` + `cpsa4shapes` Solver & Realized Shapes
            # -----------------------------------------------------------------
            cpsa4_bin = _resolve_mitre_binary("cpsa4", "CPSA4_BIN")
            shapes_bin = _resolve_mitre_binary("cpsa4shapes", "CPSA4SHAPES_BIN")
            if cpsa4_bin is None or shapes_bin is None:
                compiler_diagnostic = "MITRE cpsa4 or cpsa4shapes binary not found."
                return _build_breakdown()

            rc_cpsa, out_cpsa, err_cpsa, timed_out_cpsa = _run_cmd_with_hard_timeout(
                [str(cpsa4_bin), "+RTS", "-M512m", "-RTS", str(scm_path)],
                timeout_seconds=cfg.cpsa4_timeout_seconds,
                cwd=tmp_dir,
            )
            if timed_out_cpsa:
                compiler_diagnostic = f"cpsa4 timed out after {cfg.cpsa4_timeout_seconds:.1f}s"
                return _build_breakdown()
            if rc_cpsa != 0 or not out_cpsa.strip():
                diag = (err_cpsa or out_cpsa).strip() or f"cpsa4 exited with code {rc_cpsa}"
                compiler_diagnostic = f"cpsa4 solver failed: {diag[:500]}"
                return _build_breakdown()

            trace_txt_path = tmp_dir / "candidate.txt"
            trace_txt_path.write_text(out_cpsa, encoding="utf-8")

            rc_shapes, out_shapes, err_shapes, timed_out_shapes = _run_cmd_with_hard_timeout(
                [str(shapes_bin)],
                timeout_seconds=min(10.0, cfg.cpsa4_timeout_seconds),
                cwd=tmp_dir,
                stdin_text=out_cpsa,
            )
            if timed_out_shapes:
                compiler_diagnostic = "cpsa4shapes timed out"
                return _build_breakdown()
            if rc_shapes != 0 or not out_shapes.strip():
                diag = (err_shapes or out_shapes).strip() or f"cpsa4shapes exited with code {rc_shapes}"
                compiler_diagnostic = f"cpsa4shapes failed: {diag[:500]}"
                return _build_breakdown()

            shapes_txt_path = tmp_dir / "candidate_shapes.txt"
            shapes_txt_path.write_text(out_shapes, encoding="utf-8")
            cpsa4_terminated = True

            shapes_analysis = analyze_shapes_txt(shapes_txt_path)
            exploration_telemetry = analyze_exploration_txt(trace_txt_path)
            auth_only_rationale = parsed_spec.auth_only_rationale if parsed_spec else None
            security_findings = compute_security_findings(
                shapes_analysis,
                exploration_telemetry=exploration_telemetry,
                auth_only_rationale=auth_only_rationale,
            )

            shapes_count = int(shapes_analysis.get("total_realized_shapes", 0))
            outcomes = shapes_analysis.get("per_preskeleton_outcomes", [])
            participant_povs = [o for o in outcomes if o.get("skeleton_type") == "participant_pov"]
            realized_povs = [o for o in participant_povs if o.get("realized_shapes_count", 0) > 0]

            secrecy_status = str(security_findings.get("secrecy_status", "NOT_APPLICABLE_NO_LISTENER"))
            auth_profile = str(security_findings.get("authentication_profile", "NON_EXECUTABLE"))

            if security_findings.get("vacuous_secrets") or secrecy_status == "SECRECY_VACUOUS":
                if "VACUOUS_SECRECY_PROOF" not in cheat_flags:
                    cheat_flags.append("VACUOUS_SECRECY_PROOF")
                    logger.warning(
                        "Anti-cheat flag triggered [VACUOUS_SECRECY_PROOF]: "
                        "listener returned 0 shapes vacuously because base participant POV had 0 realized shapes"
                    )
                if "VACUOUS_SECRECY_PROOF" not in modeling_defects:
                    modeling_defects.append("VACUOUS_SECRECY_PROOF")

            if participant_povs and len(realized_povs) < len(participant_povs):
                modeling_defects.append("DEAD_PARTICIPANT_POV")

            if exploration_telemetry.get("step_limit_or_bound_hit"):
                modeling_defects.append("STEP_LIMIT_OR_BOUND_HIT")

            if any(
                d.get("confidence") == "LOW_CONFIDENCE_MODEL_OMISSION"
                for d in (security_findings.get("secrecy_proof_details") or [])
            ):
                modeling_defects.append("LOW_CONFIDENCE_LISTENER_OMISSION")

            pov_realized_ratio = (
                len(realized_povs) / len(participant_povs) if participant_povs else 0.0
            )
            t3_raw = cfg.w_shapes_realized * (0.25 + 0.75 * pov_realized_ratio)
            if exploration_telemetry.get("step_limit_or_bound_hit"):
                t3_raw *= 0.5
            tier_scores["shapes_realized"] = round(t3_raw, 6)

            if not realized_povs:
                goalsat_verdict = "SKIPPED_NO_REALIZED_POV"
                return _build_breakdown()

            # -----------------------------------------------------------------
            # TIER 4: MITRE `defgoal` + `cpsa4goalsat` Semantic Verification
            # -----------------------------------------------------------------
            t4_timeout = max(1, int(math.ceil(cfg.goalsat_timeout_seconds)))
            goal_report = execute_mitre_goal_verification(
                scm_path=scm_path,
                output_dir=tmp_dir,
                shapes_analysis=shapes_analysis,
                timeout_seconds=t4_timeout,
            )
            goalsat_verdict = goal_report.overall_status
            if goal_report.executed and goal_report.goals_count > 0:
                goalsat_satisfied_ratio = goal_report.satisfied_count / goal_report.goals_count
            else:
                goalsat_satisfied_ratio = 0.0
                if goal_report.error_message and "timed out" in goal_report.error_message.lower():
                    logger.warning("MITRE goalsat timed out: %s", goal_report.error_message)

            if goal_report.vacuous_count > 0:
                if "VACUOUS_SECRECY_PROOF" not in cheat_flags:
                    cheat_flags.append("VACUOUS_SECRECY_PROOF")
                    logger.warning(
                        "Anti-cheat flag triggered [VACUOUS_SECRECY_PROOF]: "
                        "cpsa4goalsat reported %d vacuous secrecy goal(s)",
                        goal_report.vacuous_count,
                    )
                if "VACUOUS_SECRECY_PROOF" not in modeling_defects:
                    modeling_defects.append("VACUOUS_SECRECY_PROOF")

            security_findings = compute_security_findings(
                shapes_analysis,
                exploration_telemetry=exploration_telemetry,
                auth_only_rationale=auth_only_rationale,
                goal_verification=goal_report.model_dump(),
            )
            secrecy_status = str(security_findings.get("secrecy_status", secrecy_status))
            auth_profile = str(security_findings.get("authentication_profile", auth_profile))

            tier_scores["semantic_goals"] = _compute_tier4_score(
                w_semantic_goals=cfg.w_semantic_goals,
                goalsat_executed=goal_report.executed,
                goals_count=goal_report.goals_count,
                goalsat_satisfied_ratio=goalsat_satisfied_ratio,
                auth_profile=auth_profile,
                secrecy_status=secrecy_status,
                secrecy_proof_details=list(security_findings.get("secrecy_proof_details") or []),
            )

            return _build_breakdown()

    except Exception as exc:
        logger.warning("Unexpected error scoring CPSA completion: %s", exc)
        compiler_diagnostic = f"Internal scoring error: {exc}"
        return _build_breakdown()


# ---------------------------------------------------------------------------
# Parallel Batch Scoring, TRL GRPO Callable & JSONL Evaluator
# ---------------------------------------------------------------------------


def _init_worker_logging(log_level: int) -> None:
    """Configures formatted console logging inside ProcessPoolExecutor worker processes."""
    root_logger = logging.getLogger("rfc_llm")
    if not root_logger.hasHandlers():
        root_logger.setLevel(log_level)
        root_logger.propagate = False
        handler = logging.StreamHandler(sys.stdout)
        handler.setLevel(log_level)
        handler.setFormatter(PipelineConsoleFormatter())
        root_logger.addHandler(handler)


def _can_use_process_pool() -> bool:
    """Returns True when `__main__` is backed by a real file (safe for spawn/forkserver)."""
    main_mod = sys.modules.get("__main__")
    main_file = getattr(main_mod, "__file__", None)
    if not main_file or main_file in ("<stdin>", "<string>"):
        return False
    return Path(main_file).is_file()


def _score_single_worker(
    payload: Tuple[str, Optional[str], Optional[List[str]], Dict[str, Any]],
) -> Dict[str, Any]:
    """Top-level picklable worker entry point for `ProcessPoolExecutor`."""
    comp_text, spec_txt, ref_toks, cfg_dict = payload
    cfg = CPSARewardConfig.model_validate(cfg_dict)
    res = score_cpsa_completion(
        comp_text,
        spec_text=spec_txt,
        reference_tokens=ref_toks,
        config=cfg,
    )
    return res.model_dump()


def _summarize_breakdowns(
    breakdowns: Sequence[CPSARewardBreakdown],
    total_elapsed_ms: float,
) -> Dict[str, Any]:
    n = len(breakdowns)
    if n == 0:
        return {
            "count": 0,
            "mean_reward": 0.0,
            "min_reward": 0.0,
            "max_reward": 0.0,
            "median_reward": 0.0,
            "parse_rate": 0.0,
            "herald_rate": 0.0,
            "roletran_rate": 0.0,
            "cpsa4_rate": 0.0,
            "shapes_realized_rate": 0.0,
            "goalsat_rate": 0.0,
            "cheat_rate": 0.0,
            "total_elapsed_ms": round(total_elapsed_ms, 2),
        }

    rewards = [b.total_reward for b in breakdowns]
    parse_pass = sum(1 for b in breakdowns if b.parse_passed)
    herald_pass = sum(1 for b in breakdowns if b.herald_present)
    roletran_pass = sum(1 for b in breakdowns if b.executable_passed)
    cpsa4_pass = sum(1 for b in breakdowns if b.cpsa4_terminated)
    shapes_pass = sum(1 for b in breakdowns if b.shapes_count > 0)
    goalsat_pass = sum(1 for b in breakdowns if b.goalsat_verdict == "ALL_SATISFIED")
    cheat_cnt = sum(1 for b in breakdowns if any(f in SEVERE_CHEAT_FLAGS for f in b.cheat_flags))

    return {
        "count": n,
        "mean_reward": round(sum(rewards) / n, 4),
        "min_reward": round(min(rewards), 4),
        "max_reward": round(max(rewards), 4),
        "median_reward": round(statistics.median(rewards), 4),
        "parse_rate": round(parse_pass / n, 4),
        "herald_rate": round(herald_pass / n, 4),
        "roletran_rate": round(roletran_pass / n, 4),
        "cpsa4_rate": round(cpsa4_pass / n, 4),
        "shapes_realized_rate": round(shapes_pass / n, 4),
        "goalsat_rate": round(goalsat_pass / n, 4),
        "cheat_rate": round(cheat_cnt / n, 4),
        "total_elapsed_ms": round(total_elapsed_ms, 2),
    }


def score_cpsa_batch(
    completions: Sequence[str],
    *,
    spec_texts: Optional[Sequence[Optional[str]]] = None,
    reference_tokens_list: Optional[Sequence[Optional[List[str]]]] = None,
    config: Optional[CPSARewardConfig] = None,
) -> List[CPSARewardBreakdown]:
    """Scores a batch of model completions in parallel via `ProcessPoolExecutor`."""
    cfg = config or CPSARewardConfig()
    n = len(completions)
    if n == 0:
        return []

    batch_start = time.perf_counter()
    effective_workers = min(cfg.max_workers, n)
    logger.info(
        "Batch scoring START | n=%d | max_workers=%d | target_format=%s",
        n,
        effective_workers,
        cfg.target_format,
    )

    resolved_specs: List[Optional[str]] = []
    for idx in range(n):
        if spec_texts is None:
            resolved_specs.append(None)
        elif idx < len(spec_texts):
            resolved_specs.append(spec_texts[idx])
        else:
            resolved_specs.append(None)

    resolved_refs: List[Optional[List[str]]] = []
    for idx in range(n):
        if reference_tokens_list is None:
            resolved_refs.append(None)
        elif idx < len(reference_tokens_list):
            resolved_refs.append(reference_tokens_list[idx])
        else:
            resolved_refs.append(None)

    breakdowns: List[CPSARewardBreakdown]
    if n > 1 and effective_workers > 1 and _can_use_process_pool():
        cfg_dict = cfg.model_dump()
        tasks = [
            (completions[i], resolved_specs[i], resolved_refs[i], cfg_dict)
            for i in range(n)
        ]
        parent_level = logging.getLogger("rfc_llm").getEffectiveLevel()
        try:
            with ProcessPoolExecutor(
                max_workers=effective_workers,
                initializer=_init_worker_logging,
                initargs=(parent_level,),
            ) as executor:
                raw_results = list(executor.map(_score_single_worker, tasks))
            breakdowns = [CPSARewardBreakdown.model_validate(r) for r in raw_results]
        except (PermissionError, OSError) as mp_exc:
            logger.warning(
                "ProcessPoolExecutor unavailable (%s); falling back to sequential batch scoring",
                mp_exc,
            )
            breakdowns = [
                score_cpsa_completion(
                    completions[i],
                    spec_text=resolved_specs[i],
                    reference_tokens=resolved_refs[i],
                    config=cfg,
                )
                for i in range(n)
            ]
    else:
        if n > 1 and effective_workers > 1:
            logger.debug(
                "Interactive/stdin __main__ detected; scoring batch sequentially to avoid spawn/forkserver import failure"
            )
        breakdowns = [
            score_cpsa_completion(
                completions[i],
                spec_text=resolved_specs[i],
                reference_tokens=resolved_refs[i],
                config=cfg,
            )
            for i in range(n)
        ]

    total_ms = (time.perf_counter() - batch_start) * 1000.0
    summary = _summarize_breakdowns(breakdowns, total_ms)
    logger.info(
        "Batch scoring DONE | n=%d | reward mean=%.4f min=%.4f max=%.4f | "
        "parse=%.1f%% roletran=%.1f%% cpsa4=%.1f%% goalsat=%.1f%% cheat=%.1f%% | %.1f ms",
        summary["count"],
        summary["mean_reward"],
        summary["min_reward"],
        summary["max_reward"],
        summary["parse_rate"] * 100.0,
        summary["roletran_rate"] * 100.0,
        summary["cpsa4_rate"] * 100.0,
        summary["goalsat_rate"] * 100.0,
        summary["cheat_rate"] * 100.0,
        summary["total_elapsed_ms"],
    )
    return breakdowns


def _coerce_trl_completion_to_text(item: Any) -> str:
    """Extracts assistant text from either a plain string or TRL conversational message list."""
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        for key in ("content", "completion", "response", "text", "output"):
            val = item.get(key)
            if isinstance(val, str):
                return val
        return ""
    if isinstance(item, list):
        # Conversational TRL format: [{"role": "assistant", "content": "..."}]
        assistant_msgs = [
            m for m in item if isinstance(m, dict) and str(m.get("role", "")).lower() == "assistant"
        ]
        target_msg = assistant_msgs[-1] if assistant_msgs else (item[-1] if item else None)
        if isinstance(target_msg, dict):
            content = target_msg.get("content", "")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = [
                    str(seg.get("text", ""))
                    for seg in content
                    if isinstance(seg, dict) and seg.get("text")
                ]
                return "\n".join(parts)
        elif isinstance(target_msg, str):
            return target_msg
        return ""
    return str(item or "")


def _normalize_kwarg_sequence(
    raw_val: Any,
    batch_size: int,
    *,
    is_token_list: bool = False,
) -> Optional[List[Any]]:
    if raw_val is None:
        return None
    if is_token_list:
        if isinstance(raw_val, list):
            if not raw_val:
                return [None] * batch_size
            # Distinguish single List[str] from batch List[Optional[List[str]]]
            if all(isinstance(x, str) for x in raw_val):
                return [raw_val for _ in range(batch_size)]
            return [
                list(raw_val[i]) if (i < len(raw_val) and isinstance(raw_val[i], (list, tuple))) else None
                for i in range(batch_size)
            ]
        return None
    if isinstance(raw_val, str):
        return [raw_val] * batch_size
    if isinstance(raw_val, Sequence):
        if len(raw_val) == 1 and batch_size > 1:
            return [raw_val[0]] * batch_size
        return [raw_val[i] if i < len(raw_val) else None for i in range(batch_size)]
    return None


def make_trl_grpo_reward_func(
    config: Optional[CPSARewardConfig] = None,
) -> Callable[..., List[float]]:
    """Constructs a TRL `GRPOTrainer`-compatible live-compiler reward callable.

    Accepts `(prompts=None, completions=None, **kwargs)` with either plain string
    completions or TRL conversational message lists (`[{"role": "assistant", "content": "..."}]`),
    and optional `spec_text` / `spec_texts` / `reference_tokens` dataset columns via `kwargs`.
    """
    cfg = config or CPSARewardConfig()
    state: Dict[str, Any] = {"step": 0}

    def cpsa_live_compiler_reward(
        prompts: Optional[Sequence[Any]] = None,
        completions: Optional[Sequence[Any]] = None,
        **kwargs: Any,
    ) -> List[float]:
        del prompts  # Unused directly; grounding uses explicit spec_text / reference_tokens kwargs
        if not completions:
            cpsa_live_compiler_reward.last_breakdowns = []  # type: ignore[attr-defined]
            return []

        state["step"] += 1
        step_num = state["step"]
        step_start = time.perf_counter()

        texts = [_coerce_trl_completion_to_text(c) for c in completions]
        n = len(texts)

        raw_specs = kwargs.get("spec_text") if "spec_text" in kwargs else kwargs.get("spec_texts")
        raw_refs = (
            kwargs.get("reference_tokens")
            if "reference_tokens" in kwargs
            else kwargs.get("reference_tokens_list")
        )
        spec_list = _normalize_kwarg_sequence(raw_specs, n, is_token_list=False)
        ref_list = _normalize_kwarg_sequence(raw_refs, n, is_token_list=True)

        breakdowns = score_cpsa_batch(
            texts,
            spec_texts=spec_list,
            reference_tokens_list=ref_list,
            config=cfg,
        )
        cpsa_live_compiler_reward.last_breakdowns = breakdowns  # type: ignore[attr-defined]

        step_ms = (time.perf_counter() - step_start) * 1000.0
        summary = _summarize_breakdowns(breakdowns, step_ms)
        logger.info(
            "GRPO step=%d | n=%d | mean=%.4f min=%.4f max=%.4f | "
            "parse=%.1f%% exec=%.1f%% cpsa4=%.1f%% goalsat=%.1f%% cheat=%.1f%% | %.1f ms",
            step_num,
            summary["count"],
            summary["mean_reward"],
            summary["min_reward"],
            summary["max_reward"],
            summary["parse_rate"] * 100.0,
            summary["roletran_rate"] * 100.0,
            summary["cpsa4_rate"] * 100.0,
            summary["goalsat_rate"] * 100.0,
            summary["cheat_rate"] * 100.0,
            summary["total_elapsed_ms"],
        )
        return [b.total_reward for b in breakdowns]

    cpsa_live_compiler_reward.last_breakdowns = []  # type: ignore[attr-defined]
    cpsa_live_compiler_reward.config = cfg  # type: ignore[attr-defined]
    return cpsa_live_compiler_reward


def evaluate_completions_jsonl(
    jsonl_path: Path,
    *,
    output_report_path: Optional[Path] = None,
    config: Optional[CPSARewardConfig] = None,
) -> Dict[str, Any]:
    """Evaluates a JSONL file of model completions and optionally writes a JSON telemetry report.

    Each JSONL record may store the completion under `completion`, `response`, `chosen`,
    `output`, or `scm` (supporting both plain strings and TRL conversational lists),
    plus optional `spec_text` and `reference_tokens`.
    """
    cfg = config or CPSARewardConfig()
    in_path = Path(jsonl_path)
    if not in_path.exists():
        raise FileNotFoundError(f"Completions JSONL not found: {in_path}")

    eval_start = time.perf_counter()
    completions: List[str] = []
    spec_texts: List[Optional[str]] = []
    ref_tokens_list: List[Optional[List[str]]] = []
    record_ids: List[str] = []

    with open(in_path, "r", encoding="utf-8") as fh:
        for line_idx, raw_line in enumerate(fh, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                logger.warning("Skipping malformed JSONL line %d in %s: %s", line_idx, in_path, exc)
                continue
            if not isinstance(obj, dict):
                continue

            raw_comp: Any = None
            for key in ("completion", "response", "chosen", "output", "scm"):
                if key in obj and obj[key] is not None:
                    raw_comp = obj[key]
                    break
            completions.append(_coerce_trl_completion_to_text(raw_comp))

            raw_spec = obj.get("spec_text") or obj.get("specification") or obj.get("rfc_slice")
            spec_texts.append(str(raw_spec) if raw_spec is not None else None)

            raw_ref = obj.get("reference_tokens")
            if isinstance(raw_ref, list):
                ref_tokens_list.append([str(t) for t in raw_ref])
            else:
                ref_tokens_list.append(None)

            rec_id = str(
                obj.get("id")
                or obj.get("rfc_id")
                or obj.get("protocol_name")
                or f"row_{len(completions) - 1}"
            )
            record_ids.append(rec_id)

    logger.info("Evaluating %d completion(s) from %s", len(completions), in_path)
    breakdowns = score_cpsa_batch(
        completions,
        spec_texts=spec_texts,
        reference_tokens_list=ref_tokens_list,
        config=cfg,
    )

    total_ms = (time.perf_counter() - eval_start) * 1000.0
    agg = _summarize_breakdowns(breakdowns, total_ms)

    cheat_counts: Counter[str] = Counter()
    algebra_counts: Counter[str] = Counter()
    format_counts: Counter[str] = Counter()
    for b in breakdowns:
        algebra_counts[b.algebra] += 1
        format_counts[b.detected_format] += 1
        for flag in b.cheat_flags:
            cheat_counts[flag] += 1

    report: Dict[str, Any] = {
        "input_path": str(in_path),
        "total_evaluated": len(breakdowns),
        "reward_stats": {
            "mean": agg["mean_reward"],
            "min": agg["min_reward"],
            "max": agg["max_reward"],
            "median": agg["median_reward"],
        },
        "tier_pass_rates": {
            "parse_rate": agg["parse_rate"],
            "herald_rate": agg["herald_rate"],
            "executable_rate": agg["roletran_rate"],
            "cpsa4_terminated_rate": agg["cpsa4_rate"],
            "shapes_realized_rate": agg["shapes_realized_rate"],
            "goalsat_all_satisfied_rate": agg["goalsat_rate"],
            "cheat_rate": agg["cheat_rate"],
        },
        "cheat_flag_counts": dict(cheat_counts),
        "algebra_counts": dict(algebra_counts),
        "format_counts": dict(format_counts),
        "total_elapsed_ms": agg["total_elapsed_ms"],
        "config": cfg.model_dump(),
        "records": [
            {
                "index": idx,
                "id": record_ids[idx],
                "breakdown": breakdowns[idx].model_dump(),
            }
            for idx in range(len(breakdowns))
        ],
    }

    logger.info(
        "JSONL eval COMPLETE | file=%s | n=%d | mean=%.4f | "
        "parse=%.1f%% exec=%.1f%% cpsa4=%.1f%% goalsat=%.1f%% cheat=%.1f%% | %.1f ms",
        in_path.name,
        len(breakdowns),
        agg["mean_reward"],
        agg["parse_rate"] * 100.0,
        agg["roletran_rate"] * 100.0,
        agg["cpsa4_rate"] * 100.0,
        agg["goalsat_rate"] * 100.0,
        agg["cheat_rate"] * 100.0,
        agg["total_elapsed_ms"],
    )

    if output_report_path is not None:
        out_path = Path(output_report_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        os.replace(tmp_path, out_path)
        logger.info("Wrote RLVR evaluation report to %s", out_path)

    return report
