"""Text, Herald, AST-JSON, Diagnostic, and Monologue Hygiene Utilities for Phase 3."""

import copy
import hashlib
import json
import re
from typing import Any, Dict, List, Optional

import json_repair

from rfc_llm.generate_think.think_schema import SynthesizedReasoningSteps
from rfc_llm.intermediate_representation.protocol_syntax_tree import CPSAProtocolSpecification
from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.prompt_loader import _unwrap_schema_envelope

__all__ = [
    "VALID_TARGET_FORMATS",
    "VALID_JSON_SYSTEM_PROMPT_MODES",
    "DEFAULT_JSON_SYSTEM_PROMPT_MODE",
    "compute_spec_body_sha256",
    "_normalize_target_format",
    "_normalize_json_system_prompt_mode",
    "_format_sexpr",
    "_format_json_term",
    "_clean_rfc_title",
    "_clean_spec_slice",
    "_strip_archival_scm_headers",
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

VALID_TARGET_FORMATS = ("scm", "json")
VALID_JSON_SYSTEM_PROMPT_MODES = ("compact", "schema", "stage2")
DEFAULT_JSON_SYSTEM_PROMPT_MODE = "compact"

_HERALD_REPAIR_REGEX = re.compile(
    r"snowball\s+repair|repair\s+attempt\s*#|repair\s+note\s*:|repair\s*:|repair\s+for\s+|"
    r"tier-\d+\s+repair|remaining\s+open\s+issue|primary_secrecy_goals",
    re.IGNORECASE,
)

_STAGE2_GATEKEEPER_KEYS = frozenset({"is_verifiable_protocol", "ineligibility_reason", "auth_only_rationale"})

_RAW_LISP_LEAK_RE = re.compile(
    r"\(\s*(?:defprotocol|defrole|defskeleton|defstrandmax|defstrand|deflistener|herald)\b"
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
