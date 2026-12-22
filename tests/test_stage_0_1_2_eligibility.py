"""Tests for hardened Stage 0, Stage 1, Stage 2 eligibility, --force override, 1-way defgoal skip, and macro _has_verify_op."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from rfc_llm.cli.resume import (
    CpsaRunOptions,
    _build_resume_command_string,
    _save_run_manifest_and_last_run,
    apply_manifest_cli_args,
)
from rfc_llm.document_ingestion.handshake_section_router import route_handshake_sections
from rfc_llm.document_ingestion.protocol_applicability_gate import (
    ProtocolApplicabilityReport,
    evaluate_protocol_applicability,
)
from rfc_llm.document_ingestion.rfc_header_filter import filter_rfc_header
from rfc_llm.document_ingestion.rfc_toc_parser import TOCSectionEntry
from rfc_llm.intermediate_representation.algebraic_sorts import CPSASortEnum
from rfc_llm.intermediate_representation.protocol_syntax_tree import (
    CPSAMacroDefinition,
    CPSAPreskeleton,
    CPSAProtocolRole,
    CPSAProtocolSpecification,
    CPSAStrandInstance,
    CPSATraceEvent,
    CPSAVariableDeclaration,
)
from rfc_llm.main_pipeline_orchestrator import (
    _extract_body_preview,
    run_rfc_translation_pipeline,
)
from rfc_llm.semantic_extraction.constrained_protocol_extractor import (
    extract_protocol_specification,
)
from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.verification_engine.mitre_goal_verifier import (
    execute_mitre_goal_verification,
    generate_mitre_goals_scm,
)
from rfc_llm.verification_engine.trajectory_metadata_exporter import (
    compute_quality_assessment,
)

_MITRE_BINARIES_AVAILABLE = all(
    p.exists()
    for p in (
        SYSTEM_CONFIG.CPSA4_BIN,
        SYSTEM_CONFIG.CPSA4ROLETRAN_BIN,
        SYSTEM_CONFIG.CPSA4SHAPES_BIN,
        SYSTEM_CONFIG.CPSA4GOALSAT_BIN,
    )
)


def _mock_llm_response(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50, total_tokens=150),
    )


def _make_rfc_text(
    *,
    category: str = "Standards Track",
    title: str = "Example Cryptographic Protocol",
    abstract: str = "This document defines an authenticated cryptographic handshake between client and server.",
    body_lines: list[str] | None = None,
    memo_header: str = "Status of This Memo",
    copyright_block: bool = False,
) -> str:
    header = [
        "Network Working Group                                          A. Author",
        "Request for Comments: 9990                                       Example",
        f"Category: {category:<50} May 2026",
        "",
        f"                    {title}",
        "",
        memo_header,
        "   Memo status text.",
        "",
    ]
    if copyright_block:
        header.extend([
            "Copyright Notice",
            "   Copyright (C) The Internet Society (1998).  All Rights Reserved.",
            "",
        ])
    header.extend(["Abstract", f"   {abstract}", ""])
    body = body_lines if body_lines is not None else [f"Line {i}: protocol specification text." for i in range(80)]
    return "\n".join(header + body)


# ---------------------------------------------------------------------------
# Stage 0: rfc_header_filter.py
# ---------------------------------------------------------------------------


def test_stage0_accepts_historic_and_formerly_blocked_titles():
    ssl3 = _make_rfc_text(
        category="Historic",
        title="The Secure Sockets Layer (SSL) Protocol Version 3.0",
        abstract="Defines the SSL 3.0 TLS-predecessor handshake protocol using certificates and session keys.",
    )
    res_ssl3 = filter_rfc_header(ssl3)
    assert res_ssl3.is_eligible is True
    assert res_ssl3.category == "Historic"

    for title, abstract in [
        (
            "Security Architecture for the Internet Protocol",
            "Defines IPsec Security Association frame authentication and encryption between sender and receiver.",
        ),
        (
            "Framework for Establishing a Secure Real-time Transport Protocol (SRTP)",
            "Defines DTLS-SRTP key derivation and SRTP session protection between client and server.",
        ),
        (
            "LDAP: Authentication Methods and Security Mechanisms",
            "Defines StartTLS, SASL, and digest authentication exchanges between client and server.",
        ),
    ]:
        res = filter_rfc_header(_make_rfc_text(title=title, abstract=abstract))
        assert res.is_eligible is True, f"Expected Stage 0 PASS for {title!r}, got {res.disqualification_reason}"


def test_stage0_rejects_bcp_junk_and_ambiguous_noise_terms():
    bcp = _make_rfc_text(category="Best Current Practice", title="TLS Best Practices")
    assert filter_rfc_header(bcp).is_eligible is False

    for title in [
        "Definitions of Managed Objects for IPsec",
        "A YANG Data Model for TLS",
        "IANA Considerations for OAuth Registry",
        "Requirements for Secure Routing",
        "Security Architecture Guidelines",
    ]:
        res = filter_rfc_header(
            _make_rfc_text(title=title, abstract="General descriptive text without protocol exchanges.")
        )
        assert res.is_eligible is False, f"Expected Stage 0 REJECT for {title!r}"

    # Ambiguous acronyms / names that caused false positives before tightening
    for abstract in [
        "Transfers Ethernet MAC addresses over IP networks for peer bridges.",
        "Written with Jose to document RTP payload timestamp fields for clients.",
        "Handles serial line noise recovery and dynamic provisioning messages.",
    ]:
        res = filter_rfc_header(
            _make_rfc_text(title="Generic Transport Utility", abstract=abstract)
        )
        assert res.is_eligible is False, f"Expected Stage 0 REJECT for noisy abstract: {abstract!r}"


def test_stage0_window_350_for_rfc_and_1200_for_non_rfc_and_new_vocab():
    # IETF RFC with crypto term only at line 600 (> 350) MUST be rejected
    late_crypto_rfc = _make_rfc_text(
        title="Generic Routing Notes",
        abstract="Describes routing prefix updates between peers.",
        body_lines=[f"Filler line {i}" for i in range(600)]
        + ["Security Considerations: deployments may use TLS authentication with a server."],
    )
    assert filter_rfc_header(late_crypto_rfc).is_eligible is False

    # Non-RFC spec with 500-line preamble (< 1200) and SDLS/AEAD/RFC 3161 terms MUST be accepted
    non_rfc = "\n".join(
        [
            "Document-ID: CCSDS-355.0-B-2",
            "Category: Standards Track",
            "Protocol-Title: Space Data Link Security Protocol",
            "",
        ]
        + [f"Frontmatter line {i}" for i in range(500)]
        + ["SDLS applies AEAD encryption and anti-replay protection to frames from sender to receiver."]
        + [f"Body line {i}" for i in range(40)]
    )
    res_nr = filter_rfc_header(non_rfc)
    assert res_nr.is_eligible is True
    assert res_nr.title == "Space Data Link Security Protocol"

    for term in ("SDLS", "AEAD", "PKCE", "DPoP", "C2PA", "HPKE", "RFC 3161"):
        doc = _make_rfc_text(
            title=f"Protocol Using {term}",
            abstract=f"Defines {term} message processing between sender and receiver.",
        )
        assert filter_rfc_header(doc).is_eligible is True, f"Expected {term} to pass Stage 0"


def test_stage0_title_extraction_skips_status_of_memo_and_copyright():
    l2f = _make_rfc_text(
        category="Historic",
        title='Cisco Layer Two Forwarding (Protocol) "L2F"',
        memo_header="Status of Memo",
        copyright_block=True,
        abstract="Defines L2F tunnel authentication using shared secret and nonce.",
    )
    res = filter_rfc_header(l2f)
    assert res.is_eligible is True
    assert res.title == 'Cisco Layer Two Forwarding (Protocol) "L2F"'


# ---------------------------------------------------------------------------
# Stage 1: protocol_applicability_gate.py & handshake_section_router.py
# ---------------------------------------------------------------------------


def test_stage1_report_defaults_and_ineligible_enforcement():
    # Backwards-compatible construction without new fields
    legacy = ProtocolApplicabilityReport(
        is_cryptographic_protocol=True,
        protocol_name="legacy_proto",
        participating_principals=["A", "B"],
        has_keys_or_nonces=True,
        rationale="OK",
    )
    assert legacy.protocol_class == "interactive_handshake"
    assert legacy.has_secure_channels is False

    # LLM returns is_cryptographic_protocol=True with protocol_class="ineligible" -> coerced False
    bad_payload = {
        "is_cryptographic_protocol": True,
        "protocol_class": "ineligible",
        "protocol_name": "bad_doc",
        "participating_principals": ["A", "B"],
        "has_keys_or_nonces": True,
        "has_secure_channels": False,
        "rationale": "Actually not eligible.",
    }
    with patch(
        "rfc_llm.document_ingestion.protocol_applicability_gate.complete_llm_request",
        return_value=_mock_llm_response(bad_payload),
    ):
        rep = evaluate_protocol_applicability(
            rfc_id="RFC 9991",
            title="Bad Doc",
            category="Informational",
            abstract="Short.",
            toc_entries=[],
            model="test/model",
            body_preview="Opening text preview for thin spec.",
        )
    assert rep.is_cryptographic_protocol is False
    assert rep.protocol_class == "ineligible"


def test_stage1_body_preview_injection_and_secure_channel_acceptance():
    captured_prompts: list[str] = []

    def _fake_complete(llm_kwargs, messages, **kwargs):
        captured_prompts.append(messages[-1]["content"])
        return _mock_llm_response(
            {
                "is_cryptographic_protocol": True,
                "protocol_class": "channel_layered_auth",
                "protocol_name": "oauth_demo",
                "participating_principals": ["Client", "AS", "RS"],
                "has_keys_or_nonces": False,
                "has_secure_channels": True,
                "rationale": "OAuth flow over HTTPS/TLS channels.",
            }
        )

    with patch(
        "rfc_llm.document_ingestion.protocol_applicability_gate.complete_llm_request",
        side_effect=_fake_complete,
    ):
        # Thin abstract + empty TOC -> body_preview IS injected
        rep = evaluate_protocol_applicability(
            rfc_id="MCP-1",
            title="OAuth Demo",
            category="Standards Track",
            abstract="Short abstract.",
            toc_entries=[],
            model="test/model",
            body_preview="UNIQUE_PREVIEW_TOKEN_XYZ",
        )
        assert rep.is_cryptographic_protocol is True
        assert rep.protocol_class == "channel_layered_auth"
        assert rep.has_secure_channels is True
        assert "UNIQUE_PREVIEW_TOKEN_XYZ" in captured_prompts[-1]

        # Rich abstract + >=3 TOC entries -> body_preview is omitted
        rich_toc = [
            TOCSectionEntry(section_id="1", title="Introduction"),
            TOCSectionEntry(section_id="2", title="Authorization Flow"),
            TOCSectionEntry(section_id="3", title="Security Considerations"),
        ]
        evaluate_protocol_applicability(
            rfc_id="RFC 9992",
            title="Rich Doc",
            category="Standards Track",
            abstract="A" * 160,
            toc_entries=rich_toc,
            model="test/model",
            body_preview="SHOULD_NOT_APPEAR_PREVIEW",
        )
        assert "SHOULD_NOT_APPEAR_PREVIEW" not in captured_prompts[-1]


def test_stage1_router_injects_protocol_class_hint():
    seen_prompt: list[str] = []

    def _fake_complete(llm_kwargs, messages, **kwargs):
        seen_prompt.append(messages[-1]["content"])
        return _mock_llm_response({"selected_section_ids": ["3", "4"], "rationale": "Frame processing & SA"})

    toc = [
        TOCSectionEntry(section_id="3", title="Service Definition"),
        TOCSectionEntry(section_id="4", title="Protocol Specification"),
    ]
    with patch(
        "rfc_llm.document_ingestion.handshake_section_router.complete_llm_request",
        side_effect=_fake_complete,
    ):
        selected = route_handshake_sections(
            rfc_id="CCSDS-355.0-B-2",
            protocol_name="SDLS",
            toc_entries=toc,
            model="test/model",
            protocol_class="link_layer_frame_security",
        )
    assert selected == ["3", "4"]
    assert "link_layer_frame_security" in seen_prompt[0]
    assert "Security Association" in seen_prompt[0]


def test_extract_body_preview_skips_boilerplate_and_toc():
    raw = (
        "\n\nNetwork Working Group\nRequest for Comments: 9999\nCategory: Standards Track\n\n"
        "Table of Contents\n   1. Introduction .... 1\n\n"
        "1. Introduction\nThis is the real opening specification body.\n"
    )
    pv = _extract_body_preview(raw, max_chars=200)
    assert pv.startswith("1. Introduction")
    assert "real opening specification body" in pv


# ---------------------------------------------------------------------------
# Stage 2 & --force override
# ---------------------------------------------------------------------------


def _sample_spec(is_verifiable: bool = True) -> CPSAProtocolSpecification:
    return CPSAProtocolSpecification(
        protocol_name="tiny_mac_proto",
        is_verifiable_protocol=is_verifiable,
        herald_comment="Tiny MAC test",
        roles=[
            CPSAProtocolRole(
                role_name="initiator",
                variables=[
                    CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                    CPSAVariableDeclaration(name="a", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="b", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="n", sort=CPSASortEnum.TEXT),
                ],
                trace=[
                    CPSATraceEvent(direction="send", channel="ch", message_term=["hash", "n", ["ltk", "a", "b"]]),
                ],
                inputs=["ch", "a", "b", ["ltk", "a", "b"]],
                unique_originating=["n"],
            ),
            CPSAProtocolRole(
                role_name="responder",
                variables=[
                    CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                    CPSAVariableDeclaration(name="a", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="b", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="n", sort=CPSASortEnum.TEXT),
                ],
                trace=[
                    CPSATraceEvent(direction="recv", channel="ch", message_term=["hash", "n", ["ltk", "a", "b"]]),
                ],
                inputs=["ch", "a", "b", ["ltk", "a", "b"]],
            ),
        ],
        auth_only_rationale="Authentication-only MAC check.",
        skeletons=[
            CPSAPreskeleton(
                protocol_name="tiny_mac_proto",
                variables=[
                    CPSAVariableDeclaration(name="a", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="b", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="n", sort=CPSASortEnum.TEXT),
                ],
                strands=[CPSAStrandInstance(role_name="responder", trace_length=1, variable_bindings={"a": "a", "b": "b", "n": "n"})],
                non_originating=[["ltk", "a", "b"]],
            )
        ],
    )


def test_stage2_extractor_force_mode_directive_and_override():
    seen_prompt: list[str] = []
    spec_payload = _sample_spec(is_verifiable=False).model_dump()

    def _fake_complete(llm_kwargs, messages, **kwargs):
        seen_prompt.append(messages[-1]["content"])
        return _mock_llm_response(spec_payload)

    with patch(
        "rfc_llm.semantic_extraction.constrained_protocol_extractor.complete_llm_request",
        side_effect=_fake_complete,
    ):
        spec = extract_protocol_specification(
            verbatim_slice="Tiny spec text",
            protocol_name="tiny_mac_proto",
            principals=["initiator", "responder"],
            model="test/model",
            protocol_class="link_layer_frame_security",
            force=True,
        )
    assert "Protocol Class: link_layer_frame_security" in seen_prompt[0]
    assert "FORCE MODE ACTIVE" in seen_prompt[0]
    assert spec.is_verifiable_protocol is True
    assert len(spec.roles) == 2


def test_pipeline_force_bypasses_stage0_and_stage1_and_threads_protocol_class(tmp_path: Path):
    tiny_doc = tmp_path / "tiny_auth.txt"
    tiny_doc.write_text("Requirements for tiny auth\nA sends MAC(k, n) to B.\n", encoding="utf-8")

    rejected_report = ProtocolApplicabilityReport(
        is_cryptographic_protocol=False,
        protocol_class="ineligible",
        protocol_name="tiny_mac_proto",
        participating_principals=["initiator", "responder"],
        has_keys_or_nonces=True,
        rationale="Too short.",
    )
    with patch(
        "rfc_llm.main_pipeline_orchestrator.evaluate_protocol_applicability",
        return_value=rejected_report,
    ) as mock_eval, patch(
        "rfc_llm.main_pipeline_orchestrator.route_handshake_sections",
        return_value=["FULL_BODY"],
    ) as mock_route, patch(
        "rfc_llm.main_pipeline_orchestrator.extract_protocol_specification",
        side_effect=RuntimeError("STOP_AT_STAGE2"),
    ) as mock_extract:
        summary = run_rfc_translation_pipeline(
            rfc_file_path=tiny_doc,
            output_dir=tmp_path / "out_force",
            router_model="test/model",
            extraction_model="test/model",
            force=True,
        )
    # Reached Stage 2 despite failing Stage 0 (<30 lines + "requirements for") and Stage 1 ("ineligible")
    assert mock_eval.called
    assert mock_route.call_args.kwargs["protocol_class"] == "ineligible"
    assert mock_extract.call_args.kwargs["protocol_class"] == "ineligible"
    assert mock_extract.call_args.kwargs["force"] is True
    assert "STOP_AT_STAGE2" in (summary.error_message or "")


def test_cli_resume_round_trips_force_flag(tmp_path: Path):
    target = tmp_path / "spec.txt"
    target.write_text("spec", encoding="utf-8")
    run_dir = tmp_path / "run_1"
    opts = CpsaRunOptions(target_paths=[str(target)], force=True, tier0_eligible_only=True)
    cmd = _build_resume_command_string(run_dir, [target], opts)
    assert "--force" in cmd
    manifest_path, _, _ = _save_run_manifest_and_last_run(run_dir, tmp_path, [target], opts, [target])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["cli_args"]["force"] is True
    restored = CpsaRunOptions()
    apply_manifest_cli_args(restored, manifest["cli_args"])
    assert restored.force is True


# ---------------------------------------------------------------------------
# Downstream 1-way defgoal skip & macro-expanded _has_verify_op
# ---------------------------------------------------------------------------


def test_mitre_goal_verifier_skips_auto_peer_auth_for_send_only_role(tmp_path: Path):
    scm_text = """
(herald "SDLS 1-way test")
(defprotocol sdls-oneway basic
  (defrole sender
    (vars (ch chan) (a b name) (m data) (k skey))
    (trace (send ch (enc m k)))
    (uniq-orig m)
    (non-orig k))
  (defrole receiver
    (vars (ch chan) (a b name) (m data) (k skey))
    (trace (recv ch (enc m k)))
    (non-orig k)))
(defskeleton sdls-oneway
  (vars (a b name) (m data) (k skey))
  (defstrand sender 1 (a a) (b b) (m m) (k k))
  (non-orig k))
(defskeleton sdls-oneway
  (vars (a b name) (m data) (k skey))
  (defstrand receiver 1 (a a) (b b) (m m) (k k))
  (non-orig k))
(defskeleton sdls-oneway
  (vars (a b name) (m data) (k skey))
  (defstrand sender 1 (a a) (b b) (m m) (k k))
  (deflistener m)
  (non-orig k))
"""
    scm_path = tmp_path / "sdls_oneway.scm"
    scm_path.write_text(scm_text.strip() + "\n", encoding="utf-8")
    goals_text, goal_specs = generate_mitre_goals_scm(scm_path)
    names = [g["goal_name"] for g in goal_specs]
    assert "auto_auth_sender" not in names
    assert "auto_agreement_sender" not in names
    assert "auto_auth_receiver" in names
    assert "auto_secrecy_sender" in names
    assert "(defgoal sdls-oneway" in goals_text

    if _MITRE_BINARIES_AVAILABLE:
        report = execute_mitre_goal_verification(scm_path, output_dir=tmp_path)
        assert report.goals_count >= 2
        assert report.overall_status == "ALL_SATISFIED"


def test_quality_assessment_expands_macros_for_recv_verification():
    spec = CPSAProtocolSpecification.model_validate(
        {
            "protocol_name": "macro_verify_proto",
            "macros": [
                {
                    "name": "auth_tag",
                    "params": ["key", "val"],
                    "body": ["hash", "\"TAG\"", "key", "val"],
                    "rfc_field": "test",
                }
            ],
            "roles": [
                {
                    "role_name": "sender",
                    "variables": [
                        {"name": "ch", "sort": "chan"},
                        {"name": "n", "sort": "text"},
                        {"name": "k", "sort": "skey"},
                    ],
                    "trace": [
                        {"direction": "send", "channel": "ch", "message_term": ["auth_tag", "k", "n"]},
                    ],
                    "inputs": ["ch", "k"],
                    "unique_originating": ["n"],
                },
                {
                    "role_name": "receiver",
                    "variables": [
                        {"name": "ch", "sort": "chan"},
                        {"name": "n", "sort": "text"},
                        {"name": "k", "sort": "skey"},
                    ],
                    "trace": [
                        {"direction": "recv", "channel": "ch", "message_term": ["auth_tag", "k", "n"]},
                    ],
                    "inputs": ["ch", "k"],
                },
            ],
            "skeletons": [],
        }
    )
    shapes_analysis = {
        "per_preskeleton_outcomes": [
            {
                "skeleton_type": "participant_pov",
                "realized_shapes_count": 1,
                "initial_strand_count": 1,
                "min_strands_in_realized_shape": 2,
                "max_strands_in_realized_shape": 2,
            }
        ]
    }
    qa = compute_quality_assessment(
        solver_passed=True,
        roletran_passed=True,
        has_cryptographic_primitives=True,
        shapes_analysis=shapes_analysis,
        stage5_attempts_count=0,
        stage6_attempts_count=0,
        final_spec=spec,
    )
    assert "UNVERIFIED_OPAQUE_RECV_STUB" not in qa["modeling_defects"]
