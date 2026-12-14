"""MITRE-Native CPSA 4.4.9 Security Goal (`defgoal`) & `cpsa4goalsat` Verification Engine.

Deterministically synthesizes MITRE CPSA 4.4.9 first-order security goals (`defgoal`,
per *CPSA Security Goals, Rules, Lemmas, and Shape Analysis Sentences Manual* Table 7.1)
from a verified `.scm` file, executes MITRE's `cpsa4` and `cpsa4goalsat` binaries,
and enforces strict non-vacuity checks on `(false)` secrecy proofs.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Set, Tuple

from pydantic import BaseModel, Field

from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.system_config import SYSTEM_CONFIG

logger = get_pipeline_logger("mitre_goal_verifier")

__all__ = [
    "MITREGoalOutcome",
    "MITREGoalVerificationReport",
    "generate_mitre_goals_scm",
    "parse_goalsat_output",
    "execute_mitre_goal_verification",
]

_CPSA_RESERVED_TOKENS: Set[str] = {
    "enc", "hash", "cat", "pubk", "privk", "invk", "ltk", "bltk",
    "exp", "gen", "mul", "rec", "one", "send", "recv", "load", "stor",
    "p", "prec", "leads-to", "non", "pnon", "uniq", "uniq-at", "ugen", "ugen-at",
    "conf", "auth", "fact", "gen-st", "and", "or", "false", "implies", "forall", "exists",
}


class MITREGoalOutcome(BaseModel):
    """Result of evaluating a single MITRE CPSA 4.4.9 `(defgoal ...)` via `cpsa4` + `cpsa4goalsat`."""

    goal_index: int = Field(..., description="0-based goal index in `<stem>_goals.scm`")
    goal_kind: Literal["authentication", "principal_agreement", "secrecy"]
    pov_role: str = Field(..., description="Point-of-view participant role tested by this goal")
    target_description: str = Field(..., description="Human-readable summary of the formal property tested")
    goal_sexpr: str = Field(..., description="Exact MITRE CPSA `(defgoal ...)` S-expression")
    root_label: Optional[int] = Field(default=None, description="CPSA root skeleton label reported by `cpsa4goalsat`")
    satisfied: bool = Field(default=False, description="True iff MITRE `cpsa4goalsat` proved the goal AND it is non-vacuous")
    raw_goalsat_satisfied: bool = Field(default=False, description="Raw `cpsa4goalsat` satisfaction before non-vacuity check")
    vacuous: bool = Field(default=False, description="True iff a `(false)` secrecy goal had 0 counterexamples only because its base POV had 0 realized shapes")
    counterexample_labels: List[int] = Field(default_factory=list, description="Counterexample shape labels reported by `cpsa4goalsat`")
    verdict: str = Field(..., description="SATISFIED | COUNTEREXAMPLE_FOUND | SECRECY_PROVED | SECRECY_VACUOUS | SECRECY_LEAKED | ERROR")


class MITREGoalVerificationReport(BaseModel):
    """Authoritative MITRE `defgoal` + `cpsa4goalsat` verification report."""

    executed: bool = Field(default=False)
    goals_scm_path: Optional[str] = Field(default=None)
    goals_txt_path: Optional[str] = Field(default=None)
    goalsat_txt_path: Optional[str] = Field(default=None)
    goals_count: int = Field(default=0)
    satisfied_count: int = Field(default=0)
    counterexample_count: int = Field(default=0)
    vacuous_count: int = Field(default=0)
    overall_status: str = Field(default="NO_GOALS_GENERATED")
    goals: List[MITREGoalOutcome] = Field(default_factory=list)
    error_message: Optional[str] = Field(default=None)


def _split_top_level_sexprs(content: str) -> List[str]:
    """Splits CPSA Scheme text into balanced top-level S-expressions."""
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


def _split_sexpr_items(inner: str) -> List[str]:
    """Splits the interior of an S-expression into balanced child tokens/lists."""
    items: List[str] = []
    n = len(inner)
    i = 0
    while i < n:
        ch = inner[i]
        if ch.isspace():
            i += 1
            continue
        if ch == ";":
            while i < n and inner[i] != "\n":
                i += 1
            continue
        if ch == '"':
            start = i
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
            items.append(inner[start:i])
            continue
        if ch == "(":
            start = i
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
            items.append(inner[start:i])
            continue
        start = i
        while i < n and not inner[i].isspace() and inner[i] not in "();\"":
            i += 1
        items.append(inner[start:i])
    return items


def _unwrap_sexpr(sexpr: str) -> List[str]:
    s = sexpr.strip()
    if s.startswith("(") and s.endswith(")"):
        return _split_sexpr_items(s[1:-1])
    return [s] if s else []


def _extract_atoms_in_sexpr(sexpr: str) -> Set[str]:
    """Extracts all unquoted identifier atoms in a CPSA term S-expression."""
    atoms: Set[str] = set()
    s = sexpr.strip()
    if not s:
        return atoms
    if s.startswith('"') and s.endswith('"'):
        return atoms
    if s.startswith("(") and s.endswith(")"):
        parts = _unwrap_sexpr(s)
        for p in parts[1:]:
            atoms |= _extract_atoms_in_sexpr(p)
        return atoms
    if s not in _CPSA_RESERVED_TOKENS and not s.isdigit():
        atoms.add(s)
    return atoms


def _parse_vars_clause(vars_sexpr: str) -> Dict[str, str]:
    """Parses `(vars (a b name) (n text) ...)` into `{var: sort}` preserving declaration order."""
    result: Dict[str, str] = {}
    items = _unwrap_sexpr(vars_sexpr)
    if not items or items[0] != "vars":
        return result
    for group in items[1:]:
        toks = _unwrap_sexpr(group)
        if len(toks) >= 2:
            sort_name = toks[-1]
            for v in toks[:-1]:
                result[v] = sort_name
    return result


def _parse_defprotocol(defproto_sexpr: str) -> Tuple[str, Dict[str, Dict[str, Any]]]:
    """Extracts `(protocol_name, roles_dict)` from a `(defprotocol ...)` S-expression."""
    items = _unwrap_sexpr(defproto_sexpr)
    if len(items) < 3 or items[0] != "defprotocol":
        return "", {}
    proto_name = items[1]
    roles: Dict[str, Dict[str, Any]] = {}
    for form in items[3:]:
        parts = _unwrap_sexpr(form)
        if not parts or parts[0] != "defrole" or len(parts) < 4:
            continue
        role_name = parts[1]
        var_sorts: Dict[str, str] = {}
        trace_events: List[str] = []
        for clause in parts[2:]:
            c_parts = _unwrap_sexpr(clause)
            if not c_parts:
                continue
            if c_parts[0] == "vars":
                var_sorts = _parse_vars_clause(clause)
            elif c_parts[0] == "trace":
                trace_events = list(c_parts[1:])
        first_pos: Dict[str, int] = {}
        for idx, ev in enumerate(trace_events):
            for atom in _extract_atoms_in_sexpr(ev):
                if atom in var_sorts and atom not in first_pos:
                    first_pos[atom] = idx
        roles[role_name] = {
            "role_name": role_name,
            "var_sorts": var_sorts,
            "trace_len": len(trace_events),
            "first_pos": first_pos,
        }
    return proto_name, roles


def _parse_defskeleton(skel_sexpr: str, roles: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Parses a top-level `(defskeleton <proto> ...)` S-expression from a `.scm` file."""
    items = _unwrap_sexpr(skel_sexpr)
    if len(items) < 3 or items[0] != "defskeleton":
        return None
    proto_name = items[1]
    var_sorts: Dict[str, str] = {}
    strands: List[Dict[str, Any]] = []
    listeners: List[str] = []
    non_orig: List[str] = []
    pen_non_orig: List[str] = []
    uniq_orig: List[str] = []
    uniq_gen: List[str] = []
    conf: List[str] = []
    auth: List[str] = []
    facts: List[List[str]] = []

    for clause in items[2:]:
        c_parts = _unwrap_sexpr(clause)
        if not c_parts:
            continue
        kw = c_parts[0]
        if kw == "vars":
            var_sorts = _parse_vars_clause(clause)
        elif kw in ("defstrand", "defstrandmax"):
            if len(c_parts) < 2:
                continue
            role_name = c_parts[1]
            role_info = roles.get(role_name)
            if kw == "defstrand" and len(c_parts) >= 3 and c_parts[2].isdigit():
                height = int(c_parts[2])
                maplet_forms = c_parts[3:]
            else:
                height = int(role_info["trace_len"]) if role_info else 1
                maplet_forms = c_parts[2:]
            maplets: Dict[str, str] = {}
            for mf in maplet_forms:
                mp = _unwrap_sexpr(mf)
                if len(mp) == 2:
                    maplets[mp[0]] = mp[1]
            strands.append({
                "role_name": role_name,
                "height": height,
                "maplets": maplets,
            })
        elif kw == "deflistener" and len(c_parts) >= 2:
            listeners.append(c_parts[1])
        elif kw == "non-orig":
            non_orig.extend(c_parts[1:])
        elif kw == "pen-non-orig":
            pen_non_orig.extend(c_parts[1:])
        elif kw == "uniq-orig":
            uniq_orig.extend(c_parts[1:])
        elif kw == "uniq-gen":
            uniq_gen.extend(c_parts[1:])
        elif kw == "conf":
            conf.extend(c_parts[1:])
        elif kw == "auth":
            auth.extend(c_parts[1:])
        elif kw == "facts":
            for f_item in c_parts[1:]:
                fp = _unwrap_sexpr(f_item)
                if fp:
                    facts.append(fp)

    if not strands:
        return None
    return {
        "protocol_name": proto_name,
        "var_sorts": var_sorts,
        "strands": strands,
        "listeners": listeners,
        "non_orig": non_orig,
        "pen_non_orig": pen_non_orig,
        "uniq_orig": uniq_orig,
        "uniq_gen": uniq_gen,
        "conf": conf,
        "auth": auth,
        "facts": facts,
    }


def _format_forall_decls(
    used_vars: Set[str],
    var_sorts: Dict[str, str],
    strand_vars: List[str],
) -> str:
    """Formats `((a b name) (n text) (z0 strd))` grouping by CPSA sort."""
    sort_groups: Dict[str, List[str]] = {}
    for v, s in var_sorts.items():
        if v in used_vars:
            sort_groups.setdefault(s, []).append(v)
    chunks = [f"({' '.join(vlist)} {s})" for s, vlist in sort_groups.items()]
    if strand_vars:
        chunks.append(f"({' '.join(strand_vars)} strd)")
    return f"({' '.join(chunks)})"


def _build_antecedent_for_skeleton(
    skel: Dict[str, Any],
    roles: Dict[str, Dict[str, Any]],
) -> Optional[Tuple[List[str], List[str], Set[str], Dict[str, str]]]:
    """Builds `(antecedent_conjuncts, strand_vars, referenced_vars, primary_strand_param_to_term)`."""
    var_sorts: Dict[str, str] = skel["var_sorts"]
    conjuncts: List[str] = []
    strand_vars: List[str] = []
    bound_skel_vars: Set[str] = set()
    primary_param_to_term: Dict[str, str] = {}

    # Collect all skeleton vars referenced in assumptions + listeners so implicit identity bindings are attached
    assumption_vars: Set[str] = set()
    for term_list in (
        skel["non_orig"],
        skel["pen_non_orig"],
        skel["uniq_orig"],
        skel["uniq_gen"],
        skel["conf"],
        skel["auth"],
        skel["listeners"],
    ):
        for t in term_list:
            assumption_vars |= _extract_atoms_in_sexpr(t)
    for fact_parts in skel["facts"]:
        for arg in fact_parts[1:]:
            assumption_vars |= _extract_atoms_in_sexpr(arg)

    for s_idx, strand in enumerate(skel["strands"]):
        z_var = f"z{s_idx}"
        strand_vars.append(z_var)
        r_name = strand["role_name"]
        height = strand["height"]
        role_info = roles.get(r_name)
        if not role_info or height <= 0:
            return None
        conjuncts.append(f'(p "{r_name}" {z_var} {height})')
        first_pos: Dict[str, int] = role_info["first_pos"]
        role_vars: Dict[str, str] = role_info["var_sorts"]

        emitted_params: Set[str] = set()
        for r_param, skel_term in strand["maplets"].items():
            if r_param not in first_pos or first_pos[r_param] >= height:
                continue
            term_atoms = _extract_atoms_in_sexpr(skel_term)
            if not term_atoms.issubset(set(var_sorts.keys())):
                continue
            conjuncts.append(f'(p "{r_name}" "{r_param}" {z_var} {skel_term})')
            emitted_params.add(r_param)
            bound_skel_vars |= term_atoms
            if s_idx == 0:
                primary_param_to_term[r_param] = skel_term

        # Also bind implicit matching-name variables needed by assumptions or shared name/akey agreement
        for r_param, r_sort in role_vars.items():
            if r_param in emitted_params:
                continue
            if r_param not in first_pos or first_pos[r_param] >= height:
                continue
            if r_param in var_sorts and (r_param in assumption_vars or r_sort in ("name", "akey")):
                conjuncts.append(f'(p "{r_name}" "{r_param}" {z_var} {r_param})')
                emitted_params.add(r_param)
                bound_skel_vars.add(r_param)
                if s_idx == 0:
                    primary_param_to_term[r_param] = r_param

    # Add listener predicates: (p "" z_l 1) (p "" "x" z_l <term>) per MITRE Manual §2.3 & Fig. 4
    for l_term in skel["listeners"]:
        z_l = f"z{len(strand_vars)}"
        strand_vars.append(z_l)
        term_atoms = _extract_atoms_in_sexpr(l_term)
        if not term_atoms.issubset(set(var_sorts.keys())):
            return None
        conjuncts.append(f'(p "" {z_l} 1)')
        conjuncts.append(f'(p "" "x" {z_l} {l_term})')
        bound_skel_vars |= term_atoms

    # Add origination / channel / fact assumptions only when all referenced vars are bound in strand/listener predicates
    for t in skel["non_orig"]:
        if _extract_atoms_in_sexpr(t).issubset(bound_skel_vars):
            conjuncts.append(f"(non {t})")
    for t in skel["pen_non_orig"]:
        if _extract_atoms_in_sexpr(t).issubset(bound_skel_vars):
            conjuncts.append(f"(pnon {t})")
    for t in skel["uniq_orig"]:
        if _extract_atoms_in_sexpr(t).issubset(bound_skel_vars):
            conjuncts.append(f"(uniq {t})")
    for t in skel["uniq_gen"]:
        if _extract_atoms_in_sexpr(t).issubset(bound_skel_vars):
            conjuncts.append(f"(ugen {t})")
    for t in skel["conf"]:
        if _extract_atoms_in_sexpr(t).issubset(bound_skel_vars):
            conjuncts.append(f"(conf {t})")
    for t in skel["auth"]:
        if _extract_atoms_in_sexpr(t).issubset(bound_skel_vars):
            conjuncts.append(f"(auth {t})")
    for fp in skel["facts"]:
        f_atoms: Set[str] = set()
        for arg in fp[1:]:
            f_atoms |= _extract_atoms_in_sexpr(arg)
        if f_atoms.issubset(bound_skel_vars):
            conjuncts.append(f"(fact {' '.join(fp)})")

    return conjuncts, strand_vars, bound_skel_vars, primary_param_to_term


def generate_mitre_goals_scm(scm_path: Path) -> Tuple[str, List[Dict[str, Any]]]:
    """Deterministically synthesizes `<stem>_goals.scm` from a verified `.scm` file.

    Returns `(goals_scm_text, goal_specs)` where `goal_specs` aligns 1-to-1 with the
    ordered `(defgoal ...)` forms emitted into `goals_scm_text`.
    """
    raw_scm = scm_path.read_text(encoding="utf-8", errors="replace")
    top_blocks = _split_top_level_sexprs(raw_scm)

    herald_block: Optional[str] = None
    defproto_block: Optional[str] = None
    skel_blocks: List[str] = []

    for blk in top_blocks:
        head = _unwrap_sexpr(blk)
        if not head:
            continue
        if head[0] == "herald" and herald_block is None:
            herald_block = blk
        elif head[0] == "defprotocol" and defproto_block is None:
            defproto_block = blk
        elif head[0] == "defskeleton":
            skel_blocks.append(blk)

    if not defproto_block:
        return "", []

    proto_name, roles = _parse_defprotocol(defproto_block)
    if not proto_name or not roles:
        return "", []

    goal_specs: List[Dict[str, Any]] = []
    goal_forms: List[str] = []

    for skel_blk in skel_blocks:
        skel = _parse_defskeleton(skel_blk, roles)
        if skel is None:
            continue
        built = _build_antecedent_for_skeleton(skel, roles)
        if built is None:
            continue
        antec_conjuncts, strand_vars, bound_vars, primary_param_to_term = built
        if not antec_conjuncts:
            continue
        pov_role = skel["strands"][0]["role_name"]
        forall_str = _format_forall_decls(bound_vars, skel["var_sorts"], strand_vars)
        antec_expr = antec_conjuncts[0] if len(antec_conjuncts) == 1 else f"(and {' '.join(antec_conjuncts)})"

        # Case A: Secrecy listener skeleton -> `(false)` conclusion (MITRE Manual §4.2)
        if skel["listeners"]:
            sec_terms = ", ".join(skel["listeners"])
            goal_sexpr = (
                f"(defgoal {proto_name}\n"
                f"  (forall {forall_str}\n"
                f"    (implies\n"
                f"      {antec_expr}\n"
                f"      (false))))"
            )
            goal_specs.append({
                "goal_index": len(goal_specs),
                "goal_kind": "secrecy",
                "pov_role": pov_role,
                "target_description": f"Secrecy of {sec_terms} from POV '{pov_role}'",
                "goal_sexpr": goal_sexpr,
                "listener_terms": list(skel["listeners"]),
            })
            goal_forms.append(goal_sexpr)
            continue

        # Case B: Single-strand participant POV skeleton -> Peer Authentication + Principal/Key Agreement
        if len(skel["strands"]) != 1:
            continue
        other_roles = [r_name for r_name in roles if r_name != pov_role and roles[r_name]["trace_len"] >= 1]
        if not other_roles:
            continue

        peer_z = f"z{len(strand_vars)}"
        # B1: Peer Authentication / Liveness Goal (at least one honest counterparty strand executed)
        auth_disjuncts = [
            f'(exists (({peer_z} strd)) (p "{other_r}" {peer_z} 1))'
            for other_r in other_roles
        ]
        auth_concl = auth_disjuncts[0] if len(auth_disjuncts) == 1 else f"(or {' '.join(auth_disjuncts)})"
        auth_sexpr = (
            f"(defgoal {proto_name}\n"
            f"  (forall {forall_str}\n"
            f"    (implies\n"
            f"      {antec_expr}\n"
            f"      {auth_concl})))"
        )
        goal_specs.append({
            "goal_index": len(goal_specs),
            "goal_kind": "authentication",
            "pov_role": pov_role,
            "target_description": f"Peer authentication for POV '{pov_role}' (requires honest {'/'.join(other_roles)} strand)",
            "goal_sexpr": auth_sexpr,
        })
        goal_forms.append(auth_sexpr)

        # B2: Principal / Key Agreement Goal (Lowe MITM / Unknown Key Share check per MITRE Manual §4.1)
        pov_role_sorts = roles[pov_role]["var_sorts"]
        agree_disjuncts: List[str] = []
        agreed_param_names: Set[str] = set()
        for other_r in other_roles:
            other_info = roles[other_r]
            other_sorts = other_info["var_sorts"]
            other_first_pos = other_info["first_pos"]
            shared_bindings: List[Tuple[str, str, int]] = []
            for p_name, skel_term in primary_param_to_term.items():
                if (
                    p_name in other_sorts
                    and p_name in other_first_pos
                    and pov_role_sorts.get(p_name) in ("name", "akey")
                    and other_sorts.get(p_name) == pov_role_sorts.get(p_name)
                    and skel_term in bound_vars
                    and skel["var_sorts"].get(skel_term) == other_sorts.get(p_name)
                ):
                    shared_bindings.append((p_name, skel_term, other_first_pos[p_name]))
            if shared_bindings:
                min_h = max(1, max(pos + 1 for _, _, pos in shared_bindings))
                if min_h <= other_info["trace_len"]:
                    preds = [f'(p "{other_r}" {peer_z} {min_h})']
                    for p_name, skel_term, _ in shared_bindings:
                        preds.append(f'(p "{other_r}" "{p_name}" {peer_z} {skel_term})')
                        agreed_param_names.add(p_name)
                    agree_disjuncts.append(f"(exists (({peer_z} strd)) (and {' '.join(preds)}))")

        if agree_disjuncts:
            agree_concl = agree_disjuncts[0] if len(agree_disjuncts) == 1 else f"(or {' '.join(agree_disjuncts)})"
            agree_sexpr = (
                f"(defgoal {proto_name}\n"
                f"  (forall {forall_str}\n"
                f"    (implies\n"
                f"      {antec_expr}\n"
                f"      {agree_concl})))"
            )
            params_desc = ", ".join(sorted(agreed_param_names))
            goal_specs.append({
                "goal_index": len(goal_specs),
                "goal_kind": "principal_agreement",
                "pov_role": pov_role,
                "target_description": f"Principal/key agreement for POV '{pov_role}' on ({params_desc})",
                "goal_sexpr": agree_sexpr,
            })
            goal_forms.append(agree_sexpr)

    if not goal_forms:
        return "", []

    parts: List[str] = []
    if herald_block:
        parts.append(herald_block)
    parts.append(defproto_block)
    parts.extend(goal_forms)
    return "\n\n".join(parts) + "\n", goal_specs


def parse_goalsat_output(goalsat_stdout: str) -> List[Tuple[int, List[int]]]:
    """Parses MITRE `cpsa4goalsat` output lines like `(0)`, `(2 3 5)` into `[(root_label, [ce_labels...])]`."""
    results: List[Tuple[int, List[int]]] = []
    for block in _split_top_level_sexprs(goalsat_stdout or ""):
        toks = _unwrap_sexpr(block)
        if not toks:
            continue
        try:
            nums = [int(t) for t in toks]
        except ValueError:
            continue
        results.append((nums[0], nums[1:]))
    return results


def _run_subprocess_with_hard_timeout(
    cmd: List[str],
    *,
    cwd: Path,
    env: Dict[str, str],
    timeout_seconds: float,
    stdin_text: Optional[str] = None,
) -> Tuple[int, str, str]:
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout_str, stderr_str = proc.communicate(input=stdin_text, timeout=timeout_seconds)
        return proc.returncode, stdout_str or "", stderr_str or ""
    except subprocess.TimeoutExpired as exc:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.kill()
            proc.communicate(timeout=2.0)
        except Exception:
            pass
        raise TimeoutError(f"Command {' '.join(cmd)} timed out after {timeout_seconds:.0f}s") from exc


def _parse_goals_txt_counterexamples(goals_txt: str) -> List[Tuple[int, List[int]]]:
    """Parses `<stem>_goals.txt` directly to capture EVERY counterexample shape label per root
    — INCLUDING when a root skeleton itself is a realized `(shape)` annotated with `(satisfies (no ...))`,
    which MITRE `cpsa4goalsat` prints as `(root)` identically to a satisfied root!
    """
    blocks = _split_top_level_sexprs(goals_txt or "")
    roots_order: List[int] = []
    root_ce_map: Dict[int, List[int]] = {}
    label_to_root: Dict[int, int] = {}

    for blk in blocks:
        if not blk.startswith("(defskeleton"):
            continue
        lbl_m = re.search(r"\(\s*label\s+(\d+)\s*\)", blk)
        if not lbl_m:
            continue
        lbl = int(lbl_m.group(1))
        par_m = re.search(r"\(\s*parent\s+(\d+)\s*\)", blk)
        if par_m is None:
            root_lbl = lbl
            label_to_root[lbl] = root_lbl
            if root_lbl not in root_ce_map:
                roots_order.append(root_lbl)
                root_ce_map[root_lbl] = []
        else:
            parent_lbl = int(par_m.group(1))
            root_lbl = label_to_root.get(parent_lbl, parent_lbl)
            label_to_root[lbl] = root_lbl
            if root_lbl not in root_ce_map:
                roots_order.append(root_lbl)
                root_ce_map[root_lbl] = []

        # Inspect `(satisfies ...)` clause on any realized shape (root OR descendant!)
        sat_m = re.search(r"\(\s*satisfies\b", blk)
        if sat_m:
            sub_blocks = _split_top_level_sexprs(blk[sat_m.start() :])
            if sub_blocks and re.search(r"\(\s*no\b", sub_blocks[0]):
                if lbl not in root_ce_map[root_lbl]:
                    root_ce_map[root_lbl].append(lbl)

    return [(r, root_ce_map[r]) for r in roots_order]


def execute_mitre_goal_verification(
    scm_path: Path,
    output_dir: Optional[Path] = None,
    shapes_analysis: Optional[Dict[str, Any]] = None,
    timeout_seconds: Optional[int] = None,
) -> MITREGoalVerificationReport:
    """Generates `<stem>_goals.scm` and verifies every synthesized `defgoal` using MITRE's
    `cpsa4` and `cpsa4goalsat` binaries with strict non-vacuity enforcement on secrecy goals.
    """
    scm_path = Path(scm_path).resolve()
    target_dir = (Path(output_dir) if output_dir is not None else scm_path.parent).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = scm_path.stem

    goals_scm_text, goal_specs = generate_mitre_goals_scm(scm_path)
    if not goals_scm_text or not goal_specs:
        return MITREGoalVerificationReport(
            executed=False,
            overall_status="NO_GOALS_GENERATED",
            error_message="No synthesizable defgoals could be extracted from the .scm file.",
        )

    cpsa4_bin = getattr(SYSTEM_CONFIG, "CPSA4_BIN", None)
    goalsat_bin = getattr(SYSTEM_CONFIG, "CPSA4GOALSAT_BIN", None)
    if not cpsa4_bin or not Path(cpsa4_bin).exists() or not goalsat_bin or not Path(goalsat_bin).exists():
        return MITREGoalVerificationReport(
            executed=False,
            goals_count=len(goal_specs),
            overall_status="EXECUTION_FAILED",
            error_message="MITRE cpsa4 or cpsa4goalsat binary not found.",
        )

    goals_scm_path = (target_dir / f"{stem}_goals.scm").resolve()
    goals_txt_path = (target_dir / f"{stem}_goals.txt").resolve()
    goalsat_txt_path = (target_dir / f"{stem}_goalsat.txt").resolve()
    goals_scm_path.write_text(goals_scm_text, encoding="utf-8")

    env = os.environ.copy()
    env["PATH"] = f"{SYSTEM_CONFIG.CABAL_BIN_DIR}:{env.get('PATH', '')}"
    budget = float(timeout_seconds if timeout_seconds and timeout_seconds > 0 else getattr(SYSTEM_CONFIG, "CPSA_TIMEOUT_SECONDS", 15))

    try:
        rc_cpsa, out_cpsa, err_cpsa = _run_subprocess_with_hard_timeout(
            [str(cpsa4_bin), "+RTS", "-M512m", "-N", "-RTS", str(goals_scm_path)],
            cwd=target_dir,
            env=env,
            timeout_seconds=budget,
        )
        if rc_cpsa != 0:
            err_msg = (err_cpsa or out_cpsa).strip()
            logger.warning("MITRE defgoal cpsa4 execution failed for '%s': %s", stem, err_msg)
            return MITREGoalVerificationReport(
                executed=False,
                goals_scm_path=str(goals_scm_path),
                goals_count=len(goal_specs),
                overall_status="EXECUTION_FAILED",
                error_message=f"cpsa4 defgoal run failed: {err_msg}",
            )
        goals_txt_path.write_text(out_cpsa, encoding="utf-8")

        rc_gs, out_gs, err_gs = _run_subprocess_with_hard_timeout(
            [str(goalsat_bin)],
            cwd=target_dir,
            env=env,
            timeout_seconds=min(10.0, budget),
            stdin_text=out_cpsa,
        )
        if rc_gs != 0:
            err_msg = (err_gs or out_gs).strip()
            logger.warning("MITRE cpsa4goalsat failed for '%s': %s", stem, err_msg)
            return MITREGoalVerificationReport(
                executed=False,
                goals_scm_path=str(goals_scm_path),
                goals_txt_path=str(goals_txt_path),
                goals_count=len(goal_specs),
                overall_status="EXECUTION_FAILED",
                error_message=f"cpsa4goalsat failed: {err_msg}",
            )
        goalsat_txt_path.write_text(out_gs, encoding="utf-8")
    except Exception as exc:
        logger.warning("MITRE defgoal verification failed for '%s': %s", stem, exc)
        return MITREGoalVerificationReport(
            executed=False,
            goals_scm_path=str(goals_scm_path),
            goals_count=len(goal_specs),
            overall_status="EXECUTION_FAILED",
            error_message=str(exc),
        )

    parsed_goalsat = parse_goalsat_output(out_gs)
    parsed_txt_ce = dict(_parse_goals_txt_counterexamples(out_cpsa))

    # Determine realized base participant POV roles for strict non-vacuity enforcement on secrecy goals
    realized_roles: Set[str] = set()
    any_base_pov_realized = False
    if shapes_analysis:
        for outcome in shapes_analysis.get("per_preskeleton_outcomes", []):
            if outcome.get("skeleton_type") == "participant_pov" and outcome.get("realized_shapes_count", 0) > 0:
                any_base_pov_realized = True
                if outcome.get("pov_role"):
                    realized_roles.add(str(outcome["pov_role"]))

    outcomes: List[MITREGoalOutcome] = []
    for idx, gspec in enumerate(goal_specs):
        root_lbl: Optional[int] = None
        ce_labels: List[int] = []
        raw_sat = False
        if idx < len(parsed_goalsat):
            root_lbl, gs_ce = parsed_goalsat[idx]
            txt_ce = parsed_txt_ce.get(root_lbl, [])
            # Merge descendant counterexamples from cpsa4goalsat AND root/descendant `(satisfies (no ...))` from goals.txt
            merged_ce = list(gs_ce)
            for lbl in txt_ce:
                if lbl not in merged_ce:
                    merged_ce.append(lbl)
            ce_labels = merged_ce
            raw_sat = len(ce_labels) == 0

        kind = gspec["goal_kind"]
        pov_role = gspec["pov_role"]
        vacuous = False
        if kind == "secrecy":
            if raw_sat:
                # Non-vacuity check: base POV for this role MUST have realized >= 1 shape
                base_realized = (
                    (pov_role in realized_roles)
                    if realized_roles
                    else (any_base_pov_realized if shapes_analysis is not None else True)
                )
                if not base_realized:
                    vacuous = True
                    satisfied = False
                    verdict = "SECRECY_VACUOUS"
                else:
                    satisfied = True
                    verdict = "SECRECY_PROVED"
            else:
                satisfied = False
                verdict = "SECRECY_LEAKED"
        else:
            satisfied = raw_sat
            verdict = "SATISFIED" if raw_sat else "COUNTEREXAMPLE_FOUND"

        outcomes.append(
            MITREGoalOutcome(
                goal_index=idx,
                goal_kind=kind,
                pov_role=pov_role,
                target_description=gspec["target_description"],
                goal_sexpr=gspec["goal_sexpr"],
                root_label=root_lbl,
                satisfied=satisfied,
                raw_goalsat_satisfied=raw_sat,
                vacuous=vacuous,
                counterexample_labels=ce_labels,
                verdict=verdict,
            )
        )

    sat_cnt = sum(1 for o in outcomes if o.satisfied)
    ce_cnt = sum(1 for o in outcomes if o.counterexample_labels)
    vac_cnt = sum(1 for o in outcomes if o.vacuous)

    if vac_cnt > 0:
        overall = "VACUOUS_SECRECY_DETECTED"
    elif ce_cnt > 0:
        overall = "COUNTEREXAMPLE_FOUND"
    elif outcomes and sat_cnt == len(outcomes):
        overall = "ALL_SATISFIED"
    else:
        overall = "NO_GOALS_GENERATED"

    logger.info(
        "MITRE defgoal + cpsa4goalsat for '%s': %d/%d satisfied, %d counterexamples, %d vacuous (%s)",
        stem,
        sat_cnt,
        len(outcomes),
        ce_cnt,
        vac_cnt,
        overall,
    )
    return MITREGoalVerificationReport(
        executed=True,
        goals_scm_path=str(goals_scm_path),
        goals_txt_path=str(goals_txt_path),
        goalsat_txt_path=str(goalsat_txt_path),
        goals_count=len(outcomes),
        satisfied_count=sat_cnt,
        counterexample_count=ce_cnt,
        vacuous_count=vac_cnt,
        overall_status=overall,
        goals=outcomes,
    )
