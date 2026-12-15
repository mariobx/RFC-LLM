"""Phase 3 Agentic DSPy Hindsight Reasoning (<think>) Synthesizer Public Facade.

Re-exports the modular Phase 3 synthesizer surface (`hygiene`, `deterministic`,
`dataset_builder`, `llm_synthesizer`, `split_hygiene`, and `runner`) and preserves full backwards
compatibility for external callers and `unittest.mock.patch` targets.
"""

import litellm

from rfc_llm.generate_think.dataset_builder import (
    DPO_CODE_ONLY_JSON_SYSTEM_PROMPT,
    DPO_CODE_ONLY_SCM_SYSTEM_PROMPT,
    SFT_JSON_COMPACT_SYSTEM_PROMPT,
    SFT_SYSTEM_PROMPT,
    TIER_RANK,
    _atomic_write_json,
    _build_sft_and_dpo_records,
    _can_reuse_existing_think,
    _candidate_quality_score,
    _deduplicate_cpsa_term_schema,
    _normalize_protocol_dedup_key,
    _render_chatml_training_text,
    _resolve_index_trajectory_path,
    _write_companion_training_files,
    build_dpo_audit_report,
    build_json_sft_system_prompt,
    discover_trajectories,
    materialize_protocol_bundle,
    update_metadata_index_with_think_file,
)
from rfc_llm.generate_think.mutant_dpo_generator import generate_compiler_verified_mutant_dpo_pairs
from rfc_llm.generate_think.deterministic import (
    _compile_deterministic_json_reasoning_steps,
    _extract_compiler_backtracking_summary,
    compile_deterministic_reasoning_steps,
)
from rfc_llm.generate_think.hygiene import (
    DEFAULT_JSON_SYSTEM_PROMPT_MODE,
    VALID_JSON_SYSTEM_PROMPT_MODES,
    VALID_TARGET_FORMATS,
    _artifact_filenames,
    _clean_compiler_diagnostic,
    _clean_herald_comment,
    _clean_rfc_title,
    _clean_scm_herald_repair_logs,
    _clean_spec_slice,
    _compose_comprehensive_monologue,
    _format_json_term,
    _format_sexpr,
    _humanize_compiler_diagnostic,
    _normalize_json_system_prompt_mode,
    _normalize_target_format,
    _parse_think_synthesizer_json,
    _sanitize_hindsight_leakage,
    _serialize_protocol_ast_json,
    _strip_archival_scm_headers,
    _strip_empty_and_gatekeeper_fields,
    compute_spec_body_sha256,
)
from rfc_llm.generate_think.llm_synthesizer import (
    CPSAHindsightJsonReasoningSignature,
    CPSAHindsightReasoningSignature,
    CPSAHindsightThinkModule,
    _compute_retry_backoff,
    get_think_cost_summary,
    record_think_llm_usage,
    reset_think_cost_ledger,
    synthesize_reasoning_steps_via_dspy_or_llm,
)
from rfc_llm.generate_think.runner import (
    _set_last_failed_jobs,
    generate_think_for_trajectory,
    get_last_failed_jobs,
    process_run_directory,
    process_targets,
)
from rfc_llm.generate_think.split_hygiene import (
    audit_dataset_hygiene,
    cluster_protocol_records,
    extract_document_base_key,
    extract_word_shingles,
    infer_protocol_family,
    split_sft_and_dpo_zero_leakage,
)

__all__ = [
    "litellm",
    "TIER_RANK",
    "SFT_SYSTEM_PROMPT",
    "SFT_JSON_COMPACT_SYSTEM_PROMPT",
    "DPO_CODE_ONLY_SCM_SYSTEM_PROMPT",
    "DPO_CODE_ONLY_JSON_SYSTEM_PROMPT",
    "build_dpo_audit_report",
    "generate_compiler_verified_mutant_dpo_pairs",
    "VALID_TARGET_FORMATS",
    "VALID_JSON_SYSTEM_PROMPT_MODES",
    "DEFAULT_JSON_SYSTEM_PROMPT_MODE",
    "CPSAHindsightReasoningSignature",
    "CPSAHindsightJsonReasoningSignature",
    "CPSAHindsightThinkModule",
    "build_json_sft_system_prompt",
    "compute_spec_body_sha256",
    "compile_deterministic_reasoning_steps",
    "synthesize_reasoning_steps_via_dspy_or_llm",
    "reset_think_cost_ledger",
    "record_think_llm_usage",
    "get_think_cost_summary",
    "get_last_failed_jobs",
    "discover_trajectories",
    "update_metadata_index_with_think_file",
    "materialize_protocol_bundle",
    "generate_think_for_trajectory",
    "process_targets",
    "process_run_directory",
    "extract_word_shingles",
    "extract_document_base_key",
    "infer_protocol_family",
    "cluster_protocol_records",
    "split_sft_and_dpo_zero_leakage",
    "audit_dataset_hygiene",
]
