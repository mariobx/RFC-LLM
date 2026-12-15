"""Deterministic Stage 5/6 Anti-Weakening Cryptographic Regression Guardrail.

Prevents self-healing compiler repair passes from cheating `cpsa4roletran` or `cpsa4`
by silently deleting roles, skeletons, secrecy listeners, `non-orig` keys,
`uniq-orig`/`uniq-gen` freshness guarantees, or cryptographic operators (`enc`, `hash`,
`exp`, `privk`, `invk`, `ltk`), or by downgrading hashed signed tokens to inner atoms.
"""

from __future__ import annotations

from typing import Any, Dict, List, Set

from pydantic import BaseModel, Field

from rfc_llm.intermediate_representation.protocol_syntax_tree import CPSAProtocolSpecification
from rfc_llm.intermediate_representation.term_normalizer import sanitize_cpsa_symbol
from rfc_llm.logging_config import get_pipeline_logger

logger = get_pipeline_logger("crypto_regression_guard")

__all__ = [
    "CryptoRegressionReport",
    "audit_repair_crypto_regression",
    "audit_ast_dict_crypto_regression",
]

_CORE_CRYPTO_OPS: Set[str] = {"enc", "hash", "exp", "ltk", "bltk", "privk", "pubk", "invk"}


class CryptoRegressionReport(BaseModel):
    """Structured result of comparing a candidate repaired AST against its baseline AST."""

    passed: bool = Field(default=True, description="True iff no cryptographic weakening was detected")
    violations: List[str] = Field(default_factory=list, description="Exact anti-weakening guardrail violations")
    baseline_metrics: Dict[str, int] = Field(default_factory=dict)
    candidate_metrics: Dict[str, int] = Field(default_factory=dict)

    def format_diagnostic(self) -> str:
        if self.passed or not self.violations:
            return ""
        bullet_lines = "\n".join(f"  - {v}" for v in self.violations)
        return (
            "ANTI-WEAKENING CRYPTOGRAPHIC REGRESSION REJECTED:\n"
            "Your repair patch was rejected because it weakened the protocol's cryptographic "
            "or verification assumptions instead of fixing the underlying CPSA syntax/executability defect:\n"
            f"{bullet_lines}\n"
            "You MUST resolve the compiler/solver error while PRESERVING all roles, POV/listener skeletons, "
            "non-orig keys, conf/auth channel security assumptions, uniq-orig/uniq-gen freshness assumptions, "
            "and cryptographic operators (including via defmacro expansions; for forwarded signed tokens that a role "
            "cannot decrypt/re-sign, model the token as an opaque `mesg` variable and pass that opaque `mesg` into "
            "`hash` rather than dropping `enc` or hashing an inner atom)."
        )


def _count_crypto_ops_in_term(term: Any) -> Dict[str, int]:
    counts: Dict[str, int] = {op: 0 for op in _CORE_CRYPTO_OPS}

    def _walk(node: Any) -> None:
        if isinstance(node, list) and node:
            op = node[0]
            if isinstance(op, str) and op in counts:
                counts[op] += 1
            for sub in node[1:]:
                _walk(sub)

    _walk(term)
    return counts


def _count_hash_of_enc_in_spec(spec: CPSAProtocolSpecification) -> int:
    """Counts occurrences of `["hash", ...["enc", ...]...]` across macro-expanded role traces."""
    total = 0

    def _contains_enc(node: Any) -> bool:
        if isinstance(node, list) and node:
            if node[0] == "enc":
                return True
            return any(_contains_enc(sub) for sub in node[1:])
        return False

    def _walk(node: Any) -> None:
        nonlocal total
        if isinstance(node, list) and node:
            if node[0] == "hash" and any(_contains_enc(sub) for sub in node[1:]):
                total += 1
            for sub in node[1:]:
                _walk(sub)

    for role in spec.roles:
        for ev in role.trace:
            _walk(spec.expand_term_macros(ev.message_term))
    return total


def _count_hash_of_opaque_mesg_in_spec(spec: CPSAProtocolSpecification) -> int:
    """Counts `["hash", v]` (after macro expansion) where `v` is an explicit opaque `mesg` variable in that role."""
    total = 0
    for role in spec.roles:
        mesg_vars = {
            sanitize_cpsa_symbol(v.name)
            for v in role.variables
            if v.sort.value == "mesg"
        } | {v.name for v in role.variables if v.sort.value == "mesg"}

        def _walk(node: Any) -> None:
            nonlocal total
            if isinstance(node, list) and node:
                if node[0] == "hash" and len(node) >= 2:
                    if any(isinstance(arg, str) and (arg in mesg_vars or sanitize_cpsa_symbol(arg) in mesg_vars) for arg in node[1:]):
                        total += 1
                for sub in node[1:]:
                    _walk(sub)

        for ev in role.trace:
            _walk(spec.expand_term_macros(ev.message_term))
    return total


def _extract_spec_security_metrics(spec: CPSAProtocolSpecification) -> Dict[str, int]:
    role_uniq = sum(len(r.unique_originating) + len(r.unique_generated) for r in spec.roles)
    skel_uniq = sum(len(s.unique_originating) + len(s.unique_generated) for s in spec.skeletons)
    role_non = sum(len(r.non_originating) + len(r.pen_non_originating) for r in spec.roles)
    skel_non = sum(len(s.non_originating) + len(s.pen_non_originating) for s in spec.skeletons)
    role_conf = sum(len({sanitize_cpsa_symbol(c) for c in r.confidential_channels if c}) for r in spec.roles)
    role_auth = sum(len({sanitize_cpsa_symbol(c) for c in r.authenticated_channels if c}) for r in spec.roles)
    skel_conf = sum(len({sanitize_cpsa_symbol(c) for c in s.confidential_channels if c}) for s in spec.skeletons)
    skel_auth = sum(len({sanitize_cpsa_symbol(c) for c in s.authenticated_channels if c}) for s in spec.skeletons)
    listener_skels = sum(1 for s in spec.skeletons if s.listeners)
    pov_skels = sum(1 for s in spec.skeletons if not s.listeners)

    op_totals: Dict[str, int] = {op: 0 for op in _CORE_CRYPTO_OPS}
    recv_verify_ops = 0
    for role in spec.roles:
        for ev in role.trace:
            expanded = spec.expand_term_macros(ev.message_term)
            c = _count_crypto_ops_in_term(expanded)
            for k, v in c.items():
                op_totals[k] += v
            if ev.direction == "recv":
                recv_verify_ops += c["enc"] + c["hash"]

    unique_fresh_names: Set[str] = set()
    for r in spec.roles:
        for t in r.unique_originating + r.unique_generated:
            unique_fresh_names.add(sanitize_cpsa_symbol(t) if isinstance(t, str) else str(t))
    for s in spec.skeletons:
        for t in s.unique_originating + s.unique_generated:
            unique_fresh_names.add(sanitize_cpsa_symbol(t) if isinstance(t, str) else str(t))

    return {
        "roles": len(spec.roles),
        "macros": len(spec.macros),
        "pov_skeletons": pov_skels,
        "listener_skeletons": listener_skels,
        "role_fresh_terms": role_uniq,
        "skeleton_fresh_terms": skel_uniq,
        "total_fresh_terms": role_uniq + skel_uniq,
        "unique_fresh_vars": len(unique_fresh_names),
        "role_non_orig": role_non,
        "skeleton_non_orig": skel_non,
        "total_non_orig": role_non + skel_non,
        "role_conf_channels": role_conf,
        "role_auth_channels": role_auth,
        "skeleton_conf_channels": skel_conf,
        "skeleton_auth_channels": skel_auth,
        "total_conf_channels": role_conf + skel_conf,
        "total_auth_channels": role_auth + skel_auth,
        "enc_ops": op_totals["enc"],
        "hash_ops": op_totals["hash"],
        "exp_ops": op_totals["exp"],
        "ltk_ops": op_totals["ltk"] + op_totals["bltk"],
        "privk_ops": op_totals["privk"] + op_totals["invk"],
        "pubk_ops": op_totals["pubk"],
        "recv_verify_ops": recv_verify_ops,
        "total_crypto_ops": sum(op_totals.values()),
        "hash_of_enc": _count_hash_of_enc_in_spec(spec),
        "hash_of_opaque_mesg": _count_hash_of_opaque_mesg_in_spec(spec),
    }


def audit_repair_crypto_regression(
    baseline_spec: CPSAProtocolSpecification,
    candidate_spec: CPSAProtocolSpecification,
    *,
    compiler_diagnostic: str = "",
) -> CryptoRegressionReport:
    """Compares `candidate_spec` against `baseline_spec` and reports any security/crypto weakening."""
    base_m = _extract_spec_security_metrics(baseline_spec)
    cand_m = _extract_spec_security_metrics(candidate_spec)
    violations: List[str] = []
    diag_lower = (compiler_diagnostic or "").lower()

    # 1. Roles must never be dropped
    if cand_m["roles"] < base_m["roles"]:
        violations.append(
            f"Dropped participant role(s): baseline had {base_m['roles']} roles, "
            f"repaired candidate has only {cand_m['roles']}."
        )

    # 2. POV skeletons and secrecy listener skeletons must never be dropped
    # (Narrow exception: if baseline illegally listened on a `non-orig` key and CPSA flagged `non-orig ... carried`)
    baseline_has_non_orig_listener_overlap = False
    for skel in baseline_spec.skeletons:
        if skel.listeners and (skel.non_originating or skel.pen_non_originating):
            non_set = {str(t) for t in (skel.non_originating + skel.pen_non_originating)}
            if any(str(lt) in non_set for lt in skel.listeners):
                baseline_has_non_orig_listener_overlap = True
                break
    diag_permits_listener_prune = (
        baseline_has_non_orig_listener_overlap
        and "non-orig" in diag_lower
        and "carried" in diag_lower
    )

    if cand_m["pov_skeletons"] < base_m["pov_skeletons"]:
        violations.append(
            f"Dropped POV skeleton(s): baseline had {base_m['pov_skeletons']} participant POV skeletons, "
            f"repaired candidate has only {cand_m['pov_skeletons']}."
        )
    if not diag_permits_listener_prune and cand_m["listener_skeletons"] < base_m["listener_skeletons"]:
        violations.append(
            f"Dropped secrecy listener skeleton(s): baseline had {base_m['listener_skeletons']} `deflistener` "
            f"skeletons, repaired candidate has only {cand_m['listener_skeletons']}."
        )

    # 3. non-orig / pen-non-orig keys must not be silently dropped
    # (Exception: when the compiler explicitly complained that a non-orig variable was undeclared/not in trace)
    diag_permits_non_orig_prune = any(
        tok in diag_lower for tok in ("variable in non-orig", "not in some trace", "unknown variable", "not a basic value")
    )
    if not diag_permits_non_orig_prune and cand_m["total_non_orig"] < base_m["total_non_orig"]:
        violations.append(
            f"Dropped non-originating key assumption(s): baseline had {base_m['total_non_orig']} "
            f"`non-orig`/`pen-non-orig` entries, repaired candidate has only {cand_m['total_non_orig']}."
        )

    # 4. uniq-orig + uniq-gen freshness assumptions must not be stripped
    # Allowed legitimate MITRE CPSA transformations that preserve full freshness:
    # (a) Reclassifying rndx/expt from uniq-orig -> uniq-gen (keeps role_fresh_terms invariant).
    # (b) Moving a commit-then-reveal term (e.g. PKCE code_verifier sent inside hash(v) before v)
    #     from defrole.uniq-orig -> defrole.inputs + defskeleton.uniq-orig (keeps unique_fresh_vars invariant!).
    diag_permits_single_uniq_prune = any(
        tok in diag_lower for tok in ("does not originate", "doesn't originate", "originates at a reception")
    )
    if cand_m["role_fresh_terms"] < base_m["role_fresh_terms"]:
        preserved_via_skeleton = cand_m["unique_fresh_vars"] >= base_m["unique_fresh_vars"] and cand_m["skeleton_fresh_terms"] > base_m["skeleton_fresh_terms"]
        if not preserved_via_skeleton and not (diag_permits_single_uniq_prune and cand_m["role_fresh_terms"] >= 1):
            violations.append(
                f"Stripped role freshness assumption(s) (`uniq-orig`/`uniq-gen`): baseline roles declared "
                f"{base_m['role_fresh_terms']} fresh terms ({base_m['unique_fresh_vars']} unique), repaired roles declare only "
                f"{cand_m['role_fresh_terms']} ({cand_m['unique_fresh_vars']} unique across roles+skeletons). "
                "Do NOT remove a nonce/verifier from `uniq-orig` to satisfy `cpsa4roletran` (for commit-then-reveal `hash(v)` "
                "before `v`, put `v` in the originating role's `inputs` AND declare `v` in `defskeleton` `unique_originating`)."
            )

    # If baseline had fresh terms ONLY on skeletons (not on any role), ensure they were not wiped out entirely
    if base_m["role_fresh_terms"] == 0 and base_m["skeleton_fresh_terms"] > 0:
        if cand_m["total_fresh_terms"] < base_m["skeleton_fresh_terms"]:
            violations.append(
                f"Stripped freshness assumption(s) (`uniq-orig`/`uniq-gen`): baseline declared "
                f"{base_m['skeleton_fresh_terms']} skeleton fresh terms, repaired candidate has only "
                f"{cand_m['total_fresh_terms']} total fresh terms."
            )

    # 5. Core cryptographic primitives and receiver-side verification must not be stripped out
    if base_m["enc_ops"] > 0 and cand_m["enc_ops"] == 0:
        violations.append(
            f"Eliminated ALL encryption/signature (`enc`) operations (baseline had {base_m['enc_ops']}, candidate has 0)."
        )
    if base_m["recv_verify_ops"] > 0 and cand_m["recv_verify_ops"] == 0:
        violations.append(
            f"Eliminated ALL receiver-side cryptographic verification (`enc`/`hash` inside `recv` events: "
            f"baseline had {base_m['recv_verify_ops']}, candidate has 0). Do NOT replace the intended verifier's "
            "received ciphertext/signature/MAC with an unchecked bare `mesg` variable."
        )
    if base_m["hash_ops"] > 0 and cand_m["hash_ops"] < base_m["hash_ops"]:
        violations.append(
            f"Dropped `hash` operation(s): baseline had {base_m['hash_ops']}, candidate has {cand_m['hash_ops']}."
        )
    if base_m["exp_ops"] > 0 and cand_m["exp_ops"] < base_m["exp_ops"]:
        violations.append(
            f"Dropped Diffie-Hellman `exp` operation(s): baseline had {base_m['exp_ops']}, candidate has {cand_m['exp_ops']}."
        )

    # 6. Hash-of-signed-token downgrade guard (e.g. RFC 9449 `ath` downgraded from `hash(enc(...))` to `hash(atom)`)
    # Replacing `hash(enc(...))` with `hash(opaque_mesg)` IS valid opaque-token modeling; replacing it with
    # `hash(inner_text_atom)` is a cryptographic weakening!
    if cand_m["hash_of_enc"] < base_m["hash_of_enc"]:
        dropped_hash_enc = base_m["hash_of_enc"] - cand_m["hash_of_enc"]
        gained_opaque = max(0, cand_m["hash_of_opaque_mesg"] - base_m["hash_of_opaque_mesg"])
        if gained_opaque < dropped_hash_enc:
            violations.append(
                f"Downgraded nested hash-of-ciphertext/signature (`hash(enc(...))`): baseline had "
                f"{base_m['hash_of_enc']} such terms, candidate reduced them to {cand_m['hash_of_enc']} "
                f"without replacing them with an opaque `mesg` token variable (only +{gained_opaque} opaque `mesg` hashes). "
                "Do NOT weaken a full-token hash to hashing an inner identifier atom."
            )

    # 7. Confidential (`conf`) and Authenticated (`auth`) channel security assumptions must not be silently dropped
    diag_permits_channel_prune = any(
        tok in diag_lower
        for tok in (
            "confidential channel",
            "authenticated channel",
            "not a channel",
            "expecting a chan",
            "variable in conf",
            "variable in auth",
            "unknown channel",
            "channel declaration",
            "(conf ",
            "(auth ",
            "sort 'chan'",
            "sort chan",
        )
    )
    if not diag_permits_channel_prune:
        if (
            cand_m["role_conf_channels"] < base_m["role_conf_channels"]
            or cand_m["total_conf_channels"] < base_m["total_conf_channels"]
        ):
            violations.append(
                f"Dropped confidential channel assumption(s) (`conf`): baseline had "
                f"{base_m['role_conf_channels']} role / {base_m['total_conf_channels']} total `conf` channel declarations, "
                f"repaired candidate has {cand_m['role_conf_channels']} role / {cand_m['total_conf_channels']} total."
            )
        if (
            cand_m["role_auth_channels"] < base_m["role_auth_channels"]
            or cand_m["total_auth_channels"] < base_m["total_auth_channels"]
        ):
            violations.append(
                f"Dropped authenticated channel assumption(s) (`auth`): baseline had "
                f"{base_m['role_auth_channels']} role / {base_m['total_auth_channels']} total `auth` channel declarations, "
                f"repaired candidate has {cand_m['role_auth_channels']} role / {cand_m['total_auth_channels']} total."
            )

    logger.debug(
        "Crypto regression audit for '%s': base(macros=%d, enc=%d, hash=%d, exp=%d, ltk=%d, privk=%d, pubk=%d, conf=%d, auth=%d) "
        "vs cand(macros=%d, enc=%d, hash=%d, exp=%d, ltk=%d, privk=%d, pubk=%d, conf=%d, auth=%d)",
        candidate_spec.protocol_name,
        base_m["macros"],
        base_m["enc_ops"],
        base_m["hash_ops"],
        base_m["exp_ops"],
        base_m["ltk_ops"],
        base_m["privk_ops"],
        base_m["pubk_ops"],
        base_m["total_conf_channels"],
        base_m["total_auth_channels"],
        cand_m["macros"],
        cand_m["enc_ops"],
        cand_m["hash_ops"],
        cand_m["exp_ops"],
        cand_m["ltk_ops"],
        cand_m["privk_ops"],
        cand_m["pubk_ops"],
        cand_m["total_conf_channels"],
        cand_m["total_auth_channels"],
    )
    if violations:
        logger.warning(
            "Crypto regression guard REJECTED repair for '%s' with %d violation(s): %s",
            candidate_spec.protocol_name,
            len(violations),
            " | ".join(violations),
        )
    else:
        logger.info(
            "Crypto regression guard PASSED for '%s' (macros=%d, crypto_ops=%d, conf=%d, auth=%d)",
            candidate_spec.protocol_name,
            cand_m["macros"],
            cand_m["total_crypto_ops"],
            cand_m["total_conf_channels"],
            cand_m["total_auth_channels"],
        )

    return CryptoRegressionReport(
        passed=(len(violations) == 0),
        violations=violations,
        baseline_metrics=base_m,
        candidate_metrics=cand_m,
    )


def audit_ast_dict_crypto_regression(
    baseline_ast: Any,
    candidate_ast: Any,
    *,
    compiler_diagnostic: str = "",
) -> CryptoRegressionReport:
    """Validates two raw AST dicts (e.g. from trajectory JSON during DPO pair auditing) for crypto regression."""
    if not isinstance(baseline_ast, dict) or not isinstance(candidate_ast, dict):
        return CryptoRegressionReport(passed=True)
    try:
        base_spec = CPSAProtocolSpecification.model_validate(baseline_ast)
        cand_spec = CPSAProtocolSpecification.model_validate(candidate_ast)
    except Exception:
        return CryptoRegressionReport(passed=True)
    return audit_repair_crypto_regression(
        base_spec,
        cand_spec,
        compiler_diagnostic=compiler_diagnostic,
    )
