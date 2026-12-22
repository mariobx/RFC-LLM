"""Main Pipeline Orchestrator for RFC-to-CPSA Synthesis.

Coordinates the 6-stage synthesis pipeline for a single RFC document:
- Stage 1 (Document Intake): Tier 0 Header Filter, TOC Parsing, Tier 1 Applicability Gate,
  Exchange Section Routing, and Verbatim Section Slicing.
- Stage 2 (JSON CPSA Generation): Constrained Protocol Extraction with RAG grounding and 1-shot schema correction.
- Stage 3 (CPSA4json -> scm): CPSA JSON Serialization and Scheme S-Expression Emission (`cpsa4json`).
- Stage 4 (Roletran Check): Pre-Flight Executability Check (`cpsa4roletran` / `cpsa4 -l 1`).
- Stage 5 (Self-Healing Loop): Cycle-aware RAG diagnostic repair loop for pre-flight defects.
- Stage 6 (CPSA Compilation): MITRE CPSA compilation and shape realization (`make` / `cpsa4` / `cpsa4shapes` / `cpsa4graph`, 60s hard cap) with RAG self-healing.
"""

import datetime as dt
import hashlib
import json
import logging
import re
import time
from pathlib import Path
from typing import List, Optional, Tuple
from pydantic import BaseModel, Field

from rfc_llm.code_generation.cpsa_scheme_emitter import emit_cpsa_scheme, sanitize_protocol_stem
from rfc_llm.document_ingestion.handshake_section_router import route_handshake_sections
from rfc_llm.document_ingestion.programmatic_debloater import debloat_protocol_slice
from rfc_llm.document_ingestion.protocol_applicability_gate import evaluate_protocol_applicability
from rfc_llm.document_ingestion.rfc_header_filter import filter_rfc_header
from rfc_llm.document_ingestion.rfc_style_distiller import (
    build_paired_modeling_context,
    sanitize_paired_stem,
    synthesize_or_load_rfc_style_slice,
)
from rfc_llm.document_ingestion.rfc_toc_parser import parse_table_of_contents
from rfc_llm.document_ingestion.verbatim_section_slicer import slice_verbatim_sections
from rfc_llm.intermediate_representation.protocol_syntax_tree import CPSAProtocolSpecification
from rfc_llm.logging_config import (
    PipelineMetricsCSVLogger,
    configure_pipeline_logging,
    get_pipeline_logger,
    log_structured_event,
)
from rfc_llm.pipeline_events import GLOBAL_EVENT_BUS
from rfc_llm.semantic_extraction import constrained_protocol_extractor
from rfc_llm.semantic_extraction.constrained_protocol_extractor import extract_protocol_specification
from rfc_llm.system_config import SYSTEM_CONFIG, StageLLMConfig
from rfc_llm.verification_engine import compiler_diagnostic_repair
from rfc_llm.verification_engine.compiler_diagnostic_repair import repair_protocol_specification
from rfc_llm.verification_engine.crypto_regression_guard import audit_repair_crypto_regression
from rfc_llm.verification_engine.mitre_build_orchestrator import (
    CPSABuildArtifacts,
    execute_mitre_make_build,
)
from rfc_llm.verification_engine.mitre_toolchain_extras import semantic_cpsa_diff
from rfc_llm.verification_engine.snowball_autopsy import is_snowball_state_error
from rfc_llm.verification_engine.roletran_executability_gate import (
    RoletranVerificationResult,
    verify_role_executability,
)
from rfc_llm.verification_engine.trajectory_metadata_exporter import (
    update_run_metadata_index,
    write_trajectory_metadata_bundle,
)

logger = get_pipeline_logger("orchestrator")


class PipelineExecutionSummary(BaseModel):
    """Execution summary of an end-to-end RFC synthesis run."""

    rfc_id: str = Field(..., description="Target RFC identifier")
    protocol_name: Optional[str] = Field(None, description="Identified protocol name")
    is_eligible: bool = Field(..., description="Whether the RFC passed intake filtering")
    selected_sections: List[str] = Field(default_factory=list, description="RFC sections sliced for synthesis")
    sliced_lines_count: int = Field(default=0, description="Number of lines in the verbatim slice")
    roletran_passed: bool = Field(default=False, description="Whether static role executability passed")
    build_successful: bool = Field(default=False, description="Whether MITRE make build succeeded")
    build_artifacts: Optional[CPSABuildArtifacts] = Field(None, description="Generated verification artifacts")
    trajectory_json_path: Optional[Path] = Field(None, description="Path to the generated trajectory metadata JSON")
    quality_tier: Optional[str] = Field(None, description="Programmatic verification quality tier (GOLD/SILVER/BRONZE/REJECTED)")
    security_findings: Optional[dict] = Field(None, description="Formal CPSA security findings report")
    intake_rationale: Optional[str] = Field(None, description="Stage 1c applicability gate rationale")
    duration_seconds: float = Field(default=0.0, description="Total pipeline execution time")
    cost_usd: float = Field(default=0.0, description="Total estimated LLM cost in USD for this RFC")
    cost_telemetry: dict = Field(default_factory=dict, description="Per-role token and USD cost breakdown")
    error_message: Optional[str] = Field(None, description="Diagnostic error if pipeline halted")


def _compact_diagnostic_headline(diag: Optional[str]) -> str:
    """Strips multi-line Snowball Autopsy blocks for concise console/CSV summaries while preserving the primary error."""
    if not diag:
        return ""
    marker = "=== CPSA 4.4.9 SNOWBALL STATE AUTOPSY REPORT"
    if marker in diag:
        head = diag.split(marker, 1)[0].strip()
        first_line = head.splitlines()[0].strip() if head else "CPSA state-space snowball timeout"
        return f"{first_line} [Snowball Autopsy attached in trajectory/RAG tab]"
    return diag


def _extract_rfc_abstract(raw_rfc_text: str) -> str:
    """Extracts the abstract section from the top 120 lines of an RFC document."""
    lines = raw_rfc_text.splitlines()
    for line_idx, line in enumerate(lines[:120]):
        if line.strip().lower() == "abstract":
            return "\n".join(lines[line_idx + 1 : line_idx + 35])
    return ""


def _extract_body_preview(raw_rfc_text: str, max_chars: int = 2500) -> str:
    """Extracts a clean opening preview slice for Stage 1 when Abstract or TOC is thin/absent."""
    lines = raw_rfc_text.splitlines()
    cleaned: List[str] = []
    # Skip boilerplate page headers / blank lead-in lines
    for ln in lines:
        s = ln.strip()
        if not cleaned and (
            not s
            or s.startswith("\x0c")
            or re.match(r"^(?:Network Working Group|Internet-Draft|Request for Comments:|Category:|ISSN:|Expires:|Updates:|Obsoletes:)", s, re.IGNORECASE)
        ):
            continue
        if s.startswith("\x0c"):
            continue
        cleaned.append(ln)
        if sum(len(x) + 1 for x in cleaned) >= max_chars * 2:
            break
    if not cleaned:
        return raw_rfc_text[:max_chars].strip()
    joined = "\n".join(cleaned)
    # Jump past Table of Contents if present in the preview window
    toc_end_match = re.search(r"^\s*(?:1(?:\.|\s)\s*(?:Introduction|Scope|Overview|Purpose|Background)\b)", joined, re.MULTILINE | re.IGNORECASE)
    if toc_end_match and toc_end_match.start() < max_chars:
        return joined[toc_end_match.start() : toc_end_match.start() + max_chars].strip()
    return joined[:max_chars].strip()


def _read_scm_safe(scm_path: Optional[Path]) -> Optional[str]:
    if scm_path and scm_path.exists():
        return scm_path.read_text(encoding="utf-8", errors="replace")
    return None


def _log_repair_semantic_diff(
    stage_label: str,
    attempt: int,
    max_attempts: int,
    prev_scm: Optional[str],
    candidate_scm: Optional[str],
) -> Optional[dict]:
    """Compares previous vs candidate repair `.scm` via `cpsa4diff` modulo comments.

    Logs full structural diff telemetry at DEBUG and emits a WARNING when a repair
    attempt produces zero structural diff (cosmetic comment/whitespace-only patch).
    """
    if not prev_scm or not candidate_scm:
        return None
    try:
        diff_res = semantic_cpsa_diff(
            prev_scm,
            candidate_scm,
            ignore_keywords=("comment",),
        )
        log_structured_event(
            logger,
            logging.DEBUG,
            f"{stage_label}_repair_semantic_diff",
            attempt=attempt,
            max_attempts=max_attempts,
            has_structural_diff=diff_res.has_structural_diff,
            diff_sexprs_count=diff_res.diff_sexprs_count,
            used_binary=diff_res.used_binary,
            duration_ms=diff_res.duration_ms,
        )
        if diff_res.diff_output and logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "%s repair attempt %d/%d semantic diff:\n%s",
                stage_label,
                attempt,
                max_attempts,
                diff_res.diff_output[:800],
            )
        if not diff_res.has_structural_diff:
            log_structured_event(
                logger,
                logging.WARNING,
                f"{stage_label}_cosmetic_only_repair_patch",
                attempt=attempt,
                max_attempts=max_attempts,
                used_binary=diff_res.used_binary,
                ignored_keywords=diff_res.ignored_keywords,
                detail="No structural CPSA S-expression diff modulo comments/whitespace",
            )
        return {
            "has_structural_diff": diff_res.has_structural_diff,
            "diff_sexprs_count": diff_res.diff_sexprs_count,
            "used_binary": diff_res.used_binary,
            "duration_ms": diff_res.duration_ms,
        }
    except Exception as diff_exc:
        logger.debug(
            "%s semantic_cpsa_diff skipped on attempt %d/%d: %s",
            stage_label,
            attempt,
            max_attempts,
            diff_exc,
        )
        return None


def _compute_ast_hash(spec: CPSAProtocolSpecification) -> str:
    """Computes a canonical SHA-256 hash of a protocol AST excluding cosmetic prose fields
    (`herald_comment`, `ineligibility_reason`, `description`, `comment`, `rfc_field`) so text variations
    across repair passes never mask an AST cycle.
    """
    payload = spec.model_dump(exclude={"herald_comment", "ineligibility_reason"})
    for role in payload.get("roles", []):
        role.pop("description", None)
        role.pop("comment", None)
        for v in role.get("variables", []):
            v.pop("description", None)
            v.pop("rfc_field", None)
        for ev in role.get("trace", []):
            ev.pop("description", None)
    for skel in payload.get("skeletons", []):
        skel.pop("description", None)
        skel.pop("comment", None)
        for v in skel.get("variables", []):
            v.pop("description", None)
            v.pop("rfc_field", None)
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _try_resolve_stage_llm_config(
    stage: str,
    *,
    model: Optional[str] = None,
    global_model: Optional[str] = None,
    max_tokens: Optional[int] = None,
    global_max_tokens: Optional[int] = None,
    timeout: Optional[int] = None,
    global_timeout: Optional[int] = None,
    reasoning_effort: Optional[str] = None,
    global_reasoning_effort: Optional[str] = None,
) -> Optional[StageLLMConfig]:
    """Resolves stage LLM config when a model is configured, returning None if unset."""
    try:
        return SYSTEM_CONFIG.resolve_stage_llm_config(
            stage,
            model=model,
            global_model=global_model,
            max_tokens=max_tokens,
            global_max_tokens=global_max_tokens,
            timeout=timeout,
            global_timeout=global_timeout,
            reasoning_effort=reasoning_effort,
            global_reasoning_effort=global_reasoning_effort,
        )
    except ValueError:
        return None


def _run_roletran_self_healing_loop(
    protocol_ast: CPSAProtocolSpecification,
    scm_path: Path,
    target_output_dir: Path,
    verbatim_slice: str,
    repair_model_override: Optional[str] = None,
    query_model_override: Optional[str] = None,
    global_model: Optional[str] = None,
    repair_max_tokens: Optional[int] = None,
    repair_timeout: Optional[int] = None,
    query_max_tokens: Optional[int] = None,
    query_timeout: Optional[int] = None,
    roletran_timeout: Optional[int] = None,
    global_max_tokens: Optional[int] = None,
    global_timeout: Optional[int] = None,
    repair_reasoning_effort: Optional[str] = None,
    global_reasoning_effort: Optional[str] = None,
) -> Tuple[CPSAProtocolSpecification, Path, RoletranVerificationResult, dict]:
    """Executes Stage 4 Roletran Check and Stage 5 Self-Healing Loop with cycle-aware RAG repair."""
    stage4_5_start = time.monotonic()
    effective_roletran_timeout = (
        int(roletran_timeout)
        if roletran_timeout is not None and roletran_timeout > 0
        else SYSTEM_CONFIG.ROLETRAN_TIMEOUT_SECONDS
    )
    GLOBAL_EVENT_BUS.emit(
        "stage_started",
        stage=4,
        stage_name="Roletran Check",
        model="cpsa4roletran + cpsa4 -l 1",
    )
    roletran_result = verify_role_executability(scm_path, timeout_seconds=effective_roletran_timeout)
    initial_passed = roletran_result.is_executable
    if initial_passed:
        GLOBAL_EVENT_BUS.emit("stage_completed", stage=4, status="passed", model="cpsa4roletran + cpsa4 -l 1")
    else:
        init_repair_cfg = _try_resolve_stage_llm_config(
            "repair",
            model=repair_model_override,
            global_model=global_model,
            max_tokens=repair_max_tokens,
            global_max_tokens=global_max_tokens,
            timeout=repair_timeout,
            global_timeout=global_timeout,
        )
        init_query_cfg = _try_resolve_stage_llm_config(
            "query",
            model=query_model_override,
            global_model=global_model,
            max_tokens=query_max_tokens,
            global_max_tokens=global_max_tokens,
            timeout=query_timeout,
            global_timeout=global_timeout,
        ) or (
            _try_resolve_stage_llm_config(
                "query",
                model=query_model_override,
                global_model=init_repair_cfg.model,
                max_tokens=query_max_tokens,
                global_max_tokens=global_max_tokens,
                timeout=query_timeout,
                global_timeout=global_timeout,
            )
            if init_repair_cfg
            else None
        )
        live_repair = init_repair_cfg.model if init_repair_cfg else ""
        live_query = init_query_cfg.model if init_query_cfg else ""
        GLOBAL_EVENT_BUS.emit(
            "stage_started",
            stage=5,
            stage_name="Self-Healing Loop",
            model=f"{live_repair} (RAG: {live_query})",
        )
    attempt = 0
    seen_roletran_hashes = set()
    prev_roletran_diag: Optional[str] = None
    max_attempts = SYSTEM_CONFIG.MAX_REPAIR_ATTEMPTS
    repair_attempts_log: List[dict] = []
    stable_stem = scm_path.stem
    baseline_ast = protocol_ast.model_copy(deep=True)
    pending_regression_feedback: Optional[str] = None
    crypto_regression_rejections = 0

    while not roletran_result.is_executable and attempt < max_attempts:
        attempt += 1
        ast_hash = _compute_ast_hash(protocol_ast)
        cycle_detected = (ast_hash in seen_roletran_hashes) and not pending_regression_feedback
        seen_roletran_hashes.add(ast_hash)

        rejected_ast_snapshot = protocol_ast.model_dump()
        rejected_scm_snapshot = _read_scm_safe(scm_path)
        failed_stderr = roletran_result.raw_stderr
        failed_diag = roletran_result.error_diagnostic
        effective_diag = failed_diag or "Executability verification failure"
        if pending_regression_feedback:
            effective_diag = f"{effective_diag}\n\n{pending_regression_feedback}"
        use_searcher = bool(
            attempt >= 3
            or cycle_detected
            or (attempt == 2 and failed_diag and failed_diag == prev_roletran_diag)
        )
        prev_roletran_diag = failed_diag

        live_repair_cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
            "repair",
            model=repair_model_override,
            global_model=global_model,
            max_tokens=repair_max_tokens,
            global_max_tokens=global_max_tokens,
            timeout=repair_timeout,
            global_timeout=global_timeout,
            reasoning_effort=repair_reasoning_effort,
            global_reasoning_effort=global_reasoning_effort,
        )
        try:
            live_query_cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
                "query",
                model=query_model_override,
                global_model=global_model,
                max_tokens=query_max_tokens,
                global_max_tokens=global_max_tokens,
                timeout=query_timeout,
                global_timeout=global_timeout,
            )
        except ValueError:
            live_query_cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
                "query",
                model=query_model_override,
                global_model=live_repair_cfg.model,
                max_tokens=query_max_tokens,
                global_max_tokens=global_max_tokens,
                timeout=query_timeout,
                global_timeout=global_timeout,
            )
        GLOBAL_EVENT_BUS.emit(
            "repair_attempt",
            stage=5,
            attempt=attempt,
            max_attempts=max_attempts,
            diagnostic=effective_diag,
            cycle_detected=cycle_detected,
            model=live_repair_cfg.model,
            query_model=live_query_cfg.model if use_searcher else "Pinned CPSA Header (Direct)",
        )

        logger.warning(
            "Roletran check failed on attempt %d/%d (cycle=%s, searcher=%s): %s. Initiating self-healing repair...",
            attempt,
            max_attempts,
            cycle_detected,
            use_searcher,
            roletran_result.error_diagnostic,
        )
        try:
            prior_summaries = [
                f"Attempt #{entry.get('attempt_number')}: {entry.get('parsed_diagnostic') or entry.get('repair_exception')}"
                for entry in repair_attempts_log[-4:]
            ]
            candidate_ast = repair_protocol_specification(
                failing_spec=protocol_ast,
                error_diagnostic=effective_diag,
                verbatim_slice=verbatim_slice,
                failure_stage="roletran",
                model=live_repair_cfg.model,
                query_model=live_query_cfg.model,
                cycle_detected=cycle_detected,
                use_agentic_searcher=use_searcher,
                prior_attempts=prior_summaries,
                max_tokens=live_repair_cfg.max_tokens,
                timeout=live_repair_cfg.timeout,
                query_max_tokens=live_query_cfg.max_tokens,
                query_timeout=live_query_cfg.timeout,
                reasoning_effort=live_repair_cfg.reasoning_effort,
            )
            repair_meta = compiler_diagnostic_repair.LAST_REPAIR_METADATA
            reg_report = audit_repair_crypto_regression(
                baseline_ast,
                candidate_ast,
                compiler_diagnostic=failed_diag or "",
            )
            if not reg_report.passed:
                crypto_regression_rejections += 1
                pending_regression_feedback = reg_report.format_diagnostic()
                logger.warning(
                    "Stage 5 anti-weakening guardrail REJECTED repair attempt %d/%d: %s",
                    attempt,
                    max_attempts,
                    "; ".join(reg_report.violations),
                )
                repair_attempts_log.append({
                    "attempt_number": attempt,
                    "cycle_detected": cycle_detected,
                    "rejected_ast": rejected_ast_snapshot,
                    "rejected_scm": rejected_scm_snapshot,
                    "raw_stderr": failed_stderr,
                    "parsed_diagnostic": effective_diag,
                    "rag_query": repair_meta.get("rag_query"),
                    "retrieved_chunk_ids": list(repair_meta.get("retrieved_chunk_ids", [])),
                    "searcher_diagnosis": repair_meta.get("searcher_diagnosis"),
                    "searcher_turns": list(repair_meta.get("searcher_turns", [])),
                    "repaired_ast": candidate_ast.model_dump(),
                    "repaired_scm": None,
                    "crypto_regression_rejected": True,
                    "crypto_regression_violations": list(reg_report.violations),
                    "passed_after_repair": False,
                })
                continue

            pending_regression_feedback = None
            protocol_ast = candidate_ast
            scm_path = emit_cpsa_scheme(protocol_ast, target_output_dir, filename_prefix=stable_stem)
            repaired_scm_snapshot = _read_scm_safe(scm_path)
            diff_telemetry = _log_repair_semantic_diff(
                "stage5",
                attempt,
                max_attempts,
                rejected_scm_snapshot,
                repaired_scm_snapshot,
            )
            GLOBAL_EVENT_BUS.emit(
                "stage_completed",
                stage=3,
                scm_path=str(scm_path),
                ast=protocol_ast.model_dump(),
            )
            GLOBAL_EVENT_BUS.emit(
                "compiler_check_started",
                stage=4,
                attempt=attempt,
                binary="cpsa4roletran + cpsa4 -l 1",
                timeout_seconds=effective_roletran_timeout,
                model="cpsa4roletran + cpsa4 -l 1",
            )
            roletran_result = verify_role_executability(scm_path, timeout_seconds=effective_roletran_timeout)
            attempt_entry = {
                "attempt_number": attempt,
                "cycle_detected": cycle_detected,
                "rejected_ast": rejected_ast_snapshot,
                "rejected_scm": rejected_scm_snapshot,
                "raw_stderr": failed_stderr,
                "parsed_diagnostic": effective_diag,
                "rag_query": repair_meta.get("rag_query"),
                "retrieved_chunk_ids": list(repair_meta.get("retrieved_chunk_ids", [])),
                "searcher_diagnosis": repair_meta.get("searcher_diagnosis"),
                "searcher_turns": list(repair_meta.get("searcher_turns", [])),
                "repaired_ast": protocol_ast.model_dump(),
                "repaired_scm": repaired_scm_snapshot,
                "crypto_regression_rejected": False,
                "crypto_regression_violations": [],
                "passed_after_repair": roletran_result.is_executable,
            }
            if diff_telemetry is not None:
                attempt_entry["semantic_diff"] = diff_telemetry
            repair_attempts_log.append(attempt_entry)
        except Exception as repair_error:
            from rfc_llm.cost_tracker import CostBudgetExceededError
            logger.error("Self-healing repair exception on attempt %d: %s", attempt, repair_error)
            repair_attempts_log.append({
                "attempt_number": attempt,
                "cycle_detected": cycle_detected,
                "rejected_ast": rejected_ast_snapshot,
                "rejected_scm": rejected_scm_snapshot,
                "raw_stderr": failed_stderr,
                "parsed_diagnostic": failed_diag,
                "rag_query": compiler_diagnostic_repair.LAST_REPAIR_METADATA.get("rag_query"),
                "retrieved_chunk_ids": list(compiler_diagnostic_repair.LAST_REPAIR_METADATA.get("retrieved_chunk_ids", [])),
                "repaired_ast": None,
                "repaired_scm": None,
                "repair_exception": str(repair_error),
                "passed_after_repair": False,
            })
            if isinstance(repair_error, CostBudgetExceededError):
                logger.warning("Cost budget circuit breaker tripped during Stage 5 repair; halting repair loop.")
                break
            time.sleep(2)
            continue

    stage4_5_duration = round(time.monotonic() - stage4_5_start, 3)
    if roletran_result.is_executable:
        log_structured_event(
            logger,
            logging.INFO,
            "stage4_5_completed",
            status="passed",
            validator=roletran_result.validator_binary,
            initial_passed=initial_passed,
            attempts=attempt,
            crypto_regression_rejections=crypto_regression_rejections,
            duration_s=stage4_5_duration,
        )
        GLOBAL_EVENT_BUS.emit("stage_completed", stage=5, status="passed", attempts=attempt)
    else:
        log_structured_event(
            logger,
            logging.WARNING,
            "stage4_5_completed",
            status="unfulfilled",
            validator=roletran_result.validator_binary,
            attempts=attempt,
            crypto_regression_rejections=crypto_regression_rejections,
            duration_s=stage4_5_duration,
            diagnostic=roletran_result.error_diagnostic,
        )
        GLOBAL_EVENT_BUS.emit(
            "stage_completed",
            stage=5,
            status="unfulfilled",
            diagnostic=roletran_result.error_diagnostic,
            attempts=attempt,
        )

    stage5_record = {
        "validator_binary": roletran_result.validator_binary,
        "roletran_algebra_supported": roletran_result.roletran_algebra_supported,
        "initial_passed": initial_passed,
        "final_passed": roletran_result.is_executable,
        "total_attempts": attempt,
        "crypto_regression_rejections_count": crypto_regression_rejections,
        "compiled_defproc_output": roletran_result.procedural_defproc_code,
        "repair_attempts": repair_attempts_log,
    }
    return protocol_ast, scm_path, roletran_result, stage5_record


def _run_mitre_solver_self_healing_loop(
    protocol_ast: CPSAProtocolSpecification,
    scm_path: Path,
    target_output_dir: Path,
    verbatim_slice: str,
    roletran_result: RoletranVerificationResult,
    repair_model_override: Optional[str] = None,
    query_model_override: Optional[str] = None,
    global_model: Optional[str] = None,
    repair_max_tokens: Optional[int] = None,
    repair_timeout: Optional[int] = None,
    query_max_tokens: Optional[int] = None,
    query_timeout: Optional[int] = None,
    cpsa_timeout: Optional[int] = None,
    roletran_timeout: Optional[int] = None,
    global_max_tokens: Optional[int] = None,
    global_timeout: Optional[int] = None,
    repair_reasoning_effort: Optional[str] = None,
    global_reasoning_effort: Optional[str] = None,
    baseline_ast: Optional[CPSAProtocolSpecification] = None,
    security_goals_dir: Optional[Path] = None,
) -> Tuple[CPSAProtocolSpecification, Path, Optional[CPSABuildArtifacts], int, Optional[str], dict]:
    """Executes Stage 6 CPSA Compilation and shape realization with cycle-aware RAG self-healing."""
    stage6_start = time.monotonic()
    effective_cpsa_timeout = (
        int(cpsa_timeout)
        if cpsa_timeout is not None and cpsa_timeout > 0
        else SYSTEM_CONFIG.CPSA_TIMEOUT_SECONDS
    )
    effective_roletran_timeout = (
        int(roletran_timeout)
        if roletran_timeout is not None and roletran_timeout > 0
        else SYSTEM_CONFIG.ROLETRAN_TIMEOUT_SECONDS
    )
    GLOBAL_EVENT_BUS.emit(
        "stage_started",
        stage=6,
        stage_name="CPSA Compilation",
        model="cpsa4 + cpsa4graph",
    )
    artifacts: Optional[CPSABuildArtifacts] = None
    build_attempt = 0
    last_build_error: Optional[str] = None
    prev_solver_diag: Optional[str] = None
    seen_solver_hashes = set()
    # If Stage 5 already exhausted its full repair budget (`not roletran_result.is_executable`),
    # try `execute_mitre_make_build` once on `build_attempt == 0` (since `cpsa4` is more permissive
    # than `cpsa4roletran`), and do not run another 10 redundant LLM repair attempts if `cpsa4` also fails.
    max_attempts = SYSTEM_CONFIG.MAX_REPAIR_ATTEMPTS if roletran_result.is_executable else 0
    solver_attempts_log: List[dict] = []
    stable_stem = scm_path.stem
    effective_baseline_ast = (
        baseline_ast.model_copy(deep=True)
        if baseline_ast is not None
        else protocol_ast.model_copy(deep=True)
    )
    pending_regression_feedback: Optional[str] = None
    skip_build_after_rejection = False
    crypto_regression_rejections = 0

    while build_attempt <= max_attempts:
        try:
            if skip_build_after_rejection:
                skip_build_after_rejection = False
                raise RuntimeError(last_build_error or "Previous repair patch rejected by anti-weakening guardrail")
            if build_attempt > 0 and not roletran_result.is_executable and roletran_result.roletran_algebra_supported:
                raise RuntimeError(
                    f"Pre-flight roletran check rejected repaired model (<15ms syntax/executability gate): "
                    f"{roletran_result.error_diagnostic}"
                )
            GLOBAL_EVENT_BUS.emit(
                "compiler_check_started",
                stage=6,
                attempt=build_attempt,
                binary="cpsa4 + cpsa4graph",
                timeout_seconds=effective_cpsa_timeout,
                model="cpsa4 + cpsa4graph",
            )
            artifacts = execute_mitre_make_build(
                scm_path,
                target_output_dir,
                timeout_seconds=effective_cpsa_timeout,
                spec_security_goals=protocol_ast.spec_security_goals,
                security_goals_dir=security_goals_dir,
            )
            if artifacts.winning_herald_options:
                protocol_ast.herald_options = list(artifacts.winning_herald_options)
            if solver_attempts_log:
                solver_attempts_log[-1]["passed_after_repair"] = True
            break
        except Exception as build_exc:
            last_build_error = str(build_exc)
            if build_attempt < max_attempts:
                build_attempt += 1
                ast_hash = _compute_ast_hash(protocol_ast)
                cycle_detected = (ast_hash in seen_solver_hashes) and not pending_regression_feedback
                seen_solver_hashes.add(ast_hash)

                rejected_ast_snapshot = protocol_ast.model_dump()
                rejected_scm_snapshot = _read_scm_safe(scm_path)
                snowball_detected = is_snowball_state_error(last_build_error)
                use_searcher = bool(
                    snowball_detected
                    or build_attempt >= 3
                    or cycle_detected
                    or (build_attempt == 2 and last_build_error and last_build_error == prev_solver_diag)
                )
                prev_solver_diag = last_build_error

                live_repair_cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
                    "repair",
                    model=repair_model_override,
                    global_model=global_model,
                    max_tokens=repair_max_tokens,
                    global_max_tokens=global_max_tokens,
                    timeout=repair_timeout,
                    global_timeout=global_timeout,
                    reasoning_effort=repair_reasoning_effort,
                    global_reasoning_effort=global_reasoning_effort,
                )
                try:
                    live_query_cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
                        "query",
                        model=query_model_override,
                        global_model=global_model,
                        max_tokens=query_max_tokens,
                        global_max_tokens=global_max_tokens,
                        timeout=query_timeout,
                        global_timeout=global_timeout,
                    )
                except ValueError:
                    live_query_cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
                        "query",
                        model=query_model_override,
                        global_model=live_repair_cfg.model,
                        max_tokens=query_max_tokens,
                        global_max_tokens=global_max_tokens,
                        timeout=query_timeout,
                        global_timeout=global_timeout,
                    )
                GLOBAL_EVENT_BUS.emit(
                    "repair_attempt",
                    stage=6,
                    attempt=build_attempt,
                    max_attempts=max_attempts,
                    diagnostic=last_build_error,
                    cycle_detected=cycle_detected,
                    model=live_repair_cfg.model,
                    query_model=live_query_cfg.model if use_searcher else "Pinned CPSA Header (Direct)",
                )

                logger.warning(
                    "MITRE make build failed (attempt %d/%d, cycle=%s, searcher=%s): %s. Initiating self-healing repair...",
                    build_attempt,
                    max_attempts,
                    cycle_detected,
                    use_searcher,
                    _compact_diagnostic_headline(last_build_error),
                )
                try:
                    combined_diagnostic = last_build_error
                    if not roletran_result.is_executable and roletran_result.error_diagnostic:
                        combined_diagnostic = (
                            f"MITRE CPSA make / solver failure:\n{last_build_error}\n\n"
                            f"Pre-flight Roletran Executability Diagnostic:\n{roletran_result.error_diagnostic}"
                        )
                    if pending_regression_feedback:
                        combined_diagnostic = f"{combined_diagnostic}\n\n{pending_regression_feedback}"

                    prior_solver_summaries = [
                        f"Attempt #{entry.get('attempt_number')}: {_compact_diagnostic_headline(entry.get('parsed_diagnostic') or entry.get('repair_exception') or '')}"
                        for entry in solver_attempts_log[-4:]
                    ]
                    candidate_ast = repair_protocol_specification(
                        failing_spec=protocol_ast,
                        error_diagnostic=combined_diagnostic,
                        verbatim_slice=verbatim_slice,
                        failure_stage="solver",
                        model=live_repair_cfg.model,
                        query_model=live_query_cfg.model,
                        cycle_detected=cycle_detected,
                        use_agentic_searcher=use_searcher,
                        prior_attempts=prior_solver_summaries,
                        max_tokens=live_repair_cfg.max_tokens,
                        timeout=live_repair_cfg.timeout,
                        query_max_tokens=live_query_cfg.max_tokens,
                        query_timeout=live_query_cfg.timeout,
                        reasoning_effort=live_repair_cfg.reasoning_effort,
                    )
                    repair_meta = compiler_diagnostic_repair.LAST_REPAIR_METADATA
                    reg_report = audit_repair_crypto_regression(
                        effective_baseline_ast,
                        candidate_ast,
                        compiler_diagnostic=combined_diagnostic,
                    )
                    if not reg_report.passed:
                        crypto_regression_rejections += 1
                        pending_regression_feedback = reg_report.format_diagnostic()
                        skip_build_after_rejection = True
                        logger.warning(
                            "Stage 6 anti-weakening guardrail REJECTED repair attempt %d/%d: %s",
                            build_attempt,
                            max_attempts,
                            "; ".join(reg_report.violations),
                        )
                        solver_attempts_log.append({
                            "attempt_number": build_attempt,
                            "cycle_detected": cycle_detected,
                            "rejected_ast": rejected_ast_snapshot,
                            "rejected_scm": rejected_scm_snapshot,
                            "raw_stderr": last_build_error,
                            "parsed_diagnostic": combined_diagnostic,
                            "rag_query": repair_meta.get("rag_query"),
                            "retrieved_chunk_ids": list(repair_meta.get("retrieved_chunk_ids", [])),
                            "repaired_ast": candidate_ast.model_dump(),
                            "repaired_scm": None,
                            "crypto_regression_rejected": True,
                            "crypto_regression_violations": list(reg_report.violations),
                            "passed_after_repair": False,
                        })
                        continue

                    pending_regression_feedback = None
                    protocol_ast = candidate_ast
                    scm_path = emit_cpsa_scheme(protocol_ast, target_output_dir, filename_prefix=stable_stem)
                    repaired_scm_snapshot = _read_scm_safe(scm_path)
                    diff_telemetry = _log_repair_semantic_diff(
                        "stage6",
                        build_attempt,
                        max_attempts,
                        rejected_scm_snapshot,
                        repaired_scm_snapshot,
                    )
                    GLOBAL_EVENT_BUS.emit(
                        "stage_completed",
                        stage=3,
                        scm_path=str(scm_path),
                        ast=protocol_ast.model_dump(),
                    )
                    roletran_result = verify_role_executability(
                        scm_path,
                        timeout_seconds=effective_roletran_timeout,
                    )
                    if not roletran_result.is_executable:
                        logger.warning(
                            "Repaired spec failed roletran executability: %s",
                            roletran_result.error_diagnostic,
                        )
                    solver_entry = {
                        "attempt_number": build_attempt,
                        "cycle_detected": cycle_detected,
                        "rejected_ast": rejected_ast_snapshot,
                        "rejected_scm": rejected_scm_snapshot,
                        "raw_stderr": last_build_error,
                        "parsed_diagnostic": combined_diagnostic,
                        "rag_query": repair_meta.get("rag_query"),
                        "retrieved_chunk_ids": list(repair_meta.get("retrieved_chunk_ids", [])),
                        "repaired_ast": protocol_ast.model_dump(),
                        "repaired_scm": repaired_scm_snapshot,
                        "crypto_regression_rejected": False,
                        "crypto_regression_violations": [],
                        "passed_after_repair": False,
                    }
                    if diff_telemetry is not None:
                        solver_entry["semantic_diff"] = diff_telemetry
                    solver_attempts_log.append(solver_entry)
                except Exception as repair_error:
                    from rfc_llm.cost_tracker import CostBudgetExceededError
                    logger.error("Build self-healing exception on attempt %d: %s", build_attempt, repair_error)
                    solver_attempts_log.append({
                        "attempt_number": build_attempt,
                        "cycle_detected": cycle_detected,
                        "rejected_ast": rejected_ast_snapshot,
                        "rejected_scm": rejected_scm_snapshot,
                        "raw_stderr": last_build_error,
                        "parsed_diagnostic": last_build_error,
                        "rag_query": compiler_diagnostic_repair.LAST_REPAIR_METADATA.get("rag_query"),
                        "retrieved_chunk_ids": list(compiler_diagnostic_repair.LAST_REPAIR_METADATA.get("retrieved_chunk_ids", [])),
                        "repaired_ast": None,
                        "repaired_scm": None,
                        "repair_exception": str(repair_error),
                        "passed_after_repair": False,
                    })
                    if isinstance(repair_error, CostBudgetExceededError):
                        logger.warning("Cost budget circuit breaker tripped during Stage 6 repair; halting repair loop.")
                        last_build_error = str(repair_error)
                        break
                    time.sleep(2)
                    continue
            else:
                break

    stage6_duration = round(time.monotonic() - stage6_start, 3)
    sas_report = (artifacts.sas_report or {}) if artifacts is not None else {}
    goal_ver = (artifacts.goal_verification or {}) if artifacts is not None else {}
    sas_formulas_count = int(sas_report.get("formulas_count", 0)) if artifacts is not None else 0
    defgoal_verdict = str(goal_ver.get("overall_status", "NOT_RUN")) if artifacts is not None else "NOT_RUN"
    defgoal_satisfied_summary = (
        f"{int(goal_ver.get('satisfied_count', 0))}/{int(goal_ver.get('goals_count', 0))}"
        if artifacts is not None and goal_ver.get("goals_count") is not None
        else None
    )
    log_structured_event(
        logger,
        logging.INFO if artifacts is not None else logging.WARNING,
        "stage6_completed",
        status="passed" if artifacts is not None else "failed",
        attempts=build_attempt,
        shapes_count=artifacts.shapes_count if artifacts is not None else 0,
        sas_formulas_count=sas_formulas_count,
        defgoal_verdict=defgoal_verdict,
        defgoal_satisfied=defgoal_satisfied_summary,
        crypto_regression_rejections=crypto_regression_rejections,
        duration_s=stage6_duration,
    )

    stage6_record = {
        "validator_binary": "cpsa4",
        "initial_passed": build_attempt == 0 and artifacts is not None,
        "final_passed": artifacts is not None,
        "total_attempts": build_attempt,
        "crypto_regression_rejections_count": crypto_regression_rejections,
        "repair_attempts": solver_attempts_log,
    }
    return protocol_ast, scm_path, artifacts, build_attempt, last_build_error, stage6_record


def run_rfc_translation_pipeline(
    rfc_file_path: Path,
    output_dir: Optional[Path] = None,
    router_model: Optional[str] = None,
    extraction_model: Optional[str] = None,
    repair_model: Optional[str] = None,
    query_model: Optional[str] = None,
    run_root_dir: Optional[Path] = None,
    csv_path: Optional[Path] = None,
    resume_checkpoint: bool = False,
    rfc_style: bool = False,
    refresh_rfc_style: bool = False,
    distill_model: Optional[str] = None,
    global_model: Optional[str] = None,
    global_max_tokens: Optional[int] = None,
    global_timeout: Optional[int] = None,
    router_max_tokens: Optional[int] = None,
    router_timeout: Optional[int] = None,
    distill_max_tokens: Optional[int] = None,
    distill_timeout: Optional[int] = None,
    extraction_max_tokens: Optional[int] = None,
    extraction_timeout: Optional[int] = None,
    query_max_tokens: Optional[int] = None,
    query_timeout: Optional[int] = None,
    repair_max_tokens: Optional[int] = None,
    repair_timeout: Optional[int] = None,
    cpsa_timeout: Optional[int] = None,
    roletran_timeout: Optional[int] = None,
    global_reasoning_effort: Optional[str] = None,
    extraction_reasoning_effort: Optional[str] = None,
    repair_reasoning_effort: Optional[str] = None,
    force: bool = False,
) -> PipelineExecutionSummary:
    """Executes the end-to-end RFC to formally verified MITRE CPSA synthesis pipeline."""
    start_time = time.time()
    rfc_id = rfc_file_path.stem.upper()

    if output_dir is not None:
        target_output_dir = output_dir
        effective_run_root = run_root_dir or output_dir.parent
    else:
        run_ts = dt.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        effective_run_root = run_root_dir or (SYSTEM_CONFIG.DEFAULT_OUTPUT_DIR / f"run_{run_ts}")
        target_output_dir = effective_run_root / rfc_file_path.stem.lower()

    cpsa_dir = target_output_dir / "cpsa"
    security_goals_dir = target_output_dir / "security_goals"
    slices_dir = target_output_dir / "slices"
    metadata_dir = target_output_dir / "metadata"

    # Configure console/global logger first; defer creating per-RFC output directory and run.log
    # until the RFC passes Stage 1a/1c eligibility so batch runs don't create 9,400+ empty folders.
    configure_pipeline_logging(run_log_file=None)
    effective_csv_path = csv_path or (effective_run_root / "pipeline_runs.csv")
    csv_recorder = PipelineMetricsCSVLogger(csv_path=effective_csv_path)
    repair_override = repair_model or extraction_model

    router_cfg = _try_resolve_stage_llm_config(
        "router",
        model=router_model,
        global_model=global_model,
        max_tokens=router_max_tokens,
        global_max_tokens=global_max_tokens,
        timeout=router_timeout,
        global_timeout=global_timeout,
    )
    extraction_cfg = _try_resolve_stage_llm_config(
        "extract",
        model=extraction_model,
        global_model=global_model,
        max_tokens=extraction_max_tokens,
        global_max_tokens=global_max_tokens,
        timeout=extraction_timeout,
        global_timeout=global_timeout,
        reasoning_effort=extraction_reasoning_effort,
        global_reasoning_effort=global_reasoning_effort,
    )
    repair_cfg = _try_resolve_stage_llm_config(
        "repair",
        model=repair_override,
        global_model=global_model,
        max_tokens=repair_max_tokens,
        global_max_tokens=global_max_tokens,
        timeout=repair_timeout,
        global_timeout=global_timeout,
        reasoning_effort=repair_reasoning_effort,
        global_reasoning_effort=global_reasoning_effort,
    )
    query_cfg = _try_resolve_stage_llm_config(
        "query",
        model=query_model,
        global_model=global_model,
        max_tokens=query_max_tokens,
        global_max_tokens=global_max_tokens,
        timeout=query_timeout,
        global_timeout=global_timeout,
    ) or (
        _try_resolve_stage_llm_config(
            "query",
            model=query_model,
            global_model=repair_cfg.model,
            max_tokens=query_max_tokens,
            global_max_tokens=global_max_tokens,
            timeout=query_timeout,
            global_timeout=global_timeout,
        )
        if repair_cfg
        else None
    )
    distill_cfg = (
        _try_resolve_stage_llm_config(
            "distill",
            model=distill_model,
            global_model=global_model,
            max_tokens=distill_max_tokens,
            global_max_tokens=global_max_tokens,
            timeout=distill_timeout,
            global_timeout=global_timeout,
        )
        if rfc_style
        else None
    )

    active_router_model = router_cfg.model if router_cfg else ""
    active_extraction_model = extraction_cfg.model if extraction_cfg else ""
    active_repair_model = repair_cfg.model if repair_cfg else ""
    active_query_model = query_cfg.model if query_cfg else ""
    active_distill_model = distill_cfg.model if distill_cfg else ""

    logger.info("================================================================")
    logger.info("Starting RFC-LLM Synthesis Pipeline for: %s", rfc_file_path.name)
    logger.info("================================================================")

    from rfc_llm.cost_tracker import GLOBAL_COST_TRACKER
    GLOBAL_COST_TRACKER.start_rfc(
        rfc_id=rfc_id,
        router_model=active_router_model,
        extraction_model=active_extraction_model,
        query_model=active_query_model,
        repair_model=active_repair_model,
        distiller_model=active_distill_model,
    )
    GLOBAL_EVENT_BUS.set_run_directory(effective_run_root, is_live=True, csv_path=effective_csv_path)
    GLOBAL_EVENT_BUS.start_rfc(rfc_id=rfc_id, rfc_file=rfc_file_path.name)
    GLOBAL_EVENT_BUS.emit(
        "pipeline_started",
        rfc_id=rfc_id,
        rfc_file=rfc_file_path.name,
        router_model=active_router_model,
        extraction_model=active_extraction_model,
        repair_model=active_repair_model,
        query_model=active_query_model,
    )

    if not rfc_file_path.exists():
        error_msg = f"RFC source file not found: {rfc_file_path}"
        logger.error(error_msg)
        GLOBAL_EVENT_BUS.emit("pipeline_failed", error_message=error_msg)
        return PipelineExecutionSummary(rfc_id=rfc_id, is_eligible=False, error_message=error_msg)

    with open(rfc_file_path, "r", encoding="utf-8", errors="ignore") as rfc_file:
        raw_rfc_text = rfc_file.read()

    slice_file = slices_dir / "verbatim.txt"
    intake_checkpoint_file = metadata_dir / "intake_checkpoint.json"
    initial_ast_path = metadata_dir / "initial_ast.json"
    legacy_slice_file = target_output_dir / "verbatim_slice.txt"
    legacy_intake_checkpoint_file = target_output_dir / "intake_checkpoint.json"
    legacy_initial_ast_path = target_output_dir / "initial_ast.json"
    resume_slice_file = (
        slice_file
        if (slice_file.exists() and slice_file.stat().st_size > 0)
        else legacy_slice_file
    )
    resume_intake_checkpoint_file = (
        intake_checkpoint_file
        if intake_checkpoint_file.exists()
        else legacy_intake_checkpoint_file
    )
    resume_initial_ast_path = (
        initial_ast_path
        if (initial_ast_path.exists() and initial_ast_path.stat().st_size > 0)
        else legacy_initial_ast_path
    )
    has_completed_trajectory = (
        (metadata_dir.exists() and any(metadata_dir.glob("*_trajectory.json")))
        or (target_output_dir.exists() and any(target_output_dir.glob("*_trajectory.json")))
    )
    stage1_start = time.monotonic()
    can_resume_stage1 = (
        resume_checkpoint
        and not has_completed_trajectory
        and resume_slice_file.exists()
        and resume_slice_file.stat().st_size > 0
        and (resume_intake_checkpoint_file.exists() or resume_initial_ast_path.exists())
    )

    if can_resume_stage1:
        header_filter_result = filter_rfc_header(raw_rfc_text)
        ckpt_data: dict = {}
        if resume_intake_checkpoint_file.exists():
            try:
                ckpt_data = json.loads(resume_intake_checkpoint_file.read_text(encoding="utf-8"))
            except Exception:
                ckpt_data = {}
        elif resume_initial_ast_path.exists():
            try:
                ast_peek = json.loads(resume_initial_ast_path.read_text(encoding="utf-8"))
                ckpt_data = {"final_protocol_name": ast_peek.get("protocol_name")}
            except Exception:
                ckpt_data = {}

        rfc_number_str = ckpt_data.get("rfc_id") or header_filter_result.rfc_id or rfc_id
        protocol_title = ckpt_data.get("protocol_title") or header_filter_result.title or "Unknown Protocol"
        final_protocol_name = ckpt_data.get("final_protocol_name") or protocol_title
        participating_principals = list(ckpt_data.get("participating_principals") or ["Initiator", "Responder"])
        protocol_class = ckpt_data.get("protocol_class") or "interactive_handshake"
        intake_rationale = ckpt_data.get("intake_rationale") or "Resumed from Stage 1/2 on-disk checkpoint."
        eligible_rationale_msg = f"Eligible: {intake_rationale}" if intake_rationale else None
        target_sections = list(ckpt_data.get("target_sections") or [])
        verbatim_slice = resume_slice_file.read_text(encoding="utf-8", errors="ignore")
        slice_lines_count = len(verbatim_slice.splitlines())

        target_output_dir.mkdir(parents=True, exist_ok=True)
        run_log_path = target_output_dir / "run.log"
        configure_pipeline_logging(run_log_file=run_log_path)
        tab_index = GLOBAL_EVENT_BUS.register_accepted_tab(
            rfc_id=rfc_number_str,
            protocol_name=final_protocol_name,
            rfc_dir=target_output_dir,
            rfc_title=protocol_title,
            intake_rationale=intake_rationale,
        )
        logger.info(
            "Resumed Stage 1 checkpoint [Tab #%d]: %s (%s) — %d sliced lines",
            tab_index,
            rfc_number_str,
            final_protocol_name,
            slice_lines_count,
        )
        GLOBAL_EVENT_BUS.emit(
            "stage_completed",
            stage=1,
            protocol_name=final_protocol_name,
            rfc_id=rfc_number_str,
            tab_index=tab_index,
        )
        GLOBAL_EVENT_BUS.update_accepted_tab(tab_index, slice_path=str(resume_slice_file))
        GLOBAL_EVENT_BUS.emit(
            "slice_ready",
            sections=target_sections,
            line_count=slice_lines_count,
            slice_path=str(resume_slice_file),
        )
    else:
        # -------------------------------------------------------------------------
        # STAGE 1a: Tier 0 Header Filter (Document Intake)
        # -------------------------------------------------------------------------
        GLOBAL_EVENT_BUS.emit(
            "stage_started",
            stage=1,
            stage_name="Document Intake",
            model=active_router_model,
        )
        header_filter_result = filter_rfc_header(raw_rfc_text)
        if not header_filter_result.is_eligible and not force:
            elapsed = time.time() - start_time
            rfc_cost_summary = GLOBAL_COST_TRACKER.get_current_rfc_summary()
            csv_recorder.log_run(
                rfc_id=rfc_id,
                is_eligible=False,
                status="INELIGIBLE",
                quality_tier="INELIGIBLE",
                rejection_gate="Tier 0 Header Filter",
                protocol_name=header_filter_result.title,
                duration_seconds=elapsed,
                cost_telemetry=rfc_cost_summary,
                router_model=active_router_model,
                extraction_model=active_extraction_model,
                query_model=active_query_model,
                repair_model=active_repair_model,
                error_message=header_filter_result.disqualification_reason,
            )
            update_run_metadata_index(
                run_root_dir=effective_run_root,
                rfc_id=header_filter_result.rfc_id or rfc_id,
                protocol_name=header_filter_result.title,
                rfc_dir=target_output_dir,
                scm_path=None,
                trajectory_json_path=None,
                quality_tier="INELIGIBLE",
                is_eligible=False,
                build_successful=False,
                error_message=header_filter_result.disqualification_reason,
                rejection_gate="Tier 0 Header Filter",
                duration_seconds=elapsed,
            )
            GLOBAL_EVENT_BUS.register_filtered_rfc(
                rfc_id=header_filter_result.rfc_id or rfc_id,
                title=header_filter_result.title or rfc_file_path.name,
                gate="Tier 0 Header Filter",
                reason=header_filter_result.disqualification_reason or "Disqualified by Tier 0 header filter",
                duration_seconds=elapsed,
            )
            GLOBAL_EVENT_BUS.emit("stage_failed", stage=1, reason=header_filter_result.disqualification_reason)
            return PipelineExecutionSummary(
                rfc_id=rfc_id,
                is_eligible=False,
                duration_seconds=elapsed,
                error_message=header_filter_result.disqualification_reason,
            )
        if not header_filter_result.is_eligible and force:
            logger.warning(
                "FORCE MODE: Bypassing Tier 0 rejection for %s (%s)",
                header_filter_result.rfc_id or rfc_id,
                header_filter_result.disqualification_reason,
            )

        rfc_number_str = header_filter_result.rfc_id or rfc_id
        protocol_title = header_filter_result.title or rfc_file_path.stem

        # -------------------------------------------------------------------------
        # STAGE 1b: Full TOC Parsing & Abstract Extraction
        # -------------------------------------------------------------------------
        toc_entries = parse_table_of_contents(raw_rfc_text)
        abstract_text = _extract_rfc_abstract(raw_rfc_text)
        body_preview_text = _extract_body_preview(raw_rfc_text, max_chars=2500)

        # -------------------------------------------------------------------------
        # STAGE 1c: Tier 1 Applicability Gate
        # -------------------------------------------------------------------------
        applicability_report = evaluate_protocol_applicability(
            rfc_id=rfc_number_str,
            title=protocol_title,
            category=header_filter_result.category or "Unknown",
            abstract=abstract_text,
            toc_entries=toc_entries,
            model=router_cfg.model if router_cfg else (router_model or global_model),
            max_tokens=router_cfg.max_tokens if router_cfg else (router_max_tokens if router_max_tokens is not None else global_max_tokens),
            timeout=router_cfg.timeout if router_cfg else (router_timeout if router_timeout is not None else global_timeout),
            body_preview=body_preview_text,
        )

        if not applicability_report.is_cryptographic_protocol and not force:
            elapsed = time.time() - start_time
            rfc_cost_summary = GLOBAL_COST_TRACKER.get_current_rfc_summary()
            csv_recorder.log_run(
                rfc_id=rfc_id,
                is_eligible=False,
                status="INELIGIBLE",
                quality_tier="INELIGIBLE",
                rejection_gate="Stage 1c Applicability Gate",
                protocol_name=applicability_report.protocol_name or protocol_title,
                duration_seconds=elapsed,
                cost_telemetry=rfc_cost_summary,
                router_model=active_router_model,
                extraction_model=active_extraction_model,
                query_model=active_query_model,
                repair_model=active_repair_model,
                error_message=f"Ineligible: {applicability_report.rationale}",
            )
            update_run_metadata_index(
                run_root_dir=effective_run_root,
                rfc_id=rfc_number_str,
                protocol_name=applicability_report.protocol_name or protocol_title,
                rfc_dir=target_output_dir,
                scm_path=None,
                trajectory_json_path=None,
                quality_tier="INELIGIBLE",
                is_eligible=False,
                build_successful=False,
                error_message=applicability_report.rationale,
                rejection_gate="Stage 1c Applicability Gate",
                duration_seconds=elapsed,
            )
            GLOBAL_EVENT_BUS.register_filtered_rfc(
                rfc_id=rfc_number_str,
                title=applicability_report.protocol_name or protocol_title,
                gate="Stage 1c Applicability Gate",
                reason=applicability_report.rationale or "Disqualified by Stage 1c applicability gate",
                duration_seconds=elapsed,
            )
            GLOBAL_EVENT_BUS.emit("stage_failed", stage=1, reason=applicability_report.rationale)
            rfc_cost_summary = GLOBAL_COST_TRACKER.get_current_rfc_summary()
            logger.info(GLOBAL_COST_TRACKER.format_cli_summary(rfc_cost_summary, prefix="Ineligible RFC Cost"))
            return PipelineExecutionSummary(
                rfc_id=rfc_id,
                protocol_name=applicability_report.protocol_name or protocol_title,
                is_eligible=False,
                duration_seconds=elapsed,
                cost_usd=float(rfc_cost_summary.get("total_cost_usd", 0.0)),
                cost_telemetry=rfc_cost_summary,
                error_message=applicability_report.rationale,
            )
        if not applicability_report.is_cryptographic_protocol and force:
            logger.warning(
                "FORCE MODE: Overriding Stage 1c rejection for %s [class=%s]: %s",
                rfc_number_str,
                applicability_report.protocol_class,
                applicability_report.rationale,
            )

        # Eligible cryptographic protocol confirmed: create per-RFC output directory, run.log, and numbered tab
        target_output_dir.mkdir(parents=True, exist_ok=True)
        run_log_path = target_output_dir / "run.log"
        configure_pipeline_logging(run_log_file=run_log_path)
        final_protocol_name = applicability_report.protocol_name or protocol_title
        participating_principals = applicability_report.participating_principals
        protocol_class = applicability_report.protocol_class
        intake_rationale = applicability_report.rationale
        eligible_rationale_msg = f"Eligible: {intake_rationale}" if intake_rationale else None
        tab_index = GLOBAL_EVENT_BUS.register_accepted_tab(
            rfc_id=rfc_number_str,
            protocol_name=final_protocol_name,
            rfc_dir=target_output_dir,
            rfc_title=protocol_title,
            intake_rationale=intake_rationale,
        )
        logger.info(
            "Eligible Cryptographic Protocol Confirmed [Tab #%d, class=%s]: %s (%s)",
            tab_index,
            protocol_class,
            rfc_number_str,
            final_protocol_name,
        )
        logger.info("Output Directory: %s", target_output_dir)

        GLOBAL_EVENT_BUS.emit("stage_completed", stage=1, protocol_name=final_protocol_name, rfc_id=rfc_number_str, tab_index=tab_index)

        # -------------------------------------------------------------------------
        # STAGE 1d & 1e: Exchange Section Routing & Verbatim Slicing
        # -------------------------------------------------------------------------
        target_sections = route_handshake_sections(
            rfc_id=rfc_number_str,
            protocol_name=final_protocol_name,
            toc_entries=toc_entries,
            model=router_cfg.model if router_cfg else (router_model or global_model),
            max_tokens=router_cfg.max_tokens if router_cfg else (router_max_tokens if router_max_tokens is not None else global_max_tokens),
            timeout=router_cfg.timeout if router_cfg else (router_timeout if router_timeout is not None else global_timeout),
            protocol_class=protocol_class,
        )

        try:
            verbatim_slice = slice_verbatim_sections(raw_rfc_text, target_sections)
            if not verbatim_slice.strip():
                raise ValueError(f"Verbatim section slice for {target_sections} produced 0 non-empty lines")
        except Exception as slice_exc:
            elapsed = time.time() - start_time
            error_msg = f"Section slicing failed: {slice_exc}"
            csv_error_msg = f"{error_msg} | {eligible_rationale_msg}" if eligible_rationale_msg else error_msg
            logger.error(error_msg)
            empty_stage2 = {
                "schema_self_correction_triggered": False,
                "schema_validation_error": error_msg,
                "initial_ast": None,
                "initial_scm": None,
            }
            empty_stage5 = {
                "validator_binary": "cpsa4roletran",
                "roletran_algebra_supported": True,
                "initial_passed": False,
                "final_passed": False,
                "total_attempts": 0,
                "compiled_defproc_output": None,
                "repair_attempts": [],
            }
            empty_stage6 = {
                "validator_binary": "cpsa4",
                "initial_passed": False,
                "final_passed": False,
                "total_attempts": 0,
                "repair_attempts": [],
            }
            trajectory_path = write_trajectory_metadata_bundle(
                output_dir=target_output_dir,
                rfc_id=rfc_number_str,
                rfc_title=protocol_title,
                protocol_name=final_protocol_name,
                participating_principals=participating_principals,
                selected_sections=target_sections,
                verbatim_slice="",
                duration_seconds=elapsed,
                stage2_record=empty_stage2,
                stage5_record=empty_stage5,
                stage6_record=empty_stage6,
                final_spec=None,
                final_scm_path=None,
                trace_txt_path=None,
                shapes_txt_path=None,
                solver_passed=False,
                intake_rationale=intake_rationale,
                metadata_dir=metadata_dir,
                security_goals_dir=security_goals_dir,
            )
            update_run_metadata_index(
                run_root_dir=effective_run_root,
                rfc_id=rfc_number_str,
                protocol_name=final_protocol_name,
                rfc_dir=target_output_dir,
                scm_path=None,
                trajectory_json_path=trajectory_path,
                quality_tier="REJECTED",
                is_eligible=True,
                build_successful=False,
                error_message=csv_error_msg,
                tab_index=tab_index,
                intake_rationale=intake_rationale,
            )
            rfc_cost_summary = GLOBAL_COST_TRACKER.get_current_rfc_summary()
            csv_recorder.log_run(
                rfc_id=rfc_id,
                is_eligible=True,
                status="FAILED",
                quality_tier="REJECTED",
                protocol_name=final_protocol_name,
                selected_sections=target_sections,
                sliced_lines_count=0,
                duration_seconds=elapsed,
                cost_telemetry=rfc_cost_summary,
                router_model=active_router_model,
                extraction_model=active_extraction_model,
                query_model=active_query_model,
                repair_model=active_repair_model,
                trajectory_json_path=trajectory_path,
                error_message=csv_error_msg,
            )
            GLOBAL_EVENT_BUS.update_accepted_tab(
                tab_index,
                status="FAILED",
                quality_tier="REJECTED",
                duration_seconds=round(elapsed, 2),
                cost_usd=round(float(rfc_cost_summary.get("total_cost_usd", 0.0)), 6),
                cost_telemetry=rfc_cost_summary,
                trajectory_path=str(trajectory_path),
                error_message=error_msg,
                intake_rationale=intake_rationale,
            )
            GLOBAL_EVENT_BUS.emit("stage_failed", stage=1, error_message=error_msg)
            GLOBAL_EVENT_BUS.emit("pipeline_failed", error_message=error_msg)
            return PipelineExecutionSummary(
                rfc_id=rfc_id,
                protocol_name=final_protocol_name,
                is_eligible=True,
                selected_sections=target_sections,
                sliced_lines_count=0,
                trajectory_json_path=trajectory_path,
                quality_tier="REJECTED",
                intake_rationale=intake_rationale,
                duration_seconds=elapsed,
                cost_usd=float(rfc_cost_summary.get("total_cost_usd", 0.0)),
                cost_telemetry=rfc_cost_summary,
                error_message=error_msg,
            )

        slice_lines_count = len(verbatim_slice.splitlines())

        slices_dir.mkdir(parents=True, exist_ok=True)
        with open(slice_file, "w", encoding="utf-8") as slice_handle:
            slice_handle.write(verbatim_slice)

        try:
            metadata_dir.mkdir(parents=True, exist_ok=True)
            intake_checkpoint_file.write_text(
                json.dumps(
                    {
                        "rfc_id": rfc_number_str,
                        "protocol_title": protocol_title,
                        "final_protocol_name": final_protocol_name,
                        "participating_principals": participating_principals,
                        "protocol_class": protocol_class,
                        "intake_rationale": intake_rationale,
                        "target_sections": target_sections,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass

        GLOBAL_EVENT_BUS.update_accepted_tab(tab_index, slice_path=str(slice_file))
        GLOBAL_EVENT_BUS.emit(
            "slice_ready",
            sections=target_sections,
            line_count=slice_lines_count,
            slice_path=str(slice_file),
        )

    # -------------------------------------------------------------------------
    # STAGE 1f: Paired Slice Companions ($0.00 Debloat + Optional --rfc-style)
    # -------------------------------------------------------------------------
    paired_stem = sanitize_paired_stem(rfc_file_path.stem)
    is_non_rfc_doc = not bool(re.search(r"Request for Comments:\s*#?\d+", raw_rfc_text[:3000], re.IGNORECASE))
    slices_dir.mkdir(parents=True, exist_ok=True)
    if not slice_file.exists() or slice_file.stat().st_size == 0:
        slice_file.write_text(verbatim_slice, encoding="utf-8")

    debloated_slice, debloat_stats = debloat_protocol_slice(verbatim_slice, is_non_rfc=is_non_rfc_doc)
    if not debloated_slice.strip():
        debloated_slice = verbatim_slice
    (slices_dir / "debloated.txt").write_text(debloated_slice, encoding="utf-8")
    logger.info(
        "Zero-cost programmatic de-bloating (%s): %d -> %d chars (saved %.1f%%)",
        paired_stem,
        debloat_stats.get("raw_chars", len(verbatim_slice)),
        debloat_stats.get("debloated_chars", len(debloated_slice)),
        debloat_stats.get("saved_pct", 0.0),
    )

    rfc_style_slice: Optional[str] = None
    rfc_style_fidelity_audit: Optional[dict] = None
    if rfc_style:
        try:
            candidate_rfc_style, distill_meta = synthesize_or_load_rfc_style_slice(
                stem=paired_stem,
                doc_id=rfc_number_str,
                protocol_name=final_protocol_name,
                verbatim_slice=verbatim_slice,
                debloated_slice=debloated_slice,
                source_file=rfc_file_path,
                selected_sections=target_sections,
                run_output_dir=target_output_dir,
                model=distill_cfg.model if distill_cfg else (distill_model or global_model),
                refresh=refresh_rfc_style,
                max_tokens=distill_cfg.max_tokens if distill_cfg else (distill_max_tokens if distill_max_tokens is not None else global_max_tokens),
                timeout=distill_cfg.timeout if distill_cfg else (distill_timeout if distill_timeout is not None else global_timeout),
            )
            rfc_style_fidelity_audit = distill_meta.get("fidelity_audit")
            if distill_meta.get("fidelity_passed", True):
                rfc_style_slice = candidate_rfc_style
                modeling_slice = build_paired_modeling_context(rfc_style_slice, debloated_slice)
                logger.info(
                    "Using fidelity-verified --rfc-style + verbatim paired context (%s, %d + %d chars, recall=%.0f%%, cache_hit=%s)",
                    distill_meta.get("run_rfc_style_path") or "slices/rfc_style.txt",
                    len(rfc_style_slice),
                    len(debloated_slice),
                    float((rfc_style_fidelity_audit or {}).get("crypto_token_recall", 1.0)) * 100.0,
                    distill_meta.get("cache_hit", False),
                )
            else:
                logger.warning(
                    "RFC-style distillation failed fidelity audit (%s); auto-falling back to $0 de-bloated verbatim slice.",
                    "; ".join((rfc_style_fidelity_audit or {}).get("violations", [])),
                )
                rfc_style_slice = None
                modeling_slice = debloated_slice
        except Exception as distill_exc:
            from rfc_llm.cost_tracker import CostBudgetExceededError
            if isinstance(distill_exc, CostBudgetExceededError):
                raise
            logger.warning(
                "RFC-style distillation failed (%s); falling back to $0 de-bloated slice.",
                distill_exc,
            )
            rfc_style_slice = None
            modeling_slice = debloated_slice
    else:
        modeling_slice = debloated_slice

    log_structured_event(
        logger,
        logging.INFO,
        "stage1_completed",
        rfc_id=rfc_number_str,
        protocol=final_protocol_name,
        protocol_class=protocol_class,
        force=force,
        sections=len(target_sections),
        sliced_lines=slice_lines_count,
        debloated_chars=len(debloated_slice),
        rfc_style_active=bool(rfc_style_slice),
        resumed=can_resume_stage1,
        duration_s=round(time.monotonic() - stage1_start, 3),
    )

    # -------------------------------------------------------------------------
    # STAGE 2: JSON CPSA Generation
    # -------------------------------------------------------------------------
    stage2_start = time.monotonic()
    stage2_resumed = False
    GLOBAL_EVENT_BUS.emit(
        "stage_started",
        stage=2,
        stage_name="JSON CPSA Generation",
        model=active_extraction_model,
    )
    try:
        if resume_checkpoint and not has_completed_trajectory and resume_initial_ast_path.exists() and resume_initial_ast_path.stat().st_size > 0:
            stage2_resumed = True
            protocol_ast = CPSAProtocolSpecification.model_validate_json(
                resume_initial_ast_path.read_text(encoding="utf-8")
            )
            constrained_protocol_extractor.LAST_EXTRACTION_METADATA = {
                "schema_self_correction_triggered": False,
                "schema_validation_error": None,
            }
            logger.info(
                "Resumed Stage 2 AST from checkpoint (%s): %d roles, %d skeletons",
                resume_initial_ast_path,
                len(protocol_ast.roles),
                len(protocol_ast.skeletons),
            )
        else:
            protocol_ast = extract_protocol_specification(
                verbatim_slice=modeling_slice,
                protocol_name=final_protocol_name,
                principals=participating_principals,
                model=extraction_cfg.model if extraction_cfg else (extraction_model or global_model),
                max_tokens=extraction_cfg.max_tokens if extraction_cfg else (extraction_max_tokens if extraction_max_tokens is not None else global_max_tokens),
                timeout=extraction_cfg.timeout if extraction_cfg else (extraction_timeout if extraction_timeout is not None else global_timeout),
                reasoning_effort=extraction_cfg.reasoning_effort if extraction_cfg else (extraction_reasoning_effort or global_reasoning_effort),
                protocol_class=protocol_class,
                force=force,
            )
            # Immediately persist Stage 2 AST checkpoint to disk before Stage 3 (cpsa4json) runs
            metadata_dir.mkdir(parents=True, exist_ok=True)
            initial_ast_path.write_text(protocol_ast.model_dump_json(indent=2), encoding="utf-8")
        conf_channels_count = sum(len(r.confidential_channels) for r in protocol_ast.roles) + sum(
            len(s.confidential_channels) for s in protocol_ast.skeletons
        )
        auth_channels_count = sum(len(r.authenticated_channels) for r in protocol_ast.roles) + sum(
            len(s.authenticated_channels) for s in protocol_ast.skeletons
        )
        log_structured_event(
            logger,
            logging.INFO,
            "stage2_completed",
            rfc_id=rfc_number_str,
            protocol=protocol_ast.protocol_name,
            algebra=protocol_ast.message_algebra,
            roles=len(protocol_ast.roles),
            skeletons=len(protocol_ast.skeletons),
            macros=len(protocol_ast.macros),
            conf_channels=conf_channels_count,
            auth_channels=auth_channels_count,
            spec_security_goals=len(protocol_ast.spec_security_goals),
            resumed=stage2_resumed,
            duration_s=round(time.monotonic() - stage2_start, 3),
        )
        GLOBAL_EVENT_BUS.emit(
            "stage_completed",
            stage=2,
            roles_count=len(protocol_ast.roles),
            skeletons_count=len(protocol_ast.skeletons),
            ast=protocol_ast.model_dump(),
        )
    except Exception as extraction_exc:
        elapsed = time.time() - start_time
        error_msg = f"Extraction failed: {extraction_exc}"
        csv_error_msg = f"{error_msg} | {eligible_rationale_msg}" if eligible_rationale_msg else error_msg
        logger.error(error_msg)
        extraction_meta = constrained_protocol_extractor.LAST_EXTRACTION_METADATA
        failed_stage2_record = {
            "schema_self_correction_triggered": bool(extraction_meta.get("schema_self_correction_triggered", False)),
            "schema_validation_error": extraction_meta.get("schema_validation_error") or str(extraction_exc),
            "initial_ast": None,
            "initial_scm": None,
        }
        empty_stage5 = {
            "validator_binary": "cpsa4roletran",
            "roletran_algebra_supported": True,
            "initial_passed": False,
            "final_passed": False,
            "total_attempts": 0,
            "compiled_defproc_output": None,
            "repair_attempts": [],
        }
        empty_stage6 = {
            "validator_binary": "cpsa4",
            "initial_passed": False,
            "final_passed": False,
            "total_attempts": 0,
            "repair_attempts": [],
        }
        trajectory_path = write_trajectory_metadata_bundle(
            output_dir=target_output_dir,
            rfc_id=rfc_number_str,
            rfc_title=protocol_title,
            protocol_name=final_protocol_name,
            participating_principals=participating_principals,
            selected_sections=target_sections,
            verbatim_slice=verbatim_slice,
            duration_seconds=elapsed,
            stage2_record=failed_stage2_record,
            stage5_record=empty_stage5,
            stage6_record=empty_stage6,
            final_spec=None,
            final_scm_path=None,
            trace_txt_path=None,
            shapes_txt_path=None,
            solver_passed=False,
            intake_rationale=intake_rationale,
            debloated_slice=debloated_slice,
            rfc_style_slice=rfc_style_slice,
            paired_stem=paired_stem,
            metadata_dir=metadata_dir,
            security_goals_dir=security_goals_dir,
        )
        update_run_metadata_index(
            run_root_dir=effective_run_root,
            rfc_id=rfc_number_str,
            protocol_name=final_protocol_name,
            rfc_dir=target_output_dir,
            scm_path=None,
            trajectory_json_path=trajectory_path,
            quality_tier="REJECTED",
            is_eligible=True,
            build_successful=False,
            error_message=csv_error_msg,
            tab_index=tab_index,
            intake_rationale=intake_rationale,
        )
        rfc_cost_summary = GLOBAL_COST_TRACKER.get_current_rfc_summary()
        schema_repairs_stage2 = 1 if failed_stage2_record["schema_self_correction_triggered"] else 0
        csv_recorder.log_run(
            rfc_id=rfc_id,
            is_eligible=True,
            status="FAILED",
            quality_tier="REJECTED",
            protocol_name=final_protocol_name,
            selected_sections=target_sections,
            sliced_lines_count=slice_lines_count,
            schema_repairs=schema_repairs_stage2,
            total_repairs=schema_repairs_stage2,
            total_completion_steps=1 + schema_repairs_stage2,
            duration_seconds=elapsed,
            cost_telemetry=rfc_cost_summary,
            router_model=active_router_model,
            extraction_model=active_extraction_model,
            query_model=active_query_model,
            repair_model=active_repair_model,
            trajectory_json_path=trajectory_path,
            error_message=csv_error_msg,
        )
        logger.info(GLOBAL_COST_TRACKER.format_cli_summary(rfc_cost_summary, prefix="RFC Run Cost"))
        GLOBAL_EVENT_BUS.update_accepted_tab(
            tab_index,
            status="FAILED",
            quality_tier="REJECTED",
            duration_seconds=round(elapsed, 2),
            cost_usd=round(float(rfc_cost_summary.get("total_cost_usd", 0.0)), 6),
            cost_telemetry=rfc_cost_summary,
            trajectory_path=str(trajectory_path),
            error_message=error_msg,
            intake_rationale=intake_rationale,
        )
        GLOBAL_EVENT_BUS.emit("stage_failed", stage=2, error_message=error_msg)
        GLOBAL_EVENT_BUS.emit("pipeline_failed", error_message=error_msg)
        return PipelineExecutionSummary(
            rfc_id=rfc_id,
            protocol_name=final_protocol_name,
            is_eligible=True,
            selected_sections=target_sections,
            sliced_lines_count=slice_lines_count,
            trajectory_json_path=trajectory_path,
            quality_tier="REJECTED",
            intake_rationale=intake_rationale,
            duration_seconds=elapsed,
            cost_usd=float(rfc_cost_summary.get("total_cost_usd", 0.0)),
            cost_telemetry=rfc_cost_summary,
            error_message=error_msg,
        )

    # -------------------------------------------------------------------------
    # STAGE 2b: Verbatim Slice Verification Gate (False-Positive Bailout)
    # -------------------------------------------------------------------------
    if (
        not protocol_ast.is_verifiable_protocol
        or not protocol_ast.roles
        or not protocol_ast.has_cryptographic_primitives()
    ):
        elapsed = time.time() - start_time
        raw_ineligible_reason = (
            protocol_ast.ineligibility_reason
            or "Stage 2 Verbatim Slice Gate: RFC slice contains no verifiable cryptographic message exchange."
        )
        ineligible_reason = (
            raw_ineligible_reason
            if raw_ineligible_reason.startswith("Ineligible:")
            else f"Ineligible: {raw_ineligible_reason}"
        )
        logger.warning(
            "Stage 2 Verbatim Slice Gate rejected '%s' (%s) with 0 repair loops: %s",
            rfc_number_str,
            final_protocol_name,
            ineligible_reason,
        )
        rfc_cost_summary = GLOBAL_COST_TRACKER.get_current_rfc_summary()
        extraction_meta = constrained_protocol_extractor.LAST_EXTRACTION_METADATA
        schema_repairs_stage2 = 1 if extraction_meta.get("schema_self_correction_triggered") else 0
        csv_recorder.log_run(
            rfc_id=rfc_id,
            is_eligible=False,
            status="INELIGIBLE",
            quality_tier="INELIGIBLE",
            rejection_gate="Stage 2 Verbatim Slice Gate",
            protocol_name=final_protocol_name,
            selected_sections=target_sections,
            sliced_lines_count=slice_lines_count,
            schema_repairs=schema_repairs_stage2,
            total_repairs=schema_repairs_stage2,
            total_completion_steps=1 + schema_repairs_stage2,
            duration_seconds=elapsed,
            cost_telemetry=rfc_cost_summary,
            router_model=active_router_model,
            extraction_model=active_extraction_model,
            query_model=active_query_model,
            repair_model=active_repair_model,
            error_message=ineligible_reason,
        )
        update_run_metadata_index(
            run_root_dir=effective_run_root,
            rfc_id=rfc_number_str,
            protocol_name=final_protocol_name,
            rfc_dir=target_output_dir,
            scm_path=None,
            trajectory_json_path=None,
            quality_tier="INELIGIBLE",
            is_eligible=False,
            build_successful=False,
            error_message=ineligible_reason,
            tab_index=tab_index,
            rejection_gate="Stage 2 Verbatim Slice Gate",
            duration_seconds=elapsed,
        )
        GLOBAL_EVENT_BUS.register_filtered_rfc(
            rfc_id=rfc_number_str,
            title=final_protocol_name,
            gate="Stage 2 Verbatim Slice Gate",
            reason=ineligible_reason,
            duration_seconds=elapsed,
        )
        GLOBAL_EVENT_BUS.update_accepted_tab(
            tab_index,
            status="INELIGIBLE",
            quality_tier="INELIGIBLE",
            duration_seconds=round(elapsed, 2),
            cost_usd=round(float(rfc_cost_summary.get("total_cost_usd", 0.0)), 6),
            cost_telemetry=rfc_cost_summary,
            error_message=ineligible_reason,
        )
        GLOBAL_EVENT_BUS.emit("stage_failed", stage=2, reason=ineligible_reason)
        logger.info(GLOBAL_COST_TRACKER.format_cli_summary(rfc_cost_summary, prefix="Stage 2 Filtered RFC Cost"))
        return PipelineExecutionSummary(
            rfc_id=rfc_id,
            protocol_name=final_protocol_name,
            is_eligible=False,
            selected_sections=target_sections,
            sliced_lines_count=slice_lines_count,
            quality_tier="INELIGIBLE",
            duration_seconds=elapsed,
            cost_usd=float(rfc_cost_summary.get("total_cost_usd", 0.0)),
            cost_telemetry=rfc_cost_summary,
            error_message=ineligible_reason,
        )

    # -------------------------------------------------------------------------
    # STAGE 3: CPSA4json -> scm
    # -------------------------------------------------------------------------
    extraction_meta = constrained_protocol_extractor.LAST_EXTRACTION_METADATA
    stage2_record = {
        "schema_self_correction_triggered": bool(extraction_meta.get("schema_self_correction_triggered", False)),
        "schema_validation_error": extraction_meta.get("schema_validation_error"),
        "initial_ast": protocol_ast.model_dump(),
        "initial_scm": None,
    }
    stage5_record = {
        "validator_binary": "cpsa4roletran",
        "roletran_algebra_supported": True,
        "initial_passed": False,
        "final_passed": False,
        "total_attempts": 0,
        "compiled_defproc_output": None,
        "repair_attempts": [],
    }
    stage6_record = {
        "validator_binary": "cpsa4",
        "initial_passed": False,
        "final_passed": False,
        "total_attempts": 0,
        "repair_attempts": [],
    }
    scm_path: Optional[Path] = None
    artifacts: Optional[CPSABuildArtifacts] = None
    roletran_result: Optional[RoletranVerificationResult] = None
    build_attempt = 0
    last_build_error = "Unknown compilation failure"

    stage3_start = time.monotonic()
    GLOBAL_EVENT_BUS.emit(
        "stage_started",
        stage=3,
        stage_name="CPSA4json -> scm",
        model="cpsa_scheme_emitter.py",
    )
    try:
        cpsa_dir.mkdir(parents=True, exist_ok=True)
        scm_path = emit_cpsa_scheme(protocol_ast, cpsa_dir)
        stage2_record["initial_scm"] = _read_scm_safe(scm_path)
        log_structured_event(
            logger,
            logging.INFO,
            "stage3_completed",
            rfc_id=rfc_number_str,
            scm_file=scm_path.name,
            duration_s=round(time.monotonic() - stage3_start, 3),
        )
        GLOBAL_EVENT_BUS.update_accepted_tab(
            tab_index,
            protocol_name=protocol_ast.protocol_name or final_protocol_name,
            scm_path=str(scm_path),
        )
        GLOBAL_EVENT_BUS.emit("stage_completed", stage=3, scm_path=str(scm_path))

        initial_stage2_ast_baseline = protocol_ast.model_copy(deep=True)
        # -------------------------------------------------------------------------
        # STAGE 4 & 5: Roletran Check (<15 ms) & Self-Healing Loop
        # -------------------------------------------------------------------------
        protocol_ast, scm_path, roletran_result, stage5_record = _run_roletran_self_healing_loop(
            protocol_ast=protocol_ast,
            scm_path=scm_path,
            target_output_dir=cpsa_dir,
            verbatim_slice=modeling_slice,
            repair_model_override=repair_override,
            query_model_override=query_model,
            global_model=global_model,
            repair_max_tokens=repair_max_tokens,
            repair_timeout=repair_timeout,
            query_max_tokens=query_max_tokens,
            query_timeout=query_timeout,
            roletran_timeout=roletran_timeout,
            global_max_tokens=global_max_tokens,
            global_timeout=global_timeout,
            repair_reasoning_effort=repair_cfg.reasoning_effort if repair_cfg else repair_reasoning_effort,
            global_reasoning_effort=global_reasoning_effort,
        )

        # -------------------------------------------------------------------------
        # STAGE 6: CPSA Compilation (60s cap) with RAG Self-Healing Loop
        # -------------------------------------------------------------------------
        protocol_ast, scm_path, artifacts, build_attempt, last_build_error, stage6_record = _run_mitre_solver_self_healing_loop(
            protocol_ast=protocol_ast,
            scm_path=scm_path,
            target_output_dir=cpsa_dir,
            verbatim_slice=modeling_slice,
            roletran_result=roletran_result,
            repair_model_override=repair_override,
            query_model_override=query_model,
            global_model=global_model,
            repair_max_tokens=repair_max_tokens,
            repair_timeout=repair_timeout,
            query_max_tokens=query_max_tokens,
            query_timeout=query_timeout,
            cpsa_timeout=cpsa_timeout,
            roletran_timeout=roletran_timeout,
            global_max_tokens=global_max_tokens,
            global_timeout=global_timeout,
            repair_reasoning_effort=repair_cfg.reasoning_effort if repair_cfg else repair_reasoning_effort,
            global_reasoning_effort=global_reasoning_effort,
            baseline_ast=initial_stage2_ast_baseline,
            security_goals_dir=security_goals_dir,
        )
    except Exception as downstream_exc:
        last_build_error = f"Stage 3-6 toolchain error: {downstream_exc}"
        logger.error("Unhandled Stage 3-6 error for %s (%s): %s", rfc_number_str, final_protocol_name, downstream_exc)
        GLOBAL_EVENT_BUS.emit("stage_failed", stage=3, error_message=last_build_error)

    elapsed = time.time() - start_time
    stem = scm_path.stem if scm_path is not None else sanitize_protocol_stem(protocol_ast.protocol_name or final_protocol_name)
    trace_txt_candidate = artifacts.trace_txt_path if artifacts else (cpsa_dir / f"{stem}.txt")
    shapes_txt_candidate = artifacts.shapes_txt_path if artifacts else (cpsa_dir / f"{stem}_shapes.txt")

    trajectory_path = write_trajectory_metadata_bundle(
        output_dir=target_output_dir,
        rfc_id=rfc_number_str,
        rfc_title=protocol_title,
        protocol_name=final_protocol_name,
        participating_principals=participating_principals,
        selected_sections=target_sections,
        verbatim_slice=verbatim_slice,
        duration_seconds=elapsed,
        stage2_record=stage2_record,
        stage5_record=stage5_record,
        stage6_record=stage6_record,
        final_spec=protocol_ast,
        final_scm_path=scm_path,
        trace_txt_path=trace_txt_candidate if trace_txt_candidate.exists() else None,
        shapes_txt_path=shapes_txt_candidate if shapes_txt_candidate.exists() else None,
        solver_passed=artifacts is not None,
        intake_rationale=intake_rationale,
        debloated_slice=debloated_slice,
        rfc_style_slice=rfc_style_slice,
        paired_stem=paired_stem,
        goal_verification=artifacts.goal_verification if artifacts else None,
        rfc_style_fidelity_audit=rfc_style_fidelity_audit,
        sas_report=artifacts.sas_report if artifacts else None,
        metadata_dir=metadata_dir,
        security_goals_dir=security_goals_dir,
    )

    quality_tier = "REJECTED"
    all_povs_multi_strand: Optional[bool] = None
    secrecy_proved: Optional[bool] = None
    explored_skeletons_count = 0
    sec_findings: dict = {}
    try:
        traj_data = json.loads(trajectory_path.read_text(encoding="utf-8"))
        qa = traj_data.get("quality_assessment", {})
        quality_tier = qa.get("quality_tier", "REJECTED")
        all_povs_multi_strand = qa.get("all_participant_povs_multi_strand")
        secrecy_proved = qa.get("all_secrecy_listeners_unrealized")
        sec_findings = traj_data.get("security_findings") or qa.get("security_findings") or {}
        explored_skeletons_count = int(
            traj_data.get("stage6_cpsa4_solver", {})
            .get("exploration_telemetry_from_txt", {})
            .get("total_explored_labels", 0)
        )
    except Exception:
        pass

    schema_repairs = 1 if stage2_record.get("schema_self_correction_triggered") else 0
    roletran_repairs = int(stage5_record.get("total_attempts", 0))
    solver_repairs = int(stage6_record.get("total_attempts", 0))
    total_repairs = schema_repairs + roletran_repairs + solver_repairs
    total_completion_steps = 1 + total_repairs
    all_repair_attempts = list(stage5_record.get("repair_attempts", [])) + list(
        stage6_record.get("repair_attempts", [])
    )
    searcher_invocations = sum(
        1
        for att in all_repair_attempts
        if att.get("rag_query") or att.get("retrieved_chunk_ids")
    )

    roletran_is_exec = bool(roletran_result.is_executable) if roletran_result is not None else False
    if artifacts is None:
        compact_err = _compact_diagnostic_headline(last_build_error)
        error_msg = f"MITRE make build failed after {build_attempt} repair attempts: {compact_err}"
        csv_error_msg = f"{error_msg} | {eligible_rationale_msg}" if eligible_rationale_msg else error_msg
        logger.error(error_msg)
        update_run_metadata_index(
            run_root_dir=effective_run_root,
            rfc_id=rfc_number_str,
            protocol_name=final_protocol_name,
            rfc_dir=target_output_dir,
            scm_path=scm_path,
            trajectory_json_path=trajectory_path,
            quality_tier=quality_tier,
            is_eligible=True,
            build_successful=False,
            error_message=csv_error_msg,
            tab_index=tab_index,
            security_findings=sec_findings,
            intake_rationale=intake_rationale,
        )
        rfc_cost_summary = GLOBAL_COST_TRACKER.get_current_rfc_summary()
        csv_recorder.log_run(
            rfc_id=rfc_id,
            is_eligible=True,
            status="PARTIAL" if roletran_is_exec else "FAILED",
            quality_tier=quality_tier,
            protocol_name=final_protocol_name,
            message_algebra=protocol_ast.message_algebra,
            selected_sections=target_sections,
            sliced_lines_count=slice_lines_count,
            role_count=len(protocol_ast.roles),
            preskeleton_count=len(protocol_ast.skeletons),
            roletran_passed=roletran_is_exec,
            solver_passed=False,
            shapes_count=0,
            explored_skeletons_count=explored_skeletons_count,
            all_povs_multi_strand=all_povs_multi_strand,
            secrecy_proved=secrecy_proved,
            zero_shot_passed=False,
            schema_repairs=schema_repairs,
            roletran_repairs=roletran_repairs,
            solver_repairs=solver_repairs,
            total_repairs=total_repairs,
            total_completion_steps=total_completion_steps,
            searcher_invocations=searcher_invocations,
            herald_options=protocol_ast.herald_options,
            duration_seconds=elapsed,
            cost_telemetry=rfc_cost_summary,
            router_model=active_router_model,
            extraction_model=active_extraction_model,
            query_model=active_query_model,
            repair_model=active_repair_model,
            scm_path=scm_path,
            shapes_xhtml_path=None,
            trajectory_json_path=trajectory_path,
            error_message=csv_error_msg,
            security_findings=sec_findings,
        )
        logger.info(GLOBAL_COST_TRACKER.format_cli_summary(rfc_cost_summary, prefix=f"Cost Summary ({rfc_id})"))
        GLOBAL_EVENT_BUS.update_accepted_tab(
            tab_index,
            protocol_name=protocol_ast.protocol_name or final_protocol_name,
            status="PARTIAL" if roletran_is_exec else "FAILED",
            quality_tier=quality_tier,
            total_attempts=total_repairs,
            duration_seconds=round(elapsed, 2),
            cost_usd=round(float(rfc_cost_summary.get("total_cost_usd", 0.0)), 6),
            cost_telemetry=rfc_cost_summary,
            scm_path=str(scm_path),
            trajectory_path=str(trajectory_path),
            error_message=error_msg,
            security_findings=sec_findings,
            intake_rationale=intake_rationale,
        )
        GLOBAL_EVENT_BUS.emit("stage_failed", stage=6, error_message=error_msg)
        GLOBAL_EVENT_BUS.emit("pipeline_failed", error_message=error_msg)
        return PipelineExecutionSummary(
            rfc_id=rfc_id,
            protocol_name=final_protocol_name,
            is_eligible=True,
            selected_sections=target_sections,
            sliced_lines_count=slice_lines_count,
            roletran_passed=roletran_is_exec,
            build_successful=False,
            trajectory_json_path=trajectory_path,
            quality_tier=quality_tier,
            security_findings=sec_findings,
            intake_rationale=intake_rationale,
            duration_seconds=elapsed,
            cost_usd=round(float(rfc_cost_summary.get("total_cost_usd", 0.0)), 6),
            cost_telemetry=rfc_cost_summary,
            error_message=error_msg,
        )

    update_run_metadata_index(
        run_root_dir=effective_run_root,
        rfc_id=rfc_number_str,
        protocol_name=final_protocol_name,
        rfc_dir=target_output_dir,
        scm_path=scm_path,
        trajectory_json_path=trajectory_path,
        quality_tier=quality_tier,
        is_eligible=True,
        build_successful=True,
        error_message=eligible_rationale_msg,
        tab_index=tab_index,
        security_findings=sec_findings,
        intake_rationale=intake_rationale,
    )

    rfc_cost_summary = GLOBAL_COST_TRACKER.get_current_rfc_summary()
    GLOBAL_EVENT_BUS.update_accepted_tab(
        tab_index,
        protocol_name=protocol_ast.protocol_name or final_protocol_name,
        status="VERIFIED",
        quality_tier=quality_tier,
        total_attempts=total_repairs,
        shapes_count=artifacts.shapes_count,
        duration_seconds=round(elapsed, 2),
        cost_usd=round(float(rfc_cost_summary.get("total_cost_usd", 0.0)), 6),
        cost_telemetry=rfc_cost_summary,
        scm_path=str(scm_path),
        trajectory_path=str(trajectory_path),
        shapes_xhtml=str(artifacts.shapes_graph_xhtml_path),
        error_message=eligible_rationale_msg,
        security_findings=sec_findings,
        intake_rationale=intake_rationale,
    )

    csv_recorder.log_run(
        rfc_id=rfc_id,
        is_eligible=True,
        status="VERIFIED",
        quality_tier=quality_tier,
        protocol_name=final_protocol_name,
        message_algebra=protocol_ast.message_algebra,
        selected_sections=target_sections,
        sliced_lines_count=slice_lines_count,
        role_count=len(protocol_ast.roles),
        preskeleton_count=len(protocol_ast.skeletons),
        roletran_passed=roletran_result.is_executable,
        solver_passed=True,
        shapes_count=artifacts.shapes_count,
        explored_skeletons_count=explored_skeletons_count,
        all_povs_multi_strand=all_povs_multi_strand,
        secrecy_proved=secrecy_proved,
        zero_shot_passed=(total_repairs == 0),
        schema_repairs=schema_repairs,
        roletran_repairs=roletran_repairs,
        solver_repairs=solver_repairs,
        total_repairs=total_repairs,
        total_completion_steps=total_completion_steps,
        searcher_invocations=searcher_invocations,
        herald_options=protocol_ast.herald_options,
        duration_seconds=elapsed,
        cost_telemetry=rfc_cost_summary,
        router_model=active_router_model,
        extraction_model=active_extraction_model,
        query_model=active_query_model,
        repair_model=active_repair_model,
        scm_path=scm_path,
        shapes_xhtml_path=artifacts.shapes_graph_xhtml_path,
        trajectory_json_path=trajectory_path,
        error_message=eligible_rationale_msg,
        security_findings=sec_findings,
    )

    logger.info("================================================================")
    logger.info("Pipeline Complete for %s in %.2fs! (Quality Tier: %s)", rfc_id, elapsed, quality_tier)
    final_sas_count = int((artifacts.sas_report or {}).get("formulas_count", 0))
    final_defgoal_verdict = str((artifacts.goal_verification or {}).get("overall_status", "NOT_RUN"))
    log_structured_event(
        logger,
        logging.INFO,
        "pipeline_completed",
        rfc_id=rfc_id,
        protocol=protocol_ast.protocol_name or final_protocol_name,
        quality_tier=quality_tier,
        shapes_count=artifacts.shapes_count,
        sas_formulas_count=final_sas_count,
        defgoal_verdict=final_defgoal_verdict,
        total_repairs=total_repairs,
        duration_s=round(elapsed, 3),
    )
    if sec_findings:
        logger.info(
            "Security Findings: Auth=%s | Agreement=%s | Secrecy=%s | Anomalies=%s",
            sec_findings.get("authentication_profile", "N/A"),
            sec_findings.get("parameter_agreement_status", "N/A"),
            sec_findings.get("secrecy_status", "N/A"),
            sec_findings.get("anomalies_count", 0),
        )
    logger.info(GLOBAL_COST_TRACKER.format_cli_summary(rfc_cost_summary, prefix=f"Cost Summary ({rfc_id})"))
    logger.info("Generated: %s", artifacts.shapes_graph_xhtml_path)
    logger.info("Trajectory Metadata: %s", trajectory_path)
    logger.info("Master Run Index: %s", effective_run_root / "metadata_index.json")
    logger.info("================================================================")

    GLOBAL_EVENT_BUS.emit(
        "pipeline_completed",
        success=True,
        protocol_name=final_protocol_name,
        duration_seconds=elapsed,
        shapes_count=artifacts.shapes_count,
        quality_tier=quality_tier,
        security_findings=sec_findings,
        intake_rationale=intake_rationale,
        cost_usd=round(float(rfc_cost_summary.get("total_cost_usd", 0.0)), 6),
        cost_telemetry=rfc_cost_summary,
        trajectory_json=str(trajectory_path),
        shapes_xhtml=str(artifacts.shapes_graph_xhtml_path),
        shapes_txt=str(artifacts.shapes_txt_path),
        scm_path=str(scm_path),
    )

    return PipelineExecutionSummary(
        rfc_id=rfc_id,
        protocol_name=final_protocol_name,
        is_eligible=True,
        selected_sections=target_sections,
        sliced_lines_count=slice_lines_count,
        roletran_passed=roletran_result.is_executable,
        build_successful=True,
        build_artifacts=artifacts,
        trajectory_json_path=trajectory_path,
        quality_tier=quality_tier,
        security_findings=sec_findings,
        intake_rationale=intake_rationale,
        duration_seconds=elapsed,
        cost_usd=round(float(rfc_cost_summary.get("total_cost_usd", 0.0)), 6),
        cost_telemetry=rfc_cost_summary,
        error_message=eligible_rationale_msg,
    )
