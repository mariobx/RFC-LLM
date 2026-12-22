"""Programmatic Trajectory & Formal Verification Metadata Exporter.

Parses MITRE CPSA 4.4.9 solver outputs (`<stem>.txt` and `<stem>_shapes.txt`),
computes deterministic quality tiers (`GOLD`, `SILVER`, `BRONZE`, `REJECTED`),
prepends structured MoE router conditioning headers to `.scm` files, and writes
the separated `<stem>_trajectory.json` artifact for ROCm Megatron-LM post-training.
"""

import datetime as dt
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from rfc_llm.intermediate_representation.protocol_syntax_tree import CPSAProtocolSpecification
from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.system_config import SYSTEM_CONFIG

logger = get_pipeline_logger("trajectory_exporter")


def split_top_level_sexprs(content: str) -> List[str]:
    """Splits a CPSA Scheme/text file into top-level balanced S-expressions."""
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


def _extract_int_clause(sexpr: str, keyword: str) -> Optional[int]:
    match = re.search(rf"\(\s*{re.escape(keyword)}\s+(\d+)\s*\)", sexpr)
    return int(match.group(1)) if match else None


def _has_flag_clause(sexpr: str, keyword: str) -> bool:
    return bool(re.search(rf"\(\s*{re.escape(keyword)}\s*\)", sexpr))


def _extract_clause_block(sexpr: str, keyword: str) -> Optional[str]:
    """Extracts a complete balanced sub-expression starting with `(<keyword>`."""
    pattern = re.compile(rf"\(\s*{re.escape(keyword)}\b")
    match = pattern.search(sexpr)
    if not match:
        return None
    sub = sexpr[match.start() :]
    blocks = split_top_level_sexprs(sub)
    return blocks[0] if blocks else None


def _extract_root_deflisteners(sexpr: str) -> List[str]:
    """Extracts all listener terms from a root preskeleton if `(deflistener ...)` clauses are present outside `(operation ...)`."""
    op_block = _extract_clause_block(sexpr, "operation")
    cleaned = sexpr.replace(op_block, "") if op_block else sexpr
    stripped = cleaned.strip()
    inner_body = (
        stripped[1:-1]
        if (stripped.startswith("(") and stripped.endswith(")"))
        else stripped
    )
    terms: List[str] = []
    for sub in split_top_level_sexprs(inner_body):
        if re.match(r"^\(\s*deflistener\b", sub):
            inner = re.sub(r"^\(\s*deflistener\s+", "", sub[:-1]).strip()
            if inner:
                terms.append(inner)
    return terms


def _extract_skeleton_assumptions(sexpr: str) -> Dict[str, List[str]]:
    """Extracts active CPSA cryptographic assumptions (`non-orig`, `uniq-orig`, `uniq-gen`, `conf`, `auth`) from a root skeleton."""
    op_block = _extract_clause_block(sexpr, "operation")
    cleaned = sexpr.replace(op_block, "") if op_block else sexpr
    stripped = cleaned.strip()
    inner_body = (
        stripped[1:-1]
        if (stripped.startswith("(") and stripped.endswith(")"))
        else stripped
    )
    assumptions: Dict[str, List[str]] = {
        "non_orig": [],
        "pen_non_orig": [],
        "uniq_orig": [],
        "uniq_gen": [],
        "conf": [],
        "auth": [],
    }
    clause_map = {
        "non-orig": "non_orig",
        "pen-non-orig": "pen_non_orig",
        "uniq-orig": "uniq_orig",
        "uniq-gen": "uniq_gen",
        "conf": "conf",
        "auth": "auth",
    }
    for sub in split_top_level_sexprs(inner_body):
        for kw, key in clause_map.items():
            if re.match(rf"^\(\s*{re.escape(kw)}\b", sub):
                inner = re.sub(rf"^\(\s*{re.escape(kw)}\s+", "", sub[:-1]).strip()
                if inner:
                    for item in split_top_level_sexprs(inner) or [inner]:
                        tok = item.strip()
                        if tok and tok not in assumptions[key]:
                            assumptions[key].append(tok)
                break
    return assumptions


def _extract_root_deflistener(sexpr: str) -> Optional[str]:
    """Extracts the first listener term from a root preskeleton if `(deflistener ...)` is present outside `(operation ...)`."""
    terms = _extract_root_deflisteners(sexpr)
    return terms[0] if terms else None


def _extract_skeleton_vars_sorts(sexpr: str) -> Dict[str, str]:
    """Extracts a mapping from skeleton variable name to CPSA sort from `(vars ...)`."""
    vb = _extract_clause_block(sexpr, "vars")
    if not vb:
        return {}
    s = vb.strip()
    inner = re.sub(r"^\(\s*vars\b", "", s[:-1]).strip()
    sorts: Dict[str, str] = {}
    for decl in split_top_level_sexprs(inner):
        toks = decl[1:-1].split()
        if len(toks) >= 2:
            sort_name = toks[-1]
            for v in toks[:-1]:
                sorts[v] = sort_name
    return sorts


def _extract_defstrands(sexpr: str) -> List[Dict[str, Any]]:
    """Extracts all `(defstrand <role> <height> (<role_var> <skel_term>)*)` instances from a skeleton block."""
    # Exclude any `(defstrand ...)` inside `(operation ...)`
    op_block = _extract_clause_block(sexpr, "operation")
    cleaned = sexpr.replace(op_block, "") if op_block else sexpr
    stripped = cleaned.strip()
    inner_body = (
        stripped[1:-1]
        if (stripped.startswith("(") and stripped.endswith(")"))
        else stripped
    )
    strands: List[Dict[str, Any]] = []
    for sub in split_top_level_sexprs(inner_body):
        match = re.match(r"^\(\s*defstrand(?:max)?\s+([^\s\(\)]+)(?:\s+(\d+))?(.*)\)$", sub, flags=re.DOTALL)
        if not match:
            continue
        role_name = match.group(1)
        height = int(match.group(2)) if match.group(2) else None
        tail = match.group(3) or ""
        maplets: Dict[str, str] = {}
        for mp in split_top_level_sexprs(tail):
            inner = mp[1:-1].strip()
            parts = inner.split(None, 1)
            if len(parts) == 2:
                maplets[parts[0].strip()] = " ".join(parts[1].split())
        strand_entry: Dict[str, Any] = {"role": role_name, "height": height}
        if maplets:
            strand_entry["maplets"] = maplets
        strands.append(strand_entry)
    return strands


def _analyze_shape_agreement_and_reflection(
    strands: List[Dict[str, Any]],
    shape_label: Optional[int],
    vars_sorts: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Inspects multi-strand realized shapes for CPSA parameter agreement/disagreement
    (Lowe MITM / Unknown Key Share, CPSA Goals Manual §4.1) and role self-reflection.
    """
    if len(strands) < 2:
        return {
            "same_role_reflection": False,
            "disagreed_parameters": [],
            "agreed_parameters": [],
        }

    sorts_lookup = vars_sorts or {}
    pov_strand = strands[0]
    pov_role = pov_strand.get("role")
    pov_maplets: Dict[str, str] = pov_strand.get("maplets") or {}
    pov_values = set(pov_maplets.values())

    peer_strands = strands[1:]
    peer_roles = [s.get("role") for s in peer_strands if s.get("role")]
    same_role_reflection = bool(peer_roles and all(r == pov_role for r in peer_roles))

    disagreed: List[Dict[str, Any]] = []
    agreed: List[str] = []

    for ps in peer_strands:
        p_role = ps.get("role")
        # Compare parameter agreement across distinct counterparty roles (unless all strands share pov_role)
        if p_role == pov_role and not same_role_reflection:
            continue
        p_maplets: Dict[str, str] = ps.get("maplets") or {}
        for param, p_val in p_maplets.items():
            if param in pov_maplets:
                pov_val = pov_maplets[param]
                var_sort = sorts_lookup.get(pov_val) or sorts_lookup.get(p_val) or "unknown"
                if var_sort == "chan":
                    continue
                if p_val == pov_val:
                    if param not in agreed:
                        agreed.append(param)
                else:
                    disagreed.append({
                        "shape_label": shape_label,
                        "pov_role": pov_role,
                        "peer_role": p_role,
                        "parameter": param,
                        "sort": var_sort,
                        "pov_value": pov_val,
                        "peer_value": p_val,
                    })
            else:
                m = re.match(r"^([a-zA-Z0-9_]+)-\d+$", p_val)
                if m and m.group(1) in pov_values:
                    base_val = m.group(1)
                    var_sort = sorts_lookup.get(base_val) or sorts_lookup.get(p_val) or "unknown"
                    if var_sort == "chan":
                        continue
                    disagreed.append({
                        "shape_label": shape_label,
                        "pov_role": pov_role,
                        "peer_role": p_role,
                        "parameter": param,
                        "sort": var_sort,
                        "pov_value": base_val,
                        "peer_value": p_val,
                    })

    return {
        "same_role_reflection": same_role_reflection,
        "disagreed_parameters": disagreed,
        "agreed_parameters": agreed,
    }


def extract_shape_analysis_sentences(txt_path: Optional[Path]) -> List[str]:
    """Runs `cpsa4sas` on `<stem>.txt` (CPSA Primer §17, Spec Appendix C) to extract
    first-order coherent logic `(defgoal ...)` Shape Analysis Sentences for each POV.
    """
    if not txt_path or not Path(txt_path).exists():
        return []
    try:
        from rfc_llm.verification_engine.mitre_toolchain_extras import (
            extract_shape_analysis_sentences as _extract_sas_report,
        )

        report = _extract_sas_report(Path(txt_path), algebra=None)
        if not report.executed:
            logger.debug(
                "extract_shape_analysis_sentences returned 0 formulas for %s (error=%s)",
                txt_path,
                report.error,
            )
            return []
        return [f.goal_sexpr for f in report.formulas]
    except Exception as exc:
        logger.debug("extract_shape_analysis_sentences failed for %s: %s", txt_path, exc)
        return []


def _extract_comment_string(sexpr: str) -> Optional[str]:
    """Extracts the first descriptive user comment from a skeleton block."""
    for match in re.finditer(r'\(\s*comment\s+"([^"]+)"\s*\)', sexpr):
        text = match.group(1)
        if not text.startswith("Not a skeleton") and "in cohort" not in text and "empty cohort" not in text:
            return text
    return None


def _extract_goal_satisfaction(sexpr: str) -> Optional[str]:
    sat_block = _extract_clause_block(sexpr, "satisfies")
    if not sat_block:
        return None
    if re.search(r"\(\s*satisfies\s+yes\s*\)", sat_block):
        return "yes"
    if re.search(r"\(\s*no\b", sat_block):
        return "no"
    return sat_block


def analyze_exploration_txt(
    txt_path: Optional[Path],
    dead_root_labels: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """Extracts compact search telemetry, cohort operation counts, and dead-branch diagnostics from `<stem>.txt`."""
    empty_ops = {
        "encryption_tests": 0,
        "nonce_tests": 0,
        "channel_tests": 0,
        "generalizations": 0,
        "collapsed_shapes": 0,
        "added_strands": 0,
        "contractions": 0,
        "displacements": 0,
        "added_listeners": 0,
    }
    if not txt_path or not txt_path.exists():
        return {
            "source_file": txt_path.name if txt_path else None,
            "txt_file_size_bytes": 0,
            "total_explored_labels": 0,
            "dead_branch_nodes_count": 0,
            "step_limit_or_bound_hit": False,
            "state_explosion_detected": False,
            "authentication_tests_summary": empty_ops,
            "dead_preskeleton_diagnostics": [],
        }

    content = txt_path.read_text(encoding="utf-8", errors="replace")
    file_size = txt_path.stat().st_size
    labels = [int(m.group(1)) for m in re.finditer(r"\(\s*label\s+(\d+)\s*\)", content)]
    total_explored = len(labels)
    dead_count = len(re.findall(r"\(\s*dead\s*\)", content))
    limit_hit = any(
        marker in content
        for marker in (
            "Step count limited",
            "Strand count bounded",
            "Cohort limit",
            "aborted",
        )
    )

    ops_summary = dict(empty_ops)
    blocks = split_top_level_sexprs(content)
    target_roots = set(dead_root_labels) if dead_root_labels else set()
    parent_to_root: Dict[int, int] = {}
    deepest_dead_per_root: Dict[int, Dict[str, Any]] = {}

    for block in blocks:
        if not block.startswith("(defskeleton"):
            continue
        op_block = _extract_clause_block(block, "operation")
        if op_block:
            flat_op = " ".join(op_block.split())
            if "encryption-test" in flat_op:
                ops_summary["encryption_tests"] += 1
            elif "nonce-test" in flat_op:
                ops_summary["nonce_tests"] += 1
            elif "channel-test" in flat_op:
                ops_summary["channel_tests"] += 1
            elif "generalization" in flat_op:
                ops_summary["generalizations"] += 1
            elif "collapsed" in flat_op:
                ops_summary["collapsed_shapes"] += 1

            if "(added-strand" in flat_op:
                ops_summary["added_strands"] += 1
            elif "(contracted" in flat_op:
                ops_summary["contractions"] += 1
            elif "(displaced" in flat_op:
                ops_summary["displacements"] += 1
            elif "(added-listener" in flat_op:
                ops_summary["added_listeners"] += 1

        if not target_roots:
            continue
        lbl = _extract_int_clause(block, "label")
        if lbl is None:
            continue
        parent = _extract_int_clause(block, "parent")
        if parent is None:
            parent_to_root[lbl] = lbl
            root_lbl = lbl
        else:
            root_lbl = parent_to_root.get(parent, parent)
            parent_to_root[lbl] = root_lbl

        if root_lbl in target_roots:
            unrealized = _extract_clause_block(block, "unrealized")
            is_dead_node = _has_flag_clause(block, "dead") or "empty cohort" in block
            if is_dead_node or lbl == root_lbl:
                deepest_dead_per_root[root_lbl] = {
                    "root_label": root_lbl,
                    "deepest_dead_label": lbl,
                    "parent_label": parent,
                    "last_operation": " ".join(op_block.split()) if op_block else None,
                    "stuck_unrealized_nodes": " ".join(unrealized.split()) if unrealized else None,
                }

    dead_diagnostics = list(deepest_dead_per_root.values())

    return {
        "source_file": txt_path.name,
        "txt_file_size_bytes": file_size,
        "total_explored_labels": total_explored,
        "dead_branch_nodes_count": dead_count,
        "step_limit_or_bound_hit": limit_hit,
        "state_explosion_detected": total_explored > 500,
        "authentication_tests_summary": ops_summary,
        "dead_preskeleton_diagnostics": dead_diagnostics,
    }


def analyze_shapes_txt(shapes_txt_path: Optional[Path]) -> Dict[str, Any]:
    """Programmatically parses `<stem>_shapes.txt` into per-preskeleton formal verification verdicts."""
    if not shapes_txt_path or not shapes_txt_path.exists():
        return {
            "source_file": shapes_txt_path.name if shapes_txt_path else None,
            "shapes_file_size_bytes": 0,
            "total_preskeletons": 0,
            "total_realized_shapes": 0,
            "per_preskeleton_outcomes": [],
        }

    content = shapes_txt_path.read_text(encoding="utf-8", errors="replace")
    file_size = shapes_txt_path.stat().st_size
    blocks = split_top_level_sexprs(content)

    preskeleton_groups: List[Dict[str, Any]] = []
    label_to_group_idx: Dict[int, int] = {}

    for block in blocks:
        if not block.startswith("(defskeleton"):
            continue
        lbl = _extract_int_clause(block, "label")
        parent = _extract_int_clause(block, "parent")
        is_shape = _has_flag_clause(block, "shape")

        if parent is None:
            listener_terms = _extract_root_deflisteners(block)
            listener_term = listener_terms[0] if listener_terms else None
            has_listener = bool(listener_terms)
            initial_strands = _extract_defstrands(block)
            group_idx = len(preskeleton_groups)
            if lbl is not None:
                label_to_group_idx[lbl] = group_idx

            group: Dict[str, Any] = {
                "skeleton_index": group_idx,
                "root_label": lbl,
                "skeleton_type": "secrecy_listener_pov" if has_listener else "participant_pov",
                "pov_role": initial_strands[0]["role"] if initial_strands else None,
                "comment": _extract_comment_string(block),
                "has_deflistener": has_listener,
                "listener_term": listener_term,
                "listener_terms": listener_terms,
                "assumptions": _extract_skeleton_assumptions(block),
                "initial_strand_count": len(initial_strands),
                "realized_shape_labels": [],
                "realized_shapes_count": 0,
                "min_strands_in_realized_shape": 0,
                "max_strands_in_realized_shape": 0,
                "instantiated_roles_in_shape": [],
                "is_trivial_single_strand_shape": False,
                "has_self_reflection_split": False,
                "has_same_role_reflection": False,
                "disagreed_parameters": [],
                "agreed_parameters": [],
                "goal_satisfied": _extract_goal_satisfaction(block),
                "verdict": "UNREALIZED",
            }
            if is_shape:
                strands = _extract_defstrands(block)
                vars_sorts = _extract_skeleton_vars_sorts(block)
                ag = _analyze_shape_agreement_and_reflection(strands, lbl, vars_sorts)
                group["realized_shape_labels"].append(lbl)
                group["realized_shapes_count"] = 1
                group["min_strands_in_realized_shape"] = len(strands)
                group["max_strands_in_realized_shape"] = len(strands)
                group["instantiated_roles_in_shape"] = strands
                group["has_same_role_reflection"] = bool(ag["same_role_reflection"])
                group["disagreed_parameters"].extend(ag["disagreed_parameters"])
                group["agreed_parameters"] = list(ag["agreed_parameters"])
            preskeleton_groups.append(group)
        else:
            group_idx = label_to_group_idx.get(parent, len(preskeleton_groups) - 1)
            if lbl is not None and group_idx >= 0:
                label_to_group_idx[lbl] = group_idx
            if is_shape and 0 <= group_idx < len(preskeleton_groups):
                group = preskeleton_groups[group_idx]
                strands = _extract_defstrands(block)
                vars_sorts = _extract_skeleton_vars_sorts(block)
                ag = _analyze_shape_agreement_and_reflection(strands, lbl, vars_sorts)
                group["realized_shape_labels"].append(lbl)
                group["realized_shapes_count"] += 1
                if group["min_strands_in_realized_shape"] == 0 or len(strands) < group["min_strands_in_realized_shape"]:
                    group["min_strands_in_realized_shape"] = len(strands)
                if len(strands) >= group["max_strands_in_realized_shape"]:
                    group["max_strands_in_realized_shape"] = len(strands)
                    group["instantiated_roles_in_shape"] = strands
                if ag["same_role_reflection"]:
                    group["has_same_role_reflection"] = True
                for dp in ag["disagreed_parameters"]:
                    if dp not in group["disagreed_parameters"]:
                        group["disagreed_parameters"].append(dp)
                for ap in ag["agreed_parameters"]:
                    if ap not in group["agreed_parameters"]:
                        group["agreed_parameters"].append(ap)
                sat = _extract_goal_satisfaction(block)
                if sat is not None:
                    group["goal_satisfied"] = sat

    total_shapes = 0
    for group in preskeleton_groups:
        shapes_cnt = group["realized_shapes_count"]
        total_shapes += shapes_cnt
        init_strands = group.get("initial_strand_count", 1)
        min_strands = group.get("min_strands_in_realized_shape", group["max_strands_in_realized_shape"])
        max_strands = group["max_strands_in_realized_shape"]
        if group["skeleton_type"] == "participant_pov":
            if shapes_cnt == 0:
                group["verdict"] = "DEAD_HANDSHAKE"
                group["is_trivial_single_strand_shape"] = False
                group["has_self_reflection_split"] = False
            elif min_strands >= 2 and max_strands > init_strands:
                group["verdict"] = "AUTHENTICATED_MULTI_STRAND"
                group["is_trivial_single_strand_shape"] = False
                group["has_self_reflection_split"] = False
            else:
                group["verdict"] = "TRIVIAL_SINGLE_STRAND"
                group["is_trivial_single_strand_shape"] = True
                group["has_self_reflection_split"] = bool(min_strands == 1 and max_strands >= 2)
        else:
            if shapes_cnt == 0:
                group["verdict"] = "SECRECY_PROVED_UNREALIZED"
                group["is_trivial_single_strand_shape"] = False
            else:
                group["verdict"] = "SECRECY_LEAKED_SHAPE_FOUND"
                group["is_trivial_single_strand_shape"] = max_strands == 1

    return {
        "source_file": shapes_txt_path.name,
        "shapes_file_size_bytes": file_size,
        "total_preskeletons": len(preskeleton_groups),
        "total_realized_shapes": total_shapes,
        "per_preskeleton_outcomes": preskeleton_groups,
    }


def _normalize_sas_formulas_for_findings(sas_formulas: Optional[List[Any]]) -> List[str]:
    """Normalizes raw `(defgoal ...)` strings or parsed `SASFormula` dicts/models into S-expr strings."""
    if not sas_formulas:
        return []
    normalized: List[str] = []
    for item in sas_formulas:
        if isinstance(item, str):
            cleaned = item.strip()
            if cleaned:
                normalized.append(cleaned)
        elif isinstance(item, dict):
            sexpr = item.get("goal_sexpr") or item.get("formula") or item.get("summary")
            if isinstance(sexpr, str) and sexpr.strip():
                normalized.append(sexpr.strip())
            elif item:
                normalized.append(json.dumps(item, sort_keys=True))
        elif hasattr(item, "goal_sexpr"):
            sexpr = getattr(item, "goal_sexpr", None)
            if isinstance(sexpr, str) and sexpr.strip():
                normalized.append(sexpr.strip())
        elif item is not None:
            text = str(item).strip()
            if text:
                normalized.append(text)
    return normalized


def compute_security_findings(
    shapes_analysis: Dict[str, Any],
    exploration_telemetry: Optional[Dict[str, Any]] = None,
    sas_formulas: Optional[List[Any]] = None,
    auth_only_rationale: Optional[str] = None,
    goal_verification: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Produces an exhaustive, CPSA-4.4.9-manual-grounded formal security verdict report
    orthogonal to `quality_tier` (which grades translation & compilation fidelity).

    Covers all 7 formal dimensions from MITRE's CPSA Primer and Goals & Security Manual:
    1. Role Executability (`ALL_ROLES_EXECUTABLE`, `PARTIAL_DEAD_ROLES`, `NO_ROLES_EXECUTABLE`)
    2. Authentication Profile (`MUTUAL_MULTI_STRAND`, `UNILATERAL_AUTHENTICATED`,
       `CONDITIONAL_BRANCHED_AUTHENTICATION`, `UNAUTHENTICATED_OR_CLEARTEXT_EXECUTABLE`, `NON_EXECUTABLE`)
    3. Parameter Agreement / Lowe MITM (`FULL_PARAMETER_AGREEMENT`, `PRINCIPAL_DISAGREEMENT_MITM_OR_UKS`,
       `PARAMETER_DISAGREEMENT_DETECTED`, `NOT_APPLICABLE_SINGLE_STRAND`)
    4. Role Self-Reflection (`SAME_ROLE_REFLECTION_DETECTED`, `NO_REFLECTION`)
    5. Secrecy Analysis (`SECRECY_PROVED`, `SECRECY_LEAK_DETECTED`, `PARTIAL_SECRECY`, `NOT_APPLICABLE_NO_LISTENER`)
    6. Explicit `defgoal` Satisfaction (`ALL_SATISFIED`, `COUNTEREXAMPLE_FOUND`, `NO_EXPLICIT_DEFGOALS`)
    7. Coherent-Logic Shape Analysis Sentences (`cpsa4sas`) & Authentication Test Telemetry (`encryption-test`, `nonce-test`, `channel-test`).
    """
    outcomes = shapes_analysis.get("per_preskeleton_outcomes", [])
    participant_povs = [o for o in outcomes if o.get("skeleton_type") == "participant_pov"]
    listener_povs = [o for o in outcomes if o.get("skeleton_type") == "secrecy_listener_pov"]

    # 1. Role Executability
    realized_povs = [o for o in participant_povs if o.get("realized_shapes_count", 0) > 0]
    dead_povs = [o for o in participant_povs if o.get("realized_shapes_count", 0) == 0]
    if not participant_povs or not realized_povs:
        role_executability = "NO_ROLES_EXECUTABLE"
    elif dead_povs:
        role_executability = "PARTIAL_DEAD_ROLES"
    else:
        role_executability = "ALL_ROLES_EXECUTABLE"

    # 2. Authentication Profile
    def _is_strictly_multi_strand(pov: Dict[str, Any]) -> bool:
        max_s = pov.get("max_strands_in_realized_shape", 0)
        min_s = pov.get("min_strands_in_realized_shape", max_s)
        init_s = pov.get("initial_strand_count", 1)
        return bool(pov.get("realized_shapes_count", 0) > 0 and min_s >= 2 and max_s > init_s)

    strictly_multi_count = sum(1 for o in participant_povs if _is_strictly_multi_strand(o))
    any_branched_split = any(
        bool(o.get("has_self_reflection_split"))
        or (
            o.get("min_strands_in_realized_shape", o.get("max_strands_in_realized_shape", 0)) == 1
            and o.get("max_strands_in_realized_shape", 0) >= 2
        )
        for o in participant_povs
    )
    any_multi_shape = any(
        o.get("max_strands_in_realized_shape", 0) >= 2
        and o.get("max_strands_in_realized_shape", 0) > o.get("initial_strand_count", 1)
        for o in participant_povs
    )

    if role_executability == "NO_ROLES_EXECUTABLE":
        auth_profile = "NON_EXECUTABLE"
    elif any_branched_split:
        auth_profile = "CONDITIONAL_BRANCHED_AUTHENTICATION"
    elif participant_povs and strictly_multi_count == len(participant_povs):
        auth_profile = "MUTUAL_MULTI_STRAND"
    elif strictly_multi_count >= 1:
        auth_profile = "UNILATERAL_AUTHENTICATED"
    else:
        auth_profile = "UNAUTHENTICATED_OR_CLEARTEXT_EXECUTABLE"

    # 3. Parameter Agreement / Lowe MITM / Malleable Parameter Detection
    all_disagreements: List[Dict[str, Any]] = []
    for o in participant_povs:
        for dp in o.get("disagreed_parameters") or []:
            if dp not in all_disagreements:
                all_disagreements.append(dp)

    if not any_multi_shape:
        param_agreement_status = "NOT_APPLICABLE_SINGLE_STRAND"
    elif not all_disagreements:
        param_agreement_status = "FULL_PARAMETER_AGREEMENT"
    elif any(d.get("sort") in ("name", "akey") for d in all_disagreements):
        param_agreement_status = "PRINCIPAL_DISAGREEMENT_MITM_OR_UKS"
    else:
        param_agreement_status = "PARAMETER_DISAGREEMENT_DETECTED"

    # 4. Same-Role Reflection
    any_same_role_refl = any(bool(o.get("has_same_role_reflection")) for o in participant_povs)
    reflection_status = "SAME_ROLE_REFLECTION_DETECTED" if any_same_role_refl else "NO_REFLECTION"

    # 5. Secrecy Analysis, Non-Vacuity Enforcement & Trustworthiness Triage
    realized_pov_roles = {
        str(o.get("pov_role"))
        for o in realized_povs
        if o.get("pov_role")
    }
    protected_secrets: List[str] = []
    vacuous_secrets: List[str] = []
    leaked_secrets: List[str] = []
    secrecy_proof_details: List[Dict[str, Any]] = []
    for l_pov in listener_povs:
        terms = l_pov.get("listener_terms") or (
            [l_pov["listener_term"]]
            if l_pov.get("listener_term")
            else [f"listener_label_{l_pov.get('root_label')}"]
        )
        assumptions = l_pov.get("assumptions") or {}
        non_orig_list = (assumptions.get("non_orig") or []) + (assumptions.get("pen_non_orig") or [])
        conf_list = assumptions.get("conf") or []
        shapes_cnt = int(l_pov.get("realized_shapes_count", 0))
        max_s = int(l_pov.get("max_strands_in_realized_shape", 0) or 0)
        leak_labels = list(l_pov.get("realized_shape_labels") or [])
        pov_role = l_pov.get("pov_role")

        if shapes_cnt == 0:
            # Strict non-vacuity: a 0-shape listener proof is ONLY valid if its base participant POV
            # realized at least 1 honest execution shape; otherwise the secrecy proof is vacuous!
            base_pov_realized = (
                (str(pov_role) in realized_pov_roles)
                if (pov_role and realized_pov_roles)
                else bool(realized_povs)
            )
            if not base_pov_realized:
                verdict = "VACUOUS"
                confidence = "VACUOUS_DEAD_POV"
                triage_reason = (
                    f"Listener returned 0 shapes vacuously because base participant POV "
                    f"('{pov_role or 'unknown'}') realized 0 shapes (dead handshake)."
                )
                for term in terms:
                    if term not in vacuous_secrets:
                        vacuous_secrets.append(term)
            else:
                verdict = "PROVED"
                confidence = "PROVED"
                triage_reason = "0 adversary listener shapes realized under declared assumptions (non-vacuous: base POV realized >=1 shape)."
                for term in terms:
                    if term not in protected_secrets:
                        protected_secrets.append(term)
        else:
            verdict = "LEAKED"
            if not non_orig_list and not conf_list:
                confidence = "LOW_CONFIDENCE_MODEL_OMISSION"
                triage_reason = "No non-orig keys or confidential channels declared in listener skeleton."
            elif max_s <= 1:
                confidence = "LOW_CONFIDENCE_MODEL_OMISSION"
                triage_reason = "Secret leaked in a trivial 1-strand shape without honest peer interaction."
            else:
                confidence = "HIGH_CONFIDENCE_FLAW"
                triage_reason = "Adversary extracted secret despite non-orig/channel assumptions across multi-strand execution."
            for term in terms:
                if term not in leaked_secrets:
                    leaked_secrets.append(term)

        for term in terms:
            secrecy_proof_details.append({
                "root_label": l_pov.get("root_label"),
                "secret_term": term,
                "pov_role": pov_role,
                "assumptions": assumptions,
                "realized_shapes_count": shapes_cnt,
                "leak_shape_labels": leak_labels,
                "max_strands": max_s,
                "verdict": verdict,
                "confidence": confidence,
                "triage_reason": triage_reason,
            })

    clean_auth_rationale = (auth_only_rationale or "").strip() or None
    if not listener_povs:
        secrecy_status = "AUTH_ONLY_NO_SECRET" if clean_auth_rationale else "NOT_APPLICABLE_NO_LISTENER"
    elif vacuous_secrets and not leaked_secrets and not protected_secrets:
        secrecy_status = "SECRECY_VACUOUS"
    elif protected_secrets and not leaked_secrets and not vacuous_secrets:
        secrecy_status = "SECRECY_PROVED"
    elif leaked_secrets and not protected_secrets:
        secrecy_status = "SECRECY_LEAK_DETECTED"
    else:
        secrecy_status = "PARTIAL_SECRECY"

    # Plain-English formal summary for direct Security-tab readability
    plain_english_summary: List[str] = []
    if auth_profile == "MUTUAL_MULTI_STRAND":
        plain_english_summary.append("Authentication: All participant POVs required at least one peer strand (mutual authentication proved).")
    elif auth_profile == "UNILATERAL_AUTHENTICATED":
        plain_english_summary.append("Authentication: Unilateral — some participant POVs proved peer interaction while at least one completed on 1 strand.")
    elif auth_profile == "CONDITIONAL_BRANCHED_AUTHENTICATION":
        plain_english_summary.append("Authentication: Branched — at least one POV admitted both a 1-strand unauthenticated shape and a >=2-strand shape.")
    else:
        plain_english_summary.append("Authentication: Single-strand or cleartext execution only (no peer strand guaranteed).")

    if param_agreement_status == "FULL_PARAMETER_AGREEMENT":
        plain_english_summary.append("Agreement: Counterparty strands agreed on all shared session parameters.")
    elif all_disagreements:
        ex = all_disagreements[0]
        plain_english_summary.append(
            f"Agreement: Counterparty disagreement on {ex.get('parameter')} "
            f"({ex.get('pov_role')}={ex.get('pov_value')} vs {ex.get('peer_role')}={ex.get('peer_value')} in Shape #{ex.get('shape_label')})."
        )

    if secrecy_status == "SECRECY_PROVED":
        plain_english_summary.append(
            f"Secrecy: Proved (0 leak shapes, non-vacuous) for {', '.join(protected_secrets)}."
        )
    elif secrecy_status == "SECRECY_VACUOUS":
        plain_english_summary.append(
            f"Secrecy: VACUOUS for {', '.join(vacuous_secrets)} — base participant POV realized 0 shapes (dead handshake)."
        )
    elif secrecy_proof_details and leaked_secrets:
        hi = [d for d in secrecy_proof_details if d["confidence"] == "HIGH_CONFIDENCE_FLAW"]
        lo = [d for d in secrecy_proof_details if d["confidence"] == "LOW_CONFIDENCE_MODEL_OMISSION"]
        if hi:
            d0 = hi[0]
            lbls = ", ".join(f"#{x}" for x in d0["leak_shape_labels"])
            plain_english_summary.append(
                f"Secrecy Leak (High Confidence): {d0['secret_term']} exposed in shape(s) {lbls} despite active assumptions."
            )
        if lo:
            d0 = lo[0]
            plain_english_summary.append(
                f"Secrecy Warning (Low Confidence / Modeling Gap): {d0['secret_term']} leaked — {d0['triage_reason']}"
            )
    elif clean_auth_rationale:
        plain_english_summary.append(f"Secrecy: Authentication-only specification ({clean_auth_rationale}).")
    else:
        plain_english_summary.append("Secrecy: No listener skeleton declared (confidentiality untested).")

    # 6. Authoritative MITRE `defgoal` + `cpsa4goalsat` Verification
    goal_verdicts = [o.get("goal_satisfied") for o in outcomes if o.get("goal_satisfied") is not None]
    if goal_verification and goal_verification.get("executed"):
        defgoal_status = str(goal_verification.get("overall_status") or "NO_EXPLICIT_DEFGOALS")
        mitre_goals = list(goal_verification.get("goals") or [])
        sat_cnt = int(goal_verification.get("satisfied_count", 0))
        tot_cnt = int(goal_verification.get("goals_count", len(mitre_goals)))
        ce_cnt = int(goal_verification.get("counterexample_count", 0))
        vac_cnt = int(goal_verification.get("vacuous_count", 0))
        plain_english_summary.append(
            f"MITRE defgoal/cpsa4goalsat: {sat_cnt}/{tot_cnt} goals satisfied "
            f"({ce_cnt} counterexamples, {vac_cnt} vacuous)."
        )
    elif not goal_verdicts:
        defgoal_status = "NO_EXPLICIT_DEFGOALS"
    elif all(v == "yes" for v in goal_verdicts):
        defgoal_status = "ALL_SATISFIED"
    else:
        defgoal_status = "COUNTEREXAMPLE_FOUND"

    # 7. Vulnerabilities & Anomalies Summary
    anomalies: List[str] = []
    if vacuous_secrets:
        anomalies.append(
            f"SECRECY_VACUOUS: Listener skeleton(s) for {vacuous_secrets} returned 0 shapes vacuously because base POV realized 0 shapes."
        )
    if leaked_secrets:
        anomalies.append(
            f"SECRECY_LEAK: Listener skeleton(s) realized shape(s) exposing {leaked_secrets}."
        )
    if param_agreement_status == "PRINCIPAL_DISAGREEMENT_MITM_OR_UKS":
        params_str = ", ".join(
            sorted({f"{d['parameter']} ({d['pov_value']} vs {d['peer_value']})" for d in all_disagreements if d.get("sort") in ("name", "akey")})
        )
        anomalies.append(
            f"PRINCIPAL_DISAGREEMENT_MITM: Counterparty strand disagrees on principal/key parameter(s): {params_str}."
        )
    elif param_agreement_status == "PARAMETER_DISAGREEMENT_DETECTED":
        params_str = ", ".join(
            sorted({f"{d['parameter']} ({d['pov_value']} vs {d['peer_value']})" for d in all_disagreements})
        )
        anomalies.append(
            f"PARAMETER_DISAGREEMENT: Counterparty strand disagrees on session/header parameter(s): {params_str}."
        )
    if any_same_role_refl:
        anomalies.append(
            "SAME_ROLE_REFLECTION: At least one realized shape satisfies a role's reception edges using another instance of the same role."
        )
    if any_branched_split:
        anomalies.append(
            "CONDITIONAL_BRANCHED_SHAPES: At least one POV admits both a 1-strand unauthenticated shape and a >=2-strand authenticated shape."
        )
    if goal_verification and goal_verification.get("executed"):
        for g in goal_verification.get("goals") or []:
            if g.get("counterexample_labels"):
                anomalies.append(
                    f"MITRE_DEFGOAL_COUNTEREXAMPLE: {g.get('target_description')} failed at shape label(s) {g.get('counterexample_labels')}."
                )

    auth_tests = (exploration_telemetry or {}).get("authentication_tests_summary") or {
        "encryption_tests": 0,
        "nonce_tests": 0,
        "channel_tests": 0,
        "generalizations": 0,
        "collapsed_shapes": 0,
        "added_strands": 0,
        "contractions": 0,
        "displacements": 0,
        "added_listeners": 0,
    }
    sas_list = _normalize_sas_formulas_for_findings(sas_formulas)
    logger.debug(
        "compute_security_findings: normalized %d SAS formula(s) from %d raw input entry(ies)",
        len(sas_list),
        len(sas_formulas) if sas_formulas else 0,
    )

    return {
        "role_executability": role_executability,
        "dead_roles_count": len(dead_povs),
        "authentication_profile": auth_profile,
        "parameter_agreement_status": param_agreement_status,
        "parameter_disagreements": all_disagreements,
        "role_reflection_status": reflection_status,
        "secrecy_status": secrecy_status,
        "protected_secrets": protected_secrets,
        "vacuous_secrets": vacuous_secrets,
        "leaked_secrets": leaked_secrets,
        "secrecy_proof_details": secrecy_proof_details,
        "auth_only_rationale": clean_auth_rationale,
        "plain_english_summary": plain_english_summary,
        "defgoal_satisfaction_status": defgoal_status,
        "mitre_defgoal_verification": goal_verification,
        "authentication_tests_summary": auth_tests,
        "shape_analysis_sentences_count": len(sas_list),
        "shape_analysis_sentences": sas_list,
        "anomalies_count": len(anomalies),
        "vulnerabilities_and_anomalies": anomalies,
    }


def _spec_uses_long_term_keys(spec: Optional[CPSAProtocolSpecification]) -> bool:
    if spec is None:
        return False
    lt_ops = {"privk", "invk", "ltk", "bltk"}

    def _walk(node: Any) -> bool:
        if isinstance(node, list) and node:
            if isinstance(node[0], str) and node[0] in lt_ops:
                return True
            return any(_walk(sub) for sub in node[1:])
        return False

    for role in spec.roles:
        for ev in role.trace:
            if _walk(ev.message_term):
                return True
    return False


def _spec_has_any_security_assumptions(spec: Optional[CPSAProtocolSpecification]) -> bool:
    if spec is None:
        return True
    for role in spec.roles:
        if (
            role.non_originating
            or role.pen_non_originating
            or role.confidential_channels
            or role.authenticated_channels
        ):
            return True
    for skel in spec.skeletons:
        if (
            skel.non_originating
            or skel.pen_non_originating
            or skel.confidential_channels
            or skel.authenticated_channels
        ):
            return True
    return False


def compute_quality_assessment(
    solver_passed: bool,
    shapes_analysis: Dict[str, Any],
    stage5_attempts_count: int,
    stage6_attempts_count: int,
    roletran_passed: bool = True,
    has_cryptographic_primitives: bool = True,
    security_findings: Optional[Dict[str, Any]] = None,
    final_spec: Optional[CPSAProtocolSpecification] = None,
    initial_ast: Optional[Dict[str, Any]] = None,
    rfc_style_fidelity_passed: Optional[bool] = None,
) -> Dict[str, Any]:
    """Computes the deterministic 4-tier translation & modeling quality grade (`GOLD`, `SILVER`, `BRONZE`, `REJECTED`).

    Strictly separates `modeling_defects` (which block `GOLD` and SFT/DPO when severe) from
    `protocol_findings` (genuine RFC security vulnerabilities verified by MITRE CPSA/defgoal,
    which NEVER penalize `quality_tier`).
    """
    outcomes = shapes_analysis.get("per_preskeleton_outcomes", [])
    participant_povs = [o for o in outcomes if o.get("skeleton_type") == "participant_pov"]
    listener_povs = [o for o in outcomes if o.get("skeleton_type") == "secrecy_listener_pov"]
    sec_report = security_findings or compute_security_findings(shapes_analysis)

    if not solver_passed or not outcomes:
        return {
            "quality_tier": "REJECTED",
            "all_participant_povs_realized": False,
            "all_participant_povs_multi_strand": False,
            "all_secrecy_listeners_unrealized": False,
            "modeling_defects": ["SOLVER_FAILED_OR_NO_SKELETONS"],
            "protocol_findings": list(sec_report.get("vulnerabilities_and_anomalies") or []),
            "security_findings": sec_report,
            "post_training_routing": {
                "eligible_for_sft_positive": False,
                "dpo_contrastive_pairs_available": 0,
                "compiler_repair_trajectories_available": stage5_attempts_count + stage6_attempts_count,
            },
        }

    all_povs_realized = bool(participant_povs) and all(
        o.get("realized_shapes_count", 0) > 0 for o in participant_povs
    )

    # Detect malformed pre-seeded multi-strand root skeletons where CPSA added 0 partner strands
    any_preseeded_no_progress = any(
        o.get("initial_strand_count", 1) >= 2
        and o.get("max_strands_in_realized_shape", 0) <= o.get("initial_strand_count", 1)
        for o in participant_povs
    )

    def _has_causal_partner_strand(pov: Dict[str, Any]) -> bool:
        max_s = pov.get("max_strands_in_realized_shape", 0)
        init_s = pov.get("initial_strand_count", 1)
        return bool(pov.get("realized_shapes_count", 0) > 0 and max_s >= 2 and max_s > init_s)

    causal_multi_pov_count = sum(1 for o in participant_povs if _has_causal_partner_strand(o))
    all_povs_multi_strand = all_povs_realized and (
        sum(
            1
            for o in participant_povs
            if o.get("min_strands_in_realized_shape", 0) >= 2
            and o.get("max_strands_in_realized_shape", 0) > o.get("initial_strand_count", 1)
        )
        == len(participant_povs)
    )
    has_vacuous_secrecy = bool(sec_report.get("vacuous_secrets")) or (
        sec_report.get("secrecy_status") == "SECRECY_VACUOUS"
    )
    all_listeners_unrealized = bool(listener_povs) and (not has_vacuous_secrecy) and all(
        o.get("realized_shapes_count", 0) == 0 for o in listener_povs
    )

    # Detect truncated initiator trace where responder sends a reply that no role ever receives (e.g. RFC 3971)
    has_dangling_response_flight = False
    if final_spec and len(final_spec.roles) >= 2:
        total_sends = sum(1 for r in final_spec.roles for ev in r.trace if ev.direction == "send")
        total_recvs = sum(1 for r in final_spec.roles for ev in r.trace if ev.direction == "recv")
        has_send_only_role = any(
            len(r.trace) == 1 and r.trace[0].direction == "send" for r in final_spec.roles
        )
        has_recv_and_send_role = any(
            any(ev.direction == "recv" for ev in r.trace) and any(ev.direction == "send" for ev in r.trace)
            for r in final_spec.roles
        )
        any_trivial_pov = any(bool(o.get("is_trivial_single_strand_shape")) for o in participant_povs)
        if has_send_only_role and has_recv_and_send_role and total_sends > total_recvs and any_trivial_pov:
            has_dangling_response_flight = True
            anomaly_msg = (
                "INCOMPLETE_INITIATOR_TRACE: Responder sends a reply flight that no role receives, "
                "leaving the initiator POV as a 1-strand trivial shape."
            )
            if anomaly_msg not in sec_report.get("vulnerabilities_and_anomalies", []):
                sec_report.setdefault("vulnerabilities_and_anomalies", []).append(anomaly_msg)
                sec_report["anomalies_count"] = len(sec_report["vulnerabilities_and_anomalies"])

    # Separate objective modeling defects from genuine RFC protocol vulnerabilities!
    modeling_defects: List[str] = []
    severe_modeling_defects: List[str] = []

    if not all_povs_realized:
        modeling_defects.append("DEAD_PARTICIPANT_POV")
        severe_modeling_defects.append("DEAD_PARTICIPANT_POV")
    if has_vacuous_secrecy:
        modeling_defects.append("VACUOUS_SECRECY_PROOF")
        severe_modeling_defects.append("VACUOUS_SECRECY_PROOF")
    if not has_cryptographic_primitives:
        modeling_defects.append("NO_CRYPTOGRAPHIC_PRIMITIVES")
        severe_modeling_defects.append("NO_CRYPTOGRAPHIC_PRIMITIVES")
    if any_preseeded_no_progress:
        modeling_defects.append("PRESEEDED_MULTI_STRAND_NO_PROGRESS")
        severe_modeling_defects.append("PRESEEDED_MULTI_STRAND_NO_PROGRESS")

    # Check if final_spec regressed cryptographically compared to initial Stage 2 extraction
    if initial_ast and final_spec is not None:
        from rfc_llm.verification_engine.crypto_regression_guard import audit_ast_dict_crypto_regression
        reg = audit_ast_dict_crypto_regression(initial_ast, final_spec.model_dump())
        if not reg.passed:
            modeling_defects.append("CRYPTO_REGRESSION_DETECTED")
            severe_modeling_defects.append("CRYPTO_REGRESSION_DETECTED")

    if not roletran_passed:
        modeling_defects.append("ROLETRAN_UNEXECUTABLE")
    if has_dangling_response_flight:
        modeling_defects.append("DANGLING_RESPONSE_FLIGHT")
    if _spec_uses_long_term_keys(final_spec) and not _spec_has_any_security_assumptions(final_spec):
        modeling_defects.append("MISSING_NON_ORIG_ASSUMPTIONS")

    # Flag degenerate send-only-crypto stubs where NO role verifies any `enc` or `hash` in any `recv` event
    if final_spec is not None and len(final_spec.roles) >= 2:
        def _has_verify_op(node: Any) -> bool:
            if isinstance(node, list) and node:
                if node[0] in ("enc", "hash"):
                    return True
                return any(_has_verify_op(sub) for sub in node[1:])
            return False

        any_send_crypto = any(
            ev.direction == "send" and _has_verify_op(final_spec.expand_term_macros(ev.message_term))
            for r in final_spec.roles
            for ev in r.trace
        )
        any_recv_crypto = any(
            ev.direction == "recv" and _has_verify_op(final_spec.expand_term_macros(ev.message_term))
            for r in final_spec.roles
            for ev in r.trace
        )
        any_secure_chan = any(
            bool(r.confidential_channels or r.authenticated_channels)
            for r in final_spec.roles
        )
        if any_send_crypto and not any_recv_crypto and not any_secure_chan:
            modeling_defects.append("UNVERIFIED_OPAQUE_RECV_STUB")

    # Only LOW_CONFIDENCE_MODEL_OMISSION listener leaks (missing non-orig/conf or 1-strand stub) are modeling defects.
    # Genuine HIGH_CONFIDENCE_FLAW secrecy leaks are protocol findings and NEVER penalize quality_tier!
    has_low_conf_listener_omission = any(
        d.get("confidence") == "LOW_CONFIDENCE_MODEL_OMISSION"
        for d in (sec_report.get("secrecy_proof_details") or [])
    )
    if has_low_conf_listener_omission:
        modeling_defects.append("LOW_CONFIDENCE_LISTENER_OMISSION")
    if rfc_style_fidelity_passed is False:
        modeling_defects.append("RFC_STYLE_FIDELITY_FAILED")

    if severe_modeling_defects:
        tier = "BRONZE"
    elif not modeling_defects and causal_multi_pov_count >= 1:
        tier = "GOLD"
    else:
        tier = "SILVER"

    total_repairs = stage5_attempts_count + stage6_attempts_count
    sft_eligible = (tier in ("GOLD", "SILVER")) and (len(severe_modeling_defects) == 0)
    return {
        "quality_tier": tier,
        "all_participant_povs_realized": all_povs_realized,
        "all_participant_povs_multi_strand": all_povs_multi_strand,
        "all_secrecy_listeners_unrealized": all_listeners_unrealized,
        "modeling_defects": modeling_defects,
        "protocol_findings": list(sec_report.get("vulnerabilities_and_anomalies") or []),
        "security_findings": sec_report,
        "post_training_routing": {
            "eligible_for_sft_positive": sft_eligible,
            "dpo_contrastive_pairs_available": total_repairs if sft_eligible else 0,
            "compiler_repair_trajectories_available": total_repairs,
        },
    }


def build_scm_metadata_header(
    rfc_id: str,
    protocol_name: str,
    selected_sections: List[str],
    algebra: str,
    roles: List[str],
    quality_tier: str,
    realized_shapes: int,
    secrecy_proved: bool,
    auth_profile: Optional[str] = None,
    secrecy_status: Optional[str] = None,
) -> str:
    """Formats the structured Scheme comment header for MoE router conditioning."""
    sections_str = ", ".join(selected_sections) if selected_sections else "all"
    roles_str = ", ".join(roles) if roles else "none"
    effective_secrecy = secrecy_status or ("PROVED" if secrecy_proved else "UNVERIFIED")
    auth_suffix = f" | AUTH-PROFILE: {auth_profile}" if auth_profile else ""
    lines = [
        f";;; [RFC-ID: {rfc_id}]",
        f";;; [PROTOCOL: {protocol_name}]",
        f";;; [SECTIONS: {sections_str}]",
        f";;; [ALGEBRA: {algebra}]",
        f";;; [ROLES: {roles_str}]",
        f";;; [QUALITY-TIER: {quality_tier} | REALIZED-SHAPES: {realized_shapes} | SECRECY: {effective_secrecy}{auth_suffix}]",
        "",
    ]
    return "\n".join(lines)


def write_trajectory_metadata_bundle(
    output_dir: Path,
    rfc_id: str,
    rfc_title: str,
    protocol_name: str,
    participating_principals: List[str],
    selected_sections: List[str],
    verbatim_slice: str,
    duration_seconds: float,
    stage2_record: Dict[str, Any],
    stage5_record: Dict[str, Any],
    stage6_record: Dict[str, Any],
    final_spec: Optional[CPSAProtocolSpecification],
    final_scm_path: Optional[Path],
    trace_txt_path: Optional[Path],
    shapes_txt_path: Optional[Path],
    solver_passed: bool,
    intake_rationale: Optional[str] = None,
    debloated_slice: Optional[str] = None,
    rfc_style_slice: Optional[str] = None,
    paired_stem: Optional[str] = None,
    goal_verification: Optional[Dict[str, Any]] = None,
    rfc_style_fidelity_audit: Optional[Dict[str, Any]] = None,
    sas_report: Optional[Dict[str, Any]] = None,
    metadata_dir: Optional[Path] = None,
    security_goals_dir: Optional[Path] = None,
) -> Path:
    """Computes programmatic CPSA verification metrics, prepends `.scm` metadata headers,
    and writes `<protocol_stem>_trajectory.json` into `metadata_dir or output_dir`.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    effective_metadata_dir = metadata_dir or output_dir
    effective_metadata_dir.mkdir(parents=True, exist_ok=True)
    effective_goals_dir = security_goals_dir or output_dir
    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    compact_ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    shapes_analysis = analyze_shapes_txt(shapes_txt_path)
    dead_root_labels = [
        o["root_label"]
        for o in shapes_analysis.get("per_preskeleton_outcomes", [])
        if o.get("skeleton_type") == "participant_pov"
        and o.get("realized_shapes_count", 0) == 0
        and o.get("root_label") is not None
    ]
    exploration_telemetry = analyze_exploration_txt(trace_txt_path, dead_root_labels=dead_root_labels)

    effective_sas_report: Optional[Dict[str, Any]] = None
    if sas_report is not None:
        if hasattr(sas_report, "model_dump"):
            effective_sas_report = sas_report.model_dump()
        elif isinstance(sas_report, dict):
            effective_sas_report = dict(sas_report)
    elif solver_passed and trace_txt_path and trace_txt_path.exists():
        try:
            from rfc_llm.verification_engine.mitre_toolchain_extras import (
                extract_shape_analysis_sentences as _extract_sas_report,
            )

            expected_sas_path = effective_goals_dir / f"{trace_txt_path.stem}_sas.txt"
            if not expected_sas_path.exists():
                fallback_sas_path = output_dir / f"{trace_txt_path.stem}_sas.txt"
                if fallback_sas_path.exists():
                    expected_sas_path = fallback_sas_path
                elif security_goals_dir is not None:
                    expected_sas_path.parent.mkdir(parents=True, exist_ok=True)
            effective_sas_report = _extract_sas_report(
                trace_txt_path,
                algebra=None,
                output_path=expected_sas_path,
            ).model_dump()
        except Exception as sas_exc:
            logger.warning("SAS extraction skipped during trajectory export: %s", sas_exc)
            effective_sas_report = None

    sas_formulas_for_output: List[Any] = []
    if isinstance(effective_sas_report, dict) and effective_sas_report.get("formulas"):
        for entry in effective_sas_report["formulas"]:
            if hasattr(entry, "model_dump"):
                sas_formulas_for_output.append(entry.model_dump())
            else:
                sas_formulas_for_output.append(entry)
    elif solver_passed and trace_txt_path and trace_txt_path.exists() and effective_sas_report is None:
        sas_formulas_for_output = extract_shape_analysis_sentences(trace_txt_path)

    logger.debug(
        "Hydrated %d SAS formula(s) for %s (report_executed=%s, algebra=%s)",
        len(sas_formulas_for_output),
        rfc_id,
        bool(effective_sas_report.get("executed")) if isinstance(effective_sas_report, dict) else False,
        effective_sas_report.get("algebra") if isinstance(effective_sas_report, dict) else None,
    )

    effective_goal_verification = goal_verification
    if effective_goal_verification is None and solver_passed and final_scm_path and final_scm_path.exists():
        try:
            from rfc_llm.verification_engine.mitre_goal_verifier import execute_mitre_goal_verification
            effective_goals_dir.mkdir(parents=True, exist_ok=True)
            effective_goal_verification = execute_mitre_goal_verification(
                scm_path=final_scm_path,
                output_dir=effective_goals_dir,
                shapes_analysis=shapes_analysis,
            ).model_dump()
        except Exception:
            effective_goal_verification = None

    security_findings = compute_security_findings(
        shapes_analysis=shapes_analysis,
        exploration_telemetry=exploration_telemetry,
        sas_formulas=sas_formulas_for_output,
        auth_only_rationale=final_spec.auth_only_rationale if final_spec else None,
        goal_verification=effective_goal_verification,
    )

    stage5_attempts = stage5_record.get("repair_attempts", [])
    stage6_attempts = stage6_record.get("repair_attempts", [])
    roletran_passed = bool(stage5_record.get("final_passed", True))
    has_crypto = final_spec.has_cryptographic_primitives() if final_spec else True
    rfc_style_passed_flag = (
        bool(rfc_style_fidelity_audit.get("passed"))
        if isinstance(rfc_style_fidelity_audit, dict) and "passed" in rfc_style_fidelity_audit
        else None
    )
    quality_assessment = compute_quality_assessment(
        solver_passed=solver_passed,
        shapes_analysis=shapes_analysis,
        stage5_attempts_count=len(stage5_attempts),
        stage6_attempts_count=len(stage6_attempts),
        roletran_passed=roletran_passed,
        has_cryptographic_primitives=has_crypto,
        security_findings=security_findings,
        final_spec=final_spec,
        initial_ast=stage2_record.get("initial_ast"),
        rfc_style_fidelity_passed=rfc_style_passed_flag,
    )

    stage6_full = {
        **stage6_record,
        "exploration_telemetry_from_txt": exploration_telemetry,
        "shapes_analysis_from_shapes_txt": shapes_analysis,
        "mitre_defgoal_verification": effective_goal_verification,
    }

    final_scm_with_header = ""
    algebra_str = final_spec.message_algebra if final_spec else "basic"
    role_names = [r.role_name for r in final_spec.roles] if final_spec else []

    if final_scm_path and final_scm_path.exists():
        raw_scm = final_scm_path.read_text(encoding="utf-8", errors="replace")
        # Strip any previously prepended metadata header lines before writing fresh header
        cleaned_lines = [
            line for line in raw_scm.splitlines() if not line.startswith(";;; [")
        ]
        clean_scm_body = "\n".join(cleaned_lines).lstrip("\n") + "\n"
        header = build_scm_metadata_header(
            rfc_id=rfc_id,
            protocol_name=final_spec.protocol_name if final_spec else protocol_name,
            selected_sections=selected_sections,
            algebra=algebra_str,
            roles=role_names,
            quality_tier=quality_assessment["quality_tier"],
            realized_shapes=shapes_analysis["total_realized_shapes"],
            secrecy_proved=quality_assessment["all_secrecy_listeners_unrealized"],
            auth_profile=security_findings.get("authentication_profile"),
            secrecy_status=security_findings.get("secrecy_status"),
        )
        final_scm_with_header = header + clean_scm_body
        final_scm_path.write_text(final_scm_with_header, encoding="utf-8")

    distilled_shapes_content = None
    if shapes_txt_path and shapes_txt_path.exists():
        distilled_shapes_content = shapes_txt_path.read_text(encoding="utf-8", errors="replace")

    raw_stem = (
        final_scm_path.stem
        if final_scm_path
        else (final_spec.protocol_name if final_spec else rfc_id)
    )
    stem = re.sub(r"[^a-z0-9_-]+", "_", (raw_stem or rfc_id).lower()).strip("_") or "protocol"
    trajectory_path = effective_metadata_dir / f"{stem}_trajectory.json"

    from rfc_llm.cost_tracker import GLOBAL_COST_TRACKER
    rfc_cost_summary = GLOBAL_COST_TRACKER.get_current_rfc_summary()

    payload: Dict[str, Any] = {
        "schema_version": "1.1.0",
        "run_id": f"{rfc_id.lower()}_{compact_ts}",
        "timestamp_utc": now_utc,
        "duration_seconds": round(duration_seconds, 2),
        "cost_telemetry": rfc_cost_summary,
        "rfc_metadata": {
            "rfc_id": rfc_id,
            "rfc_title": rfc_title,
            "protocol_name": final_spec.protocol_name if final_spec else protocol_name,
            "algebra": algebra_str,
            "participating_principals": participating_principals,
            "selected_sections": selected_sections,
            "sliced_lines_count": len(verbatim_slice.splitlines()),
            "verbatim_rfc_slice": verbatim_slice,
            "debloated_rfc_slice": debloated_slice,
            "rfc_style_slice": rfc_style_slice,
            "rfc_style_fidelity_audit": rfc_style_fidelity_audit,
            "paired_stem": paired_stem,
            "intake_rationale": intake_rationale,
        },
        "stage2_initial_extraction": stage2_record,
        "stage5_preflight_gate": stage5_record,
        "stage6_cpsa4_solver": stage6_full,
        "quality_assessment": quality_assessment,
        "security_findings": security_findings,
        "final_verified_output": {
            "final_ast": final_spec.model_dump() if final_spec else None,
            "final_scm_with_header": final_scm_with_header or None,
            "distilled_shapes_txt": distilled_shapes_content,
            "shape_analysis_sentences": sas_formulas_for_output,
            "sas_report": effective_sas_report,
        },
    }

    with open(trajectory_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)

    logger.info(
        "Wrote trajectory metadata (%s, auth=%s, secrecy=%s, shapes=%d, sas=%d) to %s",
        quality_assessment["quality_tier"],
        security_findings["authentication_profile"],
        security_findings["secrecy_status"],
        shapes_analysis["total_realized_shapes"],
        security_findings["shape_analysis_sentences_count"],
        trajectory_path,
    )
    return trajectory_path


def update_run_metadata_index(
    run_root_dir: Path,
    rfc_id: str,
    protocol_name: Optional[str],
    rfc_dir: Path,
    scm_path: Optional[Path],
    trajectory_json_path: Optional[Path],
    quality_tier: Optional[str],
    is_eligible: bool,
    build_successful: bool,
    error_message: Optional[str] = None,
    tab_index: Optional[int] = None,
    rejection_gate: Optional[str] = None,
    duration_seconds: float = 0.0,
    security_findings: Optional[Dict[str, Any]] = None,
    intake_rationale: Optional[str] = None,
) -> Path:
    """Updates the master `metadata_index.json` in the timestamped run directory
    with the locations of all generated RFC directories and JSON metadata files.
    """
    run_root_dir.mkdir(parents=True, exist_ok=True)
    index_path = run_root_dir / "metadata_index.json"

    if index_path.exists():
        try:
            index_data = json.loads(index_path.read_text(encoding="utf-8"))
        except Exception:
            index_data = {}
    else:
        index_data = {}

    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not index_data:
        index_data = {
            "schema_version": "1.0.0",
            "run_directory": str(run_root_dir.resolve()),
            "created_at_utc": now_utc,
            "updated_at_utc": now_utc,
            "total_rfcs_processed": 0,
            "total_ineligible_filtered": 0,
            "total_eligible_protocols": 0,
            "metadata_json_files": [],
            "rfc_directories": [],
            "runs": [],
            "filtered_rfcs": [],
        }

    from rfc_llm.cost_tracker import GLOBAL_COST_TRACKER
    rfc_cost = GLOBAL_COST_TRACKER.get_current_rfc_summary()
    batch_cost = GLOBAL_COST_TRACKER.get_batch_summary()

    index_data["updated_at_utc"] = now_utc
    index_data["total_rfcs_processed"] = int(index_data.get("total_rfcs_processed", 0)) + 1
    index_data["batch_cost_telemetry"] = batch_cost
    index_data.setdefault("filtered_rfcs", [])

    if not is_eligible:
        index_data["total_ineligible_filtered"] = int(index_data.get("total_ineligible_filtered", 0)) + 1
        index_data["filtered_rfcs"].append({
            "rfc_id": rfc_id,
            "title": protocol_name or rfc_id,
            "gate": rejection_gate or "Intake Gate",
            "reason": error_message or "Ineligible",
            "duration_seconds": round(float(duration_seconds), 2),
            "cost_usd": round(float(rfc_cost.get("total_cost_usd", 0.0)), 6),
        })
        with open(index_path, "w", encoding="utf-8") as handle:
            json.dump(index_data, handle, indent=2)
        return index_path

    index_data["total_eligible_protocols"] = int(index_data.get("total_eligible_protocols", 0)) + 1
    rfc_dir_str = str(rfc_dir.resolve())
    if rfc_dir_str not in index_data["rfc_directories"]:
        index_data["rfc_directories"].append(rfc_dir_str)

    if trajectory_json_path and trajectory_json_path.exists():
        traj_str = str(trajectory_json_path.resolve())
        if traj_str not in index_data["metadata_json_files"]:
            index_data["metadata_json_files"].append(traj_str)
    else:
        traj_str = None

    scm_str = str(scm_path.resolve()) if (scm_path and scm_path.exists()) else None
    runs_list = index_data.setdefault("runs", [])
    norm_target_id = (rfc_id or "").strip().upper().replace(" ", "").replace("_", "")
    existing_idx = next(
        (
            i
            for i, entry in enumerate(runs_list)
            if (entry.get("rfc_id") or "").strip().upper().replace(" ", "").replace("_", "") == norm_target_id
        ),
        None,
    )
    if existing_idx is not None and tab_index is None:
        effective_tab_idx = runs_list[existing_idx].get("tab_index") or (existing_idx + 1)
    else:
        effective_tab_idx = tab_index if tab_index is not None else (len(runs_list) + 1)

    new_run_entry = {
        "tab_index": effective_tab_idx,
        "rfc_id": rfc_id,
        "protocol_name": protocol_name,
        "is_eligible": is_eligible,
        "build_successful": build_successful,
        "quality_tier": quality_tier or ("REJECTED" if is_eligible else "INELIGIBLE"),
        "rfc_directory": rfc_dir_str,
        "scm_file": scm_str,
        "metadata_json_file": traj_str,
        "error_message": error_message,
        "intake_rationale": intake_rationale,
        "security_findings": security_findings,
        "cost_usd": round(float(rfc_cost.get("total_cost_usd", 0.0)), 6),
        "cost_telemetry": rfc_cost,
    }
    if existing_idx is not None:
        runs_list[existing_idx] = new_run_entry
        index_data["total_eligible_protocols"] = len(runs_list)
    else:
        runs_list.append(new_run_entry)

    with open(index_path, "w", encoding="utf-8") as handle:
        json.dump(index_data, handle, indent=2)

    return index_path

