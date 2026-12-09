"""Role-Level Pydantic Models for MITRE CPSA 4.4.9 Protocols.

Defines variable declarations (`CPSAVariableDeclaration`), trace events
(`CPSATraceEvent`), and protocol participant roles (`CPSAProtocolRole`) with
deterministic `cpsa4roletran` input synthesis and Equation 10.1 enforcement.
"""

from typing import Any, Dict, List, Optional, Set

from pydantic import BaseModel, Field, field_validator, model_validator

from rfc_llm.intermediate_representation.algebraic_sorts import (
    CPSA_ALL_VARIABLE_SORTS,
    CPSA_LOGIC_ONLY_SORTS,
    CPSASortEnum,
)
from rfc_llm.intermediate_representation.cpsa_grammar import (
    CPSA_ALL_OPERATORS,
    CPSA_KEY_CONSTRUCTOR_OPERATORS,
    CPSATraceAction,
)
from rfc_llm.intermediate_representation.term_normalizer import (
    CPSATerm,
    _FORBIDDEN_IN_EVENT,
    _FORBIDDEN_IN_ROLE,
    _collect_implied_variable_sorts,
    _invert_cpsa_key,
    _is_quoted_tag_literal,
    _is_valid_roletran_input_term,
    _validate_no_mesg_encryption_key,
    extract_term_tokens,
    normalize_cpsa_term,
    sanitize_cpsa_comment_string,
    sanitize_cpsa_symbol,
)

__all__ = [
    "CPSAVariableDeclaration",
    "CPSATraceEvent",
    "CPSAProtocolRole",
]


class CPSAVariableDeclaration(BaseModel):
    """Declaration of a typed variable in a role or skeleton (Tables 10.2 & 10.4)."""

    name: str = Field(..., description="Semantic alphanumeric identifier (e.g. client_random, server_identity)")
    sort: CPSASortEnum = Field(..., description="Declared CPSA message algebra sort")
    description: Optional[str] = Field(
        default=None,
        description="Detailed explanation of what this variable represents in the RFC",
    )
    rfc_field: Optional[str] = Field(
        default=None,
        description="Exact RFC field name or section mapping (e.g. ClientHello.random)",
    )

    @field_validator("sort")
    @classmethod
    def validate_variable_sort_scope(cls, sort_val: CPSASortEnum) -> CPSASortEnum:
        """Forbids first-order logic sorts (strd, indx, fact) in role/skeleton (vars ...) declarations."""
        if sort_val.value in CPSA_LOGIC_ONLY_SORTS:
            raise ValueError(
                f"Sort '{sort_val.value}' is a first-order logic sort (Table 7.1) restricted to defrule/defgoal "
                f"quantifiers and is forbidden in role or skeleton (vars ...) declarations (Tables 10.2 & 10.4). "
                f"Valid variable sorts: {sorted(list(CPSA_ALL_VARIABLE_SORTS))}"
            )
        return sort_val

    def to_cpsa_json(self) -> List[str]:
        return [sanitize_cpsa_symbol(self.name), self.sort.value]


class CPSATraceEvent(BaseModel):
    """A directional communication or state event over an optional channel or location (Table 10.1)."""

    direction: CPSATraceAction = Field(..., description="Trace event action: send, recv, load, stor")
    channel: Optional[str] = Field(default="ch", description="Channel variable identifier for send/recv")
    location: Optional[str] = Field(default=None, description="Memory location variable for stateful load/stor events")
    message_term: CPSATerm = Field(
        ...,
        description="Term payload: atom string, integer, or nested operator tree conforming strictly to CPSA 4.4.9 grammar",
    )
    description: Optional[str] = Field(
        default=None,
        description="Semantic description of the message event (e.g. Client sends ClientHello)",
    )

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

    role_name: str = Field(..., description="Identifier for the participant role")
    description: Optional[str] = Field(
        default=None,
        description="Detailed explanation of the principal's role in the protocol",
    )
    variables: List[CPSAVariableDeclaration] = Field(..., description="Variables declared within the role scope")
    trace: List[CPSATraceEvent] = Field(..., description="Ordered sequence of message events")
    inputs: List[CPSATerm] = Field(
        default_factory=list,
        description="Input parameters required for execution (channels, pre-shared keys, initial parameters)",
    )
    outputs: List[CPSATerm] = Field(
        default_factory=list,
        description="Return parameters yielded upon successful execution",
    )
    unique_originating: List[CPSATerm] = Field(
        default_factory=list,
        description="Terms originating uniquely in this role (uniq-orig)",
    )
    unique_generated: List[CPSATerm] = Field(
        default_factory=list,
        description="Terms generated uniquely in this role (uniq-gen)",
    )
    non_originating: List[CPSATerm] = Field(
        default_factory=list,
        description="Keys assumed never compromised/originating in this role (non-orig)",
    )
    pen_non_originating: List[CPSATerm] = Field(
        default_factory=list,
        description="Penetrator non-originating terms (pen-non-orig)",
    )
    confidential_channels: List[str] = Field(
        default_factory=list,
        description="Channels declared confidential (conf)",
    )
    authenticated_channels: List[str] = Field(
        default_factory=list,
        description="Channels declared authenticated (auth)",
    )
    gen_st: List[CPSATerm] = Field(
        default_factory=list,
        description="Stored state values with authenticity property (gen-st, Table 10.6)",
    )
    facts: List[List[Any]] = Field(
        default_factory=list,
        description="User-defined logical facts asserted by this role",
    )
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
        return self

    def get_sanitized_var_sorts(self) -> Dict[str, str]:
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
        for event in self.trace:
            _collect_implied_variable_sorts(event.message_term, implied_sorts, akey_vars, name_vars)
        for term in (
            self.unique_originating
            + self.unique_generated
            + self.non_originating
            + self.pen_non_originating
            + self.inputs
            + self.outputs
            + self.gen_st
        ):
            _collect_implied_variable_sorts(term, implied_sorts, akey_vars, name_vars)
        for fact in self.facts:
            for ft in fact[1:] if isinstance(fact, list) and len(fact) > 1 else []:
                _collect_implied_variable_sorts(ft, implied_sorts, akey_vars, name_vars)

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

    def to_cpsa_json(self) -> List[Any]:
        var_sorts_map = self.get_sanitized_var_sorts()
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
        } | CPSA_ALL_OPERATORS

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
            normalize_cpsa_term(t, akey_vars=akey_vars, name_vars=name_vars, declared_vars=declared_vars, quote_undeclared=True)
            for t in self.unique_generated
        ]
        for raw_term in self.unique_originating:
            term = normalize_cpsa_term(
                raw_term, akey_vars=akey_vars, name_vars=name_vars, declared_vars=declared_vars, quote_undeclared=True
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
            normalize_cpsa_term(t, akey_vars=akey_vars, name_vars=name_vars, declared_vars=declared_vars, quote_undeclared=True)
            for t in self.non_originating
        ]
        valid_non_orig = [t for t in normalized_non_orig if _term_vars_in_trace(t)]
        if valid_non_orig:
            role_form.append(["non-orig"] + valid_non_orig)

        normalized_pen_non_orig = [
            normalize_cpsa_term(t, akey_vars=akey_vars, name_vars=name_vars, declared_vars=declared_vars, quote_undeclared=True)
            for t in self.pen_non_originating
        ]
        valid_pen_non_orig = [t for t in normalized_pen_non_orig if _term_vars_in_trace(t)]
        if valid_pen_non_orig:
            role_form.append(["pen-non-orig"] + valid_pen_non_orig)

        if self.confidential_channels:
            role_form.append(["conf"] + [sanitize_cpsa_symbol(c) for c in self.confidential_channels])
        if self.authenticated_channels:
            role_form.append(["auth"] + [sanitize_cpsa_symbol(c) for c in self.authenticated_channels])
        if self.gen_st:
            valid_gen_st = [
                normalize_cpsa_term(t, akey_vars=akey_vars, name_vars=name_vars, declared_vars=declared_vars, quote_undeclared=True)
                for t in self.gen_st
            ]
            valid_gen_st = [t for t in valid_gen_st if _term_vars_in_trace(t)]
            if valid_gen_st:
                role_form.append(["gen-st"] + valid_gen_st)
        if self.facts:
            role_form.append(["facts"] + self.facts)

        # Deterministic cpsa4roletran procedural inputs synthesis:
        # 1. Every input/output variable must occur in trace.
        # 2. All trace channels and locations must be included in inputs.
        # 3. No uniq-orig or uniq-gen value may appear in inputs (cpsa4roletran.md).
        # 4. Each input must be a basic value or channel/locn (no compound cat/enc/hash).
        # 5. Any variable or key constructor needed before being bound by recv/load must be in inputs.
        orig_set = {str(t) for t in (valid_uniq_orig + valid_uniq_gen)}
        non_orig_set = {str(t) for t in (valid_non_orig + valid_pen_non_orig)}

        valid_inputs: List[Any] = []
        known_vars: Set[str] = {
            t for t in (valid_uniq_orig + valid_uniq_gen) if isinstance(t, str)
        } | set(used_channels) | set(used_locations)

        for chan_name in used_channels:
            if chan_name not in valid_inputs:
                valid_inputs.append(chan_name)
        for loc_name in used_locations:
            if loc_name not in valid_inputs and loc_name not in orig_set:
                valid_inputs.append(loc_name)

        def _add_required_input(candidate: Any) -> None:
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
            if isinstance(candidate, str):
                known_vars.add(candidate)

        for input_term in self.inputs:
            normalized_input = normalize_cpsa_term(
                input_term,
                akey_vars=akey_vars,
                name_vars=name_vars,
                declared_vars=declared_vars,
                quote_undeclared=True,
            )
            _add_required_input(normalized_input)

        def _require_buildable(term: Any) -> None:
            if isinstance(term, str):
                if not _is_quoted_tag_literal(term) and term in declared_sanitized and term not in known_vars:
                    _add_required_input(term)
            elif isinstance(term, list) and term:
                op = term[0]
                if op in CPSA_KEY_CONSTRUCTOR_OPERATORS:
                    _add_required_input(term)
                else:
                    for sub in term[1:]:
                        _require_buildable(sub)

        def _process_recv_term(term: Any) -> None:
            if isinstance(term, str):
                if not _is_quoted_tag_literal(term) and term in declared_sanitized:
                    known_vars.add(term)
            elif isinstance(term, list) and term:
                op = term[0]
                if op == "cat":
                    for sub in term[1:]:
                        _process_recv_term(sub)
                elif op == "enc" and len(term) >= 2:
                    key_term = term[-1]
                    dec_key = _invert_cpsa_key(key_term, akey_vars)
                    payload_tokens: Set[str] = set()
                    for p in term[1:-1]:
                        extract_term_tokens(p, payload_tokens)
                    payload_vars = {
                        t
                        for t in (payload_tokens - reserved_operators)
                        if not _is_quoted_tag_literal(t) and t in declared_sanitized
                    }
                    has_unbound_payload = bool(payload_vars - known_vars)
                    if _is_valid_roletran_input_term(dec_key):
                        is_unprovided_invk = isinstance(dec_key, list) and dec_key and dec_key[0] == "invk"
                        is_peer_secret_key = (
                            isinstance(dec_key, list)
                            and dec_key
                            and dec_key[0] in ("privk", "invk")
                            and str(dec_key) in non_orig_set
                            and not has_unbound_payload
                        )
                        if not is_peer_secret_key and not is_unprovided_invk:
                            if isinstance(dec_key, str):
                                if dec_key not in known_vars:
                                    _add_required_input(dec_key)
                            else:
                                _add_required_input(dec_key)
                    else:
                        _require_buildable(dec_key)
                    for p in term[1:-1]:
                        _process_recv_term(p)
                elif op in CPSA_KEY_CONSTRUCTOR_OPERATORS:
                    _add_required_input(term)
                else:
                    for sub in term[1:]:
                        _require_buildable(sub)

        for event_sexpr in normalized_events:
            if len(event_sexpr) < 2:
                continue
            ev_dir = event_sexpr[0]
            ev_msg = event_sexpr[-1]
            if ev_dir in ("send", "stor"):
                _require_buildable(ev_msg)
            elif ev_dir in ("recv", "load"):
                _process_recv_term(ev_msg)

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
                )
                if str(normalized_output) in input_set:
                    continue
                if not _term_vars_in_trace(normalized_output):
                    continue
                if normalized_output not in valid_outputs:
                    valid_outputs.append(normalized_output)
            if valid_outputs:
                role_form.append(["outputs"] + valid_outputs)

        clean_comment = sanitize_cpsa_comment_string(self.comment)
        if clean_comment:
            role_form.append(["comment", f'"{clean_comment}"'])

        return role_form
