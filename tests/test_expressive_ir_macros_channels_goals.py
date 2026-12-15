"""Comprehensive tests for expressive MITRE CPSA 4.4.9 IR extensions:

- `CPSAMacroDefinition` (`defmacro`): chaining, scoping, reserved/duplicate/cycle/algebra/arity/Eq.10.1 checks
- `confidential_channels` (`conf`) & `authenticated_channels` (`auth`) on roles & skeletons + live compilation
- `CPSASpecSecurityGoal` + `execute_mitre_goal_verification(..., spec_security_goals=...)` for all 7 goal kinds,
  `raw_defgoal_sexpr` validation + fallback, and `(defmacro ...)` preservation in `<stem>_goals.scm`
- `crypto_regression_guard` anti-weakening checks across macro refactors and `conf`/`auth` channels
- Prompt sanity checks for `03_protocol_extraction.md`, `04_schema_self_correction.md`,
  `06_compiler_repair.md`, and `08_rfc_style_distiller.md`
"""

from __future__ import annotations

import copy
import logging
import re
from pathlib import Path
from typing import Any, Dict, Iterator

import pytest
from pydantic import ValidationError

from rfc_llm.code_generation.cpsa_scheme_emitter import emit_cpsa_scheme
from rfc_llm.intermediate_representation.algebraic_sorts import CPSASortEnum
from rfc_llm.intermediate_representation.protocol_syntax_tree import (
    CPSAMacroDefinition,
    CPSAProtocolRole,
    CPSAProtocolSpecification,
    CPSAPreskeleton,
    CPSASpecSecurityGoal,
    CPSAStrandInstance,
    CPSATraceEvent,
    CPSAVariableDeclaration,
)
from rfc_llm.prompt_loader import (
    PROMPT_COMPILER_REPAIR,
    PROMPT_PROTOCOL_EXTRACTION,
    PROMPT_RFC_STYLE_DISTILLER,
    PROMPT_SCHEMA_SELF_CORRECTION,
    load_prompt,
)
from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.verification_engine.crypto_regression_guard import (
    audit_repair_crypto_regression,
)
from rfc_llm.verification_engine.mitre_build_orchestrator import execute_mitre_make_build
from rfc_llm.verification_engine.mitre_goal_verifier import (
    execute_mitre_goal_verification,
    generate_mitre_goals_scm,
)
from rfc_llm.verification_engine.mitre_toolchain_extras import (
    expand_cpsa_macros,
    extract_shape_analysis_sentences,
)
from rfc_llm.verification_engine.roletran_executability_gate import verify_role_executability

_MITRE_BINARIES_AVAILABLE = all(
    bin_path.exists()
    for bin_path in (
        SYSTEM_CONFIG.CPSA4_BIN,
        SYSTEM_CONFIG.CPSA4JSON_BIN,
        SYSTEM_CONFIG.CPSA4ROLETRAN_BIN,
        SYSTEM_CONFIG.CPSA4SHAPES_BIN,
        SYSTEM_CONFIG.CPSA4INIT_BIN,
        SYSTEM_CONFIG.CPSA4PP_BIN,
        SYSTEM_CONFIG.CPSA4DIFF_BIN,
        SYSTEM_CONFIG.CPSA4PROT_BIN,
        SYSTEM_CONFIG.CPSA4SAS_BIN,
        SYSTEM_CONFIG.CPSA4GOALSAT_BIN,
    )
)


@pytest.fixture
def capture_rfc_llm_logs(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    """Enables propagation on `rfc_llm` logger temporarily so `caplog` captures all subsystem logs."""
    root_logger = logging.getLogger("rfc_llm")
    prev_propagate = root_logger.propagate
    prev_level = root_logger.level
    root_logger.propagate = True
    root_logger.setLevel(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="rfc_llm")
    try:
        yield caplog
    finally:
        root_logger.propagate = prev_propagate
        root_logger.setLevel(prev_level)


def _base_macro_channel_dict() -> Dict[str, Any]:
    """Builds a valid protocol dict combining chained macros and conf/auth channels."""
    return {
        "protocol_name": "tls_macro_exchange",
        "message_algebra": "basic",
        "herald_comment": "TLS Macro Exchange Suite",
        "macros": [
            {
                "name": "derived_key",
                "params": ["a", "b", "n"],
                "body": ["hash", '"KDF_V1"', "a", "b", "n", ["ltk", "a", "b"]],
                "rfc_field": "Section 4.1",
            },
            {
                "name": "protected_payload",
                "params": ["a", "b", "n", "secret"],
                "body": ["enc", '"PAYLOAD"', "secret", ["derived_key", "a", "b", "n"]],
                "rfc_field": "Section 4.2",
            },
        ],
        "roles": [
            {
                "role_name": "client",
                "variables": [
                    {"name": "tls_ch", "sort": "chan"},
                    {"name": "a", "sort": "name"},
                    {"name": "b", "sort": "name"},
                    {"name": "n", "sort": "text"},
                    {"name": "secret", "sort": "text"},
                ],
                "trace": [
                    {"direction": "send", "channel": "tls_ch", "message_term": ["cat", '"HELLO"', "a", "b", "n"]},
                    {
                        "direction": "recv",
                        "channel": "tls_ch",
                        "message_term": ["protected_payload", "a", "b", "n", "secret"],
                    },
                ],
                "inputs": ["tls_ch", "a", "b", ["ltk", "a", "b"]],
                "outputs": ["secret"],
                "unique_originating": ["n"],
                "confidential_channels": ["tls_ch"],
                "authenticated_channels": ["tls_ch"],
                "comment": "Client over server-authenticated TLS",
            },
            {
                "role_name": "server",
                "variables": [
                    {"name": "tls_ch", "sort": "chan"},
                    {"name": "a", "sort": "name"},
                    {"name": "b", "sort": "name"},
                    {"name": "n", "sort": "text"},
                    {"name": "secret", "sort": "text"},
                ],
                "trace": [
                    {"direction": "recv", "channel": "tls_ch", "message_term": ["cat", '"HELLO"', "a", "b", "n"]},
                    {
                        "direction": "send",
                        "channel": "tls_ch",
                        "message_term": ["protected_payload", "a", "b", "n", "secret"],
                    },
                ],
                "inputs": ["tls_ch", "a", "b", ["ltk", "a", "b"]],
                "unique_originating": ["secret"],
                "confidential_channels": ["tls_ch"],
                "authenticated_channels": ["tls_ch"],
                "comment": "Server over server-authenticated TLS",
            },
        ],
        "primary_secrecy_goals": ["secret"],
        "skeletons": [
            {
                "protocol_name": "tls_macro_exchange",
                "variables": [
                    {"name": "tls_ch", "sort": "chan"},
                    {"name": "a", "sort": "name"},
                    {"name": "b", "sort": "name"},
                    {"name": "n", "sort": "text"},
                    {"name": "secret", "sort": "text"},
                ],
                "strands": [
                    {
                        "role_name": "client",
                        "variable_bindings": {
                            "tls_ch": "tls_ch",
                            "a": "a",
                            "b": "b",
                            "n": "n",
                            "secret": "secret",
                        },
                    }
                ],
                "non_originating": [["ltk", "a", "b"]],
                "confidential_channels": ["tls_ch"],
                "authenticated_channels": ["tls_ch"],
                "comment": "Client POV",
            },
            {
                "protocol_name": "tls_macro_exchange",
                "variables": [
                    {"name": "tls_ch", "sort": "chan"},
                    {"name": "a", "sort": "name"},
                    {"name": "b", "sort": "name"},
                    {"name": "n", "sort": "text"},
                    {"name": "secret", "sort": "text"},
                ],
                "strands": [
                    {
                        "role_name": "client",
                        "variable_bindings": {
                            "tls_ch": "tls_ch",
                            "a": "a",
                            "b": "b",
                            "n": "n",
                            "secret": "secret",
                        },
                    }
                ],
                "listeners": ["secret"],
                "non_originating": [["ltk", "a", "b"]],
                "confidential_channels": ["tls_ch"],
                "authenticated_channels": ["tls_ch"],
                "comment": "Secret confidentiality",
            },
        ],
    }


# ---------------------------------------------------------------------------
# 1. CPSAMacroDefinition validation, scoping, chaining, cycles, algebra, Eq. 10.1
# ---------------------------------------------------------------------------


def test_macro_chained_valid_expansion_and_payload_ordering() -> None:
    spec = CPSAProtocolSpecification.model_validate(_base_macro_channel_dict())
    assert len(spec.macros) == 2

    expanded = spec.expand_term_macros(["protected_payload", "a", "b", "n", "secret"])
    assert expanded == [
        "enc",
        '"PAYLOAD"',
        "secret",
        ["hash", '"KDF_V1"', "a", "b", "n", ["ltk", "a", "b"]],
    ]

    payload = spec.to_cpsa_json_payload()
    heads = [form[0] for form in payload]
    assert heads[0] == "herald"
    assert heads[1] == "defmacro"
    assert heads[2] == "defmacro"
    assert heads[3] == "defprotocol"
    assert heads[4] == "defskeleton"
    assert payload[1][1] == ["derived_key", "a", "b", "n"]
    assert payload[2][1] == ["protected_payload", "a", "b", "n", "secret"]


@pytest.mark.parametrize("bad_name", ["enc", "hash", "defprotocol", "defrole", "forall", "non", "1bad", ""])
def test_macro_reserved_or_invalid_name_rejected(bad_name: str) -> None:
    with pytest.raises(ValidationError):
        CPSAMacroDefinition(name=bad_name, params=["x"], body=["hash", "x"])


def test_macro_duplicate_and_reserved_params_rejected() -> None:
    with pytest.raises(ValidationError, match="Duplicate parameter"):
        CPSAMacroDefinition(name="my_kdf", params=["x", "x"], body=["hash", "x"])

    with pytest.raises(ValidationError, match="collides with a built-in CPSA operator"):
        CPSAMacroDefinition(name="my_kdf", params=["enc", "x"], body=["hash", "x"])


def test_macro_cycle_detection_direct_and_mutual() -> None:
    # Direct self-recursion: a -> a
    d_self = _base_macro_channel_dict()
    d_self["macros"] = [
        {"name": "loop_m", "params": ["x"], "body": ["hash", ["loop_m", "x"]]},
    ]
    d_self["roles"][0]["trace"][1]["message_term"] = ["loop_m", "secret"]
    d_self["roles"][1]["trace"][1]["message_term"] = ["loop_m", "secret"]
    with pytest.raises(ValidationError, match="Cyclic macro definition"):
        CPSAProtocolSpecification.model_validate(d_self)

    # Mutual recursion: m1 -> m2 -> m1
    d_mut = _base_macro_channel_dict()
    d_mut["macros"] = [
        {"name": "m1", "params": ["x"], "body": ["m2", "x"]},
        {"name": "m2", "params": ["x"], "body": ["m1", "x"]},
    ]
    d_mut["roles"][0]["trace"][1]["message_term"] = ["m1", "secret"]
    d_mut["roles"][1]["trace"][1]["message_term"] = ["m1", "secret"]
    with pytest.raises(ValidationError, match="Cyclic macro definition"):
        CPSAProtocolSpecification.model_validate(d_mut)


def test_macro_dh_operator_under_basic_algebra_rejected() -> None:
    d = _base_macro_channel_dict()
    d["message_algebra"] = "basic"
    d["macros"] = [
        {"name": "dh_pub", "params": ["x"], "body": ["exp", ["gen"], "x"]},
    ]
    d["roles"][0]["trace"][1]["message_term"] = ["dh_pub", "secret"]
    d["roles"][1]["trace"][1]["message_term"] = ["dh_pub", "secret"]
    with pytest.raises(ValidationError, match="Diffie-Hellman operator 'exp'"):
        CPSAProtocolSpecification.model_validate(d)


def test_macro_equation_10_1_mesg_encryption_key_rejected() -> None:
    d = {
        "protocol_name": "eq10_macro_violation",
        "message_algebra": "basic",
        "macros": [
            {"name": "sym_wrap", "params": ["m", "k"], "body": ["enc", "m", "k"]},
        ],
        "roles": [
            {
                "role_name": "alice",
                "variables": [
                    {"name": "ch", "sort": "chan"},
                    {"name": "m", "sort": "text"},
                    {"name": "bad_k", "sort": "mesg"},
                ],
                "trace": [
                    {"direction": "recv", "channel": "ch", "message_term": "bad_k"},
                    {"direction": "send", "channel": "ch", "message_term": ["sym_wrap", "m", "bad_k"]},
                ],
                "inputs": ["ch"],
                "unique_originating": ["m"],
            }
        ],
    }
    with pytest.raises(ValidationError, match="Equation 10.1"):
        CPSAProtocolSpecification.model_validate(d)


def test_macro_wrong_arity_rejected_and_standalone_event_stays_strict() -> None:
    d = _base_macro_channel_dict()
    # derived_key expects 3 args, pass only 2
    d["roles"][0]["trace"][1]["message_term"] = ["derived_key", "a", "b"]
    with pytest.raises(ValidationError, match="expects exactly 3 arguments"):
        CPSAProtocolSpecification.model_validate(d)

    # Confirm valid spec validation does NOT leak macro names into standalone CPSATraceEvent
    _ = CPSAProtocolSpecification.model_validate(_base_macro_channel_dict())
    with pytest.raises(ValidationError, match="Unknown operator keyword 'derived_key'"):
        CPSATraceEvent(direction="send", channel="ch", message_term=["derived_key", "a", "b", "n"])


# ---------------------------------------------------------------------------
# 2. confidential_channels (`conf`) & authenticated_channels (`auth`)
# ---------------------------------------------------------------------------


def test_conf_auth_non_chan_sort_rejected_and_emission_order_valid() -> None:
    # Role with non-chan sort in confidential_channels rejected
    with pytest.raises(ValidationError, match="require sort 'chan'"):
        CPSAProtocolRole(
            role_name="client",
            variables=[
                CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                CPSAVariableDeclaration(name="bad_ch", sort=CPSASortEnum.TEXT),
            ],
            trace=[CPSATraceEvent(direction="send", channel="ch", message_term="bad_ch")],
            confidential_channels=["bad_ch"],
        )

    # Skeleton with non-chan sort in authenticated_channels rejected
    with pytest.raises(ValidationError, match="require sort 'chan'"):
        CPSAPreskeleton(
            protocol_name="p",
            variables=[CPSAVariableDeclaration(name="not_a_chan", sort=CPSASortEnum.SKEY)],
            strands=[CPSAStrandInstance(role_name="client")],
            authenticated_channels=["not_a_chan"],
        )

    # Skeleton with completely undeclared channel rejected by specification validator
    d_bad_skel_ch = _base_macro_channel_dict()
    d_bad_skel_ch["skeletons"][0]["confidential_channels"] = ["ghost_chan"]
    with pytest.raises(ValidationError, match="not declared with sort 'chan'"):
        CPSAProtocolSpecification.model_validate(d_bad_skel_ch)

    # Valid spec emits (conf ...) and (auth ...) AFTER (inputs)/(outputs) and BEFORE (comment)
    spec = CPSAProtocolSpecification.model_validate(_base_macro_channel_dict())
    payload = spec.to_cpsa_json_payload()
    defproto = next(f for f in payload if f[0] == "defprotocol")
    client_role = next(f for f in defproto[3:] if isinstance(f, list) and f[0] == "defrole" and f[1] == "client")
    role_clause_heads = [c[0] for c in client_role[2:] if isinstance(c, list)]
    assert "inputs" in role_clause_heads
    assert "outputs" in role_clause_heads
    assert "conf" in role_clause_heads
    assert "auth" in role_clause_heads
    assert "comment" in role_clause_heads
    assert role_clause_heads.index("outputs") < role_clause_heads.index("conf")
    assert role_clause_heads.index("conf") < role_clause_heads.index("auth")
    assert role_clause_heads.index("auth") < role_clause_heads.index("comment")

    skel_form = next(f for f in payload if f[0] == "defskeleton")
    skel_clause_heads = [c[0] for c in skel_form[2:] if isinstance(c, list)]
    assert skel_clause_heads.index("defstrandmax") < skel_clause_heads.index("conf")
    assert skel_clause_heads.index("conf") < skel_clause_heads.index("auth")
    assert skel_clause_heads.index("auth") < skel_clause_heads.index("comment")


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_macros_and_conf_auth_live_mitre_full_pipeline(tmp_path: Path) -> None:
    """End-to-end live compilation: emit -> cpsa4prot -e -> cpsa4roletran -> cpsa4 -> cpsa4sas."""
    spec = CPSAProtocolSpecification.model_validate(_base_macro_channel_dict())
    scm_path = emit_cpsa_scheme(spec, tmp_path)
    raw_scm = scm_path.read_text(encoding="utf-8")
    assert re.search(r"\(defmacro\s+\(derived_key\b", raw_scm)
    assert re.search(r"\(defmacro\s+\(protected_payload\b", raw_scm)
    assert "(conf tls_ch)" in raw_scm
    assert "(auth tls_ch)" in raw_scm

    # 1. cpsa4prot -e
    expanded_scm, expanded_ok = expand_cpsa_macros(raw_scm)
    assert expanded_ok is True
    assert "(defmacro" not in expanded_scm
    assert "(conf tls_ch)" in expanded_scm
    assert "(auth tls_ch)" in expanded_scm

    # 2. cpsa4roletran (internally expands via cpsa4prot -e)
    rt = verify_role_executability(scm_path)
    assert rt.is_executable is True, f"Roletran rejected macro+conf/auth spec: {rt.error_diagnostic}"

    # 3. cpsa4 + cpsa4shapes + cpsa4sas via make build
    artifacts = execute_mitre_make_build(scm_path, output_directory=tmp_path, build_full_graph=False)
    assert artifacts.shapes_count >= 1
    assert artifacts.sas_txt_path is not None and artifacts.sas_txt_path.exists()
    sas_rep = extract_shape_analysis_sentences(artifacts.trace_txt_path, algebra="basic")
    assert sas_rep.executed is True
    assert sas_rep.formulas_count >= 2


# ---------------------------------------------------------------------------
# 3. CPSASpecSecurityGoal + execute_mitre_goal_verification
# ---------------------------------------------------------------------------


def test_spec_security_goals_all_kinds_and_raw_defgoal_validation(
    tmp_path: Path,
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    scm_text = """(herald "Goal Test Protocol")

(defmacro (tag_msg x k)
  (enc "M" x k))

(defprotocol goal_proto basic
  (defrole client
    (vars (tls_ch chan) (a b name) (n secret text))
    (trace
      (send tls_ch (cat a b n))
      (recv tls_ch (tag_msg secret (ltk a b))))
    (uniq-orig n)
    (inputs tls_ch a b (ltk a b))
    (conf tls_ch)
    (auth tls_ch))
  (defrole server
    (vars (tls_ch chan) (a b name) (n secret text))
    (trace
      (recv tls_ch (cat a b n))
      (send tls_ch (tag_msg secret (ltk a b))))
    (uniq-orig secret)
    (inputs tls_ch a b (ltk a b))
    (conf tls_ch)
    (auth tls_ch)))

(defskeleton goal_proto
  (vars (tls_ch chan) (a b name) (n secret text))
  (defstrandmax client (tls_ch tls_ch) (a a) (b b) (n n) (secret secret))
  (non-orig (ltk a b))
  (conf tls_ch)
  (auth tls_ch))
"""
    scm_path = tmp_path / "goal_proto.scm"
    scm_path.write_text(scm_text, encoding="utf-8")

    valid_raw_goal = (
        '(defgoal goal_proto (forall ((a b name) (z0 strd)) '
        '(implies (and (p "client" z0 2) (p "client" "a" z0 a) (p "client" "b" z0 b) (non (ltk a b))) '
        '(exists ((z1 strd)) (p "server" z1 1)))))'
    )

    all_spec_goals = [
        CPSASpecSecurityGoal(
            goal_name="g_auth",
            goal_kind="authentication",
            pov_role="client",
            peer_role="server",
            rfc_section_quote="RFC §5.1: server authentication",
        ),
        CPSASpecSecurityGoal(
            goal_name="g_secrecy",
            goal_kind="secrecy",
            pov_role="client",
            target_terms=["secret"],
            rfc_section_quote="RFC §5.2: confidentiality of secret",
        ),
        CPSASpecSecurityGoal(
            goal_name="g_agreement",
            goal_kind="agreement",
            pov_role="client",
            peer_role="server",
            target_terms=["a", "b", "n"],
            rfc_section_quote="RFC §5.3: agreement on identities and nonce",
        ),
        CPSASpecSecurityGoal(
            goal_name="g_channel_binding",
            goal_kind="channel_binding",
            pov_role="client",
            peer_role="server",
            target_terms=["tls_ch"],
            rfc_section_quote="RFC §5.4: TLS channel binding",
        ),
        CPSASpecSecurityGoal(
            goal_name="g_freshness",
            goal_kind="freshness",
            pov_role="client",
            peer_role="server",
            target_terms=["secret"],
            rfc_section_quote="RFC §5.5: causal freshness of secret",
        ),
        CPSASpecSecurityGoal(
            goal_name="g_replay",
            goal_kind="replay_resistance",
            pov_role="client",
            target_terms=["n"],
            rfc_section_quote="RFC §5.6: replay resistance on nonce n",
        ),
        CPSASpecSecurityGoal(
            goal_name="g_custom_raw_valid",
            goal_kind="custom",
            pov_role="client",
            rfc_section_quote="RFC §5.7: explicit custom defgoal",
            raw_defgoal_sexpr=valid_raw_goal,
        ),
        CPSASpecSecurityGoal(
            goal_name="g_custom_raw_malformed_fallback",
            goal_kind="custom",
            pov_role="client",
            peer_role="server",
            target_terms=["a", "secret"],
            rfc_section_quote="RFC §5.8: malformed raw falls back",
            raw_defgoal_sexpr='(defgoal wrong_proto (forall ((z0 strd)) (implies (p "ghost" z0 1) (false))))',
        ),
    ]

    goals_scm_text, goal_specs = generate_mitre_goals_scm(scm_path, spec_security_goals=all_spec_goals)
    assert goals_scm_text
    # (defmacro ...) preserved BEFORE (defprotocol ...)
    assert "(defmacro (tag_msg" in goals_scm_text
    assert goals_scm_text.index("(defmacro") < goals_scm_text.index("(defprotocol")

    spec_entries = [g for g in goal_specs if g.get("source") == "spec_extracted"]
    spec_kinds = {g["goal_kind"] for g in spec_entries}
    assert {
        "authentication",
        "secrecy",
        "agreement",
        "channel_binding",
        "freshness",
        "replay_resistance",
        "custom",
    }.issubset(spec_kinds)

    # Verify explicit raw goal was accepted verbatim
    raw_valid_entry = next(g for g in spec_entries if g["goal_name"] == "g_custom_raw_valid")
    assert raw_valid_entry["goal_sexpr"] == valid_raw_goal
    assert raw_valid_entry.get("is_raw_defgoal") is True

    # Verify malformed raw goal logged WARNING and fell back to deterministic synthesis
    fallback_entry = next(g for g in spec_entries if g["goal_name"] == "g_custom_raw_malformed_fallback")
    assert fallback_entry["goal_sexpr"].startswith("(defgoal goal_proto")
    assert not fallback_entry.get("is_raw_defgoal")
    assert any(
        rec.levelno == logging.WARNING and "invalid raw_defgoal_sexpr" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )

    # Verify freshness goal uses (prec ...) and replay_resistance uses (= z0 z1)
    fresh_entry = next(g for g in spec_entries if g["goal_name"] == "g_freshness")
    assert "(prec " in fresh_entry["goal_sexpr"]
    replay_entry = next(g for g in spec_entries if g["goal_name"] == "g_replay")
    assert "(= z0 " in replay_entry["goal_sexpr"]


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_execute_mitre_goal_verification_live_with_spec_goals_and_raw_retry(
    tmp_path: Path,
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    spec = CPSAProtocolSpecification.model_validate(_base_macro_channel_dict())
    scm_path = emit_cpsa_scheme(spec, tmp_path)

    spec_goals = [
        CPSASpecSecurityGoal(
            goal_name="spec_server_auth",
            goal_kind="authentication",
            pov_role="client",
            peer_role="server",
            rfc_section_quote="RFC §6.1: client authenticates server",
        ),
        CPSASpecSecurityGoal(
            goal_name="spec_secret_conf",
            goal_kind="secrecy",
            pov_role="client",
            target_terms=["secret"],
            rfc_section_quote="RFC §6.2: secret remains confidential",
        ),
        CPSASpecSecurityGoal(
            goal_name="spec_channel_bind",
            goal_kind="channel_binding",
            pov_role="client",
            peer_role="server",
            target_terms=["tls_ch", "n"],
            rfc_section_quote="RFC §6.3: shared TLS channel and nonce agreement",
        ),
        CPSASpecSecurityGoal(
            goal_name="spec_fresh_secret",
            goal_kind="freshness",
            pov_role="client",
            peer_role="server",
            target_terms=["secret"],
            rfc_section_quote="RFC §6.4: server sends secret before client receives it",
        ),
        CPSASpecSecurityGoal(
            goal_name="spec_replay_res",
            goal_kind="replay_resistance",
            pov_role="client",
            target_terms=["n"],
            rfc_section_quote="RFC §6.5: unique client nonce prevents replay",
        ),
    ]

    report = execute_mitre_goal_verification(
        scm_path=scm_path,
        output_dir=tmp_path,
        spec_security_goals=spec_goals,
    )
    assert report.executed is True, f"Goal verification failed: {report.error_message}"
    assert report.goals_scm_path and Path(report.goals_scm_path).exists()
    assert "(defmacro (derived_key" in Path(report.goals_scm_path).read_text(encoding="utf-8")
    assert report.goals_count >= len(spec_goals)
    spec_outcomes = [g for g in report.goals if g.source == "spec_extracted"]
    assert len(spec_outcomes) == len(spec_goals)
    assert any(g.goal_kind == "secrecy" and g.verdict == "SECRECY_PROVED" for g in spec_outcomes)
    assert any(g.goal_kind == "authentication" and g.satisfied for g in spec_outcomes)

    # Test resilient fallback when an explicit raw_defgoal_sexpr passes static check
    # but fails cpsa4 semantic/sort checking (undeclared variable `bad_unbound`)
    bad_semantic_raw = CPSASpecSecurityGoal(
        goal_name="semantic_bad_raw",
        goal_kind="authentication",
        pov_role="client",
        peer_role="server",
        rfc_section_quote="RFC §6.6: triggers cpsa4 raw fallback",
        raw_defgoal_sexpr=(
            '(defgoal tls_macro_exchange (forall ((z0 strd)) '
            '(implies (and (p "client" z0 2) (p "client" "nonexistent_var" z0 bad_unbound)) (false))))'
        ),
    )
    fallback_dir = tmp_path / "fallback_test"
    fb_report = execute_mitre_goal_verification(
        scm_path=scm_path,
        output_dir=fallback_dir,
        spec_security_goals=[bad_semantic_raw],
    )
    assert fb_report.executed is True
    assert any(
        rec.levelno == logging.WARNING and "retrying with deterministic goals only" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


# ---------------------------------------------------------------------------
# 4. crypto_regression_guard: macros & conf/auth channels
# ---------------------------------------------------------------------------


def test_crypto_regression_guard_macro_refactor_and_weakening(
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    # Baseline with inline enc + hash (no macros)
    inline_dict = _base_macro_channel_dict()
    inline_dict["macros"] = []
    inline_term = ["enc", '"PAYLOAD"', "secret", ["hash", '"KDF_V1"', "a", "b", "n", ["ltk", "a", "b"]]]
    inline_dict["roles"][0]["trace"][1]["message_term"] = copy.deepcopy(inline_term)
    inline_dict["roles"][1]["trace"][1]["message_term"] = copy.deepcopy(inline_term)
    baseline_inline = CPSAProtocolSpecification.model_validate(inline_dict)

    # Candidate refactored to use chained macros -> identical expanded crypto ops -> PASSES!
    macro_candidate = CPSAProtocolSpecification.model_validate(_base_macro_channel_dict())
    rep_refactor = audit_repair_crypto_regression(baseline_inline, macro_candidate)
    assert rep_refactor.passed is True
    assert rep_refactor.violations == []
    assert rep_refactor.candidate_metrics["macros"] == 2
    assert rep_refactor.candidate_metrics["enc_ops"] == rep_refactor.baseline_metrics["enc_ops"]
    assert rep_refactor.candidate_metrics["hash_ops"] == rep_refactor.baseline_metrics["hash_ops"]

    # Weakening macro body by replacing `enc` with plaintext `cat` -> FAILS!
    weak_macro_dict = _base_macro_channel_dict()
    weak_macro_dict["macros"][1]["body"] = ["cat", '"PAYLOAD"', "secret"]
    weak_macro_spec = CPSAProtocolSpecification.model_validate(weak_macro_dict)
    rep_weak = audit_repair_crypto_regression(macro_candidate, weak_macro_spec)
    assert rep_weak.passed is False
    assert any("Eliminated ALL encryption" in v for v in rep_weak.violations)
    assert any(
        rec.levelno == logging.WARNING and "Crypto regression guard REJECTED" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


def test_crypto_regression_guard_conf_auth_drop_rejected_unless_diagnosed() -> None:
    baseline = CPSAProtocolSpecification.model_validate(_base_macro_channel_dict())

    dropped_chan_dict = _base_macro_channel_dict()
    dropped_chan_dict["roles"][0]["confidential_channels"] = []
    dropped_chan_dict["skeletons"][0]["authenticated_channels"] = []
    candidate_dropped = CPSAProtocolSpecification.model_validate(dropped_chan_dict)

    # Without channel diagnostic -> REJECTED for both conf and auth drops
    rep_reject = audit_repair_crypto_regression(
        baseline,
        candidate_dropped,
        compiler_diagnostic="Received term cannot be fully destructured",
    )
    assert rep_reject.passed is False
    assert any("confidential channel" in v for v in rep_reject.violations)
    assert any("authenticated channel" in v for v in rep_reject.violations)

    # When compiler explicitly blamed channel declaration -> PERMITTED
    rep_allow = audit_repair_crypto_regression(
        baseline,
        candidate_dropped,
        compiler_diagnostic="Expecting a chan in variable in conf",
    )
    assert rep_allow.passed is True


# ---------------------------------------------------------------------------
# 5. Prompt grounding sanity checks
# ---------------------------------------------------------------------------


def test_updated_prompts_cover_macros_channels_goals_and_anti_weakening() -> None:
    p03 = load_prompt(PROMPT_PROTOCOL_EXTRACTION)
    for token in ("defmacro", "macros", "confidential_channels", "authenticated_channels", "spec_security_goals", "defgoal"):
        assert token in p03, f"Missing '{token}' in {PROMPT_PROTOCOL_EXTRACTION}"

    p04 = load_prompt(PROMPT_SCHEMA_SELF_CORRECTION)
    for token in ("macros", "defmacro", "confidential_channels", "authenticated_channels", "spec_security_goals", "raw_defgoal_sexpr"):
        assert token in p04, f"Missing '{token}' in {PROMPT_SCHEMA_SELF_CORRECTION}"

    p06 = load_prompt(PROMPT_COMPILER_REPAIR)
    for token in ("defmacro", "confidential_channels", "authenticated_channels", "ANTI-WEAKENING"):
        assert token in p06, f"Missing '{token}' in {PROMPT_COMPILER_REPAIR}"

    p08 = load_prompt(PROMPT_RFC_STYLE_DISTILLER)
    for token in ("defmacro", "confidential", "authenticated", "defgoal"):
        assert token in p08, f"Missing '{token}' in {PROMPT_RFC_STYLE_DISTILLER}"
