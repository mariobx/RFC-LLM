"""Phase 3 Agentic DSPy Hindsight Reasoning (<think>) Synthesizer.

Implements state-of-the-art Hindsight Rationalization (STaR) + Compiler-Feedback
Backtracking (Stanford s1 / OpenThoughts) to generate `<protocol>_think.json`
inside each RFC directory alongside `<protocol>_trajectory.json` and `<protocol>.scm`.
"""

import concurrent.futures
import copy
import csv
import datetime as dt
import hashlib
import json
import os
import random
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import dspy
import json_repair
import litellm

from src.generate_think.think_schema import (
    DPOContrastivePair,
    SynthesizedJsonReasoningSteps,
    SynthesizedReasoningSteps,
    ThinkArtifactBundle,
)
from src.intermediate_representation.cpsa_grammar import CPSA_TERM_JSON_SCHEMA
from src.intermediate_representation.protocol_syntax_tree import CPSAProtocolSpecification
from src.logging_config import get_pipeline_logger
from src.prompt_loader import (
    PROMPT_PROTOCOL_EXTRACTION,
    PROMPT_THINK_SYNTHESIZER,
    PROMPT_THINK_SYNTHESIZER_JSON,
    build_schema_system_prompt,
    load_prompt,
    load_prompt_spec,
    parse_llm_json,
)
from src.system_config import SYSTEM_CONFIG

logger = get_pipeline_logger("think_synthesizer")

# Quality tier ranking for filtering
TIER_RANK: Dict[str, int] = {
    "GOLD": 4,
    "SILVER": 3,
    "BRONZE": 2,
    "REJECTED": 1,
    "INELIGIBLE": 0,
}

SFT_SYSTEM_PROMPT: str = (
    "You are a formal methods expert specializing in MITRE CPSA 4.4.9. "
    "Given a cryptographic protocol specification, reason step-by-step inside <think>...</think> tags "
    "about the participating principals, message algebra sorts, role traces, origination and "
    "executability invariants, and Point-of-View and secrecy preskeletons, then emit a formally "
    "verifiable CPSA Scheme (.scm) specification."
)

SFT_JSON_COMPACT_SYSTEM_PROMPT: str = (
    "You are a formal methods expert specializing in MITRE CPSA 4.4.9 and RFC-LLM's "
    "CPSAProtocolSpecification JSON Intermediate Representation. "
    "Given a cryptographic protocol specification, reason step-by-step inside <think>...</think> tags "
    "about the participating principals, message_algebra ('basic' or 'diffie-hellman'), role variables "
    "({name, sort, description, rfc_field}), ordered trace events ({direction, channel, message_term}) "
    "using prefix operator arrays (['enc', ..., key], ['cat', ...], ['hash', ...], ['pubk', ...], "
    "['privk', ...], ['invk', ...], ['ltk', ...], ['exp', ['gen'], 'x']), executability lists "
    "(inputs, outputs, unique_originating, unique_generated, non_originating), primary_secrecy_goals, "
    "and Point-of-View and secrecy skeletons (variables, strands, non_originating, unique_originating, "
    "unique_generated, listeners, facts). After </think>, emit ONLY a raw, valid, pretty-printed "
    "CPSAProtocolSpecification JSON object (omitting null and empty-default fields, with a concise "
    "protocol title in herald_comment if included, no markdown fences, and no raw Lisp .scm code)."
)

VALID_TARGET_FORMATS = ("scm", "json")
VALID_JSON_SYSTEM_PROMPT_MODES = ("compact", "schema", "stage2")
DEFAULT_JSON_SYSTEM_PROMPT_MODE = "compact"

_HERALD_REPAIR_REGEX = re.compile(
    r"snowball\s+repair|repair\s+attempt\s*#|repair\s+note\s*:|repair\s*:|repair\s+for\s+|"
    r"tier-\d+\s+repair|remaining\s+open\s+issue|primary_secrecy_goals",
    re.IGNORECASE,
)

_STAGE2_GATEKEEPER_KEYS = frozenset({"is_verifiable_protocol", "ineligibility_reason", "auth_only_rationale"})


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


def _deduplicate_cpsa_term_schema(raw_schema: Dict[str, Any]) -> Dict[str, Any]:
    """Hoists repeated inline copies of `CPSA_TERM_JSON_SCHEMA` into `$defs.CPSATerm` `$ref`s.

    Reduces `CPSAProtocolSpecification.model_json_schema()` from ~41 KB (43 duplicated `anyOf`
    blocks) down to ~12 KB while preserving exact JSON Schema semantics.
    """
    schema = copy.deepcopy(raw_schema)
    term_anyof = CPSA_TERM_JSON_SCHEMA.get("anyOf")
    term_desc = CPSA_TERM_JSON_SCHEMA.get("description")
    found_term = False

    def _rewrite(node: Any) -> Any:
        nonlocal found_term
        if isinstance(node, dict):
            if node.get("anyOf") == term_anyof:
                found_term = True
                ref_obj: Dict[str, Any] = {"$ref": "#/$defs/CPSATerm"}
                node_desc = node.get("description")
                if node_desc and node_desc != term_desc:
                    ref_obj["description"] = node_desc
                return ref_obj
            return {k: _rewrite(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_rewrite(item) for item in node]
        return node

    rewritten = _rewrite(schema)
    if found_term:
        rewritten.setdefault("$defs", {})["CPSATerm"] = copy.deepcopy(CPSA_TERM_JSON_SCHEMA)
    return rewritten


def build_json_sft_system_prompt(json_system_prompt_mode: str = DEFAULT_JSON_SYSTEM_PROMPT_MODE) -> str:
    """Builds the SFT/DPO system prompt for `--target-format json` completions."""
    mode = _normalize_json_system_prompt_mode(json_system_prompt_mode)
    if mode == "compact":
        return SFT_JSON_COMPACT_SYSTEM_PROMPT
    dedup_schema = _deduplicate_cpsa_term_schema(CPSAProtocolSpecification.model_json_schema())
    schema_str = json.dumps(dedup_schema, indent=2)
    if mode == "stage2":
        stage2_body = load_prompt(PROMPT_PROTOCOL_EXTRACTION)
        return (
            "First reason step-by-step inside <think>...</think> tags about the protocol specification "
            "and CPSA 4.4.9 JSON-IR invariants, then immediately after </think> emit ONLY the raw, valid "
            "CPSAProtocolSpecification JSON object (omitting null and empty-default fields, no markdown fences).\n\n"
            f"{stage2_body}\n\n"
            "CRITICAL OUTPUT FORMAT REQUIREMENT:\n"
            "You MUST return ONLY a valid JSON object matching this exact schema "
            "(return a populated JSON instance, NOT the schema itself):\n"
            f"{schema_str}"
        )
    return (
        f"{SFT_JSON_COMPACT_SYSTEM_PROMPT}\n\n"
        f"REQUIRED CPSAProtocolSpecification JSON SCHEMA (return a populated JSON instance, NOT the schema):\n"
        f"{schema_str}"
    )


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
    if _HERALD_REPAIR_REGEX.search(text):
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
) -> str:
    """Serializes a CPSAProtocolSpecification dict into compact, clean pretty-printed JSON
    (`exclude_none=True, exclude_defaults=True`, keeping `message_algebra` and `send`/`recv`
    `channel` explicit, stripping Stage-3 repair logs from `herald_comment` while preserving clean
    herald titles untouched). Applied identically to chosen and rejected DPO targets to prevent
    key-presence reward hacking.
    """
    if not isinstance(ast_obj, dict) or not ast_obj:
        return ""
    work = copy.deepcopy(ast_obj)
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
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _format_json_term(term: Any) -> str:
    """Renders a CPSA term into its exact JSON-IR representation (string or prefix array)."""
    return json.dumps(term, ensure_ascii=False)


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

# Thread-safe cumulative LLM cost & token telemetry for Phase 3 synthesis runs
_THINK_COST_LOCK = threading.Lock()
_THINK_COST_STATE: Dict[str, Any] = {
    "model": "",
    "calls": 0,
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "cached_tokens": 0,
    "total_tokens": 0,
    "cost_usd": 0.0,
}


def reset_think_cost_ledger(model_name: str = "") -> None:
    """Resets cumulative Phase 3 LLM token and USD cost telemetry."""
    with _THINK_COST_LOCK:
        _THINK_COST_STATE.update({
            "model": model_name,
            "calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "total_tokens": 0,
            "cost_usd": 0.0,
        })


def record_think_llm_usage(response: Any, model_name: str) -> Dict[str, Any]:
    """Records token usage and estimated USD cost for a Phase 3 LiteLLM completion."""
    usage = getattr(response, "usage", None)
    if usage is None and isinstance(response, dict):
        usage = response.get("usage")

    def _as_int(v: Any) -> int:
        if isinstance(v, bool):
            return 0
        if isinstance(v, (int, float)):
            return max(0, int(v))
        return 0

    prompt_tok = 0
    comp_tok = 0
    cached_tok = 0
    if usage is not None:
        get_u = (lambda k: usage.get(k)) if isinstance(usage, dict) else (lambda k: getattr(usage, k, None))
        prompt_tok = _as_int(get_u("prompt_tokens"))
        comp_tok = _as_int(get_u("completion_tokens"))
        details = get_u("prompt_tokens_details")
        if details is not None:
            cached_tok = _as_int(
                details.get("cached_tokens") if isinstance(details, dict) else getattr(details, "cached_tokens", 0)
            )
        elif get_u("cache_read_input_tokens"):
            cached_tok = _as_int(get_u("cache_read_input_tokens"))

    from src.cost_tracker import GLOBAL_COST_TRACKER

    p_rate, c_rate, cache_rate = GLOBAL_COST_TRACKER.get_model_rates(model_name)
    uncached_prompt = max(0, prompt_tok - cached_tok)
    call_cost = (uncached_prompt * p_rate) + (cached_tok * cache_rate) + (comp_tok * c_rate)

    with _THINK_COST_LOCK:
        if model_name:
            _THINK_COST_STATE["model"] = model_name
        _THINK_COST_STATE["calls"] += 1
        _THINK_COST_STATE["prompt_tokens"] += prompt_tok
        _THINK_COST_STATE["completion_tokens"] += comp_tok
        _THINK_COST_STATE["cached_tokens"] += cached_tok
        _THINK_COST_STATE["total_tokens"] += prompt_tok + comp_tok
        _THINK_COST_STATE["cost_usd"] += call_cost

    return {
        "prompt_tokens": prompt_tok,
        "completion_tokens": comp_tok,
        "cached_tokens": cached_tok,
        "cost_usd": call_cost,
    }


def get_think_cost_summary() -> Dict[str, Any]:
    """Returns a snapshot of cumulative Phase 3 LLM token and USD cost telemetry."""
    with _THINK_COST_LOCK:
        return dict(_THINK_COST_STATE)


_LAST_FAILED_JOBS_LOCK = threading.Lock()
_LAST_FAILED_JOBS: List[Dict[str, Any]] = []


def get_last_failed_jobs() -> List[Dict[str, Any]]:
    """Returns a snapshot of unresolved failed protocol jobs from the most recent batch."""
    with _LAST_FAILED_JOBS_LOCK:
        return [dict(item) for item in _LAST_FAILED_JOBS]


def _set_last_failed_jobs(items: List[Dict[str, Any]]) -> None:
    with _LAST_FAILED_JOBS_LOCK:
        _LAST_FAILED_JOBS.clear()
        _LAST_FAILED_JOBS.extend(dict(item) for item in items)


def _compute_retry_backoff(err_str: str, attempt: int) -> float:
    """Computes jittered exponential backoff to avoid lockstep thundering-herd retries
    when running multiple concurrent worker pools against a shared API key.
    """
    err_lower = (err_str or "").lower()
    rate_or_transient_markers = (
        "429",
        "rate",
        "ratelimit",
        "too many",
        "502",
        "503",
        "504",
        "overloaded",
        "timeout",
        "timed out",
        "connection",
    )
    if any(marker in err_lower for marker in rate_or_transient_markers):
        return min(60.0, 6.0 * (2 ** attempt)) + random.uniform(0.5, 4.0)
    return min(20.0, 2.0 * (attempt + 1)) + random.uniform(0.25, 1.5)


def _atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically writes JSON to `path` via a sibling temporary file + `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


class CPSAHindsightReasoningSignature(dspy.Signature):
    """Synthesize a forward-looking, first-person MITRE CPSA 4.4.9 <think> deduction trace from an RFC slice.
    Write strictly as if you are designing the CPSA model from scratch while reading the RFC.
    NEVER mention 'compiler backtracking history', 'preskeleton verdicts', 'provided AST', or any post-hoc verification results;
    instead, use exact CPSA variable names, sorts (name, text, data, skey, akey, rndx, expt, chan), S-expression terms,
    and natural self-checks ('Wait—let me verify CPSA's executability rules...').
    """

    rfc_context_and_slice: str = dspy.InputField(
        desc="RFC ID, Title, Participating Principals, Selected Sections, and Verbatim RFC Specification Slice"
    )
    target_cpsa_identifiers_and_terms: str = dspy.InputField(
        desc="Exact CPSA variable names, sorts, role traces, and skeleton structures that your forward-looking reasoning must derive"
    )
    cpsa_invariants_and_self_checks: str = dspy.InputField(
        desc="CPSA 4.4.9 sort, roletran executability, and origination pitfalls to weave in as 'Wait—let me verify...' self-correction thoughts"
    )
    step1_protocol_and_algebra: str = dspy.OutputField(
        desc="Step 1: First-person deduction of protocol scope, principals, and why basic or diffie-hellman algebra is required"
    )
    step2_principals_and_variables: str = dspy.OutputField(
        desc="Step 2: First-person mapping of RFC fields to every exact CPSA variable identifier and sort (rndx vs expt, text, data, skey, akey, name, chan)"
    )
    step3_message_flow_and_terms: str = dspy.OutputField(
        desc="Step 3: First-person derivation of each role's ordered send/recv events with exact S-expression terms ((cat ...), (enc ...), (exp (gen) ...))"
    )
    step4_compiler_backtracking_and_invariants: str = dspy.OutputField(
        desc="Step 4: First-person self-check ('Wait—let me check CPSA's rules...') verifying uniq-orig, uniq-gen, non-orig, and roletran (inputs ...) destructibility"
    )
    step5_preskeleton_verdicts_and_goals: str = dspy.OutputField(
        desc="Step 5: First-person construction of the 3 defskeleton blocks (Initiator POV without deflistener, Responder POV without deflistener, and Secrecy POV with deflistener)"
    )
    full_thinking_monologue: str = dspy.OutputField(
        desc="Complete, detailed first-person reasoning monologue integrating all exact variable names, sorts, S-expressions, and 'Wait—let me check...' self-corrections from Steps 1-5"
    )


class CPSAHindsightJsonReasoningSignature(dspy.Signature):
    """Synthesize a forward-looking, first-person MITRE CPSA 4.4.9 JSON-IR <think> deduction trace from an RFC slice.
    Write strictly as if you are designing the CPSAProtocolSpecification JSON IR from scratch while reading the RFC.
    NEVER emit raw Lisp/Scheme S-expressions and NEVER mention 'compiler backtracking history', 'preskeleton verdicts',
    'provided JSON', or any post-hoc verification results; instead use exact JSON-IR fields, variable sorts,
    prefix operator arrays (['enc', ..., key], ['cat', ...], ['exp', ['gen'], 'x']), and natural self-checks.
    """

    rfc_context_and_slice: str = dspy.InputField(
        desc="RFC ID, Title, Participating Principals, Selected Sections, and Verbatim RFC Specification Slice"
    )
    target_cpsa_identifiers_and_terms: str = dspy.InputField(
        desc="Exact CPSAProtocolSpecification JSON-IR fields, variable sorts, trace prefix arrays, and skeletons that your forward-looking reasoning must derive"
    )
    cpsa_invariants_and_self_checks: str = dspy.InputField(
        desc="CPSA 4.4.9 sort, executability, and origination pitfalls to weave in as 'Wait, let me verify...' self-correction thoughts"
    )
    step1_protocol_and_algebra: str = dspy.OutputField(
        desc="Step 1: First-person deduction of protocol_name, herald_comment, roles, and why message_algebra is basic or diffie-hellman"
    )
    step2_principals_and_variables: str = dspy.OutputField(
        desc="Step 2: First-person mapping of RFC fields to every exact JSON-IR variables entry ({name, sort, rfc_field})"
    )
    step3_message_flow_and_terms: str = dspy.OutputField(
        desc="Step 3: First-person derivation of each role's ordered trace array ({direction, channel, message_term}) using exact JSON prefix arrays (['cat', ...], ['enc', ..., key], ['exp', ['gen'], ...]) with zero Lisp syntax"
    )
    step4_compiler_backtracking_and_invariants: str = dspy.OutputField(
        desc="Step 4: First-person self-check ('Wait, let me check CPSA rules...') verifying unique_originating, unique_generated, non_originating, inputs destructibility, and Equation 10.1 key sorts"
    )
    step5_preskeleton_verdicts_and_goals: str = dspy.OutputField(
        desc="Step 5: First-person construction of primary_secrecy_goals and skeletons (participant POV skeletons without listeners and secrecy skeleton with listeners + non_originating)"
    )
    full_thinking_monologue: str = dspy.OutputField(
        desc="Complete, detailed first-person JSON-IR reasoning monologue integrating all exact variable names, sorts, JSON prefix arrays, and 'Wait, let me check...' self-corrections from Steps 1-5 with zero Lisp S-expressions"
    )


class CPSAHindsightThinkModule(dspy.Module):
    """DSPy Module wrapping CPSAHindsightReasoningSignature / CPSAHindsightJsonReasoningSignature
    without mutating shared signature classes globally (thread-safe).
    """

    def __init__(
        self,
        prompt_filename: str = PROMPT_THINK_SYNTHESIZER,
        target_format: str = "scm",
    ) -> None:
        super().__init__()
        fmt = _normalize_target_format(target_format)
        base_sig = CPSAHindsightJsonReasoningSignature if fmt == "json" else CPSAHindsightReasoningSignature
        instructions = load_prompt(prompt_filename)
        if hasattr(base_sig, "with_instructions"):
            bound_sig = base_sig.with_instructions(instructions)
        else:
            bound_sig = type(
                f"{base_sig.__name__}_{fmt}",
                (base_sig,),
                {"__doc__": instructions},
            )
        self.signature = bound_sig
        self.synthesize = dspy.Predict(bound_sig)

    def forward(
        self,
        rfc_context_and_slice: str,
        target_cpsa_identifiers_and_terms: str,
        cpsa_invariants_and_self_checks: str,
    ) -> dspy.Prediction:
        return self.synthesize(
            rfc_context_and_slice=rfc_context_and_slice,
            target_cpsa_identifiers_and_terms=target_cpsa_identifiers_and_terms,
            cpsa_invariants_and_self_checks=cpsa_invariants_and_self_checks,
        )


def _format_sexpr(term: Any) -> str:
    """Renders a Python list/str term into a compact CPSA S-expression string."""
    if isinstance(term, list):
        return "(" + " ".join(_format_sexpr(t) for t in term) + ")"
    return str(term)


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


def _extract_compiler_backtracking_summary(
    trajectory_data: Dict[str, Any],
    target_format: str = "scm",
) -> str:
    """Extracts Stage 2, Stage 5, and Stage 6 pitfalls as forward-looking CPSA design self-checks
    without exposing raw Haskell AST dumps or CLI flags.
    """
    fmt = _normalize_target_format(target_format)
    lines: List[str] = []
    algebra = trajectory_data.get("rfc_metadata", {}).get("algebra", "basic")

    stage2 = trajectory_data.get("stage2_initial_extraction", {})
    if stage2.get("schema_self_correction_triggered") and stage2.get("schema_validation_error"):
        lines.append(
            f"- Self-check on CPSA AST scoping: avoid `{_humanize_compiler_diagnostic(stage2['schema_validation_error'])}`."
        )

    stage5 = trajectory_data.get("stage5_preflight_gate", {})
    seen_diags: set = set()
    for att in stage5.get("repair_attempts", []):
        diag = _humanize_compiler_diagnostic(
            att.get("parsed_diagnostic") or att.get("raw_stderr"),
            fallback="role executability violation",
        )
        if diag in seen_diags:
            continue
        seen_diags.add(diag)
        inputs_hint = "`inputs`" if fmt == "json" else "`(inputs ...)`"
        lines.append(
            f"- Modeling pitfall to catch naturally mid-thought ('Wait—let me check CPSA 4.4.9 rules...'): "
            f"a naive draft would violate CPSA's invariant ({diag}). Reason organically from first principles "
            f"about how our sorts, {inputs_hint}, and trace order avoid this trap (do NOT quote raw compiler stderr)."
        )

    stage6 = trajectory_data.get("stage6_cpsa4_solver", {})
    for att in stage6.get("repair_attempts", []):
        diag = _humanize_compiler_diagnostic(
            att.get("parsed_diagnostic") or att.get("raw_stderr"),
            fallback="CPSA solver sort/origination violation",
        )
        if diag in seen_diags:
            continue
        seen_diags.add(diag)
        lines.append(
            f"- Modeling pitfall to catch naturally mid-thought ('Hold on—let me verify CPSA sort and origination rules...'): "
            f"a naive draft would hit ({diag}). Explain organically how our role and skeleton assumptions prevent it."
        )

    if fmt == "json":
        if algebra == "diffie-hellman":
            lines.append(
                "- Proactive DH self-check ('Wait, let me verify CPSA Diffie-Hellman exponent rules...'): "
                "any fresh private exponent sent in `[\"exp\", [\"gen\"], \"x\"]` must have sort `\"rndx\"` "
                "and appear in `unique_generated` (never `unique_originating` or `inputs`), while the peer "
                "receiving that public share must declare its exponent variable with sort `\"expt\"`."
            )
        else:
            lines.append(
                "- Proactive basic-algebra self-check ('Wait, let me verify CPSA Equation 10.1 and executability rules...'): "
                "encryption keys at the end of `[\"enc\", ..., key]` must be `\"skey\"`, `\"akey\"`, or a valid key constructor "
                "(`[\"ltk\", ...]`, `[\"pubk\", ...]`, `[\"privk\", ...]`, `[\"invk\", ...]`, `[\"hash\", ...]`), never `\"mesg\"`, "
                "and `inputs` must include trace channels and pre-known keys without overlapping `unique_originating`."
            )

        lines.append(
            "- Proactive 3-POV Skeleton self-check: construct separate participant POV skeletons (`strands` omitting "
            "`listeners`) to test multi-strand authentication, and a dedicated secrecy skeleton combining "
            "`listeners` with `non_originating` (never placing a `non_originating` long-term key inside `listeners`)."
        )
        return "\n".join(lines)

    if algebra == "diffie-hellman":
        lines.append(
            "- Proactive DH self-check ('Wait—let me verify CPSA's Diffie-Hellman exponent rules...'): "
            "any fresh private exponent sent in `(exp (gen) x)` must have sort `rndx` with `(uniq-gen x)`, "
            "while the peer receiving that public share must type the received exponent variable as `expt` "
            "(because CPSA requires `rndx` to be sent first and `expt` to be received first)."
        )
    else:
        lines.append(
            "- Proactive basic-algebra self-check ('Wait—let me verify CPSA Equation 10.1 and roletran rules...'): "
            "encryption keys in `(enc ...)` must have sort `skey` or `akey` (never `mesg`), and `(inputs ...)` "
            "must include trace channels and pre-known keys without overlapping `(uniq-orig ...)`."
        )

    lines.append(
        "- Proactive 3-POV Skeleton self-check: construct separate participant POV skeletons (`defstrandmax` with "
        "NO `deflistener`) to test multi-strand authentication, and a dedicated secrecy skeleton with "
        "`(deflistener ...)` and `(non-orig ...)` to test confidentiality."
    )
    return "\n".join(lines)


def _compile_deterministic_json_reasoning_steps(trajectory_data: Dict[str, Any]) -> SynthesizedReasoningSteps:
    """Deterministically compiles a JSON-IR-native 5-step <think> trace directly from `final_ast`
    and compiler trajectory (zero LLM calls, zero raw Lisp S-expressions).
    """
    rfc_meta = trajectory_data.get("rfc_metadata", {})
    rfc_id = rfc_meta.get("rfc_id", "Unknown RFC")
    rfc_title = rfc_meta.get("rfc_title", "Unknown Protocol")
    principals = rfc_meta.get("participating_principals", [])
    sections = rfc_meta.get("selected_sections", [])

    final_out = trajectory_data.get("final_verified_output", {})
    final_ast = final_out.get("final_ast") or trajectory_data.get("stage2_initial_extraction", {}).get("initial_ast") or {}
    algebra = final_ast.get("message_algebra") or rfc_meta.get("algebra", "basic")
    protocol_name = final_ast.get("protocol_name") or rfc_meta.get("protocol_name") or "protocol"
    clean_title = _clean_rfc_title(rfc_title)
    herald_comment = (
        _clean_herald_comment(
            final_ast.get("herald_comment"),
            rfc_title=clean_title,
            protocol_name=protocol_name,
        )
        or ""
    ).strip()
    roles = final_ast.get("roles", [])
    skeletons = final_ast.get("skeletons", [])

    # Step 1: Protocol & Algebra
    algebra_rationale = (
        'Because the handshake employs ephemeral Diffie-Hellman exponentiation `["exp", ["gen"], ...]` to establish '
        'shared session keys, we must set `message_algebra: "diffie-hellman"` rather than `"basic"`.'
        if algebra == "diffie-hellman"
        else 'Because the protocol relies on symmetric/asymmetric encryption, nonces, hashes, and signatures without '
        'Diffie-Hellman group exponentiation, we set `message_algebra: "basic"`.'
    )
    scope_suffix = f" Scope note: {herald_comment}" if herald_comment else ""
    step1 = (
        f"Let's analyze {rfc_id} ({clean_title}), focusing on sections {', '.join(sections) or 'describing the core exchange'}. "
        f'We will build the `CPSAProtocolSpecification` JSON with `protocol_name: "{protocol_name}"` covering {len(roles)} '
        f"primary roles ({', '.join(r.get('role_name', '') for r in roles) or ', '.join(principals)}). "
        f"{algebra_rationale}{scope_suffix}"
    ).strip()

    # Step 2: Principals & Variables
    role_var_paragraphs: List[str] = []
    for role in roles:
        r_name = role.get("role_name", "role")
        r_desc = role.get("description") or f"Participant role `{r_name}`"
        var_items: List[str] = []
        for var in role.get("variables", []):
            v_name = var.get("name")
            v_sort = var.get("sort")
            v_rfc = var.get("rfc_field")
            v_desc = var.get("description")
            mapping_str = f'`{{"name": "{v_name}", "sort": "{v_sort}"}}`'
            if v_rfc:
                mapping_str += f" [rfc_field: {v_rfc}]"
            if v_desc:
                mapping_str += f": {v_desc}"
            var_items.append(mapping_str)
        role_var_paragraphs.append(
            f'For role `role_name: "{r_name}"` ({r_desc}), we populate `variables` with: '
            + "; ".join(var_items)
            + "."
        )
    step2 = "\n".join(role_var_paragraphs) if role_var_paragraphs else "We map each role's fields into typed `variables` entries."

    # Step 3: Message Flow & Terms (JSON prefix arrays)
    trace_paragraphs: List[str] = []
    for role in roles:
        r_name = role.get("role_name", "role")
        ev_lines: List[str] = []
        for idx, ev in enumerate(role.get("trace", [])):
            direction = ev.get("direction", "send")
            chan = ev.get("channel") or ev.get("location") or ""
            term_json = _format_json_term(ev.get("message_term", ""))
            ev_desc = ev.get("description") or f"Event {idx}"
            if chan:
                ev_obj = f'{{"direction": "{direction}", "channel": "{chan}", "message_term": {term_json}}}'
            else:
                ev_obj = f'{{"direction": "{direction}", "message_term": {term_json}}}'
            ev_lines.append(f"Event {idx} ({ev_desc}) -> `{ev_obj}`")
        trace_paragraphs.append(
            f'In role `"{r_name}"`, the ordered `trace` array is: ' + "; ".join(ev_lines) + "."
        )
    step3 = "\n".join(trace_paragraphs) if trace_paragraphs else "We construct each role's ordered `trace` events with JSON prefix term arrays."

    # Step 4: Compiler Backtracking & Invariants
    backtrack_notes: List[str] = []
    stage5 = trajectory_data.get("stage5_preflight_gate", {})
    stage6 = trajectory_data.get("stage6_cpsa4_solver", {})
    for att in stage5.get("repair_attempts", []):
        diag = _humanize_compiler_diagnostic(
            att.get("parsed_diagnostic") or att.get("raw_stderr"),
            fallback="a role executability error",
        )
        diag_lower = diag.lower()
        if "rndx" in diag_lower or "expt" in diag_lower or "expts must" in diag_lower:
            remedy = (
                'Each freshly generated DH exponent sent first in `["exp", ["gen"], "x"]` must have sort `"rndx"` '
                'and appear in `unique_generated`, while received peer exponents must have sort `"expt"`.'
            )
        elif "sort base" in diag_lower or "malformed base" in diag_lower:
            remedy = (
                'CPSA 4.4.9 deprecates sort `"base"`; we model Diffie-Hellman public shares via '
                '`["exp", ["gen"], "x"]` over `"rndx"`/`"expt"` exponents instead.'
            )
        elif "mesg" in diag_lower:
            remedy = (
                'Per MITRE CPSA Equation 10.1, encryption keys at the end of `["enc", ..., key]` must have sort '
                '`"skey"`, `"akey"`, or a valid key constructor, never `"mesg"`.'
            )
        else:
            remedy = (
                "We must ensure every received `message_term` can be destructured using keys already in scope "
                "or listed in `inputs` without overlapping `unique_originating` / `unique_generated`."
            )
        backtrack_notes.append(
            f"Wait, let me check role executability invariants: "
            f"a naive JSON specification would violate `{diag}`. {remedy}"
        )
    for att in stage6.get("repair_attempts", []):
        diag = _humanize_compiler_diagnostic(
            att.get("parsed_diagnostic") or att.get("raw_stderr"),
            fallback="a sort or origination conflict",
        )
        backtrack_notes.append(
            f"Hold on, when evaluating the strand-space search, we must avoid `{diag}` "
            f"by aligning variable `sort` declarations and origination lists across `roles` and `skeletons`."
        )

    for role in roles:
        r_name = role.get("role_name", "role")
        uo = role.get("unique_originating", [])
        ug = role.get("unique_generated", [])
        no = role.get("non_originating", [])
        ins = role.get("inputs", [])
        outs = role.get("outputs", [])
        inv_parts: List[str] = []
        if uo:
            inv_parts.append(f"`unique_originating: {_format_json_term(uo)}` for freshly originated nonces/identifiers")
        if ug:
            inv_parts.append(f'`unique_generated: {_format_json_term(ug)}` for fresh DH exponents of sort `"rndx"`')
        if no:
            inv_parts.append(f"`non_originating: {_format_json_term(no)}` for uncompromised long-term keys")
        if ins:
            inv_parts.append(f"`inputs: {_format_json_term(ins)}` (disjoint from `unique_originating`/`unique_generated`)")
        if outs:
            inv_parts.append(f"`outputs: {_format_json_term(outs)}`")
        if inv_parts:
            backtrack_notes.append(f'For role `"{r_name}"`, we set: ' + ", ".join(inv_parts) + ".")

    if algebra == "diffie-hellman":
        backtrack_notes.append(
            'Wait, let me verify CPSA Diffie-Hellman exponent discipline in the JSON IR: any exponent chosen freshly '
            'by a role and sent first in `["exp", ["gen"], "x"]` must have sort `"rndx"` and appear in `unique_generated`, '
            'whereas the peer role receiving that public share must declare its exponent variable with sort `"expt"`.'
        )
    else:
        backtrack_notes.append(
            'Wait, let me verify MITRE CPSA Equation 10.1 and role executability invariants in the JSON IR: no variable of '
            'sort `"mesg"` is used as the encryption key in `["enc", ..., key]`, and each role\'s `inputs` contains its '
            'trace channels and initial keys without overlapping `unique_originating`.'
        )
    step4 = " ".join(backtrack_notes)

    # Step 5: Preskeletons
    skel_notes: List[str] = []
    for idx, skel in enumerate(skeletons):
        s_desc = skel.get("description") or skel.get("comment") or f"Preskeleton {idx + 1}"
        strands_str = ", ".join(f'`role_name: "{s.get("role_name")}"`' for s in skel.get("strands", []))
        listeners = skel.get("listeners", [])
        non_orig = skel.get("non_originating", [])
        non_orig_clause = f" and `non_originating: {_format_json_term(non_orig)}`" if non_orig else ""
        if listeners:
            skel_notes.append(
                f"Skeleton {idx + 1} ({s_desc}): sets `strands` for {strands_str} with "
                f"`listeners: {_format_json_term(listeners)}`{non_orig_clause} to test whether the penetrator can learn the secret."
            )
        else:
            skel_notes.append(
                f"Skeleton {idx + 1} ({s_desc}): pure participant POV setting `strands` for {strands_str} and "
                f"omitting `listeners`{non_orig_clause} so CPSA can realize multi-strand authenticated shapes."
            )
    step5 = " ".join(skel_notes) if skel_notes else "We populate `skeletons` with participant POV and secrecy preskeletons."

    full_monologue = "\n\n".join(p.strip() for p in (step1, step2, step3, step4, step5) if p.strip())

    return SynthesizedReasoningSteps(
        step1_protocol_and_algebra=step1,
        step2_principals_and_variables=step2,
        step3_message_flow_and_terms=step3,
        step4_compiler_backtracking_and_invariants=step4,
        step5_preskeleton_verdicts_and_goals=step5,
        full_thinking_monologue=full_monologue,
    )


def compile_deterministic_reasoning_steps(
    trajectory_data: Dict[str, Any],
    target_format: str = "scm",
) -> SynthesizedReasoningSteps:
    """Deterministically compiles a rich 5-step <think> trace directly from the AST and compiler trajectory.

    Requires zero LLM calls while preserving 100% identifier fidelity and compiler backtracking checks.
    """
    if _normalize_target_format(target_format) == "json":
        return _compile_deterministic_json_reasoning_steps(trajectory_data)
    rfc_meta = trajectory_data.get("rfc_metadata", {})
    rfc_id = rfc_meta.get("rfc_id", "Unknown RFC")
    rfc_title = rfc_meta.get("rfc_title", "Unknown Protocol")
    algebra = rfc_meta.get("algebra", "basic")
    principals = rfc_meta.get("participating_principals", [])
    sections = rfc_meta.get("selected_sections", [])

    final_out = trajectory_data.get("final_verified_output", {})
    final_ast = final_out.get("final_ast") or trajectory_data.get("stage2_initial_extraction", {}).get("initial_ast") or {}
    herald_comment = (final_ast.get("herald_comment") or "").strip()
    clean_title = _clean_rfc_title(rfc_title)
    roles = final_ast.get("roles", [])
    skeletons = final_ast.get("skeletons", [])

    # Step 1: Protocol & Algebra
    algebra_rationale = (
        "Because the handshake employs ephemeral Diffie-Hellman exponentiation `(exp (gen) ...)` to establish "
        "shared session keys, we must select the MITRE CPSA `diffie-hellman` message algebra rather than `basic`."
        if algebra == "diffie-hellman"
        else "Because the protocol relies on symmetric/asymmetric encryption, nonces, hashes, and signatures without "
        "Diffie-Hellman group exponentiation, we select the MITRE CPSA `basic` message algebra."
    )
    scope_suffix = f" Scope note: {herald_comment}" if herald_comment else ""
    step1 = (
        f"Let's analyze {rfc_id} ({clean_title}), focusing on sections {', '.join(sections) or 'describing the core exchange'}. "
        f"The interactive cryptographic exchange involves {len(roles)} primary roles ({', '.join(r.get('role_name', '') for r in roles) or ', '.join(principals)}). "
        f"{algebra_rationale}{scope_suffix}"
    ).strip()

    # Step 2: Principals & Variables
    role_var_paragraphs: List[str] = []
    for role in roles:
        r_name = role.get("role_name", "role")
        r_desc = role.get("description") or f"Participant role `{r_name}`"
        var_items: List[str] = []
        for var in role.get("variables", []):
            v_name = var.get("name")
            v_sort = var.get("sort")
            v_rfc = var.get("rfc_field")
            v_desc = var.get("description")
            mapping_str = f"`{v_name}` (sort `{v_sort}`)"
            if v_rfc:
                mapping_str += f" [RFC: {v_rfc}]"
            if v_desc:
                mapping_str += f": {v_desc}"
            var_items.append(mapping_str)
        role_var_paragraphs.append(
            f"For role `{r_name}` ({r_desc}), we declare the following typed variables in `(vars ...)`: "
            + "; ".join(var_items)
            + "."
        )
    step2 = "\n".join(role_var_paragraphs) if role_var_paragraphs else "We map each principal's variables to strict CPSA 4.4.9 sorts."

    # Step 3: Message Flow & Terms
    trace_paragraphs: List[str] = []
    for role in roles:
        r_name = role.get("role_name", "role")
        ev_lines: List[str] = []
        for idx, ev in enumerate(role.get("trace", [])):
            direction = ev.get("direction", "send")
            chan = ev.get("channel") or ev.get("location") or ""
            term_str = _format_sexpr(ev.get("message_term", ""))
            ev_desc = ev.get("description") or f"Event {idx}"
            if chan:
                sexpr_ev = f"({direction} {chan} {term_str})"
            else:
                sexpr_ev = f"({direction} {term_str})"
            ev_lines.append(f"Event {idx} ({ev_desc}) -> `{sexpr_ev}`")
        trace_paragraphs.append(
            f"In role `{r_name}`, the ordered `(trace ...)` sequence is: " + "; ".join(ev_lines) + "."
        )
    step3 = "\n".join(trace_paragraphs) if trace_paragraphs else "We construct the ordered send/recv trace events for each role."

    # Step 4: Compiler Backtracking & Invariants
    backtrack_notes: List[str] = []
    stage5 = trajectory_data.get("stage5_preflight_gate", {})
    stage6 = trajectory_data.get("stage6_cpsa4_solver", {})
    for att in stage5.get("repair_attempts", []):
        diag = _clean_compiler_diagnostic(
            att.get("parsed_diagnostic") or att.get("raw_stderr"),
            fallback="an executability error",
        )
        diag_lower = diag.lower()
        if "rndx" in diag_lower or "expt" in diag_lower or "expts must" in diag_lower:
            remedy = (
                "Each freshly generated DH exponent sent first in `(exp (gen) x)` must have sort `rndx` "
                "with `(uniq-gen x)`, while received peer exponents must have sort `expt`."
            )
        elif "sort base" in diag_lower or "malformed base" in diag_lower:
            remedy = (
                "CPSA 4.4.9 deprecates sort `base`; we must model Diffie-Hellman public shares via "
                "`(exp (gen) x)` over `rndx`/`expt` exponents instead."
            )
        elif "mesg" in diag_lower:
            remedy = (
                "Per MITRE CPSA Equation 10.1, encryption keys inside `(enc ...)` must have sort `skey` "
                "or `akey`, never `mesg`."
            )
        else:
            remedy = (
                "We must ensure every received term can be destructured using keys already in scope "
                "or declared in `(inputs ...)` without overlapping `(uniq-orig ...)` / `(uniq-gen ...)`."
            )
        backtrack_notes.append(
            f"Wait—let me check pre-flight role executability (`{stage5.get('validator_binary', 'cpsa4roletran')}`): "
            f"a naive formulation would trigger `{diag}`. {remedy}"
        )
    for att in stage6.get("repair_attempts", []):
        diag = _clean_compiler_diagnostic(
            att.get("parsed_diagnostic") or att.get("raw_stderr"),
            fallback="solver rejection",
        )
        backtrack_notes.append(
            f"Hold on—when `cpsa4` evaluates the search space, we must avoid `{diag}` "
            f"by aligning sort declarations and origination assumptions across roles and skeletons."
        )

    for role in roles:
        r_name = role.get("role_name", "role")
        uo = [_format_sexpr(x) for x in role.get("unique_originating", [])]
        ug = [_format_sexpr(x) for x in role.get("unique_generated", [])]
        no = [_format_sexpr(x) for x in role.get("non_originating", [])]
        ins = [_format_sexpr(x) for x in role.get("inputs", [])]
        outs = [_format_sexpr(x) for x in role.get("outputs", [])]
        inv_parts: List[str] = []
        if uo:
            inv_parts.append(f"`(uniq-orig {' '.join(uo)})` for freshly originated nonces/identifiers")
        if ug:
            inv_parts.append(f"`(uniq-gen {' '.join(ug)})` for fresh DH exponents of sort `rndx`")
        if no:
            inv_parts.append(f"`(non-orig {' '.join(no)})` for uncompromised long-term keys")
        if ins:
            inv_parts.append(f"`(inputs {' '.join(ins)})` (excluding any `uniq-orig`/`uniq-gen` terms per cpsa4roletran rules)")
        if outs:
            inv_parts.append(f"`(outputs {' '.join(outs)})`")
        if inv_parts:
            backtrack_notes.append(f"For role `{r_name}`, we enforce: " + ", ".join(inv_parts) + ".")

    if algebra == "diffie-hellman":
        backtrack_notes.append(
            "Wait—let me verify CPSA's Diffie-Hellman exponent discipline: any exponent chosen freshly by a role "
            "and sent first in `(exp (gen) x)` must have sort `rndx` and `(uniq-gen x)`, whereas the peer role "
            "receiving that public share must declare its corresponding exponent variable with sort `expt` "
            "(since CPSA requires `expt` variables to be received first and `rndx` variables to be sent first)."
        )
    else:
        backtrack_notes.append(
            "Wait—let me verify MITRE CPSA Equation 10.1 and `cpsa4roletran` invariants: no variable of sort `mesg` "
            "is used as an encryption key in `(enc ...)`, and every role's `(inputs ...)` contains its trace channels "
            "and initial keys without overlapping `(uniq-orig ...)`."
        )
    step4 = " ".join(backtrack_notes)

    # Step 5: Preskeletons
    skel_notes: List[str] = []
    for idx, skel in enumerate(skeletons):
        s_desc = skel.get("description") or skel.get("comment") or f"Preskeleton {idx + 1}"
        strands_str = ", ".join(f"`(defstrandmax {s.get('role_name')})`" for s in skel.get("strands", []))
        listeners = [_format_sexpr(l) for l in skel.get("listeners", [])]
        non_orig = [_format_sexpr(n) for n in skel.get("non_originating", [])]
        non_orig_clause = f" and `(non-orig {' '.join(non_orig)})`" if non_orig else ""
        if listeners:
            skel_notes.append(
                f"Skeleton {idx + 1} ({s_desc}): instantiates {strands_str} with `(deflistener {' '.join(listeners)})`"
                f"{non_orig_clause} to test whether the penetrator can learn the secret."
            )
        else:
            skel_notes.append(
                f"Skeleton {idx + 1} ({s_desc}): pure participant POV instantiating {strands_str} with NO `deflistener`"
                f"{non_orig_clause} so `cpsa4` can realize multi-strand authenticated shapes."
            )
    step5 = " ".join(skel_notes) if skel_notes else "We construct participant POV and secrecy preskeletons."

    full_monologue = "\n\n".join(p.strip() for p in (step1, step2, step3, step4, step5) if p.strip())

    return SynthesizedReasoningSteps(
        step1_protocol_and_algebra=step1,
        step2_principals_and_variables=step2,
        step3_message_flow_and_terms=step3,
        step4_compiler_backtracking_and_invariants=step4,
        step5_preskeleton_verdicts_and_goals=step5,
        full_thinking_monologue=full_monologue,
    )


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


_RAW_LISP_LEAK_RE = re.compile(
    r"\(\s*(?:defprotocol|defrole|defskeleton|defstrandmax|defstrand|deflistener|herald)\b"
)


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
    from src.prompt_loader import _unwrap_schema_envelope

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


def synthesize_reasoning_steps_via_dspy_or_llm(
    trajectory_data: Dict[str, Any],
    model: Optional[str] = None,
    allow_fallback: bool = True,
    target_format: str = "scm",
) -> Tuple[SynthesizedReasoningSteps, str]:
    """Synthesizes `<think>` steps via single-call LiteLLM structured JSON completion (with 3x
    transient backoff retry and exact cost telemetry), secondary DSPy `JSONAdapter` fallback,
    and optional deterministic AST compiler fallback.
    """
    fmt = _normalize_target_format(target_format)
    prompt_file = PROMPT_THINK_SYNTHESIZER_JSON if fmt == "json" else PROMPT_THINK_SYNTHESIZER
    think_spec = load_prompt_spec(prompt_file)
    model_name = model or think_spec.model
    sampling_temp = think_spec.temperature if think_spec.temperature is not None else 0.2
    rfc_meta = trajectory_data.get("rfc_metadata", {})
    rfc_id = rfc_meta.get("rfc_id", "Unknown RFC")
    rfc_title = _clean_rfc_title(rfc_meta.get("rfc_title"))
    principals = rfc_meta.get("participating_principals", [])
    sections = rfc_meta.get("selected_sections", [])
    raw_slice = (
        rfc_meta.get("rfc_style_slice")
        or rfc_meta.get("debloated_rfc_slice")
        or rfc_meta.get("verbatim_rfc_slice", "")
    )
    verbatim_slice = _clean_spec_slice(raw_slice)

    final_out = trajectory_data.get("final_verified_output", {})
    final_ast = final_out.get("final_ast") or trajectory_data.get("stage2_initial_extraction", {}).get("initial_ast")
    protocol_name_meta = rfc_meta.get("protocol_name") or (
        final_ast.get("protocol_name", "") if isinstance(final_ast, dict) else ""
    )
    final_ast_pretty = _serialize_protocol_ast_json(
        final_ast,
        validate=True,
        rfc_title=rfc_title,
        protocol_name=protocol_name_meta,
    )
    raw_scm = (
        final_out.get("final_scm_with_header")
        or trajectory_data.get("stage2_initial_extraction", {}).get("initial_scm")
        or ""
    )
    final_scm_clean = _clean_scm_herald_repair_logs(
        _strip_archival_scm_headers(raw_scm),
        rfc_title=rfc_title,
        protocol_name=protocol_name_meta,
    )

    rfc_context_and_slice = (
        f"Protocol ID: {rfc_id}\n"
        f"Title: {rfc_title}\n"
        f"Participating Principals: {', '.join(principals)}\n"
        f"Selected Sections: {', '.join(sections)}\n\n"
        f"Verbatim Protocol Specification Slice:\n{verbatim_slice}"
    )
    if fmt == "json":
        verified_scaffold = f"Verified CPSAProtocolSpecification JSON IR:\n{final_ast_pretty}"
    else:
        verified_scaffold = (
            f"Verified CPSA AST (JSON):\n{json.dumps(final_ast, indent=2)}\n\n"
            f"Verified CPSA Scheme (.scm):\n{final_scm_clean}"
        )
    backtracking_history = _extract_compiler_backtracking_summary(trajectory_data, target_format=fmt)

    # Primary path: Single-call LiteLLM JSON-schema completion with 3x transient retry + cost tracking
    schema_cls = SynthesizedJsonReasoningSteps if fmt == "json" else SynthesizedReasoningSteps
    system_prompt = build_schema_system_prompt(
        prompt_file,
        schema_cls,
    )
    if fmt == "json":
        user_prompt = (
            f"{rfc_context_and_slice}\n\n"
            f"Compiler & Solver Backtracking Points to Include as Internal Self-Checks:\n{backtracking_history}\n\n"
            f"Target CPSAProtocolSpecification JSON IR (Derive every field, variable sort, JSON prefix term array, "
            f"and skeleton below organically from the protocol specification text above using JSON-IR syntax only, "
            f"with zero Lisp .scm S-expressions, and never mention that a reference was supplied):\n{verified_scaffold}"
        )
    else:
        user_prompt = (
            f"{rfc_context_and_slice}\n\n"
            f"Compiler & Solver Backtracking Points to Include as Internal Self-Checks:\n{backtracking_history}\n\n"
            f"Target CPSA Specification (Derive every identifier and S-expression below organically from the "
            f"protocol specification text above; never mention that a reference was supplied):\n{verified_scaffold}"
        )

    effective_max_tokens = think_spec.max_tokens
    use_json_mode = True
    last_exc: Optional[Exception] = None
    content_filter_refusal: Optional[str] = None
    for attempt in range(3):
        try:
            logger.info(
                "Synthesizing <think> reasoning trace for %s via %s (attempt %d/3)",
                rfc_id,
                model_name,
                attempt + 1,
            )
            direct_kwargs = SYSTEM_CONFIG.get_llm_kwargs(
                model_name,
                temperature=sampling_temp if attempt == 0 else min(0.5, sampling_temp + 0.15 * attempt),
                max_tokens=effective_max_tokens,
                json_mode=use_json_mode,
            )
            response = litellm.completion(
                **direct_kwargs,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                timeout=think_spec.timeout,
                num_retries=0,
            )
            usage_info = record_think_llm_usage(response, model_name=model_name)
            logger.info(
                "Synthesized <think> for %s (%d prompt + %d completion tok, $%.5f)",
                rfc_id,
                usage_info["prompt_tokens"],
                usage_info["completion_tokens"],
                usage_info["cost_usd"],
            )
            choice0 = response.choices[0]
            finish_reason = getattr(choice0, "finish_reason", None)
            psf = getattr(choice0.message, "provider_specific_fields", None) or {}
            refusal_msg = getattr(choice0.message, "refusal", None) or (
                psf.get("refusal") if isinstance(psf, dict) else None
            )
            if finish_reason == "content_filter" or refusal_msg:
                content_filter_refusal = f"Provider refused request ({finish_reason or 'refusal'}): {refusal_msg or 'content_filter'}"
                logger.error("Stopping retries for %s on %s: %s", rfc_id, model_name, content_filter_refusal)
                break

            raw_content = choice0.message.content
            parsed = _parse_think_synthesizer_json(raw_content)

            steps = SynthesizedReasoningSteps.model_validate(parsed)
            steps.step1_protocol_and_algebra = _sanitize_hindsight_leakage(steps.step1_protocol_and_algebra)
            steps.step2_principals_and_variables = _sanitize_hindsight_leakage(steps.step2_principals_and_variables)
            steps.step3_message_flow_and_terms = _sanitize_hindsight_leakage(steps.step3_message_flow_and_terms)
            steps.step4_compiler_backtracking_and_invariants = _sanitize_hindsight_leakage(
                steps.step4_compiler_backtracking_and_invariants
            )
            steps.step5_preskeleton_verdicts_and_goals = _sanitize_hindsight_leakage(
                steps.step5_preskeleton_verdicts_and_goals
            )
            steps.full_thinking_monologue = _sanitize_hindsight_leakage(steps.full_thinking_monologue)
            steps.full_thinking_monologue = _compose_comprehensive_monologue(steps, target_format=fmt)
            if len(steps.full_thinking_monologue) >= 120:
                return steps, "dspy_hindsight_llm"
            raise ValueError(f"Synthesized <think> monologue too short ({len(steps.full_thinking_monologue)} chars)")
        except Exception as exc:
            last_exc = exc
            err_str = str(exc)
            err_lower = err_str.lower()
            if ("response_format" in err_lower or "json_object" in err_lower) and use_json_mode:
                logger.warning("Disabling response_format json_mode for %s after provider error: %s", rfc_id, err_str[:160])
                use_json_mode = False
                continue
            if (
                any(
                    tok in err_lower
                    for tok in ("max_tokens", "max_completion_tokens", "context length", "context_length", "maximum context")
                )
                and (effective_max_tokens or 65536) > 16384
            ):
                logger.warning("Capping max_tokens to 16384 for %s after provider cap error: %s", rfc_id, err_str[:160])
                effective_max_tokens = 16384
                continue
            if attempt < 2:
                backoff = _compute_retry_backoff(err_str, attempt)
                logger.warning(
                    "LLM synthesis attempt %d/3 failed for %s (%s); retrying in %.1fs...",
                    attempt + 1,
                    rfc_id,
                    err_str[:220],
                    backoff,
                )
                time.sleep(backoff)

    if content_filter_refusal:
        if not allow_fallback:
            raise RuntimeError(content_filter_refusal)
        logger.warning(
            "Provider refused %s (%s); falling back to deterministic AST compiler.",
            rfc_id,
            content_filter_refusal,
        )
        return compile_deterministic_reasoning_steps(trajectory_data, target_format=fmt), "deterministic_ast_compiler"

    # Secondary fallback: DSPy CPSAHindsightThinkModule with JSONAdapter
    try:
        logger.warning(
            "Direct JSON completion exhausted retries for %s (%s); trying DSPy JSONAdapter fallback...",
            rfc_id,
            last_exc,
        )
        llm_kwargs = SYSTEM_CONFIG.get_llm_kwargs(
            model_name,
            temperature=sampling_temp,
            max_tokens=effective_max_tokens,
        )
        lm_params = {k: v for k, v in llm_kwargs.items() if k != "model"}
        dspy_lm = dspy.LM(model=llm_kwargs["model"], **lm_params)
        module = CPSAHindsightThinkModule(prompt_filename=prompt_file, target_format=fmt)
        adapter = dspy.JSONAdapter() if hasattr(dspy, "JSONAdapter") else None
        ctx = dspy.context(lm=dspy_lm, adapter=adapter) if adapter else dspy.context(lm=dspy_lm)
        with ctx:
            pred = module(
                rfc_context_and_slice=rfc_context_and_slice,
                target_cpsa_identifiers_and_terms=verified_scaffold,
                cpsa_invariants_and_self_checks=backtracking_history,
            )
        steps = SynthesizedReasoningSteps(
            step1_protocol_and_algebra=_sanitize_hindsight_leakage(str(pred.step1_protocol_and_algebra)),
            step2_principals_and_variables=_sanitize_hindsight_leakage(str(pred.step2_principals_and_variables)),
            step3_message_flow_and_terms=_sanitize_hindsight_leakage(str(pred.step3_message_flow_and_terms)),
            step4_compiler_backtracking_and_invariants=_sanitize_hindsight_leakage(
                str(pred.step4_compiler_backtracking_and_invariants)
            ),
            step5_preskeleton_verdicts_and_goals=_sanitize_hindsight_leakage(
                str(pred.step5_preskeleton_verdicts_and_goals)
            ),
            full_thinking_monologue=_sanitize_hindsight_leakage(str(pred.full_thinking_monologue)),
        )
        steps.full_thinking_monologue = _compose_comprehensive_monologue(steps, target_format=fmt)
        if len(steps.full_thinking_monologue) >= 120:
            return steps, "dspy_hindsight_llm"
        raise ValueError("DSPy fallback returned empty/short monologue")
    except Exception as dspy_exc:
        if not allow_fallback:
            logger.error("LLM synthesis failed for %s (%s) with fallback disabled.", rfc_id, dspy_exc)
            raise
        logger.warning(
            "LLM synthesis failed for %s (%s); falling back to deterministic AST + compiler trajectory compiler.",
            rfc_id,
            dspy_exc,
        )
        return compile_deterministic_reasoning_steps(trajectory_data, target_format=fmt), "deterministic_ast_compiler"


def _build_sft_and_dpo_records(
    trajectory_data: Dict[str, Any],
    thinking_block: str,
    target_format: str = "scm",
    json_system_prompt_mode: str = DEFAULT_JSON_SYSTEM_PROMPT_MODE,
) -> Tuple[List[Dict[str, str]], List[DPOContrastivePair]]:
    """Constructs the clean 3-turn SFT chat payload (free of post-hoc solver headers and scraper noise)
    and compiler-verified DPO contrastive pairs sharing identical `<think>` prefixes and symmetric
    target serialization to prevent length/format/schema-key reward hacking.
    """
    fmt = _normalize_target_format(target_format)
    rfc_meta = trajectory_data.get("rfc_metadata", {})
    rfc_id = rfc_meta.get("rfc_id", "Unknown RFC")
    rfc_title = _clean_rfc_title(rfc_meta.get("rfc_title"))
    protocol_name_meta = rfc_meta.get("protocol_name", "")
    raw_slice = (
        rfc_meta.get("rfc_style_slice")
        or rfc_meta.get("debloated_rfc_slice")
        or rfc_meta.get("verbatim_rfc_slice", "")
    )
    verbatim_slice = _clean_spec_slice(raw_slice)

    final_out = trajectory_data.get("final_verified_output", {})
    if fmt == "json":
        final_ast = final_out.get("final_ast") or trajectory_data.get("stage2_initial_extraction", {}).get("initial_ast")
        final_target_clean = _serialize_protocol_ast_json(
            final_ast,
            validate=True,
            rfc_title=rfc_title,
            protocol_name=protocol_name_meta,
        )
        if not final_target_clean:
            raise ValueError(
                f"Cannot build JSON-target SFT/DPO record for {rfc_id}: trajectory has neither final_ast nor initial_ast."
            )
        system_prompt = build_json_sft_system_prompt(json_system_prompt_mode)
        user_message = (
            f"Synthesize a formally verified MITRE CPSA 4.4.9 CPSAProtocolSpecification JSON specification "
            f"for {rfc_id} ({rfc_title}) from the following protocol specification:\n\n{verbatim_slice}"
        )
    else:
        raw_final_scm = (
            final_out.get("final_scm_with_header")
            or trajectory_data.get("stage2_initial_extraction", {}).get("initial_scm")
            or ""
        )
        final_target_clean = _clean_scm_herald_repair_logs(
            _strip_archival_scm_headers(raw_final_scm),
            rfc_title=rfc_title,
            protocol_name=protocol_name_meta,
        )
        system_prompt = SFT_SYSTEM_PROMPT
        user_message = (
            f"Synthesize a formally verified MITRE CPSA 4.4.9 specification for {rfc_id} ({rfc_title}) "
            f"from the following protocol specification:\n\n{verbatim_slice}"
        )

    chosen_completion = f"{thinking_block}\n\n{final_target_clean}"

    prompt_messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]
    sft_messages = prompt_messages + [
        {"role": "assistant", "content": chosen_completion},
    ]

    dpo_pairs: List[DPOContrastivePair] = []
    for stage_key, stage_label in (
        ("stage5_preflight_gate", "stage5_roletran"),
        ("stage6_cpsa4_solver", "stage6_cpsa4"),
    ):
        stage_obj = trajectory_data.get(stage_key, {})
        for att in stage_obj.get("repair_attempts", []):
            if fmt == "json":
                # Validate & normalize rejected_ast identically to chosen final_ast so schema-default
                # keys never create a spurious DPO shortcut (falls back safely if invalid).
                rejected_target_clean = _serialize_protocol_ast_json(
                    att.get("rejected_ast"),
                    validate=True,
                    rfc_title=rfc_title,
                    protocol_name=protocol_name_meta,
                )
            else:
                rejected_target_clean = _clean_scm_herald_repair_logs(
                    _strip_archival_scm_headers(att.get("rejected_scm") or ""),
                    rfc_title=rfc_title,
                    protocol_name=protocol_name_meta,
                )
            if not rejected_target_clean or rejected_target_clean == final_target_clean:
                continue
            diag = _clean_compiler_diagnostic(
                att.get("parsed_diagnostic") or att.get("raw_stderr"),
                fallback="Compiler verification failure",
            )
            dpo_pairs.append(
                DPOContrastivePair(
                    stage=stage_label,
                    attempt_number=int(att.get("attempt_number", 1)),
                    compiler_diagnostic=diag,
                    rag_query=att.get("rag_query"),
                    retrieved_chunk_ids=list(att.get("retrieved_chunk_ids", [])),
                    prompt_messages=prompt_messages,
                    chosen_response=chosen_completion,
                    rejected_response=f"{thinking_block}\n\n{rejected_target_clean}",
                )
            )

    return sft_messages, dpo_pairs


def _resolve_index_trajectory_path(raw_path: str, index_dir: Path) -> Optional[Path]:
    """Resolves a trajectory path from `metadata_index.json`, falling back to local
    relative remapping when runs were copied from another machine (e.g. `/home/mariobx/...`).
    """
    if not raw_path:
        return None
    direct = Path(raw_path)
    if direct.exists() and direct.is_file():
        return direct.resolve()

    # Fallback 1: <index_dir>/<protocol_folder>/<stem>_trajectory.json
    if direct.parent.name and direct.name:
        remapped_nested = index_dir / direct.parent.name / direct.name
        if remapped_nested.exists() and remapped_nested.is_file():
            return remapped_nested.resolve()

    # Fallback 2: <index_dir>/<stem>_trajectory.json
    if direct.name:
        remapped_flat = index_dir / direct.name
        if remapped_flat.exists() and remapped_flat.is_file():
            return remapped_flat.resolve()

    return None


def _normalize_protocol_dedup_key(traj_data: Dict[str, Any], traj_path: Path) -> str:
    """Computes a canonical protocol deduplication key across multi-run batches."""
    rfc_meta = traj_data.get("rfc_metadata", {})
    rfc_id = str(rfc_meta.get("rfc_id") or "").strip()
    if rfc_id and rfc_id.lower() not in ("unknown rfc", "unknown", "none"):
        return re.sub(r"[\s_-]+", "_", rfc_id.lower()).strip("_")
    return re.sub(r"[\s_-]+", "_", traj_path.parent.name.lower()).strip("_")


def _candidate_quality_score(traj_data: Dict[str, Any]) -> Tuple[int, int, int]:
    """Scores a trajectory candidate for best-of-N deduplication:
    (TIER_RANK, realized_shapes_count, -total_repairs).
    """
    tier = str(traj_data.get("quality_assessment", {}).get("quality_tier", "REJECTED")).upper()
    tier_rank = TIER_RANK.get(tier, 0)
    shapes = int(
        traj_data.get("stage6_cpsa4_solver", {})
        .get("shapes_analysis_from_shapes_txt", {})
        .get("total_realized_shapes", 0)
        or 0
    )
    s5_repairs = len(traj_data.get("stage5_preflight_gate", {}).get("repair_attempts", []) or [])
    s6_repairs = len(traj_data.get("stage6_cpsa4_solver", {}).get("repair_attempts", []) or [])
    return (tier_rank, shapes, -(s5_repairs + s6_repairs))


def discover_trajectories(
    target_paths: List[Path],
    min_tier: str = "BRONZE",
    deduplicate: bool = True,
) -> List[Tuple[Path, Optional[Path]]]:
    """Discovers `<protocol>_trajectory.json` files across one or more run directories,
    `metadata_index.json` files, RFC directories, or individual trajectory files.

    Handles stale remote paths inside `metadata_index.json` by remapping relative to the
    local run directory and merging with recursive `*_trajectory.json` discovery.
    Filters by `min_tier` and optionally deduplicates across targets by canonical protocol ID,
    keeping the highest-scoring `(TIER_RANK, shapes_count, -total_repairs)` candidate.
    """
    min_rank = TIER_RANK.get(min_tier.upper(), 2)
    raw_candidates: List[Tuple[Path, Optional[Path]]] = []
    seen_paths: set = set()

    def _add_candidate(traj_file: Path, root: Optional[Path]) -> None:
        resolved = traj_file.resolve()
        if resolved not in seen_paths and resolved.is_file():
            seen_paths.add(resolved)
            raw_candidates.append((resolved, root.resolve() if root else None))

    for raw_target in target_paths:
        target = Path(raw_target).resolve()
        if not target.exists():
            raise FileNotFoundError(f"Target path does not exist: {target}")

        if target.is_file():
            if target.name == "metadata_index.json":
                root = target.parent
                try:
                    idx_data = json.loads(target.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.warning("Failed reading %s (%s); falling back to directory scan.", target, exc)
                    idx_data = {}
                for raw_p in idx_data.get("metadata_json_files", []):
                    resolved = _resolve_index_trajectory_path(str(raw_p), root)
                    if resolved:
                        _add_candidate(resolved, root)
                for disk_traj in sorted(root.rglob("*_trajectory.json")):
                    _add_candidate(disk_traj, root)
            elif target.name.endswith("_trajectory.json"):
                _add_candidate(target, target.parent.parent)
            else:
                raise ValueError(
                    f"Unsupported file target: {target}. Provide a *_trajectory.json or metadata_index.json."
                )
        elif target.is_dir():
            index_candidate = target / "metadata_index.json"
            if index_candidate.exists():
                root = target
                try:
                    idx_data = json.loads(index_candidate.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.warning("Failed reading %s (%s); falling back to directory scan.", index_candidate, exc)
                    idx_data = {}
                for raw_p in idx_data.get("metadata_json_files", []):
                    resolved = _resolve_index_trajectory_path(str(raw_p), root)
                    if resolved:
                        _add_candidate(resolved, root)
                for disk_traj in sorted(root.rglob("*_trajectory.json")):
                    _add_candidate(disk_traj, root)
            else:
                direct_trajs = sorted(target.glob("*_trajectory.json"))
                if direct_trajs:
                    # Single protocol directory
                    inferred_root = (
                        target.parent
                        if (target.parent / "metadata_index.json").exists()
                        else target
                    )
                    for disk_traj in direct_trajs:
                        _add_candidate(disk_traj, inferred_root)
                else:
                    for disk_traj in sorted(target.rglob("*_trajectory.json")):
                        _add_candidate(disk_traj, target)

    filtered: List[Tuple[Path, Optional[Path], Dict[str, Any]]] = []
    for traj_path, root in raw_candidates:
        try:
            traj_data = json.loads(traj_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Skipping unreadable trajectory file %s: %s", traj_path, exc)
            continue

        tier = str(traj_data.get("quality_assessment", {}).get("quality_tier", "REJECTED")).upper()
        if TIER_RANK.get(tier, 0) < min_rank:
            logger.info("Skipping %s (quality_tier=%s < min_tier=%s)", traj_path.name, tier, min_tier)
            continue
        filtered.append((traj_path, root, traj_data))

    if not deduplicate:
        return [(traj_path, root) for traj_path, root, _ in filtered]

    # Deduplicate by canonical protocol key while preserving first-seen order
    best_by_key: Dict[str, Tuple[Tuple[int, int, int], Path, Optional[Path]]] = {}
    ordered_keys: List[str] = []
    for traj_path, root, traj_data in filtered:
        key = _normalize_protocol_dedup_key(traj_data, traj_path)
        score = _candidate_quality_score(traj_data)
        if key not in best_by_key:
            ordered_keys.append(key)
            best_by_key[key] = (score, traj_path, root)
        elif score > best_by_key[key][0]:
            logger.info(
                "Deduplicating '%s': upgrading to %s (score=%s > %s)",
                key,
                traj_path,
                score,
                best_by_key[key][0],
            )
            best_by_key[key] = (score, traj_path, root)

    return [(best_by_key[k][1], best_by_key[k][2]) for k in ordered_keys]


def _can_reuse_existing_think(
    think_json_path: Path,
    mode: str,
    overwrite: bool,
    target_format: str = "scm",
    json_system_prompt_mode: Optional[str] = None,
) -> bool:
    """Returns True if an existing valid `<stem>_think*.json` should be reused instead of regenerated."""
    if overwrite or not think_json_path.exists():
        return False
    fmt = _normalize_target_format(target_format)
    try:
        existing = ThinkArtifactBundle.model_validate_json(think_json_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if existing.target_format != fmt:
        return False
    if fmt == "json" and json_system_prompt_mode is not None:
        if (existing.json_system_prompt_mode or DEFAULT_JSON_SYSTEM_PROMPT_MODE) != _normalize_json_system_prompt_mode(json_system_prompt_mode):
            return False
    # If explicitly requesting LLM synthesis, upgrade deterministic stubs instead of skipping them
    if mode == "llm" and existing.synthesis_mode == "deterministic_ast_compiler":
        return False
    return True


def update_metadata_index_with_think_file(
    run_root_dir: Path,
    trajectory_json_path: Path,
    think_json_path: Path,
    target_format: str = "scm",
) -> Optional[Path]:
    """Updates `metadata_index.json` in `run_root_dir` to register the generated `<protocol>_think*.json`."""
    index_path = run_root_dir / "metadata_index.json"
    if not index_path.exists():
        return None

    try:
        index_data = json.loads(index_path.read_text(encoding="utf-8"))
    except Exception:
        return None

    fmt = _normalize_target_format(target_format)
    list_key = "think_json_ir_files" if fmt == "json" else "think_json_files"
    entry_key = "think_json_ir_file" if fmt == "json" else "think_json_file"

    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index_data["updated_at_utc"] = now_utc

    if list_key not in index_data:
        index_data[list_key] = []

    think_abs = str(think_json_path.resolve())
    traj_abs = str(trajectory_json_path.resolve())
    traj_rel_sig = (trajectory_json_path.parent.name, trajectory_json_path.name)

    if think_abs not in index_data[list_key]:
        index_data[list_key].append(think_abs)

    for run_entry in index_data.get("runs", []):
        entry_meta = run_entry.get("metadata_json_file") or ""
        entry_path = Path(entry_meta) if entry_meta else None
        if entry_meta == traj_abs or (
            entry_path is not None and (entry_path.parent.name, entry_path.name) == traj_rel_sig
        ):
            run_entry[entry_key] = think_abs

    index_path.write_text(json.dumps(index_data, indent=2), encoding="utf-8")
    return index_path


def materialize_protocol_bundle(
    rfc_dir: Path,
    think_json_path: Optional[Path],
    bundle_root: Path,
    folder_name: Optional[str] = None,
    target_format: str = "scm",
) -> Path:
    """Copies every artifact for a single protocol (`.scm`, `*_shapes.*`, `.xhtml`, `.txt`,
    `*_trajectory.json`, `*_think.json`, `verbatim_slice.txt`, `initial_ast.json`,
    `intake_checkpoint.json`, `events.jsonl`, `run.log`, `Makefile`, `cpsa4.mk`,
    `cpsa4prolog.pl`, `Make4.hs`, `*_slices/`) into `<bundle_root>/<folder_name>/`.

    Skips unrelated Phase 3 `<think>` / training files from `rfc_dir` whose target format does not
    match `target_format`, preventing `.scm` think artifacts from leaking into a fresh JSON bundle.
    """
    fmt = _normalize_target_format(target_format)
    rfc_dir = rfc_dir.resolve()
    bundle_root = bundle_root.resolve()
    dest_dir = (bundle_root / (folder_name or rfc_dir.name)).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    _phase3_suffixes = (
        "_think.json",
        "_think_json.json",
        "_train.txt",
        "_json_train.txt",
        "_sft.jsonl",
        "_json_sft.jsonl",
    )

    if dest_dir != rfc_dir:
        for item in rfc_dir.iterdir():
            if item.name == ".git":
                continue
            if item.is_file() and item.name.endswith(_phase3_suffixes):
                # Do not blindly copy pre-existing Phase 3 outputs from a different format
                if fmt == "json":
                    continue
                if item.name.endswith(("_think_json.json", "_json_train.txt", "_json_sft.jsonl")):
                    continue
            target_item = dest_dir / item.name
            if item.is_dir():
                shutil.copytree(item, target_item, dirs_exist_ok=True)
            elif item.is_file():
                shutil.copy2(item, target_item)

    if think_json_path and think_json_path.exists():
        resolved_think = think_json_path.resolve()
        dest_name = (
            re.sub(r"_think_json\.json$", "_think.json", resolved_think.name)
            if fmt == "json"
            else resolved_think.name
        )
        dest_think = dest_dir / dest_name
        if resolved_think != dest_think.resolve():
            shutil.copy2(resolved_think, dest_think)

    return dest_dir


def _render_chatml_training_text(sft_messages: List[Dict[str, str]]) -> str:
    """Renders 3-turn SFT messages into the exact full ChatML training text sequence."""
    blocks: List[str] = []
    for msg in sft_messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        blocks.append(f"<|im_start|>{role}\n{content}<|im_end|>")
    return "\n".join(blocks) + "\n"


def _write_companion_training_files(
    dest_dir: Path,
    stem: str,
    bundle_dict: Dict[str, Any],
    in_place: bool = True,
) -> None:
    """Writes standalone per-protocol `<stem>[_json]_train.txt` (full ChatML training stream)
    and `<stem>[_json]_sft.jsonl` (single-record SFT JSONL) right inside the protocol directory.
    """
    sft_messages = bundle_dict.get("sft_messages") or []
    if not sft_messages:
        return

    fmt = _normalize_target_format(bundle_dict.get("target_format", "scm"))
    names = _artifact_filenames(stem, target_format=fmt, in_place=in_place)

    train_txt_path = dest_dir / names["train"]
    train_txt_path.write_text(_render_chatml_training_text(sft_messages), encoding="utf-8")

    prompt_chars = sum(len(m.get("content", "")) for m in sft_messages[:2])
    completion_chars = len(sft_messages[-1].get("content", ""))
    sft_record = {
        "run_id": bundle_dict.get("run_id", ""),
        "rfc_id": bundle_dict.get("rfc_id", ""),
        "protocol_name": bundle_dict.get("protocol_name", stem),
        "algebra": bundle_dict.get("algebra", "basic"),
        "target_format": fmt,
        "spec_body_sha256": bundle_dict.get("spec_body_sha256") or "",
        "quality_tier": bundle_dict.get("quality_tier", ""),
        "synthesis_mode": bundle_dict.get("synthesis_mode", ""),
        "synthesis_model": bundle_dict.get("synthesis_model") or "",
        "prompt_chars": prompt_chars,
        "completion_chars": completion_chars,
        "est_total_tokens": (prompt_chars + completion_chars) // 4,
        "messages": sft_messages,
    }
    sft_jsonl_path = dest_dir / names["sft"]
    sft_jsonl_path.write_text(json.dumps(sft_record) + "\n", encoding="utf-8")


def generate_think_for_trajectory(
    trajectory_json_path: Path,
    model: Optional[str] = None,
    mode: str = "auto",
    run_root_dir: Optional[Path] = None,
    overwrite: bool = False,
    output_dir: Optional[Path] = None,
    target_format: str = "scm",
    json_system_prompt_mode: str = DEFAULT_JSON_SYSTEM_PROMPT_MODE,
) -> Path:
    """Reads `<protocol>_trajectory.json`, synthesizes `<think>` tokens, writes `<protocol>_think*.json`
    (plus companion `_train.txt`, `_sft.jsonl`, and in JSON mode `<protocol>_spec.json`) into `output_dir`
    (default: same RFC directory), and updates `metadata_index.json` if present. Reuses existing valid
    `<protocol>_think*.json` unless `overwrite=True` (or `mode == "llm"` upgrading a deterministic artifact
    or `target_format`/`json_system_prompt_mode` changed).
    """
    fmt = _normalize_target_format(target_format)
    prompt_mode = _normalize_json_system_prompt_mode(json_system_prompt_mode) if fmt == "json" else None

    trajectory_json_path = trajectory_json_path.resolve()
    if not trajectory_json_path.exists():
        raise FileNotFoundError(f"Trajectory JSON not found: {trajectory_json_path}")

    rfc_dir = trajectory_json_path.parent
    in_place = output_dir is None
    dest_dir = output_dir.resolve() if output_dir else rfc_dir
    dest_dir.mkdir(parents=True, exist_ok=True)

    stem = re.sub(r"_trajectory$", "", trajectory_json_path.stem)
    names = _artifact_filenames(stem, target_format=fmt, in_place=in_place)
    think_json_path = dest_dir / names["think"]
    scm_filename = f"{stem}.scm"
    spec_json_filename = names["spec_json"] if fmt == "json" else None

    if _can_reuse_existing_think(
        think_json_path,
        mode=mode,
        overwrite=overwrite,
        target_format=fmt,
        json_system_prompt_mode=prompt_mode,
    ):
        logger.info("Reusing existing <think> artifact at %s (skip-existing)", think_json_path)
        if not (dest_dir / names["train"]).exists() or not (dest_dir / names["sft"]).exists():
            try:
                existing_dict = json.loads(think_json_path.read_text(encoding="utf-8"))
                _write_companion_training_files(dest_dir, stem, existing_dict, in_place=in_place)
            except Exception:
                pass
        if fmt == "json" and spec_json_filename and not (dest_dir / spec_json_filename).exists():
            try:
                traj_data_reuse = json.loads(trajectory_json_path.read_text(encoding="utf-8"))
                reuse_meta = traj_data_reuse.get("rfc_metadata", {})
                reuse_ast = (
                    traj_data_reuse.get("final_verified_output", {}).get("final_ast")
                    or traj_data_reuse.get("stage2_initial_extraction", {}).get("initial_ast")
                )
                reuse_json = _serialize_protocol_ast_json(
                    reuse_ast,
                    validate=True,
                    rfc_title=_clean_rfc_title(reuse_meta.get("rfc_title")),
                    protocol_name=reuse_meta.get("protocol_name", stem),
                )
                if reuse_json:
                    (dest_dir / spec_json_filename).write_text(reuse_json + "\n", encoding="utf-8")
            except Exception:
                pass
        if output_dir is None:
            effective_run_root = run_root_dir or rfc_dir.parent
            update_metadata_index_with_think_file(
                run_root_dir=effective_run_root,
                trajectory_json_path=trajectory_json_path,
                think_json_path=think_json_path,
                target_format=fmt,
            )
        return think_json_path

    trajectory_data = json.loads(trajectory_json_path.read_text(encoding="utf-8"))
    prompt_file = PROMPT_THINK_SYNTHESIZER_JSON if fmt == "json" else PROMPT_THINK_SYNTHESIZER

    if mode == "deterministic":
        reasoning_steps = (
            compile_deterministic_reasoning_steps(trajectory_data, target_format=fmt)
            if fmt != "scm"
            else compile_deterministic_reasoning_steps(trajectory_data)
        )
        synthesis_mode = "deterministic_ast_compiler"
        effective_model = "deterministic"
    else:
        synth_kwargs: Dict[str, Any] = {
            "trajectory_data": trajectory_data,
            "model": model,
            "allow_fallback": (mode != "llm"),
        }
        if fmt != "scm":
            synth_kwargs["target_format"] = fmt
        reasoning_steps, synthesis_mode = synthesize_reasoning_steps_via_dspy_or_llm(**synth_kwargs)
        effective_model = (
            "deterministic"
            if synthesis_mode == "deterministic_ast_compiler"
            else (model or load_prompt_spec(prompt_file).model)
        )

    thinking_block = f"<think>\n{reasoning_steps.full_thinking_monologue.strip()}\n</think>"
    sft_messages, dpo_pairs = _build_sft_and_dpo_records(
        trajectory_data,
        thinking_block,
        target_format=fmt,
        json_system_prompt_mode=prompt_mode or DEFAULT_JSON_SYSTEM_PROMPT_MODE,
    )

    rfc_meta = trajectory_data.get("rfc_metadata", {})
    clean_title = _clean_rfc_title(rfc_meta.get("rfc_title"))
    protocol_name_val = rfc_meta.get("protocol_name", stem)

    assistant_content = sft_messages[2]["content"] if len(sft_messages) >= 3 else ""
    target_payload_text = assistant_content.split("</think>", 1)[1].strip() if "</think>" in assistant_content else ""
    spec_body_sha256 = compute_spec_body_sha256(target_payload_text, target_format=fmt)

    if fmt == "json" and spec_json_filename and target_payload_text:
        (dest_dir / spec_json_filename).write_text(target_payload_text + "\n", encoding="utf-8")

    quality_tier = trajectory_data.get("quality_assessment", {}).get("quality_tier", "REJECTED")
    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    bundle = ThinkArtifactBundle(
        schema_version="1.0.0",
        run_id=trajectory_data.get("run_id", f"{stem}_{now_utc}"),
        timestamp_utc=now_utc,
        rfc_id=rfc_meta.get("rfc_id", "Unknown RFC"),
        rfc_title=clean_title,
        protocol_name=protocol_name_val,
        algebra=rfc_meta.get("algebra", "basic"),
        quality_tier=quality_tier,
        synthesis_mode=synthesis_mode,
        synthesis_model=effective_model,
        source_trajectory_file=trajectory_json_path.name,
        target_format=fmt,
        target_scm_file=scm_filename,
        target_json_file=spec_json_filename,
        json_system_prompt_mode=prompt_mode,
        spec_body_sha256=spec_body_sha256,
        reasoning_steps=reasoning_steps,
        thinking_block=thinking_block,
        sft_messages=sft_messages,
        dpo_contrastive_pairs=dpo_pairs,
    )

    bundle_dict = bundle.model_dump()
    think_json_path.write_text(
        json.dumps(bundle_dict, indent=2),
        encoding="utf-8",
    )
    _write_companion_training_files(dest_dir, stem, bundle_dict, in_place=in_place)
    logger.info(
        "Wrote <think> artifact (%s, target_format=%s, mode=%s, model=%s, dpo_pairs=%d) to %s",
        quality_tier,
        fmt,
        synthesis_mode,
        effective_model,
        len(dpo_pairs),
        think_json_path,
    )

    if output_dir is None:
        effective_run_root = run_root_dir or rfc_dir.parent
        update_metadata_index_with_think_file(
            run_root_dir=effective_run_root,
            trajectory_json_path=trajectory_json_path,
            think_json_path=think_json_path,
            target_format=fmt,
        )
    return think_json_path


def process_targets(
    target_paths: List[Path],
    model: Optional[str] = None,
    mode: str = "auto",
    min_tier: str = "BRONZE",
    export_jsonl: bool = True,
    overwrite: bool = False,
    deduplicate: bool = True,
    bundle_dir: Optional[Path] = None,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    workers: int = 1,
    max_rounds: int = 3,
    retry_cooldown_seconds: float = 5.0,
    target_format: str = "scm",
    json_system_prompt_mode: str = DEFAULT_JSON_SYSTEM_PROMPT_MODE,
) -> List[Path]:
    """Processes one or more run directories, `metadata_index.json` files, RFC directories,
    or `*_trajectory.json` files with multi-threaded concurrency, per-protocol fault isolation,
    automatic multi-wave failed-job queue draining, and live `job_status.json` / `failed_jobs.json`
    ledgers on disk.

    Supports `--target-format scm` (default) and `--target-format json` (RFC-LLM Pydantic IR JSON).
    When `bundle_dir` is provided, materializes a self-contained directory per protocol
    containing EVERY source run artifact plus `<protocol>_think.json`, `<protocol>_train.txt`,
    and `<protocol>_sft.jsonl`, and writes top-level `MANIFEST.csv`, `sft_train.jsonl`,
    `dpo_pairs.jsonl`, `job_status.json`, and `failed_jobs.json` into `bundle_dir` without
    mutating raw historical run directories.
    """
    fmt = _normalize_target_format(target_format)
    prompt_mode = _normalize_json_system_prompt_mode(json_system_prompt_mode) if fmt == "json" else None

    reset_think_cost_ledger(model or "")
    _set_last_failed_jobs([])
    discovered = discover_trajectories(
        target_paths=target_paths,
        min_tier=min_tier,
        deduplicate=deduplicate,
    )

    bundle_root = Path(bundle_dir).resolve() if bundle_dir else None
    in_place = bundle_root is None
    if bundle_root:
        bundle_root.mkdir(parents=True, exist_ok=True)

    def _emit(payload: Dict[str, Any]) -> None:
        if on_event is not None:
            try:
                on_event(payload)
            except Exception as exc:
                logger.debug("on_event callback error: %s", exc)

    effective_workers = max(1, int(workers))
    effective_max_rounds = max(1, int(max_rounds))

    _emit({
        "type": "batch_started",
        "total": len(discovered),
        "mode": mode,
        "model": model,
        "target_format": fmt,
        "json_system_prompt_mode": prompt_mode,
        "min_tier": min_tier,
        "workers": effective_workers,
        "max_rounds": effective_max_rounds,
        "bundle_dir": str(bundle_root) if bundle_root else None,
    })

    # Pre-assign deterministic folder names before dispatching concurrent workers
    work_items: List[Tuple[int, Path, Optional[Path], str, Optional[Path]]] = []
    used_folder_names: set = set()
    unique_run_roots: set = set()
    for idx, (traj_path, run_root_dir) in enumerate(discovered, start=1):
        if run_root_dir:
            unique_run_roots.add(run_root_dir)
        rfc_dir = traj_path.parent
        stem = re.sub(r"_trajectory$", "", traj_path.stem)
        if bundle_root:
            folder_name = rfc_dir.name
            if folder_name in used_folder_names:
                disambig = run_root_dir.name if run_root_dir else stem
                folder_name = f"{folder_name}__{disambig}"
                if folder_name in used_folder_names:
                    folder_name = f"{folder_name}__{idx}"
            used_folder_names.add(folder_name)
            dest_dir: Optional[Path] = bundle_root / folder_name
        else:
            folder_name = rfc_dir.name
            dest_dir = None
        work_items.append((idx, traj_path, run_root_dir, folder_name, dest_dir))

    ledger_root: Optional[Path] = bundle_root
    if ledger_root is None and len(unique_run_roots) == 1:
        ledger_root = next(iter(unique_run_roots))

    progress_lock = threading.Lock()
    index_lock = threading.Lock()
    succeeded_by_idx: Dict[int, Dict[str, Any]] = {}
    failed_by_idx: Dict[int, Dict[str, Any]] = {}
    reused_counter = {"count": 0}
    last_wave_ran = 1

    def _sync_ledgers(current_wave: int, state: str = "running") -> None:
        if ledger_root is None or not ledger_root.exists():
            return
        permanent_failures = sum(1 for item in failed_by_idx.values() if item.get("permanent"))
        pending_count = (
            0
            if state != "running"
            else max(0, len(work_items) - len(succeeded_by_idx) - permanent_failures)
        )
        status_payload = {
            "state": state,
            "model": model or "",
            "mode": mode,
            "target_format": fmt,
            "json_system_prompt_mode": prompt_mode,
            "wave": current_wave,
            "max_rounds": effective_max_rounds,
            "workers": effective_workers,
            "total_queued": len(work_items),
            "succeeded": len(succeeded_by_idx),
            "reused": reused_counter["count"],
            "pending": pending_count,
            "failed": len(failed_by_idx),
            "updated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        failed_list = [failed_by_idx[k] for k in sorted(failed_by_idx)]
        try:
            _atomic_write_json(ledger_root / "job_status.json", status_payload)
            _atomic_write_json(ledger_root / "failed_jobs.json", failed_list)
        except Exception as exc:
            logger.debug("Unable to write job ledger files in %s: %s", ledger_root, exc)

    with progress_lock:
        _sync_ledgers(1, "running")

    def _process_one(
        item: Tuple[int, Path, Optional[Path], str, Optional[Path]],
        wave: int,
    ) -> Optional[Dict[str, Any]]:
        idx, traj_path, run_root_dir, folder_name, dest_dir = item
        rfc_dir = traj_path.parent
        stem = re.sub(r"_trajectory$", "", traj_path.stem)
        bundle_names = _artifact_filenames(stem, target_format=fmt, in_place=False)
        inplace_names = _artifact_filenames(stem, target_format=fmt, in_place=True)
        try:
            if bundle_root and dest_dir is not None:
                dest_think_candidate = dest_dir / bundle_names["think"]
                src_think_candidate = rfc_dir / inplace_names["think"]
                reused = _can_reuse_existing_think(
                    dest_think_candidate,
                    mode=mode,
                    overwrite=overwrite,
                    target_format=fmt,
                    json_system_prompt_mode=prompt_mode,
                )
                src_reusable = False
                if not reused and _can_reuse_existing_think(
                    src_think_candidate,
                    mode=mode,
                    overwrite=overwrite,
                    target_format=fmt,
                    json_system_prompt_mode=prompt_mode,
                ):
                    reused = True
                    src_reusable = True

                materialize_protocol_bundle(
                    rfc_dir=rfc_dir,
                    think_json_path=src_think_candidate if (src_reusable and not dest_think_candidate.exists()) else None,
                    bundle_root=bundle_root,
                    folder_name=folder_name,
                    target_format=fmt,
                )
                think_path = generate_think_for_trajectory(
                    trajectory_json_path=traj_path,
                    model=model,
                    mode=mode,
                    run_root_dir=None,
                    overwrite=overwrite,
                    output_dir=dest_dir,
                    target_format=fmt,
                    json_system_prompt_mode=prompt_mode or DEFAULT_JSON_SYSTEM_PROMPT_MODE,
                )
                effective_dir = dest_dir
                active_names = bundle_names
            else:
                src_think_candidate = rfc_dir / inplace_names["think"]
                reused = _can_reuse_existing_think(
                    src_think_candidate,
                    mode=mode,
                    overwrite=overwrite,
                    target_format=fmt,
                    json_system_prompt_mode=prompt_mode,
                )
                with index_lock:
                    think_path = generate_think_for_trajectory(
                        trajectory_json_path=traj_path,
                        model=model,
                        mode=mode,
                        run_root_dir=run_root_dir,
                        overwrite=overwrite,
                        target_format=fmt,
                        json_system_prompt_mode=prompt_mode or DEFAULT_JSON_SYSTEM_PROMPT_MODE,
                    )
                effective_dir = rfc_dir
                active_names = inplace_names

            think_data = json.loads(think_path.read_text(encoding="utf-8"))
            traj_data = json.loads(traj_path.read_text(encoding="utf-8"))
            shapes_count = int(
                traj_data.get("stage6_cpsa4_solver", {})
                .get("shapes_analysis_from_shapes_txt", {})
                .get("total_realized_shapes", 0)
                or 0
            )
            shapes_xhtml = next(iter(sorted(effective_dir.glob("*_shapes.xhtml"))), None)
            scm_file = effective_dir / f"{stem}.scm"
            spec_json_file = effective_dir / active_names["spec_json"]

            sft_msgs = think_data["sft_messages"]
            prompt_chars = sum(len(m.get("content", "")) for m in sft_msgs[:2])
            completion_chars = len(sft_msgs[-1].get("content", ""))
            est_total_tokens = (prompt_chars + completion_chars) // 4
            spec_body_sha = think_data.get("spec_body_sha256") or ""
            if not spec_body_sha and len(sft_msgs) >= 3:
                asst_body = sft_msgs[-1].get("content", "")
                if "</think>" in asst_body:
                    spec_body_sha = compute_spec_body_sha256(
                        asst_body.split("</think>", 1)[1].strip(),
                        target_format=think_data.get("target_format", fmt),
                    )

            sft_rec = {
                "run_id": think_data["run_id"],
                "rfc_id": think_data["rfc_id"],
                "protocol_name": think_data["protocol_name"],
                "algebra": think_data["algebra"],
                "target_format": think_data.get("target_format", fmt),
                "spec_body_sha256": spec_body_sha,
                "quality_tier": think_data["quality_tier"],
                "synthesis_mode": think_data.get("synthesis_mode", ""),
                "synthesis_model": think_data.get("synthesis_model") or "",
                "folder_name": folder_name,
                "prompt_chars": prompt_chars,
                "completion_chars": completion_chars,
                "est_total_tokens": est_total_tokens,
                "messages": sft_msgs,
            }
            dpo_recs = [
                {
                    "run_id": think_data["run_id"],
                    "rfc_id": think_data["rfc_id"],
                    "protocol_name": think_data["protocol_name"],
                    "target_format": think_data.get("target_format", fmt),
                    "quality_tier": think_data["quality_tier"],
                    "folder_name": folder_name,
                    "chosen": list(pair["prompt_messages"]) + [{"role": "assistant", "content": pair["chosen_response"]}],
                    "rejected": list(pair["prompt_messages"]) + [{"role": "assistant", "content": pair["rejected_response"]}],
                    **pair,
                }
                for pair in think_data.get("dpo_contrastive_pairs", [])
            ]
            manifest_row = {
                "folder_name": folder_name,
                "rfc_id": think_data["rfc_id"],
                "rfc_title": think_data["rfc_title"],
                "protocol_name": think_data["protocol_name"],
                "algebra": think_data["algebra"],
                "target_format": think_data.get("target_format", fmt),
                "spec_body_sha256": spec_body_sha,
                "quality_tier": think_data["quality_tier"],
                "synthesis_mode": think_data.get("synthesis_mode", ""),
                "synthesis_model": think_data.get("synthesis_model") or "",
                "shapes_count": shapes_count,
                "dpo_pairs_count": len(dpo_recs),
                "prompt_chars": prompt_chars,
                "completion_chars": completion_chars,
                "est_total_tokens": est_total_tokens,
                "scm_file": scm_file.name if scm_file.exists() else "",
                "spec_json_file": spec_json_file.name if (fmt == "json" and spec_json_file.exists()) else "",
                "shapes_xhtml_file": shapes_xhtml.name if shapes_xhtml else "",
                "trajectory_file": traj_path.name,
                "think_file": think_path.name,
                "train_file": active_names["train"],
                "source_dir": str(rfc_dir),
            }

            result_dict = {
                "idx": idx,
                "think_path": think_path,
                "sft_rec": sft_rec,
                "dpo_recs": dpo_recs,
                "manifest_row": manifest_row,
            }

            with progress_lock:
                succeeded_by_idx[idx] = result_dict
                failed_by_idx.pop(idx, None)
                if reused:
                    reused_counter["count"] += 1
                succeeded_now = len(succeeded_by_idx)
                failed_now = len(failed_by_idx)
                _sync_ledgers(wave, "running")

            _emit({
                "type": "item_completed",
                "index": succeeded_now,
                "total": len(work_items),
                "wave": wave,
                "failed_count": failed_now,
                "folder_name": folder_name,
                "rfc_id": think_data["rfc_id"],
                "rfc_title": think_data["rfc_title"],
                "protocol_name": think_data["protocol_name"],
                "algebra": think_data["algebra"],
                "target_format": think_data.get("target_format", fmt),
                "quality_tier": think_data["quality_tier"],
                "synthesis_mode": think_data.get("synthesis_mode", ""),
                "synthesis_model": think_data.get("synthesis_model") or "",
                "reused": reused,
                "dpo_pairs_count": len(dpo_recs),
                "think_path": str(think_path),
                "protocol_dir": str(effective_dir),
            })

            return result_dict
        except Exception as exc:
            err_msg = str(exc)
            err_lower = err_msg.lower()
            is_permanent = "content_filter" in err_lower or "provider refused request" in err_lower
            logger.error(
                "Wave %d/%d failed synthesizing <think> for %s (%s): %s",
                wave,
                effective_max_rounds,
                folder_name,
                traj_path.name,
                err_msg,
            )
            with progress_lock:
                prev_attempts = int(failed_by_idx.get(idx, {}).get("attempts", 0))
                failed_by_idx[idx] = {
                    "idx": idx,
                    "folder_name": folder_name,
                    "trajectory_file": traj_path.name,
                    "trajectory_path": str(traj_path),
                    "wave": wave,
                    "attempts": prev_attempts + 1,
                    "permanent": is_permanent,
                    "last_error": err_msg,
                    "updated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                }
                done_now = len(succeeded_by_idx) + len(failed_by_idx)
                failed_now = len(failed_by_idx)
                _sync_ledgers(wave, "running")
            _emit({
                "type": "item_failed",
                "index": done_now,
                "total": len(work_items),
                "wave": wave,
                "failed_count": failed_now,
                "folder_name": folder_name,
                "trajectory_file": traj_path.name,
                "permanent": is_permanent,
                "error": err_msg,
            })
            return None

    for wave in range(1, effective_max_rounds + 1):
        pending_items = [
            wi
            for wi in work_items
            if wi[0] not in succeeded_by_idx and not failed_by_idx.get(wi[0], {}).get("permanent")
        ]
        if not pending_items:
            break
        last_wave_ran = wave
        if wave > 1:
            wave_workers = max(1, (effective_workers + 1) // 2)
            cooldown = min(30.0, float(retry_cooldown_seconds) * (wave - 1))
            logger.warning(
                "Queue drain wave %d/%d: retrying %d failed protocol(s) with %d worker(s) after %.1fs cooldown...",
                wave,
                effective_max_rounds,
                len(pending_items),
                wave_workers,
                cooldown,
            )
            if cooldown > 0:
                time.sleep(cooldown)
            _emit({
                "type": "retry_wave_started",
                "wave": wave,
                "max_rounds": effective_max_rounds,
                "pending": len(pending_items),
                "workers": wave_workers,
            })
        else:
            wave_workers = effective_workers

        if wave_workers == 1 or len(pending_items) <= 1:
            for wi in pending_items:
                _process_one(wi, wave)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=wave_workers) as pool:
                futures = [pool.submit(_process_one, wi, wave) for wi in pending_items]
                for fut in concurrent.futures.as_completed(futures):
                    fut.result()

    results_ordered: List[Optional[Dict[str, Any]]] = [succeeded_by_idx.get(wi[0]) for wi in work_items]
    final_failed_jobs = [failed_by_idx[k] for k in sorted(failed_by_idx)]
    _set_last_failed_jobs(final_failed_jobs)
    final_state = "completed" if not final_failed_jobs else "completed_with_failures"
    with progress_lock:
        _sync_ledgers(last_wave_ran, final_state)

    generated_think_files: List[Path] = []
    sft_records: List[Dict[str, Any]] = []
    dpo_records: List[Dict[str, Any]] = []
    manifest_rows: List[Dict[str, Any]] = []

    for res in results_ordered:
        if not res:
            continue
        generated_think_files.append(res["think_path"])
        sft_records.append(res["sft_rec"])
        dpo_records.extend(res["dpo_recs"])
        manifest_rows.append(res["manifest_row"])

    # Determine export root for MANIFEST.csv, sft_train.jsonl, and dpo_pairs.jsonl
    export_root: Optional[Path] = bundle_root
    if export_root is None and len(unique_run_roots) == 1:
        export_root = next(iter(unique_run_roots))

    if bundle_root and manifest_rows:
        manifest_path = bundle_root / "MANIFEST.csv"
        fieldnames = list(manifest_rows[0].keys())
        with open(manifest_path, "w", encoding="utf-8", newline="") as mf:
            writer = csv.DictWriter(mf, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(manifest_rows)
        logger.info("Exported %d protocol rows to %s", len(manifest_rows), manifest_path)

    if export_jsonl and export_root and generated_think_files:
        consolidated_names = _artifact_filenames("protocol", target_format=fmt, in_place=in_place)
        sft_jsonl_path = export_root / consolidated_names["consolidated_sft"]
        with open(sft_jsonl_path, "w", encoding="utf-8") as sft_f:
            for rec in sft_records:
                sft_f.write(json.dumps(rec) + "\n")
        logger.info("Exported %d SFT records to %s", len(sft_records), sft_jsonl_path)

        if dpo_records:
            dpo_jsonl_path = export_root / consolidated_names["consolidated_dpo"]
            with open(dpo_jsonl_path, "w", encoding="utf-8") as dpo_f:
                for rec in dpo_records:
                    dpo_f.write(json.dumps(rec) + "\n")
            logger.info("Exported %d DPO contrastive pairs to %s", len(dpo_records), dpo_jsonl_path)

    cost_summary = get_think_cost_summary()
    _emit({
        "type": "batch_completed",
        "total": len(generated_think_files),
        "failed": len(final_failed_jobs),
        "waves_run": last_wave_ran,
        "target_format": fmt,
        "sft_count": len(sft_records),
        "dpo_count": len(dpo_records),
        "cost_usd": cost_summary["cost_usd"],
        "bundle_dir": str(bundle_root) if bundle_root else None,
        "export_root": str(export_root) if export_root else None,
    })

    return generated_think_files


def process_run_directory(
    target_path: Path,
    model: Optional[str] = None,
    mode: str = "auto",
    min_tier: str = "BRONZE",
    export_jsonl: bool = True,
    overwrite: bool = False,
    deduplicate: bool = True,
    bundle_dir: Optional[Path] = None,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    workers: int = 1,
    max_rounds: int = 3,
    target_format: str = "scm",
    json_system_prompt_mode: str = DEFAULT_JSON_SYSTEM_PROMPT_MODE,
) -> List[Path]:
    """Processes a timestamped run directory (via `metadata_index.json`), an RFC directory,
    or a single `<protocol>_trajectory.json` file, generating `<protocol>_think*.json` files
    and optional consolidated `sft_train*.jsonl` / `dpo_pairs*.jsonl` datasets.
    """
    return process_targets(
        target_paths=[target_path],
        model=model,
        mode=mode,
        min_tier=min_tier,
        export_jsonl=export_jsonl,
        overwrite=overwrite,
        deduplicate=deduplicate,
        bundle_dir=bundle_dir,
        on_event=on_event,
        workers=workers,
        max_rounds=max_rounds,
        target_format=target_format,
        json_system_prompt_mode=json_system_prompt_mode,
    )
