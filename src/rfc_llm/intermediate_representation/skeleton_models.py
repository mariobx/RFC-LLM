"""Preskeleton and Strand-Instance Pydantic Models for MITRE CPSA 4.4.9.

Defines `CPSAStrandInstance` (`defstrandmax`) and `CPSAPreskeleton` (`defskeleton`)
with positional keyword scoping (Tables 10.1 & 10.6), implied sort inference,
and CPSA JSON serialization.
"""

import json
from typing import Any, Callable, Dict, List, Optional, Set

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
from rfc_llm.logging_config import get_pipeline_logger

logger = get_pipeline_logger("ir_skeletons")

__all__ = [
    "CPSAStrandInstance",
    "CPSAPreskeleton",
]


class CPSAStrandInstance(BaseModel):
    """Instantiation of a role strand within a preskeleton (defstrandmax, Table 10.1)."""

    role_name: str = Field(..., description="Instantiated role name")
    trace_length: Optional[int] = Field(default=None, description="Optional trace height")
    variable_bindings: Dict[str, CPSATerm] = Field(default_factory=dict, description="Role-to-skeleton variable bindings")

    def to_cpsa_json(
        self,
        akey_vars: Optional[Set[str]] = None,
        name_vars: Optional[Set[str]] = None,
        declared_vars: Optional[Set[str]] = None,
        valid_role_vars: Optional[Set[str]] = None,
        auto_bind_vars: Optional[Set[str]] = None,
        declared_macros: Optional[Dict[str, int]] = None,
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
                declared_macros=declared_macros,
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

    protocol_name: str = Field(..., description="Target protocol name")
    description: Optional[str] = Field(default=None, description="POV scenario summary")
    variables: List[CPSAVariableDeclaration] = Field(default_factory=list, description="Skeleton variables")
    strands: List[CPSAStrandInstance] = Field(..., description="Active role strands")
    non_originating: List[CPSATerm] = Field(default_factory=list, description="Uncompromised keys (non-orig)")
    pen_non_originating: List[CPSATerm] = Field(default_factory=list, description="Penetrator non-originating terms (pen-non-orig)")
    unique_originating: List[CPSATerm] = Field(default_factory=list, description="Fresh unique terms (uniq-orig)")
    unique_generated: List[CPSATerm] = Field(default_factory=list, description="Uniquely generated DH exponents (uniq-gen)")
    confidential_channels: List[str] = Field(default_factory=list, description="Confidential channel vars (`(conf ch ...)`, e.g. TLS)")
    authenticated_channels: List[str] = Field(default_factory=list, description="Authenticated channel vars (`(auth ch ...)`, e.g. server-auth TLS)")
    listeners: List[CPSATerm] = Field(default_factory=list, description="Secrecy listener terms (deflistener)")
    precedes: List[List[List[int]]] = Field(default_factory=list, description="Node ordering constraints")
    leadsto: List[List[List[int]]] = Field(default_factory=list, description="State ordering constraints")
    priority: List[List[Any]] = Field(default_factory=list, description="Node priority overrides")
    facts: List[List[Any]] = Field(default_factory=list, description="Skeleton facts")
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

        if self.confidential_channels or self.authenticated_channels:
            explicit_sorts: Dict[str, CPSASortEnum] = {}
            for var_decl in self.variables:
                explicit_sorts[var_decl.name] = var_decl.sort
                explicit_sorts[sanitize_cpsa_symbol(var_decl.name)] = var_decl.sort
            for field_label, chan_list in (
                ("confidential_channels", self.confidential_channels),
                ("authenticated_channels", self.authenticated_channels),
            ):
                for raw_ch in chan_list:
                    if not isinstance(raw_ch, str) or not raw_ch.strip():
                        raise ValueError(
                            f"Invalid empty channel entry in skeleton '{self.protocol_name}'.{field_label}."
                        )
                    clean_ch = sanitize_cpsa_symbol(raw_ch)
                    declared_sort = explicit_sorts.get(raw_ch) or explicit_sorts.get(clean_ch)
                    if declared_sort is not None and declared_sort != CPSASortEnum.CHAN:
                        raise ValueError(
                            f"Channel '{raw_ch}' in skeleton '{self.protocol_name}'.{field_label} has declared sort "
                            f"'{declared_sort.value}', but CPSA `(conf ...)`/`(auth ...)` require sort 'chan'."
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
        declared_macro_names: Optional[Set[str]] = None,
        macro_expander: Optional[Callable[[Any], Any]] = None,
    ) -> List[Any]:
        macro_stub_map: Optional[Dict[str, int]] = (
            {m: 0 for m in declared_macro_names} if declared_macro_names else None
        )
        skel_form: List[Any] = ["defskeleton", sanitize_cpsa_symbol(self.protocol_name)]

        var_sorts_map: Dict[str, str] = {}
        for var_decl in self.variables:
            clean_var_name = sanitize_cpsa_symbol(var_decl.name)
            if clean_var_name not in var_sorts_map:
                var_sorts_map[clean_var_name] = var_decl.sort.value

        # Infer sorts from strand variable bindings if role_var_sorts_by_role is provided
        strand_role_chan_vars: Set[str] = set()
        if role_var_sorts_by_role:
            for strand in self.strands:
                clean_role = sanitize_cpsa_symbol(strand.role_name)
                role_sorts = role_var_sorts_by_role.get(clean_role, {})
                for rv, rs in role_sorts.items():
                    if rs == CPSASortEnum.CHAN.value:
                        strand_role_chan_vars.add(rv)
                for role_var, bound_val in strand.variable_bindings.items():
                    clean_rv = sanitize_cpsa_symbol(role_var)
                    rv_sort = role_sorts.get(clean_rv)
                    if rv_sort and isinstance(bound_val, str) and not _is_quoted_tag_literal(bound_val):
                        clean_bv = sanitize_cpsa_symbol(bound_val)
                        var_sorts_map.setdefault(clean_bv, rv_sort)

        # Auto-declare valid `conf`/`auth` channel vars when matching a strand role's `chan` var
        for raw_ch in self.confidential_channels + self.authenticated_channels:
            clean_ch = sanitize_cpsa_symbol(raw_ch)
            if clean_ch not in var_sorts_map:
                if clean_ch in strand_role_chan_vars:
                    var_sorts_map[clean_ch] = CPSASortEnum.CHAN.value
                elif role_var_sorts_by_role is None:
                    # Standalone skeleton serialization: check if channel appears in strand bindings
                    bound_targets = {
                        sanitize_cpsa_symbol(v)
                        for s in self.strands
                        for v in s.variable_bindings.values()
                        if isinstance(v, str)
                    }
                    if clean_ch in bound_targets:
                        var_sorts_map[clean_ch] = CPSASortEnum.CHAN.value

        akey_vars = {k for k, v in var_sorts_map.items() if v == CPSASortEnum.AKEY.value} | {
            var.name for var in self.variables if var.sort == CPSASortEnum.AKEY
        }
        name_vars = {k for k, v in var_sorts_map.items() if v == CPSASortEnum.NAME.value} | {
            var.name for var in self.variables if var.sort == CPSASortEnum.NAME
        }

        def _expand_if_needed(term: Any) -> Any:
            return macro_expander(term) if macro_expander is not None else term

        implied_sorts: Dict[str, str] = {}
        for strand in self.strands:
            for bound_val in strand.variable_bindings.values():
                _collect_implied_variable_sorts(
                    _expand_if_needed(bound_val),
                    implied_sorts,
                    akey_vars,
                    name_vars,
                    declared_macros=macro_stub_map,
                )
        for term in (
            self.listeners
            + self.non_originating
            + self.pen_non_originating
            + self.unique_originating
            + self.unique_generated
        ):
            _collect_implied_variable_sorts(
                _expand_if_needed(term),
                implied_sorts,
                akey_vars,
                name_vars,
                declared_macros=macro_stub_map,
            )
        for fact in self.facts:
            for ft in fact[1:] if isinstance(fact, list) and len(fact) > 1 else []:
                _collect_implied_variable_sorts(
                    _expand_if_needed(ft),
                    implied_sorts,
                    akey_vars,
                    name_vars,
                    declared_macros=macro_stub_map,
                )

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
                declared_macros=macro_stub_map,
            )
            strand_forms.append(s_form)
            for maplet in s_form[2:]:
                if isinstance(maplet, list) and len(maplet) == 2:
                    extract_term_tokens(maplet[1], skel_trace_tokens)

        skel_form.extend(strand_forms)

        for listener in self.listeners:
            norm_listener = normalize_cpsa_term(
                listener,
                akey_vars=akey_vars,
                name_vars=name_vars,
                declared_vars=declared_vars,
                quote_undeclared=True,
                declared_macros=macro_stub_map,
            )
            extract_term_tokens(norm_listener, skel_trace_tokens)
            skel_form.append(["deflistener", norm_listener])

        reserved_operators = {
            "pubk", "privk", "invk", "ltk", "cat", "enc", "hash", "trace", "send", "recv", "load", "stor"
        } | CPSA_ALL_OPERATORS | (declared_macro_names or set())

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
                    t,
                    akey_vars=akey_vars,
                    name_vars=name_vars,
                    declared_vars=declared_vars,
                    quote_undeclared=True,
                    declared_macros=macro_stub_map,
                )
                for t in self.non_originating
            ]
            norm_non_orig = [t for t in norm_non_orig if _skel_term_in_trace(t)]
            if norm_non_orig:
                skel_form.append(["non-orig"] + norm_non_orig)
        if self.pen_non_originating:
            norm_pen_non_orig = [
                normalize_cpsa_term(
                    t,
                    akey_vars=akey_vars,
                    name_vars=name_vars,
                    declared_vars=declared_vars,
                    quote_undeclared=True,
                    declared_macros=macro_stub_map,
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
                t,
                akey_vars=akey_vars,
                name_vars=name_vars,
                declared_vars=declared_vars,
                quote_undeclared=True,
                declared_macros=macro_stub_map,
            )
            for t in self.unique_generated
        ]
        effective_skel_uniq_gen = [t for t in effective_skel_uniq_gen if _skel_term_in_trace(t)]
        for raw_term in self.unique_originating:
            term = normalize_cpsa_term(
                raw_term,
                akey_vars=akey_vars,
                name_vars=name_vars,
                declared_vars=declared_vars,
                quote_undeclared=True,
                declared_macros=macro_stub_map,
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

        # Emit `(conf ...)` and `(auth ...)` after defstrand*/deflistener alongside non-orig/uniq-orig, before comment
        valid_conf: List[str] = []
        for raw_ch in self.confidential_channels:
            clean_ch = sanitize_cpsa_symbol(raw_ch)
            if (
                var_sorts_map.get(clean_ch) == CPSASortEnum.CHAN.value
                and _skel_term_in_trace(clean_ch)
                and clean_ch not in valid_conf
            ):
                valid_conf.append(clean_ch)
        if valid_conf:
            skel_form.append(["conf"] + valid_conf)

        valid_auth: List[str] = []
        for raw_ch in self.authenticated_channels:
            clean_ch = sanitize_cpsa_symbol(raw_ch)
            if (
                var_sorts_map.get(clean_ch) == CPSASortEnum.CHAN.value
                and _skel_term_in_trace(clean_ch)
                and clean_ch not in valid_auth
            ):
                valid_auth.append(clean_ch)
        if valid_auth:
            skel_form.append(["auth"] + valid_auth)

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

        logger.debug(
            "Serialized defskeleton '%s': strands=%d, listeners=%d, conf=%s, auth=%s",
            self.protocol_name,
            len(strand_forms),
            len(self.listeners),
            valid_conf,
            valid_auth,
        )
        return skel_form
