"""Term Normalization, Symbol Sanitization, and Scope Helpers for MITRE CPSA 4.4.9 IR.

Provides the `CPSATerm` annotated type, S-expression symbol sanitization, recursive
term normalization (Equation 10.1 / Table 10.3), implied variable sort inference,
and `cpsa4roletran` key/input validation utilities.
"""

from contextlib import contextmanager
from contextvars import ContextVar
import re
from typing import Annotated, Any, Dict, Iterator, List, Mapping, Optional, Set, Union

from pydantic import AfterValidator, BeforeValidator, ValidationInfo, WithJsonSchema

from rfc_llm.intermediate_representation.algebraic_sorts import CPSASortEnum
from rfc_llm.intermediate_representation.cpsa_grammar import (
    CPSA_ALL_OPERATORS,
    CPSA_ROLE_ONLY_KEYWORDS,
    CPSA_SKELETON_ONLY_KEYWORDS,
    CPSA_TERM_JSON_SCHEMA,
    desugar_term_tree,
    validate_cpsa_term_syntax,
)

__all__ = [
    "CPSATerm",
    "declared_macros_scope",
    "sanitize_cpsa_symbol",
    "sanitize_cpsa_comment_string",
    "extract_term_tokens",
    "normalize_cpsa_term",
]

# Scoped map of `{macro_name: arity}` active only during `CPSAProtocolSpecification` validation
# or an explicit `with declared_macros_scope(...):` block. Standalone `CPSATraceEvent` stays strict.
_ACTIVE_DECLARED_MACROS: ContextVar[Optional[Dict[str, int]]] = ContextVar(
    "_ACTIVE_DECLARED_MACROS",
    default=None,
)


@contextmanager
def declared_macros_scope(macros: Optional[Mapping[str, int]]) -> Iterator[None]:
    """Context manager scoping declared `defmacro` names and arities for CPSATerm validation."""
    normalized: Optional[Dict[str, int]] = (
        {str(k): int(v) for k, v in macros.items()} if macros else None
    )
    token = _ACTIVE_DECLARED_MACROS.set(normalized)
    try:
        yield
    finally:
        _ACTIVE_DECLARED_MACROS.reset(token)


def _resolve_declared_macros(info: Optional[ValidationInfo] = None) -> Optional[Dict[str, int]]:
    """Resolves active declared macros from ContextVar and/or Pydantic `info.context['declared_macros']`."""
    merged: Dict[str, int] = {}
    active = _ACTIVE_DECLARED_MACROS.get()
    if active:
        merged.update(active)
    if info is not None and isinstance(info.context, dict):
        ctx_macros = info.context.get("declared_macros")
        if isinstance(ctx_macros, Mapping):
            for k, v in ctx_macros.items():
                if isinstance(k, str) and isinstance(v, int):
                    merged[k] = v
    return merged or None


def _desugar_cpsa_term_with_info(value: Any, info: ValidationInfo) -> Any:
    return desugar_term_tree(value, declared_macros=_resolve_declared_macros(info))


def _validate_cpsa_term_with_info(value: Any, info: ValidationInfo) -> Any:
    validate_cpsa_term_syntax(
        value,
        algebra="diffie-hellman",
        declared_macros=_resolve_declared_macros(info),
    )
    return value


def _validate_cpsa_term(value: Any, *, declared_macros: Optional[Dict[str, int]] = None) -> Any:
    effective_macros = declared_macros if declared_macros is not None else _ACTIVE_DECLARED_MACROS.get()
    validate_cpsa_term_syntax(
        value,
        algebra="diffie-hellman",
        declared_macros=effective_macros,
    )
    return value


# Strongly-typed CPSA term AST: enforces canonical syntax, algebra compatibility,
# and operator/macro arity while providing an explicit enum/grammar JSON schema to LLMs.
CPSATerm = Annotated[
    Union[str, int, List[Any]],
    BeforeValidator(_desugar_cpsa_term_with_info),
    AfterValidator(_validate_cpsa_term_with_info),
    WithJsonSchema(CPSA_TERM_JSON_SCHEMA),
]


# Forbidden misplaced keys per Pydantic model scope (Tables 10.1 & 10.6)
_FORBIDDEN_IN_ROLE: Set[str] = CPSA_SKELETON_ONLY_KEYWORDS | {"strands", "listeners"}
_FORBIDDEN_IN_SKELETON: Set[str] = CPSA_ROLE_ONLY_KEYWORDS | {"role_name"}
_FORBIDDEN_IN_EVENT: Set[str] = (
    CPSA_ROLE_ONLY_KEYWORDS
    | CPSA_SKELETON_ONLY_KEYWORDS
    | {"vars", "variables", "strands", "listeners", "unique_originating", "non_originating"}
) - {"trace"}
_FORBIDDEN_AT_TOP_LEVEL: Set[str] = (
    CPSA_ROLE_ONLY_KEYWORDS
    | CPSA_SKELETON_ONLY_KEYWORDS
    | {"strands", "listeners"}
) - {"defskeleton"}


def sanitize_cpsa_symbol(symbol: str) -> str:
    """Sanitizes an identifier to conform strictly to CPSA S-expression symbol grammar.

    CPSA allows alphanumeric characters and +-*/<=>!?$:%_&~^.
    Periods (.), spaces, and other punctuation are forbidden in unquoted atoms,
    and unquoted identifiers cannot begin with a digit or signed digit (which
    MITRE CPSA's Scheme lexer rejects with `Bad char after number`).
    """
    if not symbol:
        return "prot"
    sanitized = re.sub(r"[\.\s]+", "-", symbol)
    sanitized = re.sub(r"[^a-zA-Z0-9+\-*/<=>!?$:%_&~^]", "", sanitized)
    sanitized = sanitized.strip("-")
    if not sanitized:
        return "prot"
    if sanitized[0].isdigit() or re.match(r"^[+-]\d", sanitized) or sanitized in ("+", "-"):
        sanitized = f"p_{sanitized}"
    return sanitized


def sanitize_cpsa_comment_string(text: Optional[str]) -> Optional[str]:
    """Sanitizes free-form text for safe emission inside a CPSA Scheme double-quoted string.

    Strips literal escape sequences (`\\r`, `\\n`, `\\t`) and ASCII control characters,
    normalizes escaped quotes (`\\\"`) and raw quotes (`\"`) to `'`, replaces remaining
    backslashes with `/`, collapses whitespace, and returns `None` if empty.
    """
    if text is None:
        return None
    cleaned = re.sub(r"\\[rnt]", " ", str(text))
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", cleaned)
    cleaned = cleaned.replace('\\"', "'").replace("\\", "/").replace('"', "'")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or None


def _quote_cpsa_tag_literal(val: str) -> str:
    """Formats an undeclared constant atom or number as a quoted CPSA 4.4.9 tag literal."""
    inner = val.strip()
    if len(inner) >= 2 and inner.startswith('"') and inner.endswith('"'):
        inner = inner[1:-1]
    inner = re.sub(r"\\[rnt]", " ", inner)
    inner = re.sub(r"[\x00-\x1f\x7f]+", " ", inner)
    inner = inner.replace('\\"', "'").replace("\\", "/").replace('"', "'")
    inner = re.sub(r"\s+", " ", inner).strip()
    return f'"{inner}"'


def _is_quoted_tag_literal(term: Any) -> bool:
    """Returns True if `term` is a quoted CPSA string tag literal (`\"...\"`)."""
    return isinstance(term, str) and len(term) >= 2 and term.startswith('"') and term.endswith('"')


def _collect_implied_variable_sorts(
    term: Any,
    implied_sorts: Dict[str, str],
    akey_vars: Set[str],
    name_vars: Set[str],
    declared_macros: Optional[Dict[str, int]] = None,
) -> None:
    """Infers mandatory CPSA 4.4.9 variable sorts from operator positions (e.g. `ltk`/`pubk`/`privk` -> `name`)."""
    effective_macros = declared_macros if declared_macros is not None else _ACTIVE_DECLARED_MACROS.get()
    desugared = desugar_term_tree(term, declared_macros=effective_macros)
    if not isinstance(desugared, list) or not desugared:
        return
    op = desugared[0]
    if op in ("ltk", "bltk") and len(desugared) == 3:
        for arg in desugared[1:]:
            if isinstance(arg, str) and not _is_quoted_tag_literal(arg) and arg not in CPSA_ALL_OPERATORS:
                implied_sorts.setdefault(arg, CPSASortEnum.NAME.value)
    elif op in ("pubk", "privk"):
        if len(desugared) == 2:
            arg = desugared[1]
            if (
                isinstance(arg, str)
                and not _is_quoted_tag_literal(arg)
                and arg not in akey_vars
                and arg not in CPSA_ALL_OPERATORS
            ):
                implied_sorts.setdefault(arg, CPSASortEnum.NAME.value)
        elif len(desugared) == 3:
            a1, a2 = desugared[1], desugared[2]
            if isinstance(a1, str) and isinstance(a2, str):
                if a1 in name_vars and a2 not in name_vars:
                    pass
                elif not _is_quoted_tag_literal(a2) and a2 not in CPSA_ALL_OPERATORS:
                    implied_sorts.setdefault(a2, CPSASortEnum.NAME.value)
    elif op == "invk" and len(desugared) == 2:
        arg = desugared[1]
        if isinstance(arg, str) and not _is_quoted_tag_literal(arg) and arg not in CPSA_ALL_OPERATORS:
            implied_sorts.setdefault(arg, CPSASortEnum.AKEY.value)
    elif op == "enc" and len(desugared) >= 2:
        key_arg = desugared[-1]
        if isinstance(key_arg, str) and not _is_quoted_tag_literal(key_arg) and key_arg not in CPSA_ALL_OPERATORS:
            implied_sorts.setdefault(key_arg, CPSASortEnum.SKEY.value)

    for sub in desugared[1:]:
        _collect_implied_variable_sorts(
            sub,
            implied_sorts,
            akey_vars,
            name_vars,
            declared_macros=effective_macros,
        )


def _invert_cpsa_key(key_term: Any, akey_vars: Set[str]) -> Any:
    """Returns the inverse key term required to decrypt/verify `(enc ... key_term)` in `cpsa4roletran`."""
    if isinstance(key_term, list) and key_term:
        op = key_term[0]
        if op == "pubk":
            return ["privk"] + key_term[1:]
        if op == "privk":
            return ["pubk"] + key_term[1:]
        if op == "invk" and len(key_term) == 2:
            return key_term[1]
        return key_term
    if isinstance(key_term, str) and key_term in akey_vars:
        return ["invk", key_term]
    return key_term


def extract_term_tokens(item: Any, token_set: Set[str]) -> None:
    """Recursively extracts all string tokens from an S-expression tree."""
    if isinstance(item, str):
        token_set.add(item)
    elif isinstance(item, (list, tuple)):
        for subitem in item:
            extract_term_tokens(subitem, token_set)
    elif isinstance(item, dict):
        for subitem in item.values():
            extract_term_tokens(subitem, token_set)


def normalize_cpsa_term(
    term: Any,
    akey_vars: Optional[Set[str]] = None,
    name_vars: Optional[Set[str]] = None,
    declared_vars: Optional[Set[str]] = None,
    quote_undeclared: bool = False,
    declared_macros: Optional[Dict[str, int]] = None,
) -> Any:
    """Recursively validates and normalizes message terms into valid CPSA 4.4.9 forms.

    Handles:
    1. Unwrapping (pubk k) -> k and (privk k) -> (invk k) when k has sort 'akey'.
    2. Repairing reversed 2-arg (pubk name tag) -> (pubk "tag" name) and quoting 2-arg tags per Table 10.3.
    3. Expanding bare 'gen' or 'one' in DH expressions to ['gen'] / ['one'] when not declared as variables.
    4. Auto-quoting undeclared constant atoms/numbers as CPSA string tag literals when `quote_undeclared=True`.
    """
    effective_macros = declared_macros if declared_macros is not None else _ACTIVE_DECLARED_MACROS.get()
    desugared = desugar_term_tree(term, declared_macros=effective_macros)
    if isinstance(desugared, list):
        if not desugared:
            return desugared
        normalized_list = list(desugared)
        operator = normalized_list[0]

        # 1. 1-argument pubk/privk applied to an 'akey' variable instead of 'name'
        if (
            akey_vars
            and len(normalized_list) == 2
            and isinstance(normalized_list[1], str)
            and (normalized_list[1] in akey_vars or sanitize_cpsa_symbol(normalized_list[1]) in akey_vars)
        ):
            clean_k = sanitize_cpsa_symbol(normalized_list[1]) if quote_undeclared else normalized_list[1]
            if operator == "pubk":
                return clean_k
            if operator == "privk":
                return ["invk", clean_k]

        # 2. 2-argument pubk/privk: Table 10.3 requires (pubk string_tag name_id)
        if (
            operator in ("pubk", "privk")
            and len(normalized_list) == 3
            and isinstance(normalized_list[1], str)
            and isinstance(normalized_list[2], str)
        ):
            first_arg, second_arg = normalized_list[1], normalized_list[2]
            if name_vars and (first_arg in name_vars or sanitize_cpsa_symbol(first_arg) in name_vars) and second_arg not in name_vars:
                tag_str = _quote_cpsa_tag_literal(second_arg)
                clean_name = sanitize_cpsa_symbol(first_arg) if quote_undeclared else first_arg
                return [operator, tag_str, clean_name]
            tag_str = _quote_cpsa_tag_literal(first_arg)
            clean_name = sanitize_cpsa_symbol(second_arg) if quote_undeclared else second_arg
            return [operator, tag_str, clean_name]

        # 3. Bare 'gen' or 'one' inside Diffie-Hellman operators (exp, mul, rec)
        if operator in ("exp", "mul", "rec"):
            for idx in range(1, len(normalized_list)):
                arg = normalized_list[idx]
                if arg == "gen" and (not declared_vars or "gen" not in declared_vars):
                    normalized_list[idx] = ["gen"]
                elif arg == "one" and (not declared_vars or "one" not in declared_vars):
                    normalized_list[idx] = ["one"]

        return [normalized_list[0]] + [
            normalize_cpsa_term(
                subterm,
                akey_vars=akey_vars,
                name_vars=name_vars,
                declared_vars=declared_vars,
                quote_undeclared=quote_undeclared,
                declared_macros=effective_macros,
            )
            for subterm in normalized_list[1:]
        ]

    if isinstance(desugared, str):
        if _is_quoted_tag_literal(desugared):
            return _quote_cpsa_tag_literal(desugared)
        if quote_undeclared and declared_vars is not None:
            clean_sym = sanitize_cpsa_symbol(desugared)
            if desugared in declared_vars or clean_sym in declared_vars:
                return clean_sym
            if desugared in ("gen", "one"):
                return desugared
            return _quote_cpsa_tag_literal(desugared)
    return desugared


def _validate_no_mesg_encryption_key(term: Any, mesg_vars: Set[str], path: str) -> None:
    """Enforces MITRE CPSA 4.4.9 Equation 10.1: encryption keys in (enc ...) cannot be variables of sort 'mesg'."""
    if not mesg_vars or not isinstance(term, list) or not term:
        return
    operator = term[0]
    if operator == "enc" and len(term) >= 2:
        key_term = term[-1]
        if isinstance(key_term, str) and key_term in mesg_vars:
            raise ValueError(
                f"Variable '{key_term}' of sort 'mesg' at '{path}' cannot be used as an encryption key in (enc ...) "
                "per MITRE CPSA 4.4.9 Equation 10.1 (sort 'mesg' lacks a well-defined key inverse). "
                "Declare the key with sort 'skey' or 'akey'."
            )
    for idx, subterm in enumerate(term[1:], 1):
        _validate_no_mesg_encryption_key(subterm, mesg_vars, f"{path}[{idx}]")


def _is_valid_roletran_input_term(term: Any) -> bool:
    """Checks whether a term is a basic value or channel allowed in cpsa4roletran (inputs ...)."""
    if isinstance(term, str):
        return True
    if isinstance(term, list) and term:
        op = term[0]
        if op in ("pubk", "privk", "invk"):
            return len(term) == 2
        if op in ("ltk", "bltk"):
            return len(term) == 3
    return False
