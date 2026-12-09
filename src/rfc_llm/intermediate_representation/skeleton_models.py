"""Preskeleton and Strand-Instance Pydantic Models for MITRE CPSA 4.4.9.

Defines `CPSAStrandInstance` (`defstrandmax`) and `CPSAPreskeleton` (`defskeleton`)
with positional keyword scoping (Tables 10.1 & 10.6), implied sort inference,
and CPSA JSON serialization.
"""

import json
from typing import Any, Dict, List, Optional, Set

from pydantic import BaseModel, Field, model_validator

from rfc_llm.intermediate_representation.algebraic_sorts import CPSASortEnum
from rfc_llm.intermediate_representation.cpsa_grammar import CPSA_ALL_OPERATORS
from rfc_llm.intermediate_representation.role_models import CPSAVariableDeclaration
from rfc_llm.intermediate_representation.term_normalizer import (
    CPSATerm,
    _FORBIDDEN_IN_SKELETON,
    _collect_implied_variable_sorts,
    _is_quoted_tag_literal,
    _validate_no_mesg_encryption_key,
    extract_term_tokens,
    normalize_cpsa_term,
    sanitize_cpsa_comment_string,
    sanitize_cpsa_symbol,
)

__all__ = [
    "CPSAStrandInstance",
    "CPSAPreskeleton",
]


class CPSAStrandInstance(BaseModel):
    """Instantiation of a role strand within a preskeleton (defstrandmax, Table 10.1)."""

    role_name: str = Field(..., description="Name of the instantiated role")
    trace_length: Optional[int] = Field(
        default=None,
        description="Trace height (optional; defstrandmax is always used to evaluate full strand)",
    )
    variable_bindings: Dict[str, CPSATerm] = Field(
        default_factory=dict,
        description="Mapping from role variable identifier to instantiated skeleton term conforming to CPSA grammar",
    )

    def to_cpsa_json(
        self,
        akey_vars: Optional[Set[str]] = None,
        name_vars: Optional[Set[str]] = None,
        declared_vars: Optional[Set[str]] = None,
        valid_role_vars: Optional[Set[str]] = None,
        auto_bind_vars: Optional[Set[str]] = None,
    ) -> List[Any]:
        strand_form: List[Any] = ["defstrandmax", sanitize_cpsa_symbol(self.role_name)]
        bound_role_vars: Set[str] = set()
        for role_var, term_val in self.variable_bindings.items():
            clean_role_var = sanitize_cpsa_symbol(role_var)
            if valid_role_vars is not None and clean_role_var not in valid_role_vars:
                continue
            norm_val = normalize_cpsa_term(
                term_val,
                akey_vars=akey_vars,
                name_vars=name_vars,
                declared_vars=declared_vars,
                quote_undeclared=declared_vars is not None,
            )
            strand_form.append([clean_role_var, norm_val])
            bound_role_vars.add(clean_role_var)

        if valid_role_vars and auto_bind_vars:
            for extra_var in sorted(valid_role_vars & auto_bind_vars):
                if extra_var not in bound_role_vars:
                    strand_form.append([extra_var, extra_var])
                    bound_role_vars.add(extra_var)

        return strand_form


class CPSAPreskeleton(BaseModel):
    """Point-of-view preskeleton to be formally analyzed by CPSA (defskeleton, Tables 10.1 & 10.6)."""

    protocol_name: str = Field(..., description="Target protocol identifier matching a declared defprotocol")
    description: Optional[str] = Field(
        default=None,
        description="Formal security objective or point-of-view scenario being verified",
    )
    variables: List[CPSAVariableDeclaration] = Field(
        default_factory=list,
        description="Variables appearing across strands in the skeleton",
    )
    strands: List[CPSAStrandInstance] = Field(..., description="Role strands active in this execution scenario")
    non_originating: List[CPSATerm] = Field(
        default_factory=list,
        description="Keys or secrets assumed never compromised/originating (non-orig)",
    )
    pen_non_originating: List[CPSATerm] = Field(
        default_factory=list,
        description="Penetrator non-originating terms (pen-non-orig)",
    )
    unique_originating: List[CPSATerm] = Field(
        default_factory=list,
        description="Nonces or secrets assumed fresh and unique across strands (uniq-orig)",
    )
    unique_generated: List[CPSATerm] = Field(
        default_factory=list,
        description="Uniquely generated terms (uniq-gen)",
    )
    listeners: List[CPSATerm] = Field(
        default_factory=list,
        description="Terms to verify secrecy for via listener strands (deflistener)",
    )
    precedes: List[List[List[int]]] = Field(
        default_factory=list,
        description="Causal message ordering constraints between node pairs: [((s1, n1), (s2, n2))]",
    )
    leadsto: List[List[List[int]]] = Field(
        default_factory=list,
        description="State synchronization ordering constraints between node pairs: [((s1, n1), (s2, n2))]",
    )
    priority: List[List[Any]] = Field(
        default_factory=list,
        description="Solver priority overrides for specific nodes: [((s, n), int_priority)]",
    )
    facts: List[List[Any]] = Field(
        default_factory=list,
        description="Logical facts asserted in this skeleton",
    )
    comment: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def forbid_role_keywords_in_skeleton(cls, data: Any) -> Any:
        if isinstance(data, dict):
            misplaced = set(data.keys()) & _FORBIDDEN_IN_SKELETON
            if misplaced:
                bad_key = sorted(list(misplaced))[0]
                raise ValueError(
                    f"Keyword '{bad_key}' is a role-only keyword (MITRE CPSA 4.4.9 Tables 10.1 & 10.6) "
                    "and is strictly forbidden inside CPSAPreskeleton (defskeleton)."
                )
        return data

    @model_validator(mode="after")
    def validate_skeleton_invariants(self) -> "CPSAPreskeleton":
        mesg_vars = {var.name for var in self.variables if var.sort == CPSASortEnum.MESG}
        if mesg_vars:
            for listener in self.listeners:
                _validate_no_mesg_encryption_key(
                    listener,
                    mesg_vars,
                    f"skeleton[{self.protocol_name}].listeners",
                )
        return self

    @model_validator(mode="after")
    def validate_listener_not_non_originating(self) -> "CPSAPreskeleton":
        """Prevents MITRE CPSA fatal `Skeleton not well formed: non-orig <term> carried` errors."""
        if not self.listeners or (not self.non_originating and not self.pen_non_originating):
            return self
        akey_vars = {var.name for var in self.variables if var.sort == CPSASortEnum.AKEY} | {
            sanitize_cpsa_symbol(var.name) for var in self.variables if var.sort == CPSASortEnum.AKEY
        }
        name_vars = {var.name for var in self.variables if var.sort == CPSASortEnum.NAME} | {
            sanitize_cpsa_symbol(var.name) for var in self.variables if var.sort == CPSASortEnum.NAME
        }

        def _canonical_term_key(term: Any) -> str:
            norm = normalize_cpsa_term(term, akey_vars=akey_vars, name_vars=name_vars)
            return json.dumps(norm, sort_keys=True)

        non_orig_keys = {
            _canonical_term_key(t)
            for t in (self.non_originating + self.pen_non_originating)
        }
        for listener in self.listeners:
            if _canonical_term_key(listener) in non_orig_keys:
                raise ValueError(
                    f"Term {listener!r} in skeleton '{self.protocol_name}' cannot appear in both "
                    "`listeners` (deflistener) and `non_originating`/`pen_non_originating`: "
                    "MITRE CPSA rejects this with `Skeleton not well formed: non-orig <term> carried`. "
                    "Keep long-term non-originating keys in `non_originating` and only list transmitted "
                    "or derived session secrets in `listeners`."
                )
        return self

    def to_cpsa_json(
        self,
        role_var_sorts_by_role: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> List[Any]:
        skel_form: List[Any] = ["defskeleton", sanitize_cpsa_symbol(self.protocol_name)]

        var_sorts_map: Dict[str, str] = {}
        for var_decl in self.variables:
            clean_var_name = sanitize_cpsa_symbol(var_decl.name)
            if clean_var_name not in var_sorts_map:
                var_sorts_map[clean_var_name] = var_decl.sort.value

        # Infer sorts from strand variable bindings if role_var_sorts_by_role is provided
        if role_var_sorts_by_role:
            for strand in self.strands:
                clean_role = sanitize_cpsa_symbol(strand.role_name)
                role_sorts = role_var_sorts_by_role.get(clean_role, {})
                for role_var, bound_val in strand.variable_bindings.items():
                    clean_rv = sanitize_cpsa_symbol(role_var)
                    rv_sort = role_sorts.get(clean_rv)
                    if rv_sort and isinstance(bound_val, str) and not _is_quoted_tag_literal(bound_val):
                        clean_bv = sanitize_cpsa_symbol(bound_val)
                        var_sorts_map.setdefault(clean_bv, rv_sort)

        akey_vars = {k for k, v in var_sorts_map.items() if v == CPSASortEnum.AKEY.value} | {
            var.name for var in self.variables if var.sort == CPSASortEnum.AKEY
        }
        name_vars = {k for k, v in var_sorts_map.items() if v == CPSASortEnum.NAME.value} | {
            var.name for var in self.variables if var.sort == CPSASortEnum.NAME
        }

        implied_sorts: Dict[str, str] = {}
        for strand in self.strands:
            for bound_val in strand.variable_bindings.values():
                _collect_implied_variable_sorts(bound_val, implied_sorts, akey_vars, name_vars)
        for term in (
            self.listeners
            + self.non_originating
            + self.pen_non_originating
            + self.unique_originating
            + self.unique_generated
        ):
            _collect_implied_variable_sorts(term, implied_sorts, akey_vars, name_vars)
        for fact in self.facts:
            for ft in fact[1:] if isinstance(fact, list) and len(fact) > 1 else []:
                _collect_implied_variable_sorts(ft, implied_sorts, akey_vars, name_vars)

        for raw_name, sort_val in implied_sorts.items():
            clean_name = sanitize_cpsa_symbol(raw_name)
            var_sorts_map.setdefault(clean_name, sort_val)

        akey_vars = {k for k, v in var_sorts_map.items() if v == CPSASortEnum.AKEY.value} | {
            var.name for var in self.variables if var.sort == CPSASortEnum.AKEY
        }
        name_vars = {k for k, v in var_sorts_map.items() if v == CPSASortEnum.NAME.value} | {
            var.name for var in self.variables if var.sort == CPSASortEnum.NAME
        }
        declared_vars = set(var_sorts_map.keys()) | {var.name for var in self.variables}

        if var_sorts_map:
            sort_to_vars: Dict[str, List[str]] = {}
            for clean_var_name, sort_val in var_sorts_map.items():
                sort_to_vars.setdefault(sort_val, []).append(clean_var_name)
            vars_form: List[Any] = ["vars"]
            for sort_value, var_names in sort_to_vars.items():
                vars_form.append(var_names + [sort_value])
            skel_form.append(vars_form)

        strand_forms: List[List[Any]] = []
        skel_trace_tokens: Set[str] = set()
        for strand in self.strands:
            clean_role = sanitize_cpsa_symbol(strand.role_name)
            valid_role_vars = (
                set(role_var_sorts_by_role[clean_role].keys())
                if role_var_sorts_by_role and clean_role in role_var_sorts_by_role
                else None
            )
            s_form = strand.to_cpsa_json(
                akey_vars=akey_vars,
                name_vars=name_vars,
                declared_vars=declared_vars,
                valid_role_vars=valid_role_vars,
                auto_bind_vars=set(var_sorts_map.keys()) if valid_role_vars is not None else None,
            )
            strand_forms.append(s_form)
            for maplet in s_form[2:]:
                if isinstance(maplet, list) and len(maplet) == 2:
                    extract_term_tokens(maplet[1], skel_trace_tokens)

        skel_form.extend(strand_forms)

        for listener in self.listeners:
            norm_listener = normalize_cpsa_term(
                listener, akey_vars=akey_vars, name_vars=name_vars, declared_vars=declared_vars, quote_undeclared=True
            )
            extract_term_tokens(norm_listener, skel_trace_tokens)
            skel_form.append(["deflistener", norm_listener])

        reserved_operators = {
            "pubk", "privk", "invk", "ltk", "cat", "enc", "hash", "trace", "send", "recv", "load", "stor"
        } | CPSA_ALL_OPERATORS

        def _skel_term_in_trace(term: Any) -> bool:
            if _is_quoted_tag_literal(term):
                return False
            if not skel_trace_tokens:
                return True
            if isinstance(term, str):
                return term in skel_trace_tokens
            if isinstance(term, (list, tuple)):
                toks: Set[str] = set()
                extract_term_tokens(term, toks)
                var_toks = {t for t in (toks - reserved_operators) if not _is_quoted_tag_literal(t)}
                return bool(var_toks and var_toks.issubset(skel_trace_tokens))
            return False

        if self.non_originating:
            norm_non_orig = [
                normalize_cpsa_term(
                    t, akey_vars=akey_vars, name_vars=name_vars, declared_vars=declared_vars, quote_undeclared=True
                )
                for t in self.non_originating
            ]
            norm_non_orig = [t for t in norm_non_orig if _skel_term_in_trace(t)]
            if norm_non_orig:
                skel_form.append(["non-orig"] + norm_non_orig)
        if self.pen_non_originating:
            norm_pen_non_orig = [
                normalize_cpsa_term(
                    t, akey_vars=akey_vars, name_vars=name_vars, declared_vars=declared_vars, quote_undeclared=True
                )
                for t in self.pen_non_originating
            ]
            norm_pen_non_orig = [t for t in norm_pen_non_orig if _skel_term_in_trace(t)]
            if norm_pen_non_orig:
                skel_form.append(["pen-non-orig"] + norm_pen_non_orig)

        skel_dh_vars = {k for k, v in var_sorts_map.items() if v in ("rndx", "expt")}
        effective_skel_uniq_orig: List[Any] = []
        effective_skel_uniq_gen: List[Any] = [
            normalize_cpsa_term(
                t, akey_vars=akey_vars, name_vars=name_vars, declared_vars=declared_vars, quote_undeclared=True
            )
            for t in self.unique_generated
        ]
        effective_skel_uniq_gen = [t for t in effective_skel_uniq_gen if _skel_term_in_trace(t)]
        for raw_term in self.unique_originating:
            term = normalize_cpsa_term(
                raw_term, akey_vars=akey_vars, name_vars=name_vars, declared_vars=declared_vars, quote_undeclared=True
            )
            if not _skel_term_in_trace(term):
                continue
            if isinstance(term, str) and (
                term in skel_dh_vars
                or "exponent" in term.lower()
                or term.endswith("_dh")
                or term.endswith("_exp")
            ):
                if term not in effective_skel_uniq_gen:
                    effective_skel_uniq_gen.append(term)
            else:
                effective_skel_uniq_orig.append(term)

        if effective_skel_uniq_orig:
            skel_form.append(["uniq-orig"] + effective_skel_uniq_orig)
        if effective_skel_uniq_gen:
            skel_form.append(["uniq-gen"] + effective_skel_uniq_gen)
        if self.precedes:
            skel_form.append(["precedes"] + self.precedes)
        if self.leadsto:
            skel_form.append(["leadsto"] + self.leadsto)
        if self.priority:
            skel_form.append(["priority"] + self.priority)
        if self.facts:
            skel_form.append(["facts"] + self.facts)

        clean_comment = sanitize_cpsa_comment_string(self.comment)
        if clean_comment:
            skel_form.append(["comment", f'"{clean_comment}"'])

        return skel_form
