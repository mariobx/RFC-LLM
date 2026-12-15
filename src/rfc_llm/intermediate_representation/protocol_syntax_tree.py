"""Strongly-Typed Intermediate Representation (AST) for MITRE CPSA 4.4.9 Protocols.

Holds the top-level `CPSAProtocolSpecification` model and re-exports all IR models
and term normalization helpers from `term_normalizer`, `role_models`, and
`skeleton_models` to preserve a clean, backwards-compatible public interface.
"""

import copy
import re
from typing import Any, Dict, List, Literal, Optional, Set, Tuple

from pydantic import BaseModel, Field, ModelWrapValidatorHandler, field_validator, model_validator

from rfc_llm.intermediate_representation.algebraic_sorts import (
    CPSA_DH_ONLY_VARIABLE_SORTS,
    CPSASortEnum,
)
from rfc_llm.intermediate_representation.cpsa_grammar import (
    CPSA_ALL_OPERATORS,
    CPSA_RESERVED_MACRO_NAMES,
    CPSA_STRUCTURAL_NON_TERM_KEYWORDS,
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
    _validate_no_mesg_encryption_key,
    declared_macros_scope,
    extract_term_tokens,
    normalize_cpsa_term,
    sanitize_cpsa_comment_string,
    sanitize_cpsa_symbol,
)
from rfc_llm.logging_config import get_pipeline_logger

logger = get_pipeline_logger("ir_ast")

_VALID_MACRO_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_\-]*$")

__all__ = [
    "CPSASortEnum",
    "CPSATerm",
    "CPSAMacroDefinition",
    "CPSASpecSecurityGoal",
    "CPSAVariableDeclaration",
    "CPSATraceEvent",
    "CPSAProtocolRole",
    "CPSAStrandInstance",
    "CPSAPreskeleton",
    "CPSAProtocolSpecification",
    "declared_macros_scope",
    "sanitize_cpsa_symbol",
    "sanitize_cpsa_comment_string",
    "extract_term_tokens",
    "normalize_cpsa_term",
]


class CPSAMacroDefinition(BaseModel):
    """Top-level `(defmacro (<name> <p1> ...) <body>)` definition."""

    name: str = Field(..., description="Valid CPSA macro name (not a built-in operator/keyword)")
    params: List[str] = Field(default_factory=list, description="Unique formal parameter identifiers")
    body: CPSATerm = Field(..., description="CPSA term body (built-in ops or declared macros)")
    description: str = Field(default="", description="Semantic description of the macro")
    rfc_field: str = Field(default="", description="RFC formula/section reference")

    @field_validator("name")
    @classmethod
    def validate_macro_name(cls, val: str) -> str:
        cleaned = (val or "").strip()
        if not cleaned or not _VALID_MACRO_IDENT_RE.match(cleaned):
            raise ValueError(
                f"Invalid CPSA macro name {val!r}: must start with a letter or underscore and contain only "
                "alphanumeric characters, underscores, or hyphens."
            )
        if cleaned in CPSA_RESERVED_MACRO_NAMES:
            raise ValueError(
                f"Macro name '{cleaned}' collides with a built-in MITRE CPSA 4.4.9 operator or reserved keyword."
            )
        return cleaned

    @field_validator("params")
    @classmethod
    def validate_macro_params(cls, params: List[str]) -> List[str]:
        seen: Set[str] = set()
        forbidden_param_names = CPSA_ALL_OPERATORS | CPSA_STRUCTURAL_NON_TERM_KEYWORDS
        cleaned_params: List[str] = []
        for p in params:
            cp = (p or "").strip()
            if not cp or not _VALID_MACRO_IDENT_RE.match(cp):
                raise ValueError(
                    f"Invalid CPSA macro parameter {p!r}: must start with a letter or underscore and contain only "
                    "alphanumeric characters, underscores, or hyphens."
                )
            if cp in forbidden_param_names:
                raise ValueError(
                    f"Macro parameter '{cp}' collides with a built-in CPSA operator or structural keyword."
                )
            if cp in seen:
                raise ValueError(f"Duplicate parameter '{cp}' in CPSAMacroDefinition.params.")
            seen.add(cp)
            cleaned_params.append(cp)
        return cleaned_params

    def to_cpsa_json(self, declared_macros: Optional[Dict[str, int]] = None) -> List[Any]:
        """Serializes to `['defmacro', [name, *params], body]` for `cpsa4json`."""
        norm_body = normalize_cpsa_term(
            self.body,
            declared_vars=set(self.params),
            quote_undeclared=True,
            declared_macros=declared_macros,
        )
        return ["defmacro", [self.name] + list(self.params), norm_body]


class CPSASpecSecurityGoal(BaseModel):
    """Spec-driven security goal from RFC Security Considerations."""

    goal_name: str = Field(..., description="Short goal identifier")
    goal_kind: Literal[
        "authentication",
        "secrecy",
        "agreement",
        "freshness",
        "replay_resistance",
        "channel_binding",
        "custom",
    ] = Field(default="authentication", description="Security property category")
    pov_role: str = Field(..., description="POV role name")
    peer_role: Optional[str] = Field(default=None, description="Counterparty role name")
    target_terms: List[Any] = Field(default_factory=list, description="Target variables or CPSA terms")
    rfc_section_quote: str = Field(default="", description="Short verbatim RFC quote + section")
    raw_defgoal_sexpr: Optional[str] = Field(default=None, description="Optional explicit MITRE (defgoal ...) formula")

    @field_validator("goal_name")
    @classmethod
    def validate_goal_name(cls, val: str) -> str:
        cleaned = (val or "").strip()
        if not cleaned:
            raise ValueError("CPSASpecSecurityGoal.goal_name must be a non-empty string.")
        return cleaned

    @field_validator("pov_role")
    @classmethod
    def validate_pov_role(cls, val: str) -> str:
        cleaned = (val or "").strip()
        if not cleaned:
            raise ValueError("CPSASpecSecurityGoal.pov_role must be a non-empty role name.")
        return cleaned


def _extract_raw_macro_arities(data: Any) -> Optional[Dict[str, int]]:
    """Pre-extracts `{macro_name: arity}` from raw input dict or spec object before field validation."""
    raw_macros: Any = None
    if isinstance(data, dict):
        raw_macros = data.get("macros")
    elif hasattr(data, "macros"):
        raw_macros = getattr(data, "macros")
    if not isinstance(raw_macros, list) or not raw_macros:
        return None
    arities: Dict[str, int] = {}
    for entry in raw_macros:
        if isinstance(entry, CPSAMacroDefinition):
            if entry.name in arities:
                raise ValueError(f"Duplicate macro definition '{entry.name}' in CPSAProtocolSpecification.macros.")
            arities[entry.name] = len(entry.params)
        elif isinstance(entry, dict) and isinstance(entry.get("name"), str):
            m_name = entry["name"].strip()
            if not m_name:
                continue
            if m_name in arities:
                raise ValueError(f"Duplicate macro definition '{m_name}' in CPSAProtocolSpecification.macros.")
            raw_params = entry.get("params")
            arities[m_name] = len(raw_params) if isinstance(raw_params, list) else 0
    return arities or None


class CPSAProtocolSpecification(BaseModel):
    """Complete protocol specification and verification suite (defprotocol + defskeletons, Table 10.1)."""

    protocol_name: str = Field(..., description="Unique protocol identifier")
    is_verifiable_protocol: bool = Field(
        default=True,
        description="True if the RFC specifies an interactive cryptographic/authenticated exchange; False otherwise.",
    )
    ineligibility_reason: Optional[str] = Field(
        default=None,
        description="Reason why is_verifiable_protocol is False.",
    )
    message_algebra: CPSAMessageAlgebra = Field(
        default="basic",
        description="Message algebra: basic or diffie-hellman",
    )
    macros: List[CPSAMacroDefinition] = Field(
        default_factory=list,
        description="Top-level `(defmacro ...)` definitions for reusable KDF/transcript schedules.",
    )
    roles: List[CPSAProtocolRole] = Field(
        default_factory=list,
        description="Participant role definitions (empty only when is_verifiable_protocol is False)",
    )
    primary_secrecy_goals: List[CPSATerm] = Field(
        default_factory=list,
        description="Confidential terms/keys verified via listener strands.",
    )
    spec_security_goals: List[CPSASpecSecurityGoal] = Field(
        default_factory=list,
        description="Security goals extracted from RFC Security Considerations for `(defgoal ...)` verification.",
    )
    auth_only_rationale: Optional[str] = Field(
        default=None,
        description="Required when is_verifiable_protocol is True and primary_secrecy_goals is empty.",
    )
    skeletons: List[CPSAPreskeleton] = Field(
        default_factory=list,
        description="Analysis preskeletons / points of view",
    )
    herald_comment: Optional[str] = None
    herald_options: List[str] = Field(
        default_factory=list,
        description="Herald directives (try-old-strands, check-nonces, reverse-nodes, goals-sat, noisochk, bound/limit/depth/margin N).",
    )

    @classmethod
    def model_json_schema(cls, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Generates compact JSON Schema without redundant per-property auto-titles."""
        schema = super().model_json_schema(*args, **kwargs)

        def _strip_prop_titles(node: Any) -> None:
            if not isinstance(node, dict):
                return
            props = node.get("properties")
            if isinstance(props, dict):
                for prop_schema in props.values():
                    if isinstance(prop_schema, dict) and prop_schema.get("title") != "CPSATerm":
                        prop_schema.pop("title", None)
                    _strip_prop_titles(prop_schema)
            defs = node.get("$defs")
            if isinstance(defs, dict):
                for def_schema in defs.values():
                    _strip_prop_titles(def_schema)

        _strip_prop_titles(schema)
        return schema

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

    def expand_term_macros(self, term: Any, max_depth: int = 32) -> Any:
        """Cycle-safe recursive expansion of declared `defmacro` calls in a CPSA term tree."""
        if not self.macros:
            return term
        macro_map: Dict[str, CPSAMacroDefinition] = {m.name: m for m in self.macros}

        def _substitute(node: Any, env: Dict[str, Any]) -> Any:
            if isinstance(node, str):
                return copy.deepcopy(env[node]) if node in env else node
            if isinstance(node, list):
                if not node:
                    return []
                head = node[0]
                if isinstance(head, str) and (head in CPSA_ALL_OPERATORS or head in macro_map):
                    new_head = head
                else:
                    new_head = _substitute(head, env)
                return [new_head] + [_substitute(arg, env) for arg in node[1:]]
            return node

        def _expand(node: Any, stack: Tuple[str, ...], depth: int) -> Any:
            if depth > max_depth:
                raise ValueError(
                    f"Macro expansion exceeded maximum depth ({max_depth}) while expanding {' -> '.join(stack)}."
                )
            if isinstance(node, list) and node:
                head = node[0]
                expanded_args = [_expand(arg, stack, depth + 1) for arg in node[1:]]
                if isinstance(head, str) and head in macro_map:
                    if head in stack:
                        cycle = " -> ".join(stack + (head,))
                        raise ValueError(f"Cyclic macro definition detected: {cycle}")
                    macro_def = macro_map[head]
                    if len(expanded_args) != len(macro_def.params):
                        raise ValueError(
                            f"Macro '{head}' expects exactly {len(macro_def.params)} arguments, "
                            f"got {len(expanded_args)}: {node}"
                        )
                    env = dict(zip(macro_def.params, expanded_args))
                    substituted = _substitute(macro_def.body, env)
                    return _expand(substituted, stack + (head,), depth + 1)
                return [head] + expanded_args
            return node

        return _expand(term, (), 0)

    def has_cryptographic_primitives(self) -> bool:
        """Returns True iff at least one role trace actually uses a CPSA cryptographic operator (including via macros) or secure channel."""
        crypto_ops = {"enc", "hash", "ltk", "pubk", "privk", "invk", "bltk", "exp", "gen", "mul", "rec"}

        def _term_has_crypto(term: Any) -> bool:
            if isinstance(term, list) and term:
                if isinstance(term[0], str) and term[0] in crypto_ops:
                    return True
                return any(_term_has_crypto(sub) for sub in term[1:])
            return False

        role_used_channels: Dict[str, Set[str]] = {}
        for role in self.roles:
            clean_rname = sanitize_cpsa_symbol(role.role_name)
            used_chans: Set[str] = set()
            secure_channels = {
                sanitize_cpsa_symbol(ch)
                for ch in (role.confidential_channels + role.authenticated_channels)
                if ch
            }
            for ev in role.trace:
                expanded = self.expand_term_macros(ev.message_term)
                if _term_has_crypto(expanded):
                    return True
                if ev.direction in ("send", "recv") and ev.channel:
                    clean_ch = sanitize_cpsa_symbol(ev.channel)
                    used_chans.add(clean_ch)
                    if clean_ch in secure_channels:
                        return True
            role_used_channels[clean_rname] = used_chans

        # Also recognize skeleton-level `(conf ch)` / `(auth ch)` on channels actually used by an instantiated role
        for skel in self.skeletons:
            skel_secure = {
                sanitize_cpsa_symbol(ch)
                for ch in (skel.confidential_channels + skel.authenticated_channels)
                if ch
            }
            if not skel_secure:
                continue
            for strand in skel.strands:
                clean_rn = sanitize_cpsa_symbol(strand.role_name)
                used_in_role = role_used_channels.get(clean_rn, set())
                if not used_in_role:
                    continue
                for role_ch in used_in_role:
                    bound_val = strand.variable_bindings.get(role_ch, role_ch)
                    if isinstance(bound_val, str) and sanitize_cpsa_symbol(bound_val) in skel_secure:
                        return True
        return False

    @model_validator(mode="wrap")
    @classmethod
    def _scope_declared_macros_during_validation(
        cls,
        data: Any,
        handler: ModelWrapValidatorHandler["CPSAProtocolSpecification"],
    ) -> "CPSAProtocolSpecification":
        macro_arities = _extract_raw_macro_arities(data)
        with declared_macros_scope(macro_arities):
            return handler(data)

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
        """Ensures macro integrity, channel validity, non-empty traces, and algebra consistency."""
        # 1. Validate top-level macros: uniqueness, acyclicity, arity, and algebra safety
        macro_arities: Dict[str, int] = {}
        for m in self.macros:
            if m.name in macro_arities:
                raise ValueError(f"Duplicate macro definition '{m.name}' in CPSAProtocolSpecification.macros.")
            macro_arities[m.name] = len(m.params)

        if self.macros:
            for m in self.macros:
                validate_cpsa_term_syntax(
                    m.body,
                    algebra=self.message_algebra,
                    path=f"macros[{m.name}].body",
                    declared_macros=macro_arities,
                )
                expanded_macro = self.expand_term_macros([m.name] + list(m.params))
                validate_cpsa_term_syntax(
                    expanded_macro,
                    algebra=self.message_algebra,
                    path=f"macros[{m.name}].expanded",
                    declared_macros=None,
                )
            logger.debug(
                "Protocol '%s': validated %d top-level defmacro definitions (%s)",
                self.protocol_name,
                len(self.macros),
                [m.name for m in self.macros],
            )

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

        # 2. Validate macro calls + Equation 10.1 on macro-expanded terms across all roles & skeletons
        active_macros = macro_arities or None
        for term in self.primary_secrecy_goals:
            validate_cpsa_term_syntax(
                term,
                algebra=self.message_algebra,
                path="primary_secrecy_goals",
                declared_macros=active_macros,
            )
            if self.macros:
                validate_cpsa_term_syntax(
                    self.expand_term_macros(term),
                    algebra=self.message_algebra,
                    path="primary_secrecy_goals.expanded",
                    declared_macros=None,
                )

        role_chan_vars_by_clean_name: Dict[str, Set[str]] = {}
        for role in self.roles:
            clean_rn = sanitize_cpsa_symbol(role.role_name)
            role_sorts = role.get_sanitized_var_sorts(
                macro_expander=self.expand_term_macros if self.macros else None,
                declared_macros=active_macros,
            )
            role_chan_vars_by_clean_name[clean_rn] = {
                k for k, v in role_sorts.items() if v == CPSASortEnum.CHAN.value
            }
            mesg_vars = {v.name for v in role.variables if v.sort == CPSASortEnum.MESG} | {
                sanitize_cpsa_symbol(v.name) for v in role.variables if v.sort == CPSASortEnum.MESG
            }

            for idx, event in enumerate(role.trace):
                validate_cpsa_term_syntax(
                    event.message_term,
                    algebra=self.message_algebra,
                    path=f"role[{role.role_name}].trace[{idx}]",
                    declared_macros=active_macros,
                )
                if self.macros:
                    expanded_ev = self.expand_term_macros(event.message_term)
                    validate_cpsa_term_syntax(
                        expanded_ev,
                        algebra=self.message_algebra,
                        path=f"role[{role.role_name}].trace[{idx}].expanded",
                        declared_macros=None,
                    )
                    if mesg_vars:
                        _validate_no_mesg_encryption_key(
                            expanded_ev,
                            mesg_vars,
                            f"role[{role.role_name}].trace[{idx}].expanded",
                        )

            for term in (
                role.inputs
                + role.outputs
                + role.non_originating
                + role.pen_non_originating
                + role.unique_originating
                + role.unique_generated
                + role.gen_st
            ):
                validate_cpsa_term_syntax(
                    term,
                    algebra=self.message_algebra,
                    path=f"role[{role.role_name}].declarations",
                    declared_macros=active_macros,
                )
                if self.macros:
                    validate_cpsa_term_syntax(
                        self.expand_term_macros(term),
                        algebra=self.message_algebra,
                        path=f"role[{role.role_name}].declarations.expanded",
                        declared_macros=None,
                    )

            if self.message_algebra == "basic":
                for var_decl in role.variables:
                    if var_decl.sort.value in CPSA_DH_ONLY_VARIABLE_SORTS:
                        raise ValueError(
                            f"Diffie-Hellman variable sort '{var_decl.sort.value}' on variable '{var_decl.name}' "
                            f"in role '{role.role_name}' is forbidden under 'basic' message algebra (Table 10.2). "
                            "Change protocol message_algebra to 'diffie-hellman' or use a basic algebra sort."
                        )
                if role.unique_generated:
                    raise ValueError(
                        f"Role '{role.role_name}' declared `unique_generated` ({role.unique_generated}) under 'basic' algebra. "
                        "`uniq-gen` is strictly for Diffie-Hellman exponents (`rndx`/`expt`) under 'diffie-hellman' algebra; "
                        "under 'basic' algebra move fresh terms to `unique_originating` (or for commit-then-reveal `hash(v)` "
                        "before revealing `v`, place `v` in the originating role's `inputs` and declare `v` in skeleton `unique_originating`)."
                    )

        for skel in self.skeletons:
            skel_var_sorts: Dict[str, str] = {
                sanitize_cpsa_symbol(v.name): v.sort.value for v in skel.variables
            }
            skel_mesg_vars = {v.name for v in skel.variables if v.sort == CPSASortEnum.MESG} | {
                sanitize_cpsa_symbol(v.name) for v in skel.variables if v.sort == CPSASortEnum.MESG
            }

            if self.message_algebra == "basic":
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
                        algebra=self.message_algebra,
                        path=f"skeleton[{skel.protocol_name}].strand[{strand.role_name}].{bound_var}",
                        declared_macros=active_macros,
                    )
                    if self.macros:
                        validate_cpsa_term_syntax(
                            self.expand_term_macros(bound_term),
                            algebra=self.message_algebra,
                            path=f"skeleton[{skel.protocol_name}].strand[{strand.role_name}].{bound_var}.expanded",
                            declared_macros=None,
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
                    algebra=self.message_algebra,
                    path=f"skeleton[{skel.protocol_name}].declarations",
                    declared_macros=active_macros,
                )
                if self.macros:
                    expanded_t = self.expand_term_macros(term)
                    validate_cpsa_term_syntax(
                        expanded_t,
                        algebra=self.message_algebra,
                        path=f"skeleton[{skel.protocol_name}].declarations.expanded",
                        declared_macros=None,
                    )
                    if skel_mesg_vars and term in skel.listeners:
                        _validate_no_mesg_encryption_key(
                            expanded_t,
                            skel_mesg_vars,
                            f"skeleton[{skel.protocol_name}].listeners.expanded",
                        )

            # Validate skeleton confidential_channels / authenticated_channels against `chan` vars
            if skel.confidential_channels or skel.authenticated_channels:
                strand_chan_vars: Set[str] = set()
                for strand in skel.strands:
                    clean_rn = sanitize_cpsa_symbol(strand.role_name)
                    role_chans = role_chan_vars_by_clean_name.get(clean_rn, set())
                    strand_chan_vars |= role_chans
                    for rv, bv in strand.variable_bindings.items():
                        if sanitize_cpsa_symbol(rv) in role_chans and isinstance(bv, str):
                            strand_chan_vars.add(sanitize_cpsa_symbol(bv))

                for field_label, chan_list in (
                    ("confidential_channels", skel.confidential_channels),
                    ("authenticated_channels", skel.authenticated_channels),
                ):
                    for raw_ch in chan_list:
                        clean_ch = sanitize_cpsa_symbol(raw_ch)
                        if clean_ch in skel_var_sorts:
                            if skel_var_sorts[clean_ch] != CPSASortEnum.CHAN.value:
                                raise ValueError(
                                    f"Channel '{raw_ch}' in skeleton '{skel.protocol_name}'.{field_label} "
                                    f"has sort '{skel_var_sorts[clean_ch]}', expected 'chan'."
                                )
                        elif clean_ch in strand_chan_vars:
                            # Auto-declare matching strand channel variable cleanly in skeleton.variables
                            skel.variables.append(
                                CPSAVariableDeclaration(name=clean_ch, sort=CPSASortEnum.CHAN)
                            )
                            skel_var_sorts[clean_ch] = CPSASortEnum.CHAN.value
                            logger.debug(
                                "Skeleton '%s': auto-declared channel '%s' (sort 'chan') from strand role for %s",
                                skel.protocol_name,
                                clean_ch,
                                field_label,
                            )
                        else:
                            raise ValueError(
                                f"Channel '{raw_ch}' in skeleton '{skel.protocol_name}'.{field_label} is not declared "
                                "with sort 'chan' in skeleton.variables or any instantiated strand role."
                            )

        logger.info(
            "Validated protocol AST '%s' (algebra=%s, macros=%d, roles=%d, skeletons=%d, spec_goals=%d)",
            self.protocol_name,
            self.message_algebra,
            len(self.macros),
            len(self.roles),
            len(self.skeletons),
            len(self.spec_security_goals),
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
            var_sorts = role.get_sanitized_var_sorts(
                macro_expander=self.expand_term_macros if self.macros else None,
            )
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
                expanded_in = self.expand_term_macros(raw_in) if self.macros else raw_in
                norm_in = normalize_cpsa_term(
                    expanded_in,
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
                expanded_f = self.expand_term_macros(raw_f) if self.macros else raw_f
                norm_f = normalize_cpsa_term(
                    expanded_f,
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

        macro_arities: Dict[str, int] = {m.name: len(m.params) for m in self.macros}
        declared_macro_names: Set[str] = set(macro_arities.keys())
        macro_expander = self.expand_term_macros if self.macros else None

        # Emit top-level `(defmacro (<name> <p1> ...) <body>)` forms AFTER herald and BEFORE defprotocol
        for macro in self.macros:
            payload.append(macro.to_cpsa_json(declared_macros=macro_arities))

        clean_proto_name = sanitize_cpsa_symbol(self.protocol_name)
        protocol_form: List[Any] = ["defprotocol", clean_proto_name, self.message_algebra]
        role_var_sorts_by_role: Dict[str, Dict[str, str]] = {}
        for role in self.roles:
            clean_role_name = sanitize_cpsa_symbol(role.role_name)
            role_var_sorts_by_role[clean_role_name] = role.get_sanitized_var_sorts(
                macro_expander=macro_expander,
                declared_macros=macro_arities or None,
            )
            protocol_form.append(
                role.to_cpsa_json(
                    declared_macro_names=declared_macro_names or None,
                    macro_expander=macro_expander,
                )
            )
        payload.append(protocol_form)

        for skel in self.skeletons:
            payload.append(
                skel.to_cpsa_json(
                    role_var_sorts_by_role=role_var_sorts_by_role,
                    declared_macro_names=declared_macro_names or None,
                    macro_expander=macro_expander,
                )
            )

        logger.debug(
            "Generated CPSA JSON payload for '%s': forms=%d (macros=%d, roles=%d, skeletons=%d)",
            self.protocol_name,
            len(payload),
            len(self.macros),
            len(self.roles),
            len(self.skeletons),
        )
        return payload
