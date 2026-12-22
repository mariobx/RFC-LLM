"""Comprehensive regression tests for all 6 systemic hardening patch areas in RFC-LLM.

Covers:
1. IR & Lexer Hardening (term_normalizer, protocol_syntax_tree, skeleton_models)
2. Comment-Aware `cpsa4roletran` Pre-Flight Gate (roletran_executability_gate)
3. Hardened `candidate_evaluator.py` (extraction, loop detection, crypto check, live MITRE CPSA)
4. SFT & DPO Dataset Hygiene Overhaul (hygiene, dataset_builder)
5. Zero-Leakage Cluster Splitter, Audit Exporter & CLI Wiring (split_hygiene, runner, think_cmd)
6. Prompt Guard Verification (prompts/06, 07, 09)
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError
import typer.rich_utils as typer_rich_utils
from typer.testing import CliRunner

from rfc_llm.cli import think_cmd
from rfc_llm.cli.app import app
from rfc_llm.generate_think.dataset_builder import _build_sft_and_dpo_records
from rfc_llm.generate_think.hygiene import (
    _ensure_dh_herald_consistency,
    _normalize_dpo_scm_pair,
    _strip_repair_meta_comments_ast,
    _strip_repair_meta_comments_scm,
    _strip_snowball_herald_options,
    audit_think_for_dpo_leakage,
    compute_functional_body_sha256,
    detect_repetition_loop as hygiene_detect_repetition_loop,
)
from rfc_llm.generate_think.runner import process_targets
from rfc_llm.generate_think.split_hygiene import (
    audit_dataset_hygiene,
    cluster_protocol_records,
    split_sft_and_dpo_zero_leakage,
)
from rfc_llm.intermediate_representation.algebraic_sorts import CPSASortEnum
from rfc_llm.intermediate_representation.protocol_syntax_tree import (
    CPSAProtocolRole,
    CPSAProtocolSpecification,
    CPSATraceEvent,
    CPSAVariableDeclaration,
)
from rfc_llm.intermediate_representation.skeleton_models import (
    CPSAPreskeleton,
    CPSAStrandInstance,
)
from rfc_llm.intermediate_representation.term_normalizer import (
    _quote_cpsa_tag_literal,
    normalize_cpsa_term,
    sanitize_cpsa_comment_string,
    sanitize_cpsa_symbol,
)
from rfc_llm.prompt_loader import (
    PROMPT_COMPILER_REPAIR,
    PROMPT_THINK_SYNTHESIZER,
    PROMPT_THINK_SYNTHESIZER_JSON,
    load_prompt,
)
from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.verification_engine.candidate_evaluator import (
    check_scm_cryptographic_primitives,
    check_scm_non_trivial_ast,
    detect_repetition_loop,
    evaluate_cpsa_candidate,
    extract_think_and_candidate,
)
from rfc_llm.verification_engine.roletran_executability_gate import (
    _strip_scm_comments_and_strings,
    verify_role_executability,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PROMPTS_DIR = REPO_ROOT / "prompts"

_MITRE_BINARIES_AVAILABLE = all(
    bin_path.exists()
    for bin_path in (
        SYSTEM_CONFIG.CPSA4_BIN,
        SYSTEM_CONFIG.CPSA4ROLETRAN_BIN,
        SYSTEM_CONFIG.CPSA4SHAPES_BIN,
        SYSTEM_CONFIG.CPSA4INIT_BIN,
    )
)


# ===========================================================================
# Shared Fixtures & Synthetic Builders
# ===========================================================================


def _make_basic_ast(
    protocol_name: str = "hmac_challenge",
    herald_comment: str = "HMAC Challenge Protocol",
    role_comment: str | None = "Client initiates handshake",
    skel_comment: str | None = "Client authentication POV",
    herald_options: List[str] | None = None,
    include_second_flight: bool = True,
) -> Dict[str, Any]:
    """Builds a valid basic-algebra CPSAProtocolSpecification dictionary."""
    client_trace = [
        {
            "direction": "send",
            "channel": "ch",
            "message_term": ["cat", '"REQ"', "client_id", "server_id", "nonce_c"],
        }
    ]
    server_trace = [
        {
            "direction": "recv",
            "channel": "ch",
            "message_term": ["cat", '"REQ"', "client_id", "server_id", "nonce_c"],
        }
    ]
    if include_second_flight:
        client_trace.append(
            {
                "direction": "recv",
                "channel": "ch",
                "message_term": [
                    "enc",
                    ["cat", '"RESP"', "client_id", "server_id", "nonce_c", "session_tok"],
                    ["ltk", "client_id", "server_id"],
                ],
            }
        )
        server_trace.append(
            {
                "direction": "send",
                "channel": "ch",
                "message_term": [
                    "enc",
                    ["cat", '"RESP"', "client_id", "server_id", "nonce_c", "session_tok"],
                    ["ltk", "client_id", "server_id"],
                ],
            }
        )

    ast: Dict[str, Any] = {
        "protocol_name": protocol_name,
        "message_algebra": "basic",
        "herald_comment": herald_comment,
        "herald_options": list(herald_options or []),
        "roles": [
            {
                "role_name": "client",
                "variables": [
                    {"name": "ch", "sort": "chan"},
                    {"name": "client_id", "sort": "name"},
                    {"name": "server_id", "sort": "name"},
                    {"name": "nonce_c", "sort": "text"},
                    {"name": "session_tok", "sort": "text"},
                ],
                "trace": client_trace,
                "inputs": ["ch", "client_id", "server_id", ["ltk", "client_id", "server_id"]],
                "outputs": ["session_tok"] if include_second_flight else ["nonce_c"],
                "unique_originating": ["nonce_c"],
                "comment": role_comment,
            },
            {
                "role_name": "server",
                "variables": [
                    {"name": "ch", "sort": "chan"},
                    {"name": "client_id", "sort": "name"},
                    {"name": "server_id", "sort": "name"},
                    {"name": "nonce_c", "sort": "text"},
                    {"name": "session_tok", "sort": "text"},
                ],
                "trace": server_trace,
                "inputs": ["ch", "client_id", "server_id", ["ltk", "client_id", "server_id"]],
                "outputs": ["session_tok"] if include_second_flight else ["nonce_c"],
                "unique_originating": ["session_tok"] if include_second_flight else [],
            },
        ],
        "primary_secrecy_goals": ["session_tok"] if include_second_flight else [],
        "skeletons": [
            {
                "protocol_name": protocol_name,
                "variables": [
                    {"name": "client_id", "sort": "name"},
                    {"name": "server_id", "sort": "name"},
                    {"name": "nonce_c", "sort": "text"},
                    {"name": "session_tok", "sort": "text"},
                ],
                "strands": [
                    {
                        "role_name": "client",
                        "variable_bindings": {
                            "client_id": "client_id",
                            "server_id": "server_id",
                            "nonce_c": "nonce_c",
                            "session_tok": "session_tok",
                        },
                    }
                ],
                "non_originating": [["ltk", "client_id", "server_id"]],
                "unique_originating": ["nonce_c"],
                "facts": [["neq", "client_id", "server_id"]],
                "comment": skel_comment,
            }
        ],
    }
    return ast


def _make_dh_ast(protocol_name: str = "dh_key_agree") -> Dict[str, Any]:
    """Builds a valid diffie-hellman CPSAProtocolSpecification dictionary."""
    return {
        "protocol_name": protocol_name,
        "message_algebra": "diffie-hellman",
        "herald_comment": f"{protocol_name} Diffie-Hellman Handshake",
        "roles": [
            {
                "role_name": "initiator",
                "variables": [
                    {"name": "ch", "sort": "chan"},
                    {"name": "a", "sort": "name"},
                    {"name": "b", "sort": "name"},
                    {"name": "x", "sort": "rndx"},
                    {"name": "y", "sort": "expt"},
                ],
                "trace": [
                    {
                        "direction": "send",
                        "channel": "ch",
                        "message_term": ["cat", '"DH1"', "a", "b", ["exp", ["gen"], "x"]],
                    },
                    {
                        "direction": "recv",
                        "channel": "ch",
                        "message_term": [
                            "enc",
                            ["cat", '"DH2"', "a", "b", ["exp", ["gen"], "y"]],
                            ["ltk", "a", "b"],
                        ],
                    },
                ],
                "inputs": ["ch", "a", "b", ["ltk", "a", "b"]],
                "unique_generated": ["x"],
            },
            {
                "role_name": "responder",
                "variables": [
                    {"name": "ch", "sort": "chan"},
                    {"name": "a", "sort": "name"},
                    {"name": "b", "sort": "name"},
                    {"name": "x", "sort": "expt"},
                    {"name": "y", "sort": "rndx"},
                ],
                "trace": [
                    {
                        "direction": "recv",
                        "channel": "ch",
                        "message_term": ["cat", '"DH1"', "a", "b", ["exp", ["gen"], "x"]],
                    },
                    {
                        "direction": "send",
                        "channel": "ch",
                        "message_term": [
                            "enc",
                            ["cat", '"DH2"', "a", "b", ["exp", ["gen"], "y"]],
                            ["ltk", "a", "b"],
                        ],
                    },
                ],
                "inputs": ["ch", "a", "b", ["ltk", "a", "b"]],
                "unique_generated": ["y"],
            },
        ],
        "skeletons": [
            {
                "protocol_name": protocol_name,
                "variables": [
                    {"name": "a", "sort": "name"},
                    {"name": "b", "sort": "name"},
                    {"name": "x", "sort": "rndx"},
                    {"name": "y", "sort": "expt"},
                ],
                "strands": [
                    {
                        "role_name": "initiator",
                        "variable_bindings": {"a": "a", "b": "b", "x": "x", "y": "y"},
                    }
                ],
                "non_originating": [["ltk", "a", "b"]],
                "unique_generated": ["x"],
                "facts": [["neq", "a", "b"]],
                "comment": "Initiator DH POV",
            }
        ],
    }


def _make_scm_from_proto(
    proto_name: str = "hmac_challenge",
    algebra: str = "basic",
    herald_title: str = "HMAC Challenge Protocol",
    herald_extras: str = "",
    role_comment: str = '(comment "Client initiates handshake")',
    include_key_input: bool = True,
) -> str:
    """Renders a clean Scheme spec for unit testing hygiene and DPO normalization."""
    extra_str = f" {herald_extras.strip()}" if herald_extras.strip() else ""
    if algebra == "diffie-hellman":
        return (
            f'(herald "{herald_title}"{extra_str})\n'
            f"(defprotocol {proto_name} diffie-hellman\n"
            f"  (defrole initiator\n"
            f"    (vars (ch chan) (a b name) (x rndx) (y expt))\n"
            f"    (trace\n"
            f'      (send ch (cat "DH1" a b (exp (gen) x)))\n'
            f'      (recv ch (enc (cat "DH2" a b (exp (gen) y)) (ltk a b))))\n'
            f"    (uniq-gen x)\n"
            f"    (inputs ch a b{' (ltk a b)' if include_key_input else ''})\n"
            f"    {role_comment}))\n"
            f"(defskeleton {proto_name}\n"
            f"  (vars (a b name) (x rndx) (y expt))\n"
            f"  (defstrandmax initiator (a a) (b b) (x x) (y y))\n"
            f"  (non-orig (ltk a b))\n"
            f"  (uniq-gen x)\n"
            f'  (comment "Initiator DH POV"))'
        )
    return (
        f'(herald "{herald_title}"{extra_str})\n'
        f"(defprotocol {proto_name} basic\n"
        f"  (defrole client\n"
        f"    (vars (ch chan) (client_id server_id name) (nonce_c session_tok text))\n"
        f"    (trace\n"
        f'      (send ch (cat "REQ" client_id server_id nonce_c))\n'
        f'      (recv ch (enc (cat "RESP" client_id server_id nonce_c session_tok) (ltk client_id server_id))))\n'
        f"    (uniq-orig nonce_c)\n"
        f"    (inputs ch client_id server_id{' (ltk client_id server_id)' if include_key_input else ''})\n"
        f"    (outputs session_tok)\n"
        f"    {role_comment}))\n"
        f"(defskeleton {proto_name}\n"
        f"  (vars (client_id server_id name) (nonce_c session_tok text))\n"
        f"  (defstrandmax client (client_id client_id) (server_id server_id) (nonce_c nonce_c) (session_tok session_tok))\n"
        f"  (non-orig (ltk client_id server_id))\n"
        f"  (uniq-orig nonce_c)\n"
        f'  (comment "Client authentication POV"))'
    )


def _make_trajectory(
    rfc_id: str,
    rfc_title: str,
    protocol_name: str,
    slice_text: str,
    algebra: str = "basic",
    final_scm: str | None = None,
    final_ast: Dict[str, Any] | None = None,
    stage5_attempts: List[Dict[str, Any]] | None = None,
    stage6_attempts: List[Dict[str, Any]] | None = None,
    quality_tier: str = "GOLD",
) -> Dict[str, Any]:
    """Builds a realistic `<protocol>_trajectory.json` dictionary for deterministic testing."""
    ast = final_ast or (_make_dh_ast(protocol_name) if algebra == "diffie-hellman" else _make_basic_ast(protocol_name))
    if final_scm is None:
        extras = "(algebra diffie-hellman)" if algebra == "diffie-hellman" else ""
        final_scm = _make_scm_from_proto(
            proto_name=protocol_name,
            algebra=algebra,
            herald_title=rfc_title,
            herald_extras=extras,
        )
    return {
        "schema_version": "1.0.0",
        "run_id": f"{protocol_name}_20261209T000000Z",
        "timestamp_utc": "2026-12-09T00:00:00Z",
        "duration_seconds": 3.2,
        "rfc_metadata": {
            "rfc_id": rfc_id,
            "rfc_title": rfc_title,
            "protocol_name": protocol_name,
            "algebra": algebra,
            "participating_principals": [r["role_name"] for r in ast["roles"]],
            "selected_sections": ["3"],
            "sliced_lines_count": 12,
            "verbatim_rfc_slice": slice_text,
        },
        "stage2_initial_extraction": {
            "schema_self_correction_triggered": False,
            "schema_validation_error": None,
            "initial_ast": ast,
            "initial_scm": final_scm,
        },
        "stage5_preflight_gate": {
            "validator_binary": "cpsa4roletran" if algebra == "basic" else "cpsa4 -l 1",
            "roletran_algebra_supported": algebra == "basic",
            "initial_passed": not bool(stage5_attempts),
            "final_passed": True,
            "total_attempts": len(stage5_attempts or []),
            "compiled_defproc_output": "(defproc ...)" if algebra == "basic" else None,
            "repair_attempts": list(stage5_attempts or []),
        },
        "stage6_cpsa4_solver": {
            "validator_binary": "cpsa4",
            "initial_passed": not bool(stage6_attempts),
            "final_passed": True,
            "total_attempts": len(stage6_attempts or []),
            "repair_attempts": list(stage6_attempts or []),
            "exploration_telemetry_from_txt": {
                "source_file": f"{protocol_name}.txt",
                "txt_file_size_bytes": 1000,
                "total_explored_labels": 3,
                "dead_branch_nodes_count": 0,
                "step_limit_or_bound_hit": False,
                "state_explosion_detected": False,
                "dead_preskeleton_diagnostics": [],
            },
            "shapes_analysis_from_shapes_txt": {
                "source_file": f"{protocol_name}_shapes.txt",
                "shapes_file_size_bytes": 600,
                "total_preskeletons": 1,
                "total_realized_shapes": 1,
                "per_preskeleton_outcomes": [
                    {
                        "skeleton_index": 0,
                        "root_label": 0,
                        "skeleton_type": "participant_pov",
                        "comment": "Participant POV",
                        "has_deflistener": False,
                        "listener_term": None,
                        "realized_shape_labels": [1],
                        "realized_shapes_count": 1,
                        "max_strands_in_realized_shape": 2,
                        "instantiated_roles_in_shape": [],
                        "is_trivial_single_strand_shape": False,
                        "goal_satisfied": None,
                        "verdict": "AUTHENTICATED_MULTI_STRAND",
                    }
                ],
            },
        },
        "quality_assessment": {
            "quality_tier": quality_tier,
            "all_participant_povs_realized": True,
            "all_participant_povs_multi_strand": True,
            "all_secrecy_listeners_unrealized": True,
            "post_training_routing": {
                "eligible_for_sft_positive": True,
                "dpo_contrastive_pairs_available": len(stage5_attempts or []) + len(stage6_attempts or []),
                "compiler_repair_trajectories_available": len(stage5_attempts or []) + len(stage6_attempts or []),
            },
        },
        "final_verified_output": {
            "final_ast": ast,
            "final_scm_with_header": final_scm,
        },
    }


def _make_sft_record(
    rfc_id: str,
    protocol_name: str,
    folder_name: str,
    prompt_body: str,
    algebra: str = "basic",
    rfc_title: str = "",
    scm_body: str | None = None,
    think_text: str = "Analyzing protocol roles, variables, and security properties.",
) -> Dict[str, Any]:
    """Builds a minimal SFT record dict compatible with split_hygiene utilities."""
    title = rfc_title or f"{protocol_name} specification"
    user_content = (
        f"Synthesize a formally verified MITRE CPSA 4.4.9 specification for {rfc_id} ({title}) "
        f"from the following protocol specification:\n\n{prompt_body}"
    )
    if scm_body is None:
        extras = "(algebra diffie-hellman)" if algebra == "diffie-hellman" else ""
        scm_body = _make_scm_from_proto(
            proto_name=protocol_name,
            algebra=algebra,
            herald_title=title,
            herald_extras=extras,
        )
    return {
        "run_id": f"{folder_name}_run",
        "rfc_id": rfc_id,
        "rfc_title": title,
        "protocol_name": protocol_name,
        "folder_name": folder_name,
        "algebra": algebra,
        "target_format": "scm",
        "messages": [
            {"role": "system", "content": "You are a CPSA expert."},
            {"role": "user", "content": user_content},
            {"role": "assistant", "content": f"<think>\n{think_text}\n</think>\n\n{scm_body}"},
        ],
    }


def _make_dpo_record(
    sft_rec: Dict[str, Any],
    rejected_scm: str,
    stage: str = "stage5_roletran",
) -> Dict[str, Any]:
    """Builds a minimal DPO record aligned with an SFT record."""
    prompt_msgs = sft_rec["messages"][:2]
    chosen_resp = sft_rec["messages"][2]["content"]
    think_prefix = chosen_resp.split("</think>", 1)[0] + "</think>"
    rejected_resp = f"{think_prefix}\n\n{rejected_scm}"
    return {
        "run_id": sft_rec["run_id"],
        "rfc_id": sft_rec["rfc_id"],
        "protocol_name": sft_rec["protocol_name"],
        "folder_name": sft_rec["folder_name"],
        "algebra": sft_rec["algebra"],
        "target_format": "scm",
        "stage": stage,
        "prompt_messages": prompt_msgs,
        "chosen": prompt_msgs + [{"role": "assistant", "content": chosen_resp}],
        "rejected": prompt_msgs + [{"role": "assistant", "content": rejected_resp}],
        "chosen_response": chosen_resp,
        "rejected_response": rejected_resp,
    }


# ===========================================================================
# 1. IR & Lexer Hardening
# ===========================================================================


class TestIRAndLexerHardening:
    """Tests symbol sanitization, tag/comment escaping, crypto checks, and skeleton invariants."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("3GPP_TS_33_203", "p_3GPP_TS_33_203"),
            ("TLS-1.1", "TLS-1-1"),
            ("+123", "p_+123"),
            ("-123", "p_123"),
            ("-", "prot"),
            ("+", "p_+"),
            ("", "prot"),
            ("---", "prot"),
            ("0", "p_0"),
            ("TLS 1.3", "TLS-1-3"),
        ],
    )
    def test_sanitize_cpsa_symbol_safe_identifiers(self, raw: str, expected: str) -> None:
        result = sanitize_cpsa_symbol(raw)
        assert result == expected
        assert result
        assert not result[0].isdigit()
        assert not re.match(r"^[+-]\d", result)
        assert result not in ("+", "-")
        assert "." not in result and " " not in result

    def test_quote_cpsa_tag_literal_strips_newlines_escapes_and_controls(self) -> None:
        assert _quote_cpsa_tag_literal("RFB 003.008\n") == '"RFB 003.008"'
        assert _quote_cpsa_tag_literal(r"RFB\n003\t") == '"RFB 003"'
        assert _quote_cpsa_tag_literal('"RFB\r\n003\x00"') == '"RFB 003"'
        assert _quote_cpsa_tag_literal('TAG "quoted" \\"esc\\" a\\b') == "\"TAG 'quoted' 'esc' a/b\""
        # Also verify normalize_cpsa_term re-sanitizes already-quoted tag literals
        assert normalize_cpsa_term('"RFB 003.008\n"') == '"RFB 003.008"'

    def test_sanitize_cpsa_comment_string(self) -> None:
        assert sanitize_cpsa_comment_string("Line 1\nLine 2\r\t\x07") == "Line 1 Line 2"
        assert sanitize_cpsa_comment_string(r"Alpha\nBeta\tGamma\r") == "Alpha Beta Gamma"
        assert sanitize_cpsa_comment_string('Say "hi" \\"ok\\" x\\y') == "Say 'hi' 'ok' x/y"
        assert sanitize_cpsa_comment_string("") is None
        assert sanitize_cpsa_comment_string("   \n\t\r  ") is None
        assert sanitize_cpsa_comment_string(r"\n\t\r") is None
        assert sanitize_cpsa_comment_string(None) is None

    def test_has_cryptographic_primitives_rejects_plaintext_stub_with_unused_keys(self) -> None:
        """Regression test for ikev2_mlkem plaintext stub cheat (unused skey + non_originating)."""
        plaintext_cheat = CPSAProtocolSpecification(
            protocol_name="ikev2_mlkem_stub",
            message_algebra="basic",
            roles=[
                CPSAProtocolRole(
                    role_name="initiator",
                    variables=[
                        CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                        CPSAVariableDeclaration(name="unused_sk", sort=CPSASortEnum.SKEY),
                        CPSAVariableDeclaration(name="unused_ak", sort=CPSASortEnum.AKEY),
                        CPSAVariableDeclaration(name="a", sort=CPSASortEnum.NAME),
                        CPSAVariableDeclaration(name="b", sort=CPSASortEnum.NAME),
                        CPSAVariableDeclaration(name="msg_payload", sort=CPSASortEnum.TEXT),
                    ],
                    trace=[
                        CPSATraceEvent(
                            direction="send",
                            channel="ch",
                            message_term=["cat", '"SA_INIT"', "a", "b", "msg_payload"],
                        ),
                        CPSATraceEvent(
                            direction="recv",
                            channel="ch",
                            message_term=["cat", '"SA_RESP"', "b", "a", "msg_payload"],
                        ),
                    ],
                    non_originating=["unused_sk", ["ltk", "a", "b"]],
                    authenticated_channels=["unused_auth_ch"],
                )
            ],
            skeletons=[
                CPSAPreskeleton(
                    protocol_name="ikev2_mlkem_stub",
                    variables=[
                        CPSAVariableDeclaration(name="unused_sk", sort=CPSASortEnum.SKEY),
                        CPSAVariableDeclaration(name="a", sort=CPSASortEnum.NAME),
                        CPSAVariableDeclaration(name="b", sort=CPSASortEnum.NAME),
                        CPSAVariableDeclaration(name="msg_payload", sort=CPSASortEnum.TEXT),
                    ],
                    strands=[
                        CPSAStrandInstance(
                            role_name="initiator",
                            variable_bindings={"a": "a", "b": "b", "msg_payload": "msg_payload"},
                        )
                    ],
                    non_originating=["unused_sk", ["ltk", "a", "b"]],
                )
            ],
        )
        assert plaintext_cheat.has_cryptographic_primitives() is False

    @pytest.mark.parametrize(
        ("algebra", "extra_vars", "term", "auth_ch", "conf_ch"),
        [
            ("basic", [("k", CPSASortEnum.SKEY)], ["enc", "m", "k"], [], []),
            ("basic", [], ["hash", "m"], [], []),
            ("diffie-hellman", [("x", CPSASortEnum.RNDX)], ["exp", ["gen"], "x"], [], []),
            ("basic", [], ["cat", '"HELLO"', "m"], ["ch"], []),
            ("basic", [], ["cat", '"HELLO"', "m"], [], ["ch"]),
        ],
    )
    def test_has_cryptographic_primitives_accepts_crypto_ops_and_secure_channels(
        self,
        algebra: str,
        extra_vars: List[tuple[str, CPSASortEnum]],
        term: Any,
        auth_ch: List[str],
        conf_ch: List[str],
    ) -> None:
        variables = [
            CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
            CPSAVariableDeclaration(name="m", sort=CPSASortEnum.TEXT),
        ] + [CPSAVariableDeclaration(name=n, sort=s) for n, s in extra_vars]
        spec = CPSAProtocolSpecification(
            protocol_name="crypto_ok",
            message_algebra=algebra,
            roles=[
                CPSAProtocolRole(
                    role_name="client",
                    variables=variables,
                    trace=[CPSATraceEvent(direction="send", channel="ch", message_term=term)],
                    authenticated_channels=auth_ch,
                    confidential_channels=conf_ch,
                )
            ],
        )
        assert spec.has_cryptographic_primitives() is True

    def test_preskeleton_rejects_listener_overlap_with_non_orig_and_pen_non_orig(self) -> None:
        """Regression test for rfc3220 `Skeleton not well formed: non-orig <term> carried`."""
        base_vars = [
            CPSAVariableDeclaration(name="a", sort=CPSASortEnum.NAME),
            CPSAVariableDeclaration(name="b", sort=CPSASortEnum.NAME),
            CPSAVariableDeclaration(name="k", sort=CPSASortEnum.SKEY),
        ]
        strand = CPSAStrandInstance(role_name="mobile_node", variable_bindings={"a": "a", "b": "b", "k": "k"})

        with pytest.raises(ValidationError, match="non-orig"):
            CPSAPreskeleton(
                protocol_name="rfc3220_mip",
                variables=base_vars,
                strands=[strand],
                non_originating=[["ltk", "a", "b"]],
                listeners=[["ltk", "a", "b"]],
            )

        with pytest.raises(ValidationError, match="non-orig"):
            CPSAPreskeleton(
                protocol_name="rfc3220_mip",
                variables=base_vars,
                strands=[strand],
                pen_non_originating=["k"],
                listeners=["k"],
            )

    def test_preskeleton_to_cpsa_json_emits_deflistener_strictly_before_constraints(self) -> None:
        skel = CPSAPreskeleton(
            protocol_name="ordered_skel",
            variables=[
                CPSAVariableDeclaration(name="a", sort=CPSASortEnum.NAME),
                CPSAVariableDeclaration(name="b", sort=CPSASortEnum.NAME),
                CPSAVariableDeclaration(name="n", sort=CPSASortEnum.TEXT),
                CPSAVariableDeclaration(name="x", sort=CPSASortEnum.RNDX),
                CPSAVariableDeclaration(name="tok", sort=CPSASortEnum.TEXT),
                CPSAVariableDeclaration(name="pk", sort=CPSASortEnum.SKEY),
            ],
            strands=[
                CPSAStrandInstance(
                    role_name="init",
                    variable_bindings={"a": "a", "b": "b", "n": "n", "x": "x", "tok": "tok", "pk": "pk"},
                )
            ],
            listeners=["tok"],
            non_originating=[["ltk", "a", "b"]],
            pen_non_originating=["pk"],
            unique_originating=["n"],
            unique_generated=["x"],
            facts=[["neq", "a", "b"]],
            comment="Secrecy POV\nwith newline",
        )
        sexpr = skel.to_cpsa_json()
        heads = [item[0] for item in sexpr[2:] if isinstance(item, list) and item]

        assert "deflistener" in heads
        listener_idx = heads.index("deflistener")
        for later_kw in ("non-orig", "pen-non-orig", "uniq-orig", "uniq-gen", "facts"):
            assert later_kw in heads
            assert listener_idx < heads.index(later_kw), f"deflistener must precede {later_kw}, got {heads}"
        assert ["comment", '"Secrecy POV with newline"'] in sexpr

    def test_to_cpsa_json_payload_sanitizes_herald_and_emits_dh_algebra(self) -> None:
        dh_spec = CPSAProtocolSpecification.model_validate(_make_dh_ast("3GPP_DH_203"))
        dh_spec.herald_comment = 'RFC 9999\n"Dirty" Header\r\tLine'
        payload = dh_spec.to_cpsa_json_payload()

        herald_form = payload[0]
        assert herald_form[0] == "herald"
        assert herald_form[1] == "\"RFC 9999 'Dirty' Header Line\""
        assert "\n" not in herald_form[1] and "\r" not in herald_form[1]
        assert ["algebra", "diffie-hellman"] in herald_form
        # Protocol symbol starting with digit is safely prefixed
        defproto_form = payload[1]
        assert defproto_form[0] == "defprotocol"
        assert defproto_form[1] == "p_3GPP_DH_203"
        assert defproto_form[2] == "diffie-hellman"

        # Basic protocol must NOT emit (algebra diffie-hellman)
        basic_spec = CPSAProtocolSpecification.model_validate(_make_basic_ast("basic_p"))
        basic_herald = basic_spec.to_cpsa_json_payload()[0]
        assert ["algebra", "diffie-hellman"] not in basic_herald


# ===========================================================================
# 2. Comment-Aware `roletran` Gate
# ===========================================================================


class TestCommentAwareRoletranGate:
    """Tests Scheme comment/string stripping and binary routing in verify_role_executability."""

    def test_strip_scm_comments_and_strings_preserves_code_only(self) -> None:
        scm = (
            '; comment mentioning diffie-hellman and locn and (load l x)\n'
            '(herald "Protocol with diffie-hellman and \\"escaped\\" locn; not a comment")\n'
            "(defprotocol demo basic\n"
            '  (comment "mentions diffie-hellman (stor l x)") ; trailing comment (load a b)\n'
            "  (defrole r (vars (ch chan) (n text)) (trace (send ch n))))\n"
        )
        stripped = _strip_scm_comments_and_strings(scm)
        assert "diffie-hellman" not in stripped
        assert "locn" not in stripped
        assert "(load" not in stripped
        assert "(stor" not in stripped
        assert "(defprotocol demo basic" in stripped
        assert "(defrole r (vars (ch chan) (n text)) (trace (send ch n)))" in stripped

    def test_basic_scm_with_dh_and_locn_in_comments_invokes_cpsa4roletran(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake_rt = tmp_path / "cpsa4roletran"
        fake_cpsa = tmp_path / "cpsa4"
        fake_rt.write_text("#!/bin/sh\n", encoding="utf-8")
        fake_cpsa.write_text("#!/bin/sh\n", encoding="utf-8")
        monkeypatch.setattr(SYSTEM_CONFIG, "CPSA4ROLETRAN_BIN", fake_rt)
        monkeypatch.setattr(SYSTEM_CONFIG, "CPSA4_BIN", fake_cpsa)

        scm_file = tmp_path / "basic_with_comments.scm"
        scm_file.write_text(
            "; mentions diffie-hellman and locn and (load l x)\n"
            '(herald "Basic Auth mentioning diffie-hellman locn")\n'
            "(defprotocol basic_auth basic\n"
            '  (comment "diffie-hellman locn (stor l x)")\n'
            "  (defrole c\n"
            "    (vars (ch chan) (n text) (k skey))\n"
            "    (trace (send ch (enc n k)))\n"
            "    (uniq-orig n)\n"
            "    (inputs ch k)))\n",
            encoding="utf-8",
        )

        mock_run = MagicMock(return_value=subprocess.CompletedProcess(args=[str(fake_rt)], returncode=0, stdout="(defproc c)", stderr=""))
        monkeypatch.setattr(subprocess, "run", mock_run)

        res = verify_role_executability(scm_file)
        assert res.is_executable is True
        assert res.validator_binary == "cpsa4roletran"
        assert res.roletran_algebra_supported is True
        invoked_cmd = mock_run.call_args.args[0]
        assert invoked_cmd == [str(fake_rt)]

    @pytest.mark.parametrize(
        ("filename", "scm_body"),
        [
            (
                "real_dh.scm",
                '(herald "Real DH" (algebra diffie-hellman))\n'
                "(defprotocol real_dh diffie-hellman\n"
                "  (defrole init (vars (ch chan) (x rndx)) (trace (send ch (exp (gen) x))) (uniq-gen x)))\n",
            ),
            (
                "real_stateful.scm",
                '(herald "Real Stateful")\n'
                "(defprotocol real_stateful basic\n"
                "  (defrole init (vars (l locn) (x text)) (trace (load l x) (stor l x))))\n",
            ),
        ],
    )
    def test_real_dh_or_stateful_scm_invokes_cpsa4_l_1(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        filename: str,
        scm_body: str,
    ) -> None:
        fake_rt = tmp_path / "cpsa4roletran"
        fake_cpsa = tmp_path / "cpsa4"
        fake_rt.write_text("#!/bin/sh\n", encoding="utf-8")
        fake_cpsa.write_text("#!/bin/sh\n", encoding="utf-8")
        monkeypatch.setattr(SYSTEM_CONFIG, "CPSA4ROLETRAN_BIN", fake_rt)
        monkeypatch.setattr(SYSTEM_CONFIG, "CPSA4_BIN", fake_cpsa)

        scm_file = tmp_path / filename
        scm_file.write_text(scm_body, encoding="utf-8")

        mock_run = MagicMock(
            return_value=subprocess.CompletedProcess(
                args=[str(fake_cpsa), "-l", "1", str(scm_file)],
                returncode=1,
                stdout="",
                stderr="Step limit exceeded",
            )
        )
        monkeypatch.setattr(subprocess, "run", mock_run)

        res = verify_role_executability(scm_file)
        assert res.is_executable is True
        assert res.validator_binary == "cpsa4 -l 1"
        assert res.roletran_algebra_supported is False
        invoked_cmd = mock_run.call_args.args[0]
        assert invoked_cmd == [str(fake_cpsa), "-l", "1", str(scm_file)]


# ===========================================================================
# 3. Hardened `candidate_evaluator.py` (Unit + Live MITRE CPSA Integration)
# ===========================================================================


class TestCandidateEvaluatorUnit:
    """Deterministic unit tests for extraction, repetition detection, and crypto-primitive checks."""

    def test_extract_rejects_unclosed_think_containing_scm_or_json(self) -> None:
        truncated_scm = (
            "<think>\nLet me draft the protocol:\n"
            '(herald "Foo")\n'
            "(defprotocol foo basic (defrole init (vars (ch chan) (n text)) (trace (send ch n))))\n"
            "Wait, let me keep checking..."
        )
        res_scm = extract_think_and_candidate(truncated_scm, target_format="scm")
        assert res_scm.think_opened is True
        assert res_scm.think_closed is False
        assert res_scm.candidate_text == ""
        assert res_scm.extraction_error == "unclosed_think_truncation"

        truncated_json = '<think>\n{"protocol_name": "foo", "roles": []}\nStill thinking...'
        res_json = extract_think_and_candidate(truncated_json, target_format="json")
        assert res_json.think_opened is True
        assert res_json.think_closed is False
        assert res_json.candidate_text == ""
        assert res_json.extraction_error == "unclosed_think_truncation"

    def test_extract_clean_fenced_scm_with_trailing_prose(self) -> None:
        raw = (
            "<think>\nStep 1: derive roles and encryption keys.\n</think>\n\n"
            "Here is the verified model:\n"
            "```scheme\n"
            '(herald "Clean Protocol")\n'
            "(defprotocol clean basic\n"
            "  (defrole a (vars (ch chan) (n text) (k skey)) (trace (send ch (enc n k)))))\n"
            "```\n\n"
            "This specification verifies both secrecy and authentication."
        )
        res = extract_think_and_candidate(raw, target_format="scm")
        assert res.think_opened is True
        assert res.think_closed is True
        assert res.extraction_error is None
        assert res.had_markdown_fence is True
        assert res.stripped_trailing_prose is True
        assert res.candidate_text.startswith('(herald "Clean Protocol")')
        assert res.candidate_text.endswith(")))")
        assert "```" not in res.candidate_text
        assert "This specification verifies" not in res.candidate_text

    def test_extract_clean_json_with_fence_and_trailing_prose(self) -> None:
        ast = _make_basic_ast("json_extract_proto")
        raw = (
            "<think>\nDeriving JSON-IR specification.\n</think>\n"
            "```json\n"
            f"{json.dumps(ast, indent=2)}\n"
            "```\n"
            "Summary: protocol extracted successfully."
        )
        res = extract_think_and_candidate(raw, target_format="json")
        assert res.think_opened is True
        assert res.think_closed is True
        assert res.extraction_error is None
        assert res.had_markdown_fence is True
        assert res.stripped_trailing_prose is True
        parsed = json.loads(res.candidate_text)
        assert parsed["protocol_name"] == "json_extract_proto"

    def test_detect_repetition_loop_catches_all_degenerate_modes_and_allows_normal_specs(self) -> None:
        nested_op = "(send ch (hash (hash (hash (hash nonce)))))"
        assert detect_repetition_loop(nested_op) is not None
        assert hygiene_detect_repetition_loop(nested_op) is not None

        repeated_lines = "\n".join(["(send ch (cat a b nonce))"] * 4)
        assert detect_repetition_loop(repeated_lines) is not None
        assert hygiene_detect_repetition_loop(repeated_lines) is not None

        repeated_clause = "The client verifies the server certificate signature. " * 4
        assert detect_repetition_loop(repeated_clause) is not None
        assert hygiene_detect_repetition_loop(repeated_clause) is not None

        normal_scm = _make_scm_from_proto("normal_proto", algebra="basic")
        assert detect_repetition_loop(normal_scm) is None
        assert hygiene_detect_repetition_loop(normal_scm) is None

        normal_prose = (
            "The client initiates the handshake by sending a fresh nonce over channel ch. "
            "The server responds with an authenticated ciphertext encrypted under the long-term shared key. "
            "Finally we verify initiator authentication and session token secrecy in separate preskeletons."
        )
        assert detect_repetition_loop(normal_prose) is None
        assert hygiene_detect_repetition_loop(normal_prose) is None

    def test_check_scm_cryptographic_primitives_rejects_plaintext_stub_and_accepts_crypto(self) -> None:
        plaintext_stub = (
            '; enc hash exp ltk pubk\n'
            '(herald "Plaintext Hello Stub")\n'
            "(defprotocol plain_hello basic\n"
            '  (comment "enc hash exp")\n'
            "  (defrole client\n"
            "    (vars (ch chan) (a b name) (m text) (unused_k skey))\n"
            '    (trace (send ch (cat "ClientHello" a m)) (recv ch (cat "ServerHello" b m)))\n'
            "    (non-orig unused_k)\n"
            "    (inputs ch a b))\n"
            "  (defrole server\n"
            "    (vars (ch chan) (a b name) (m text))\n"
            '    (trace (recv ch (cat "ClientHello" a m)) (send ch (cat "ServerHello" b m)))\n'
            "    (inputs ch a b)))\n"
        )
        assert check_scm_cryptographic_primitives(plaintext_stub) is False
        ast_info = check_scm_non_trivial_ast(plaintext_stub)
        assert ast_info["has_crypto_primitives"] is False

        enc_scm = (
            '(herald "Encrypted")\n'
            "(defprotocol p basic (defrole c (vars (ch chan) (n text) (k skey)) (trace (send ch (enc n k)))))"
        )
        hash_scm = (
            '(herald "Hashed")\n'
            "(defprotocol p basic (defrole c (vars (ch chan) (n text)) (trace (send ch (hash n)))))"
        )
        dh_scm = (
            '(herald "DH" (algebra diffie-hellman))\n'
            "(defprotocol p diffie-hellman (defrole c (vars (ch chan) (x rndx)) (trace (send ch (exp (gen) x)))))"
        )
        secure_chan_scm = (
            '(herald "SecureChan")\n'
            "(defprotocol p basic (defrole c (vars (ch chan) (m text)) (trace (send ch m)) (conf ch)))"
        )
        assert check_scm_cryptographic_primitives(enc_scm) is True
        assert check_scm_cryptographic_primitives(hash_scm) is True
        assert check_scm_cryptographic_primitives(dh_scm) is True
        assert check_scm_cryptographic_primitives(secure_chan_scm) is True


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA binaries not installed")
class TestCandidateEvaluatorLiveMitre:
    """Live MITRE cpsa4 + cpsa4roletran integration checks for evaluate_cpsa_candidate."""

    def test_valid_hmac_challenge_response_with_proved_secrecy_listener(self, tmp_path: Path) -> None:
        raw_output = (
            "<think>\n"
            "Modeling a mutual HMAC challenge-response protocol with encrypted session token.\n"
            "</think>\n\n"
            '(herald "HMAC Challenge Response")\n'
            "(defprotocol hmac_cr basic\n"
            "  (defrole client\n"
            "    (vars (ch chan) (a b name) (n tok text))\n"
            "    (trace\n"
            '      (send ch (cat "REQ" a b n))\n'
            '      (recv ch (cat "RESP" (enc "TOK" a b n tok (ltk a b)) (hash "MAC" a b n tok (ltk a b)))))\n'
            "    (uniq-orig n)\n"
            "    (inputs ch a b (ltk a b))\n"
            "    (outputs tok))\n"
            "  (defrole server\n"
            "    (vars (ch chan) (a b name) (n tok text))\n"
            "    (trace\n"
            '      (recv ch (cat "REQ" a b n))\n'
            '      (send ch (cat "RESP" (enc "TOK" a b n tok (ltk a b)) (hash "MAC" a b n tok (ltk a b)))))\n'
            "    (uniq-orig tok)\n"
            "    (inputs ch a b (ltk a b))\n"
            "    (outputs tok)))\n"
            "(defskeleton hmac_cr\n"
            "  (vars (a b name) (n tok text))\n"
            "  (defstrandmax client (a a) (b b) (n n) (tok tok))\n"
            "  (non-orig (ltk a b))\n"
            "  (uniq-orig n)\n"
            "  (facts (neq a b))\n"
            '  (comment "Client authentication POV"))\n'
            "(defskeleton hmac_cr\n"
            "  (vars (a b name) (n tok text))\n"
            "  (defstrandmax client (a a) (b b) (n n) (tok tok))\n"
            "  (deflistener tok)\n"
            "  (non-orig (ltk a b))\n"
            "  (uniq-orig n)\n"
            "  (facts (neq a b))\n"
            '  (comment "Session token secrecy POV"))\n'
        )
        res = evaluate_cpsa_candidate(raw_output, target_format="scm", require_crypto=True, work_dir=tmp_path)
        assert res.cpsa4_passed is True, f"cpsa4 failed: {res.cpsa4_error}"
        assert res.roletran_passed is True, f"roletran failed: {res.roletran_error}"
        assert res.verified_pass is True
        assert res.strict_crypto_pass is True
        assert res.has_crypto_primitives is True
        assert res.auth_realized_shapes >= 1
        assert res.proved_secrecy_listeners >= 1
        assert res.leaked_secrecy_listeners == 0

    def test_zero_crypto_plaintext_echo_fails_when_require_crypto_true(self, tmp_path: Path) -> None:
        raw_output = (
            "<think>\nPlaintext echo exchange.\n</think>\n\n"
            '(herald "Plaintext Echo")\n'
            "(defprotocol plain_echo basic\n"
            "  (defrole client\n"
            "    (vars (ch chan) (a b name) (m text))\n"
            "    (trace\n"
            '      (send ch (cat "HELLO" a b m))\n'
            '      (recv ch (cat "ACK" b a m)))\n'
            "    (uniq-orig m)\n"
            "    (inputs ch a b)\n"
            "    (outputs m))\n"
            "  (defrole server\n"
            "    (vars (ch chan) (a b name) (m text))\n"
            "    (trace\n"
            '      (recv ch (cat "HELLO" a b m))\n'
            '      (send ch (cat "ACK" b a m)))\n'
            "    (inputs ch a b)\n"
            "    (outputs m)))\n"
            "(defskeleton plain_echo\n"
            "  (vars (a b name) (m text))\n"
            "  (defstrandmax client (a a) (b b) (m m))\n"
            '  (comment "Client echo POV"))\n'
        )
        res = evaluate_cpsa_candidate(raw_output, target_format="scm", require_crypto=True, work_dir=tmp_path)
        assert res.has_crypto_primitives is False
        assert res.verified_pass is False
        assert res.strict_crypto_pass is False
        assert res.failure_stage == "no_crypto_primitives"

    def test_leaked_secrecy_listener_fails_strict_crypto_and_excluded_from_auth_shapes(
        self,
        tmp_path: Path,
    ) -> None:
        # Protocol uses real (enc ...) AND leaks `tok` in the clear so (deflistener tok) realizes a shape.
        leaky_scm = (
            "<think>\nLeaky token protocol for secrecy regression.\n</think>\n\n"
            '(herald "Leaky Token Protocol")\n'
            "(defprotocol leaky_tok basic\n"
            "  (defrole client\n"
            "    (vars (ch chan) (a b name) (n tok text))\n"
            "    (trace\n"
            '      (send ch (cat "REQ" a b n))\n'
            '      (recv ch (cat "RESP" (enc "AUTH" a b n (ltk a b)) tok)))\n'
            "    (uniq-orig n)\n"
            "    (inputs ch a b (ltk a b))\n"
            "    (outputs tok))\n"
            "  (defrole server\n"
            "    (vars (ch chan) (a b name) (n tok text))\n"
            "    (trace\n"
            '      (recv ch (cat "REQ" a b n))\n'
            '      (send ch (cat "RESP" (enc "AUTH" a b n (ltk a b)) tok)))\n'
            "    (uniq-orig tok)\n"
            "    (inputs ch a b (ltk a b))\n"
            "    (outputs tok)))\n"
            "(defskeleton leaky_tok\n"
            "  (vars (a b name) (n tok text))\n"
            "  (defstrandmax client (a a) (b b) (n n) (tok tok))\n"
            "  (non-orig (ltk a b))\n"
            "  (uniq-orig n)\n"
            "  (facts (neq a b))\n"
            '  (comment "Client authentication POV"))\n'
            "(defskeleton leaky_tok\n"
            "  (vars (a b name) (n tok text))\n"
            "  (defstrandmax client (a a) (b b) (n n) (tok tok))\n"
            "  (deflistener tok)\n"
            "  (non-orig (ltk a b))\n"
            "  (uniq-orig n)\n"
            "  (facts (neq a b))\n"
            '  (comment "Leaky token listener POV"))\n'
        )
        res = evaluate_cpsa_candidate(
            leaky_scm,
            target_format="scm",
            require_crypto=True,
            work_dir=tmp_path / "with_auth_and_leak",
        )
        assert res.roletran_passed is True
        assert res.has_crypto_primitives is True
        assert res.leaked_secrecy_listeners >= 1
        assert res.strict_crypto_pass is False
        # Leaked listener realized shape MUST NOT be counted in auth_realized_shapes
        assert res.total_realized_shapes > res.auth_realized_shapes
        assert res.auth_realized_shapes >= 1

        # Listener-only leaky spec: total_realized_shapes >= 1, yet auth_realized_shapes == 0
        listener_only_scm = (
            "<think>\nListener-only leaky spec.\n</think>\n\n"
            '(herald "Listener Only Leak")\n'
            "(defprotocol leaky_only basic\n"
            "  (defrole client\n"
            "    (vars (ch chan) (a b name) (n tok text))\n"
            "    (trace\n"
            '      (send ch (cat "REQ" a b n))\n'
            '      (recv ch (cat "RESP" (enc "AUTH" a b n (ltk a b)) tok)))\n'
            "    (uniq-orig n)\n"
            "    (inputs ch a b (ltk a b))\n"
            "    (outputs tok))\n"
            "  (defrole server\n"
            "    (vars (ch chan) (a b name) (n tok text))\n"
            "    (trace\n"
            '      (recv ch (cat "REQ" a b n))\n'
            '      (send ch (cat "RESP" (enc "AUTH" a b n (ltk a b)) tok)))\n'
            "    (uniq-orig tok)\n"
            "    (inputs ch a b (ltk a b))\n"
            "    (outputs tok)))\n"
            "(defskeleton leaky_only\n"
            "  (vars (a b name) (n tok text))\n"
            "  (defstrandmax client (a a) (b b) (n n) (tok tok))\n"
            "  (deflistener tok)\n"
            "  (non-orig (ltk a b))\n"
            "  (uniq-orig n)\n"
            "  (facts (neq a b))\n"
            '  (comment "Only leaked listener"))\n'
        )
        res_only = evaluate_cpsa_candidate(
            listener_only_scm,
            target_format="scm",
            require_crypto=True,
            work_dir=tmp_path / "listener_only",
        )
        assert res_only.total_realized_shapes >= 1
        assert res_only.leaked_secrecy_listeners >= 1
        assert res_only.auth_realized_shapes == 0
        assert res_only.cpsa4_passed is False
        assert res_only.verified_pass is False
        assert res_only.strict_crypto_pass is False


# ===========================================================================
# 4. SFT & DPO Dataset Hygiene Overhaul
# ===========================================================================


class TestSFTAndDPODatasetHygiene:
    """Tests herald/comment/snowball normalization, DPO dedup/filtering, and think leakage audit."""

    def test_ensure_dh_herald_consistency(self) -> None:
        dh_missing = _make_scm_from_proto("dh_p", algebra="diffie-hellman", herald_extras="")
        fixed_dh = _ensure_dh_herald_consistency(dh_missing)
        assert "(algebra diffie-hellman)" in fixed_dh
        assert _ensure_dh_herald_consistency(fixed_dh) == fixed_dh

        basic_scm = _make_scm_from_proto("basic_p", algebra="basic", herald_extras="")
        assert _ensure_dh_herald_consistency(basic_scm) == basic_scm

    def test_strip_snowball_herald_options(self) -> None:
        scm_with_opts = _make_scm_from_proto(
            "dh_snow",
            algebra="diffie-hellman",
            herald_extras="(algebra diffie-hellman) (try-old-strands) (check-nonces) (reverse-nodes)",
        )
        cleaned = _strip_snowball_herald_options(scm_with_opts)
        assert "(try-old-strands)" not in cleaned
        assert "(check-nonces)" not in cleaned
        assert "(reverse-nodes)" not in cleaned
        assert "(algebra diffie-hellman)" in cleaned

    def test_strip_repair_meta_comments_scm_and_ast(self) -> None:
        scm = (
            '(herald "Domain Protocol")\n'
            "(defprotocol dom basic\n"
            "  (defrole client\n"
            "    (vars (ch chan) (n text) (k skey))\n"
            "    (trace (send ch (enc n k)))\n"
            '    (comment "Client initiates handshake")\n'
            '    (comment "Repair: fixed to satisfy cpsa4roletran")\n'
            '    (comment "Attempt #3 snowball fix")))\n'
        )
        cleaned_scm = _strip_repair_meta_comments_scm(scm)
        assert "Client initiates handshake" in cleaned_scm
        assert "cpsa4roletran" not in cleaned_scm
        assert "Attempt #3" not in cleaned_scm
        assert cleaned_scm.count("(") == cleaned_scm.count(")")

        raw_ast = _make_basic_ast(
            herald_comment="Repair attempt #2 for roletran",
            role_comment="Client initiates handshake",
            skel_comment="Repair: fixed to satisfy cpsa4roletran",
        )
        original_snapshot = json.dumps(raw_ast, sort_keys=True)
        cleaned_ast = _strip_repair_meta_comments_ast(raw_ast)
        # Input must not be mutated
        assert json.dumps(raw_ast, sort_keys=True) == original_snapshot
        assert "herald_comment" not in cleaned_ast
        assert cleaned_ast["roles"][0]["comment"] == "Client initiates handshake"
        assert "comment" not in cleaned_ast["skeletons"][0]

    def test_normalize_dpo_scm_pair_harmonizes_normal_and_preserves_dh_herald_diff(self) -> None:
        # Normal roletran error: keeps executable herald intact on chosen and mirrors it symmetrically onto rejected
        chosen_basic = _make_scm_from_proto(
            "auth_p",
            algebra="basic",
            herald_title="Clean Auth Protocol",
            herald_extras="(try-old-strands)",
            include_key_input=True,
        )
        rejected_basic = _make_scm_from_proto(
            "auth_p",
            algebra="basic",
            herald_title="Repair attempt #1: Broken Auth",
            herald_extras="(check-nonces)",
            include_key_input=False,
        )
        c_clean, r_clean, metrics = _normalize_dpo_scm_pair(
            chosen_basic,
            rejected_basic,
            rfc_title="Clean Auth Protocol",
            protocol_name="auth_p",
            compiler_diagnostic="Received term cannot be fully destructured",
        )
        assert metrics["herald_identical"] is True
        assert metrics["comment_delta_chars"] == 0
        assert metrics["code_diff_lines"] > 0
        assert "(try-old-strands)" in c_clean
        assert "(try-old-strands)" in r_clean
        assert "(check-nonces)" not in r_clean

        # DH herald error: MUST preserve (algebra diffie-hellman) difference while harmonizing title
        chosen_dh = _make_scm_from_proto(
            "dh_p",
            algebra="diffie-hellman",
            herald_title="DH Key Exchange",
            herald_extras="(algebra diffie-hellman)",
        )
        rejected_dh = _make_scm_from_proto(
            "dh_p",
            algebra="diffie-hellman",
            herald_title="Different Rejected Title",
            herald_extras="",
        )
        c_dh, r_dh, dh_metrics = _normalize_dpo_scm_pair(
            chosen_dh,
            rejected_dh,
            rfc_title="DH Key Exchange",
            protocol_name="dh_p",
            compiler_diagnostic="Expecting terms in algebra basic",
        )
        assert dh_metrics["herald_identical"] is False
        assert dh_metrics["is_dh"] is True
        assert "(algebra diffie-hellman)" in c_dh
        assert "(algebra diffie-hellman)" not in r_dh
        assert '(herald "DH Key Exchange")' in r_dh

    def test_build_sft_and_dpo_records_scm_drops_noop_dedups_and_populates_telemetry(self) -> None:
        chosen_scm = _make_scm_from_proto(
            "proto_scm",
            algebra="basic",
            herald_title="SCM Hygiene Protocol",
            include_key_input=True,
        )
        # Attempt 1: genuine missing-key defect
        rejected_real_1 = _make_scm_from_proto(
            "proto_scm",
            algebra="basic",
            herald_title="Different Rejected Title",
            herald_extras="(reverse-nodes)",
            include_key_input=False,
        )
        # Attempt 2: functionally identical to Attempt 1 (only differs in comment/whitespace) -> must dedup!
        rejected_real_dup = rejected_real_1.replace(
            '(comment "Client initiates handshake")))',
            '(comment "Another comment"))) ; extra line comment',
        )
        assert compute_functional_body_sha256(rejected_real_1, "scm") == compute_functional_body_sha256(
            rejected_real_dup, "scm"
        )
        # Attempt 3: comment/herald-title-only diff vs chosen -> must be dropped!
        rejected_comment_only = chosen_scm.replace(
            '(herald "SCM Hygiene Protocol")',
            '(herald "Only Herald Title Changed")',
        ).replace(
            '(comment "Client initiates handshake")',
            '(comment "Repair: fixed to satisfy cpsa4roletran")',
        )
        assert compute_functional_body_sha256(chosen_scm, "scm") == compute_functional_body_sha256(
            rejected_comment_only, "scm"
        )
        # Executable herald option changes MUST produce a distinct functional SHA-256!
        with_exec_opt = chosen_scm.replace(
            '(herald "SCM Hygiene Protocol")',
            '(herald "SCM Hygiene Protocol" (try-old-strands))',
        )
        assert compute_functional_body_sha256(chosen_scm, "scm") != compute_functional_body_sha256(
            with_exec_opt, "scm"
        )

        traj = _make_trajectory(
            rfc_id="RFC 9100",
            rfc_title="SCM Hygiene Protocol",
            protocol_name="proto_scm",
            slice_text="Section 3: Client sends REQ and receives encrypted RESP with session_tok.",
            algebra="basic",
            final_scm=chosen_scm,
            stage5_attempts=[
                {
                    "attempt_number": 1,
                    "rejected_scm": rejected_real_1,
                    "parsed_diagnostic": "Received term cannot be fully destructured",
                },
                {
                    "attempt_number": 2,
                    "rejected_scm": rejected_real_dup,
                    "parsed_diagnostic": "Received term cannot be fully destructured",
                },
                {
                    "attempt_number": 3,
                    "rejected_scm": rejected_comment_only,
                    "parsed_diagnostic": "Received term cannot be fully destructured",
                },
            ],
        )
        think_block = "<think>\nCheck client_id, server_id, nonce_c, session_tok inputs.\n</think>"
        sft_msgs, dpo_pairs = _build_sft_and_dpo_records(traj, think_block, target_format="scm")

        assert len(sft_msgs) == 3
        assert len(dpo_pairs) == 1
        pair = dpo_pairs[0]
        assert pair.is_dh is False
        assert pair.error_category == "roletran_destruct"
        assert len(pair.chosen_body_sha256) == 64
        assert len(pair.rejected_body_sha256) == 64
        assert pair.chosen_body_sha256 != pair.rejected_body_sha256
        assert pair.herald_identical is True
        assert isinstance(pair.comment_delta_chars, int)
        assert pair.code_diff_lines > 0
        assert isinstance(pair.think_chosen_bias, int)

    def test_build_sft_and_dpo_records_json_preserves_herald_options_harmonizes_and_dedups(self) -> None:
        chosen_ast = _make_basic_ast(
            protocol_name="proto_json",
            herald_comment="JSON Hygiene Protocol",
            herald_options=["try-old-strands"],
            include_second_flight=True,
        )
        # Real defect: missing second flight + different herald_comment + snowball herald_options
        rejected_ast_real = _make_basic_ast(
            protocol_name="proto_json",
            herald_comment="Completely Different Rejected Herald",
            herald_options=["check-nonces"],
            include_second_flight=False,
        )
        # Duplicate rejected AST differing only in comment
        rejected_ast_dup = _make_basic_ast(
            protocol_name="proto_json",
            herald_comment="Yet Another Herald",
            role_comment="Different role comment",
            herald_options=["reverse-nodes"],
            include_second_flight=False,
        )
        # Comment/herald-only diff vs chosen (non-snowball error mirrors herald_options) -> must be dropped
        rejected_ast_noop = _make_basic_ast(
            protocol_name="proto_json",
            herald_comment="Only Herald Differs",
            role_comment="Only Comment Differs",
            herald_options=["reverse-nodes"],
            include_second_flight=True,
        )

        traj = _make_trajectory(
            rfc_id="RFC 9200",
            rfc_title="JSON Hygiene Protocol",
            protocol_name="proto_json",
            slice_text="Section 4: JSON-IR protocol exchange with encrypted session_tok.",
            algebra="basic",
            final_ast=chosen_ast,
            stage5_attempts=[
                {
                    "attempt_number": 1,
                    "rejected_ast": rejected_ast_real,
                    "parsed_diagnostic": "Cannot build session_tok",
                },
                {
                    "attempt_number": 2,
                    "rejected_ast": rejected_ast_dup,
                    "parsed_diagnostic": "Cannot build session_tok",
                },
                {
                    "attempt_number": 3,
                    "rejected_ast": rejected_ast_noop,
                    "parsed_diagnostic": "Cannot build session_tok",
                },
            ],
        )
        think_block = "<think>\nAnalyze client_id, server_id, nonce_c, and session_tok in JSON-IR.\n</think>"
        sft_msgs, dpo_pairs = _build_sft_and_dpo_records(traj, think_block, target_format="json")

        assert len(sft_msgs) == 3
        assert len(dpo_pairs) == 1
        pair = dpo_pairs[0]
        assert not pair.chosen_response.startswith("<think>")
        assert not pair.rejected_response.startswith("<think>")
        chosen_body = json.loads(pair.chosen_response)
        rejected_body = json.loads(pair.rejected_response)

        # Executable herald_options MUST be preserved on BOTH sides (mirrored symmetrically for non-snowball errors)
        assert chosen_body.get("herald_options") == ["try-old-strands"]
        assert rejected_body.get("herald_options") == ["try-old-strands"]
        assert chosen_body.get("herald_comment") == rejected_body.get("herald_comment")
        assert pair.herald_identical is True
        assert pair.is_dh is False
        assert pair.error_category == "roletran_build"
        assert pair.chosen_body_sha256 != pair.rejected_body_sha256
        assert pair.code_diff_lines > 0
        assert pair.comment_delta_chars == 0
        assert pair.think_chosen_bias == 0

    def test_audit_think_for_dpo_leakage_detects_chosen_identifier_bias(self) -> None:
        chosen_scm = (
            '(herald "Leak Check")\n'
            "(defprotocol p basic\n"
            "  (defrole init\n"
            "    (vars (ch chan) (shared_nonce chosen_secret_key chosen_tag_var text))\n"
            "    (trace (send ch (cat shared_nonce chosen_secret_key chosen_tag_var)))))"
        )
        rejected_scm = (
            '(herald "Leak Check")\n'
            "(defprotocol p basic\n"
            "  (defrole init\n"
            "    (vars (ch chan) (shared_nonce rejected_legacy_var text))\n"
            "    (trace (send ch (cat shared_nonce rejected_legacy_var)))))"
        )

        biased_think = (
            "<think>\n"
            "We declare shared_nonce along with chosen_secret_key and chosen_tag_var to satisfy verification.\n"
            "</think>"
        )
        audit_biased = audit_think_for_dpo_leakage(biased_think, chosen_scm, rejected_scm, target_format="scm")
        assert audit_biased["chosen_only_id_hits"] == 2
        assert audit_biased["rejected_only_id_hits"] == 0
        assert audit_biased["think_chosen_bias"] == 2
        assert audit_biased["repetition_loop"] is None

        neutral_think = "<think>\nWe model shared_nonce inside the initiator role.\n</think>"
        audit_neutral = audit_think_for_dpo_leakage(neutral_think, chosen_scm, rejected_scm, target_format="scm")
        assert audit_neutral["think_chosen_bias"] == 0

        # JSON-IR target_format check
        chosen_json = json.dumps(_make_basic_ast("proto_a", include_second_flight=True))
        rejected_json = json.dumps(
            {
                "protocol_name": "proto_a",
                "message_algebra": "basic",
                "roles": [
                    {
                        "role_name": "client",
                        "variables": [
                            {"name": "ch", "sort": "chan"},
                            {"name": "client_id", "sort": "name"},
                            {"name": "legacy_token", "sort": "text"},
                        ],
                        "trace": [{"direction": "send", "channel": "ch", "message_term": "legacy_token"}],
                    }
                ],
                "skeletons": [],
            }
        )
        biased_json_think = "<think>\nWe model nonce_c and session_tok in JSON-IR.\n</think>"
        audit_json = audit_think_for_dpo_leakage(biased_json_think, chosen_json, rejected_json, target_format="json")
        assert audit_json["chosen_only_id_hits"] >= 2
        assert audit_json["rejected_only_id_hits"] == 0
        assert audit_json["think_chosen_bias"] >= 2


# ===========================================================================
# 5. Zero-Leakage Cluster Splitter, Audit Exporter & CLI Wiring
# ===========================================================================


class TestZeroLeakageSplitterAuditAndCLI:
    """Tests clustering, zero-leakage train/val splitting, negative leakage checks, runner & CLI."""

    def test_cluster_protocol_records_near_dups_multisection_and_families(self) -> None:
        shared_rfc_body = (
            "Section 4.1 Handshake Protocol Specification. The client transmits a client hello message "
            "containing protocol version random challenge bytes session identifier cipher suite list "
            "and compression methods. The server replies with server hello certificate server key exchange "
            "and server hello done before key confirmation finishes."
        )
        obsoleted_rfc_v1 = _make_sft_record(
            rfc_id="RFC 4346",
            protocol_name="tls_1_1_handshake",
            folder_name="rfc4346",
            prompt_body=shared_rfc_body + " Version 1.1 legacy padding rules apply.",
            algebra="diffie-hellman",
            rfc_title="Transport Layer Security 1.1",
        )
        obsoleted_rfc_v2 = _make_sft_record(
            rfc_id="RFC 5246",
            protocol_name="tls_1_2_handshake",
            folder_name="rfc5246",
            prompt_body=shared_rfc_body + " Version 1.2 updated hash suite applies.",
            algebra="diffie-hellman",
            rfc_title="Transport Layer Security 1.2",
        )
        multi_sec_a = _make_sft_record(
            rfc_id="3GPP TS 33.203",
            protocol_name="ims_auth",
            folder_name="3gpp_ts_33_203__auth",
            prompt_body="IMS SIP REGISTER carries Authorization header and digest parameters across CSCF hops.",
            algebra="basic",
            rfc_title="IMS Access Security Auth",
        )
        multi_sec_b = _make_sft_record(
            rfc_id="3GPP TS 33.203 AKA",
            protocol_name="ims_aka",
            folder_name="3gpp_ts_33_203__aka",
            prompt_body="HSS computes quintet RAND AUTN XRES CK IK for Milenage mutual subscriber challenge.",
            algebra="basic",
            rfc_title="IMS Access Security AKA",
        )
        noise_a = _make_sft_record(
            rfc_id="NOISE-INPSK1",
            protocol_name="noise_pattern_inpsk1",
            folder_name="noise_pattern_inpsk1",
            prompt_body="Initiator sends ephemeral static public keys then mixes pre-shared symmetric secret into chain.",
            algebra="diffie-hellman",
            rfc_title="Noise Pattern INpsk1",
        )
        noise_b = _make_sft_record(
            rfc_id="NOISE-INPSK2",
            protocol_name="noise_pattern_inpsk2",
            folder_name="noise_pattern_inpsk2",
            prompt_body="Responder transmits ciphertext payload authenticating remote static Diffie-Hellman exponent.",
            algebra="diffie-hellman",
            rfc_title="Noise Pattern INpsk2",
        )

        records = [obsoleted_rfc_v1, obsoleted_rfc_v2, multi_sec_a, multi_sec_b, noise_a, noise_b]

        # Without group_families: near-dups & multi-section cluster, Noise siblings remain distinct
        res_no_fam = cluster_protocol_records(records, group_families=False)
        clusters_no_fam = [set(c) for c in res_no_fam["clusters"]]
        assert {0, 1} in clusters_no_fam
        assert {2, 3} in clusters_no_fam
        assert any(4 in c and 5 not in c for c in clusters_no_fam)
        assert len(res_no_fam["near_duplicate_pairs"]) >= 1
        assert res_no_fam["near_duplicate_pairs"][0]["containment"] >= 0.80

        # With group_families=True: Noise siblings merge into one cluster
        res_with_fam = cluster_protocol_records(records, group_families=True)
        clusters_with_fam = [set(c) for c in res_with_fam["clusters"]]
        assert {0, 1} in clusters_with_fam
        assert {2, 3} in clusters_with_fam
        assert {4, 5} in clusters_with_fam

    def test_split_sft_and_dpo_zero_leakage_and_negative_leakage_detection(self) -> None:
        shared_body = (
            "Section 2 Mutual Authentication Exchange. Initiator sends identity freshness nonce and algorithm "
            "list to responder. Responder checks credentials computes keyed digest over transcript and replies "
            "with encrypted session key confirmation token."
        )
        sft_records = [
            # Cluster 0 (near-duplicate RFC pair, basic)
            _make_sft_record("RFC 2101", "proto_dup_a", "rfc2101", shared_body + " Revision alpha.", algebra="basic"),
            _make_sft_record("RFC 2102", "proto_dup_b", "rfc2102", shared_body + " Revision beta.", algebra="basic"),
            # Cluster 1 (multi-section 3GPP pair, basic)
            _make_sft_record(
                "3GPP-A",
                "aka_sec1",
                "3gpp_ts_33_203__auth",
                "Subscriber registers SIP URI with proxy call session control function using digest.",
                algebra="basic",
            ),
            _make_sft_record(
                "3GPP-B",
                "aka_sec2",
                "3gpp_ts_33_203__aka",
                "Home subscriber server delivers authentication vector quintet containing RAND AUTN XRES.",
                algebra="basic",
            ),
            # Cluster 2 (standalone basic)
            _make_sft_record(
                "RFC 5501",
                "kerb_ticket",
                "rfc5501",
                "Key distribution center issues ticket granting ticket encrypted under service master key.",
                algebra="basic",
            ),
            # Cluster 3 (DH standalone A)
            _make_sft_record(
                "RFC 6601",
                "edhoc_compact",
                "rfc6601",
                "Constrained IoT initiator sends CBOR ephemeral curve point and cipher suite identifier.",
                algebra="diffie-hellman",
            ),
            # Cluster 4 (DH standalone B)
            _make_sft_record(
                "RFC 7701",
                "ssh_kex",
                "rfc7701",
                "Secure shell transport negotiates Diffie-Hellman group exchange with host signature check.",
                algebra="diffie-hellman",
            ),
        ]
        dpo_records = [
            _make_dpo_record(rec, _make_scm_from_proto(rec["protocol_name"], algebra=rec["algebra"], include_key_input=False))
            for rec in sft_records
        ]

        split = split_sft_and_dpo_zero_leakage(
            sft_records=sft_records,
            dpo_records=dpo_records,
            val_ratio=0.35,
            seed=42,
            group_families=False,
        )
        assert split["sft_train"] and split["sft_val"]
        assert len(split["sft_train"]) + len(split["sft_val"]) == len(sft_records)
        assert len(split["dpo_train"]) + len(split["dpo_val"]) == len(dpo_records)

        # Entire clusters must remain intact on one side
        train_folders = {r["folder_name"] for r in split["sft_train"]}
        val_folders = {r["folder_name"] for r in split["sft_val"]}
        assert ({"rfc2101", "rfc2102"} <= train_folders) or ({"rfc2101", "rfc2102"} <= val_folders)
        assert ({"3gpp_ts_33_203__auth", "3gpp_ts_33_203__aka"} <= train_folders) or (
            {"3gpp_ts_33_203__auth", "3gpp_ts_33_203__aka"} <= val_folders
        )

        clean_audit = audit_dataset_hygiene(
            sft_records=split["sft_train"],
            dpo_records=split["dpo_train"],
            val_sft_records=split["sft_val"],
            val_dpo_records=split["dpo_val"],
            target_format="scm",
        )
        cross = clean_audit["cross_split_leakage"]
        assert clean_audit["leakage_free"] is True
        assert cross["leakage_free"] is True
        assert cross["exact_protocol_or_rfc_overlap_count"] == 0
        assert cross["multi_section_base_key_overlap_count"] == 0
        assert cross["high_shingle_containment_pair_count"] == 0
        assert cross["dpo_train_vs_sft_val_overlap_count"] == 0
        assert cross["dpo_val_vs_sft_train_overlap_count"] == 0

        # Negative test A: deliberately leak a near-duplicate across train/val
        leaky_near_dup_audit = audit_dataset_hygiene(
            sft_records=[sft_records[0], sft_records[4]],
            dpo_records=[dpo_records[0]],
            val_sft_records=[sft_records[1]],
            val_dpo_records=[],
            target_format="scm",
        )
        assert leaky_near_dup_audit["leakage_free"] is False
        assert leaky_near_dup_audit["cross_split_leakage"]["leakage_free"] is False
        assert leaky_near_dup_audit["cross_split_leakage"]["high_shingle_containment_pair_count"] >= 1

        # Negative test B: deliberately place a val protocol's DPO pair into train_dpo
        val_proto_dpo = split["dpo_val"][0]
        leaky_dpo_audit = audit_dataset_hygiene(
            sft_records=split["sft_train"],
            dpo_records=split["dpo_train"] + [val_proto_dpo],
            val_sft_records=split["sft_val"],
            val_dpo_records=split["dpo_val"][1:],
            target_format="scm",
        )
        assert leaky_dpo_audit["leakage_free"] is False
        assert leaky_dpo_audit["cross_split_leakage"]["leakage_free"] is False
        assert leaky_dpo_audit["cross_split_leakage"]["dpo_train_vs_sft_val_overlap_count"] >= 1

        # Negative test C: deliberately split multi-section siblings across train/val
        leaky_multisec_audit = audit_dataset_hygiene(
            sft_records=[sft_records[2]],
            dpo_records=[],
            val_sft_records=[sft_records[3]],
            val_dpo_records=[],
            target_format="scm",
        )
        assert leaky_multisec_audit["leakage_free"] is False
        assert leaky_multisec_audit["cross_split_leakage"]["multi_section_base_key_overlap_count"] >= 1

    def test_process_targets_end_to_end_exports_splits_audit_and_global_dpo_dedup(
        self,
        tmp_path: Path,
    ) -> None:
        run_dir = tmp_path / "run_batch"
        run_dir.mkdir(parents=True)

        # Build 4 distinct protocols (2 basic + 2 DH) plus 1 duplicate run of proto_alpha
        # to verify BOTH zero-leakage splits and global DPO deduplication when deduplicate=False.
        specs = [
            (
                "proto_alpha",
                "RFC 8101",
                "Alpha Symmetric Challenge",
                "basic",
                "Alpha client transmits fresh challenge nonce and checks symmetric encrypted token from server.",
            ),
            (
                "proto_alpha_copy",
                "RFC 8101",
                "Alpha Symmetric Challenge",
                "basic",
                "Alpha client transmits fresh challenge nonce and checks symmetric encrypted token from server.",
            ),
            (
                "proto_beta",
                "RFC 8102",
                "Beta Ticket Exchange",
                "basic",
                "Beta ticketing authority validates subscriber credential and issues authenticated bearer lease.",
            ),
            (
                "proto_gamma",
                "RFC 8103",
                "Gamma DH Agreement",
                "diffie-hellman",
                "Gamma initiator exchanges ephemeral exponential share over public wire with keyed MAC.",
            ),
            (
                "proto_delta",
                "RFC 8104",
                "Delta DH Tunnel",
                "diffie-hellman",
                "Delta tunnel peer negotiates group generator exponent and authenticates peer identity tag.",
            ),
        ]

        for folder, rfc_id, title, algebra, slice_txt in specs:
            p_dir = run_dir / folder
            p_dir.mkdir(parents=True)
            p_name = "proto_alpha" if folder.startswith("proto_alpha") else folder
            rejected_scm = _make_scm_from_proto(
                proto_name=p_name,
                algebra=algebra,
                herald_title=title,
                herald_extras="(algebra diffie-hellman)" if algebra == "diffie-hellman" else "",
                include_key_input=False,
            )
            traj = _make_trajectory(
                rfc_id=rfc_id,
                rfc_title=title,
                protocol_name=p_name,
                slice_text=slice_txt,
                algebra=algebra,
                stage5_attempts=[
                    {
                        "attempt_number": 1,
                        "rejected_scm": rejected_scm,
                        "parsed_diagnostic": "Received term cannot be fully destructured",
                    }
                ],
            )
            (p_dir / f"{p_name}_trajectory.json").write_text(json.dumps(traj, indent=2), encoding="utf-8")

        bundle_out = tmp_path / "bundle_out"
        generated = process_targets(
            target_paths=[run_dir],
            mode="deterministic",
            val_ratio=0.34,
            export_jsonl=True,
            deduplicate=False,
            bundle_dir=bundle_out,
            split_seed=42,
        )
        assert len(generated) == 5

        audit_path = bundle_out / "dataset_hygiene_audit.json"
        sft_train_path = bundle_out / "sft_train_split.jsonl"
        sft_val_path = bundle_out / "sft_val_split.jsonl"
        dpo_train_path = bundle_out / "dpo_train_split.jsonl"
        dpo_val_path = bundle_out / "dpo_val_split.jsonl"

        for expected_file in (audit_path, sft_train_path, sft_val_path, dpo_train_path, dpo_val_path):
            assert expected_file.exists(), f"Missing exported file: {expected_file}"

        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        assert audit["leakage_free"] is True
        assert audit["cross_split_leakage"]["leakage_free"] is True
        # Duplicate DPO row from proto_alpha_copy MUST be globally deduplicated
        assert audit["dpo_global_duplicates_dropped"] == 1

        sft_train = [json.loads(ln) for ln in sft_train_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        sft_val = [json.loads(ln) for ln in sft_val_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        dpo_train = [json.loads(ln) for ln in dpo_train_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        dpo_val = [json.loads(ln) for ln in dpo_val_path.read_text(encoding="utf-8").splitlines() if ln.strip()]

        assert len(sft_train) >= 1 and len(sft_val) >= 1
        assert len(sft_train) + len(sft_val) == 5
        assert len(dpo_train) >= 1 and len(dpo_val) >= 1
        # 5 protocols produced 5 DPO pairs, minus 1 global duplicate == 4 unique DPO pairs
        assert len(dpo_train) + len(dpo_val) == 4

    def test_cli_think_forwards_val_ratio_and_group_families_and_rejects_out_of_range(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        target_dir = tmp_path / "dummy_run"
        target_dir.mkdir(parents=True)

        captured_calls: List[Dict[str, Any]] = []

        def _fake_process_targets(**kwargs: Any) -> List[Path]:
            captured_calls.append(dict(kwargs))
            return []

        monkeypatch.setattr(think_cmd, "process_targets", _fake_process_targets)
        monkeypatch.setattr(
            think_cmd,
            "get_think_cost_summary",
            lambda: {"model": "deterministic", "calls": 0, "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost_usd": 0.0},
        )
        monkeypatch.setattr(think_cmd, "get_last_failed_jobs", lambda: [])

        monkeypatch.delenv("TERM", raising=False)
        monkeypatch.setattr(typer_rich_utils, "MAX_WIDTH", 220)
        monkeypatch.setattr(typer_rich_utils, "COLOR_SYSTEM", None)
        monkeypatch.setattr(typer_rich_utils, "FORCE_TERMINAL", False)
        runner = CliRunner(env={"COLUMNS": "220", "TERMINAL_WIDTH": "220", "NO_COLOR": "1"})
        ok_res = runner.invoke(
            app,
            [
                "think",
                str(target_dir),
                "--mode",
                "deterministic",
                "--no-visualize",
                "--val-ratio",
                "0.2",
                "--group-families",
            ],
        )
        assert ok_res.exit_code == 0, ok_res.output
        assert len(captured_calls) == 1
        assert captured_calls[0]["val_ratio"] == pytest.approx(0.2)
        assert captured_calls[0]["group_families"] is True

        bad_res = runner.invoke(
            app,
            [
                "think",
                str(target_dir),
                "--mode",
                "deterministic",
                "--no-visualize",
                "--val-ratio",
                "0.9",
            ],
        )
        assert bad_res.exit_code != 0
        assert len(captured_calls) == 1


# ===========================================================================
# 6. Prompt Guard Verification
# ===========================================================================


class TestPromptGuards:
    """Verifies prompts/06, 07, and 09 have zero YAML frontmatter and enforce systemic rules."""

    @pytest.mark.parametrize(
        "prompt_name",
        [
            PROMPT_COMPILER_REPAIR,
            PROMPT_THINK_SYNTHESIZER,
            PROMPT_THINK_SYNTHESIZER_JSON,
        ],
    )
    def test_prompts_have_zero_yaml_frontmatter(self, prompt_name: str) -> None:
        raw_text = (PROMPTS_DIR / prompt_name).read_text(encoding="utf-8")
        assert not raw_text.lstrip().startswith("---"), f"{prompt_name} must not contain YAML frontmatter"
        loaded = load_prompt(prompt_name)
        assert loaded.strip() == raw_text.strip()

    def test_prompt_06_has_anti_meta_comment_and_non_orig_listener_rules(self) -> None:
        text = load_prompt(PROMPT_COMPILER_REPAIR)
        assert "Zero Meta-Repair Commentary" in text
        assert "Repair:" in text
        assert "Attempt #" in text
        assert "cpsa4roletran" in text
        assert "non-orig <key> carried" in text

    def test_prompt_07_and_09_have_reasoning_budget_and_anti_looping_rules(self) -> None:
        for prompt_name in (PROMPT_THINK_SYNTHESIZER, PROMPT_THINK_SYNTHESIZER_JSON):
            text = load_prompt(prompt_name)
            assert "CONCISE, HIGH-DENSITY REASONING BUDGET" in text
            assert "ANTI-BLOAT & ANTI-LOOPING" in text
            assert "900" in text and "1,600" in text
            assert "nested-operator loops" in text

        json_text = load_prompt(PROMPT_THINK_SYNTHESIZER_JSON)
        assert "never write repair logs or meta-commentary into `herald_comment`" in json_text
