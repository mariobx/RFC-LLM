"""MITRE CPSA 4.4.9 149-Example Corpus Auditor, Reverse-Spec Synthesizer & Mutant Miner.

Compiles MITRE's authoritative 149-file CPSA example suite (`refrences/cpsa_kb/03_examples_scm`),
canonicalizes every `.scm` through `cpsa4pp`, extracts real `cpsa4shapes`, `cpsa4sas`, and
`cpsa4goalsat` ground truth, synthesizes strictly CPSA-leak-free natural-language protocol
specifications ($0 deterministic default, or optional budget-capped LLM synthesis), and mints
compiler-verified `compiler_mutant` DPO & repair pairs.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from rfc_llm.cost_tracker import CostBudgetExceededError, PipelineCostTracker
from rfc_llm.generate_think.dataset_builder import DPO_CODE_ONLY_SCM_SYSTEM_PROMPT
from rfc_llm.generate_think.hygiene import (
    _ensure_dh_herald_consistency,
    _extract_herald_form,
    _find_sexpr_spans,
    _strip_scm_line_comments_and_strings,
)
from rfc_llm.generate_think.mutant_dpo_generator import generate_compiler_verified_mutant_dpo_pairs
from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.system_config import SYSTEM_CONFIG, complete_llm_request
from rfc_llm.training_data.curriculum_miner import classify_protocol_regimes
from rfc_llm.verification_engine.mitre_goal_verifier import (
    _parse_goals_txt_counterexamples,
    parse_goalsat_output,
)
from rfc_llm.verification_engine.mitre_toolchain_extras import (
    canonicalize_cpsa_scm,
    detect_algebra_from_cpsa_text,
    expand_cpsa_macros,
    extract_shape_analysis_sentences,
    parse_cpsa_scm_to_json,
)
from rfc_llm.verification_engine.trajectory_metadata_exporter import (
    analyze_exploration_txt,
    analyze_shapes_txt,
    compute_security_findings,
)

logger = get_pipeline_logger("mitre_149_corpus")

__all__ = [
    "validate_spec_has_zero_cpsa_leakage",
    "synthesize_deterministic_spec_from_scm",
    "audit_single_mitre_example",
    "build_mitre_149_corpus",
]

# Strict CPSA Lisp syntax & tool leakage detector rules
_CPSA_LEAKAGE_RULES: List[Tuple[str, re.Pattern[str]]] = [
    ("(defprotocol", re.compile(r"\(\s*defprotocol\b", re.IGNORECASE)),
    ("(defrole", re.compile(r"\(\s*defrole\b", re.IGNORECASE)),
    ("(defskeleton", re.compile(r"\(\s*defskeleton\b", re.IGNORECASE)),
    ("(defstrand", re.compile(r"\(\s*defstrand\b", re.IGNORECASE)),
    ("(defmacro", re.compile(r"\(\s*defmacro\b", re.IGNORECASE)),
    ("(defgoal", re.compile(r"\(\s*defgoal\b", re.IGNORECASE)),
    ("(defrule", re.compile(r"\(\s*defrule\b", re.IGNORECASE)),
    ("(deflistener", re.compile(r"\(\s*deflistener\b", re.IGNORECASE)),
    ("(herald", re.compile(r"\(\s*herald\b", re.IGNORECASE)),
    ("(uniq-orig", re.compile(r"\(\s*uniq-orig\b", re.IGNORECASE)),
    ("(uniq-gen", re.compile(r"\(\s*uniq-gen\b", re.IGNORECASE)),
    ("(non-orig", re.compile(r"\(\s*non-orig\b", re.IGNORECASE)),
    ("(pen-non-orig", re.compile(r"\(\s*pen-non-orig\b", re.IGNORECASE)),
    ("(vars (", re.compile(r"\(\s*vars\s*\(", re.IGNORECASE)),
    ("(trace (", re.compile(r"\(\s*trace\s*\(", re.IGNORECASE)),
    ("(send ", re.compile(r"\(\s*send\s+", re.IGNORECASE)),
    ("(recv ", re.compile(r"\(\s*recv\s+", re.IGNORECASE)),
    ("(enc ", re.compile(r"\(\s*enc\s+", re.IGNORECASE)),
    ("(cat ", re.compile(r"\(\s*cat\s+", re.IGNORECASE)),
    ("(pubk ", re.compile(r"\(\s*pubk\s+", re.IGNORECASE)),
    ("(privk ", re.compile(r"\(\s*privk\s+", re.IGNORECASE)),
    ("(ltk ", re.compile(r"\(\s*ltk\s+", re.IGNORECASE)),
    ("(exp ", re.compile(r"\(\s*exp\s+", re.IGNORECASE)),
    ("cpsa4roletran", re.compile(r"\bcpsa4roletran\b", re.IGNORECASE)),
    ("cpsa4", re.compile(r"\bcpsa4[a-z0-9_-]*\b", re.IGNORECASE)),
    ("defstrandmax", re.compile(r"\bdefstrandmax\b", re.IGNORECASE)),
    ("defprotocol", re.compile(r"\bdefprotocol\b", re.IGNORECASE)),
    ("defrole", re.compile(r"\bdefrole\b", re.IGNORECASE)),
    ("defskeleton", re.compile(r"\bdefskeleton\b", re.IGNORECASE)),
    ("defstrand", re.compile(r"\bdefstrand\b", re.IGNORECASE)),
    ("defmacro", re.compile(r"\bdefmacro\b", re.IGNORECASE)),
    ("defgoal", re.compile(r"\bdefgoal\b", re.IGNORECASE)),
    ("deflistener", re.compile(r"\bdeflistener\b", re.IGNORECASE)),
    ("uniq-orig", re.compile(r"\buniq-orig\b", re.IGNORECASE)),
    ("uniq-gen", re.compile(r"\buniq-gen\b", re.IGNORECASE)),
    ("non-orig", re.compile(r"\bnon-orig\b", re.IGNORECASE)),
    ("pen-non-orig", re.compile(r"\bpen-non-orig\b", re.IGNORECASE)),
]

_SORT_TO_ENGLISH: Dict[str, str] = {
    "name": "principal identity",
    "text": "fresh nonce or text value",
    "data": "data payload",
    "skey": "symmetric secret key",
    "akey": "asymmetric key",
    "rndx": "fresh random Diffie-Hellman exponent",
    "expt": "Diffie-Hellman exponent",
    "chan": "communication channel",
    "locn": "stateful storage location",
    "mesg": "opaque message term",
}

_ALL_FEATURE_TAGS: Tuple[str, ...] = (
    "defmacro",
    "conf",
    "auth",
    "locn",
    "defgoal",
    "uniq-gen",
    "pen-non-orig",
    "herald_options",
    "rule",
    "diffie-hellman",
)


def validate_spec_has_zero_cpsa_leakage(spec_text: str) -> Tuple[bool, List[str]]:
    """Strictly verifies that a natural-language protocol specification contains ZERO CPSA Lisp
    syntax, S-expression forms, or MITRE CPSA tool/keyword identifiers.

    Returns `(is_clean, violations)`.
    """
    text = str(spec_text or "")
    if not text.strip():
        return False, ["empty_spec_text"]
    violations: List[str] = []
    for label, pat in _CPSA_LEAKAGE_RULES:
        if pat.search(text):
            violations.append(label)
    return (len(violations) == 0), violations


def _scrub_identifier_for_prose(token: str) -> str:
    """Renders an identifier safely for natural-language prose without leaking CPSA keywords."""
    raw = str(token or "").strip()
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        raw = raw[1:-1]
    cleaned = re.sub(r"[()\[\]{};]+", "", raw).strip()
    # Replace any accidental CPSA keyword substring inside symbol names
    cleaned = re.sub(
        r"\b(cpsa4[a-z0-9_-]*|defprotocol|defrole|defskeleton|defstrandmax|defstrand|"
        r"defmacro|defgoal|defrule|deflistener|uniq-orig|uniq-gen|pen-non-orig|non-orig)\b",
        "protocol_element",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned or "value"


def _unquote_json_atom(node: Any) -> str:
    if not isinstance(node, str):
        return str(node)
    s = node.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    return s


def _describe_ast_term_english(term: Any, depth: int = 0) -> str:
    """Translates a parsed `cpsa4pp --json` term AST node into clean, CPSA-leak-free English."""
    if depth > 8:
        return "nested cryptographic payload"
    if isinstance(term, (int, float)):
        return f"constant {term}"
    if isinstance(term, str):
        s = term.strip()
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            label = _scrub_identifier_for_prose(s[1:-1])
            return f"tag '{label}'"
        return _scrub_identifier_for_prose(s)
    if not isinstance(term, list) or not term:
        return "message payload"

    head = str(term[0]).strip().lower()
    args = term[1:]

    if head == "cat":
        parts = [_describe_ast_term_english(a, depth + 1) for a in args]
        if not parts:
            return "a composite tuple"
        if len(parts) == 1:
            return parts[0]
        return "the concatenation of " + ", ".join(parts[:-1]) + f", and {parts[-1]}"

    if head == "enc":
        if len(args) >= 2:
            body_parts = [_describe_ast_term_english(a, depth + 1) for a in args[:-1]]
            key_node = args[-1]
            key_desc = _describe_ast_term_english(key_node, depth + 1)
            body_str = body_parts[0] if len(body_parts) == 1 else ", ".join(body_parts[:-1]) + f", and {body_parts[-1]}"
            if isinstance(key_node, list) and key_node and str(key_node[0]).lower() in ("privk", "invk"):
                return f"a digital signature over [{body_str}] using {key_desc}"
            return f"the encryption of [{body_str}] under {key_desc}"
        return "an encrypted payload"

    if head == "hash":
        parts = [_describe_ast_term_english(a, depth + 1) for a in args]
        inner = ", ".join(parts) if parts else "the payload"
        return f"the cryptographic hash of [{inner}]"

    if head == "pubk":
        if len(args) == 1:
            return f"the public key of {_describe_ast_term_english(args[0], depth + 1)}"
        if len(args) >= 2:
            return (
                f"the {_scrub_identifier_for_prose(_unquote_json_atom(args[0]))} public key of "
                f"{_describe_ast_term_english(args[1], depth + 1)}"
            )
        return "a public key"

    if head == "privk":
        if len(args) == 1:
            return f"the private key of {_describe_ast_term_english(args[0], depth + 1)}"
        if len(args) >= 2:
            return (
                f"the {_scrub_identifier_for_prose(_unquote_json_atom(args[0]))} private key of "
                f"{_describe_ast_term_english(args[1], depth + 1)}"
            )
        return "a private key"

    if head == "invk":
        inner = _describe_ast_term_english(args[0], depth + 1) if args else "key"
        return f"the inverse key corresponding to {inner}"

    if head in ("ltk", "bltk"):
        if len(args) >= 2:
            return (
                f"the long-term shared secret key between "
                f"{_describe_ast_term_english(args[0], depth + 1)} and "
                f"{_describe_ast_term_english(args[1], depth + 1)}"
            )
        return "a long-term shared secret key"

    if head == "gen":
        return "the Diffie-Hellman group generator"

    if head == "one":
        return "the multiplicative group identity"

    if head == "exp":
        if len(args) >= 2:
            base_desc = _describe_ast_term_english(args[0], depth + 1)
            exp_desc = _describe_ast_term_english(args[1], depth + 1)
            return f"the Diffie-Hellman value [{base_desc} raised to {exp_desc}]"
        return "a Diffie-Hellman group element"

    if head == "mul":
        parts = [_describe_ast_term_english(a, depth + 1) for a in args]
        return "the exponent product of [" + " * ".join(parts) + "]"

    if head == "rec":
        inner = _describe_ast_term_english(args[0], depth + 1) if args else "exponent"
        return f"the multiplicative inverse of {inner}"

    # Generic macro or application constructor rendered strictly without Lisp parentheses
    op_name = _scrub_identifier_for_prose(head)
    if args:
        arg_desc = ", ".join(_describe_ast_term_english(a, depth + 1) for a in args)
        return f"constructed value {op_name} applied to [{arg_desc}]"
    return f"constructed value {op_name}"


def _describe_trace_event_english(ev: Any) -> Optional[str]:
    if not isinstance(ev, list) or not ev:
        return None
    op = str(ev[0]).strip().lower()
    if op == "send":
        if len(ev) == 2:
            return f"transmits {_describe_ast_term_english(ev[1])} over the network"
        if len(ev) >= 3:
            ch = _scrub_identifier_for_prose(str(ev[1]))
            return f"transmits {_describe_ast_term_english(ev[2])} over channel {ch}"
    if op == "recv":
        if len(ev) == 2:
            return f"receives {_describe_ast_term_english(ev[1])} from the network"
        if len(ev) >= 3:
            ch = _scrub_identifier_for_prose(str(ev[1]))
            return f"receives {_describe_ast_term_english(ev[2])} over channel {ch}"
    if op == "load" and len(ev) >= 3:
        loc = _scrub_identifier_for_prose(str(ev[1]))
        return f"reads state {_describe_ast_term_english(ev[2])} from storage location {loc}"
    if op == "stor" and len(ev) >= 3:
        loc = _scrub_identifier_for_prose(str(ev[1]))
        return f"writes state {_describe_ast_term_english(ev[2])} into storage location {loc}"
    if op == "same" and len(ev) >= 3:
        loc = _scrub_identifier_for_prose(str(ev[1]))
        return f"checks state {_describe_ast_term_english(ev[2])} at storage location {loc}"
    return None


def _parse_ast_forms_for_spec(scm_text: str) -> List[Any]:
    """Parses `.scm` into JSON AST lists (expanding macros first when present)."""
    code_only = _strip_scm_line_comments_and_strings(scm_text)
    inspected = scm_text
    if re.search(r"\(\s*defmacro\b", code_only):
        expanded, did_expand = expand_cpsa_macros(scm_text, timeout_seconds=8.0)
        if did_expand and expanded.strip():
            inspected = expanded
    parsed = parse_cpsa_scm_to_json(inspected, timeout_seconds=8.0)
    if isinstance(parsed, list) and parsed:
        return parsed
    if inspected != scm_text:
        parsed_raw = parse_cpsa_scm_to_json(scm_text, timeout_seconds=8.0)
        if isinstance(parsed_raw, list) and parsed_raw:
            return parsed_raw
    return []


def _humanize_title_from_filename(filename: str) -> str:
    stem = Path(filename).stem
    words = re.sub(r"[_-]+", " ", stem).strip()
    return _scrub_identifier_for_prose(words).title() if words else "Cryptographic Protocol"


def _scrub_spec_text_zero_leakage(text: str) -> str:
    """Safety net ensuring zero CPSA Lisp syntax or tool tokens remain in synthesized prose."""
    cleaned = text
    # Remove any accidental Lisp head tokens preceded by '('
    cleaned = re.sub(
        r"\(\s*(?:defprotocol|defrole|defskeleton|defstrandmax|defstrand|defmacro|"
        r"defgoal|defrule|deflistener|herald|uniq-orig|uniq-gen|non-orig|pen-non-orig|"
        r"vars|trace|send|recv|enc|cat|pubk|privk|ltk|exp)\b",
        "[protocol-clause",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\b(?:cpsa4roletran|cpsa4[a-z0-9_-]*|defstrandmax|defprotocol|defrole|"
        r"defskeleton|defstrand|defmacro|defgoal|deflistener|uniq-orig|uniq-gen|"
        r"pen-non-orig|non-orig)\b",
        "formal-property",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned.strip()


def synthesize_deterministic_spec_from_scm(
    scm_text: str,
    *,
    filename: str,
    algebra: str,
    feature_tags: List[str],
    sas_formulas: List[Dict[str, Any]],
) -> str:
    """Synthesizes a clean, realistic, CPSA-leak-free natural-language protocol specification
    from a `.scm` file using `cpsa4pp --json` AST inspection (NEVER copying raw Lisp).

    Guaranteed to pass `validate_spec_has_zero_cpsa_leakage(...)`.
    """
    forms = _parse_ast_forms_for_spec(scm_text)
    herald_title = ""
    protocols: List[Dict[str, Any]] = []
    skeleton_scenarios: List[Dict[str, Any]] = []
    has_rules = "rule" in feature_tags

    for form in forms:
        if not isinstance(form, list) or not form:
            continue
        head = str(form[0]).strip().lower()
        if head == "herald" and len(form) >= 2:
            raw_t = _unquote_json_atom(form[1])
            herald_title = _scrub_identifier_for_prose(raw_t)
        elif head == "defprotocol" and len(form) >= 3:
            p_name = _scrub_identifier_for_prose(_unquote_json_atom(form[1]))
            p_alg = _scrub_identifier_for_prose(_unquote_json_atom(form[2]))
            roles_list: List[Dict[str, Any]] = []
            rule_count = 0
            for sub in form[3:]:
                if not isinstance(sub, list) or not sub:
                    continue
                sh = str(sub[0]).strip().lower()
                if sh == "defrule":
                    rule_count += 1
                    has_rules = True
                elif sh == "defrole" and len(sub) >= 3:
                    r_name = _scrub_identifier_for_prose(_unquote_json_atom(sub[1]))
                    var_descs: List[str] = []
                    steps: List[str] = []
                    fresh_vals: List[str] = []
                    fresh_exps: List[str] = []
                    uncomp_keys: List[str] = []
                    pen_uncomp: List[str] = []
                    conf_chans: List[str] = []
                    auth_chans: List[str] = []
                    for clause in sub[2:]:
                        if not isinstance(clause, list) or not clause:
                            continue
                        ck = str(clause[0]).strip().lower()
                        if ck == "vars":
                            for grp in clause[1:]:
                                if isinstance(grp, list) and len(grp) >= 2:
                                    sort_k = str(grp[-1]).strip().lower()
                                    sort_eng = _SORT_TO_ENGLISH.get(sort_k, "protocol parameter")
                                    v_names = [_scrub_identifier_for_prose(str(v)) for v in grp[:-1]]
                                    var_descs.append(f"{', '.join(v_names)} ({sort_eng})")
                        elif ck == "trace":
                            for ev in clause[1:]:
                                desc = _describe_trace_event_english(ev)
                                if desc:
                                    steps.append(desc)
                        elif ck == "uniq-orig":
                            fresh_vals.extend(_describe_ast_term_english(x) for x in clause[1:])
                        elif ck == "uniq-gen":
                            fresh_exps.extend(_describe_ast_term_english(x) for x in clause[1:])
                        elif ck == "non-orig":
                            uncomp_keys.extend(_describe_ast_term_english(x) for x in clause[1:])
                        elif ck == "pen-non-orig":
                            pen_uncomp.extend(_describe_ast_term_english(x) for x in clause[1:])
                        elif ck == "conf":
                            conf_chans.extend(_scrub_identifier_for_prose(str(x)) for x in clause[1:])
                        elif ck == "auth":
                            auth_chans.extend(_scrub_identifier_for_prose(str(x)) for x in clause[1:])
                    roles_list.append(
                        {
                            "name": r_name,
                            "vars": var_descs,
                            "steps": steps,
                            "fresh_vals": fresh_vals,
                            "fresh_exps": fresh_exps,
                            "uncomp_keys": uncomp_keys,
                            "pen_uncomp": pen_uncomp,
                            "conf_chans": conf_chans,
                            "auth_chans": auth_chans,
                        }
                    )
            protocols.append(
                {
                    "name": p_name,
                    "algebra": p_alg,
                    "roles": roles_list,
                    "rule_count": rule_count,
                }
            )
        elif head == "defskeleton" and len(form) >= 3:
            strand_roles: List[str] = []
            secrets_tested: List[str] = []
            sk_non: List[str] = []
            sk_pnon: List[str] = []
            sk_conf: List[str] = []
            sk_auth: List[str] = []
            sk_uniq: List[str] = []
            for clause in form[2:]:
                if not isinstance(clause, list) or not clause:
                    continue
                ck = str(clause[0]).strip().lower()
                if ck in ("defstrand", "defstrandmax") and len(clause) >= 2:
                    strand_roles.append(_scrub_identifier_for_prose(_unquote_json_atom(clause[1])))
                elif ck == "deflistener" and len(clause) >= 2:
                    secrets_tested.append(_describe_ast_term_english(clause[1]))
                elif ck == "non-orig":
                    sk_non.extend(_describe_ast_term_english(x) for x in clause[1:])
                elif ck == "pen-non-orig":
                    sk_pnon.extend(_describe_ast_term_english(x) for x in clause[1:])
                elif ck == "conf":
                    sk_conf.extend(_scrub_identifier_for_prose(str(x)) for x in clause[1:])
                elif ck == "auth":
                    sk_auth.extend(_scrub_identifier_for_prose(str(x)) for x in clause[1:])
                elif ck in ("uniq-orig", "uniq-gen"):
                    sk_uniq.extend(_describe_ast_term_english(x) for x in clause[1:])
            skeleton_scenarios.append(
                {
                    "roles": strand_roles,
                    "secrets": secrets_tested,
                    "non_orig": sk_non,
                    "pen_non_orig": sk_pnon,
                    "conf": sk_conf,
                    "auth": sk_auth,
                    "uniq": sk_uniq,
                }
            )

    title = herald_title or (protocols[0]["name"] if protocols else _humanize_title_from_filename(filename))
    proto_label = protocols[0]["name"] if protocols else _humanize_title_from_filename(filename)
    alg_prose = (
        "Diffie-Hellman key agreement over a multiplicative cyclic group with ephemeral exponents"
        if str(algebra).lower() == "diffie-hellman"
        else "symmetric shared-key and asymmetric public-key cryptography"
    )

    lines: List[str] = [
        f"Protocol Specification: {title}",
        "",
        "1. Overview and Cryptographic Setting",
        f"This specification defines the {proto_label} security protocol operating over {alg_prose}.",
    ]

    if protocols:
        all_role_names: List[str] = []
        for p in protocols:
            for r in p["roles"]:
                if r["name"] not in all_role_names:
                    all_role_names.append(r["name"])
        if all_role_names:
            lines.append(f"Participating principals and roles: {', '.join(all_role_names)}.")

    # Section 2: Roles and Message Flow
    lines.append("")
    lines.append("2. Participating Roles and Message Exchange")
    if protocols:
        for p in protocols:
            if len(protocols) > 1:
                lines.append(f"Sub-protocol variant {p['name']}:")
            for role in p["roles"]:
                lines.append(f"- Role {role['name']}:")
                if role["vars"]:
                    lines.append(f"  Parameters: {'; '.join(role['vars'])}.")
                if role["steps"]:
                    for step_idx, step_desc in enumerate(role["steps"], start=1):
                        lines.append(f"  Step {step_idx}: {role['name']} {step_desc}.")
                else:
                    lines.append(f"  Step 1: {role['name']} participates in the protocol run.")
                role_assumps: List[str] = []
                if role["fresh_vals"]:
                    role_assumps.append(f"freshly generates unique value(s): {', '.join(role['fresh_vals'])}")
                if role["fresh_exps"]:
                    role_assumps.append(f"freshly generates secret exponent(s): {', '.join(role['fresh_exps'])}")
                if role["uncomp_keys"]:
                    role_assumps.append(f"assumes uncompromised key(s): {', '.join(role['uncomp_keys'])}")
                if role["pen_uncomp"]:
                    role_assumps.append(f"assumes adversary cannot originate: {', '.join(role['pen_uncomp'])}")
                if role["conf_chans"]:
                    role_assumps.append(f"uses confidential channel(s): {', '.join(role['conf_chans'])}")
                if role["auth_chans"]:
                    role_assumps.append(f"uses authenticated channel(s): {', '.join(role['auth_chans'])}")
                if role_assumps:
                    lines.append(f"  Role assumptions: {'; '.join(role_assumps)}.")
    else:
        lines.append(
            f"The {proto_label} protocol coordinates message exchanges between honest principals "
            f"to establish authenticated and confidential communication."
        )

    # Section 3: Trust Assumptions & Channel/State Properties
    trust_bullets: List[str] = []
    agg_non: List[str] = []
    agg_pnon: List[str] = []
    agg_conf: List[str] = []
    agg_auth: List[str] = []
    agg_uniq: List[str] = []
    for sc in skeleton_scenarios:
        for x in sc["non_orig"]:
            if x not in agg_non:
                agg_non.append(x)
        for x in sc["pen_non_orig"]:
            if x not in agg_pnon:
                agg_pnon.append(x)
        for x in sc["conf"]:
            if x not in agg_conf:
                agg_conf.append(x)
        for x in sc["auth"]:
            if x not in agg_auth:
                agg_auth.append(x)
        for x in sc["uniq"]:
            if x not in agg_uniq:
                agg_uniq.append(x)

    if agg_non:
        trust_bullets.append(f"Long-term uncompromised secrets/keys: {', '.join(agg_non[:8])}.")
    if agg_pnon:
        trust_bullets.append(f"Values protected against adversary origination: {', '.join(agg_pnon[:8])}.")
    if agg_conf or "conf" in feature_tags:
        ch_list = ", ".join(agg_conf[:6]) if agg_conf else "protected protocol channels"
        trust_bullets.append(f"Confidentiality-protected channels preventing eavesdropping: {ch_list}.")
    if agg_auth or "auth" in feature_tags:
        ch_list = ", ".join(agg_auth[:6]) if agg_auth else "authenticated protocol channels"
        trust_bullets.append(f"Integrity- and origin-authenticated channels preventing spoofing: {ch_list}.")
    if agg_uniq:
        trust_bullets.append(f"Freshness assumptions on session values/exponents: {', '.join(agg_uniq[:8])}.")
    if "locn" in feature_tags:
        trust_bullets.append(
            "Principals maintain persistent stateful storage locations with ordered read and write transitions."
        )
    if has_rules:
        trust_bullets.append(
            "The execution environment enforces domain-specific state transition and ordering invariants."
        )

    lines.append("")
    lines.append("3. Trust, Channel, and Freshness Assumptions")
    if trust_bullets:
        for b in trust_bullets:
            lines.append(f"- {b}")
    else:
        lines.append(
            "- Honest principals protect their private credentials and verify cryptographic bindings "
            "before accepting peer messages."
        )

    # Section 4: Security Objectives
    lines.append("")
    lines.append("4. Security Objectives")
    goal_bullets: List[str] = []
    seen_goals: set[str] = set()
    for sc in skeleton_scenarios:
        r_str = ", ".join(sc["roles"]) if sc["roles"] else "a principal"
        if sc["secrets"]:
            sec_str = ", ".join(sc["secrets"])
            g = f"Secrecy: When {r_str} executes the protocol, {sec_str} MUST remain secret from an active network adversary."
        else:
            g = f"Authentication: When {r_str} completes its session, the corresponding honest peer(s) MUST have executed matching protocol steps."
        if g not in seen_goals:
            seen_goals.add(g)
            goal_bullets.append(g)

    for sf in sas_formulas[:6]:
        ck = str(sf.get("conclusion_kind") or "")
        p_roles = [_scrub_identifier_for_prose(r) for r in (sf.get("premise_roles") or []) if r]
        r_label = ", ".join(p_roles) if p_roles else "participating principals"
        if ck == "false_secrecy_or_impossible" and sf.get("has_listener_premise"):
            g = f"Confidentiality invariant: No adversary can recover protected secrets observed during a run of {r_label}."
        elif ck == "single_shape_exists":
            g = f"Unique execution guarantee: A completed run of {r_label} uniquely determines the matching peer execution."
        elif ck == "disjunctive_or":
            g = f"Bounded execution guarantee: A completed run of {r_label} admits only a finite set of authorized peer executions."
        else:
            continue
        if g not in seen_goals:
            seen_goals.add(g)
            goal_bullets.append(g)

    if not goal_bullets:
        goal_bullets.append(
            "Mutual authentication and confidentiality of exchanged session secrets under an active Dolev-Yao network adversary."
        )
    for g in goal_bullets[:10]:
        lines.append(f"- {g}")

    spec_text = _scrub_spec_text_zero_leakage("\n".join(lines))
    is_clean, violations = validate_spec_has_zero_cpsa_leakage(spec_text)
    if not is_clean:
        logger.warning(
            "Deterministic reverse-spec for %s needed secondary leakage scrub (violations=%s)",
            filename,
            violations,
        )
        for v in violations:
            spec_text = re.sub(re.escape(v), "protocol-term", spec_text, flags=re.IGNORECASE)
        spec_text = _scrub_spec_text_zero_leakage(spec_text)
    return spec_text


def _extract_feature_tags(scm_text: str, algebra: str) -> List[str]:
    """Extracts canonical MITRE CPSA feature tags from comment-stripped `.scm` code."""
    code_only = _strip_scm_line_comments_and_strings(scm_text)
    tags: List[str] = []
    if re.search(r"\(\s*defmacro\b", code_only):
        tags.append("defmacro")
    if re.search(r"\(\s*conf\b", code_only):
        tags.append("conf")
    if re.search(r"\(\s*auth\b", code_only):
        tags.append("auth")
    if re.search(r"\blocn\b|\(\s*(?:load|stor)\b", code_only):
        tags.append("locn")
    if re.search(r"\(\s*defgoal\b", code_only):
        tags.append("defgoal")
    if re.search(r"\(\s*uniq-gen\b", code_only):
        tags.append("uniq-gen")
    if re.search(r"\(\s*pen-non-orig\b", code_only):
        tags.append("pen-non-orig")

    herald_span = _extract_herald_form(scm_text)
    if herald_span is not None:
        h_code = _strip_scm_line_comments_and_strings(herald_span[2])
        # Check for nested option forms like `(bound 15)`, `(limit 100)`, `(algebra ...)` inside `(herald ...)`
        if "(" in h_code[1:-1]:
            tags.append("herald_options")

    if re.search(r"\(\s*defrule\b", code_only):
        tags.append("rule")
    if str(algebra).lower() == "diffie-hellman":
        tags.append("diffie-hellman")
    return tags


def _run_subprocess_hard_timeout(
    cmd: List[str],
    *,
    cwd: Path,
    timeout_seconds: float,
    stdin_text: Optional[str] = None,
) -> Tuple[int, str, str, bool]:
    """Runs subprocess with hard process-group termination on timeout.
    Returns `(returncode, stdout, stderr, timed_out)`.
    """
    env = os.environ.copy()
    env["PATH"] = f"{SYSTEM_CONFIG.CABAL_BIN_DIR}:{env.get('PATH', '')}"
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
        out, err = proc.communicate(input=stdin_text, timeout=timeout_seconds)
        return proc.returncode, out or "", err or "", False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.kill()
            proc.communicate(timeout=2.0)
        except Exception:
            pass
        return -1, "", f"Command timed out after {timeout_seconds:.1f}s", True


def _ensure_clean_herald_for_mitre(scm_text: str, filename: str, algebra: str) -> str:
    """Ensures a MITRE-149 `.scm` file always carries a top-level `(herald ...)` form."""
    if _extract_herald_form(scm_text) is not None:
        return _ensure_dh_herald_consistency(scm_text)
    title = _humanize_title_from_filename(filename).replace('"', "'")
    if algebra == "diffie-hellman":
        herald = f'(herald "{title}" (algebra diffie-hellman))'
    else:
        herald = f'(herald "{title}")'
    return f"{herald}\n\n{scm_text.lstrip()}"


def _extract_native_defgoals_with_verdicts(
    canonical_scm: str,
    cpsa_stdout: str,
    goalsat_stdout: str,
) -> List[Dict[str, Any]]:
    """Pairs native `(defgoal ...)` forms in a MITRE `.scm` file with their `cpsa4goalsat` verdicts."""
    goal_spans = _find_sexpr_spans(canonical_scm, "defgoal", top_level_only=True)
    if not goal_spans:
        return []
    parsed_gs = parse_goalsat_output(goalsat_stdout)
    parsed_txt_ce = dict(_parse_goals_txt_counterexamples(cpsa_stdout))
    entries: List[Dict[str, Any]] = []
    for idx, (s, e) in enumerate(goal_spans):
        sexpr = canonical_scm[s:e].strip()
        root_lbl: Optional[int] = None
        ce_labels: List[int] = []
        satisfied = False
        if idx < len(parsed_gs):
            root_lbl, gs_ce = parsed_gs[idx]
            merged_ce = list(gs_ce)
            for lbl in parsed_txt_ce.get(root_lbl, []):
                if lbl not in merged_ce:
                    merged_ce.append(lbl)
            ce_labels = merged_ce
            satisfied = len(ce_labels) == 0
        entries.append(
            {
                "goal_index": idx,
                "goal_sexpr": sexpr,
                "root_label": root_lbl,
                "satisfied": satisfied,
                "counterexample_labels": ce_labels,
                "verdict": "SATISFIED" if satisfied else "COUNTEREXAMPLE_FOUND",
                "source": "mitre_native_defgoal",
            }
        )
    return entries


def _count_roles_in_scm(scm_text: str) -> int:
    """Returns the maximum number of `(defrole ...)` declarations inside any single `(defprotocol ...)`."""
    proto_spans = _find_sexpr_spans(scm_text, "defprotocol", top_level_only=True)
    if not proto_spans:
        code = _strip_scm_line_comments_and_strings(scm_text)
        return len(re.findall(r"\(\s*defrole\b", code))
    max_roles = 0
    for s, e in proto_spans:
        block_code = _strip_scm_line_comments_and_strings(scm_text[s:e])
        n_roles = len(re.findall(r"\(\s*defrole\b", block_code))
        if n_roles > max_roles:
            max_roles = n_roles
    return max_roles


def _synthesize_spec_with_optional_llm(
    *,
    deterministic_spec: str,
    filename: str,
    algebra: str,
    model: str,
    cost_tracker: PipelineCostTracker,
) -> Tuple[str, bool]:
    """Optionally rewrites a deterministic reverse-spec into fluent RFC-style prose via LLM,
    strictly enforcing `validate_spec_has_zero_cpsa_leakage` and USD budget cap."""
    try:
        cost_tracker.check_budget_or_raise()
    except CostBudgetExceededError as exc:
        logger.warning("MITRE-149 LLM spec synthesis budget cap reached (%s); using deterministic spec", exc)
        return deterministic_spec, False

    system_prompt = (
        "You are a technical cryptographic standards editor. Rewrite the provided structured "
        "protocol description into a concise, realistic RFC-style natural-language protocol "
        "specification. STRICT REQUIREMENT: Do NOT include ANY Lisp/Scheme parentheses, S-expressions, "
        "or formal tool syntax (never mention CPSA, defprotocol, defrole, defskeleton, defstrand, "
        "defmacro, defgoal, deflistener, herald, uniq-orig, uniq-gen, non-orig, pen-non-orig, or vars)."
    )
    user_prompt = (
        f"Rewrite the following cryptographic protocol summary ({filename}, algebra={algebra}) "
        f"into crisp prose preserving every principal, message exchange step, cryptographic primitive, "
        f"trust assumption, and security goal:\n\n{deterministic_spec}"
    )
    try:
        llm_kwargs = SYSTEM_CONFIG.get_llm_kwargs(model, temperature=0.2, max_tokens=1500)
        resp = complete_llm_request(
            llm_kwargs,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            timeout=120,
            stage="distill",
        )
        cost_tracker.record_llm_call(resp, role="distiller", model_name=model, stage=1)
        content = ""
        if getattr(resp, "choices", None):
            content = str(resp.choices[0].message.content or "").strip()
        if content:
            is_clean, violations = validate_spec_has_zero_cpsa_leakage(content)
            if is_clean:
                return content, True
            logger.warning(
                "LLM reverse-spec for %s leaked CPSA syntax (%s); falling back to deterministic spec",
                filename,
                violations,
            )
    except Exception as exc:
        logger.warning("LLM reverse-spec synthesis failed for %s (%s); using deterministic spec", filename, exc)
    return deterministic_spec, False


def audit_single_mitre_example(
    scm_path: Path,
    *,
    timeout_seconds: float = 10.0,
    include_mutants: bool = True,
    max_mutants: int = 3,
) -> Dict[str, Any]:
    """Audits, canonicalizes, compiles, and mines a single MITRE CPSA 4.4.9 `.scm` example."""
    start_ts = time.monotonic()
    scm_path = Path(scm_path).resolve()
    raw_scm = scm_path.read_text(encoding="utf-8", errors="replace")
    algebra = detect_algebra_from_cpsa_text(raw_scm)
    heralded_scm = _ensure_clean_herald_for_mitre(raw_scm, scm_path.name, algebra)
    canonical_scm_raw, cpsa4pp_ok = canonicalize_cpsa_scm(
        heralded_scm,
        preserve_header_banner=False,
        timeout_seconds=timeout_seconds,
    )
    canonical_scm = canonical_scm_raw.strip() if cpsa4pp_ok else heralded_scm.strip()
    feature_tags = _extract_feature_tags(canonical_scm, algebra=algebra)
    role_count = _count_roles_in_scm(canonical_scm)

    cpsa4_bin = SYSTEM_CONFIG.resolve_mitre_binary("cpsa4")
    shapes_bin = SYSTEM_CONFIG.resolve_mitre_binary("cpsa4shapes")
    goalsat_bin = SYSTEM_CONFIG.resolve_mitre_binary("cpsa4goalsat")

    compiled_ok = False
    timed_out = False
    compile_error: Optional[str] = None
    shapes_analysis: Dict[str, Any] = {}
    exploration_telemetry: Dict[str, Any] = {}
    security_findings: Dict[str, Any] = {}
    sas_formulas: List[Dict[str, Any]] = []
    goalsat_executed = False
    native_goals: List[Dict[str, Any]] = []
    realized_shapes_count = 0

    if cpsa4_bin is not None:
        with tempfile.TemporaryDirectory(prefix="mitre149_") as td:
            td_path = Path(td)
            in_scm = td_path / scm_path.name
            in_scm.write_text(canonical_scm + "\n", encoding="utf-8")

            rc, out_txt, err_txt, did_timeout = _run_subprocess_hard_timeout(
                [str(cpsa4_bin), "+RTS", "-M512m", "-RTS", str(in_scm)],
                cwd=td_path,
                timeout_seconds=timeout_seconds,
            )
            timed_out = did_timeout
            if not did_timeout and rc == 0 and out_txt.strip():
                compiled_ok = True
                trace_txt_path = td_path / f"{scm_path.stem}.txt"
                trace_txt_path.write_text(out_txt, encoding="utf-8")
                exploration_telemetry = analyze_exploration_txt(trace_txt_path)

                # Run cpsa4shapes
                if shapes_bin is not None:
                    sh_rc, sh_out, _sh_err, sh_to = _run_subprocess_hard_timeout(
                        [str(shapes_bin), str(trace_txt_path)],
                        cwd=td_path,
                        timeout_seconds=min(timeout_seconds, 10.0),
                    )
                    if not sh_to and sh_rc == 0 and sh_out.strip():
                        shapes_txt_path = td_path / f"{scm_path.stem}_shapes.txt"
                        shapes_txt_path.write_text(sh_out, encoding="utf-8")
                        shapes_analysis = analyze_shapes_txt(shapes_txt_path)
                        realized_shapes_count = int(shapes_analysis.get("total_realized_shapes", 0) or 0)

                # Run cpsa4sas -a <algebra>
                sas_report = extract_shape_analysis_sentences(
                    trace_txt_path,
                    algebra=algebra,
                    timeout_seconds=min(timeout_seconds, 10.0),
                )
                if sas_report.executed:
                    sas_formulas = [f.model_dump() for f in sas_report.formulas]

                # Run cpsa4goalsat if file contains native (defgoal ...)
                if "defgoal" in feature_tags and goalsat_bin is not None:
                    gs_rc, gs_out, _gs_err, gs_to = _run_subprocess_hard_timeout(
                        [str(goalsat_bin)],
                        cwd=td_path,
                        timeout_seconds=min(timeout_seconds, 10.0),
                        stdin_text=out_txt,
                    )
                    if not gs_to and gs_rc == 0:
                        goalsat_executed = True
                        native_goals = _extract_native_defgoals_with_verdicts(
                            canonical_scm,
                            out_txt,
                            gs_out,
                        )

                security_findings = compute_security_findings(
                    shapes_analysis=shapes_analysis or None,
                    exploration_telemetry=exploration_telemetry or None,
                    sas_formulas=sas_formulas,
                )
            else:
                compile_error = (err_txt or out_txt or f"cpsa4 exited rc={rc}").strip()[:300]
                logger.debug(
                    "MITRE-149 %s did not compile cleanly (timed_out=%s, rc=%d): %s",
                    scm_path.name,
                    timed_out,
                    rc,
                    compile_error,
                )
    else:
        compile_error = "cpsa4 binary not found"

    # Synthesize clean CPSA-leak-free reverse specification ($0 deterministic)
    spec_text = synthesize_deterministic_spec_from_scm(
        canonical_scm,
        filename=scm_path.name,
        algebra=algebra,
        feature_tags=feature_tags,
        sas_formulas=sas_formulas,
    )
    zero_leakage, leakage_violations = validate_spec_has_zero_cpsa_leakage(spec_text)

    regime_info = classify_protocol_regimes(
        spec_text,
        title=_humanize_title_from_filename(scm_path.name),
        filename=scm_path.name,
        algebra=algebra,
        feature_tags=feature_tags,
        role_count=role_count,
    )

    # Optionally mint compiler-verified mutant DPO/repair pairs
    # Note: Use single underscore (`mitre149_<stem>`) — NEVER double underscore `__` — so
    # `split_hygiene.extract_document_base_key` does not collapse distinct MITRE examples into 1 cluster.
    protocol_id = f"mitre149_{re.sub(r'[^a-z0-9]+', '_', scm_path.stem.lower()).strip('_')}"
    mutant_pairs_dicts: List[Dict[str, Any]] = []
    if include_mutants and compiled_ok and max_mutants > 0 and zero_leakage:
        dpo_prompt_messages = [
            {"role": "system", "content": DPO_CODE_ONLY_SCM_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"Synthesize a formally verified MITRE CPSA 4.4.9 specification for "
                    f"{_humanize_title_from_filename(scm_path.name)} from the following protocol specification:\n\n"
                    f"{spec_text}"
                ),
            },
        ]
        mut_pairs = generate_compiler_verified_mutant_dpo_pairs(
            prompt_messages=dpo_prompt_messages,
            chosen_target=canonical_scm,
            target_format="scm",
            max_mutants=max_mutants,
        )
        for mp in mut_pairs:
            d = mp.model_dump()
            d.update(
                {
                    "protocol_id": protocol_id,
                    "rfc_id": protocol_id,
                    "protocol_name": scm_path.stem,
                    "folder_name": protocol_id,
                    "filename": scm_path.name,
                    "algebra": algebra,
                    "target_format": "scm",
                    "regime": regime_info["primary_regime"],
                    "source": "mitre_149",
                    "cpsa4pp_canonicalized": cpsa4pp_ok,
                    "cpsa4diff_verified": True,
                    "chosen": list(dpo_prompt_messages) + [{"role": "assistant", "content": mp.chosen_response}],
                    "rejected": list(dpo_prompt_messages) + [{"role": "assistant", "content": mp.rejected_response}],
                }
            )
            mutant_pairs_dicts.append(d)

    elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
    logger.debug(
        "Audited MITRE-149 %s | compiled=%s timeout=%s algebra=%s tags=%s shapes=%d sas=%d "
        "native_goals=%d mutants=%d zero_leak=%s (%.1f ms)",
        scm_path.name,
        compiled_ok,
        timed_out,
        algebra,
        feature_tags,
        realized_shapes_count,
        len(sas_formulas),
        len(native_goals),
        len(mutant_pairs_dicts),
        zero_leakage,
        elapsed_ms,
    )

    return {
        "protocol_id": protocol_id,
        "filename": scm_path.name,
        "source_path": str(scm_path),
        "source": "mitre_149",
        "title": _humanize_title_from_filename(scm_path.name),
        "algebra": algebra,
        "role_count": role_count,
        "feature_tags": feature_tags,
        "regime": regime_info["primary_regime"],
        "matched_regimes": regime_info["matched_regimes"],
        "difficulty_score": regime_info["difficulty_score"],
        "cpsa4pp_canonicalized": cpsa4pp_ok,
        "compiled_ok": compiled_ok,
        "timed_out": timed_out,
        "compile_error": compile_error,
        "realized_shapes_count": realized_shapes_count,
        "shapes_analysis": shapes_analysis,
        "exploration_telemetry": exploration_telemetry,
        "security_findings": security_findings,
        "sas_formulas": sas_formulas,
        "sas_formulas_count": len(sas_formulas),
        "goalsat_executed": goalsat_executed,
        "native_goals": native_goals,
        "spec_text": spec_text,
        "spec_synthesis_mode": "deterministic",
        "zero_leakage_spec": zero_leakage,
        "leakage_violations": leakage_violations,
        "canonical_scm": canonical_scm,
        "mutant_pairs": mutant_pairs_dicts,
        "mutant_pairs_count": len(mutant_pairs_dicts),
        "elapsed_ms": elapsed_ms,
    }


def build_mitre_149_corpus(
    examples_dir: Optional[Path] = None,
    output_dir: Optional[Path] = None,
    *,
    max_examples: Optional[int] = None,
    include_mutants: bool = True,
    max_mutants_per_example: int = 3,
    synthesize_specs_with_llm: bool = False,
    model: Optional[str] = None,
    max_cost_usd: float = 0.25,
    timeout_per_file: float = 10.0,
) -> Dict[str, Any]:
    """Audits and compiles MITRE's 149-example CPSA corpus into leak-free training records
    and compiler-verified mutant DPO pairs.

    Defaults to `$0` deterministic reverse-spec synthesis (`synthesize_specs_with_llm=False`).
    When `output_dir` is provided, writes:
    - `mitre_149_corpus.jsonl`
    - `mitre_149_mutants_dpo.jsonl`
    - `mitre_149_audit.json`
    """
    start_ts = time.monotonic()
    resolved_dir = Path(examples_dir or (SYSTEM_CONFIG.CPSA_KB_DIR / "03_examples_scm")).resolve()
    if not resolved_dir.exists():
        raise FileNotFoundError(f"MITRE examples directory does not exist: {resolved_dir}")

    scm_files = sorted(resolved_dir.glob("*.scm"))
    if max_examples is not None:
        scm_files = scm_files[: max(0, int(max_examples))]

    logger.info(
        "Building MITRE-149 corpus from %s (%d .scm files, include_mutants=%s, max_mutants=%d, llm_specs=%s)",
        resolved_dir,
        len(scm_files),
        include_mutants,
        max_mutants_per_example,
        synthesize_specs_with_llm,
    )

    llm_tracker = PipelineCostTracker()
    llm_tracker.set_budget_limits(max_batch_cost_usd=max_cost_usd)
    resolved_llm_model = model
    if synthesize_specs_with_llm and not resolved_llm_model:
        try:
            resolved_llm_model = SYSTEM_CONFIG.resolve_model("distill")
        except ValueError:
            logger.warning("synthesize_specs_with_llm=True but no model configured; falling back to $0 deterministic specs")
            synthesize_specs_with_llm = False

    records: List[Dict[str, Any]] = []
    all_mutant_pairs: List[Dict[str, Any]] = []
    feature_counter: Counter[str] = Counter()
    regime_counter: Counter[str] = Counter()
    compiled_ok_count = 0
    compile_failed_count = 0
    compile_timed_out_count = 0
    sas_formulas_total = 0
    goalsat_checked_count = 0
    zero_leakage_specs_count = 0
    llm_specs_synthesized = 0

    for idx, scm_path in enumerate(scm_files, start=1):
        rec = audit_single_mitre_example(
            scm_path,
            timeout_seconds=timeout_per_file,
            include_mutants=include_mutants,
            max_mutants=max_mutants_per_example,
        )

        if synthesize_specs_with_llm and resolved_llm_model and rec["compiled_ok"]:
            rewritten_spec, used_llm = _synthesize_spec_with_optional_llm(
                deterministic_spec=rec["spec_text"],
                filename=rec["filename"],
                algebra=rec["algebra"],
                model=resolved_llm_model,
                cost_tracker=llm_tracker,
            )
            if used_llm:
                rec["spec_text"] = rewritten_spec
                rec["spec_synthesis_mode"] = "llm_rewritten"
                is_clean, violations = validate_spec_has_zero_cpsa_leakage(rewritten_spec)
                rec["zero_leakage_spec"] = is_clean
                rec["leakage_violations"] = violations
                llm_specs_synthesized += 1

        if rec["compiled_ok"]:
            compiled_ok_count += 1
        else:
            compile_failed_count += 1
            if rec["timed_out"]:
                compile_timed_out_count += 1

        for tag in rec["feature_tags"]:
            feature_counter[tag] += 1
        regime_counter[rec["regime"]] += 1
        sas_formulas_total += int(rec["sas_formulas_count"])
        if rec["goalsat_executed"]:
            goalsat_checked_count += 1
        if rec["zero_leakage_spec"]:
            zero_leakage_specs_count += 1

        all_mutant_pairs.extend(rec["mutant_pairs"])
        records.append(rec)

        if idx % 25 == 0 or idx == len(scm_files):
            logger.info(
                "MITRE-149 progress: %d/%d files | compiled_ok=%d | failed=%d | timed_out=%d | "
                "sas=%d | mutants=%d | elapsed=%.1f ms",
                idx,
                len(scm_files),
                compiled_ok_count,
                compile_failed_count,
                compile_timed_out_count,
                sas_formulas_total,
                len(all_mutant_pairs),
                (time.monotonic() - start_ts) * 1000.0,
            )

    feature_counts = {tag: int(feature_counter.get(tag, 0)) for tag in _ALL_FEATURE_TAGS}
    elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)

    artifact_paths: Dict[str, str] = {}
    if output_dir is not None:
        out_root = Path(output_dir).resolve()
        out_root.mkdir(parents=True, exist_ok=True)
        corpus_jsonl = out_root / "mitre_149_corpus.jsonl"
        mutants_jsonl = out_root / "mitre_149_mutants_dpo.jsonl"
        audit_json = out_root / "mitre_149_audit.json"

        with open(corpus_jsonl, "w", encoding="utf-8") as fh:
            for rec in records:
                compact_rec = {k: v for k, v in rec.items() if k != "mutant_pairs"}
                fh.write(json.dumps(compact_rec) + "\n")

        with open(mutants_jsonl, "w", encoding="utf-8") as fh:
            for mp in all_mutant_pairs:
                fh.write(json.dumps(mp) + "\n")

        audit_payload = {
            "examples_dir": str(resolved_dir),
            "total_examples": len(records),
            "compiled_ok": compiled_ok_count,
            "compile_failed": compile_failed_count,
            "compile_timed_out": compile_timed_out_count,
            "feature_counts": feature_counts,
            "regime_counts": dict(regime_counter),
            "sas_formulas_total": sas_formulas_total,
            "goalsat_checked_count": goalsat_checked_count,
            "mutant_pairs_count": len(all_mutant_pairs),
            "zero_leakage_specs_count": zero_leakage_specs_count,
            "llm_specs_synthesized": llm_specs_synthesized,
            "llm_cost_usd": llm_tracker.get_batch_summary().get("total_cost_usd", 0.0),
            "elapsed_ms": elapsed_ms,
        }
        audit_json.write_text(json.dumps(audit_payload, indent=2), encoding="utf-8")

        artifact_paths = {
            "corpus_jsonl": str(corpus_jsonl),
            "mutants_dpo_jsonl": str(mutants_jsonl),
            "audit_json": str(audit_json),
        }
        logger.info(
            "Wrote MITRE-149 corpus artifacts to %s (corpus=%d, mutants=%d)",
            out_root,
            len(records),
            len(all_mutant_pairs),
        )

    logger.info(
        "MITRE-149 corpus build complete in %.1f ms | total=%d | compiled_ok=%d | timed_out=%d | "
        "sas=%d | mutants=%d | zero_leakage=%d/%d | features=%s",
        elapsed_ms,
        len(records),
        compiled_ok_count,
        compile_timed_out_count,
        sas_formulas_total,
        len(all_mutant_pairs),
        zero_leakage_specs_count,
        len(records),
        feature_counts,
    )

    return {
        "examples_dir": str(resolved_dir),
        "total_examples": len(records),
        "compiled_ok": compiled_ok_count,
        "compile_failed": compile_failed_count,
        "compile_timed_out": compile_timed_out_count,
        "feature_counts": feature_counts,
        "regime_counts": dict(regime_counter),
        "sas_formulas_total": sas_formulas_total,
        "goalsat_checked_count": goalsat_checked_count,
        "mutant_pairs_count": len(all_mutant_pairs),
        "zero_leakage_specs_count": zero_leakage_specs_count,
        "llm_specs_synthesized": llm_specs_synthesized,
        "elapsed_ms": elapsed_ms,
        "records": records,
        "mutant_pairs": all_mutant_pairs,
        "artifact_paths": artifact_paths,
    }
