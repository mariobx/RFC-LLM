"""Strongly-Typed Intermediate Representation (AST) for MITRE CPSA 4.4.9 Protocols.

Holds the top-level `CPSAProtocolSpecification` model and re-exports all IR models
and term normalization helpers from `term_normalizer`, `role_models`, and
`skeleton_models` to preserve a clean, backwards-compatible public interface.
"""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, model_validator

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
            "Optional CPSA 4.4.9 search-order herald flags persisted when non-default search order "
            "resolves state-space snowballing (allowed: 'try-old-strands', 'check-nonces', 'reverse-nodes')."
        ),
    )

    def has_cryptographic_primitives(self) -> bool:
        """Returns True if the specification uses at least one CPSA cryptographic operator, key sort, or secure channel."""
        crypto_ops = {"enc", "hash", "ltk", "pubk", "privk", "invk", "bltk", "exp", "gen", "mul", "rec"}
        crypto_sorts = {"skey", "akey", "rndx", "expt", "base"}

        def _term_has_crypto(term: Any) -> bool:
            if isinstance(term, list) and term:
                if isinstance(term[0], str) and term[0] in crypto_ops:
                    return True
                return any(_term_has_crypto(sub) for sub in term[1:])
            return False

        for role in self.roles:
            if role.confidential_channels or role.authenticated_channels:
                return True
            if role.non_originating or role.pen_non_originating or role.unique_generated:
                return True
            for v in role.variables:
                if v.sort.value in crypto_sorts:
                    return True
            for ev in role.trace:
                if _term_has_crypto(ev.message_term):
                    return True
            for t in role.inputs + role.outputs + role.unique_originating:
                if _term_has_crypto(t):
                    return True
        for skel in self.skeletons:
            if skel.non_originating or skel.pen_non_originating or skel.unique_generated:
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

    def to_cpsa_json_payload(self) -> List[List[Any]]:
        """Converts the specification into a sequence of top-level CPSA JSON forms."""
        payload: List[List[Any]] = []

        # Every SCM file MUST have a herald declaration as the first form per MITRE CPSA Table 10.1
        herald_text = self.herald_comment or f"{self.protocol_name} Protocol Verification Suite"
        herald_form: List[Any] = ["herald", f'"{herald_text}"']
        if self.message_algebra == "diffie-hellman":
            herald_form.append(["algebra", "diffie-hellman"])
        for opt in self.herald_options:
            if opt in {"try-old-strands", "check-nonces", "reverse-nodes"}:
                herald_form.append([opt])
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
