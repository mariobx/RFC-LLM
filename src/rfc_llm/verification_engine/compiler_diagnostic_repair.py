"""Compiler Diagnostic Repair Engine with RAG-Guided Self-Healing.

Analyzes `cpsa4roletran` and `cpsa4` compiler diagnostics, formulates an
abstracted conceptual RAG query using the configured query model, retrieves
authoritative MITRE CPSA 4.4.9 manual chunks, and repairs the failing
`CPSAProtocolSpecification` AST.
"""

import re
import time
from typing import Literal, Optional
import litellm

from rfc_llm import rag_retriever_client
from rfc_llm.intermediate_representation.protocol_syntax_tree import CPSAProtocolSpecification
from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.prompt_loader import (
    PROMPT_COMPILER_REPAIR,
    PROMPT_RAG_QUERY_FORMULATION,
    build_schema_system_prompt,
    load_prompt,
    parse_llm_json,
)
from rfc_llm.rag_retriever_client import (
    get_cpsa_manual_retriever,
    run_agentic_cpsa_searcher,
)
from rfc_llm.semantic_extraction.constrained_protocol_extractor import (
    ensure_three_point_of_view_skeletons,
)
from rfc_llm.system_config import SYSTEM_CONFIG, complete_llm_request, step_down_reasoning_effort
from rfc_llm.verification_engine.snowball_autopsy import is_snowball_state_error

logger = get_pipeline_logger("diagnostic_repair")

LAST_REPAIR_METADATA: dict = {
    "rag_query": None,
    "retrieved_chunk_ids": [],
}


def fallback_sanitize_diagnostic_query(diagnostic: str, failure_stage: str) -> str:
    """Fallback sanitizer for compiler diagnostics when LLM query formulation is unavailable,
    stripping file paths, line numbers, and Make boilerplate.
    """
    cleaned = re.sub(r"MITRE build failed for [^:]+:\s*", "", diagnostic, flags=re.IGNORECASE)
    cleaned = re.sub(r"make(\[\d+\])?:.*", "", cleaned)
    cleaned = re.sub(r"[a-zA-Z0-9_\-\./]+\.(scm|txt|xhtml|mk|hs|pl)(:\d+:\d+)?:?", "", cleaned)
    cleaned = re.sub(r"\(.*?\)", "", cleaned)
    cleaned = re.sub(r'["\':*#\n\r]', " ", cleaned)
    tokens = [
        token
        for token in cleaned.split()
        if len(token) > 2
        and not token.isdigit()
        and token.lower() not in {"error", "exit", "code", "failed"}
    ]
    concise_tokens = " ".join(tokens[:5])
    if concise_tokens:
        return f"CPSA {failure_stage} {concise_tokens} syntax manual error rule fix"
    return f"CPSA {failure_stage} syntax manual error rule fix"


def formulate_rag_diagnostic_query(
    diagnostic: str,
    failure_stage: str,
    model: Optional[str] = None,
    max_tokens: Optional[int] = None,
    timeout: Optional[int] = None,
) -> str:
    """Uses a dedicated LLM call to formulate a targeted conceptual query for the MITRE CPSA manual,
    purging concrete variable names and local file paths. Falls back to deterministic sanitization if offline.
    """
    query_cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
        "query",
        model=model,
        max_tokens=max_tokens,
        timeout=timeout,
    )
    query_model = query_cfg.model
    sampling_temp = query_cfg.temperature if query_cfg.temperature is not None else 0.0
    system_prompt = load_prompt(PROMPT_RAG_QUERY_FORMULATION)
    try:
        llm_kwargs = SYSTEM_CONFIG.get_llm_kwargs(
            query_model,
            temperature=sampling_temp,
            max_tokens=query_cfg.max_tokens,
        )
        user_prompt = f"Failure Stage: {failure_stage}\nCompiler Diagnostic:\n{diagnostic}"
        response = litellm.completion(
            **llm_kwargs,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            timeout=query_cfg.timeout,
        )
        from rfc_llm.cost_tracker import GLOBAL_COST_TRACKER
        GLOBAL_COST_TRACKER.record_llm_call(
            response,
            role="query",
            model_name=query_model,
            stage=5 if failure_stage == "roletran" else 6,
        )
        raw_content = response.choices[0].message.content
        if raw_content:
            query = " ".join(raw_content.strip().strip('"').strip("'").split())
            if query:
                return query
    except Exception as exc:
        logger.warning("LLM diagnostic query generation failed (%s), using fallback sanitizer", exc)

    return fallback_sanitize_diagnostic_query(diagnostic, failure_stage)


def repair_protocol_specification(
    failing_spec: CPSAProtocolSpecification,
    error_diagnostic: str,
    verbatim_slice: str,
    failure_stage: Literal["roletran", "solver"],
    model: Optional[str] = None,
    query_model: Optional[str] = None,
    cycle_detected: bool = False,
    use_agentic_searcher: bool = True,
    prior_attempts: Optional[list] = None,
    max_tokens: Optional[int] = None,
    timeout: Optional[int] = None,
    query_max_tokens: Optional[int] = None,
    query_timeout: Optional[int] = None,
    reasoning_effort: Optional[str] = None,
) -> CPSAProtocolSpecification:
    """Uses Two-Speed Pinned Header + Agentic CPSA Knowledge Base Searcher to patch a failing CPSAProtocolSpecification."""
    repair_cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
        "repair",
        model=model,
        max_tokens=max_tokens,
        timeout=timeout,
        reasoning_effort=reasoning_effort,
    )
    model_name = repair_cfg.model
    logger.info(
        "Executing repair for stage '%s' using %s%s (cycle_detected=%s, use_agentic_searcher=%s) with diagnostic: %s",
        failure_stage,
        model_name,
        f" [reasoning_effort={repair_cfg.reasoning_effort}]" if repair_cfg.reasoning_effort else "",
        cycle_detected,
        use_agentic_searcher,
        error_diagnostic,
    )

    # 1. Run Agentic CPSA Knowledge Base Searcher when triggered (Attempt #3+, repeated diagnostic, or cycle)
    global LAST_REPAIR_METADATA
    retriever = get_cpsa_manual_retriever() if use_agentic_searcher else None
    if retriever and use_agentic_searcher:
        try:
            query_cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
                "query",
                model=query_model,
                max_tokens=query_max_tokens,
                timeout=query_timeout,
            )
        except ValueError:
            query_cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
                "query",
                model=query_model,
                global_model=model_name,
                max_tokens=query_max_tokens,
                timeout=query_timeout,
            )
        guidance_text = run_agentic_cpsa_searcher(
            error_diagnostic=error_diagnostic,
            failure_stage=failure_stage,
            failing_spec=failing_spec,
            model=query_cfg.model,
            cycle_detected=cycle_detected,
            fallback_query_fn=fallback_sanitize_diagnostic_query,
            max_tokens=query_cfg.max_tokens,
            timeout=query_cfg.timeout,
        )
        LAST_REPAIR_METADATA = {
            "rag_query": rag_retriever_client.LAST_SEARCHER_QUERY,
            "retrieved_chunk_ids": list(rag_retriever_client.LAST_RETRIEVED_CHUNK_IDS),
            "searcher_diagnosis": rag_retriever_client.LAST_SEARCHER_DIAGNOSIS,
            "searcher_turns": list(rag_retriever_client.LAST_SEARCHER_TRACE),
        }
    else:
        LAST_REPAIR_METADATA = {
            "rag_query": None,
            "retrieved_chunk_ids": [],
            "searcher_diagnosis": None,
            "searcher_turns": [],
        }
        guidance_text = (
            "Fast Direct Repair Pass: Apply the Pinned MITRE CPSA 4.4.9 Core Rules & Common Diagnostics "
            "in the system prompt to resolve the compiler diagnostic directly."
        )

    cycle_warning = ""
    if cycle_detected:
        cycle_warning = (
            "\n\nCRITICAL WARNING: An oscillation/cycle was detected. You previously generated a specification "
            "identical or near-identical to this one that already failed. Do NOT repeat the previous edits. "
            "You MUST apply an alternative repair strategy (e.g. check sort declarations, add missing variables to role inputs, "
            "or adjust preskeleton non-originating/unique-originating assumptions) to escape this cycle."
        )

    snowball_directive = ""
    if is_snowball_state_error(error_diagnostic):
        snowball_directive = (
            "\n\nMANDATORY TIER-3 SNOWBALL STATE RECOVERY PROTOCOL (Applies ONLY to State-Space Snowballing):\n"
            "Tier 1 non-default search orders (`--try-old-strands`, `--check-nonces`, `--reverse-nodes`) already "
            "failed to terminate on this specification, proving a structural unification cycle (`unify_0` / `cows` loop). "
            "Inspect the `CPSA 4.4.9 SNOWBALL STATE AUTOPSY REPORT` in the diagnostic above and apply ALL of the following "
            "structural fixes while preserving strict 1-to-1 fidelity to the RFC:\n"
            "1. DOMAIN-SEPARATE EVERY `enc` AND `hash` TERM USING RFC MESSAGE HEADERS/TYPES: Distinguish request vs. "
            "response `[\"enc\", ...]` and `[\"hash\", ...]` terms using the actual RFC message type, header, opcode, "
            "or label fields from the Verbatim RFC Exchange Specification (and distinct prefix sorts `data` vs `text`) "
            "so outgoing ciphertexts/hashes cannot unify with incoming receptions of the same key sort.\n"
            "2. ADD PRINCIPAL INEQUALITY FACTS (`neq`): In every `CPSAPreskeleton` declaring two or more `name` variables "
            "(e.g. `client_id`, `server_id`), add `[\"neq\", \"<name_a>\", \"<name_b>\"]` to `facts` to block `A = B` "
            "symmetric key reflection.\n"
            "3. ENFORCE `data` vs `text` SORT SEPARATION (CPSA Primer §16.2): Declare fresh `uniq-orig` nonces/challenges/secrets "
            "with `\"sort\": \"data\"` and predictable RFC identifiers/headers/labels with `\"sort\": \"text\"`.\n"
            "4. BIND PRINCIPAL IDENTITIES INSIDE ENCRYPTED FLIGHTS: Include the communicating `name` variables inside the "
            "`[\"enc\", ...]` terms of the looping role identified in the autopsy so regular augmentation binds to existing "
            "principals instead of spawning unbounded `*-0, *-1` strands."
        )

    # Preserve the full verbatim/paired protocol specification during repair (up to 48,000 chars)
    # so late security sections, key derivations, and extensions are never truncated away.
    repair_slice_max_chars = 48000
    slice_snippet = verbatim_slice[:repair_slice_max_chars]
    if len(verbatim_slice) > repair_slice_max_chars:
        slice_snippet += (
            f"\n... [Remaining RFC specification text truncated at {repair_slice_max_chars:,}-char repair cap] ..."
        )

    prior_history_block = ""
    if prior_attempts:
        joined_history = "\n".join(f"- {item}" for item in prior_attempts)
        prior_history_block = (
            f"\n\nPrior Failed Repair Attempts on This Specification (Do NOT repeat edits that caused these errors):\n"
            f"{joined_history}"
        )

    user_prompt = (
        f"Failing Protocol: {failing_spec.protocol_name}\n"
        f"Failure Stage: {failure_stage}\n"
        f"Compiler Diagnostic / Error:\n{error_diagnostic}{prior_history_block}\n\n"
        "MITRE CPSA Reference Guidance (Helper Only - Explains syntax rules and failure mechanisms):\n"
        f"{guidance_text}\n\n"
        "Verbatim RFC Exchange Specification (Excerpt for repair context):\n"
        f"{slice_snippet}\n\n"
        "Current Failing CPSA Specification (JSON):\n"
        f"{failing_spec.model_dump_json(indent=2)}{cycle_warning}{snowball_directive}\n\n"
        "Provide the complete repaired CPSAProtocolSpecification resolving the error without inventing fictional protocol terms."
    )

    # Use higher temperature if cycle detected or on timeout retry to break out of repetitive token loops
    base_temp = repair_cfg.temperature
    sampling_temperature = max(0.5, base_temp or 0.0) if cycle_detected else base_temp
    system_prompt = build_schema_system_prompt(
        PROMPT_COMPILER_REPAIR,
        CPSAProtocolSpecification,
    )

    response = None
    active_effort = repair_cfg.reasoning_effort
    for retry_idx in range(4):
        effective_temp = (
            max(0.5, sampling_temperature or 0.0)
            if retry_idx > 0
            else sampling_temperature
        )
        llm_kwargs = SYSTEM_CONFIG.get_llm_kwargs(
            model_name,
            temperature=effective_temp,
            max_tokens=repair_cfg.max_tokens,
            json_mode=True,
            reasoning_effort=active_effort,
        )
        try:
            response = complete_llm_request(
                llm_kwargs,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                timeout=repair_cfg.timeout,
                num_retries=0,
                completion_fn=litellm.completion,
                stage="repair",
            )
            from rfc_llm.cost_tracker import GLOBAL_COST_TRACKER
            GLOBAL_COST_TRACKER.record_llm_call(
                response,
                role="repair",
                model_name=model_name,
                stage=5 if failure_stage == "roletran" else 6,
            )
            raw_probe = (response.choices[0].message.content or "").strip() if getattr(response, "choices", None) else ""
            if (not raw_probe or raw_probe == "{}") and retry_idx < 3:
                next_effort = step_down_reasoning_effort(active_effort)
                logger.warning(
                    "Repair retry %d returned thinking-starved empty JSON (%r) at effort=%s; "
                    "stepping down to effort=%s...",
                    retry_idx + 1,
                    raw_probe,
                    active_effort,
                    next_effort,
                )
                active_effort = next_effort
                continue
            break
        except Exception as exc:
            err_msg = str(exc)
            if (
                any(
                    token in err_msg
                    for token in (
                        "429",
                        "Quota exceeded",
                        "RateLimitError",
                        "Timeout",
                        "timed out",
                        "BadGateway",
                        "502",
                        "503",
                        "504",
                        "incomplete",
                        "output budget",
                    )
                )
                and retry_idx < 3
            ):
                wait_seconds = 15 * (retry_idx + 1)
                logger.warning(
                    "Transient error during repair pass. Waiting %ds before retry: %s",
                    wait_seconds,
                    exc,
                )
                time.sleep(wait_seconds)
            else:
                raise

    raw_content = response.choices[0].message.content
    parsed_data = parse_llm_json(raw_content)

    repaired_spec = CPSAProtocolSpecification.model_validate(parsed_data)
    repaired_spec = ensure_three_point_of_view_skeletons(repaired_spec)

    logger.info("Repair pass completed for '%s'", repaired_spec.protocol_name)
    return repaired_spec
