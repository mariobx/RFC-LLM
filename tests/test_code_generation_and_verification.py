"""Unit and Integration Tests for Code Generation and Verification Engine."""

import pytest
import shutil
from pathlib import Path

from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.intermediate_representation.algebraic_sorts import CPSASortEnum
from rfc_llm.intermediate_representation.protocol_syntax_tree import (
    CPSAVariableDeclaration,
    CPSATraceEvent,
    CPSAProtocolRole,
    CPSAStrandInstance,
    CPSAPreskeleton,
    CPSAProtocolSpecification,
)
from rfc_llm.code_generation.cpsa_scheme_emitter import emit_cpsa_scheme
from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.verification_engine.roletran_executability_gate import verify_role_executability

_MITRE_BINARIES_AVAILABLE = all(
    bin_path.exists()
    for bin_path in (
        SYSTEM_CONFIG.CPSA4_BIN,
        SYSTEM_CONFIG.CPSA4JSON_BIN,
        SYSTEM_CONFIG.CPSA4ROLETRAN_BIN,
        SYSTEM_CONFIG.CPSA4SHAPES_BIN,
        SYSTEM_CONFIG.CPSA4INIT_BIN,
    )
)
from rfc_llm.verification_engine.mitre_build_orchestrator import execute_mitre_make_build


@pytest.fixture
def valid_unilateral_spec() -> CPSAProtocolSpecification:
    """A valid, executable unilateral authentication protocol with channels and inputs/outputs."""
    return CPSAProtocolSpecification(
        protocol_name="unilateral_auth",
        herald_comment="Unilateral Authentication Test Suite",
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
                protocol_name="unilateral_auth",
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


@pytest.fixture
def unexecutable_spec() -> CPSAProtocolSpecification:
    """An unexecutable protocol where the responder tries to send a nonce it cannot decrypt."""
    return CPSAProtocolSpecification(
        protocol_name="broken_protocol",
        roles=[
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
                inputs=["ch"],  # Missing decryption key (invk k)
                outputs=["n"],
            ),
        ],
    )


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_scheme_emitter_generates_valid_scm(tmp_path: Path, valid_unilateral_spec: CPSAProtocolSpecification):
    scm_path = emit_cpsa_scheme(valid_unilateral_spec, tmp_path)
    assert scm_path.exists()
    assert scm_path.suffix == ".scm"

    with open(scm_path, "r", encoding="utf-8") as f:
        content = f.read()

    assert "(defprotocol unilateral_auth basic" in content
    assert "(defrole init" in content
    assert "(defskeleton unilateral_auth" in content


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_roletran_gate_accepts_valid_protocol(tmp_path: Path, valid_unilateral_spec: CPSAProtocolSpecification):
    scm_path = emit_cpsa_scheme(valid_unilateral_spec, tmp_path)
    result = verify_role_executability(scm_path)

    assert result.is_executable is True
    assert result.error_diagnostic is None
    assert result.procedural_defproc_code is not None
    assert "(defproc init" in result.procedural_defproc_code


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_roletran_gate_rejects_unexecutable_protocol(tmp_path: Path, unexecutable_spec: CPSAProtocolSpecification):
    scm_path = emit_cpsa_scheme(unexecutable_spec, tmp_path)
    result = verify_role_executability(scm_path)

    assert result.is_executable is False
    assert result.error_diagnostic is not None
    assert "Received term cannot be fully destructured" in result.error_diagnostic


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_mitre_build_orchestrator_compiles_artifacts(tmp_path: Path, valid_unilateral_spec: CPSAProtocolSpecification):
    scm_path = emit_cpsa_scheme(valid_unilateral_spec, tmp_path)
    artifacts = execute_mitre_make_build(scm_path, tmp_path)

    assert artifacts.trace_txt_path.exists()
    assert artifacts.shapes_txt_path.exists()
    assert artifacts.full_graph_xhtml_path.exists()
    assert artifacts.shapes_graph_xhtml_path.exists()
    assert artifacts.shapes_count >= 1


def test_compiler_diagnostic_repair_patches_spec(monkeypatch, tmp_path: Path, unexecutable_spec: CPSAProtocolSpecification):
    """Test that repair engine retrieves manual guidance and returns an executable specification."""
    import copy
    from unittest.mock import MagicMock
    from rfc_llm.verification_engine.compiler_diagnostic_repair import repair_protocol_specification

    # Fix the missing decryption key in the role inputs
    repaired = copy.deepcopy(unexecutable_spec)
    repaired.roles[0].inputs.append(["invk", "k"])

    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock(message=MagicMock(content=repaired.model_dump_json()))]
    monkeypatch.setattr("litellm.completion", lambda **kwargs: mock_resp)

    repaired_spec = repair_protocol_specification(
        failing_spec=unexecutable_spec,
        error_diagnostic="Received term cannot be fully destructured: (enc n k)",
        verbatim_slice="Initiator sends {n}_k to responder. Responder decrypts with invk(k).",
        failure_stage="roletran",
        model="mock_model",
    )

    assert ["invk", "k"] in repaired_spec.roles[0].inputs
    if _MITRE_BINARIES_AVAILABLE:
        scm_path = emit_cpsa_scheme(repaired_spec, tmp_path)
        res = verify_role_executability(scm_path)
        assert res.is_executable is True


def test_cpsa_term_desugaring_and_validation():
    """Verify that foreign operators are desugared and unknown operators are strictly rejected."""
    # 1. Foreign operator desugaring: aenc, senc, sign -> enc; mac, hmac -> hash
    event = CPSATraceEvent(
        direction="send",
        channel="ch",
        message_term=["aenc", ["mac", "secret", "tag"], "pubkey"],
    )
    assert event.message_term == ["enc", ["hash", "secret", "tag"], "pubkey"]

    # 2. Unknown operator rejection
    with pytest.raises(ValueError, match="Unknown operator keyword 'foreign_op'"):
        CPSATraceEvent(
            direction="send",
            channel="ch",
            message_term=["foreign_op", "payload"],
        )


def test_cpsa_operator_arity_enforcement():
    """Verify that operator arities from MITRE CPSA Tables 10.3 and 10.5 are strictly enforced."""
    # (enc) requires at least 2 arguments: payload + key
    with pytest.raises(ValueError, match="Operator 'enc' at 'term' expects at least 2 arguments"):
        from rfc_llm.intermediate_representation.cpsa_grammar import validate_cpsa_term_syntax
        validate_cpsa_term_syntax(["enc", "payload_only"])

    # (invk) requires exactly 1 argument
    with pytest.raises(ValueError, match="Operator 'invk' at 'term' expects exactly 1 arguments"):
        from rfc_llm.intermediate_representation.cpsa_grammar import validate_cpsa_term_syntax
        validate_cpsa_term_syntax(["invk", "key1", "key2"])

    # (ltk) requires exactly 2 arguments
    with pytest.raises(ValueError, match="Operator 'ltk' at 'term' expects exactly 2 arguments"):
        from rfc_llm.intermediate_representation.cpsa_grammar import validate_cpsa_term_syntax
        validate_cpsa_term_syntax(["ltk", "key1"])


def test_basic_algebra_forbids_diffie_hellman_operators():
    """Verify that protocol with 'basic' algebra rejects Diffie-Hellman operators in trace or declarations."""
    # exp operator under basic algebra must fail
    with pytest.raises(ValueError, match="Diffie-Hellman operator 'exp'"):
        CPSAProtocolSpecification(
            protocol_name="dh_in_basic",
            message_algebra="basic",
            roles=[
                CPSAProtocolRole(
                    role_name="client",
                    variables=[
                        CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                        CPSAVariableDeclaration(name="x", sort=CPSASortEnum.DATA),
                    ],
                    trace=[
                        CPSATraceEvent(
                            direction="send",
                            channel="ch",
                            message_term=["exp", "gen", "x"],
                        ),
                    ],
                )
            ],
        )


def test_ensure_three_point_of_view_skeletons():
    """Verify that ensure_three_point_of_view_skeletons guarantees distinct pure POV and secrecy skeletons."""
    from rfc_llm.semantic_extraction.constrained_protocol_extractor import ensure_three_point_of_view_skeletons

    spec = CPSAProtocolSpecification(
        protocol_name="test_proto",
        roles=[
            CPSAProtocolRole(
                role_name="client",
                variables=[CPSAVariableDeclaration(name="s", sort=CPSASortEnum.DATA)],
                trace=[CPSATraceEvent(direction="send", message_term="s")],
                unique_originating=["s"],
            ),
            CPSAProtocolRole(
                role_name="server",
                variables=[CPSAVariableDeclaration(name="s", sort=CPSASortEnum.DATA)],
                trace=[CPSATraceEvent(direction="recv", message_term="s")],
            ),
        ],
        skeletons=[
            CPSAPreskeleton(
                protocol_name="test_proto",
                strands=[CPSAStrandInstance(role_name="client", variable_bindings={"s": "s"})],
                listeners=["s"],
            )
        ],
    )

    updated = ensure_three_point_of_view_skeletons(spec)
    assert len(updated.skeletons) == 3
    # Skeletons 1 & 2 must be pure POV skeletons without listeners
    assert updated.skeletons[0].strands[0].role_name == "client"
    assert updated.skeletons[0].listeners == []
    assert updated.skeletons[1].strands[0].role_name == "server"
    assert updated.skeletons[1].listeners == []
    # Skeleton 3 must be a secrecy listener skeleton
    assert updated.skeletons[2].listeners == ["s"]

    # Test case 2: LLM specifies primary_secrecy_goals with an arbitrary name not matching any keywords/regex
    spec_semantic = CPSAProtocolSpecification(
        protocol_name="test_proto_semantic",
        primary_secrecy_goals=["arbitrary_token"],
        roles=[
            CPSAProtocolRole(
                role_name="alice",
                variables=[CPSAVariableDeclaration(name="arbitrary_token", sort=CPSASortEnum.DATA)],
                trace=[CPSATraceEvent(direction="send", message_term="arbitrary_token")],
                unique_originating=["arbitrary_token"],
            ),
            CPSAProtocolRole(
                role_name="bob",
                variables=[CPSAVariableDeclaration(name="arbitrary_token", sort=CPSASortEnum.DATA)],
                trace=[CPSATraceEvent(direction="recv", message_term="arbitrary_token")],
            ),
        ],
        skeletons=[],
    )
    updated_semantic = ensure_three_point_of_view_skeletons(spec_semantic)
    assert len(updated_semantic.skeletons) == 3
    assert updated_semantic.skeletons[0].strands[0].role_name == "alice"
    assert updated_semantic.skeletons[0].listeners == []
    assert updated_semantic.skeletons[1].strands[0].role_name == "bob"
    assert updated_semantic.skeletons[1].listeners == []
    assert updated_semantic.skeletons[2].listeners == ["arbitrary_token"]
    assert updated_semantic.skeletons[2].strands[0].role_name == "alice"


def test_nous_portal_llm_kwargs_routing():
    """Verify that nous/ prefixed models are mapped to OpenAI-compatible Nous inference endpoints."""
    from rfc_llm.system_config import SYSTEM_CONFIG

    kwargs_claude = SYSTEM_CONFIG.get_llm_kwargs("nous/anthropic/claude-3.5-sonnet")
    assert kwargs_claude["model"] == "openai/anthropic/claude-3.5-sonnet"
    assert kwargs_claude["api_base"] == "https://inference-api.nousresearch.com/v1"

    kwargs_deepseek = SYSTEM_CONFIG.get_llm_kwargs("nous/deepseek/deepseek-chat")
    assert kwargs_deepseek["model"] == "openai/deepseek/deepseek-chat"
    assert kwargs_deepseek["api_base"] == "https://inference-api.nousresearch.com/v1"


def test_clean_rag_diagnostic_query_sanitization():
    """Verify that compiler error messages strip local paths, line numbers, and output clean domain queries."""
    from rfc_llm.verification_engine.compiler_diagnostic_repair import fallback_sanitize_diagnostic_query

    # Test solver unbound identifier error from make output
    make_err = "MITRE build failed for tls_1_2_shapes.xhtml: tls_1_2.scm:72:6: Identifier server_hello_done unknown\nmake: *** [cpsa4.mk:8: tls_1_2.txt] Error 1"
    q1 = fallback_sanitize_diagnostic_query(make_err, "solver")
    assert "tls_1_2" not in q1
    assert "shapes.xhtml" not in q1
    assert ".scm" not in q1

    # Test roletran Cannot build error
    roletran_err = "Cannot build (cat client_random session_id)"
    q2 = fallback_sanitize_diagnostic_query(roletran_err, "roletran")
    assert "Cannot build" in q2
    assert "client_random" not in q2


