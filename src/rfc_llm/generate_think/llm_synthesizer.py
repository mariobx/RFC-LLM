"""LLM and DSPy Hindsight Reasoning (<think>) Synthesizer with Cost Telemetry."""

import json
import random
import threading
import time
from typing import Any, Dict, Optional, Tuple

import dspy
import litellm

from rfc_llm.generate_think.deterministic import _extract_compiler_backtracking_summary
from rfc_llm.generate_think.hygiene import (
    _clean_rfc_title,
    _clean_scm_herald_repair_logs,
    _clean_spec_slice,
    _compose_comprehensive_monologue,
    _normalize_target_format,
    _parse_think_synthesizer_json,
    _sanitize_hindsight_leakage,
    _serialize_protocol_ast_json,
    _strip_archival_scm_headers,
)
from rfc_llm.generate_think.think_schema import (
    SynthesizedJsonReasoningSteps,
    SynthesizedReasoningSteps,
)
from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.prompt_loader import (
    PROMPT_THINK_SYNTHESIZER,
    PROMPT_THINK_SYNTHESIZER_JSON,
    build_schema_system_prompt,
    load_prompt,
)
from rfc_llm.system_config import SYSTEM_CONFIG

__all__ = [
    "CPSAHindsightReasoningSignature",
    "CPSAHindsightJsonReasoningSignature",
    "CPSAHindsightThinkModule",
    "reset_think_cost_ledger",
    "record_think_llm_usage",
    "get_think_cost_summary",
    "synthesize_reasoning_steps_via_dspy_or_llm",
    "_compute_retry_backoff",
]

logger = get_pipeline_logger("think_synthesizer")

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

    from rfc_llm.cost_tracker import GLOBAL_COST_TRACKER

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


def synthesize_reasoning_steps_via_dspy_or_llm(
    trajectory_data: Dict[str, Any],
    model: Optional[str] = None,
    allow_fallback: bool = True,
    target_format: str = "scm",
    max_tokens: Optional[int] = None,
    timeout: Optional[int] = None,
) -> Tuple[SynthesizedReasoningSteps, str]:
    """Synthesizes `<think>` steps via single-call LiteLLM structured JSON completion (with 3x
    transient backoff retry and exact cost telemetry), secondary DSPy `JSONAdapter` fallback,
    and optional deterministic AST compiler fallback.
    """
    import rfc_llm.generate_think.dspy_think_synthesizer as _facade

    fmt = _normalize_target_format(target_format)
    prompt_file = PROMPT_THINK_SYNTHESIZER_JSON if fmt == "json" else PROMPT_THINK_SYNTHESIZER
    stage_cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
        "think",
        model=model,
        max_tokens=max_tokens,
        timeout=timeout,
    )
    model_name = stage_cfg.model
    sampling_temp = stage_cfg.temperature if stage_cfg.temperature is not None else 0.2
    request_timeout = stage_cfg.timeout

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

    effective_max_tokens: Optional[int] = stage_cfg.max_tokens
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
                timeout=request_timeout,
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
                and (effective_max_tokens is None or effective_max_tokens > 16384)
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
        return (
            _facade.compile_deterministic_reasoning_steps(trajectory_data, target_format=fmt),
            "deterministic_ast_compiler",
        )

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
        lm_params.setdefault("timeout", request_timeout)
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
        return (
            _facade.compile_deterministic_reasoning_steps(trajectory_data, target_format=fmt),
            "deterministic_ast_compiler",
        )
