"""Integration tests for Main Pipeline Orchestrator."""

import pytest
from pathlib import Path
from unittest.mock import patch, MagicMock

from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.main_pipeline_orchestrator import run_rfc_translation_pipeline
from rfc_llm.document_ingestion.protocol_applicability_gate import ProtocolApplicabilityReport
from rfc_llm.intermediate_representation.algebraic_sorts import CPSASortEnum
from rfc_llm.intermediate_representation.protocol_syntax_tree import (
    CPSAVariableDeclaration,
    CPSATraceEvent,
    CPSAProtocolRole,
    CPSAStrandInstance,
    CPSAPreskeleton,
    CPSAProtocolSpecification,
)


@pytest.fixture
def mock_valid_spec() -> CPSAProtocolSpecification:
    return CPSAProtocolSpecification(
        protocol_name="orch_test_proto",
        herald_comment="Pipeline Orchestrator Verification Spec",
        roles=[
            CPSAProtocolRole(
                role_name="init",
                variables=[
                    CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                    CPSAVariableDeclaration(name="n", sort=CPSASortEnum.TEXT),
                    CPSAVariableDeclaration(name="k", sort=CPSASortEnum.AKEY),
                ],
                trace=[
                    CPSATraceEvent(direction="send", channel="ch", message_term=["enc", "n", "k"]),
                    CPSATraceEvent(direction="recv", channel="ch", message_term="n"),
                ],
                inputs=["ch", "k"],
                outputs=["n"],
                unique_originating=["n"],
            ),
            CPSAProtocolRole(
                role_name="resp",
                variables=[
                    CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                    CPSAVariableDeclaration(name="n", sort=CPSASortEnum.TEXT),
                    CPSAVariableDeclaration(name="k", sort=CPSASortEnum.AKEY),
                ],
                trace=[
                    CPSATraceEvent(direction="recv", channel="ch", message_term=["enc", "n", "k"]),
                    CPSATraceEvent(direction="send", channel="ch", message_term="n"),
                ],
                inputs=["ch", ["invk", "k"]],
                outputs=["n"],
            ),
        ],
        skeletons=[
            CPSAPreskeleton(
                protocol_name="orch_test_proto",
                variables=[
                    CPSAVariableDeclaration(name="n", sort=CPSASortEnum.TEXT),
                    CPSAVariableDeclaration(name="k", sort=CPSASortEnum.AKEY),
                ],
                strands=[
                    CPSAStrandInstance(role_name="init", trace_length=2, variable_bindings={"k": "k", "n": "n"}),
                ],
                non_originating=[["invk", "k"]],
                unique_originating=["n"],
                comment="Initiator Point of View",
            ),
        ],
    )


def test_pipeline_rejects_ineligible_rfc(tmp_path: Path):
    """Pipeline immediately halts on administrative or MIB documents at Stage 1a without creating dead RFC folders."""
    import json
    mib_rfc_path = SYSTEM_CONFIG.RFCS_DIR / "rfc2358.txt"
    if not mib_rfc_path.is_file():
        mib_rfc_path = tmp_path / "rfc2358.txt"
        mib_rfc_path.write_text(
            "Network Working Group                                        J. Flick\n"
            "Request for Comments: 2358                            Hewlett-Packard\n"
            "Category: Standards Track                                   June 1998\n\n\n"
            "          Definitions of Managed Objects for the Ethernet-like\n"
            "                            Interface Types\n\n"
            "Abstract\n\n"
            "   This memo defines a portion of the Management Information Base (MIB)\n"
            "   for use with network management protocols in the Internet community.\n\n"
            + "   MIB managed objects definition body.\n" * 60,
            encoding="utf-8",
        )
    rfc_out = tmp_path / "rfc2358_out"
    summary = run_rfc_translation_pipeline(
        rfc_file_path=mib_rfc_path,
        output_dir=rfc_out,
    )
    assert summary.is_eligible is False
    assert summary.build_successful is False
    assert not rfc_out.exists()
    assert any(k in (summary.error_message or "").lower() for k in ["mib", "managed objects"])
    idx_data = json.loads((tmp_path / "metadata_index.json").read_text(encoding="utf-8"))
    assert idx_data["total_ineligible_filtered"] == 1
    assert idx_data["rfc_directories"] == []


_MITRE_BINARIES_AVAILABLE = all(
    bin_path.exists()
    for bin_path in (
        SYSTEM_CONFIG.CPSA4_BIN,
        SYSTEM_CONFIG.CPSA4ROLETRAN_BIN,
        SYSTEM_CONFIG.CPSA4SHAPES_BIN,
        SYSTEM_CONFIG.CPSA4INIT_BIN,
    )
)


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_pipeline_e2e_successful_synthesis_and_build(tmp_path: Path, mock_valid_spec: CPSAProtocolSpecification):
    """Pipeline successfully synthesizes and verifies all MITRE shapes when given an eligible RFC."""
    rfc_source = tmp_path / "rfc9999.txt"
    rfc_source.write_text(
        "Network Working Group                                          J. Doe\n"
        "Request for Comments: 9999                                        MITRE\n"
        "Category: Standards Track                                September 2026\n\n\n"
        "                    A Secure Protocol Specification\n\n"
        "Abstract\n\n"
        "   This document specifies an interactive cryptographic protocol.\n\n"
        "Table of Contents\n\n"
        "   1. Introduction .................................................... 2\n"
        "   2. Protocol Handshake ............................................. 3\n\n"
        "1. Introduction\n\n"
        + "   Detailed protocol background and security model.\n" * 40 +
        "\n2. Protocol Handshake\n\n"
        "   Alice sends an encrypted nonce to Bob. Bob decrypts and returns it.\n"
        + "   Additional protocol details.\n" * 40,
        encoding="utf-8",
    )

    mock_app_report = ProtocolApplicabilityReport(
        is_cryptographic_protocol=True,
        protocol_name="orch_test_proto",
        participating_principals=["init", "resp"],
        has_keys_or_nonces=True,
        rationale="Clear cryptographic authentication handshake.",
    )

    with patch("rfc_llm.main_pipeline_orchestrator.evaluate_protocol_applicability", return_value=mock_app_report), \
         patch("rfc_llm.main_pipeline_orchestrator.route_handshake_sections", return_value=["2"]), \
         patch("rfc_llm.main_pipeline_orchestrator.extract_protocol_specification", return_value=mock_valid_spec):

        summary = run_rfc_translation_pipeline(
            rfc_file_path=rfc_source,
            output_dir=tmp_path / "rfc9999_out",
        )

        assert summary.is_eligible is True
        assert summary.roletran_passed is True
        assert summary.build_successful is True
        assert summary.build_artifacts is not None
        assert summary.build_artifacts.shapes_graph_xhtml_path.exists()
        assert summary.build_artifacts.shapes_txt_path.exists()
        assert summary.build_artifacts.shapes_count >= 1
        assert summary.trajectory_json_path is not None
        assert summary.trajectory_json_path.exists()
        assert summary.quality_tier in ("GOLD", "SILVER", "BRONZE")

        import json
        traj = json.loads(summary.trajectory_json_path.read_text(encoding="utf-8"))
        assert "models_used" not in traj
        assert "stage5_preflight_gate" in traj
        assert "stage6_cpsa4_solver" in traj
        assert "exploration_telemetry_from_txt" in traj["stage6_cpsa4_solver"]
        assert "shapes_analysis_from_shapes_txt" in traj["stage6_cpsa4_solver"]
        assert "quality_assessment" in traj
        assert traj["final_verified_output"]["final_scm_with_header"].startswith(";;; [RFC-ID:")

        master_index = tmp_path / "metadata_index.json"
        assert master_index.exists()
        idx_payload = json.loads(master_index.read_text(encoding="utf-8"))
        assert str(summary.trajectory_json_path.resolve()) in idx_payload["metadata_json_files"]
        assert str((tmp_path / "rfc9999_out").resolve()) in idx_payload["rfc_directories"]


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_pipeline_resumes_from_mid_rfc_stage2_checkpoint(tmp_path: Path, mock_valid_spec: CPSAProtocolSpecification):
    """When resume_checkpoint=True and verbatim_slice.txt + initial_ast.json exist on disk,
    Stage 1 and Stage 2 LLM calls are skipped and synthesis resumes directly at Stage 3-6.
    """
    import json

    rfc_source = tmp_path / "rfc9998.txt"
    rfc_source.write_text(
        "Request for Comments: 9998\nCategory: Standards Track\n\n"
        "                    Resumable Protocol Specification\n\n"
        "1. Handshake\n   Alice and Bob exchange nonces.\n",
        encoding="utf-8",
    )
    rfc_out = tmp_path / "rfc9998"
    rfc_out.mkdir(parents=True, exist_ok=True)
    (rfc_out / "verbatim_slice.txt").write_text("1. Handshake\n   Alice and Bob exchange nonces.\n", encoding="utf-8")
    (rfc_out / "intake_checkpoint.json").write_text(
        json.dumps(
            {
                "rfc_id": "RFC 9998",
                "protocol_title": "Resumable Protocol Specification",
                "final_protocol_name": "orch_test_proto",
                "participating_principals": ["init", "resp"],
                "intake_rationale": "Interactive cryptographic handshake.",
                "target_sections": ["1"],
            }
        ),
        encoding="utf-8",
    )
    (rfc_out / "initial_ast.json").write_text(mock_valid_spec.model_dump_json(indent=2), encoding="utf-8")

    with patch("rfc_llm.main_pipeline_orchestrator.evaluate_protocol_applicability", side_effect=AssertionError("Stage 1c should be skipped on checkpoint resume")), \
         patch("rfc_llm.main_pipeline_orchestrator.route_handshake_sections", side_effect=AssertionError("Stage 1d should be skipped on checkpoint resume")), \
         patch("rfc_llm.main_pipeline_orchestrator.extract_protocol_specification", side_effect=AssertionError("Stage 2 should be skipped on checkpoint resume")):

        summary = run_rfc_translation_pipeline(
            rfc_file_path=rfc_source,
            output_dir=rfc_out,
            run_root_dir=tmp_path,
            resume_checkpoint=True,
        )

        assert summary.is_eligible is True
        assert summary.roletran_passed is True
        assert summary.build_successful is True
        assert summary.trajectory_json_path is not None and summary.trajectory_json_path.exists()


