"""Strongly-Typed Intermediate Representation (AST) for MITRE CPSA 4.4.9 Protocols.

Holds the top-level `CPSAProtocolSpecification` model and re-exports all IR models
and term normalization helpers from `term_normalizer`, `role_models`, and
`skeleton_models` to preserve a clean, backwards-compatible public interface.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field, field_validator, model_validator

from rfc_llm.intermediate_representation.algebraic_sorts import (
    CPSA_DH_ONLY_VARIABLE_SORTS,
    CPSASortEnum,
)
from rfc_llm.intermediate_representation.cpsa_grammar import (
    CPSAMessageAlgebra,
    validate_cpsa_term_syntax,
)
from rfc_llm.intermediate_representation.role_models import (
    CPSAProtocolRole,
    CPSATraceEvent,
    CPSAVariableDeclaration,
)
from rfc_llm.intermediate_representation.skeleton_models import (
    CPSAPreskeleton,
    CPSAStrandInstance,
)
from rfc_llm.intermediate_representation.term_normalizer import (
    CPSATerm,
    _FORBIDDEN_AT_TOP_LEVEL,
    extract_term_tokens,
    normalize_cpsa_term,
    sanitize_cpsa_comment_string,
    sanitize_cpsa_symbol,
)

__all__ = [
    "CPSASortEnum",
    "CPSATerm",
    "CPSAVariableDeclaration",
    "CPSATraceEvent",
    "CPSAProtocolRole",
    "CPSAStrandInstance",
    "CPSAPreskeleton",
    "CPSAProtocolSpecification",
    "sanitize_cpsa_symbol",
    "sanitize_cpsa_comment_string",
    "extract_term_tokens",
    "normalize_cpsa_term",
]


class CPSAProtocolSpecification(BaseModel):
    """Complete protocol specification and verification suite (defprotocol + defskeletons, Table 10.1)."""

    protocol_name: str = Field(..., description="Unique protocol identifier")
    is_verifiable_protocol: bool = Field(
        default=True,
        description=(
            "True if the provided RFC excerpt specifies an interactive multi-message cryptographic or "
            "authenticated exchange that can be modeled in CPSA; False if this RFC is a false positive "
            "(e.g., no message flights, delegates key exchange to an external RFC, only defines packet/frame "
            "formats or local flags, or is a plaintext application protocol)."
        ),
    )
    ineligibility_reason: Optional[str] = Field(
        default=None,
        description="If is_verifiable_protocol is False, concise explanation of why the RFC excerpt cannot be modeled as an interactive cryptographic protocol.",
    )
    message_algebra: CPSAMessageAlgebra = Field(
        default="basic",
        description="CPSA message algebra selection: basic or diffie-hellman",
    )
    roles: List[CPSAProtocolRole] = Field(
        default_factory=list,
        description="Protocol participant role specifications (empty ONLY when is_verifiable_protocol is False)",
    )
    primary_secrecy_goals: List[CPSATerm] = Field(
        default_factory=list,
        description=(
            "Primary confidential terms (e.g. established session keys, premaster secrets, shared tokens) "
            "semantically identified by the LLM from the RFC whose confidentiality must be verified via listener strands."
        ),
    )
    auth_only_rationale: Optional[str] = Field(
        default=None,
        description=(
            "Concise explanation required when is_verifiable_protocol is True and primary_secrecy_goals is empty "
            "(strictly authentication-only protocol with no confidential secret or session key)."
        ),
    )
    skeletons: List[CPSAPreskeleton] = Field(
        default_factory=list,
        description="Analysis preskeletons / points of view",
    )
    herald_comment: Optional[str] = None
    herald_options: List[str] = Field(
        default_factory=list,
        description=(
            "First-class MITRE CPSA 4.4.9 herald alist directives preserved across .scm, JSON IR, SFT, and DPO "
            "(flags: 'try-old-strands', 'check-nonces', 'reverse-nodes', 'goals-sat', 'noisochk'; "
            "integer directives: 'bound <N>', 'limit <N>', 'depth <N>', 'margin <N>')."
        ),
    )

    @field_validator("herald_options", mode="before")
    @classmethod
    def normalize_herald_options(cls, value: Any) -> List[str]:
        """Normalizes and validates MITRE CPSA 4.4.9 herald directives."""
        if not value:
            return []
        flag_opts = {"try-old-strands", "check-nonces", "reverse-nodes", "goals-sat", "noisochk"}
        int_opts = {"bound", "limit", "depth", "margin"}
        normalized: List[str] = []
        raw_items = value if isinstance(value, (list, tuple)) else [value]
        for item in raw_items:
            if isinstance(item, (list, tuple)) and item:
                head = str(item[0]).strip().lower()
                if head in flag_opts and len(item) == 1:
                    if head not in normalized:
                        normalized.append(head)
                elif head in int_opts and len(item) == 2:
                    try:
                        n_val = int(item[1])
                        if n_val > 0:
                            entry = f"{head} {n_val}"
                            if entry not in normalized:
                                normalized.append(entry)
                    except (TypeError, ValueError):
                        continue
                continue
            text = str(item).strip().strip("()").strip()
            if not text:
                continue
            low = text.lower()
            if low in flag_opts:
                if low not in normalized:
                    normalized.append(low)
                continue
            m = re.match(r"^(bound|limit|depth|margin)\s*[=\s]\s*(\d+)$", low)
            if m:
                n_val = int(m.group(2))
                if n_val > 0:
                    entry = f"{m.group(1)} {n_val}"
                    if entry not in normalized:
                        normalized.append(entry)
        return normalized

    def has_cryptographic_primitives(self) -> bool:
        """Returns True iff at least one role trace actually uses a CPSA cryptographic operator or secure channel."""
        crypto_ops = {"enc", "hash", "ltk", "pubk", "privk", "invk", "bltk", "exp", "gen", "mul", "rec"}

        def _term_has_crypto(term: Any) -> bool:
            if isinstance(term, list) and term:
                if isinstance(term[0], str) and term[0] in crypto_ops:
                    return True
                return any(_term_has_crypto(sub) for sub in term[1:])
            return False

        for role in self.roles:
            secure_channels = {
                sanitize_cpsa_symbol(ch)
                for ch in (role.confidential_channels + role.authenticated_channels)
                if ch
            }
            for ev in role.trace:
                if _term_has_crypto(ev.message_term):
                    return True
                if (
                    secure_channels
                    and ev.direction in ("send", "recv")
                    and ev.channel
                    and sanitize_cpsa_symbol(ev.channel) in secure_channels
                ):
                    return True
        return False

    @model_validator(mode="before")
    @classmethod
    def forbid_scoped_keywords_at_top_level(cls, data: Any) -> Any:
        if isinstance(data, dict):
            misplaced = set(data.keys()) & _FORBIDDEN_AT_TOP_LEVEL
            if misplaced:
                bad_key = sorted(list(misplaced))[0]
                raise ValueError(
                    f"Keyword '{bad_key}' is scoped to defrole or defskeleton (MITRE CPSA 4.4.9 Table 10.1) "
                    "and is forbidden directly on the top-level CPSAProtocolSpecification."
                )
        return data

    @model_validator(mode="after")
    def validate_algebra_consistency(self) -> "CPSAProtocolSpecification":
        """Ensures role traces are non-empty and Diffie-Hellman sorts/operators are forbidden under 'basic' algebra."""
        if not self.roles:
            self.is_verifiable_protocol = False
            if not self.ineligibility_reason:
                self.ineligibility_reason = (
                    self.herald_comment
                    or "No interactive cryptographic protocol roles could be extracted from the provided RFC slice."
                )
        else:
            for role in self.roles:
                if not role.trace:
                    raise ValueError(
                        f"Role '{role.role_name}' has an empty trace: []. Every CPSA defrole must contain at least "
                        "one send/recv trace event (or if this RFC does not specify a message exchange, set "
                        "is_verifiable_protocol=False and roles=[])."
                    )
        if self.message_algebra == "basic":
            for term in self.primary_secrecy_goals:
                validate_cpsa_term_syntax(
                    term,
                    algebra="basic",
                    path="primary_secrecy_goals",
                )
            for role in self.roles:
                for var_decl in role.variables:
                    if var_decl.sort.value in CPSA_DH_ONLY_VARIABLE_SORTS:
                        raise ValueError(
                            f"Diffie-Hellman variable sort '{var_decl.sort.value}' on variable '{var_decl.name}' "
                            f"in role '{role.role_name}' is forbidden under 'basic' message algebra (Table 10.2). "
                            "Change protocol message_algebra to 'diffie-hellman' or use a basic algebra sort."
                        )
                for event in role.trace:
                    validate_cpsa_term_syntax(
                        event.message_term,
                        algebra="basic",
                        path=f"role[{role.role_name}].trace",
                    )
                for term in (
                    role.inputs
                    + role.outputs
                    + role.non_originating
                    + role.pen_non_originating
                    + role.unique_originating
                    + role.unique_generated
                ):
                    validate_cpsa_term_syntax(
                        term,
                        algebra="basic",
                        path=f"role[{role.role_name}].declarations",
                    )
                if role.unique_generated:
                    raise ValueError(
                        f"Role '{role.role_name}' declared `unique_generated` ({role.unique_generated}) under 'basic' algebra. "
                        "`uniq-gen` is strictly for Diffie-Hellman exponents (`rndx`/`expt`) under 'diffie-hellman' algebra; "
                        "under 'basic' algebra move fresh terms to `unique_originating` (or for commit-then-reveal `hash(v)` "
                        "before revealing `v`, place `v` in the originating role's `inputs` and declare `v` in skeleton `unique_originating`)."
                    )
            for skel in self.skeletons:
                for var_decl in skel.variables:
                    if var_decl.sort.value in CPSA_DH_ONLY_VARIABLE_SORTS:
                        raise ValueError(
                            f"Diffie-Hellman variable sort '{var_decl.sort.value}' on variable '{var_decl.name}' "
                            f"in skeleton '{skel.protocol_name}' is forbidden under 'basic' message algebra (Table 10.2)."
                        )
                for strand in skel.strands:
                    for bound_var, bound_term in strand.variable_bindings.items():
                        validate_cpsa_term_syntax(
                            bound_term,
                            algebra="basic",
                            path=f"skeleton[{skel.protocol_name}].strand[{strand.role_name}].{bound_var}",
                        )
                for term in (
                    skel.listeners
                    + skel.non_originating
                    + skel.pen_non_originating
                    + skel.unique_originating
                    + skel.unique_generated
                ):
                    validate_cpsa_term_syntax(
                        term,
                        algebra="basic",
                        path=f"skeleton[{skel.protocol_name}].declarations",
                    )
        return self

    @model_validator(mode="after")
    def validate_cross_role_secret_isolation(self) -> "CPSAProtocolSpecification":
        """Enforces honest principal isolation across distinct roles:
        1. Two distinct roles must NEVER share the same asymmetric private key (`privk`/`invk`) in `inputs`.
        2. A fresh `uniq-orig`/`uniq-gen` term originated by Role A must NEVER appear in Role B's `inputs`.
        Checked both directly by role variable identity and through skeleton strand variable bindings.
        """
        if len(self.roles) < 2:
            return self

        def _canonical_asymmetric_private_key(term: Any, mapping: Optional[Dict[str, str]] = None) -> Optional[Tuple[str, ...]]:
            if not isinstance(term, list) or len(term) < 2:
                return None
            op = term[0]
            if op not in ("privk", "invk"):
                return None
            parts: List[str] = [op]
            for arg in term[1:]:
                if isinstance(arg, str):
                    if arg.startswith('"') and arg.endswith('"'):
                        parts.append(arg)
                    else:
                        clean = sanitize_cpsa_symbol(arg)
                        if mapping is not None:
                            clean = mapping.get(clean, clean)
                        parts.append(clean)
                else:
                    return None
            return tuple(parts)

        role_privk_inputs: Dict[str, Dict[Tuple[str, ...], str]] = {}
        role_fresh_vars: Dict[str, Dict[str, str]] = {}
        role_plain_inputs: Dict[str, Dict[str, str]] = {}
        role_by_clean_name: Dict[str, CPSAProtocolRole] = {}

        for role in self.roles:
            clean_rname = sanitize_cpsa_symbol(role.role_name)
            role_by_clean_name[clean_rname] = role
            var_sorts = role.get_sanitized_var_sorts()
            akey_vars = {k for k, v in var_sorts.items() if v == "akey"} | {
                v.name for v in role.variables if v.sort.value == "akey"
            }
            name_vars = {k for k, v in var_sorts.items() if v == "name"} | {
                v.name for v in role.variables if v.sort.value == "name"
            }
            declared_vars = set(var_sorts.keys()) | {v.name for v in role.variables}

            privk_map: Dict[Tuple[str, ...], str] = {}
            plain_in: Dict[str, str] = {}
            for raw_in in role.inputs:
                norm_in = normalize_cpsa_term(
                    raw_in,
                    akey_vars=akey_vars,
                    name_vars=name_vars,
                    declared_vars=declared_vars,
                    quote_undeclared=True,
                )
                pk = _canonical_asymmetric_private_key(norm_in)
                if pk is not None:
                    privk_map[pk] = f"({' '.join(pk)})"
                elif isinstance(norm_in, str) and not (norm_in.startswith('"') and norm_in.endswith('"')):
                    sort_v = var_sorts.get(norm_in, "")
                    if sort_v not in ("chan", "locn"):
                        plain_in[norm_in] = sort_v

            fresh_map: Dict[str, str] = {}
            for raw_f in role.unique_originating + role.unique_generated:
                norm_f = normalize_cpsa_term(
                    raw_f,
                    akey_vars=akey_vars,
                    name_vars=name_vars,
                    declared_vars=declared_vars,
                    quote_undeclared=True,
                )
                if isinstance(norm_f, str) and not (norm_f.startswith('"') and norm_f.endswith('"')):
                    sort_v = var_sorts.get(norm_f, "")
                    if sort_v not in ("chan", "locn"):
                        fresh_map[norm_f] = sort_v

            role_privk_inputs[role.role_name] = privk_map
            role_plain_inputs[role.role_name] = plain_in
            role_fresh_vars[role.role_name] = fresh_map

        # 1. Direct cross-role asymmetric private key ownership check
        seen_privk_owner: Dict[Tuple[str, ...], str] = {}
        for rname, pk_map in role_privk_inputs.items():
            for pk_tuple, pk_display in pk_map.items():
                prev_owner = seen_privk_owner.get(pk_tuple)
                if prev_owner is not None and prev_owner != rname:
                    raise ValueError(
                        f"Cross-role private key leakage: roles '{prev_owner}' and '{rname}' both declare "
                        f"asymmetric private key {pk_display} in `inputs`. An asymmetric private key belongs "
                        "strictly to one principal role; any other role forwarding a ciphertext or signed token "
                        "must model that undecryptable blob as an opaque `mesg` variable."
                    )
                seen_privk_owner[pk_tuple] = rname

        # 2. Direct cross-role fresh-term leak check (Role A uniq-orig/uniq-gen in Role B inputs)
        for origin_role, f_vars in role_fresh_vars.items():
            for f_var, f_sort in f_vars.items():
                for other_role, in_vars in role_plain_inputs.items():
                    if other_role == origin_role:
                        continue
                    if f_var in in_vars and (not f_sort or not in_vars[f_var] or in_vars[f_var] == f_sort):
                        raise ValueError(
                            f"Cross-role fresh secret leakage: term '{f_var}' is freshly generated "
                            f"(`uniq-orig`/`uniq-gen`) by role '{origin_role}' but also listed in "
                            f"role '{other_role}'.inputs. Role '{other_role}' must obtain '{f_var}' via a "
                            "network `recv` event rather than taking another role's fresh nonce/secret as a pre-known input."
                        )

        # 3. Skeleton-binding-projected cross-role check (catches renamed variables bound to the same skeleton var)
        for skel in self.skeletons:
            skel_privk_owners: Dict[Tuple[str, ...], str] = {}
            skel_fresh_originators: Dict[str, str] = {}
            skel_role_inputs: List[Tuple[str, str]] = []
            for strand in skel.strands:
                clean_rn = sanitize_cpsa_symbol(strand.role_name)
                role_obj = role_by_clean_name.get(clean_rn)
                if role_obj is None:
                    continue
                bindings = {
                    sanitize_cpsa_symbol(k): sanitize_cpsa_symbol(v)
                    for k, v in strand.variable_bindings.items()
                    if isinstance(v, str)
                }
                for pk_tuple in role_privk_inputs.get(role_obj.role_name, {}):
                    mapped = (pk_tuple[0],) + tuple(
                        p if (p.startswith('"') and p.endswith('"')) else bindings.get(p, p)
                        for p in pk_tuple[1:]
                    )
                    prev = skel_privk_owners.get(mapped)
                    if prev is not None and prev != role_obj.role_name:
                        raise ValueError(
                            f"Cross-role private key leakage via skeleton bindings: roles '{prev}' and "
                            f"'{role_obj.role_name}' both claim asymmetric private key ({' '.join(mapped)}) in `inputs`."
                        )
                    skel_privk_owners[mapped] = role_obj.role_name

                for f_var in role_fresh_vars.get(role_obj.role_name, {}):
                    if f_var in bindings:
                        skel_fresh_originators[bindings[f_var]] = role_obj.role_name
                for in_var in role_plain_inputs.get(role_obj.role_name, {}):
                    if in_var in bindings:
                        skel_role_inputs.append((role_obj.role_name, bindings[in_var]))

            for in_role, skel_var in skel_role_inputs:
                orig_role = skel_fresh_originators.get(skel_var)
                if orig_role is not None and orig_role != in_role:
                    raise ValueError(
                        f"Cross-role fresh secret leakage via skeleton bindings: skeleton variable '{skel_var}' "
                        f"is freshly generated by role '{orig_role}' but passed as an `input` to role '{in_role}'."
                    )

        return self

    def to_cpsa_json_payload(self) -> List[List[Any]]:
        """Converts the specification into a sequence of top-level CPSA JSON forms."""
        payload: List[List[Any]] = []

        # Every SCM file MUST have a herald declaration as the first form per MITRE CPSA Table 10.1
        herald_text = (
            sanitize_cpsa_comment_string(self.herald_comment)
            or sanitize_cpsa_comment_string(f"{self.protocol_name} Protocol Verification Suite")
            or "Protocol Verification Suite"
        )
        herald_form: List[Any] = ["herald", f'"{herald_text}"']
        if self.message_algebra == "diffie-hellman":
            herald_form.append(["algebra", "diffie-hellman"])
        flag_opts = {"try-old-strands", "check-nonces", "reverse-nodes", "goals-sat", "noisochk"}
        for opt in self.herald_options:
            if opt in flag_opts:
                herald_form.append([opt])
            else:
                m = re.match(r"^(bound|limit|depth|margin)\s+(\d+)$", opt)
                if m:
                    herald_form.append([m.group(1), int(m.group(2))])
        payload.append(herald_form)

        clean_proto_name = sanitize_cpsa_symbol(self.protocol_name)
        protocol_form: List[Any] = ["defprotocol", clean_proto_name, self.message_algebra]
        role_var_sorts_by_role: Dict[str, Dict[str, str]] = {}
        for role in self.roles:
            clean_role_name = sanitize_cpsa_symbol(role.role_name)
            role_var_sorts_by_role[clean_role_name] = role.get_sanitized_var_sorts()
            protocol_form.append(role.to_cpsa_json())
        payload.append(protocol_form)

        for skel in self.skeletons:
            payload.append(skel.to_cpsa_json(role_var_sorts_by_role=role_var_sorts_by_role))

        return payload
