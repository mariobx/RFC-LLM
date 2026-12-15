"""Role-Level Pydantic Models for MITRE CPSA 4.4.9 Protocols.

Defines variable declarations (`CPSAVariableDeclaration`), trace events
(`CPSATraceEvent`), and protocol participant roles (`CPSAProtocolRole`) with
deterministic `cpsa4roletran` input synthesis and Equation 10.1 enforcement.
"""

from typing import Any, Callable, Dict, List, Optional, Set

from pydantic import BaseModel, Field, field_validator, model_validator

from rfc_llm.intermediate_representation.algebraic_sorts import (
    CPSA_ALL_VARIABLE_SORTS,
    CPSA_LOGIC_ONLY_SORTS,
    CPSASortEnum,
)
from rfc_llm.intermediate_representation.cpsa_grammar import (
    CPSA_ALL_OPERATORS,
    CPSATraceAction,
)
from rfc_llm.intermediate_representation.term_normalizer import (
    CPSATerm,
    _FORBIDDEN_IN_EVENT,
    _FORBIDDEN_IN_ROLE,
    _collect_implied_variable_sorts,
    _is_quoted_tag_literal,
    _is_valid_roletran_input_term,
    _validate_no_mesg_encryption_key,
    extract_term_tokens,
    normalize_cpsa_term,
    sanitize_cpsa_comment_string,
    sanitize_cpsa_symbol,
)
from rfc_llm.logging_config import get_pipeline_logger

logger = get_pipeline_logger("ir_roles")

__all__ = [
    "CPSAVariableDeclaration",
    "CPSATraceEvent",
    "CPSAProtocolRole",
]


class CPSAVariableDeclaration(BaseModel):
    """Declaration of a typed variable in a role or skeleton (Tables 10.2 & 10.4)."""

    name: str = Field(..., description="Semantic identifier (e.g. client_random)")
    sort: CPSASortEnum = Field(..., description="CPSA message algebra sort")
    description: Optional[str] = Field(default=None, description="RFC variable semantics")
    rfc_field: Optional[str] = Field(default=None, description="RFC field/section name")

    @field_validator("sort")
    @classmethod
    def validate_variable_sort_scope(cls, sort_val: CPSASortEnum) -> CPSASortEnum:
        """Forbids first-order logic sorts (strd, indx, fact) and deprecated DH sort `base` in role/skeleton `(vars ...)`."""
        if sort_val.value in CPSA_LOGIC_ONLY_SORTS:
            raise ValueError(
                f"Sort '{sort_val.value}' is a first-order logic sort (Table 7.1) restricted to defrule/defgoal "
                f"quantifiers and is forbidden in role or skeleton (vars ...) declarations (Tables 10.2 & 10.4). "
                f"Valid variable sorts: {sorted(list(CPSA_ALL_VARIABLE_SORTS - {'base'}))}"
            )
        if sort_val == CPSASortEnum.BASE:
            raise ValueError(
                "Sort 'base' is deprecated and rejected by MITRE CPSA 4.4.9 (`mkVar: Variables of sort base are now deprecated`). "
                "Model a peer's Diffie-Hellman public key by declaring an exponent variable of sort 'expt' (or 'rndx' if fresh) "
                "and writing ['exp', ['gen'], '<expt_var>'] in the trace instead."
            )
        return sort_val

    def to_cpsa_json(self) -> List[str]:
        return [sanitize_cpsa_symbol(self.name), self.sort.value]


class CPSATraceEvent(BaseModel):
    """A directional communication or state event over an optional channel or location (Table 10.1)."""

    direction: CPSATraceAction = Field(..., description="Event action: send, recv, load, stor")
    channel: Optional[str] = Field(default="ch", description="Channel variable for send/recv")
    location: Optional[str] = Field(default=None, description="Memory location for load/stor")
    message_term: CPSATerm = Field(..., description="CPSA term payload")
    description: Optional[str] = Field(default=None, description="Event summary")

    @model_validator(mode="before")
    @classmethod
    def forbid_non_event_keywords(cls, data: Any) -> Any:
        if isinstance(data, dict):
            misplaced = set(data.keys()) & _FORBIDDEN_IN_EVENT
            if misplaced:
                bad_key = sorted(list(misplaced))[0]
                raise ValueError(
                    f"Keyword '{bad_key}' is not allowed inside CPSATraceEvent (Table 10.1 event <- (dir term? term))."
                )
        return data

    def to_cpsa_json(self) -> List[Any]:
        # Per MITRE CPSA 4.4.9 Table 10.1: event <- (dir term? term)
        # load/stor take an optional location (locn) and a message_term (never both channel and location).
        if self.direction in ("load", "stor"):
            loc_var = self.location or (self.channel if self.channel and self.channel != "ch" else None)
            if loc_var:
                return [self.direction, sanitize_cpsa_symbol(loc_var), self.message_term]
            return [self.direction, self.message_term]

        if self.channel:
            return [self.direction, sanitize_cpsa_symbol(self.channel), self.message_term]
        return [self.direction, self.message_term]


class CPSAProtocolRole(BaseModel):
    """Specification of a principal's behavior in a protocol (defrole, Tables 10.1 & 10.6)."""

    role_name: str = Field(..., description="Participant role name")
    description: Optional[str] = Field(default=None, description="Role description")
    variables: List[CPSAVariableDeclaration] = Field(..., description="Role-scoped variables")
    trace: List[CPSATraceEvent] = Field(..., description="Ordered trace events")
    inputs: List[CPSATerm] = Field(default_factory=list, description="Initial inputs (channels, keys, params)")
    outputs: List[CPSATerm] = Field(default_factory=list, description="Return parameters")
    unique_originating: List[CPSATerm] = Field(default_factory=list, description="Uniquely originating terms (uniq-orig)")
    unique_generated: List[CPSATerm] = Field(default_factory=list, description="Uniquely generated DH exponents (uniq-gen)")
    non_originating: List[CPSATerm] = Field(default_factory=list, description="Uncompromised keys (non-orig)")
    pen_non_originating: List[CPSATerm] = Field(default_factory=list, description="Penetrator non-originating terms (pen-non-orig)")
    confidential_channels: List[str] = Field(default_factory=list, description="Confidential channel vars (`(conf ch ...)`, e.g. TLS)")
    authenticated_channels: List[str] = Field(default_factory=list, description="Authenticated channel vars (`(auth ch ...)`, e.g. server-auth TLS)")
    gen_st: List[CPSATerm] = Field(default_factory=list, description="Authentic state terms (gen-st)")
    facts: List[List[Any]] = Field(default_factory=list, description="Role facts")
    comment: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def forbid_skeleton_keywords_in_role(cls, data: Any) -> Any:
        if isinstance(data, dict):
            misplaced = set(data.keys()) & _FORBIDDEN_IN_ROLE
            if misplaced:
                bad_key = sorted(list(misplaced))[0]
                raise ValueError(
                    f"Keyword '{bad_key}' is a preskeleton-only keyword (MITRE CPSA 4.4.9 Tables 10.1 & 10.6) "
                    "and is strictly forbidden inside CPSAProtocolRole (defrole)."
                )
        return data

    @model_validator(mode="after")
    def validate_role_invariants(self) -> "CPSAProtocolRole":
        mesg_vars = {var.name for var in self.variables if var.sort == CPSASortEnum.MESG}
        if mesg_vars:
            for idx, event in enumerate(self.trace):
                _validate_no_mesg_encryption_key(
                    event.message_term,
                    mesg_vars,
                    f"role[{self.role_name}].trace[{idx}]",
                )
            mesg_sanitized = mesg_vars | {sanitize_cpsa_symbol(v) for v in mesg_vars}
            for raw_in in self.inputs:
                if isinstance(raw_in, str) and (raw_in in mesg_sanitized or sanitize_cpsa_symbol(raw_in) in mesg_sanitized):
                    raise ValueError(
                        f"Variable '{raw_in}' in role '{self.role_name}'.inputs has sort 'mesg', which is forbidden "
                        "by MITRE `cpsa4roletran` (`Input is not a basic value or a channel`). Declare initial input "
                        "parameters with sort 'data' or 'text', or bind opaque forwarded 'mesg' terms via a trace `recv` event."
                    )

        # Validate confidential_channels (`conf`) and authenticated_channels (`auth`)
        if self.confidential_channels or self.authenticated_channels:
            explicit_sorts: Dict[str, CPSASortEnum] = {}
            for var_decl in self.variables:
                explicit_sorts[var_decl.name] = var_decl.sort
                explicit_sorts[sanitize_cpsa_symbol(var_decl.name)] = var_decl.sort

            trace_channels: Set[str] = {
                sanitize_cpsa_symbol(ev.channel)
                for ev in self.trace
                if ev.direction in ("send", "recv") and ev.channel
            }
            existing_input_syms: Set[str] = {
                sanitize_cpsa_symbol(item) for item in self.inputs if isinstance(item, str)
            }

            for field_label, chan_list in (
                ("confidential_channels", self.confidential_channels),
                ("authenticated_channels", self.authenticated_channels),
            ):
                for raw_ch in chan_list:
                    if not isinstance(raw_ch, str) or not raw_ch.strip():
                        raise ValueError(
                            f"Invalid empty channel entry in role '{self.role_name}'.{field_label}."
                        )
                    clean_ch = sanitize_cpsa_symbol(raw_ch)
                    declared_sort = explicit_sorts.get(raw_ch) or explicit_sorts.get(clean_ch)
                    if declared_sort is not None and declared_sort != CPSASortEnum.CHAN:
                        raise ValueError(
                            f"Channel '{raw_ch}' in role '{self.role_name}'.{field_label} has declared sort "
                            f"'{declared_sort.value}', but CPSA `(conf ...)`/`(auth ...)` require sort 'chan'."
                        )
                    is_known_chan = declared_sort == CPSASortEnum.CHAN or clean_ch in trace_channels
                    if is_known_chan and clean_ch in trace_channels:
                        # Auto-ensure structural `chan` variable appears in `inputs` (matching `chan` handling)
                        if clean_ch not in existing_input_syms:
                            self.inputs.append(clean_ch)
                            existing_input_syms.add(clean_ch)
                            logger.debug(
                                "Role '%s': auto-added channel '%s' from %s to inputs",
                                self.role_name,
                                clean_ch,
                                field_label,
                            )
                    elif not is_known_chan:
                        logger.warning(
                            "Role '%s': channel '%s' in %s is neither declared with sort 'chan' nor used in trace; "
                            "it will be ignored during .scm emission and crypto checks.",
                            self.role_name,
                            raw_ch,
                            field_label,
                        )
                    else:
                        logger.warning(
                            "Role '%s': declared channel '%s' in %s does not appear in any send/recv trace event.",
                            self.role_name,
                            clean_ch,
                            field_label,
                        )

        logger.debug(
            "Validated role '%s': vars=%d, trace_events=%d, inputs=%d, conf=%d, auth=%d",
            self.role_name,
            len(self.variables),
            len(self.trace),
            len(self.inputs),
            len(self.confidential_channels),
            len(self.authenticated_channels),
        )
        return self

    def get_sanitized_var_sorts(
        self,
        macro_expander: Optional[Callable[[Any], Any]] = None,
        declared_macros: Optional[Dict[str, int]] = None,
    ) -> Dict[str, str]:
        """Returns the complete map of sanitized variable names to CPSA sort strings for this role,
        including variables implied by key constructors (`ltk`, `bltk`, `pubk`, `privk`, `invk`),
        channels (`chan`), and memory locations (`locn`).
        """
        akey_vars = {var.name for var in self.variables if var.sort == CPSASortEnum.AKEY} | {
            sanitize_cpsa_symbol(var.name) for var in self.variables if var.sort == CPSASortEnum.AKEY
        }
        name_vars = {var.name for var in self.variables if var.sort == CPSASortEnum.NAME} | {
            sanitize_cpsa_symbol(var.name) for var in self.variables if var.sort == CPSASortEnum.NAME
        }
        implied_sorts: Dict[str, str] = {}

        def _expand_if_needed(term: Any) -> Any:
            return macro_expander(term) if macro_expander is not None else term

        for event in self.trace:
            _collect_implied_variable_sorts(
                _expand_if_needed(event.message_term),
                implied_sorts,
                akey_vars,
                name_vars,
                declared_macros=declared_macros,
            )
        for term in (
            self.unique_originating
            + self.unique_generated
            + self.non_originating
            + self.pen_non_originating
            + self.inputs
            + self.outputs
            + self.gen_st
        ):
            _collect_implied_variable_sorts(
                _expand_if_needed(term),
                implied_sorts,
                akey_vars,
                name_vars,
                declared_macros=declared_macros,
            )
        for fact in self.facts:
            for ft in fact[1:] if isinstance(fact, list) and len(fact) > 1 else []:
                _collect_implied_variable_sorts(
                    _expand_if_needed(ft),
                    implied_sorts,
                    akey_vars,
                    name_vars,
                    declared_macros=declared_macros,
                )

        var_sorts: Dict[str, str] = {}
        for var_decl in self.variables:
            clean_name = sanitize_cpsa_symbol(var_decl.name)
            if clean_name not in var_sorts:
                var_sorts[clean_name] = var_decl.sort.value

        for raw_name, sort_val in implied_sorts.items():
            clean_name = sanitize_cpsa_symbol(raw_name)
            if clean_name not in var_sorts:
                var_sorts[clean_name] = sort_val

        for event in self.trace:
            if event.direction in ("send", "recv") and event.channel:
                clean_chan = sanitize_cpsa_symbol(event.channel)
                var_sorts.setdefault(clean_chan, CPSASortEnum.CHAN.value)
            elif event.direction in ("load", "stor"):
                loc_var = event.location or (event.channel if event.channel and event.channel != "ch" else None)
                if loc_var:
                    clean_loc = sanitize_cpsa_symbol(loc_var)
                    var_sorts.setdefault(clean_loc, CPSASortEnum.LOCN.value)
        return var_sorts

    def to_cpsa_json(
        self,
        declared_macro_names: Optional[Set[str]] = None,
        macro_expander: Optional[Callable[[Any], Any]] = None,
    ) -> List[Any]:
        macro_stub_map: Optional[Dict[str, int]] = (
            {m: 0 for m in declared_macro_names} if declared_macro_names else None
        )
        var_sorts_map = self.get_sanitized_var_sorts(
            macro_expander=macro_expander,
            declared_macros=macro_stub_map,
        )
        akey_vars = {k for k, v in var_sorts_map.items() if v == CPSASortEnum.AKEY.value} | {
            var.name for var in self.variables if var.sort == CPSASortEnum.AKEY
        }
        name_vars = {k for k, v in var_sorts_map.items() if v == CPSASortEnum.NAME.value} | {
            var.name for var in self.variables if var.sort == CPSASortEnum.NAME
        }
        declared_vars = set(var_sorts_map.keys()) | {var.name for var in self.variables}

        # Normalize trace events and collect all channels and locations used in trace events
        normalized_events: List[List[Any]] = []
        used_channels: List[str] = []
        used_locations: List[str] = []
        for event in self.trace:
            event_sexpr = event.to_cpsa_json()
            if len(event_sexpr) >= 2:
                event_sexpr[-1] = normalize_cpsa_term(
                    event_sexpr[-1],
                    akey_vars=akey_vars,
                    name_vars=name_vars,
                    declared_vars=declared_vars,
                    quote_undeclared=True,
                    declared_macros=macro_stub_map,
                )
            if event.direction in ("send", "recv") and event.channel:
                clean_chan = sanitize_cpsa_symbol(event.channel)
                if clean_chan not in used_channels:
                    used_channels.append(clean_chan)
            elif event.direction in ("load", "stor"):
                loc_var = event.location or (event.channel if event.channel and event.channel != "ch" else None)
                if loc_var:
                    clean_loc = sanitize_cpsa_symbol(loc_var)
                    if clean_loc not in used_locations:
                        used_locations.append(clean_loc)
            normalized_events.append(event_sexpr)

        trace_form = ["trace"] + normalized_events

        trace_tokens: Set[str] = set()
        extract_term_tokens(trace_form, trace_tokens)
        reserved_operators = {
            "pubk", "privk", "invk", "ltk", "cat", "enc", "hash", "trace", "send", "recv", "load", "stor"
        } | CPSA_ALL_OPERATORS | (declared_macro_names or set())

        # Group declared variables by sort, keeping all declared variables and any implied variables that occur in trace
        sort_to_vars: Dict[str, List[str]] = {}
        declared_sanitized: Set[str] = set()
        explicit_sanitized = {sanitize_cpsa_symbol(v.name) for v in self.variables}
        for clean_var_name, sort_val in var_sorts_map.items():
            if clean_var_name not in explicit_sanitized and clean_var_name not in trace_tokens:
                continue
            if clean_var_name not in declared_sanitized:
                declared_sanitized.add(clean_var_name)
                sort_to_vars.setdefault(sort_val, []).append(clean_var_name)

        vars_form: List[Any] = ["vars"]
        for sort_value, var_names in sort_to_vars.items():
            vars_form.append(var_names + [sort_value])

        def _term_vars_in_trace(term: Any) -> bool:
            if _is_quoted_tag_literal(term):
                return False
            if isinstance(term, str):
                return term in trace_tokens and term in declared_sanitized
            if isinstance(term, (list, tuple)):
                term_tokens: Set[str] = set()
                extract_term_tokens(term, term_tokens)
                var_tokens = {
                    t for t in (term_tokens - reserved_operators) if not _is_quoted_tag_literal(t)
                }
                return bool(var_tokens and var_tokens.issubset(trace_tokens) and var_tokens.issubset(declared_sanitized))
            return False

        role_form: List[Any] = ["defrole", sanitize_cpsa_symbol(self.role_name), vars_form, trace_form]

        # Enforce Section 4.2 & Table 10.6: rndx/expt variables must be in uniq-gen, never uniq-orig
        dh_exponent_vars = {k for k, v in var_sorts_map.items() if v in ("rndx", "expt")}
        effective_uniq_orig: List[Any] = []
        effective_uniq_gen: List[Any] = [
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
        for raw_term in self.unique_originating:
            term = normalize_cpsa_term(
                raw_term,
                akey_vars=akey_vars,
                name_vars=name_vars,
                declared_vars=declared_vars,
                quote_undeclared=True,
                declared_macros=macro_stub_map,
            )
            if isinstance(term, str) and term in dh_exponent_vars:
                if term not in effective_uniq_gen:
                    effective_uniq_gen.append(term)
            else:
                effective_uniq_orig.append(term)

        valid_uniq_orig = [term for term in effective_uniq_orig if _term_vars_in_trace(term)]
        if valid_uniq_orig:
            role_form.append(["uniq-orig"] + valid_uniq_orig)

        valid_uniq_gen = [term for term in effective_uniq_gen if _term_vars_in_trace(term)]
        if valid_uniq_gen:
            role_form.append(["uniq-gen"] + valid_uniq_gen)

        normalized_non_orig = [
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
        valid_non_orig = [t for t in normalized_non_orig if _term_vars_in_trace(t)]
        if valid_non_orig:
            role_form.append(["non-orig"] + valid_non_orig)

        normalized_pen_non_orig = [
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
        valid_pen_non_orig = [t for t in normalized_pen_non_orig if _term_vars_in_trace(t)]
        if valid_pen_non_orig:
            role_form.append(["pen-non-orig"] + valid_pen_non_orig)

        if self.gen_st:
            valid_gen_st = [
                normalize_cpsa_term(
                    t,
                    akey_vars=akey_vars,
                    name_vars=name_vars,
                    declared_vars=declared_vars,
                    quote_undeclared=True,
                    declared_macros=macro_stub_map,
                )
                for t in self.gen_st
            ]
            valid_gen_st = [t for t in valid_gen_st if _term_vars_in_trace(t)]
            if valid_gen_st:
                role_form.append(["gen-st"] + valid_gen_st)
        if self.facts:
            role_form.append(["facts"] + self.facts)

        # Honest MITRE cpsa4roletran procedural inputs sanitization (per 02_Role_Translations_Manual.md):
        # 1. Every input/output variable must occur in trace.
        # 2. Only structural trace channels (chan) and memory locations (locn) are auto-prepended.
        # 3. No uniq-orig or uniq-gen value may appear in inputs (cpsa4roletran.md).
        # 4. Each input must be a basic value or channel/locn (no compound cat/enc/hash).
        # 5. NEVER silently auto-inject undeclared private keys, shared keys, nonces, or hash preimages:
        #    let MITRE `cpsa4roletran` catch missing ownership/executability defects honestly.
        orig_set = {str(t) for t in (valid_uniq_orig + valid_uniq_gen)}

        valid_inputs: List[Any] = []
        for chan_name in used_channels:
            if chan_name not in valid_inputs:
                valid_inputs.append(chan_name)
        for loc_name in used_locations:
            if loc_name not in valid_inputs and loc_name not in orig_set:
                valid_inputs.append(loc_name)

        def _add_declared_input(candidate: Any) -> None:
            if _is_quoted_tag_literal(candidate):
                return
            if str(candidate) in orig_set:
                return
            if not _is_valid_roletran_input_term(candidate):
                return
            if not _term_vars_in_trace(candidate):
                return
            if candidate not in valid_inputs:
                valid_inputs.append(candidate)

        for input_term in self.inputs:
            normalized_input = normalize_cpsa_term(
                input_term,
                akey_vars=akey_vars,
                name_vars=name_vars,
                declared_vars=declared_vars,
                quote_undeclared=True,
                declared_macros=macro_stub_map,
            )
            _add_declared_input(normalized_input)

        if valid_inputs:
            role_form.append(["inputs"] + valid_inputs)

        input_set = {str(t) for t in valid_inputs}
        if self.outputs:
            valid_outputs: List[Any] = []
            for output_term in self.outputs:
                normalized_output = normalize_cpsa_term(
                    output_term,
                    akey_vars=akey_vars,
                    name_vars=name_vars,
                    declared_vars=declared_vars,
                    quote_undeclared=True,
                    declared_macros=macro_stub_map,
                )
                if str(normalized_output) in input_set:
                    continue
                if not _term_vars_in_trace(normalized_output):
                    continue
                if normalized_output not in valid_outputs:
                    valid_outputs.append(normalized_output)
            if valid_outputs:
                role_form.append(["outputs"] + valid_outputs)

        # Emit `(conf ...)` and `(auth ...)` AFTER `(inputs ...)` / `(outputs ...)` and BEFORE `(comment ...)`
        valid_conf: List[str] = []
        for raw_ch in self.confidential_channels:
            clean_ch = sanitize_cpsa_symbol(raw_ch)
            if (
                clean_ch in trace_tokens
                and var_sorts_map.get(clean_ch) == CPSASortEnum.CHAN.value
                and clean_ch not in valid_conf
            ):
                valid_conf.append(clean_ch)
        if valid_conf:
            role_form.append(["conf"] + valid_conf)

        valid_auth: List[str] = []
        for raw_ch in self.authenticated_channels:
            clean_ch = sanitize_cpsa_symbol(raw_ch)
            if (
                clean_ch in trace_tokens
                and var_sorts_map.get(clean_ch) == CPSASortEnum.CHAN.value
                and clean_ch not in valid_auth
            ):
                valid_auth.append(clean_ch)
        if valid_auth:
            role_form.append(["auth"] + valid_auth)

        clean_comment = sanitize_cpsa_comment_string(self.comment)
        if clean_comment:
            role_form.append(["comment", f'"{clean_comment}"'])

        logger.debug(
            "Serialized defrole '%s': vars=%d, trace=%d, inputs=%d, conf=%s, auth=%s",
            self.role_name,
            len(declared_sanitized),
            len(normalized_events),
            len(valid_inputs),
            valid_conf,
            valid_auth,
        )
        return role_form
