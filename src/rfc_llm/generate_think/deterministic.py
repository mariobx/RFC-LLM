"""Deterministic AST + Compiler Trajectory `<think>` Compiler (Zero LLM Calls)."""

from typing import Any, Dict, List

from rfc_llm.generate_think.hygiene import (
    _clean_compiler_diagnostic,
    _clean_herald_comment,
    _clean_rfc_title,
    _format_json_term,
    _format_sexpr,
    _humanize_compiler_diagnostic,
    _normalize_target_format,
)
from rfc_llm.generate_think.think_schema import SynthesizedReasoningSteps

__all__ = [
    "compile_deterministic_reasoning_steps",
    "_extract_compiler_backtracking_summary",
    "_compile_deterministic_json_reasoning_steps",
]


def _extract_compiler_backtracking_summary(
    trajectory_data: Dict[str, Any],
    target_format: str = "scm",
) -> str:
    """Extracts Stage 2, Stage 5, and Stage 6 pitfalls as forward-looking CPSA design self-checks
    without exposing raw Haskell AST dumps or CLI flags.
    """
    fmt = _normalize_target_format(target_format)
    lines: List[str] = []
    algebra = trajectory_data.get("rfc_metadata", {}).get("algebra", "basic")

    stage2 = trajectory_data.get("stage2_initial_extraction", {})
    if stage2.get("schema_self_correction_triggered") and stage2.get("schema_validation_error"):
        lines.append(
            f"- Self-check on CPSA AST scoping: avoid `{_humanize_compiler_diagnostic(stage2['schema_validation_error'])}`."
        )

    stage5 = trajectory_data.get("stage5_preflight_gate", {})
    seen_diags: set = set()
    for att in stage5.get("repair_attempts", []):
        diag = _humanize_compiler_diagnostic(
            att.get("parsed_diagnostic") or att.get("raw_stderr"),
            fallback="role executability violation",
        )
        if diag in seen_diags:
            continue
        seen_diags.add(diag)
        inputs_hint = "`inputs`" if fmt == "json" else "`(inputs ...)`"
        lines.append(
            f"- Modeling pitfall to catch naturally mid-thought ('Wait—let me check CPSA 4.4.9 rules...'): "
            f"a naive draft would violate CPSA's invariant ({diag}). Reason organically from first principles "
            f"about how our sorts, {inputs_hint}, and trace order avoid this trap (do NOT quote raw compiler stderr)."
        )

    stage6 = trajectory_data.get("stage6_cpsa4_solver", {})
    for att in stage6.get("repair_attempts", []):
        diag = _humanize_compiler_diagnostic(
            att.get("parsed_diagnostic") or att.get("raw_stderr"),
            fallback="CPSA solver sort/origination violation",
        )
        if diag in seen_diags:
            continue
        seen_diags.add(diag)
        lines.append(
            f"- Modeling pitfall to catch naturally mid-thought ('Hold on—let me verify CPSA sort and origination rules...'): "
            f"a naive draft would hit ({diag}). Explain organically how our role and skeleton assumptions prevent it."
        )

    if fmt == "json":
        if algebra == "diffie-hellman":
            lines.append(
                "- Proactive DH self-check ('Wait, let me verify CPSA Diffie-Hellman exponent rules...'): "
                "any fresh private exponent sent in `[\"exp\", [\"gen\"], \"x\"]` must have sort `\"rndx\"` "
                "and appear in `unique_generated` (never `unique_originating` or `inputs`), while the peer "
                "receiving that public share must declare its exponent variable with sort `\"expt\"`."
            )
        else:
            lines.append(
                "- Proactive basic-algebra self-check ('Wait, let me verify CPSA Equation 10.1 and executability rules...'): "
                "encryption keys at the end of `[\"enc\", ..., key]` must be `\"skey\"`, `\"akey\"`, or a valid key constructor "
                "(`[\"ltk\", ...]`, `[\"pubk\", ...]`, `[\"privk\", ...]`, `[\"invk\", ...]`, `[\"hash\", ...]`), never `\"mesg\"`, "
                "and `inputs` must include trace channels and pre-known keys without overlapping `unique_originating`."
            )

        lines.append(
            "- Proactive 3-POV Skeleton self-check: construct separate participant POV skeletons (`strands` omitting "
            "`listeners`) to test multi-strand authentication, and a dedicated secrecy skeleton combining "
            "`listeners` with `non_originating` (never placing a `non_originating` long-term key inside `listeners`)."
        )
        return "\n".join(lines)

    if algebra == "diffie-hellman":
        lines.append(
            "- Proactive DH self-check ('Wait—let me verify CPSA's Diffie-Hellman exponent rules...'): "
            "any fresh private exponent sent in `(exp (gen) x)` must have sort `rndx` with `(uniq-gen x)`, "
            "while the peer receiving that public share must type the received exponent variable as `expt` "
            "(because CPSA requires `rndx` to be sent first and `expt` to be received first)."
        )
    else:
        lines.append(
            "- Proactive basic-algebra self-check ('Wait—let me verify CPSA Equation 10.1 and roletran rules...'): "
            "encryption keys in `(enc ...)` must have sort `skey` or `akey` (never `mesg`), and `(inputs ...)` "
            "must include trace channels and pre-known keys without overlapping `(uniq-orig ...)`."
        )

    lines.append(
        "- Proactive 3-POV Skeleton self-check: construct separate participant POV skeletons (`defstrandmax` with "
        "NO `deflistener`) to test multi-strand authentication, and a dedicated secrecy skeleton with "
        "`(deflistener ...)` and `(non-orig ...)` to test confidentiality."
    )
    return "\n".join(lines)


def _compile_deterministic_json_reasoning_steps(trajectory_data: Dict[str, Any]) -> SynthesizedReasoningSteps:
    """Deterministically compiles a JSON-IR-native 5-step <think> trace directly from `final_ast`
    and compiler trajectory (zero LLM calls, zero raw Lisp S-expressions).
    """
    rfc_meta = trajectory_data.get("rfc_metadata", {})
    rfc_id = rfc_meta.get("rfc_id", "Unknown RFC")
    rfc_title = rfc_meta.get("rfc_title", "Unknown Protocol")
    principals = rfc_meta.get("participating_principals", [])
    sections = rfc_meta.get("selected_sections", [])

    final_out = trajectory_data.get("final_verified_output", {})
    final_ast = final_out.get("final_ast") or trajectory_data.get("stage2_initial_extraction", {}).get("initial_ast") or {}
    algebra = final_ast.get("message_algebra") or rfc_meta.get("algebra", "basic")
    protocol_name = final_ast.get("protocol_name") or rfc_meta.get("protocol_name") or "protocol"
    clean_title = _clean_rfc_title(rfc_title)
    herald_comment = (
        _clean_herald_comment(
            final_ast.get("herald_comment"),
            rfc_title=clean_title,
            protocol_name=protocol_name,
        )
        or ""
    ).strip()
    roles = final_ast.get("roles", [])
    skeletons = final_ast.get("skeletons", [])

    # Step 1: Protocol & Algebra
    algebra_rationale = (
        'Because the handshake employs ephemeral Diffie-Hellman exponentiation `["exp", ["gen"], ...]` to establish '
        'shared session keys, we must set `message_algebra: "diffie-hellman"` rather than `"basic"`.'
        if algebra == "diffie-hellman"
        else 'Because the protocol relies on symmetric/asymmetric encryption, nonces, hashes, and signatures without '
        'Diffie-Hellman group exponentiation, we set `message_algebra: "basic"`.'
    )
    scope_suffix = f" Scope note: {herald_comment}" if herald_comment else ""
    step1 = (
        f"Let's analyze {rfc_id} ({clean_title}), focusing on sections {', '.join(sections) or 'describing the core exchange'}. "
        f'We will build the `CPSAProtocolSpecification` JSON with `protocol_name: "{protocol_name}"` covering {len(roles)} '
        f"primary roles ({', '.join(r.get('role_name', '') for r in roles) or ', '.join(principals)}). "
        f"{algebra_rationale}{scope_suffix}"
    ).strip()

    # Step 2: Principals & Variables
    role_var_paragraphs: List[str] = []
    for role in roles:
        r_name = role.get("role_name", "role")
        r_desc = role.get("description") or f"Participant role `{r_name}`"
        var_items: List[str] = []
        for var in role.get("variables", []):
            v_name = var.get("name")
            v_sort = var.get("sort")
            v_rfc = var.get("rfc_field")
            v_desc = var.get("description")
            mapping_str = f'`{{"name": "{v_name}", "sort": "{v_sort}"}}`'
            if v_rfc:
                mapping_str += f" [rfc_field: {v_rfc}]"
            if v_desc:
                mapping_str += f": {v_desc}"
            var_items.append(mapping_str)
        role_var_paragraphs.append(
            f'For role `role_name: "{r_name}"` ({r_desc}), we populate `variables` with: '
            + "; ".join(var_items)
            + "."
        )
    step2 = "\n".join(role_var_paragraphs) if role_var_paragraphs else "We map each role's fields into typed `variables` entries."

    # Step 3: Message Flow & Terms (JSON prefix arrays)
    trace_paragraphs: List[str] = []
    for role in roles:
        r_name = role.get("role_name", "role")
        ev_lines: List[str] = []
        for idx, ev in enumerate(role.get("trace", [])):
            direction = ev.get("direction", "send")
            chan = ev.get("channel") or ev.get("location") or ""
            term_json = _format_json_term(ev.get("message_term", ""))
            ev_desc = ev.get("description") or f"Event {idx}"
            if chan:
                ev_obj = f'{{"direction": "{direction}", "channel": "{chan}", "message_term": {term_json}}}'
            else:
                ev_obj = f'{{"direction": "{direction}", "message_term": {term_json}}}'
            ev_lines.append(f"Event {idx} ({ev_desc}) -> `{ev_obj}`")
        trace_paragraphs.append(
            f'In role `"{r_name}"`, the ordered `trace` array is: ' + "; ".join(ev_lines) + "."
        )
    step3 = "\n".join(trace_paragraphs) if trace_paragraphs else "We construct each role's ordered `trace` events with JSON prefix term arrays."

    # Step 4: Compiler Backtracking & Invariants
    backtrack_notes: List[str] = []
    stage5 = trajectory_data.get("stage5_preflight_gate", {})
    stage6 = trajectory_data.get("stage6_cpsa4_solver", {})
    for att in stage5.get("repair_attempts", []):
        diag = _humanize_compiler_diagnostic(
            att.get("parsed_diagnostic") or att.get("raw_stderr"),
            fallback="a role executability error",
        )
        diag_lower = diag.lower()
        if "rndx" in diag_lower or "expt" in diag_lower or "expts must" in diag_lower:
            remedy = (
                'Each freshly generated DH exponent sent first in `["exp", ["gen"], "x"]` must have sort `"rndx"` '
                'and appear in `unique_generated`, while received peer exponents must have sort `"expt"`.'
            )
        elif "sort base" in diag_lower or "malformed base" in diag_lower:
            remedy = (
                'CPSA 4.4.9 deprecates sort `"base"`; we model Diffie-Hellman public shares via '
                '`["exp", ["gen"], "x"]` over `"rndx"`/`"expt"` exponents instead.'
            )
        elif "mesg" in diag_lower:
            remedy = (
                'Per MITRE CPSA Equation 10.1, encryption keys at the end of `["enc", ..., key]` must have sort '
                '`"skey"`, `"akey"`, or a valid key constructor, never `"mesg"`.'
            )
        else:
            remedy = (
                "We must ensure every received `message_term` can be destructured using keys already in scope "
                "or listed in `inputs` without overlapping `unique_originating` / `unique_generated`."
            )
        backtrack_notes.append(
            f"Wait, let me check role executability invariants: "
            f"a naive JSON specification would violate `{diag}`. {remedy}"
        )
    for att in stage6.get("repair_attempts", []):
        diag = _humanize_compiler_diagnostic(
            att.get("parsed_diagnostic") or att.get("raw_stderr"),
            fallback="a sort or origination conflict",
        )
        backtrack_notes.append(
            f"Hold on, when evaluating the strand-space search, we must avoid `{diag}` "
            f"by aligning variable `sort` declarations and origination lists across `roles` and `skeletons`."
        )

    for role in roles:
        r_name = role.get("role_name", "role")
        uo = role.get("unique_originating", [])
        ug = role.get("unique_generated", [])
        no = role.get("non_originating", [])
        ins = role.get("inputs", [])
        outs = role.get("outputs", [])
        inv_parts: List[str] = []
        if uo:
            inv_parts.append(f"`unique_originating: {_format_json_term(uo)}` for freshly originated nonces/identifiers")
        if ug:
            inv_parts.append(f'`unique_generated: {_format_json_term(ug)}` for fresh DH exponents of sort `"rndx"`')
        if no:
            inv_parts.append(f"`non_originating: {_format_json_term(no)}` for uncompromised long-term keys")
        if ins:
            inv_parts.append(f"`inputs: {_format_json_term(ins)}` (disjoint from `unique_originating`/`unique_generated`)")
        if outs:
            inv_parts.append(f"`outputs: {_format_json_term(outs)}`")
        if inv_parts:
            backtrack_notes.append(f'For role `"{r_name}"`, we set: ' + ", ".join(inv_parts) + ".")

    if algebra == "diffie-hellman":
        backtrack_notes.append(
            'Wait, let me verify CPSA Diffie-Hellman exponent discipline in the JSON IR: any exponent chosen freshly '
            'by a role and sent first in `["exp", ["gen"], "x"]` must have sort `"rndx"` and appear in `unique_generated`, '
            'whereas the peer role receiving that public share must declare its exponent variable with sort `"expt"`.'
        )
    else:
        backtrack_notes.append(
            'Wait, let me verify MITRE CPSA Equation 10.1 and role executability invariants in the JSON IR: no variable of '
            'sort `"mesg"` is used as the encryption key in `["enc", ..., key]`, and each role\'s `inputs` contains its '
            'trace channels and initial keys without overlapping `unique_originating`.'
        )
    step4 = " ".join(backtrack_notes)

    # Step 5: Preskeletons
    skel_notes: List[str] = []
    for idx, skel in enumerate(skeletons):
        s_desc = skel.get("description") or skel.get("comment") or f"Preskeleton {idx + 1}"
        strands_str = ", ".join(f'`role_name: "{s.get("role_name")}"`' for s in skel.get("strands", []))
        listeners = skel.get("listeners", [])
        non_orig = skel.get("non_originating", [])
        non_orig_clause = f" and `non_originating: {_format_json_term(non_orig)}`" if non_orig else ""
        if listeners:
            skel_notes.append(
                f"Skeleton {idx + 1} ({s_desc}): sets `strands` for {strands_str} with "
                f"`listeners: {_format_json_term(listeners)}`{non_orig_clause} to test whether the penetrator can learn the secret."
            )
        else:
            skel_notes.append(
                f"Skeleton {idx + 1} ({s_desc}): pure participant POV setting `strands` for {strands_str} and "
                f"omitting `listeners`{non_orig_clause} so CPSA can realize multi-strand authenticated shapes."
            )
    step5 = " ".join(skel_notes) if skel_notes else "We populate `skeletons` with participant POV and secrecy preskeletons."

    full_monologue = "\n\n".join(p.strip() for p in (step1, step2, step3, step4, step5) if p.strip())

    return SynthesizedReasoningSteps(
        step1_protocol_and_algebra=step1,
        step2_principals_and_variables=step2,
        step3_message_flow_and_terms=step3,
        step4_compiler_backtracking_and_invariants=step4,
        step5_preskeleton_verdicts_and_goals=step5,
        full_thinking_monologue=full_monologue,
    )


def compile_deterministic_reasoning_steps(
    trajectory_data: Dict[str, Any],
    target_format: str = "scm",
) -> SynthesizedReasoningSteps:
    """Deterministically compiles a rich 5-step <think> trace directly from the AST and compiler trajectory.

    Requires zero LLM calls while preserving 100% identifier fidelity and compiler backtracking checks.
    """
    if _normalize_target_format(target_format) == "json":
        return _compile_deterministic_json_reasoning_steps(trajectory_data)
    rfc_meta = trajectory_data.get("rfc_metadata", {})
    rfc_id = rfc_meta.get("rfc_id", "Unknown RFC")
    rfc_title = rfc_meta.get("rfc_title", "Unknown Protocol")
    algebra = rfc_meta.get("algebra", "basic")
    principals = rfc_meta.get("participating_principals", [])
    sections = rfc_meta.get("selected_sections", [])

    final_out = trajectory_data.get("final_verified_output", {})
    final_ast = final_out.get("final_ast") or trajectory_data.get("stage2_initial_extraction", {}).get("initial_ast") or {}
    herald_comment = (final_ast.get("herald_comment") or "").strip()
    clean_title = _clean_rfc_title(rfc_title)
    roles = final_ast.get("roles", [])
    skeletons = final_ast.get("skeletons", [])

    # Step 1: Protocol & Algebra
    algebra_rationale = (
        "Because the handshake employs ephemeral Diffie-Hellman exponentiation `(exp (gen) ...)` to establish "
        "shared session keys, we must select the MITRE CPSA `diffie-hellman` message algebra rather than `basic`."
        if algebra == "diffie-hellman"
        else "Because the protocol relies on symmetric/asymmetric encryption, nonces, hashes, and signatures without "
        "Diffie-Hellman group exponentiation, we select the MITRE CPSA `basic` message algebra."
    )
    scope_suffix = f" Scope note: {herald_comment}" if herald_comment else ""
    step1 = (
        f"Let's analyze {rfc_id} ({clean_title}), focusing on sections {', '.join(sections) or 'describing the core exchange'}. "
        f"The interactive cryptographic exchange involves {len(roles)} primary roles ({', '.join(r.get('role_name', '') for r in roles) or ', '.join(principals)}). "
        f"{algebra_rationale}{scope_suffix}"
    ).strip()

    # Step 2: Principals & Variables
    role_var_paragraphs: List[str] = []
    for role in roles:
        r_name = role.get("role_name", "role")
        r_desc = role.get("description") or f"Participant role `{r_name}`"
        var_items: List[str] = []
        for var in role.get("variables", []):
            v_name = var.get("name")
            v_sort = var.get("sort")
            v_rfc = var.get("rfc_field")
            v_desc = var.get("description")
            mapping_str = f"`{v_name}` (sort `{v_sort}`)"
            if v_rfc:
                mapping_str += f" [RFC: {v_rfc}]"
            if v_desc:
                mapping_str += f": {v_desc}"
            var_items.append(mapping_str)
        role_var_paragraphs.append(
            f"For role `{r_name}` ({r_desc}), we declare the following typed variables in `(vars ...)`: "
            + "; ".join(var_items)
            + "."
        )
    step2 = "\n".join(role_var_paragraphs) if role_var_paragraphs else "We map each principal's variables to strict CPSA 4.4.9 sorts."

    # Step 3: Message Flow & Terms
    trace_paragraphs: List[str] = []
    for role in roles:
        r_name = role.get("role_name", "role")
        ev_lines: List[str] = []
        for idx, ev in enumerate(role.get("trace", [])):
            direction = ev.get("direction", "send")
            chan = ev.get("channel") or ev.get("location") or ""
            term_str = _format_sexpr(ev.get("message_term", ""))
            ev_desc = ev.get("description") or f"Event {idx}"
            if chan:
                sexpr_ev = f"({direction} {chan} {term_str})"
            else:
                sexpr_ev = f"({direction} {term_str})"
            ev_lines.append(f"Event {idx} ({ev_desc}) -> `{sexpr_ev}`")
        trace_paragraphs.append(
            f"In role `{r_name}`, the ordered `(trace ...)` sequence is: " + "; ".join(ev_lines) + "."
        )
    step3 = "\n".join(trace_paragraphs) if trace_paragraphs else "We construct the ordered send/recv trace events for each role."

    # Step 4: Compiler Backtracking & Invariants
    backtrack_notes: List[str] = []
    stage5 = trajectory_data.get("stage5_preflight_gate", {})
    stage6 = trajectory_data.get("stage6_cpsa4_solver", {})
    for att in stage5.get("repair_attempts", []):
        diag = _clean_compiler_diagnostic(
            att.get("parsed_diagnostic") or att.get("raw_stderr"),
            fallback="an executability error",
        )
        diag_lower = diag.lower()
        if "rndx" in diag_lower or "expt" in diag_lower or "expts must" in diag_lower:
            remedy = (
                "Each freshly generated DH exponent sent first in `(exp (gen) x)` must have sort `rndx` "
                "with `(uniq-gen x)`, while received peer exponents must have sort `expt`."
            )
        elif "sort base" in diag_lower or "malformed base" in diag_lower:
            remedy = (
                "CPSA 4.4.9 deprecates sort `base`; we must model Diffie-Hellman public shares via "
                "`(exp (gen) x)` over `rndx`/`expt` exponents instead."
            )
        elif "mesg" in diag_lower:
            remedy = (
                "Per MITRE CPSA Equation 10.1, encryption keys inside `(enc ...)` must have sort `skey` "
                "or `akey`, never `mesg`."
            )
        else:
            remedy = (
                "We must ensure every received term can be destructured using keys already in scope "
                "or declared in `(inputs ...)` without overlapping `(uniq-orig ...)` / `(uniq-gen ...)`."
            )
        backtrack_notes.append(
            f"Wait—let me check pre-flight role executability (`{stage5.get('validator_binary', 'cpsa4roletran')}`): "
            f"a naive formulation would trigger `{diag}`. {remedy}"
        )
    for att in stage6.get("repair_attempts", []):
        diag = _clean_compiler_diagnostic(
            att.get("parsed_diagnostic") or att.get("raw_stderr"),
            fallback="solver rejection",
        )
        backtrack_notes.append(
            f"Hold on—when `cpsa4` evaluates the search space, we must avoid `{diag}` "
            f"by aligning sort declarations and origination assumptions across roles and skeletons."
        )

    for role in roles:
        r_name = role.get("role_name", "role")
        uo = [_format_sexpr(x) for x in role.get("unique_originating", [])]
        ug = [_format_sexpr(x) for x in role.get("unique_generated", [])]
        no = [_format_sexpr(x) for x in role.get("non_originating", [])]
        ins = [_format_sexpr(x) for x in role.get("inputs", [])]
        outs = [_format_sexpr(x) for x in role.get("outputs", [])]
        inv_parts: List[str] = []
        if uo:
            inv_parts.append(f"`(uniq-orig {' '.join(uo)})` for freshly originated nonces/identifiers")
        if ug:
            inv_parts.append(f"`(uniq-gen {' '.join(ug)})` for fresh DH exponents of sort `rndx`")
        if no:
            inv_parts.append(f"`(non-orig {' '.join(no)})` for uncompromised long-term keys")
        if ins:
            inv_parts.append(f"`(inputs {' '.join(ins)})` (excluding any `uniq-orig`/`uniq-gen` terms per cpsa4roletran rules)")
        if outs:
            inv_parts.append(f"`(outputs {' '.join(outs)})`")
        if inv_parts:
            backtrack_notes.append(f"For role `{r_name}`, we enforce: " + ", ".join(inv_parts) + ".")

    if algebra == "diffie-hellman":
        backtrack_notes.append(
            "Wait—let me verify CPSA's Diffie-Hellman exponent discipline: any exponent chosen freshly by a role "
            "and sent first in `(exp (gen) x)` must have sort `rndx` and `(uniq-gen x)`, whereas the peer role "
            "receiving that public share must declare its corresponding exponent variable with sort `expt` "
            "(since CPSA requires `expt` variables to be received first and `rndx` variables to be sent first)."
        )
    else:
        backtrack_notes.append(
            "Wait—let me verify MITRE CPSA Equation 10.1 and `cpsa4roletran` invariants: no variable of sort `mesg` "
            "is used as an encryption key in `(enc ...)`, and every role's `(inputs ...)` contains its trace channels "
            "and initial keys without overlapping `(uniq-orig ...)`."
        )
    step4 = " ".join(backtrack_notes)

    # Step 5: Preskeletons
    skel_notes: List[str] = []
    for idx, skel in enumerate(skeletons):
        s_desc = skel.get("description") or skel.get("comment") or f"Preskeleton {idx + 1}"
        strands_str = ", ".join(f"`(defstrandmax {s.get('role_name')})`" for s in skel.get("strands", []))
        listeners = [_format_sexpr(l) for l in skel.get("listeners", [])]
        non_orig = [_format_sexpr(n) for n in skel.get("non_originating", [])]
        non_orig_clause = f" and `(non-orig {' '.join(non_orig)})`" if non_orig else ""
        if listeners:
            skel_notes.append(
                f"Skeleton {idx + 1} ({s_desc}): instantiates {strands_str} with `(deflistener {' '.join(listeners)})`"
                f"{non_orig_clause} to test whether the penetrator can learn the secret."
            )
        else:
            skel_notes.append(
                f"Skeleton {idx + 1} ({s_desc}): pure participant POV instantiating {strands_str} with NO `deflistener`"
                f"{non_orig_clause} so `cpsa4` can realize multi-strand authenticated shapes."
            )
    step5 = " ".join(skel_notes) if skel_notes else "We construct participant POV and secrecy preskeletons."

    full_monologue = "\n\n".join(p.strip() for p in (step1, step2, step3, step4, step5) if p.strip())

    return SynthesizedReasoningSteps(
        step1_protocol_and_algebra=step1,
        step2_principals_and_variables=step2,
        step3_message_flow_and_terms=step3,
        step4_compiler_backtracking_and_invariants=step4,
        step5_preskeleton_verdicts_and_goals=step5,
        full_thinking_monologue=full_monologue,
    )
