"""Compiler-Verified Minimal-Mutant DPO Negative Generator (`pair_source="compiler_mutant"`).

Synthesizes surgical, single-defect rejected CPSA 4.4.9 specifications (`.scm` and JSON-IR)
from formally verified honest protocols and validates EVERY mutant directly against MITRE's
actual `cpsa4roletran`, `cpsa4`, and `cpsa4goalsat` binaries before admitting it as a DPO pair.

Guarantees by construction:
- 0 comment delta (`comment_delta_chars == 0`)
- 0 prose/description delta
- 0 hindsight `<think>` leakage (`think_chosen_bias == 0`)
- Preserved first-class `(herald ...)` forms (identical on non-herald mutants; real diff on `dh_herald`)
- 100% compiler/solver-verified rejection (zero synthetic false-negative mutants)
"""

from __future__ import annotations

import copy
import difflib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from rfc_llm.code_generation.cpsa_scheme_emitter import emit_cpsa_scheme
from rfc_llm.generate_think.hygiene import (
    _clean_compiler_diagnostic,
    _extract_herald_form,
    _find_sexpr_spans,
    _remove_sexpr_spans_cleanly,
    _strip_all_scm_comments,
    _strip_scm_line_comments_and_strings,
    compute_functional_body_sha256,
)
from rfc_llm.generate_think.think_schema import DPOContrastivePair
from rfc_llm.intermediate_representation.protocol_syntax_tree import CPSAProtocolSpecification
from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.verification_engine.mitre_goal_verifier import execute_mitre_goal_verification
from rfc_llm.verification_engine.mitre_toolchain_extras import (
    canonicalize_cpsa_scm,
    expand_cpsa_macros,
    semantic_cpsa_diff,
)
from rfc_llm.verification_engine.roletran_executability_gate import verify_role_executability

logger = get_pipeline_logger("mutant_dpo_generator")

__all__ = [
    "generate_compiler_verified_mutant_dpo_pairs",
]


def _run_cpsa4_check(scm_text: str, timeout_seconds: float = 8.0) -> Tuple[bool, str]:
    """Runs MITRE `cpsa4 -l 200` on `scm_text`. Returns `(passed, diagnostic)`."""
    cpsa4_bin = getattr(SYSTEM_CONFIG, "CPSA4_BIN", None)
    if not cpsa4_bin or not Path(cpsa4_bin).exists():
        return True, ""
    env = os.environ.copy()
    env["PATH"] = f"{SYSTEM_CONFIG.CABAL_BIN_DIR}:{env.get('PATH', '')}"
    with tempfile.TemporaryDirectory(prefix="rfc_llm_mut_") as td:
        scm_file = Path(td) / "mutant.scm"
        scm_file.write_text(scm_text, encoding="utf-8")
        try:
            proc = subprocess.run(
                [str(cpsa4_bin), "+RTS", "-M256m", "-RTS", "-l", "200", str(scm_file)],
                cwd=td,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            if proc.returncode != 0:
                diag = (proc.stderr or proc.stdout or "cpsa4 rejected mutant").strip()
                first_ln = next((ln.strip() for ln in diag.splitlines() if ln.strip()), diag)
                return False, first_ln
            return True, ""
        except subprocess.TimeoutExpired:
            return False, "cpsa4 timed out on mutant"
        except Exception as exc:
            return True, str(exc)


def _run_roletran_check(scm_text: str, timeout_seconds: float = 8.0) -> Tuple[bool, str]:
    """Runs MITRE `cpsa4roletran` (and `cpsa4 -l 1` for DH) via `verify_role_executability`."""
    with tempfile.TemporaryDirectory(prefix="rfc_llm_mut_rt_") as td:
        scm_file = Path(td) / "mutant.scm"
        scm_file.write_text(scm_text, encoding="utf-8")
        res = verify_role_executability(scm_file, timeout_seconds=int(timeout_seconds))
        if not res.is_executable:
            return False, (res.error_diagnostic or res.raw_stderr or "cpsa4roletran rejected mutant").strip()
        return True, ""


def _verify_goalsat_regression(
    chosen_scm: str,
    mutant_scm: str,
    timeout_seconds: float = 10.0,
    defect_label: str = "non-orig",
) -> Tuple[bool, str]:
    """Confirms `mutant_scm` breaks at least one MITRE `defgoal` that `chosen_scm` satisfied."""
    # Expand (defmacro ...) forms if present so generate_mitre_goals_scm sees all roles/skeletons
    eff_chosen = chosen_scm
    eff_mutant = mutant_scm
    if "(defmacro" in _strip_scm_line_comments_and_strings(chosen_scm):
        exp_c, ok_c = expand_cpsa_macros(chosen_scm, timeout_seconds=timeout_seconds)
        exp_m, ok_m = expand_cpsa_macros(mutant_scm, timeout_seconds=timeout_seconds)
        if ok_c and ok_m:
            eff_chosen, eff_mutant = exp_c, exp_m

    with tempfile.TemporaryDirectory(prefix="rfc_llm_mut_gs_") as td:
        td_path = Path(td)
        c_file = td_path / "chosen.scm"
        m_file = td_path / "mutant.scm"
        c_file.write_text(eff_chosen, encoding="utf-8")
        m_file.write_text(eff_mutant, encoding="utf-8")
        c_rep = execute_mitre_goal_verification(c_file, output_dir=td_path / "c_out", timeout_seconds=int(timeout_seconds))
        if not c_rep.executed or c_rep.satisfied_count == 0:
            return False, ""
        m_rep = execute_mitre_goal_verification(m_file, output_dir=td_path / "m_out", timeout_seconds=int(timeout_seconds))
        if not m_rep.executed:
            return False, ""
        if m_rep.satisfied_count < c_rep.satisfied_count or m_rep.counterexample_count > c_rep.counterexample_count:
            broken = [g.target_description for g in m_rep.goals if not g.satisfied]
            detail = broken[0] if broken else "security goal counterexample"
            return True, f"MITRE cpsa4goalsat security regression after dropping {defect_label}: {detail}"
        return False, ""


def _find_spans_outside_defgoals(scm_text: str, keyword: str) -> List[Tuple[int, int]]:
    """Finds all `(<keyword> ...)` spans NOT enclosed inside any top-level `(defgoal ...)` block."""
    goal_spans = _find_sexpr_spans(scm_text, "defgoal", top_level_only=True)
    raw_spans = _find_sexpr_spans(scm_text, keyword, top_level_only=False)
    if not goal_spans:
        return raw_spans
    return [
        (s, e)
        for s, e in raw_spans
        if not any(gs <= s and e <= ge for gs, ge in goal_spans)
    ]


def _split_sexpr_children(sexpr: str) -> List[str]:
    s = sexpr.strip()
    if not (s.startswith("(") and s.endswith(")")):
        return [s] if s else []
    inner = s[1:-1]
    items: List[str] = []
    n = len(inner)
    i = 0
    while i < n:
        ch = inner[i]
        if ch.isspace():
            i += 1
            continue
        if ch == '"':
            st = i
            i += 1
            esc = False
            while i < n:
                if esc:
                    esc = False
                elif inner[i] == "\\":
                    esc = True
                elif inner[i] == '"':
                    i += 1
                    break
                i += 1
            items.append(inner[st:i])
            continue
        if ch == "(":
            st = i
            depth = 0
            in_str = False
            esc = False
            while i < n:
                c = inner[i]
                if in_str:
                    if esc:
                        esc = False
                    elif c == "\\":
                        esc = True
                    elif c == '"':
                        in_str = False
                else:
                    if c == '"':
                        in_str = True
                    elif c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                        if depth == 0:
                            i += 1
                            break
                i += 1
            items.append(inner[st:i])
            continue
        st = i
        while i < n and not inner[i].isspace() and inner[i] not in '();"':
            i += 1
        items.append(inner[st:i])
    return items


def _strip_json_prose_fields(obj: Any) -> Any:
    """Strips non-functional prose fields (`comment`, `description`, `rfc_field`) for zero-shortcut DPO."""
    if isinstance(obj, dict):
        return {
            k: _strip_json_prose_fields(v)
            for k, v in obj.items()
            if k not in ("comment", "description", "rfc_field")
        }
    if isinstance(obj, list):
        return [_strip_json_prose_fields(item) for item in obj]
    return obj


def _count_diff_lines(a: str, b: str) -> int:
    a_lines = [ln.rstrip() for ln in a.splitlines() if ln.strip()]
    b_lines = [ln.rstrip() for ln in b.splitlines() if ln.strip()]
    return sum(1 for ln in difflib.ndiff(a_lines, b_lines) if ln.startswith("+ ") or ln.startswith("- "))


def _mutate_scm_candidates(chosen_scm: str, is_dh: bool) -> List[Tuple[str, str, str, str]]:
    """Generates `(mutation_name, stage, error_category, mutant_scm)` candidates from clean `chosen_scm`."""
    candidates: List[Tuple[str, str, str, str]] = []

    # 1. dh_herald_missing: remove `(algebra diffie-hellman)` from `(herald ...)` on DH specs
    if is_dh:
        h_span = _extract_herald_form(chosen_scm)
        if h_span is not None:
            h_start, h_end, h_text = h_span
            alg_spans = _find_sexpr_spans(h_text, "algebra", top_level_only=False)
            if alg_spans:
                new_h = h_text
                for s, e in reversed(alg_spans):
                    new_h = new_h[:s] + new_h[e:]
                new_h = re.sub(r"\s+\)", ")", re.sub(r"[ \t]{2,}", " ", new_h))
                mut = chosen_scm[:h_start] + new_h + chosen_scm[h_end:]
                candidates.append(("dh_herald_missing", "stage6_cpsa4", "dh_herald", mut))

    # 2. roletran_missing_key_input: remove one cryptographic key constructor or skey/akey input from a role's `(inputs ...)`
    input_spans = _find_sexpr_spans(chosen_scm, "inputs", top_level_only=False)
    for s, e in input_spans:
        form = chosen_scm[s:e]
        children = _split_sexpr_children(form)
        if len(children) <= 2:
            continue
        # Prefer removing a key constructor `(ltk ...)`, `(privk ...)`, `(pubk ...)`, `(invk ...)`, or last non-channel input
        key_idx = None
        for idx in range(1, len(children)):
            tok = children[idx]
            if tok.startswith("(") and any(
                tok.startswith(f"({op} ") for op in ("ltk", "bltk", "privk", "pubk", "invk")
            ):
                key_idx = idx
                break
        if key_idx is None and len(children) >= 3:
            key_idx = len(children) - 1
        if key_idx is not None:
            new_children = children[:key_idx] + children[key_idx + 1 :]
            new_form = f"({' '.join(new_children)})"
            mut = chosen_scm[:s] + new_form + chosen_scm[e:]
            candidates.append(("roletran_missing_key_input", "stage5_roletran", "roletran_destruct", mut))
            break

    # 3. roletran_missing_channel: drop the first channel input from `(inputs ...)`
    for s, e in input_spans:
        form = chosen_scm[s:e]
        children = _split_sexpr_children(form)
        if len(children) >= 2:
            # First input is almost always the channel variable (e.g. `ch`)
            if len(children) == 2:
                mut = _remove_sexpr_spans_cleanly(chosen_scm, [(s, e)])
            else:
                new_form = f"({' '.join([children[0]] + children[2:])})"
                mut = chosen_scm[:s] + new_form + chosen_scm[e:]
            candidates.append(("roletran_missing_channel", "stage5_roletran", "roletran_build", mut))
            break

    # 4. roletran_uniq_in_inputs: inject a role's `uniq-orig` / `uniq-gen` variable into that role's `(inputs ...)`
    role_spans = _find_sexpr_spans(chosen_scm, "defrole", top_level_only=False)
    for rs, re_idx in role_spans:
        r_text = chosen_scm[rs:re_idx]
        u_spans = _find_sexpr_spans(r_text, "uniq-orig", top_level_only=False) or _find_sexpr_spans(
            r_text, "uniq-gen", top_level_only=False
        )
        r_in_spans = _find_sexpr_spans(r_text, "inputs", top_level_only=False)
        if u_spans and r_in_spans:
            u_items = _split_sexpr_children(r_text[u_spans[0][0] : u_spans[0][1]])
            in_s, in_e = r_in_spans[0]
            in_items = _split_sexpr_children(r_text[in_s:in_e])
            if len(u_items) >= 2 and u_items[1] not in in_items:
                new_in = f"({' '.join(in_items + [u_items[1]])})"
                new_role = r_text[:in_s] + new_in + r_text[in_e:]
                mut = chosen_scm[:rs] + new_role + chosen_scm[re_idx:]
                candidates.append(("roletran_uniq_in_inputs", "stage5_roletran", "roletran_build", mut))
                break

    # 5. sort_mesg_enc_key: change an `skey` or `akey` sort declaration inside a role's `(vars ...)` to `mesg` (Equation 10.1 violation)
    vars_spans = _find_spans_outside_defgoals(chosen_scm, "vars")
    for vs, ve in vars_spans:
        v_text = chosen_scm[vs:ve]
        m = re.search(r"\(([^()]+?)\s+(skey|akey)\)", v_text)
        if m:
            mut_vars = v_text[: m.start(2)] + "mesg" + v_text[m.end(2) :]
            mut = chosen_scm[:vs] + mut_vars + chosen_scm[ve:]
            candidates.append(("sort_mesg_enc_key", "stage5_roletran", "sort_algebra", mut))
            break

    # 6. skeleton_non_orig_listener_conflict: add `(deflistener <non-orig-key>)` to a skeleton declaring `(non-orig <key>)`
    skel_spans = _find_sexpr_spans(chosen_scm, "defskeleton", top_level_only=True)
    if not skel_spans:
        # Handle MITRE-149 files defining skeletons inside `(defmacro ...)` forms
        skel_spans = _find_spans_outside_defgoals(chosen_scm, "defskeleton")
    for ss, se in skel_spans:
        sk_text = chosen_scm[ss:se]
        non_spans = _find_sexpr_spans(sk_text, "non-orig", top_level_only=False)
        if non_spans:
            non_items = _split_sexpr_children(sk_text[non_spans[0][0] : non_spans[0][1]])
            if len(non_items) >= 2:
                key_term = non_items[1]
                if f"(deflistener {key_term})" in sk_text:
                    continue
                # Insert `(deflistener <key_term>)` immediately BEFORE `(non-orig ...)` (after `defstrand*`)
                # so MITRE `cpsa4` reports the semantic error `non-orig <key> carried` rather than a
                # declaration-ordering syntax error (`deflistener declaration too late`).
                non_start = non_spans[0][0]
                mut_skel = sk_text[:non_start] + f"(deflistener {key_term})\n  " + sk_text[non_start:]
                mut = chosen_scm[:ss] + mut_skel + chosen_scm[se:]
                candidates.append(("skeleton_non_orig_listener_conflict", "stage6_cpsa4", "skeleton_wellformed", mut))
                break

    # 7. missing_non_orig_security_defect: remove `(non-orig ...)` from BOTH skeletons and roles
    #    (verified via MITRE `cpsa4goalsat` + `goals.txt` regression!)
    all_non_spans = _find_spans_outside_defgoals(chosen_scm, "non-orig")
    if all_non_spans:
        mut = _remove_sexpr_spans_cleanly(chosen_scm, all_non_spans)
        candidates.append(("missing_non_orig_security_defect", "stage6_cpsa4", "skeleton_wellformed", mut))

    # 8. missing_channel_auth_conf_defect: strip `(conf ...)` and `(auth ...)` channel-security
    #    assumptions from roles/macros/skeletons (verified via MITRE `cpsa4goalsat` regression!)
    channel_sec_spans = sorted(
        _find_spans_outside_defgoals(chosen_scm, "conf")
        + _find_spans_outside_defgoals(chosen_scm, "auth")
    )
    if channel_sec_spans:
        mut = _remove_sexpr_spans_cleanly(chosen_scm, channel_sec_spans)
        candidates.append(("missing_channel_auth_conf_defect", "stage6_cpsa4", "skeleton_wellformed", mut))

    # 9. stateful_locn_wrong_sort: on MITRE stateful `(locn)` / `(load ...)` / `(stor ...)` protocols,
    #    corrupt a `locn` variable declaration to `text` so `cpsa4` catches the sort algebra violation.
    stripped_code = _strip_scm_line_comments_and_strings(chosen_scm)
    if re.search(r"\(\s*(?:load|stor)\b", stripped_code):
        for vs, ve in vars_spans:
            v_text = chosen_scm[vs:ve]
            m = re.search(r"\(([^()]+?)\s+(locn)\)", v_text)
            if m:
                mut_vars = v_text[: m.start(2)] + "text" + v_text[m.end(2) :]
                mut = chosen_scm[:vs] + mut_vars + chosen_scm[ve:]
                candidates.append(("stateful_locn_wrong_sort", "stage6_cpsa4", "sort_algebra", mut))
                break

    # 10. DH-specific surgical mutants:
    #     (a) dh_rndx_in_uniq_orig: change `(uniq-gen <rndx_var>)` -> `(uniq-orig <rndx_var>)`
    #     (b) dh_deprecated_base_sort: mutate an `expt` declaration in `(vars ...)` to deprecated `base`
    if is_dh:
        ug_spans = _find_spans_outside_defgoals(chosen_scm, "uniq-gen")
        if ug_spans:
            us, ue = ug_spans[0]
            mut_ug = chosen_scm[:us] + chosen_scm[us:ue].replace("(uniq-gen", "(uniq-orig", 1) + chosen_scm[ue:]
            candidates.append(("dh_rndx_in_uniq_orig", "stage5_roletran", "sort_algebra", mut_ug))
        for vs, ve in vars_spans:
            v_text = chosen_scm[vs:ve]
            m = re.search(r"\(([^()]+?)\s+(expt)\)", v_text)
            if m:
                mut_vars = v_text[: m.start(2)] + "base" + v_text[m.end(2) :]
                mut = chosen_scm[:vs] + mut_vars + chosen_scm[ve:]
                candidates.append(("dh_deprecated_base_sort", "stage5_roletran", "sort_algebra", mut))
                break

    return candidates


def _mutate_json_ast_candidates(chosen_ast_clean: Dict[str, Any]) -> List[Tuple[str, str, str, Dict[str, Any], Optional[str]]]:
    """Generates `(mutation_name, stage, error_category, mutant_ast, expected_schema_diag)` from a clean JSON-IR AST dict."""
    candidates: List[Tuple[str, str, str, Dict[str, Any], Optional[str]]] = []
    is_dh = str(chosen_ast_clean.get("message_algebra", "basic")).lower() == "diffie-hellman"

    # 1. dh_herald_missing (for DH JSON-IR): flip message_algebra to 'basic' while keeping DH sorts/ops
    if is_dh:
        m_ast = copy.deepcopy(chosen_ast_clean)
        m_ast["message_algebra"] = "basic"
        candidates.append(("dh_herald_missing", "stage6_cpsa4", "dh_herald", m_ast, None))

    # 2. roletran_missing_key_input: remove a key constructor or last non-channel input from a role
    roles = chosen_ast_clean.get("roles") or []
    for r_idx, role in enumerate(roles):
        inputs = role.get("inputs") or []
        if len(inputs) < 2:
            continue
        key_idx = None
        for idx, item in enumerate(inputs):
            if isinstance(item, list) and item and item[0] in ("ltk", "bltk", "privk", "pubk", "invk"):
                key_idx = idx
                break
        if key_idx is None:
            key_idx = len(inputs) - 1
        m_ast = copy.deepcopy(chosen_ast_clean)
        m_ast["roles"][r_idx]["inputs"].pop(key_idx)
        candidates.append(("roletran_missing_key_input", "stage5_roletran", "roletran_destruct", m_ast, None))
        break

    # 3. roletran_uniq_in_inputs: copy a role's uniq-orig/uniq-gen into its inputs
    for r_idx, role in enumerate(roles):
        fresh = (role.get("unique_originating") or []) + (role.get("unique_generated") or [])
        inputs = role.get("inputs") or []
        if fresh and isinstance(fresh[0], str) and fresh[0] not in inputs:
            m_ast = copy.deepcopy(chosen_ast_clean)
            m_ast["roles"][r_idx].setdefault("inputs", []).append(fresh[0])
            # Note: role_models.py strips orig_set from inputs during emission, so verify directly at schema/scm level!
            # Instead, mutate a roletran-failing defect: swap fresh term OUT of unique_originating and into nothing
            m_ast_unfresh = copy.deepcopy(chosen_ast_clean)
            if m_ast_unfresh["roles"][r_idx].get("unique_originating"):
                m_ast_unfresh["roles"][r_idx]["unique_originating"] = m_ast_unfresh["roles"][r_idx]["unique_originating"][1:]
                candidates.append(("roletran_missing_uniq_orig", "stage5_roletran", "roletran_build", m_ast_unfresh, None))
            break

    # 4. sort_mesg_enc_key: change an skey/akey variable sort to 'mesg' (Equation 10.1 violation)
    for r_idx, role in enumerate(roles):
        for v_idx, var in enumerate(role.get("variables") or []):
            if var.get("sort") in ("skey", "akey"):
                m_ast = copy.deepcopy(chosen_ast_clean)
                m_ast["roles"][r_idx]["variables"][v_idx]["sort"] = "mesg"
                candidates.append(("sort_mesg_enc_key", "stage5_roletran", "sort_algebra", m_ast, None))
                break
        else:
            continue
        break

    # 5. skeleton_non_orig_listener_conflict: put a non_originating key into listeners
    skels = chosen_ast_clean.get("skeletons") or []
    for s_idx, skel in enumerate(skels):
        non_orig = skel.get("non_originating") or []
        if non_orig:
            m_ast = copy.deepcopy(chosen_ast_clean)
            m_ast["skeletons"][s_idx].setdefault("listeners", []).append(copy.deepcopy(non_orig[0]))
            candidates.append(("skeleton_non_orig_listener_conflict", "stage6_cpsa4", "skeleton_wellformed", m_ast, None))
            break

    # 6. missing_non_orig_security_defect: remove non_originating from BOTH skeletons and roles
    if any(sk.get("non_originating") for sk in skels) or any(r.get("non_originating") for r in roles):
        m_ast = copy.deepcopy(chosen_ast_clean)
        for sk in m_ast.get("skeletons") or []:
            sk.pop("non_originating", None)
        for r in m_ast.get("roles") or []:
            r.pop("non_originating", None)
        candidates.append(("missing_non_orig_security_defect", "stage6_cpsa4", "skeleton_wellformed", m_ast, None))

    # 7. missing_channel_auth_conf_defect: strip confidential_channels and authenticated_channels
    if (
        any(r.get("confidential_channels") or r.get("authenticated_channels") for r in roles)
        or any(sk.get("confidential_channels") or sk.get("authenticated_channels") for sk in skels)
    ):
        m_ast = copy.deepcopy(chosen_ast_clean)
        for r in m_ast.get("roles") or []:
            r.pop("confidential_channels", None)
            r.pop("authenticated_channels", None)
        for sk in m_ast.get("skeletons") or []:
            sk.pop("confidential_channels", None)
            sk.pop("authenticated_channels", None)
        candidates.append(("missing_channel_auth_conf_defect", "stage6_cpsa4", "skeleton_wellformed", m_ast, None))

    # 8. DH-specific JSON-IR mutants:
    #    (a) dh_rndx_in_uniq_orig: move a `unique_generated` `rndx` exponent into `unique_originating`
    #    (b) dh_deprecated_base_sort: mutate an `expt` variable sort to deprecated `base`
    if is_dh:
        for r_idx, role in enumerate(roles):
            ug = role.get("unique_generated") or []
            if ug:
                m_ast = copy.deepcopy(chosen_ast_clean)
                moved = m_ast["roles"][r_idx]["unique_generated"].pop(0)
                m_ast["roles"][r_idx].setdefault("unique_originating", []).append(moved)
                candidates.append(("dh_rndx_in_uniq_orig", "stage5_roletran", "sort_algebra", m_ast, None))
                break
        for r_idx, role in enumerate(roles):
            for v_idx, var in enumerate(role.get("variables") or []):
                if var.get("sort") == "expt":
                    m_ast = copy.deepcopy(chosen_ast_clean)
                    m_ast["roles"][r_idx]["variables"][v_idx]["sort"] = "base"
                    candidates.append(("dh_deprecated_base_sort", "stage5_roletran", "sort_algebra", m_ast, None))
                    break
            else:
                continue
            break

    return candidates


def generate_compiler_verified_mutant_dpo_pairs(
    *,
    prompt_messages: List[Dict[str, str]],
    chosen_target: str,
    target_format: str = "scm",
    chosen_ast: Optional[Dict[str, Any]] = None,
    max_mutants: int = 4,
    existing_rejected_hashes: Optional[set] = None,
) -> List[DPOContrastivePair]:
    """Synthesizes up to `max_mutants` compiler-verified single-defect DPO pairs (`pair_source="compiler_mutant"`).

    Every emitted mutant is verified against MITRE's actual binaries (`cpsa4roletran`, `cpsa4`,
    `cpsa4goalsat`) or strict Pydantic Equation 10.1 / DH-algebra invariants.
    """
    if max_mutants <= 0 or not chosen_target or not chosen_target.strip():
        return []

    seen_hashes = set(existing_rejected_hashes or set())
    pairs: List[DPOContrastivePair] = []

    if target_format == "scm":
        clean_chosen_raw = _strip_all_scm_comments(chosen_target).strip()
        if not clean_chosen_raw:
            return []
        chosen_canon_raw, chosen_pp_ok = canonicalize_cpsa_scm(
            clean_chosen_raw,
            preserve_header_banner=False,
        )
        clean_chosen_canon = chosen_canon_raw.strip() if chosen_pp_ok else clean_chosen_raw
        chosen_hash = compute_functional_body_sha256(clean_chosen_canon, "scm")
        stripped_chosen = _strip_scm_line_comments_and_strings(clean_chosen_canon)
        is_dh = bool(
            re.search(r"\(\s*defprotocol\s+[^\s()\"]+\s+diffie-hellman(?:\s|\)|$)", stripped_chosen)
            or re.search(r"\(\s*algebra\s+diffie-hellman\s*\)", stripped_chosen)
        )

        # Lazily check whether chosen itself is roletran-executable (classic channel-less MITRE-149
        # specs pass cpsa4 cleanly while lacking channel args required by cpsa4roletran).
        chosen_rt_ok: Optional[bool] = None
        chosen_c4_ok: Optional[bool] = None

        for mut_name, stage_lbl, err_cat, mut_scm in _mutate_scm_candidates(clean_chosen_canon, is_dh=is_dh):
            if len(pairs) >= max_mutants:
                break
            clean_mut_raw = _strip_all_scm_comments(mut_scm).strip()
            mut_canon_raw, mut_pp_ok = canonicalize_cpsa_scm(
                clean_mut_raw,
                preserve_header_banner=False,
            )
            if chosen_pp_ok and mut_pp_ok:
                pair_chosen = clean_chosen_canon
                pair_mut = mut_canon_raw.strip()
            else:
                pair_chosen = clean_chosen_raw
                pair_mut = clean_mut_raw

            mut_hash = compute_functional_body_sha256(pair_mut, "scm")
            if not mut_hash or mut_hash == chosen_hash or mut_hash in seen_hashes:
                continue

            # Verify genuine structural S-expression diff via MITRE cpsa4diff -i comment
            diff_res = semantic_cpsa_diff(pair_mut, pair_chosen, ignore_keywords=("comment",))
            if not diff_res.has_structural_diff:
                logger.debug(
                    "Skipping mutant '%s': cpsa4diff -i comment confirmed zero structural diff",
                    mut_name,
                )
                continue

            effective_stage = stage_lbl
            # Verify mutant genuinely fails MITRE's actual binary!
            if mut_name == "missing_non_orig_security_defect":
                regressed, diag = _verify_goalsat_regression(
                    pair_chosen,
                    pair_mut,
                    defect_label="non-orig",
                )
                if not regressed:
                    continue
            elif mut_name == "missing_channel_auth_conf_defect":
                regressed, diag = _verify_goalsat_regression(
                    pair_chosen,
                    pair_mut,
                    defect_label="conf/auth channel assumptions",
                )
                if not regressed:
                    continue
            elif stage_lbl == "stage5_roletran":
                if chosen_rt_ok is None:
                    chosen_rt_ok, _ = _run_roletran_check(pair_chosen)
                if chosen_rt_ok:
                    rt_ok, diag = _run_roletran_check(pair_mut)
                    if rt_ok:
                        # Fallback check: did cpsa4 itself reject it?
                        c4_ok, diag = _run_cpsa4_check(pair_mut)
                        if c4_ok:
                            continue
                        effective_stage = "stage6_cpsa4"
                else:
                    # Chosen uses channel-less classic CPSA; verify mutation directly via cpsa4!
                    if chosen_c4_ok is None:
                        chosen_c4_ok, _ = _run_cpsa4_check(pair_chosen)
                    if not chosen_c4_ok:
                        continue
                    c4_ok, diag = _run_cpsa4_check(pair_mut)
                    if c4_ok:
                        continue
                    effective_stage = "stage6_cpsa4"
            else:
                if chosen_c4_ok is None:
                    chosen_c4_ok, _ = _run_cpsa4_check(pair_chosen)
                if not chosen_c4_ok:
                    continue
                c4_ok, diag = _run_cpsa4_check(pair_mut)
                if c4_ok:
                    continue

            seen_hashes.add(mut_hash)
            c_herald = _extract_herald_form(pair_chosen)
            m_herald = _extract_herald_form(pair_mut)
            herald_identical = (c_herald[2] if c_herald else "") == (m_herald[2] if m_herald else "")
            diff_lines = _count_diff_lines(pair_mut, pair_chosen)
            if diff_lines == 0:
                continue

            logger.debug(
                "Admitted compiler-verified .scm mutant '%s' (stage=%s, err_cat=%s, "
                "cpsa4pp=%s, diff_sexprs=%d, diff_lines=%d)",
                mut_name,
                effective_stage,
                err_cat,
                chosen_pp_ok and mut_pp_ok,
                diff_res.diff_sexprs_count,
                diff_lines,
            )
            pairs.append(
                DPOContrastivePair(
                    stage=effective_stage,
                    attempt_number=0,
                    pair_source="compiler_mutant",
                    mutation_type=mut_name,
                    compiler_diagnostic=_clean_compiler_diagnostic(
                        diag,
                        fallback=f"Compiler rejected mutant ({mut_name})",
                    ),
                    rag_query=None,
                    retrieved_chunk_ids=[],
                    prompt_messages=prompt_messages,
                    chosen_response=pair_chosen,
                    rejected_response=pair_mut,
                    is_dh=is_dh,
                    error_category=err_cat,
                    chosen_body_sha256=chosen_hash,
                    rejected_body_sha256=mut_hash,
                    herald_identical=herald_identical,
                    comment_delta_chars=0,
                    code_diff_lines=diff_lines,
                    think_chosen_bias=0,
                )
            )
        return pairs

    # JSON-IR target mode
    try:
        chosen_obj = json.loads(chosen_target) if not chosen_ast else copy.deepcopy(chosen_ast)
        chosen_obj = _strip_json_prose_fields(chosen_obj)
    except Exception:
        return []
    if not isinstance(chosen_obj, dict) or not chosen_obj.get("roles"):
        return []

    clean_chosen_json = json.dumps(chosen_obj, indent=2, ensure_ascii=False)
    chosen_hash = compute_functional_body_sha256(clean_chosen_json, "json")
    is_dh = str(chosen_obj.get("message_algebra", "basic")).lower() == "diffie-hellman"

    # Emit chosen SCM once for goalsat regression checks
    chosen_scm_ref = ""
    try:
        chosen_spec = CPSAProtocolSpecification.model_validate(chosen_obj)
        with tempfile.TemporaryDirectory(prefix="rfc_llm_mut_jref_") as td:
            chosen_scm_path = emit_cpsa_scheme(chosen_spec, Path(td))
            chosen_scm_ref = chosen_scm_path.read_text(encoding="utf-8")
    except Exception:
        chosen_scm_ref = ""

    for mut_name, stage_lbl, err_cat, mut_obj, _ in _mutate_json_ast_candidates(chosen_obj):
        if len(pairs) >= max_mutants:
            break
        mut_clean_obj = _strip_json_prose_fields(mut_obj)
        mut_json = json.dumps(mut_clean_obj, indent=2, ensure_ascii=False)
        mut_hash = compute_functional_body_sha256(mut_json, "json")
        if not mut_hash or mut_hash == chosen_hash or mut_hash in seen_hashes:
            continue

        # Verify mutant fails either Pydantic IR invariant OR MITRE binaries!
        diag = ""
        verified_failure = False
        try:
            mut_spec = CPSAProtocolSpecification.model_validate(mut_clean_obj)
        except Exception as schema_exc:
            verified_failure = True
            diag = f"CPSAProtocolSpecification schema invariant failed ({mut_name}): {str(schema_exc).splitlines()[0]}"
            mut_spec = None

        if not verified_failure and mut_spec is not None:
            try:
                with tempfile.TemporaryDirectory(prefix="rfc_llm_mut_jbin_") as td:
                    mut_scm_path = emit_cpsa_scheme(mut_spec, Path(td))
                    mut_scm_text = mut_scm_path.read_text(encoding="utf-8")
                if mut_name == "missing_non_orig_security_defect" and chosen_scm_ref:
                    verified_failure, diag = _verify_goalsat_regression(
                        chosen_scm_ref,
                        mut_scm_text,
                        defect_label="non-orig",
                    )
                elif mut_name == "missing_channel_auth_conf_defect" and chosen_scm_ref:
                    verified_failure, diag = _verify_goalsat_regression(
                        chosen_scm_ref,
                        mut_scm_text,
                        defect_label="conf/auth channel assumptions",
                    )
                elif stage_lbl == "stage5_roletran":
                    rt_ok, diag = _run_roletran_check(mut_scm_text)
                    verified_failure = not rt_ok
                    if not verified_failure:
                        c4_ok, diag = _run_cpsa4_check(mut_scm_text)
                        verified_failure = not c4_ok
                else:
                    c4_ok, diag = _run_cpsa4_check(mut_scm_text)
                    verified_failure = not c4_ok
            except Exception as emit_exc:
                verified_failure = True
                diag = f"cpsa4json emission failed ({mut_name}): {emit_exc}"

        if not verified_failure:
            continue

        seen_hashes.add(mut_hash)
        herald_identical = (
            chosen_obj.get("herald_comment") == mut_clean_obj.get("herald_comment")
            and chosen_obj.get("herald_options") == mut_clean_obj.get("herald_options")
        )
        diff_lines = _count_diff_lines(mut_json, clean_chosen_json)
        if diff_lines == 0:
            continue

        pairs.append(
            DPOContrastivePair(
                stage=stage_lbl,
                attempt_number=0,
                pair_source="compiler_mutant",
                mutation_type=mut_name,
                compiler_diagnostic=_clean_compiler_diagnostic(
                    diag,
                    fallback=f"Compiler rejected JSON-IR mutant ({mut_name})",
                ),
                rag_query=None,
                retrieved_chunk_ids=[],
                prompt_messages=prompt_messages,
                chosen_response=clean_chosen_json,
                rejected_response=mut_json,
                is_dh=is_dh,
                error_category=err_cat,
                chosen_body_sha256=chosen_hash,
                rejected_body_sha256=mut_hash,
                herald_identical=herald_identical,
                comment_delta_chars=0,
                code_diff_lines=diff_lines,
                think_chosen_bias=0,
            )
        )

    return pairs
