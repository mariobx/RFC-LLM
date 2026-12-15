"""4-Task Compiler-Grounded Multitask SFT + Hardened DPO + GRPO Dataset Builder.

Combines verified RFC-LLM trajectory runs (`target_runs`) with MITRE's authoritative 149-example
CPSA corpus (`mitre_examples_corpus`) into a unified, cluster-level leak-free training bundle:

1. `sft_multitask.jsonl` — All 4 compiler-grounded ChatML SFT tasks:
   - `forward_formalization`: Spec -> `cpsa4pp`-canonicalized `.scm` (or JSON-IR)
   - `compiler_repair`      : Broken `.scm` + exact MITRE stderr -> Fixed `.scm`
   - `semantic_sas_audit`   : CPSA `.scm` -> Grounded Security & SAS Verdict
   - `defgoal_synthesis`    : Spec + `.scm` (goals stripped) + Requirement -> Verified `(defgoal ...)`
2. `dpo_pairs.jsonl`     — Hardened `repair_log` + `compiler_mutant` contrastive pairs
   (`cpsa4pp`-canonicalized, `cpsa4diff -i comment`-verified, zero comment delta, zero think bias)
3. `grpo_prompts.jsonl`  — Deduplicated prompts + `spec_text` + `reference_tokens` ready for
   `docs/examples/grpo_trl_cpsa_example.py` and `make_trl_grpo_reward_func`
4. `multitask_audit_report.json` — Full task/regime/split breakdown, cross-split cluster leakage
   verification (`cross_split_cluster_leaks == 0`), DPO anti-cheating audit, and MITRE-149 stats.
"""

from __future__ import annotations

import copy
import json
import random
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from rfc_llm.generate_think.dataset_builder import (
    DPO_CODE_ONLY_JSON_SYSTEM_PROMPT,
    DPO_CODE_ONLY_SCM_SYSTEM_PROMPT,
    TIER_RANK,
    build_dpo_audit_report,
    discover_trajectories,
)
from rfc_llm.generate_think.hygiene import (
    _clean_compiler_diagnostic,
    _clean_rfc_title,
    _clean_scm_herald_repair_logs,
    _clean_spec_slice,
    _ensure_dh_herald_consistency,
    _extract_herald_form,
    _find_sexpr_spans,
    _normalize_dpo_scm_pair,
    _normalize_target_format,
    _remove_sexpr_spans_cleanly,
    _serialize_protocol_ast_json,
    _strip_all_scm_comments,
    _strip_archival_scm_headers,
    _strip_repair_meta_comments_scm,
    classify_compiler_error,
    compute_functional_body_sha256,
    verify_dpo_structural_diff,
)
from rfc_llm.generate_think.mutant_dpo_generator import generate_compiler_verified_mutant_dpo_pairs
from rfc_llm.generate_think.split_hygiene import (
    audit_dataset_hygiene,
    cluster_protocol_records,
    split_sft_and_dpo_zero_leakage,
)
from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.training_data.curriculum_miner import (
    CRYPTO_REGIMES,
    HARD_REGIMES,
    classify_protocol_regimes,
)
from rfc_llm.training_data.mitre_examples_corpus import (
    build_mitre_149_corpus,
    validate_spec_has_zero_cpsa_leakage,
)
from rfc_llm.verification_engine.crypto_regression_guard import audit_ast_dict_crypto_regression
from rfc_llm.verification_engine.mitre_toolchain_extras import (
    canonicalize_cpsa_scm,
    detect_algebra_from_cpsa_text,
    extract_shape_analysis_sentences,
    _parse_sas_defgoal,
)

logger = get_pipeline_logger("multitask_dataset")

__all__ = [
    "TASK_TYPES",
    "build_multitask_training_bundle",
]

TASK_TYPES: Tuple[str, ...] = (
    "forward_formalization",
    "compiler_repair",
    "semantic_sas_audit",
    "defgoal_synthesis",
)

_FORWARD_SCM_SYSTEM_PROMPT = (
    "You are a formal methods expert specializing in MITRE CPSA 4.4.9. "
    "Given a natural-language cryptographic protocol specification, emit a clean, "
    "formally verifiable, cpsa4pp-canonical MITRE CPSA 4.4.9 Scheme (.scm) specification "
    "starting with `(herald ...)` and containing `(defprotocol ...)` (with macros, `conf`/`auth`, "
    "stateful `locn`, and `defgoal` where required) and `(defskeleton ...)` forms strictly faithful "
    "to the specification."
)

_FORWARD_JSON_SYSTEM_PROMPT = DPO_CODE_ONLY_JSON_SYSTEM_PROMPT

_COMPILER_REPAIR_SYSTEM_PROMPT = (
    "You are a MITRE CPSA 4.4.9 formal verification compiler-repair specialist. "
    "Given a broken CPSA 4.4.9 specification and the exact MITRE compiler/solver diagnostic "
    "(from `cpsa4roletran`, `cpsa4`, or `cpsa4goalsat`), emit ONLY the minimally repaired, "
    "formally verifiable specification preserving all cryptographic primitives and security assumptions."
)

_SEMANTIC_SAS_AUDIT_SYSTEM_PROMPT = (
    "You are a MITRE CPSA 4.4.9 strand-space formal verification auditor. "
    "Given a CPSA 4.4.9 Scheme (.scm) protocol specification, produce a grounded formal security "
    "audit summarizing realized shapes, authentication profile, parameter agreement, secrecy status, "
    "MITRE `defgoal` / `cpsa4goalsat` verdicts, Shape Analysis Sentences (SAS), and any detected "
    "vulnerabilities or counterexamples."
)

_DEFGOAL_SYNTHESIS_SYSTEM_PROMPT = (
    "You are a MITRE CPSA 4.4.9 formal security property engineer. "
    "Given a protocol specification, its CPSA 4.4.9 Scheme (.scm) model, and a target security "
    "requirement, emit ONLY the exact, formally valid MITRE CPSA 4.4.9 coherent-logic "
    "`(defgoal ...)` S-expression expressing that security property."
)

_REF_TOKEN_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "from", "that", "this", "must", "should", "shall", "may",
        "protocol", "specification", "section", "overview", "message", "messages", "role", "roles",
        "step", "steps", "channel", "network", "value", "values", "security", "objectives",
        "assumptions", "participating", "principals", "using", "under", "over", "into", "between",
        "when", "each", "both", "have", "been", "only", "basic", "cryptographic", "cryptography",
        "herald", "defprotocol", "defrole", "defskeleton", "defstrand", "defstrandmax", "deflistener",
        "defgoal", "defmacro", "defrule", "vars", "trace", "send", "recv", "load", "stor", "cat",
        "enc", "hash", "pubk", "privk", "invk", "ltk", "bltk", "exp", "gen", "mul", "rec", "one",
        "uniq", "non", "orig", "pnon", "ugen", "conf", "auth", "facts", "neq", "name", "text",
        "data", "skey", "akey", "rndx", "expt", "chan", "locn", "mesg", "strd", "indx", "comment",
    }
)


def _normalize_id(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(raw or "").strip().lower()).strip("_") or "protocol"


def _strip_defgoals_from_scm(scm_text: str) -> str:
    """Removes all top-level `(defgoal ...)` forms so `defgoal_synthesis` prompts never leak answers."""
    spans = _find_sexpr_spans(scm_text, "defgoal", top_level_only=True)
    if not spans:
        return scm_text.strip()
    return _remove_sexpr_spans_cleanly(scm_text, spans).strip()


def _extract_reference_tokens(spec_text: str, scm_text: str, max_tokens: int = 24) -> List[str]:
    """Extracts domain reference tokens for `grpo_prompts.jsonl` compatible with `cpsa_reward_engine.py`."""
    counts: Counter[str] = Counter()
    for m in re.finditer(r"`([A-Za-z][A-Za-z0-9_.-]{1,40})`", spec_text or ""):
        tok = m.group(1).strip().lower()
        if tok not in _REF_TOKEN_STOPWORDS and len(tok) >= 2:
            counts[tok] += 3
    for m in re.finditer(r"\b([A-Za-z][A-Za-z0-9_-]{2,32})\b", spec_text or ""):
        raw = m.group(1)
        low = raw.lower()
        if low in _REF_TOKEN_STOPWORDS:
            continue
        if "_" in raw or "-" in raw or (any(c.isupper() for c in raw[1:]) and any(c.islower() for c in raw)):
            counts[low] += 2
        elif raw.isupper() and 2 <= len(raw) <= 12:
            counts[low] += 2
    # Also harvest declared role names from `(defrole <name> ...)`
    for m in re.finditer(r"\(\s*defrole\s+([A-Za-z][A-Za-z0-9_-]{1,32})\b", scm_text or ""):
        tok = m.group(1).lower()
        if tok not in _REF_TOKEN_STOPWORDS:
            counts[tok] += 3
    return [tok for tok, _ in counts.most_common(max_tokens)]


def _normalize_sas_entries(raw_sas: Any) -> List[Dict[str, Any]]:
    """Normalizes SAS lists whether stored as raw `(defgoal ...)` strings or `SASFormula` dicts."""
    if not isinstance(raw_sas, list):
        return []
    out: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_sas):
        if isinstance(item, dict) and item.get("goal_sexpr"):
            out.append(dict(item))
        elif isinstance(item, str) and item.strip().startswith("(defgoal"):
            try:
                parsed = _parse_sas_defgoal(item.strip(), formula_index=idx)
                out.append(parsed.model_dump())
            except Exception:
                out.append(
                    {
                        "protocol_name": "protocol",
                        "formula_index": idx,
                        "goal_sexpr": item.strip(),
                        "conclusion_kind": "other",
                        "premise_roles": [],
                        "has_listener_premise": False,
                        "summary": f"Shape Analysis Sentence #{idx + 1}",
                    }
                )
    return out


def _format_grounded_sas_audit_response(unit: Dict[str, Any]) -> str:
    """Renders a strictly compiler-grounded formal security & SAS audit response for Task 3."""
    sf = unit.get("security_findings") or {}
    sa = unit.get("shapes_analysis") or {}
    sas_list = unit.get("sas_formulas") or []
    verified_goals = unit.get("verified_goals") or []

    proto_name = unit.get("protocol_name") or unit.get("title") or unit.get("protocol_id")
    algebra = unit.get("algebra") or "basic"
    total_preskels = int(sa.get("total_preskeletons", 0) or 0)
    total_shapes = int(sa.get("total_realized_shapes", unit.get("realized_shapes_count", 0)) or 0)

    auth_profile = str(sf.get("authentication_profile") or "UNCLASSIFIED")
    param_agreement = str(sf.get("parameter_agreement_status") or "NOT_APPLICABLE")
    role_reflection = str(sf.get("role_reflection_status") or "NONE_DETECTED")
    secrecy_status = str(sf.get("secrecy_status") or "NOT_APPLICABLE_NO_LISTENER")
    protected_secrets = [str(x) for x in (sf.get("protected_secrets") or [])]
    leaked_secrets = [str(x) for x in (sf.get("leaked_secrets") or [])]
    anomalies = [str(x) for x in (sf.get("vulnerabilities_and_anomalies") or [])]

    lines: List[str] = [
        f"## Formal CPSA Security & Shape Analysis Sentence (SAS) Audit: {proto_name}",
        "",
        "### 1. Execution & Realized Shapes Summary",
        f"- Algebra: `{algebra}`",
        f"- Analyzed Preskeletons: {total_preskels}",
        f"- Total Realized Shapes: {total_shapes}",
    ]

    outcomes = sa.get("per_preskeleton_outcomes") or []
    if outcomes:
        for idx, out in enumerate(outcomes[:8]):
            sk_type = out.get("skeleton_type", "unknown")
            pov_r = out.get("pov_role") or "unknown"
            r_cnt = int(out.get("realized_shapes_count", 0) or 0)
            verdict = out.get("verdict") or "ANALYZED"
            lines.append(
                f"- Preskeleton #{idx} ({sk_type}, POV `{pov_r}`): {r_cnt} realized shape(s) -> `{verdict}`"
            )

    lines.extend(
        [
            "",
            "### 2. Authentication & Secrecy Verdicts",
            f"- Authentication Profile: `{auth_profile}`",
            f"- Parameter Agreement: `{param_agreement}`",
            f"- Role Reflection Status: `{role_reflection}`",
            f"- Secrecy Status: `{secrecy_status}`",
            f"- Protected Secrets: {', '.join(f'`{s}`' for s in protected_secrets) if protected_secrets else 'None'}",
            f"- Leaked Secrets: {', '.join(f'`{s}`' for s in leaked_secrets) if leaked_secrets else 'None'}",
        ]
    )

    lines.extend(["", "### 3. MITRE `defgoal` / `cpsa4goalsat` Results"])
    goalsat_goals = [g for g in verified_goals if g.get("source") != "cpsa4sas_formula"]
    if goalsat_goals:
        sat_n = sum(1 for g in goalsat_goals if g.get("satisfied"))
        ce_n = sum(1 for g in goalsat_goals if g.get("counterexample_labels"))
        lines.append(f"- Evaluated Goals: {len(goalsat_goals)} ({sat_n} satisfied, {ce_n} with counterexamples)")
        for g in goalsat_goals[:8]:
            g_verdict = g.get("verdict") or ("SATISFIED" if g.get("satisfied") else "COUNTEREXAMPLE_FOUND")
            g_desc = g.get("target_description") or f"Goal #{g.get('goal_index', 0)}"
            ce_lbls = g.get("counterexample_labels") or []
            ce_suffix = f" (counterexample labels: {ce_lbls})" if ce_lbls else ""
            lines.append(f"- [{g_verdict}] {g_desc}{ce_suffix}")
    else:
        lines.append(
            f"- Goal Verification Status: `{sf.get('defgoal_satisfaction_status') or 'DERIVED_FROM_SHAPES_AND_SAS'}`"
        )

    lines.extend(["", "### 4. Shape Analysis Sentences (SAS)"])
    if sas_list:
        kind_counts = Counter(str(f.get("conclusion_kind") or "other") for f in sas_list)
        lines.append(f"- Extracted SAS Formulas (`cpsa4sas -a {algebra}`): {len(sas_list)} ({dict(kind_counts)})")
        for idx, sf_item in enumerate(sas_list[:6], start=1):
            summary = str(sf_item.get("summary") or f"SAS Formula #{idx}")
            kind = str(sf_item.get("conclusion_kind") or "other")
            lines.append(f"- SAS #{idx} [{kind}]: {summary}")
    else:
        lines.append("- Extracted SAS Formulas: 0")

    lines.extend(["", "### 5. Vulnerabilities & Anomalies"])
    if anomalies:
        for anom in anomalies[:10]:
            lines.append(f"- {anom}")
    else:
        lines.append("- None detected in the analyzed preskeletons.")

    return "\n".join(lines).strip()


def _load_trajectory_protocol_units(
    target_runs: Sequence[Path],
    *,
    target_format: str,
    min_quality_tier: str,
    include_mutant_dpo: bool,
    max_mutants_per_protocol: int,
) -> Tuple[List[Dict[str, Any]], int]:
    """Loads verified trajectory bundles from `target_runs` into normalized `ProtocolUnit` dicts."""
    if not target_runs:
        return [], 0

    existing_runs = [Path(p).resolve() for p in target_runs if Path(p).exists()]
    if not existing_runs:
        logger.warning("None of the provided target_runs exist: %s", target_runs)
        return [], 0

    discovered = discover_trajectories(
        target_paths=existing_runs,
        min_tier=min_quality_tier,
        deduplicate=True,
    )
    logger.info(
        "Discovered %d trajectory candidate(s) meeting min_quality_tier=%s across %d run path(s)",
        len(discovered),
        min_quality_tier,
        len(existing_runs),
    )

    units: List[Dict[str, Any]] = []
    skipped_defective = 0
    min_rank = TIER_RANK.get(min_quality_tier.upper(), 2)

    for traj_path, _root in discovered:
        try:
            traj = json.loads(traj_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Skipping unreadable trajectory %s: %s", traj_path, exc)
            continue

        qa = traj.get("quality_assessment") or {}
        tier = str(qa.get("quality_tier") or "REJECTED").upper()
        defects = list(qa.get("modeling_defects") or [])
        if TIER_RANK.get(tier, 0) < min_rank or defects:
            skipped_defective += 1
            logger.info(
                "Skipping trajectory %s for SFT positive bundle (tier=%s, modeling_defects=%s)",
                traj_path.name,
                tier,
                defects,
            )
            continue

        rfc_meta = traj.get("rfc_metadata") or {}
        rfc_id = str(rfc_meta.get("rfc_id") or traj_path.parent.name).strip()
        rfc_title = _clean_rfc_title(rfc_meta.get("rfc_title") or rfc_id)
        proto_name = str(rfc_meta.get("protocol_name") or traj_path.parent.name).strip()
        folder_name = traj_path.parent.name
        raw_slice = (
            rfc_meta.get("rfc_style_slice")
            or rfc_meta.get("debloated_rfc_slice")
            or rfc_meta.get("verbatim_rfc_slice")
            or ""
        )
        spec_text = _clean_spec_slice(raw_slice)
        if not spec_text.strip():
            logger.warning("Skipping trajectory %s: empty specification slice", traj_path.name)
            continue

        final_out = traj.get("final_verified_output") or {}
        final_ast = final_out.get("final_ast") or (traj.get("stage2_initial_extraction") or {}).get("initial_ast")
        raw_scm = (
            final_out.get("final_scm_with_header")
            or (traj.get("stage2_initial_extraction") or {}).get("initial_scm")
            or ""
        )
        clean_scm = _strip_archival_scm_headers(raw_scm)
        clean_scm = _clean_scm_herald_repair_logs(clean_scm, rfc_title=rfc_title, protocol_name=proto_name)
        clean_scm = _strip_repair_meta_comments_scm(clean_scm)
        clean_scm = _ensure_dh_herald_consistency(clean_scm)
        canon_scm_raw, pp_ok = canonicalize_cpsa_scm(clean_scm, preserve_header_banner=False)
        canonical_scm = canon_scm_raw.strip() if pp_ok else clean_scm.strip()

        if not canonical_scm:
            logger.warning("Skipping trajectory %s: empty final .scm", traj_path.name)
            continue

        algebra = str(rfc_meta.get("algebra") or detect_algebra_from_cpsa_text(canonical_scm)).strip().lower()
        if algebra not in ("basic", "diffie-hellman"):
            algebra = detect_algebra_from_cpsa_text(canonical_scm)

        target_json_str = ""
        target_json_dpo = ""
        if target_format == "json":
            target_json_str = _serialize_protocol_ast_json(
                final_ast,
                validate=True,
                rfc_title=rfc_title,
                protocol_name=proto_name,
            )
            target_json_dpo = _serialize_protocol_ast_json(
                final_ast,
                validate=True,
                rfc_title=rfc_title,
                protocol_name=proto_name,
                for_dpo=True,
            )
            if not target_json_str:
                logger.warning("Skipping trajectory %s for json target: missing AST", traj_path.name)
                continue

        # Shapes, security findings, SAS formulas, and MITRE defgoals
        s6 = traj.get("stage6_cpsa4_solver") or {}
        shapes_analysis = s6.get("shapes_analysis_from_shapes_txt") or {}
        sec_findings = traj.get("security_findings") or qa.get("security_findings") or {}

        raw_sas = sec_findings.get("shape_analysis_sentences") or final_out.get("shape_analysis_sentences") or []
        sas_formulas = _normalize_sas_entries(raw_sas)
        if not sas_formulas:
            stem = re.sub(r"_trajectory$", "", traj_path.stem)
            sibling_txt = traj_path.parent / f"{stem}.txt"
            if sibling_txt.exists():
                sas_rep = extract_shape_analysis_sentences(sibling_txt, algebra=algebra, timeout_seconds=10.0)
                if sas_rep.executed:
                    sas_formulas = [f.model_dump() for f in sas_rep.formulas]

        verified_goals: List[Dict[str, Any]] = []
        gv = sec_findings.get("mitre_defgoal_verification") or {}
        if isinstance(gv, dict) and isinstance(gv.get("goals"), list):
            for g in gv["goals"]:
                if isinstance(g, dict) and str(g.get("goal_sexpr") or "").strip().startswith("(defgoal"):
                    verified_goals.append(dict(g))

        role_count = len((final_ast or {}).get("roles") or []) if isinstance(final_ast, dict) else len(
            re.findall(r"\(\s*defrole\b", canonical_scm)
        )
        regime_info = classify_protocol_regimes(
            spec_text,
            title=rfc_title,
            filename=folder_name,
            algebra=algebra,
            role_count=role_count,
        )

        protocol_id = _normalize_id(rfc_id if rfc_id.lower() not in ("unknown", "unknown rfc") else folder_name)

        # Build DPO / compiler-repair pairs (real repair_log + optional compiler_mutant)
        dpo_sys = DPO_CODE_ONLY_JSON_SYSTEM_PROMPT if target_format == "json" else DPO_CODE_ONLY_SCM_SYSTEM_PROMPT
        dpo_user = (
            f"Synthesize a formally verified MITRE CPSA 4.4.9 "
            f"{'CPSAProtocolSpecification JSON ' if target_format == 'json' else ''}"
            f"specification for {rfc_id} ({rfc_title}) from the following protocol specification:\n\n{spec_text}"
        )
        dpo_prompt_msgs = [
            {"role": "system", "content": dpo_sys},
            {"role": "user", "content": dpo_user},
        ]

        dpo_pairs: List[Dict[str, Any]] = []
        seen_rej_hashes: Set[str] = set()

        for stage_key, stage_lbl in (
            ("stage5_preflight_gate", "stage5_roletran"),
            ("stage6_cpsa4_solver", "stage6_cpsa4"),
        ):
            for att in (traj.get(stage_key) or {}).get("repair_attempts") or []:
                if att.get("crypto_regression_rejected"):
                    continue
                diag = _clean_compiler_diagnostic(
                    att.get("parsed_diagnostic") or att.get("raw_stderr"),
                    fallback="Compiler verification failure",
                )
                err_cat = classify_compiler_error(diag, stage=stage_lbl)
                if isinstance(att.get("rejected_ast"), dict) and isinstance(final_ast, dict):
                    reg = audit_ast_dict_crypto_regression(att["rejected_ast"], final_ast, compiler_diagnostic=diag)
                    if not reg.passed:
                        continue

                if target_format == "json":
                    rej_json = _serialize_protocol_ast_json(
                        att.get("rejected_ast"),
                        validate=True,
                        rfc_title=rfc_title,
                        protocol_name=proto_name,
                        for_dpo=True,
                    )
                    if not rej_json or not target_json_dpo:
                        continue
                    c_hash = compute_functional_body_sha256(target_json_dpo, "json")
                    r_hash = compute_functional_body_sha256(rej_json, "json")
                    if not c_hash or not r_hash or c_hash == r_hash or r_hash in seen_rej_hashes:
                        continue
                    seen_rej_hashes.add(r_hash)
                    dpo_pairs.append(
                        {
                            "protocol_id": protocol_id,
                            "rfc_id": rfc_id,
                            "protocol_name": proto_name,
                            "folder_name": folder_name,
                            "algebra": algebra,
                            "target_format": "json",
                            "regime": regime_info["primary_regime"],
                            "source": "trajectory_run",
                            "stage": stage_lbl,
                            "attempt_number": int(att.get("attempt_number", 1)),
                            "pair_source": "repair_log",
                            "mutation_type": None,
                            "compiler_diagnostic": diag,
                            "error_category": err_cat,
                            "prompt_messages": dpo_prompt_msgs,
                            "prompt": dpo_prompt_msgs,
                            "chosen": list(dpo_prompt_msgs) + [{"role": "assistant", "content": target_json_dpo}],
                            "rejected": list(dpo_prompt_msgs) + [{"role": "assistant", "content": rej_json}],
                            "chosen_response": target_json_dpo,
                            "rejected_response": rej_json,
                            "is_dh": algebra == "diffie-hellman",
                            "chosen_body_sha256": c_hash,
                            "rejected_body_sha256": r_hash,
                            "herald_identical": True,
                            "comment_delta_chars": 0,
                            "code_diff_lines": 1,
                            "think_chosen_bias": 0,
                            "cpsa4pp_canonicalized": False,
                            "cpsa4diff_verified": False,
                        }
                    )
                else:
                    raw_rej = att.get("rejected_scm") or ""
                    if not raw_rej.strip():
                        continue
                    c_dpo, r_dpo, pm = _normalize_dpo_scm_pair(
                        canonical_scm,
                        raw_rej,
                        rfc_title=rfc_title,
                        protocol_name=proto_name,
                        compiler_diagnostic=diag,
                    )
                    if not c_dpo or not r_dpo:
                        continue
                    c_hash = compute_functional_body_sha256(c_dpo, "scm")
                    r_hash = compute_functional_body_sha256(r_dpo, "scm")
                    if not c_hash or not r_hash or c_hash == r_hash or r_hash in seen_rej_hashes:
                        continue
                    has_diff, _ = verify_dpo_structural_diff(r_dpo, c_dpo)
                    if not has_diff:
                        continue
                    seen_rej_hashes.add(r_hash)
                    dpo_pairs.append(
                        {
                            "protocol_id": protocol_id,
                            "rfc_id": rfc_id,
                            "protocol_name": proto_name,
                            "folder_name": folder_name,
                            "algebra": algebra,
                            "target_format": "scm",
                            "regime": regime_info["primary_regime"],
                            "source": "trajectory_run",
                            "stage": stage_lbl,
                            "attempt_number": int(att.get("attempt_number", 1)),
                            "pair_source": "repair_log",
                            "mutation_type": None,
                            "compiler_diagnostic": diag,
                            "error_category": err_cat,
                            "prompt_messages": dpo_prompt_msgs,
                            "prompt": dpo_prompt_msgs,
                            "chosen": list(dpo_prompt_msgs) + [{"role": "assistant", "content": c_dpo}],
                            "rejected": list(dpo_prompt_msgs) + [{"role": "assistant", "content": r_dpo}],
                            "chosen_response": c_dpo,
                            "rejected_response": r_dpo,
                            "is_dh": bool(pm["is_dh"]),
                            "chosen_body_sha256": c_hash,
                            "rejected_body_sha256": r_hash,
                            "herald_identical": bool(pm["herald_identical"]),
                            "comment_delta_chars": int(pm["comment_delta_chars"]),
                            "code_diff_lines": int(pm["code_diff_lines"]),
                            "think_chosen_bias": 0,
                            "cpsa4pp_canonicalized": bool(pm.get("cpsa4pp_canonicalized", False)),
                            "cpsa4diff_verified": True,
                        }
                    )

        if include_mutant_dpo and max_mutants_per_protocol > 0:
            mut_chosen_base = (
                target_json_dpo
                if target_format == "json"
                else _strip_all_scm_comments(canonical_scm).strip()
            )
            mut_pairs = generate_compiler_verified_mutant_dpo_pairs(
                prompt_messages=dpo_prompt_msgs,
                chosen_target=mut_chosen_base,
                target_format=target_format,
                chosen_ast=json.loads(target_json_dpo) if (target_format == "json" and target_json_dpo) else None,
                max_mutants=max_mutants_per_protocol,
                existing_rejected_hashes=seen_rej_hashes,
            )
            for mp in mut_pairs:
                seen_rej_hashes.add(mp.rejected_body_sha256)
                d = mp.model_dump()
                d.update(
                    {
                        "protocol_id": protocol_id,
                        "rfc_id": rfc_id,
                        "protocol_name": proto_name,
                        "folder_name": folder_name,
                        "algebra": algebra,
                        "target_format": target_format,
                        "regime": regime_info["primary_regime"],
                        "source": "trajectory_run",
                        "prompt": dpo_prompt_msgs,
                        "chosen": list(dpo_prompt_msgs) + [{"role": "assistant", "content": mp.chosen_response}],
                        "rejected": list(dpo_prompt_msgs) + [{"role": "assistant", "content": mp.rejected_response}],
                        "cpsa4pp_canonicalized": (target_format == "scm" and pp_ok),
                        "cpsa4diff_verified": (target_format == "scm"),
                    }
                )
                dpo_pairs.append(d)

        units.append(
            {
                "protocol_id": protocol_id,
                "rfc_id": rfc_id,
                "title": rfc_title,
                "protocol_name": proto_name,
                "folder_name": folder_name,
                "algebra": algebra,
                "source": "trajectory_run",
                "quality_tier": tier,
                "regime": regime_info["primary_regime"],
                "matched_regimes": regime_info["matched_regimes"],
                "spec_text": spec_text,
                "canonical_scm": canonical_scm,
                "target_payload": target_json_str if target_format == "json" else canonical_scm,
                "shapes_analysis": shapes_analysis,
                "realized_shapes_count": int(shapes_analysis.get("total_realized_shapes", 0) or 0),
                "security_findings": sec_findings,
                "sas_formulas": sas_formulas,
                "verified_goals": verified_goals,
                "dpo_pairs": dpo_pairs,
            }
        )

    return units, skipped_defective


def _assign_cluster_three_way_splits(
    units: List[Dict[str, Any]],
    *,
    val_ratio: float,
    test_ratio: float,
    seed: int,
) -> Tuple[List[str], List[str], Dict[str, Any]]:
    """Clusters `units` via `split_hygiene.cluster_protocol_records` and assigns every whole
    cluster strictly to ONE of `'train'`, `'val'`, or `'test'` with zero cross-split leakage.
    """
    n = len(units)
    if n == 0:
        return [], [], {"total_clusters": 0, "near_duplicate_pairs_count": 0}

    proxies: List[Dict[str, Any]] = []
    for idx, u in enumerate(units):
        proxies.append(
            {
                "_unit_idx": idx,
                "run_id": u["protocol_id"],
                "rfc_id": u["rfc_id"],
                "rfc_title": u["title"],
                "protocol_name": u["protocol_name"],
                "folder_name": u["folder_name"],
                "algebra": u["algebra"],
                "messages": [{"role": "user", "content": u["spec_text"]}],
            }
        )

    clustering = cluster_protocol_records(
        records=proxies,
        group_multi_section=True,
        group_families=False,
    )
    clusters: List[List[int]] = clustering["clusters"]
    unit_cluster_id: List[str] = [""] * n
    unit_to_cid: Dict[int, int] = {}
    for cid, members in enumerate(clusters):
        c_label = f"cluster_{cid:04d}"
        for u_idx in members:
            unit_cluster_id[u_idx] = c_label
            unit_to_cid[u_idx] = cid

    holdout_ratio = float(val_ratio) + float(test_ratio)
    cid_to_split: Dict[int, str] = {cid: "train" for cid in range(len(clusters))}

    if holdout_ratio > 0.0 and len(clusters) >= 2:
        stage1 = split_sft_and_dpo_zero_leakage(
            sft_records=proxies,
            dpo_records=[],
            val_ratio=holdout_ratio,
            seed=seed,
            group_families=False,
        )
        holdout_proxies = stage1["sft_val"]
        holdout_cids = sorted({unit_to_cid[p["_unit_idx"]] for p in holdout_proxies})

        if val_ratio > 0.0 and test_ratio > 0.0:
            # Ensure at least 2 holdout clusters whenever total clusters >= 3 so both val and test are non-empty
            if len(holdout_cids) < 2 and len(clusters) >= 3:
                train_cids = [c for c in range(len(clusters)) if c not in set(holdout_cids)]
                rng = random.Random(seed + 17)
                rng.shuffle(train_cids)
                train_cids.sort(key=lambda c: len(clusters[c]))
                if len(train_cids) >= 2:
                    extra_cid = train_cids[0]
                    holdout_cids.append(extra_cid)
                    for u_idx in clusters[extra_cid]:
                        holdout_proxies.append(proxies[u_idx])

            if len(holdout_cids) >= 2:
                rel_test_ratio = min(0.95, max(0.05, test_ratio / holdout_ratio))
                stage2 = split_sft_and_dpo_zero_leakage(
                    sft_records=holdout_proxies,
                    dpo_records=[],
                    val_ratio=rel_test_ratio,
                    seed=seed + 1,
                    group_families=False,
                )
                test_cids = {unit_to_cid[p["_unit_idx"]] for p in stage2["sft_val"]}
                for cid in holdout_cids:
                    cid_to_split[cid] = "test" if cid in test_cids else "val"
            else:
                for cid in holdout_cids:
                    cid_to_split[cid] = "val"
        elif val_ratio > 0.0:
            for cid in holdout_cids:
                cid_to_split[cid] = "val"
        else:
            for cid in holdout_cids:
                cid_to_split[cid] = "test"

    unit_split = [cid_to_split[unit_to_cid[i]] for i in range(n)]
    meta = {
        "total_clusters": len(clusters),
        "near_duplicate_pairs_count": len(clustering.get("near_duplicate_pairs") or []),
        "cluster_splits": {f"cluster_{cid:04d}": sp for cid, sp in cid_to_split.items()},
    }
    return unit_cluster_id, unit_split, meta


def _build_defgoal_tasks_for_unit(
    unit: Dict[str, Any],
    *,
    cluster_id: str,
    split: str,
    max_goals_per_protocol: int = 4,
) -> List[Dict[str, Any]]:
    """Builds compiler-grounded Task 4 (`defgoal_synthesis`) SFT records from verified MITRE
    `cpsa4goalsat` goals and `cpsa4sas` coherent-logic formulas, strictly stripping any existing
    `(defgoal ...)` forms from the input `.scm` prompt to guarantee zero answer leakage."""
    scm_without_goals = _strip_defgoals_from_scm(unit["canonical_scm"])
    if not scm_without_goals:
        return []

    candidate_goals: List[Dict[str, Any]] = []
    # Priority 1: satisfied verified goals from cpsa4goalsat (trajectory or MITRE native)
    raw_verified = list(unit.get("verified_goals") or [])
    raw_verified.sort(key=lambda g: (0 if g.get("satisfied") else 1, int(g.get("goal_index", 0) or 0)))
    for g in raw_verified:
        sexpr = str(g.get("goal_sexpr") or "").strip()
        if not sexpr.startswith("(defgoal"):
            continue
        desc = str(g.get("target_description") or "").strip()
        if not desc:
            kind = str(g.get("goal_kind") or "security property").replace("_", " ")
            pov = str(g.get("pov_role") or "principal")
            desc = f"Formalize the {kind} requirement from the point of view of role '{pov}'."
        candidate_goals.append(
            {
                "requirement": desc,
                "goal_sexpr": sexpr,
                "goal_kind": str(g.get("goal_kind") or "custom"),
                "goal_verdict": str(g.get("verdict") or ("SATISFIED" if g.get("satisfied") else "COUNTEREXAMPLE_FOUND")),
                "goal_source": str(g.get("source") or "goalsat_verified"),
            }
        )

    # Priority 2: MITRE `cpsa4sas` mathematically proved Shape Analysis Sentences (`(defgoal ...)`)
    for sf in unit.get("sas_formulas") or []:
        sexpr = str(sf.get("goal_sexpr") or "").strip()
        if not sexpr.startswith("(defgoal"):
            continue
        summary = str(sf.get("summary") or "Formalize the Shape Analysis Sentence security property.").strip()
        candidate_goals.append(
            {
                "requirement": summary,
                "goal_sexpr": sexpr,
                "goal_kind": str(sf.get("conclusion_kind") or "sas"),
                "goal_verdict": "PROVED_BY_CPSA4SAS",
                "goal_source": "cpsa4sas_formula",
            }
        )

    records: List[Dict[str, Any]] = []
    seen_norm: Set[str] = set()
    spec_excerpt = unit["spec_text"][:2500]
    for g in candidate_goals:
        if len(records) >= max_goals_per_protocol:
            break
        canon_goal, g_ok = canonicalize_cpsa_scm(g["goal_sexpr"], preserve_header_banner=False)
        goal_target = canon_goal.strip() if g_ok else g["goal_sexpr"].strip()
        norm_key = re.sub(r"\s+", " ", goal_target)
        if norm_key in seen_norm:
            continue
        seen_norm.add(norm_key)

        user_prompt = (
            f"Protocol: {unit['title']} ({unit['protocol_name']}, algebra={unit['algebra']})\n\n"
            f"Security Requirement:\n{g['requirement']}\n\n"
            f"Protocol Specification Excerpt:\n{spec_excerpt}\n\n"
            f"CPSA 4.4.9 Protocol Model (.scm):\n{scm_without_goals}\n\n"
            f"Emit ONLY the exact MITRE CPSA 4.4.9 `(defgoal ...)` S-expression."
        )
        records.append(
            {
                "task_type": "defgoal_synthesis",
                "protocol_id": unit["protocol_id"],
                "rfc_id": unit["rfc_id"],
                "protocol_name": unit["protocol_name"],
                "folder_name": unit["folder_name"],
                "cluster_id": cluster_id,
                "split": split,
                "regime": unit["regime"],
                "matched_regimes": list(unit["matched_regimes"]),
                "algebra": unit["algebra"],
                "source": unit["source"],
                "target_format": "scm",
                "goal_kind": g["goal_kind"],
                "goal_verdict": g["goal_verdict"],
                "goal_source": g["goal_source"],
                "is_oversampled": False,
                "messages": [
                    {"role": "system", "content": _DEFGOAL_SYNTHESIS_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                    {"role": "assistant", "content": goal_target},
                ],
            }
        )
    return records


def _oversample_hard_regimes_train_only(
    sft_records: List[Dict[str, Any]],
    *,
    seed: int,
) -> Tuple[List[Dict[str, Any]], int]:
    """Oversamples underrepresented hard regimes on the `train` split ONLY (NEVER touches `val`/`test`)."""
    train_indices_by_regime: Dict[str, List[int]] = defaultdict(list)
    for idx, rec in enumerate(sft_records):
        if rec.get("split") == "train":
            train_indices_by_regime[str(rec.get("regime") or "basic_two_party")].append(idx)

    if not train_indices_by_regime:
        return sft_records, 0

    max_regime_count = max(len(v) for v in train_indices_by_regime.values())
    basic_count = len(train_indices_by_regime.get("basic_two_party", []))
    target_floor = max(basic_count, int(0.75 * max_regime_count))

    rng = random.Random(seed + 101)
    extras: List[Dict[str, Any]] = []
    added_by_regime: Dict[str, int] = {}

    for regime in HARD_REGIMES:
        idxs = train_indices_by_regime.get(regime, [])
        if not idxs:
            continue
        current_n = len(idxs)
        # Boost underrepresented hard regimes by 1x..2x (capped at 3x total copies)
        if current_n < target_floor:
            needed = min(current_n * 2, target_floor - current_n)
        else:
            # Mild 1.5x floor boost when hard regimes are still minority vs total basic or overall
            needed = max(0, min(current_n, (basic_count - current_n)))
        if needed <= 0:
            continue

        pool = list(idxs)
        rng.shuffle(pool)
        added_here = 0
        for k in range(needed):
            src_rec = sft_records[pool[k % len(pool)]]
            dup = copy.deepcopy(src_rec)
            dup["is_oversampled"] = True
            dup["oversample_copy_index"] = (k // len(pool)) + 1
            extras.append(dup)
            added_here += 1
        added_by_regime[regime] = added_here

    if extras:
        logger.info(
            "Applied train-only hard-regime oversampling (+%d records, val/test untouched): %s",
            len(extras),
            added_by_regime,
        )
    return list(sft_records) + extras, len(extras)


def _verify_zero_cross_split_leakage(
    sft_records: Sequence[Dict[str, Any]],
    dpo_records: Sequence[Dict[str, Any]],
    grpo_records: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Independently verifies that EVERY `cluster_id` and `protocol_id` appears in at most ONE split
    across ALL 4 SFT tasks, DPO pairs, and GRPO prompts, and that no val/test record is oversampled."""
    cluster_to_splits: Dict[str, Set[str]] = defaultdict(set)
    protocol_to_splits: Dict[str, Set[str]] = defaultdict(set)
    non_train_oversampled = 0

    for rec in sft_records:
        sp = str(rec.get("split") or "")
        cid = str(rec.get("cluster_id") or "")
        pid = str(rec.get("protocol_id") or "")
        if cid:
            cluster_to_splits[cid].add(sp)
        if pid:
            protocol_to_splits[pid].add(sp)
        if rec.get("is_oversampled") and sp != "train":
            non_train_oversampled += 1

    for rec in list(dpo_records) + list(grpo_records):
        sp = str(rec.get("split") or "")
        cid = str(rec.get("cluster_id") or "")
        pid = str(rec.get("protocol_id") or "")
        if cid:
            cluster_to_splits[cid].add(sp)
        if pid:
            protocol_to_splits[pid].add(sp)

    leaked_clusters = sorted(cid for cid, sps in cluster_to_splits.items() if len(sps) > 1)
    leaked_protocols = sorted(pid for pid, sps in protocol_to_splits.items() if len(sps) > 1)
    return {
        "cross_split_cluster_leaks": len(leaked_clusters),
        "leaked_cluster_ids": leaked_clusters[:25],
        "cross_split_protocol_leaks": len(leaked_protocols),
        "leaked_protocol_ids": leaked_protocols[:25],
        "non_train_oversampled_count": non_train_oversampled,
    }


def _write_jsonl(path: Path, records: Sequence[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def build_multitask_training_bundle(
    target_runs: Sequence[Path],
    output_dir: Path,
    *,
    include_mitre_149: bool = True,
    mitre_examples_dir: Optional[Path] = None,
    mitre_max_examples: Optional[int] = None,
    include_mutant_dpo: bool = True,
    max_mutants_per_protocol: int = 4,
    target_format: str = "scm",
    min_quality_tier: str = "BRONZE",
    val_ratio: float = 0.1,
    test_ratio: float = 0.1,
    seed: int = 42,
    oversample_hard_regimes: bool = True,
) -> Dict[str, Any]:
    """Builds the complete 4-task compiler-grounded SFT + hardened DPO + GRPO training bundle
    with strict cluster-level leak-free `train`/`val`/`test` splitting.
    """
    start_ts = time.monotonic()
    fmt = _normalize_target_format(target_format)
    if val_ratio < 0.0 or test_ratio < 0.0 or (val_ratio + test_ratio) >= 1.0:
        raise ValueError(
            f"Invalid split ratios: val_ratio={val_ratio}, test_ratio={test_ratio} (must be >=0 and sum < 1.0)"
        )

    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    logger.info(
        "Building 4-task multitask training bundle | runs=%d | output=%s | format=%s | "
        "include_mitre_149=%s (max=%s) | include_mutant_dpo=%s | val=%.2f | test=%.2f",
        len(target_runs),
        out_dir,
        fmt,
        include_mitre_149,
        mitre_max_examples,
        include_mutant_dpo,
        val_ratio,
        test_ratio,
    )

    # 1. Ingest verified trajectory bundles
    traj_units, skipped_defective_trajs = _load_trajectory_protocol_units(
        target_runs,
        target_format=fmt,
        min_quality_tier=min_quality_tier,
        include_mutant_dpo=include_mutant_dpo,
        max_mutants_per_protocol=max_mutants_per_protocol,
    )

    # 2. Optionally ingest MITRE-149 corpus (in scm mode; MITRE-149 is native .scm)
    mitre_units: List[Dict[str, Any]] = []
    mitre_stats: Optional[Dict[str, Any]] = None
    if include_mitre_149:
        mitre_res = build_mitre_149_corpus(
            examples_dir=mitre_examples_dir,
            output_dir=None,
            max_examples=mitre_max_examples,
            include_mutants=include_mutant_dpo and fmt == "scm",
            max_mutants_per_example=max_mutants_per_protocol,
        )
        mitre_stats = {
            "total_examples": mitre_res["total_examples"],
            "compiled_ok": mitre_res["compiled_ok"],
            "compile_failed": mitre_res["compile_failed"],
            "compile_timed_out": mitre_res["compile_timed_out"],
            "feature_counts": mitre_res["feature_counts"],
            "sas_formulas_total": mitre_res["sas_formulas_total"],
            "goalsat_checked_count": mitre_res["goalsat_checked_count"],
            "mutant_pairs_count": mitre_res["mutant_pairs_count"],
            "zero_leakage_specs_count": mitre_res["zero_leakage_specs_count"],
        }
        for rec in mitre_res["records"]:
            if not rec.get("compiled_ok") or not rec.get("zero_leakage_spec") or not rec.get("canonical_scm"):
                continue
            if fmt != "scm":
                # MITRE-149 has native .scm (macros/rules/conf/auth/defgoal) without JSON-IR AST
                continue
            is_clean, _ = validate_spec_has_zero_cpsa_leakage(rec["spec_text"])
            if not is_clean:
                continue
            mitre_units.append(
                {
                    "protocol_id": rec["protocol_id"],
                    "rfc_id": rec["protocol_id"],
                    "title": rec["title"],
                    "protocol_name": Path(rec["filename"]).stem,
                    "folder_name": rec["protocol_id"],
                    "algebra": rec["algebra"],
                    "source": "mitre_149",
                    "quality_tier": "GOLD",
                    "regime": rec["regime"],
                    "matched_regimes": list(rec.get("matched_regimes") or [rec["regime"]]),
                    "spec_text": rec["spec_text"],
                    "canonical_scm": rec["canonical_scm"],
                    "target_payload": rec["canonical_scm"],
                    "shapes_analysis": rec.get("shapes_analysis") or {},
                    "realized_shapes_count": int(rec.get("realized_shapes_count", 0) or 0),
                    "security_findings": rec.get("security_findings") or {},
                    "sas_formulas": list(rec.get("sas_formulas") or []),
                    "verified_goals": list(rec.get("native_goals") or []),
                    "dpo_pairs": list(rec.get("mutant_pairs") or []),
                }
            )

    all_units = traj_units + mitre_units
    if not all_units:
        logger.warning("No eligible protocol units found across runs or MITRE-149; writing empty bundle.")

    # 3. Cluster-level leak-free 3-way split (train / val / test)
    unit_cluster_ids, unit_splits, cluster_meta = _assign_cluster_three_way_splits(
        all_units,
        val_ratio=val_ratio,
        test_ratio=test_ratio,
        seed=seed,
    )

    # 4. Assemble all 4 SFT tasks + hardened DPO pairs + GRPO prompts
    sft_records: List[Dict[str, Any]] = []
    dpo_records: List[Dict[str, Any]] = []
    grpo_records: List[Dict[str, Any]] = []
    global_dpo_dedup: Set[Tuple[str, str]] = set()
    global_grpo_seen: Set[str] = set()

    fwd_sys = _FORWARD_JSON_SYSTEM_PROMPT if fmt == "json" else _FORWARD_SCM_SYSTEM_PROMPT

    for unit, cid, sp in zip(all_units, unit_cluster_ids, unit_splits):
        pid = unit["protocol_id"]

        # Task 1: forward_formalization
        fwd_user = (
            f"Synthesize a formally verified MITRE CPSA 4.4.9 "
            f"{'CPSAProtocolSpecification JSON ' if fmt == 'json' else ''}"
            f"specification for {unit['rfc_id']} ({unit['title']}) from the following protocol specification:\n\n"
            f"{unit['spec_text']}"
        )
        sft_records.append(
            {
                "task_type": "forward_formalization",
                "protocol_id": pid,
                "rfc_id": unit["rfc_id"],
                "protocol_name": unit["protocol_name"],
                "folder_name": unit["folder_name"],
                "cluster_id": cid,
                "split": sp,
                "regime": unit["regime"],
                "matched_regimes": list(unit["matched_regimes"]),
                "algebra": unit["algebra"],
                "source": unit["source"],
                "target_format": fmt,
                "is_oversampled": False,
                "messages": [
                    {"role": "system", "content": fwd_sys},
                    {"role": "user", "content": fwd_user},
                    {"role": "assistant", "content": unit["target_payload"]},
                ],
            }
        )

        # Task 2: compiler_repair (from BOTH repair_log AND compiler_mutant DPO pairs) + DPO collection
        for pair in unit.get("dpo_pairs") or []:
            rej_hash = str(pair.get("rejected_body_sha256") or "")
            dedup_key = (pid, rej_hash)
            if rej_hash and dedup_key in global_dpo_dedup:
                continue
            if rej_hash:
                global_dpo_dedup.add(dedup_key)

            enriched_dpo = dict(pair)
            enriched_dpo["protocol_id"] = pid
            enriched_dpo["cluster_id"] = cid
            enriched_dpo["split"] = sp
            enriched_dpo["regime"] = unit["regime"]
            enriched_dpo["matched_regimes"] = list(unit["matched_regimes"])
            if "prompt" not in enriched_dpo:
                enriched_dpo["prompt"] = list(enriched_dpo.get("prompt_messages") or [])
            dpo_records.append(enriched_dpo)

            # Task 2: compiler_repair SFT record
            broken_code = str(pair.get("rejected_response") or "").strip()
            fixed_code = str(pair.get("chosen_response") or "").strip()
            diag = str(pair.get("compiler_diagnostic") or "MITRE CPSA verification error").strip()
            stage_lbl = str(pair.get("stage") or "stage6_cpsa4")
            if broken_code and fixed_code and broken_code != fixed_code:
                repair_user = (
                    f"Protocol: {unit['title']} ({unit['protocol_name']}, algebra={unit['algebra']})\n"
                    f"Verification Stage: {stage_lbl}\n"
                    f"Exact MITRE Compiler/Solver Error:\n{diag}\n\n"
                    f"Broken CPSA 4.4.9 Specification:\n{broken_code}\n\n"
                    f"Return ONLY the minimally repaired, formally verifiable specification."
                )
                sft_records.append(
                    {
                        "task_type": "compiler_repair",
                        "protocol_id": pid,
                        "rfc_id": unit["rfc_id"],
                        "protocol_name": unit["protocol_name"],
                        "folder_name": unit["folder_name"],
                        "cluster_id": cid,
                        "split": sp,
                        "regime": unit["regime"],
                        "matched_regimes": list(unit["matched_regimes"]),
                        "algebra": unit["algebra"],
                        "source": unit["source"],
                        "target_format": fmt,
                        "repair_source": str(pair.get("pair_source") or "repair_log"),
                        "error_category": str(pair.get("error_category") or "other"),
                        "mutation_type": pair.get("mutation_type"),
                        "stage": stage_lbl,
                        "is_oversampled": False,
                        "messages": [
                            {"role": "system", "content": _COMPILER_REPAIR_SYSTEM_PROMPT},
                            {"role": "user", "content": repair_user},
                            {"role": "assistant", "content": fixed_code},
                        ],
                    }
                )

        # Task 3: semantic_sas_audit (strictly grounded in real cpsa4/cpsa4shapes/cpsa4sas/cpsa4goalsat)
        if unit["canonical_scm"] and (
            unit.get("shapes_analysis") or unit.get("sas_formulas") or unit.get("security_findings")
        ):
            audit_user = (
                f"Perform a formal MITRE CPSA 4.4.9 security and Shape Analysis Sentence (SAS) audit "
                f"for the following protocol specification:\n\n{unit['canonical_scm']}"
            )
            audit_resp = _format_grounded_sas_audit_response(unit)
            sft_records.append(
                {
                    "task_type": "semantic_sas_audit",
                    "protocol_id": pid,
                    "rfc_id": unit["rfc_id"],
                    "protocol_name": unit["protocol_name"],
                    "folder_name": unit["folder_name"],
                    "cluster_id": cid,
                    "split": sp,
                    "regime": unit["regime"],
                    "matched_regimes": list(unit["matched_regimes"]),
                    "algebra": unit["algebra"],
                    "source": unit["source"],
                    "target_format": "scm",
                    "is_oversampled": False,
                    "messages": [
                        {"role": "system", "content": _SEMANTIC_SAS_AUDIT_SYSTEM_PROMPT},
                        {"role": "user", "content": audit_user},
                        {"role": "assistant", "content": audit_resp},
                    ],
                }
            )

        # Task 4: defgoal_synthesis (from verified cpsa4goalsat + cpsa4sas formulas)
        defgoal_recs = _build_defgoal_tasks_for_unit(
            unit,
            cluster_id=cid,
            split=sp,
            max_goals_per_protocol=4,
        )
        sft_records.extend(defgoal_recs)

        # GRPO prompt entry (deduplicated per protocol_id)
        if pid not in global_grpo_seen:
            global_grpo_seen.add(pid)
            ref_tokens = _extract_reference_tokens(unit["spec_text"], unit["canonical_scm"])
            grpo_records.append(
                {
                    "protocol_id": pid,
                    "rfc_id": unit["rfc_id"],
                    "protocol_name": unit["protocol_name"],
                    "cluster_id": cid,
                    "split": sp,
                    "regime": unit["regime"],
                    "matched_regimes": list(unit["matched_regimes"]),
                    "algebra": unit["algebra"],
                    "source": unit["source"],
                    "prompt": [
                        {"role": "system", "content": fwd_sys},
                        {"role": "user", "content": fwd_user},
                    ],
                    "spec_text": unit["spec_text"],
                    "reference_tokens": ref_tokens,
                }
            )

    # 5. Optional train-only hard-regime oversampling (NEVER oversample val or test!)
    oversampled_added = 0
    if oversample_hard_regimes and sft_records:
        sft_records, oversampled_added = _oversample_hard_regimes_train_only(sft_records, seed=seed)

    # 6. Independent leakage audit & DPO anti-cheating audit
    leak_check = _verify_zero_cross_split_leakage(sft_records, dpo_records, grpo_records)

    # Cross-check forward_formalization splits with split_hygiene.audit_dataset_hygiene
    fwd_train = [
        r for r in sft_records
        if r["task_type"] == "forward_formalization" and r["split"] == "train" and not r.get("is_oversampled")
    ]
    fwd_holdout = [
        r for r in sft_records
        if r["task_type"] == "forward_formalization" and r["split"] in ("val", "test")
    ]
    dpo_train_only = [r for r in dpo_records if r.get("split") == "train"]
    dpo_holdout_only = [r for r in dpo_records if r.get("split") in ("val", "test")]
    hygiene_split_audit = audit_dataset_hygiene(
        sft_records=fwd_train,
        dpo_records=dpo_train_only,
        val_sft_records=fwd_holdout if fwd_holdout else None,
        val_dpo_records=dpo_holdout_only if fwd_holdout else None,
        target_format=fmt,
    )

    dpo_audit = build_dpo_audit_report(dpo_records, target_format=fmt)

    leakage_free = (
        leak_check["cross_split_cluster_leaks"] == 0
        and leak_check["cross_split_protocol_leaks"] == 0
        and leak_check["non_train_oversampled_count"] == 0
        and (hygiene_split_audit.get("leakage_free") is not False)
    )
    overall_audit_passed = bool(dpo_audit["audit_passed"]) and leakage_free

    # Summary statistics
    task_counts_counter = Counter(r["task_type"] for r in sft_records)
    task_counts = {t: int(task_counts_counter.get(t, 0)) for t in TASK_TYPES}

    proto_regime_counts = Counter(u["regime"] for u in all_units)
    sft_regime_counts = Counter(r["regime"] for r in sft_records)
    regime_distribution = {
        "protocols": {r: int(proto_regime_counts.get(r, 0)) for r in CRYPTO_REGIMES},
        "sft_records": {r: int(sft_regime_counts.get(r, 0)) for r in CRYPTO_REGIMES},
    }

    def _count_splits(recs: Sequence[Dict[str, Any]]) -> Dict[str, int]:
        c = Counter(str(r.get("split") or "train") for r in recs)
        return {"train": int(c.get("train", 0)), "val": int(c.get("val", 0)), "test": int(c.get("test", 0))}

    proto_split_counts = Counter(unit_splits)
    split_counts = {
        "protocols": {
            "train": int(proto_split_counts.get("train", 0)),
            "val": int(proto_split_counts.get("val", 0)),
            "test": int(proto_split_counts.get("test", 0)),
        },
        "sft": _count_splits(sft_records),
        "dpo": _count_splits(dpo_records),
        "grpo": _count_splits(grpo_records),
    }

    # 7. Write all output artifacts
    sft_path = out_dir / "sft_multitask.jsonl"
    dpo_path = out_dir / "dpo_pairs.jsonl"
    grpo_path = out_dir / "grpo_prompts.jsonl"
    audit_path = out_dir / "multitask_audit_report.json"

    _write_jsonl(sft_path, sft_records)
    _write_jsonl(dpo_path, dpo_records)
    _write_jsonl(grpo_path, grpo_records)

    elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)

    report: Dict[str, Any] = {
        "target_format": fmt,
        "min_quality_tier": min_quality_tier,
        "seed": seed,
        "val_ratio": val_ratio,
        "test_ratio": test_ratio,
        "oversample_hard_regimes": oversample_hard_regimes,
        "total_protocols": len(all_units),
        "trajectory_protocols_count": len(traj_units),
        "skipped_defective_trajectories": skipped_defective_trajs,
        "mitre_149_protocols_count": len(mitre_units),
        "total_clusters": cluster_meta["total_clusters"],
        "task_counts": task_counts,
        "sft_total_count": len(sft_records),
        "sft_oversampled_added_count": oversampled_added,
        "dpo_total_count": len(dpo_records),
        "grpo_prompts_count": len(grpo_records),
        "regime_distribution": regime_distribution,
        "split_counts": split_counts,
        "cross_split_cluster_leaks": leak_check["cross_split_cluster_leaks"],
        "cross_split_protocol_leaks": leak_check["cross_split_protocol_leaks"],
        "non_train_oversampled_count": leak_check["non_train_oversampled_count"],
        "leakage_free": leakage_free,
        "split_hygiene_cross_leakage": hygiene_split_audit.get("cross_split_leakage"),
        "dpo_audit": dpo_audit,
        "audit_passed": overall_audit_passed,
        "mitre_149_stats": mitre_stats,
        "artifact_paths": {
            "sft_multitask_jsonl": str(sft_path),
            "dpo_pairs_jsonl": str(dpo_path),
            "grpo_prompts_jsonl": str(grpo_path),
            "multitask_audit_report_json": str(audit_path),
        },
        "elapsed_ms": elapsed_ms,
    }

    audit_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    logger.info(
        "Built multitask bundle in %.1f ms | protocols=%d (traj=%d, mitre149=%d) | "
        "sft=%d %s (+%d oversampled) | dpo=%d (audit_passed=%s) | grpo=%d | "
        "cross_split_cluster_leaks=%d | leakage_free=%s",
        elapsed_ms,
        len(all_units),
        len(traj_units),
        len(mitre_units),
        len(sft_records),
        task_counts,
        oversampled_added,
        len(dpo_records),
        dpo_audit["audit_passed"],
        len(grpo_records),
        leak_check["cross_split_cluster_leaks"],
        leakage_free,
    )
    return report
