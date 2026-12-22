"""SFT/DPO Dataset Construction, Trajectory Discovery, and Bundle Materialization."""

import copy
import datetime as dt
import difflib
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from rfc_llm.generate_think.hygiene import (
    DEFAULT_JSON_SYSTEM_PROMPT_MODE,
    _artifact_filenames,
    _clean_compiler_diagnostic,
    _clean_rfc_title,
    _clean_scm_herald_repair_logs,
    _clean_spec_slice,
    _ensure_dh_herald_consistency,
    _extract_herald_form,
    _normalize_dpo_scm_pair,
    _normalize_json_system_prompt_mode,
    _normalize_target_format,
    _serialize_protocol_ast_json,
    _strip_all_scm_comments,
    _strip_archival_scm_headers,
    _strip_json_comment_and_herald_fields,
    _strip_repair_meta_comments_scm,
    audit_think_for_dpo_leakage,
    classify_compiler_error,
    compute_functional_body_sha256,
    verify_dpo_structural_diff,
)
from rfc_llm.generate_think.mutant_dpo_generator import generate_compiler_verified_mutant_dpo_pairs
from rfc_llm.generate_think.think_schema import DPOContrastivePair, ThinkArtifactBundle
from rfc_llm.intermediate_representation.cpsa_grammar import CPSA_TERM_JSON_SCHEMA
from rfc_llm.intermediate_representation.protocol_syntax_tree import CPSAProtocolSpecification
from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.prompt_loader import PROMPT_PROTOCOL_EXTRACTION, load_prompt
from rfc_llm.verification_engine.crypto_regression_guard import audit_ast_dict_crypto_regression
from rfc_llm.verification_engine.mitre_toolchain_extras import (
    canonicalize_cpsa_scm,
    semantic_cpsa_diff,
)

__all__ = [
    "TIER_RANK",
    "SFT_SYSTEM_PROMPT",
    "SFT_JSON_COMPACT_SYSTEM_PROMPT",
    "DPO_CODE_ONLY_SCM_SYSTEM_PROMPT",
    "DPO_CODE_ONLY_JSON_SYSTEM_PROMPT",
    "build_json_sft_system_prompt",
    "build_dpo_audit_report",
    "discover_trajectories",
    "update_metadata_index_with_think_file",
    "materialize_protocol_bundle",
    "_deduplicate_cpsa_term_schema",
    "_build_sft_and_dpo_records",
    "_proto_dir_for_trajectory",
    "_resolve_index_trajectory_path",
    "_normalize_protocol_dedup_key",
    "_candidate_quality_score",
    "_can_reuse_existing_think",
    "_render_chatml_training_text",
    "_write_companion_training_files",
    "_atomic_write_json",
]

logger = get_pipeline_logger("think_synthesizer")
dataset_logger = get_pipeline_logger("dataset_builder")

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

DPO_CODE_ONLY_SCM_SYSTEM_PROMPT: str = (
    "You are a formal methods expert specializing in MITRE CPSA 4.4.9. "
    "Given a cryptographic protocol specification, emit ONLY a formally verifiable MITRE CPSA 4.4.9 "
    "Scheme (.scm) specification starting with `(herald ...)` and containing `(defprotocol ...)` "
    "and `(defskeleton ...)` forms strictly faithful to the specification."
)

DPO_CODE_ONLY_JSON_SYSTEM_PROMPT: str = (
    "You are a formal methods expert specializing in MITRE CPSA 4.4.9 and RFC-LLM's "
    "CPSAProtocolSpecification JSON Intermediate Representation. "
    "Given a cryptographic protocol specification, emit ONLY a raw, valid, pretty-printed "
    "CPSAProtocolSpecification JSON object strictly faithful to the specification (no markdown fences)."
)


def _atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically writes JSON to `path` via a sibling temporary file + `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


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


def build_dpo_audit_report(
    dpo_records: List[Dict[str, Any]],
    target_format: str = "scm",
) -> Dict[str, Any]:
    """Produces `dpo_audit_report.json` verifying zero reward-hacking shortcuts across every DPO pair."""
    fmt = _normalize_target_format(target_format)
    by_source: Dict[str, int] = {}
    by_category: Dict[str, int] = {}
    nonzero_comment_delta = 0
    positive_think_bias = 0
    invalid_herald_asymmetry = 0
    missing_herald_count = 0
    cpsa4pp_canonicalized_count = 0
    cpsa4diff_verified_count = 0

    for rec in dpo_records:
        src = str(rec.get("pair_source") or "repair_log")
        by_source[src] = by_source.get(src, 0) + 1
        cat = str(rec.get("error_category") or "other")
        by_category[cat] = by_category.get(cat, 0) + 1

        if int(rec.get("comment_delta_chars") or 0) != 0:
            nonzero_comment_delta += 1
        if int(rec.get("think_chosen_bias") or 0) > 0:
            positive_think_bias += 1
        if rec.get("herald_identical") is False and cat not in ("dh_herald", "timeout_snowball"):
            invalid_herald_asymmetry += 1

        if fmt == "scm":
            chosen_txt = str(rec.get("chosen_response") or "")
            if not chosen_txt and isinstance(rec.get("chosen"), list) and rec["chosen"]:
                chosen_txt = str(rec["chosen"][-1].get("content") or "")
            if "</think>" in chosen_txt:
                chosen_txt = chosen_txt.split("</think>", 1)[1].strip()
            else:
                chosen_txt = chosen_txt.strip()

            rejected_txt = str(rec.get("rejected_response") or "")
            if not rejected_txt and isinstance(rec.get("rejected"), list) and rec["rejected"]:
                rejected_txt = str(rec["rejected"][-1].get("content") or "")
            if "</think>" in rejected_txt:
                rejected_txt = rejected_txt.split("</think>", 1)[1].strip()
            else:
                rejected_txt = rejected_txt.strip()

            if _extract_herald_form(chosen_txt) is None:
                missing_herald_count += 1

            explicit_pp = rec.get("cpsa4pp_canonicalized")
            if isinstance(explicit_pp, bool):
                if explicit_pp:
                    cpsa4pp_canonicalized_count += 1
            elif chosen_txt and rejected_txt:
                c_canon, c_ok = canonicalize_cpsa_scm(chosen_txt, preserve_header_banner=False)
                r_canon, r_ok = canonicalize_cpsa_scm(rejected_txt, preserve_header_banner=False)
                if c_ok and r_ok and c_canon.strip() == chosen_txt and r_canon.strip() == rejected_txt:
                    cpsa4pp_canonicalized_count += 1

            explicit_diff = rec.get("cpsa4diff_verified")
            if isinstance(explicit_diff, bool):
                if explicit_diff:
                    cpsa4diff_verified_count += 1
            elif chosen_txt and rejected_txt:
                diff_res = semantic_cpsa_diff(rejected_txt, chosen_txt, ignore_keywords=("comment",))
                if diff_res.used_binary and diff_res.has_structural_diff and not diff_res.error:
                    cpsa4diff_verified_count += 1
        else:
            if rec.get("cpsa4pp_canonicalized") is True:
                cpsa4pp_canonicalized_count += 1
            if rec.get("cpsa4diff_verified") is True:
                cpsa4diff_verified_count += 1

    audit_passed = (
        nonzero_comment_delta == 0
        and positive_think_bias == 0
        and invalid_herald_asymmetry == 0
        and missing_herald_count == 0
    )
    report = {
        "target_format": fmt,
        "total_pairs": len(dpo_records),
        "by_pair_source": by_source,
        "by_error_category": by_category,
        "nonzero_comment_delta_count": nonzero_comment_delta,
        "positive_think_bias_count": positive_think_bias,
        "invalid_herald_asymmetry_count": invalid_herald_asymmetry,
        "missing_herald_count": missing_herald_count,
        "all_heralds_present": missing_herald_count == 0,
        "cpsa4pp_canonicalized_count": cpsa4pp_canonicalized_count,
        "cpsa4diff_verified_count": cpsa4diff_verified_count,
        "audit_passed": audit_passed,
    }
    dataset_logger.info(
        "DPO audit report (format=%s, total=%d, cpsa4pp_canon=%d, cpsa4diff_verified=%d, "
        "missing_heralds=%d, audit_passed=%s)",
        fmt,
        len(dpo_records),
        cpsa4pp_canonicalized_count,
        cpsa4diff_verified_count,
        missing_herald_count,
        audit_passed,
    )
    return report


def _build_sft_and_dpo_records(
    trajectory_data: Dict[str, Any],
    thinking_block: str,
    target_format: str = "scm",
    json_system_prompt_mode: str = DEFAULT_JSON_SYSTEM_PROMPT_MODE,
    *,
    dpo_include_think: bool = False,
    include_mutant_dpo: bool = False,
    max_mutants_per_protocol: int = 4,
) -> Tuple[List[Dict[str, str]], List[DPOContrastivePair]]:
    """Constructs the clean 3-turn SFT chat payload (with `<think>`) and zero-shortcut
    compiler-verified DPO contrastive pairs (`repair_log` + optional `compiler_mutant`).

    Anti-cheating guarantees on DPO pairs:
    1. Heralds are ALWAYS preserved intact (mirrored on non-snowball/non-dh_herald errors; real diff kept on dh_herald/timeout_snowball).
    2. Non-functional comments/prose are stripped symmetrically on both sides (`comment_delta_chars == 0`).
    3. Any repair-log pair where `chosen` is cryptographically weaker than `rejected` is HARD-DROPPED.
    4. Code-only zero-leakage DPO completions by default (`dpo_include_think=False`, `think_chosen_bias == 0`);
       when `dpo_include_think=True`, any pair with `think_chosen_bias > 0` is HARD-DROPPED.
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
    final_ast: Optional[Dict[str, Any]] = None
    chosen_json_dpo_base = ""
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
        chosen_json_dpo_base = _serialize_protocol_ast_json(
            final_ast,
            validate=True,
            rfc_title=rfc_title,
            protocol_name=protocol_name_meta,
            for_dpo=True,
        )
        system_prompt = build_json_sft_system_prompt(json_system_prompt_mode)
        dpo_system_prompt = system_prompt if dpo_include_think else DPO_CODE_ONLY_JSON_SYSTEM_PROMPT
        user_message = (
            f"Synthesize a formally verified MITRE CPSA 4.4.9 CPSAProtocolSpecification JSON specification "
            f"for {rfc_id} ({rfc_title}) from the following protocol specification:\n\n{verbatim_slice}"
        )
    else:
        final_ast = final_out.get("final_ast") or trajectory_data.get("stage2_initial_extraction", {}).get("initial_ast")
        raw_final_scm = (
            final_out.get("final_scm_with_header")
            or trajectory_data.get("stage2_initial_extraction", {}).get("initial_scm")
            or ""
        )
        final_target_clean = _strip_archival_scm_headers(raw_final_scm)
        final_target_clean = _clean_scm_herald_repair_logs(
            final_target_clean,
            rfc_title=rfc_title,
            protocol_name=protocol_name_meta,
        )
        final_target_clean = _strip_repair_meta_comments_scm(final_target_clean)
        final_target_clean = _ensure_dh_herald_consistency(final_target_clean)
        system_prompt = SFT_SYSTEM_PROMPT
        dpo_system_prompt = system_prompt if dpo_include_think else DPO_CODE_ONLY_SCM_SYSTEM_PROMPT
        user_message = (
            f"Synthesize a formally verified MITRE CPSA 4.4.9 specification for {rfc_id} ({rfc_title}) "
            f"from the following protocol specification:\n\n{verbatim_slice}"
        )

    chosen_completion = f"{thinking_block}\n\n{final_target_clean}"

    sft_prompt_messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]
    dpo_prompt_messages = [
        {"role": "system", "content": dpo_system_prompt},
        {"role": "user", "content": user_message},
    ]
    sft_messages = sft_prompt_messages + [
        {"role": "assistant", "content": chosen_completion},
    ]

    def _json_comment_chars(obj: Dict[str, Any]) -> int:
        total = 0
        for section_key in ("roles", "skeletons"):
            for entry in obj.get(section_key) or []:
                if isinstance(entry, dict) and isinstance(entry.get("comment"), str):
                    total += len(entry["comment"])
        return total

    dpo_pairs: List[DPOContrastivePair] = []
    seen_rejected_hashes: Set[str] = set()
    dropped_no_structural_diff = 0
    cpsa4pp_canonicalized_pairs = 0
    cpsa4diff_verified_pairs = 0
    for stage_key, stage_label in (
        ("stage5_preflight_gate", "stage5_roletran"),
        ("stage6_cpsa4_solver", "stage6_cpsa4"),
    ):
        stage_obj = trajectory_data.get(stage_key, {})
        for att in stage_obj.get("repair_attempts", []):
            # Anti-cheating gate 1: never admit pairs from crypto-regressed repair trajectories
            if att.get("crypto_regression_rejected"):
                continue
            diag = _clean_compiler_diagnostic(
                att.get("parsed_diagnostic") or att.get("raw_stderr"),
                fallback="Compiler verification failure",
            )
            error_cat = classify_compiler_error(diag, stage=stage_label)
            if isinstance(att.get("rejected_ast"), dict) and isinstance(final_ast, dict):
                reg_check = audit_ast_dict_crypto_regression(
                    att.get("rejected_ast"),
                    final_ast,
                    compiler_diagnostic=diag,
                )
                if not reg_check.passed:
                    logger.info(
                        "Dropping crypto-regressed DPO pair for %s (%s attempt #%s): %s",
                        rfc_id,
                        stage_label,
                        att.get("attempt_number"),
                        "; ".join(reg_check.violations),
                    )
                    continue

            if fmt == "json":
                chosen_for_dpo = chosen_json_dpo_base
                rejected_for_dpo = _serialize_protocol_ast_json(
                    att.get("rejected_ast"),
                    validate=True,
                    rfc_title=rfc_title,
                    protocol_name=protocol_name_meta,
                    for_dpo=True,
                )
                if not chosen_for_dpo or not rejected_for_dpo:
                    continue

                herald_identical = True
                comment_delta_chars = 0
                code_diff_lines = 0
                is_dh = str(rfc_meta.get("algebra", "basic")).lower() == "diffie-hellman"
                preserve_herald_diff = error_cat in ("dh_herald", "timeout_snowball")
                try:
                    chosen_obj = json.loads(chosen_for_dpo)
                    rejected_obj = json.loads(rejected_for_dpo)
                    if isinstance(chosen_obj, dict) and isinstance(rejected_obj, dict):
                        if "herald_comment" in chosen_obj:
                            rejected_obj["herald_comment"] = chosen_obj["herald_comment"]
                        else:
                            rejected_obj.pop("herald_comment", None)
                        if not preserve_herald_diff:
                            # Mirror chosen's executable herald_options onto rejected (keeps herald intact AND symmetric!)
                            if "herald_options" in chosen_obj:
                                rejected_obj["herald_options"] = copy.deepcopy(chosen_obj["herald_options"])
                            else:
                                rejected_obj.pop("herald_options", None)
                        rejected_for_dpo = json.dumps(rejected_obj, indent=2, ensure_ascii=False)
                        herald_identical = (
                            chosen_obj.get("herald_comment") == rejected_obj.get("herald_comment")
                            and chosen_obj.get("herald_options") == rejected_obj.get("herald_options")
                        )
                        is_dh = str(chosen_obj.get("message_algebra", "")).lower() == "diffie-hellman"
                        comment_delta_chars = _json_comment_chars(chosen_obj) - _json_comment_chars(rejected_obj)
                        c_nc = json.dumps(
                            _strip_json_comment_and_herald_fields(chosen_obj),
                            indent=2,
                            sort_keys=True,
                            ensure_ascii=False,
                        ).splitlines()
                        r_nc = json.dumps(
                            _strip_json_comment_and_herald_fields(rejected_obj),
                            indent=2,
                            sort_keys=True,
                            ensure_ascii=False,
                        ).splitlines()
                        code_diff_lines = sum(
                            1 for ln in difflib.ndiff(r_nc, c_nc) if ln.startswith("+ ") or ln.startswith("- ")
                        )
                except Exception:
                    pass

                chosen_func_hash = compute_functional_body_sha256(chosen_for_dpo, "json")
                rejected_func_hash = compute_functional_body_sha256(rejected_for_dpo, "json")
            else:
                raw_rejected_scm = att.get("rejected_scm") or ""
                if not raw_rejected_scm.strip():
                    continue
                chosen_for_dpo, rejected_for_dpo, pair_metrics = _normalize_dpo_scm_pair(
                    final_target_clean,
                    raw_rejected_scm,
                    rfc_title=rfc_title,
                    protocol_name=protocol_name_meta,
                    compiler_diagnostic=diag,
                )
                if not chosen_for_dpo or not rejected_for_dpo:
                    continue
                chosen_func_hash = compute_functional_body_sha256(chosen_for_dpo, "scm")
                rejected_func_hash = compute_functional_body_sha256(rejected_for_dpo, "scm")
                herald_identical = bool(pair_metrics["herald_identical"])
                comment_delta_chars = int(pair_metrics["comment_delta_chars"])
                code_diff_lines = int(pair_metrics["code_diff_lines"])
                is_dh = bool(pair_metrics["is_dh"])
                pair_pp_canonicalized = bool(pair_metrics.get("cpsa4pp_canonicalized", False))

            if not chosen_func_hash or not rejected_func_hash or chosen_func_hash == rejected_func_hash:
                continue
            if rejected_func_hash in seen_rejected_hashes:
                continue

            if fmt == "scm":
                has_struct_diff, _diff_summary = verify_dpo_structural_diff(
                    rejected_for_dpo,
                    chosen_for_dpo,
                )
                if not has_struct_diff:
                    dropped_no_structural_diff += 1
                    dataset_logger.warning(
                        "Dropping DPO repair_log pair with zero structural diff (cpsa4diff -i comment) "
                        "for %s (%s attempt #%s)",
                        rfc_id,
                        stage_label,
                        att.get("attempt_number"),
                    )
                    continue
                if pair_pp_canonicalized:
                    cpsa4pp_canonicalized_pairs += 1
                cpsa4diff_verified_pairs += 1

            if dpo_include_think:
                leak_audit = audit_think_for_dpo_leakage(
                    thinking_block,
                    chosen_for_dpo,
                    rejected_for_dpo,
                    target_format=fmt,
                )
                think_bias = int(leak_audit["think_chosen_bias"])
                if think_bias > 0:
                    logger.info(
                        "Dropping DPO pair with positive <think> chosen-identifier leakage bias (+%d) for %s",
                        think_bias,
                        rfc_id,
                    )
                    continue
                chosen_resp_str = f"{thinking_block}\n\n{chosen_for_dpo}"
                rejected_resp_str = f"{thinking_block}\n\n{rejected_for_dpo}"
            else:
                think_bias = 0
                chosen_resp_str = chosen_for_dpo
                rejected_resp_str = rejected_for_dpo

            seen_rejected_hashes.add(rejected_func_hash)
            dpo_pairs.append(
                DPOContrastivePair(
                    stage=stage_label,
                    attempt_number=int(att.get("attempt_number", 1)),
                    pair_source="repair_log",
                    mutation_type=None,
                    compiler_diagnostic=diag,
                    rag_query=att.get("rag_query"),
                    retrieved_chunk_ids=list(att.get("retrieved_chunk_ids", [])),
                    prompt_messages=dpo_prompt_messages,
                    chosen_response=chosen_resp_str,
                    rejected_response=rejected_resp_str,
                    is_dh=is_dh,
                    error_category=error_cat,
                    chosen_body_sha256=chosen_func_hash,
                    rejected_body_sha256=rejected_func_hash,
                    herald_identical=herald_identical,
                    comment_delta_chars=comment_delta_chars,
                    code_diff_lines=code_diff_lines,
                    think_chosen_bias=think_bias,
                )
            )

    # Optionally synthesize compiler-verified single-defect minimal-mutant DPO pairs
    if include_mutant_dpo and max_mutants_per_protocol > 0:
        qa_block = trajectory_data.get("quality_assessment", {})
        severe_defects = {
            "DEAD_PARTICIPANT_POV",
            "VACUOUS_SECRECY_PROOF",
            "CRYPTO_REGRESSION_DETECTED",
            "NO_CRYPTOGRAPHIC_PRIMITIVES",
            "PRESEEDED_MULTI_STRAND_NO_PROGRESS",
        }
        has_severe_defect = bool(set(qa_block.get("modeling_defects") or []) & severe_defects)
        if not has_severe_defect:
            mutant_chosen_base = (
                chosen_json_dpo_base
                if fmt == "json"
                else _strip_all_scm_comments(final_target_clean).strip()
            )
            mutant_pairs = generate_compiler_verified_mutant_dpo_pairs(
                prompt_messages=dpo_prompt_messages,
                chosen_target=mutant_chosen_base,
                target_format=fmt,
                chosen_ast=json.loads(chosen_json_dpo_base) if (fmt == "json" and chosen_json_dpo_base) else None,
                max_mutants=max_mutants_per_protocol,
                existing_rejected_hashes=seen_rejected_hashes,
            )
            for mp in mutant_pairs:
                if fmt == "scm":
                    has_struct_diff, _ = verify_dpo_structural_diff(mp.rejected_response, mp.chosen_response)
                    if not has_struct_diff:
                        dropped_no_structural_diff += 1
                        dataset_logger.warning(
                            "Dropping compiler_mutant DPO pair (%s) with zero structural diff for %s",
                            mp.mutation_type,
                            rfc_id,
                        )
                        continue
                    cpsa4diff_verified_pairs += 1
                if dpo_include_think:
                    leak_audit = audit_think_for_dpo_leakage(
                        thinking_block,
                        mp.chosen_response,
                        mp.rejected_response,
                        target_format=fmt,
                    )
                    if int(leak_audit["think_chosen_bias"]) > 0:
                        continue
                    mp.chosen_response = f"{thinking_block}\n\n{mp.chosen_response}"
                    mp.rejected_response = f"{thinking_block}\n\n{mp.rejected_response}"
                    mp.think_chosen_bias = int(leak_audit["think_chosen_bias"])
                seen_rejected_hashes.add(mp.rejected_body_sha256)
                dpo_pairs.append(mp)

    dataset_logger.info(
        "Built SFT+DPO records for %s (format=%s, dpo_pairs=%d, dropped_no_structural_diff=%d, "
        "cpsa4pp_canonicalized=%d, cpsa4diff_verified=%d)",
        rfc_id,
        fmt,
        len(dpo_pairs),
        dropped_no_structural_diff,
        cpsa4pp_canonicalized_pairs,
        cpsa4diff_verified_pairs,
    )
    return sft_messages, dpo_pairs


def _proto_dir_for_trajectory(traj_path: Path) -> Path:
    """Returns `<proto>` for either 4-zone (`<proto>/metadata/<stem>_trajectory.json`)
    or legacy flat (`<proto>/<stem>_trajectory.json`) layout.
    """
    return traj_path.parent.parent if traj_path.parent.name == "metadata" else traj_path.parent


def _resolve_index_trajectory_path(raw_path: str, index_dir: Path) -> Optional[Path]:
    """Resolves a trajectory path from `metadata_index.json`, falling back to local
    relative remapping for both 4-zone and legacy flat layouts when runs were copied across machines.
    """
    if not raw_path:
        return None
    direct = Path(raw_path)
    if direct.exists() and direct.is_file():
        return direct.resolve()

    proto_dir_name = direct.parent.parent.name if direct.parent.name == "metadata" else direct.parent.name
    if proto_dir_name and direct.name:
        for candidate in (
            index_dir / proto_dir_name / "metadata" / direct.name,
            index_dir / proto_dir_name / direct.name,
        ):
            if candidate.exists() and candidate.is_file():
                return candidate.resolve()

    # Fallback: <index_dir>/<stem>_trajectory.json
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
    proto_dir = _proto_dir_for_trajectory(traj_path)
    return re.sub(r"[\s_-]+", "_", proto_dir.name.lower()).strip("_")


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
                proto_dir = _proto_dir_for_trajectory(target)
                _add_candidate(target, proto_dir.parent)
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
                meta_trajs = (
                    sorted(p for p in (target / "metadata").glob("*_trajectory.json") if p.is_file())
                    if (target / "metadata").is_dir()
                    else []
                )
                flat_trajs = sorted(p for p in target.glob("*_trajectory.json") if p.is_file())
                direct_trajs = meta_trajs or flat_trajs
                if direct_trajs:
                    # Single protocol directory (4-zone or legacy flat)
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
    traj_rel_sig = (_proto_dir_for_trajectory(trajectory_json_path).name, trajectory_json_path.name)

    if think_abs not in index_data[list_key]:
        index_data[list_key].append(think_abs)

    for run_entry in index_data.get("runs", []):
        entry_meta = run_entry.get("metadata_json_file") or ""
        entry_path = Path(entry_meta) if entry_meta else None
        entry_sig = (
            (_proto_dir_for_trajectory(entry_path).name, entry_path.name)
            if entry_path is not None
            else None
        )
        if entry_meta == traj_abs or entry_sig == traj_rel_sig:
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

    def _should_skip_phase3_file(filename: str) -> bool:
        if not filename.endswith(_phase3_suffixes):
            return False
        # Do not blindly copy pre-existing Phase 3 outputs from a different format
        if fmt == "json":
            return True
        return filename.endswith(("_think_json.json", "_json_train.txt", "_json_sft.jsonl"))

    if dest_dir != rfc_dir:
        for item in rfc_dir.iterdir():
            if item.name == ".git":
                continue
            if item.is_file() and _should_skip_phase3_file(item.name):
                continue
            target_item = dest_dir / item.name
            if item.is_dir():
                if item.name == "metadata":
                    shutil.copytree(
                        item,
                        target_item,
                        dirs_exist_ok=True,
                        ignore=lambda src, names: [
                            n for n in names if (Path(src) / n).is_file() and _should_skip_phase3_file(n)
                        ],
                    )
                else:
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
