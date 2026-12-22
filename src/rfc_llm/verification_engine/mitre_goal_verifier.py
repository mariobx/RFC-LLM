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
    "synthesize_mitre_goals",
    "parse_goalsat_output",
    "execute_mitre_goal_verification",
]

_CPSA_RESERVED_TOKENS: Set[str] = {
    "enc", "hash", "cat", "pubk", "privk", "invk", "ltk", "bltk",
    "exp", "gen", "mul", "rec", "one", "send", "recv", "load", "stor",
    "p", "prec", "leads-to", "non", "pnon", "uniq", "uniq-at", "ugen", "ugen-at",
    "conf", "auth", "fact", "gen-st", "and", "or", "false", "implies", "forall", "exists",
    "=", "neq",
}


class MITREGoalOutcome(BaseModel):
    """Result of evaluating a single MITRE CPSA 4.4.9 `(defgoal ...)` via `cpsa4` + `cpsa4goalsat`."""

    goal_index: int = Field(..., description="0-based goal index in `<stem>_goals.scm`")
    goal_kind: Literal[
        "authentication",
        "principal_agreement",
        "secrecy",
        "agreement",
        "freshness",
        "replay_resistance",
        "channel_binding",
        "custom",
    ]
    goal_name: str = Field(default="", description="Goal identifier (populated for spec-extracted goals)")
    pov_role: str = Field(..., description="Point-of-view participant role tested by this goal")
    target_description: str = Field(..., description="Human-readable summary of the formal property tested")
    goal_sexpr: str = Field(..., description="Exact MITRE CPSA `(defgoal ...)` S-expression")
    source: Literal["auto_synthesized", "spec_extracted"] = Field(
        default="auto_synthesized",
        description="Origin of this defgoal: auto_synthesized or spec_extracted from RFC Security Considerations.",
    )
    rfc_section_quote: str = Field(
        default="",
        description="Verbatim RFC Security Considerations quote motivating this goal (when spec_extracted).",
    )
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
        non_orig: List[str] = []
        pen_non_orig: List[str] = []
        uniq_orig: List[str] = []
        uniq_gen: List[str] = []
        conf: List[str] = []
        auth: List[str] = []
        for clause in parts[2:]:
            c_parts = _unwrap_sexpr(clause)
            if not c_parts:
                continue
            kw = c_parts[0]
            if kw == "vars":
                var_sorts = _parse_vars_clause(clause)
            elif kw == "trace":
                trace_events = list(c_parts[1:])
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
        first_pos: Dict[str, int] = {}
        first_dir: Dict[str, str] = {}
        has_recv_or_load = False
        for idx, ev in enumerate(trace_events):
            ev_parts = _unwrap_sexpr(ev)
            ev_dir = ev_parts[0] if ev_parts else ""
            if ev_dir in ("recv", "load"):
                has_recv_or_load = True
            for atom in _extract_atoms_in_sexpr(ev):
                if atom in var_sorts and atom not in first_pos:
                    first_pos[atom] = idx
                    first_dir[atom] = ev_dir
        roles[role_name] = {
            "role_name": role_name,
            "var_sorts": var_sorts,
            "trace_len": len(trace_events),
            "first_pos": first_pos,
            "first_dir": first_dir,
            "has_recv_or_load": has_recv_or_load,
            "non_orig": non_orig,
            "pen_non_orig": pen_non_orig,
            "uniq_orig": uniq_orig,
            "uniq_gen": uniq_gen,
            "conf": conf,
            "auth": auth,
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


def _sanitize_goal_symbol(sym: str) -> str:
    """Lightweight CPSA identifier normalizer aligned with `term_normalizer.sanitize_cpsa_symbol`."""
    if not sym:
        return ""
    s = re.sub(r"[\.\s]+", "-", str(sym).strip())
    s = re.sub(r"[^a-zA-Z0-9+\-*/<=>!?$:%_&~^]", "", s).strip("-")
    if not s:
        return ""
    if s[0].isdigit() or re.match(r"^[+-]\d", s) or s in ("+", "-"):
        s = f"p_{s}"
    return s


def _term_to_cpsa_sexpr(term: Any, valid_vars: Optional[Set[str]] = None) -> str:
    """Converts an IR term (atom string or nested prefix list) to a CPSA S-expression string."""
    if isinstance(term, str):
        stripped = term.strip()
        if not stripped:
            return ""
        if stripped.startswith("(") and stripped.endswith(")"):
            return stripped
        if stripped.startswith('"') and stripped.endswith('"'):
            return stripped
        clean = _sanitize_goal_symbol(stripped)
        if valid_vars is not None and clean not in valid_vars and stripped in valid_vars:
            return stripped
        return clean or stripped
    if isinstance(term, int) and not isinstance(term, bool):
        return f'"{term}"'
    if isinstance(term, (list, tuple)) and term:
        head = str(term[0]).strip()
        args = [_term_to_cpsa_sexpr(sub, valid_vars=valid_vars) for sub in term[1:]]
        args = [a for a in args if a]
        if not args:
            return f"({head})"
        return f"({head} {' '.join(args)})"
    return str(term).strip()


def _resolve_role_name(raw_name: Optional[str], roles: Dict[str, Dict[str, Any]]) -> Optional[str]:
    if not raw_name:
        return None
    if raw_name in roles:
        return raw_name
    clean = _sanitize_goal_symbol(raw_name)
    if clean in roles:
        return clean
    low = clean.lower()
    for r in roles:
        if r.lower() == low:
            return r
    return None


def _normalize_spec_goal(goal_obj: Any) -> Optional[Dict[str, Any]]:
    """Normalizes a `CPSASpecSecurityGoal` Pydantic object or dict into a plain dict."""
    if goal_obj is None:
        return None
    if hasattr(goal_obj, "model_dump"):
        data = goal_obj.model_dump()
    elif isinstance(goal_obj, dict):
        data = dict(goal_obj)
    else:
        return None
    goal_name = str(data.get("goal_name") or "").strip()
    pov_role = str(data.get("pov_role") or "").strip()
    if not goal_name or not pov_role:
        return None
    kind = str(data.get("goal_kind") or "authentication").strip().lower()
    if kind not in {
        "authentication",
        "secrecy",
        "agreement",
        "freshness",
        "replay_resistance",
        "channel_binding",
        "custom",
    }:
        kind = "custom"
    return {
        "goal_name": goal_name,
        "goal_kind": kind,
        "pov_role": pov_role,
        "peer_role": str(data.get("peer_role")).strip() if data.get("peer_role") else None,
        "target_terms": list(data.get("target_terms") or []),
        "rfc_section_quote": str(data.get("rfc_section_quote") or "").strip(),
        "raw_defgoal_sexpr": str(data.get("raw_defgoal_sexpr")).strip() if data.get("raw_defgoal_sexpr") else None,
    }


def _validate_raw_defgoal_sexpr(
    raw_sexpr: str,
    proto_name: str,
    roles: Dict[str, Dict[str, Any]],
) -> Tuple[bool, str]:
    """Statically validates an explicit MITRE CPSA 4.4.9 `(defgoal ...)` S-expression."""
    s = (raw_sexpr or "").strip()
    if not s:
        return False, "empty raw_defgoal_sexpr"
    blocks = _split_top_level_sexprs(s)
    if len(blocks) != 1 or blocks[0].strip() != s:
        return False, "raw_defgoal_sexpr must be a single balanced top-level S-expression"
    parts = _unwrap_sexpr(s)
    if len(parts) < 3 or parts[0] != "defgoal":
        return False, "raw_defgoal_sexpr must start with (defgoal <proto> <formula>)"
    if parts[1] != proto_name:
        return False, f"raw_defgoal_sexpr references protocol '{parts[1]}' instead of '{proto_name}'"
    formula_parts = _unwrap_sexpr(parts[2])
    if len(formula_parts) < 3 or formula_parts[0] != "forall":
        return False, "defgoal body must be a (forall (...) (implies ...)) formula"
    implies_parts = _unwrap_sexpr(formula_parts[2])
    if len(implies_parts) < 3 or implies_parts[0] != "implies":
        return False, "defgoal forall body must be an (implies <antec> <concl>) formula"
    # Verify every `(p "<role>" ...)` predicate references either "" (listener) or a declared role
    for m in re.finditer(r'\(\s*p\s+"([^"]*)"', s):
        referenced_role = m.group(1)
        if referenced_role and referenced_role not in roles:
            return False, f"raw_defgoal_sexpr references unknown role '{referenced_role}'"
    return True, ""


def _build_role_fallback_context(
    pov_role: str,
    roles: Dict[str, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Builds a minimal single-strand antecedent context directly from a parsed `(defrole ...)`."""
    role_info = roles.get(pov_role)
    if not role_info or role_info["trace_len"] <= 0:
        return None
    var_sorts: Dict[str, str] = dict(role_info["var_sorts"])
    first_pos: Dict[str, int] = role_info["first_pos"]
    height = int(role_info["trace_len"])
    conjuncts: List[str] = [f'(p "{pov_role}" z0 {height})']
    bound_vars: Set[str] = set()
    primary_param_to_term: Dict[str, str] = {}
    for v_name in var_sorts:
        if v_name in first_pos and first_pos[v_name] < height:
            conjuncts.append(f'(p "{pov_role}" "{v_name}" z0 {v_name})')
            bound_vars.add(v_name)
            primary_param_to_term[v_name] = v_name
    for t in role_info.get("non_orig", []):
        if _extract_atoms_in_sexpr(t).issubset(bound_vars):
            conjuncts.append(f"(non {t})")
    for t in role_info.get("pen_non_orig", []):
        if _extract_atoms_in_sexpr(t).issubset(bound_vars):
            conjuncts.append(f"(pnon {t})")
    for t in role_info.get("conf", []):
        if _extract_atoms_in_sexpr(t).issubset(bound_vars):
            conjuncts.append(f"(conf {t})")
    for t in role_info.get("auth", []):
        if _extract_atoms_in_sexpr(t).issubset(bound_vars):
            conjuncts.append(f"(auth {t})")
    return {
        "pov_role": pov_role,
        "height": height,
        "var_sorts": var_sorts,
        "conjuncts": conjuncts,
        "strand_vars": ["z0"],
        "bound_vars": bound_vars,
        "primary_param_to_term": primary_param_to_term,
        "assumptions": [c for c in conjuncts if not c.startswith("(p ")],
    }


def _synthesize_spec_security_goal_entries(
    spec_goal_raw: Any,
    proto_name: str,
    roles: Dict[str, Dict[str, Any]],
    pov_context_by_role: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Synthesizes zero or more MITRE `(defgoal ...)` specs from a single `CPSASpecSecurityGoal`."""
    g = _normalize_spec_goal(spec_goal_raw)
    if g is None:
        logger.warning("Skipping malformed spec_security_goal entry: %r", spec_goal_raw)
        return []

    goal_name = g["goal_name"]
    kind = g["goal_kind"]
    quote = g["rfc_section_quote"]
    pov_role = _resolve_role_name(g["pov_role"], roles)

    # 1. If an explicit `raw_defgoal_sexpr` was provided and passes validation, use it directly
    if g["raw_defgoal_sexpr"]:
        is_valid, reason = _validate_raw_defgoal_sexpr(g["raw_defgoal_sexpr"], proto_name, roles)
        if is_valid:
            logger.debug(
                "Accepted explicit raw_defgoal_sexpr for spec goal '%s' (kind=%s, pov=%s)",
                goal_name,
                kind,
                pov_role or g["pov_role"],
            )
            return [
                {
                    "goal_name": goal_name,
                    "goal_kind": kind,
                    "pov_role": pov_role or g["pov_role"],
                    "target_description": f"[Spec: {goal_name}] {quote or kind}",
                    "goal_sexpr": g["raw_defgoal_sexpr"],
                    "source": "spec_extracted",
                    "rfc_section_quote": quote,
                    "is_raw_defgoal": True,
                }
            ]
        logger.warning(
            "Spec goal '%s' had invalid raw_defgoal_sexpr (%s); falling back to deterministic synthesis.",
            goal_name,
            reason,
        )

    if pov_role is None:
        logger.warning(
            "Skipping spec goal '%s': pov_role '%s' not found in protocol '%s' roles %s.",
            goal_name,
            g["pov_role"],
            proto_name,
            sorted(roles.keys()),
        )
        return []

    base_ctx = pov_context_by_role.get(pov_role) or _build_role_fallback_context(pov_role, roles)
    if base_ctx is None:
        logger.warning("Skipping spec goal '%s': could not construct antecedent for role '%s'.", goal_name, pov_role)
        return []

    role_info = roles[pov_role]
    var_sorts: Dict[str, str] = dict(base_ctx["var_sorts"])
    conjuncts: List[str] = list(base_ctx["conjuncts"])
    strand_vars: List[str] = list(base_ctx["strand_vars"])
    bound_vars: Set[str] = set(base_ctx["bound_vars"])
    primary_param_to_term: Dict[str, str] = dict(base_ctx["primary_param_to_term"])
    pov_height = int(base_ctx["height"])

    def _ensure_role_param_bound(param_name: str) -> Optional[str]:
        """Ensures `param_name` on `pov_role` is bound in the antecedent and returns its skeleton variable name."""
        clean_p = _sanitize_goal_symbol(param_name)
        if clean_p in primary_param_to_term:
            return primary_param_to_term[clean_p]
        if clean_p in role_info["var_sorts"] and clean_p in role_info["first_pos"]:
            if role_info["first_pos"][clean_p] < pov_height:
                var_sorts.setdefault(clean_p, role_info["var_sorts"][clean_p])
                conjuncts.append(f'(p "{pov_role}" "{clean_p}" z0 {clean_p})')
                bound_vars.add(clean_p)
                primary_param_to_term[clean_p] = clean_p
                return clean_p
        return None

    # Resolve candidate peer role(s)
    resolved_peer = _resolve_role_name(g["peer_role"], roles)
    if resolved_peer and resolved_peer != pov_role:
        candidate_peers = [resolved_peer]
    else:
        candidate_peers = [r for r in roles if r != pov_role and roles[r]["trace_len"] >= 1]

    # Case 1: Secrecy goal -> listener `(p "" z_l 1) (p "" "x" z_l <term>)` implies `(false)`
    if kind == "secrecy":
        synthesized: List[Dict[str, Any]] = []
        valid_var_names = set(var_sorts.keys()) | set(role_info["var_sorts"].keys())
        for raw_t in g["target_terms"]:
            sexpr_t = _term_to_cpsa_sexpr(raw_t, valid_vars=valid_var_names)
            if not sexpr_t:
                continue
            atoms = _extract_atoms_in_sexpr(sexpr_t)
            # Local copies so multiple target terms don't interfere
            loc_conj = list(conjuncts)
            loc_bound = set(bound_vars)
            loc_sorts = dict(var_sorts)
            missing = False
            for a in atoms:
                if a in loc_bound:
                    continue
                if a in role_info["var_sorts"] and a in role_info["first_pos"] and role_info["first_pos"][a] < pov_height:
                    loc_sorts.setdefault(a, role_info["var_sorts"][a])
                    loc_conj.append(f'(p "{pov_role}" "{a}" z0 {a})')
                    loc_bound.add(a)
                else:
                    missing = True
                    break
            if missing or not atoms:
                logger.warning(
                    "Spec secrecy goal '%s': target term '%s' has unbound/unknown variable(s) for role '%s'; skipping.",
                    goal_name,
                    sexpr_t,
                    pov_role,
                )
                continue
            z_l = f"z{len(strand_vars)}"
            loc_strands = list(strand_vars) + [z_l]
            loc_conj.append(f'(p "" {z_l} 1)')
            loc_conj.append(f'(p "" "x" {z_l} {sexpr_t})')
            forall_str = _format_forall_decls(loc_bound, loc_sorts, loc_strands)
            antec_expr = loc_conj[0] if len(loc_conj) == 1 else f"(and {' '.join(loc_conj)})"
            goal_sexpr = (
                f"(defgoal {proto_name}\n"
                f"  (forall {forall_str}\n"
                f"    (implies\n"
                f"      {antec_expr}\n"
                f"      (false))))"
            )
            synthesized.append(
                {
                    "goal_name": goal_name,
                    "goal_kind": "secrecy",
                    "pov_role": pov_role,
                    "target_description": f"[Spec: {goal_name}] Secrecy of {sexpr_t} from POV '{pov_role}'",
                    "goal_sexpr": goal_sexpr,
                    "listener_terms": [sexpr_t],
                    "source": "spec_extracted",
                    "rfc_section_quote": quote,
                }
            )
        return synthesized

    # Case 2: Replay resistance -> injective agreement `(= z0 z_dup)` over shared target_terms
    if kind == "replay_resistance":
        target_params: List[str] = []
        for raw_t in g["target_terms"]:
            if isinstance(raw_t, str):
                clean_p = _sanitize_goal_symbol(raw_t)
                if _ensure_role_param_bound(clean_p) is not None and clean_p not in target_params:
                    target_params.append(clean_p)
        if not target_params:
            # Fall back to non-chan basic params bound on POV role (e.g., nonces/tokens/keys)
            for p_name, p_sort in role_info["var_sorts"].items():
                if p_sort in ("text", "data", "skey", "rndx") and _ensure_role_param_bound(p_name) is not None:
                    target_params.append(p_name)
                    break
        if not target_params:
            logger.warning(
                "Spec replay_resistance goal '%s': no bindable target parameter on role '%s'; skipping.",
                goal_name,
                pov_role,
            )
            return []

        z_dup = f"z{len(strand_vars)}"
        dup_conjuncts = list(conjuncts)
        dup_conjuncts.append(f'(p "{pov_role}" {z_dup} {pov_height})')
        for p_name in target_params:
            skel_var = primary_param_to_term[p_name]
            dup_conjuncts.append(f'(p "{pov_role}" "{p_name}" {z_dup} {skel_var})')
        dup_strands = list(strand_vars) + [z_dup]
        forall_str = _format_forall_decls(bound_vars, var_sorts, dup_strands)
        antec_expr = f"(and {' '.join(dup_conjuncts)})"
        goal_sexpr = (
            f"(defgoal {proto_name}\n"
            f"  (forall {forall_str}\n"
            f"    (implies\n"
            f"      {antec_expr}\n"
            f"      (= z0 {z_dup}))))"
        )
        return [
            {
                "goal_name": goal_name,
                "goal_kind": "replay_resistance",
                "pov_role": pov_role,
                "target_description": (
                    f"[Spec: {goal_name}] Replay resistance (injectivity) for POV '{pov_role}' "
                    f"on ({', '.join(target_params)})"
                ),
                "goal_sexpr": goal_sexpr,
                "source": "spec_extracted",
                "rfc_section_quote": quote,
            }
        ]

    # Case 3: Freshness -> causal precedence `(prec ...)` between POV and peer when directional, else injectivity
    if kind == "freshness":
        peer_z = f"z{len(strand_vars)}"
        fresh_disjuncts: List[str] = []
        matched_fresh_terms: List[str] = []
        requested_names = [
            _sanitize_goal_symbol(t) for t in g["target_terms"] if isinstance(t, str) and _sanitize_goal_symbol(t)
        ]
        for other_r in candidate_peers:
            other_info = roles[other_r]
            other_sorts = other_info["var_sorts"]
            other_first_pos = other_info["first_pos"]
            other_first_dir = other_info.get("first_dir", {})
            pov_first_pos = role_info["first_pos"]
            pov_first_dir = role_info.get("first_dir", {})

            search_params = requested_names or [
                p for p, s in role_info["var_sorts"].items() if s in ("text", "data", "skey", "rndx", "expt")
            ]
            for p_name in search_params:
                if (
                    p_name in other_sorts
                    and p_name in other_first_pos
                    and p_name in pov_first_pos
                    and role_info["var_sorts"].get(p_name) == other_sorts.get(p_name)
                ):
                    skel_v = _ensure_role_param_bound(p_name)
                    if skel_v is None:
                        continue
                    pov_idx = pov_first_pos[p_name]
                    peer_idx = other_first_pos[p_name]
                    pov_d = pov_first_dir.get(p_name, "")
                    peer_d = other_first_dir.get(p_name, "")
                    min_h = max(1, peer_idx + 1)
                    if min_h > other_info["trace_len"]:
                        continue
                    if pov_d == "send" and peer_d == "recv":
                        prec_clause = f"(prec z0 {pov_idx} {peer_z} {peer_idx})"
                    elif peer_d == "send" and pov_d == "recv":
                        prec_clause = f"(prec {peer_z} {peer_idx} z0 {pov_idx})"
                    else:
                        continue
                    fresh_disjuncts.append(
                        f'(exists (({peer_z} strd)) (and (p "{other_r}" {peer_z} {min_h}) '
                        f'(p "{other_r}" "{p_name}" {peer_z} {skel_v}) {prec_clause}))'
                    )
                    if p_name not in matched_fresh_terms:
                        matched_fresh_terms.append(p_name)
                    break

        if fresh_disjuncts:
            concl = fresh_disjuncts[0] if len(fresh_disjuncts) == 1 else f"(or {' '.join(fresh_disjuncts)})"
            forall_str = _format_forall_decls(bound_vars, var_sorts, strand_vars)
            antec_expr = conjuncts[0] if len(conjuncts) == 1 else f"(and {' '.join(conjuncts)})"
            goal_sexpr = (
                f"(defgoal {proto_name}\n"
                f"  (forall {forall_str}\n"
                f"    (implies\n"
                f"      {antec_expr}\n"
                f"      {concl})))"
            )
            return [
                {
                    "goal_name": goal_name,
                    "goal_kind": "freshness",
                    "pov_role": pov_role,
                    "target_description": (
                        f"[Spec: {goal_name}] Freshness / causal precedence for POV '{pov_role}' "
                        f"on ({', '.join(matched_fresh_terms)})"
                    ),
                    "goal_sexpr": goal_sexpr,
                    "source": "spec_extracted",
                    "rfc_section_quote": quote,
                }
            ]

    # Case 4: Agreement / Channel Binding (or Custom with target_terms)
    if kind in ("agreement", "channel_binding", "custom") and candidate_peers:
        peer_z = f"z{len(strand_vars)}"
        requested_params = [
            _sanitize_goal_symbol(t) for t in g["target_terms"] if isinstance(t, str) and _sanitize_goal_symbol(t)
        ]
        agree_disjuncts: List[str] = []
        agreed_names: Set[str] = set()
        for other_r in candidate_peers:
            other_info = roles[other_r]
            other_sorts = other_info["var_sorts"]
            other_first_pos = other_info["first_pos"]

            candidate_params = list(requested_params)
            if kind == "channel_binding":
                for ch_p, ch_s in role_info["var_sorts"].items():
                    if ch_s == "chan" and ch_p not in candidate_params:
                        candidate_params.append(ch_p)
            if not candidate_params:
                candidate_params = [
                    p
                    for p, s in role_info["var_sorts"].items()
                    if s in ("name", "akey", "skey", "text", "data", "chan")
                ]

            shared_bindings: List[Tuple[str, str, int]] = []
            for p_name in candidate_params:
                if (
                    p_name in other_sorts
                    and p_name in other_first_pos
                    and role_info["var_sorts"].get(p_name) == other_sorts.get(p_name)
                ):
                    skel_v = _ensure_role_param_bound(p_name)
                    if skel_v is not None and var_sorts.get(skel_v) == other_sorts.get(p_name):
                        shared_bindings.append((p_name, skel_v, other_first_pos[p_name]))
            if shared_bindings:
                min_h = max(1, max(pos + 1 for _, _, pos in shared_bindings))
                if min_h <= other_info["trace_len"]:
                    preds = [f'(p "{other_r}" {peer_z} {min_h})']
                    for p_name, skel_v, _ in shared_bindings:
                        preds.append(f'(p "{other_r}" "{p_name}" {peer_z} {skel_v})')
                        agreed_names.add(p_name)
                    agree_disjuncts.append(f"(exists (({peer_z} strd)) (and {' '.join(preds)}))")

        if agree_disjuncts:
            concl = agree_disjuncts[0] if len(agree_disjuncts) == 1 else f"(or {' '.join(agree_disjuncts)})"
            forall_str = _format_forall_decls(bound_vars, var_sorts, strand_vars)
            antec_expr = conjuncts[0] if len(conjuncts) == 1 else f"(and {' '.join(conjuncts)})"
            goal_sexpr = (
                f"(defgoal {proto_name}\n"
                f"  (forall {forall_str}\n"
                f"    (implies\n"
                f"      {antec_expr}\n"
                f"      {concl})))"
            )
            return [
                {
                    "goal_name": goal_name,
                    "goal_kind": kind,
                    "pov_role": pov_role,
                    "target_description": (
                        f"[Spec: {goal_name}] {kind.replace('_', ' ').title()} for POV '{pov_role}' "
                        f"on ({', '.join(sorted(agreed_names))})"
                    ),
                    "goal_sexpr": goal_sexpr,
                    "source": "spec_extracted",
                    "rfc_section_quote": quote,
                }
            ]

    # Case 5: Authentication (or fallback for custom/freshness when peer exists)
    if candidate_peers:
        peer_z = f"z{len(strand_vars)}"
        auth_disjuncts = [f'(exists (({peer_z} strd)) (p "{other_r}" {peer_z} 1))' for other_r in candidate_peers]
        concl = auth_disjuncts[0] if len(auth_disjuncts) == 1 else f"(or {' '.join(auth_disjuncts)})"
        forall_str = _format_forall_decls(bound_vars, var_sorts, strand_vars)
        antec_expr = conjuncts[0] if len(conjuncts) == 1 else f"(and {' '.join(conjuncts)})"
        goal_sexpr = (
            f"(defgoal {proto_name}\n"
            f"  (forall {forall_str}\n"
            f"    (implies\n"
            f"      {antec_expr}\n"
            f"      {concl})))"
        )
        return [
            {
                "goal_name": goal_name,
                "goal_kind": kind if kind in ("authentication", "custom", "freshness", "channel_binding", "agreement") else "authentication",
                "pov_role": pov_role,
                "target_description": (
                    f"[Spec: {goal_name}] Peer authentication for POV '{pov_role}' "
                    f"(requires honest {'/'.join(candidate_peers)} strand)"
                ),
                "goal_sexpr": goal_sexpr,
                "source": "spec_extracted",
                "rfc_section_quote": quote,
            }
        ]

    logger.warning("Skipping spec goal '%s': no peer role or target terms resolvable.", goal_name)
    return []


def generate_mitre_goals_scm(
    scm_path: Path,
    spec_security_goals: Optional[List[Any]] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Deterministically synthesizes `<stem>_goals.scm` from a verified `.scm` file.

    Preserves top-level `(defmacro ...)` blocks before `(defprotocol ...)` and appends
    both auto-synthesized POV/secrecy goals and optional `spec_security_goals` extracted
    from RFC Security Considerations.

    Returns `(goals_scm_text, goal_specs)` where `goal_specs` aligns 1-to-1 with the
    ordered `(defgoal ...)` forms emitted into `goals_scm_text`.
    """
    raw_scm = scm_path.read_text(encoding="utf-8", errors="replace")
    top_blocks = _split_top_level_sexprs(raw_scm)

    herald_block: Optional[str] = None
    macro_blocks: List[str] = []
    defproto_block: Optional[str] = None
    skel_blocks: List[str] = []

    for blk in top_blocks:
        head = _unwrap_sexpr(blk)
        if not head:
            continue
        if head[0] == "herald" and herald_block is None:
            herald_block = blk
        elif head[0] == "defmacro":
            macro_blocks.append(blk)
        elif head[0] == "defprotocol" and defproto_block is None:
            defproto_block = blk
        elif head[0] == "defskeleton":
            skel_blocks.append(blk)

    if not defproto_block:
        return "", []

    proto_name, roles = _parse_defprotocol(defproto_block)
    if not proto_name or not roles:
        return "", []

    logger.debug(
        "Synthesizing MITRE defgoals for '%s': macros=%d, roles=%d, skeletons=%d, spec_goals=%d",
        proto_name,
        len(macro_blocks),
        len(roles),
        len(skel_blocks),
        len(spec_security_goals or []),
    )

    goal_specs: List[Dict[str, Any]] = []
    goal_forms: List[str] = []
    pov_context_by_role: Dict[str, Dict[str, Any]] = {}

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
                "goal_name": f"auto_secrecy_{pov_role}",
                "goal_kind": "secrecy",
                "pov_role": pov_role,
                "target_description": f"Secrecy of {sec_terms} from POV '{pov_role}'",
                "goal_sexpr": goal_sexpr,
                "listener_terms": list(skel["listeners"]),
                "source": "auto_synthesized",
                "rfc_section_quote": "",
            })
            goal_forms.append(goal_sexpr)
            continue

        # Record base participant POV context for spec-driven defgoal synthesis
        if len(skel["strands"]) == 1 and pov_role not in pov_context_by_role:
            pov_context_by_role[pov_role] = {
                "pov_role": pov_role,
                "height": int(skel["strands"][0]["height"]),
                "var_sorts": dict(skel["var_sorts"]),
                "conjuncts": list(antec_conjuncts),
                "strand_vars": list(strand_vars),
                "bound_vars": set(bound_vars),
                "primary_param_to_term": dict(primary_param_to_term),
            }

        # Case B: Single-strand participant POV skeleton -> Peer Authentication + Principal/Key Agreement
        if len(skel["strands"]) != 1:
            continue
        if not roles.get(pov_role, {}).get("has_recv_or_load", True):
            logger.debug(
                "Skipping auto-synthesized peer-auth/agreement defgoals for strictly send-only role '%s' in '%s' "
                "(no recv/load event; secrecy and explicit spec_security_goals are still checked).",
                pov_role,
                proto_name,
            )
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
            "goal_name": f"auto_auth_{pov_role}",
            "goal_kind": "authentication",
            "pov_role": pov_role,
            "target_description": f"Peer authentication for POV '{pov_role}' (requires honest {'/'.join(other_roles)} strand)",
            "goal_sexpr": auth_sexpr,
            "source": "auto_synthesized",
            "rfc_section_quote": "",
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
                "goal_name": f"auto_agreement_{pov_role}",
                "goal_kind": "principal_agreement",
                "pov_role": pov_role,
                "target_description": f"Principal/key agreement for POV '{pov_role}' on ({params_desc})",
                "goal_sexpr": agree_sexpr,
                "source": "auto_synthesized",
                "rfc_section_quote": "",
            })
            goal_forms.append(agree_sexpr)

    # Append spec-extracted security goals from RFC Security Considerations
    if spec_security_goals:
        seen_spec_sexprs: Set[str] = set()
        for raw_spec_goal in spec_security_goals:
            entries = _synthesize_spec_security_goal_entries(
                raw_spec_goal,
                proto_name=proto_name,
                roles=roles,
                pov_context_by_role=pov_context_by_role,
            )
            for entry in entries:
                norm_key = re.sub(r"\s+", " ", entry["goal_sexpr"]).strip()
                if norm_key in seen_spec_sexprs:
                    continue
                seen_spec_sexprs.add(norm_key)
                entry["goal_index"] = len(goal_specs)
                goal_specs.append(entry)
                goal_forms.append(entry["goal_sexpr"])

    if not goal_forms:
        return "", []

    parts: List[str] = []
    if herald_block:
        parts.append(herald_block)
    if macro_blocks:
        parts.extend(macro_blocks)
    parts.append(defproto_block)
    parts.extend(goal_forms)
    logger.info(
        "Generated %d MITRE defgoal(s) for '%s' (auto=%d, spec_extracted=%d, macros_preserved=%d)",
        len(goal_specs),
        proto_name,
        sum(1 for g in goal_specs if g.get("source") == "auto_synthesized"),
        sum(1 for g in goal_specs if g.get("source") == "spec_extracted"),
        len(macro_blocks),
    )
    return "\n\n".join(parts) + "\n", goal_specs


synthesize_mitre_goals = generate_mitre_goals_scm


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
    spec_security_goals: Optional[List[Any]] = None,
) -> MITREGoalVerificationReport:
    """Generates `<stem>_goals.scm` and verifies every synthesized & spec-extracted `defgoal`
    using MITRE's `cpsa4` and `cpsa4goalsat` binaries with strict non-vacuity enforcement on secrecy goals.
    """
    scm_path = Path(scm_path).resolve()
    target_dir = (Path(output_dir) if output_dir is not None else scm_path.parent).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = scm_path.stem

    goals_scm_text, goal_specs = generate_mitre_goals_scm(
        scm_path,
        spec_security_goals=spec_security_goals,
    )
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
        # Resilient fallback: if an explicit LLM-authored `raw_defgoal_sexpr` caused a cpsa4 parse/sort error,
        # retry cleanly without raw_defgoal_sexpr forms so valid auto & synthesized spec goals still verify!
        if rc_cpsa != 0 and any(g.get("is_raw_defgoal") for g in goal_specs):
            raw_err = (err_cpsa or out_cpsa).strip()
            logger.warning(
                "MITRE defgoal cpsa4 failed for '%s' with explicit raw_defgoal_sexpr (%s); retrying with deterministic goals only.",
                stem,
                raw_err,
            )
            sanitized_spec_goals: List[Dict[str, Any]] = []
            for sg in spec_security_goals or []:
                norm_sg = _normalize_spec_goal(sg)
                if norm_sg is not None:
                    norm_sg["raw_defgoal_sexpr"] = None
                    sanitized_spec_goals.append(norm_sg)
            goals_scm_text, goal_specs = generate_mitre_goals_scm(
                scm_path,
                spec_security_goals=sanitized_spec_goals,
            )
            if goals_scm_text and goal_specs:
                goals_scm_path.write_text(goals_scm_text, encoding="utf-8")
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
        source = gspec.get("source", "auto_synthesized")
        rfc_quote = gspec.get("rfc_section_quote", "")
        goal_name = gspec.get("goal_name", "")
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
                goal_name=goal_name,
                pov_role=pov_role,
                target_description=gspec["target_description"],
                goal_sexpr=gspec["goal_sexpr"],
                source=source,
                rfc_section_quote=rfc_quote,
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
    spec_cnt = sum(1 for o in outcomes if o.source == "spec_extracted")

    if vac_cnt > 0:
        overall = "VACUOUS_SECRECY_DETECTED"
    elif ce_cnt > 0:
        overall = "COUNTEREXAMPLE_FOUND"
    elif outcomes and sat_cnt == len(outcomes):
        overall = "ALL_SATISFIED"
    else:
        overall = "NO_GOALS_GENERATED"

    logger.info(
        "MITRE defgoal + cpsa4goalsat for '%s': %d/%d satisfied (%d spec-extracted), %d counterexamples, %d vacuous (%s)",
        stem,
        sat_cnt,
        len(outcomes),
        spec_cnt,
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
