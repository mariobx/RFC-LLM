"""Comprehensive Regression Test Suite for All 7 `/grill-me` Hardening Pillars + Compiler-Mutant DPO.

Covers:
1. Runtime economics: reasoning_effort step-down, cloud streaming + safe max_tokens cap, USD budget circuit breaker.
2. First-class executable heralds in IR, `.scm`, functional SHA-256, and DPO (mirroring vs real diff).
3. Honest `inputs` (zero silent private/secret key injection) & cross-role secret isolation Pydantic validator.
4. Stage 5/6 anti-weakening cryptographic regression guardrail (`audit_repair_crypto_regression`).
5. Faithful ingestion: `Security Considerations` auto-inclusion, code-fence-aware slicer, `--rfc-style` fidelity audit.
6. Live MITRE `defgoal` + `cpsa4goalsat` engine (Lowe MITM detection, non-vacuous secrecy vs `SECRECY_VACUOUS`, `modeling_defects` vs `protocol_findings`).
7. Zero-shortcut DPO anti-cheating gate, live MITRE-verified `compiler_mutant` DPO generator (`scm` & `json`), and `dpo_audit_report.json`.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from rfc_llm.code_generation.cpsa_scheme_emitter import emit_cpsa_scheme
from rfc_llm.cost_tracker import CostBudgetExceededError, PipelineCostTracker
from rfc_llm.document_ingestion.handshake_section_router import (
    _append_security_considerations_sections,
    _heuristic_section_router,
)
from rfc_llm.document_ingestion.rfc_style_distiller import (
    audit_rfc_style_fidelity,
    build_paired_modeling_context,
)
from rfc_llm.document_ingestion.rfc_toc_parser import TOCSectionEntry
from rfc_llm.document_ingestion.verbatim_section_slicer import slice_verbatim_sections
from rfc_llm.generate_think.dataset_builder import (
    _build_sft_and_dpo_records,
    build_dpo_audit_report,
)
from rfc_llm.generate_think.hygiene import (
    _normalize_dpo_scm_pair,
    compute_functional_body_sha256,
)
from rfc_llm.generate_think.mutant_dpo_generator import generate_compiler_verified_mutant_dpo_pairs
from rfc_llm.intermediate_representation.algebraic_sorts import CPSASortEnum
from rfc_llm.intermediate_representation.protocol_syntax_tree import (
    CPSAProtocolRole,
    CPSAProtocolSpecification,
    CPSAPreskeleton,
    CPSAStrandInstance,
    CPSATraceEvent,
    CPSAVariableDeclaration,
)
from rfc_llm.system_config import (
    STAGE_SAFE_CLOUD_MAX_TOKENS,
    SYSTEM_CONFIG,
    complete_llm_request,
    step_down_reasoning_effort,
)
from rfc_llm.verification_engine.crypto_regression_guard import audit_repair_crypto_regression
from rfc_llm.verification_engine.mitre_build_orchestrator import execute_mitre_make_build
from rfc_llm.verification_engine.mitre_goal_verifier import execute_mitre_goal_verification
from rfc_llm.verification_engine.roletran_executability_gate import verify_role_executability
from rfc_llm.verification_engine.trajectory_metadata_exporter import (
    analyze_shapes_txt,
    compute_quality_assessment,
    compute_security_findings,
)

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


def _make_clean_symmetric_auth_spec() -> CPSAProtocolSpecification:
    """A clean, honest, MITRE-executable 2-role authenticated key-exchange spec with secrecy listener."""
    return CPSAProtocolSpecification(
        protocol_name="honest_sym_kex",
        message_algebra="basic",
        herald_comment="Honest Symmetric KEX",
        herald_options=["try-old-strands", "bound 14"],
        roles=[
            CPSAProtocolRole(
                role_name="client",
                variables=[
                    CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                    CPSAVariableDeclaration(name="client_id", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="server_id", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="nonce_c", sort=CPSASortEnum.DATA),
                    CPSAVariableDeclaration(name="session_key", sort=CPSASortEnum.SKEY),
                ],
                trace=[
                    CPSATraceEvent(
                        direction="send",
                        channel="ch",
                        message_term=[
                            "cat",
                            "client_id",
                            ["enc", "REQ", "client_id", "server_id", "nonce_c", ["ltk", "client_id", "server_id"]],
                        ],
                    ),
                    CPSATraceEvent(
                        direction="recv",
                        channel="ch",
                        message_term=[
                            "enc",
                            "RESP",
                            "client_id",
                            "server_id",
                            "nonce_c",
                            "session_key",
                            ["ltk", "client_id", "server_id"],
                        ],
                    ),
                ],
                inputs=["ch", "client_id", "server_id", ["ltk", "client_id", "server_id"]],
                outputs=["session_key"],
                unique_originating=["nonce_c"],
            ),
            CPSAProtocolRole(
                role_name="server",
                variables=[
                    CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                    CPSAVariableDeclaration(name="client_id", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="server_id", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="nonce_c", sort=CPSASortEnum.DATA),
                    CPSAVariableDeclaration(name="session_key", sort=CPSASortEnum.SKEY),
                ],
                trace=[
                    CPSATraceEvent(
                        direction="recv",
                        channel="ch",
                        message_term=[
                            "cat",
                            "client_id",
                            ["enc", "REQ", "client_id", "server_id", "nonce_c", ["ltk", "client_id", "server_id"]],
                        ],
                    ),
                    CPSATraceEvent(
                        direction="send",
                        channel="ch",
                        message_term=[
                            "enc",
                            "RESP",
                            "client_id",
                            "server_id",
                            "nonce_c",
                            "session_key",
                            ["ltk", "client_id", "server_id"],
                        ],
                    ),
                ],
                inputs=["ch", "client_id", "server_id", ["ltk", "client_id", "server_id"]],
                outputs=["session_key"],
                unique_originating=["session_key"],
            ),
        ],
        primary_secrecy_goals=["session_key"],
        skeletons=[
            CPSAPreskeleton(
                protocol_name="honest_sym_kex",
                variables=[
                    CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                    CPSAVariableDeclaration(name="client_id", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="server_id", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="nonce_c", sort=CPSASortEnum.DATA),
                    CPSAVariableDeclaration(name="session_key", sort=CPSASortEnum.SKEY),
                ],
                strands=[
                    CPSAStrandInstance(
                        role_name="client",
                        variable_bindings={
                            "ch": "ch",
                            "client_id": "client_id",
                            "server_id": "server_id",
                            "nonce_c": "nonce_c",
                            "session_key": "session_key",
                        },
                    )
                ],
                non_originating=[["ltk", "client_id", "server_id"]],
                facts=[["neq", "client_id", "server_id"]],
            ),
            CPSAPreskeleton(
                protocol_name="honest_sym_kex",
                variables=[
                    CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                    CPSAVariableDeclaration(name="client_id", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="server_id", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="nonce_c", sort=CPSASortEnum.DATA),
                    CPSAVariableDeclaration(name="session_key", sort=CPSASortEnum.SKEY),
                ],
                strands=[
                    CPSAStrandInstance(
                        role_name="client",
                        variable_bindings={
                            "ch": "ch",
                            "client_id": "client_id",
                            "server_id": "server_id",
                            "nonce_c": "nonce_c",
                            "session_key": "session_key",
                        },
                    )
                ],
                listeners=["session_key"],
                non_originating=[["ltk", "client_id", "server_id"]],
                facts=[["neq", "client_id", "server_id"]],
            ),
        ],
    )


# ---------------------------------------------------------------------------
# Pillar 1: Runtime Economics, Streaming, Reasoning Effort, & Cost Guard
# ---------------------------------------------------------------------------


def test_reasoning_effort_ladder_and_cost_circuit_breaker():
    assert step_down_reasoning_effort("max") == "xhigh"
    assert step_down_reasoning_effort("xhigh") == "high"
    assert step_down_reasoning_effort("high") == "medium"
    assert step_down_reasoning_effort("medium") == "low"
    assert step_down_reasoning_effort("low") is None
    assert step_down_reasoning_effort(None) is None

    tracker = PipelineCostTracker()
    tracker.set_budget_limits(max_rfc_cost_usd=0.05, max_batch_cost_usd=0.10)
    tracker.start_rfc("RFC_TEST", extraction_model="nous/anthropic/claude-haiku-5.5")
    tracker.check_budget_or_raise()  # 0.00 -> ok

    # Record a large token usage exceeding $0.05
    big_usage = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=200_000, completion_tokens=100_000, total_tokens=300_000))
    tracker.record_llm_call(big_usage, role="extraction", model_name="nous/anthropic/claude-haiku-5.5", stage=2)
    with pytest.raises(CostBudgetExceededError):
        tracker.check_budget_or_raise()


def test_complete_llm_request_applies_safe_cloud_cap_and_streaming():
    captured = {}

    def _fake_completion(**kwargs):
        captured.update(kwargs)
        # Return a minimal non-stream fallback or list of chunks
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )

    complete_llm_request(
        {"model": "openai/anthropic/claude-haiku-5.5", "api_base": "https://inference-api.nousresearch.com/v1"},
        messages=[{"role": "user", "content": "hi"}],
        timeout=30,
        completion_fn=_fake_completion,
        stage="extract",
    )
    assert captured["max_tokens"] == STAGE_SAFE_CLOUD_MAX_TOKENS["extract"]
    assert captured["stream"] is True


# ---------------------------------------------------------------------------
# Pillar 2: First-Class Heralds in IR & DPO
# ---------------------------------------------------------------------------


def test_first_class_herald_options_emit_valid_mitre_scm_and_preserve_in_dpo(tmp_path: Path):
    spec = _make_clean_symmetric_auth_spec()
    herald_form = spec.to_cpsa_json_payload()[0]
    assert ["try-old-strands"] in herald_form
    assert ["bound", 14] in herald_form
    if _MITRE_BINARIES_AVAILABLE:
        scm_path = emit_cpsa_scheme(spec, tmp_path)
        scm_text = scm_path.read_text(encoding="utf-8")
        assert "(try-old-strands)" in scm_text
        assert "(bound 14)" in scm_text
        assert verify_role_executability(scm_path).is_executable is True

    # On timeout_snowball errors, DPO preserves real herald option diff while harmonizing title
    chosen_scm = '(herald "Proto Title" (try-old-strands))\n(defprotocol p basic)\n'
    rejected_scm = '(herald "Old Bad Title")\n(defprotocol p basic)\n'
    c_snow, r_snow, snow_m = _normalize_dpo_scm_pair(
        chosen_scm,
        rejected_scm,
        compiler_diagnostic="MITRE CPSA compilation timed out after 15 seconds (snowball)",
    )
    assert "(try-old-strands)" in c_snow
    assert "(try-old-strands)" not in r_snow
    assert '(herald "Proto Title")' in r_snow
    assert snow_m["herald_identical"] is False
    assert compute_functional_body_sha256(c_snow, "scm") != compute_functional_body_sha256(r_snow, "scm")


# ---------------------------------------------------------------------------
# Pillar 3: Honest Inputs & Cross-Role Secret Isolation
# ---------------------------------------------------------------------------


def test_cross_role_secret_isolation_rejects_shared_privk_and_fresh_leak():
    # 1. Shared asymmetric private key `(privk as_id)` across two roles MUST fail Pydantic validation
    with pytest.raises(ValidationError, match="Cross-role private key leakage"):
        CPSAProtocolSpecification(
            protocol_name="bad_privk_leak",
            roles=[
                CPSAProtocolRole(
                    role_name="client",
                    variables=[
                        CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                        CPSAVariableDeclaration(name="as_id", sort=CPSASortEnum.NAME),
                        CPSAVariableDeclaration(name="tok", sort=CPSASortEnum.DATA),
                    ],
                    trace=[CPSATraceEvent(direction="recv", channel="ch", message_term=["enc", "tok", ["privk", "as_id"]])],
                    inputs=["ch", ["privk", "as_id"]],
                ),
                CPSAProtocolRole(
                    role_name="auth_server",
                    variables=[
                        CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                        CPSAVariableDeclaration(name="as_id", sort=CPSASortEnum.NAME),
                        CPSAVariableDeclaration(name="tok", sort=CPSASortEnum.DATA),
                    ],
                    trace=[CPSATraceEvent(direction="send", channel="ch", message_term=["enc", "tok", ["privk", "as_id"]])],
                    inputs=["ch", ["privk", "as_id"]],
                    unique_originating=["tok"],
                ),
            ],
        )

    # 2. Role A's `uniq-orig` fresh verifier inside Role B's `inputs` MUST fail Pydantic validation
    with pytest.raises(ValidationError, match="Cross-role fresh secret leakage"):
        CPSAProtocolSpecification(
            protocol_name="bad_pkce_cheat",
            roles=[
                CPSAProtocolRole(
                    role_name="client",
                    variables=[
                        CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                        CPSAVariableDeclaration(name="code_verifier", sort=CPSASortEnum.TEXT),
                    ],
                    trace=[CPSATraceEvent(direction="send", channel="ch", message_term=["hash", "code_verifier"])],
                    inputs=["ch"],
                    unique_originating=["code_verifier"],
                ),
                CPSAProtocolRole(
                    role_name="auth_server",
                    variables=[
                        CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                        CPSAVariableDeclaration(name="code_verifier", sort=CPSASortEnum.TEXT),
                    ],
                    trace=[CPSATraceEvent(direction="recv", channel="ch", message_term=["hash", "code_verifier"])],
                    inputs=["ch", "code_verifier"],
                ),
            ],
        )


# ---------------------------------------------------------------------------
# Pillar 4: Stage 5/6 Anti-Weakening Cryptographic Regression Guardrail
# ---------------------------------------------------------------------------


def test_crypto_regression_guard_blocks_weakening_and_allows_opaque_mesg():
    base = _make_clean_symmetric_auth_spec()

    # Dropping uniq-orig -> REJECTED
    stripped_uniq = copy.deepcopy(base)
    stripped_uniq.roles[0].unique_originating = []
    rep1 = audit_repair_crypto_regression(base, stripped_uniq)
    assert rep1.passed is False
    assert any("freshness" in v.lower() for v in rep1.violations)

    # Dropping non-orig -> REJECTED
    stripped_non = copy.deepcopy(base)
    for sk in stripped_non.skeletons:
        sk.non_originating = []
    rep2 = audit_repair_crypto_regression(base, stripped_non)
    assert rep2.passed is False
    assert any("non-originating" in v.lower() for v in rep2.violations)

    # Dropping listener skeleton -> REJECTED
    dropped_listener = copy.deepcopy(base)
    dropped_listener.skeletons = [dropped_listener.skeletons[0]]
    rep3 = audit_repair_crypto_regression(base, dropped_listener)
    assert rep3.passed is False
    assert any("listener" in v.lower() for v in rep3.violations)

    # Downgrading hash(enc(...)) to hash(atom) -> REJECTED; replacing with hash(opaque_mesg)
    # while issuer still signs `enc` -> ALLOWED!
    hash_enc_spec = CPSAProtocolSpecification(
        protocol_name="dpop_hash_test",
        roles=[
            CPSAProtocolRole(
                role_name="auth_server",
                variables=[
                    CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                    CPSAVariableDeclaration(name="as_id", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="sub_id", sort=CPSASortEnum.TEXT),
                ],
                trace=[
                    CPSATraceEvent(direction="send", channel="ch", message_term=["enc", "sub_id", ["privk", "as_id"]]),
                ],
                inputs=["ch", "as_id", "sub_id", ["privk", "as_id"]],
            ),
            CPSAProtocolRole(
                role_name="client",
                variables=[
                    CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                    CPSAVariableDeclaration(name="as_id", sort=CPSASortEnum.NAME),
                    CPSAVariableDeclaration(name="sub_id", sort=CPSASortEnum.TEXT),
                    CPSAVariableDeclaration(name="jti", sort=CPSASortEnum.TEXT),
                ],
                trace=[
                    CPSATraceEvent(direction="send", channel="ch", message_term=["hash", ["enc", "sub_id", ["privk", "as_id"]]]),
                ],
                inputs=["ch", "as_id", "sub_id"],
                unique_originating=["jti"],
            ),
        ],
    )
    downgraded = copy.deepcopy(hash_enc_spec)
    downgraded.roles[1].trace[0].message_term = ["hash", "sub_id"]
    assert audit_repair_crypto_regression(hash_enc_spec, downgraded).passed is False

    opaque_fix = copy.deepcopy(hash_enc_spec)
    opaque_fix.roles[1].variables.append(CPSAVariableDeclaration(name="access_tok", sort=CPSASortEnum.MESG))
    opaque_fix.roles[1].trace[0].message_term = ["hash", "access_tok"]
    assert audit_repair_crypto_regression(hash_enc_spec, opaque_fix).passed is True


# ---------------------------------------------------------------------------
# Pillar 5: Security Considerations Routing, Code-Fence Slicer, RFC-Style Audit
# ---------------------------------------------------------------------------


def test_security_considerations_routing_code_fence_slicer_and_rfc_style_fidelity():
    toc = [
        TOCSectionEntry(section_id="1", title="Introduction"),
        TOCSectionEntry(section_id="3", title="Protocol Handshake Exchange"),
        TOCSectionEntry(section_id="9", title="Security Considerations"),
        TOCSectionEntry(section_id="10", title="IANA Considerations"),
    ]
    heur = _heuristic_section_router(toc)
    assert "3" in heur
    assert "9" in heur
    assert "10" not in heur

    appended = _append_security_considerations_sections(["3"], toc)
    assert appended == ["3", "9"]

    # Code-fence-aware slicer must NOT chop section 4 on numbered lines inside ``` fences!
    doc_with_fence = "\n".join([
        "1.  Introduction",
        "Intro.",
        "4.  Authorization Flow",
        "Before example.",
        "```http",
        "1. Client sends request",
        "5. Fake Heading Inside Code Block",
        "```",
        "After example: MUST verify PKCE code_verifier.",
        "5.  Security Considerations",
        "Attackers MAY intercept redirects.",
    ])
    sliced = slice_verbatim_sections(doc_with_fence, ["4"])
    assert "After example: MUST verify PKCE code_verifier." in sliced
    assert "5.  Security Considerations" not in sliced

    # RFC-style fidelity audit catches dropped tokens and RFC 2119 modality inflation
    source_spec = (
        "Section 4.1: The Client SHOULD send code_challenge = SHA-256(code_verifier) using PKCE S256. "
        "The Client MAY attach a DPoP proof signed with Ed25519 over htm, htu, jti, and ath. "
        "The AuthorizationServer verifies HMAC-SHA-256 over access_token."
    )
    bad_inflation = (
        "1. Overview\n"
        "The client MUST send a request. The server MUST validate it. "
        "The client MUST encrypt everything. The server MUST reject bad packets."
    )
    bad_audit = audit_rfc_style_fidelity(source_spec, bad_inflation)
    assert bad_audit["passed"] is False
    assert any("fidelity" in v.lower() or "inflation" in v.lower() for v in bad_audit["violations"])

    good_distill = (
        "1. Overview [Src §4.1]\n"
        "Client SHOULD send code_challenge = SHA-256(code_verifier) (PKCE S256) and MAY attach a DPoP "
        "proof signed with Ed25519 binding htm, htu, jti, ath. AuthorizationServer verifies HMAC-SHA-256 "
        "over access_token."
    )
    good_audit = audit_rfc_style_fidelity(source_spec, good_distill)
    assert good_audit["passed"] is True
    paired = build_paired_modeling_context(good_distill, source_spec)
    assert "AUTHORITATIVE VERBATIM SPECIFICATION EXCERPT" in paired
    assert source_spec in paired


# ---------------------------------------------------------------------------
# Pillar 6: MITRE defgoal + cpsa4goalsat + Non-Vacuity Enforcement
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_mitre_defgoal_catches_lowe_mitm_and_enforces_non_vacuity(tmp_path: Path):
    # 1. Needham-Schroeder: MITRE cpsa4goalsat MUST prove authentication, CATCH Lowe MITM principal disagreement,
    #    and PROVE non-vacuous secrecy!
    ns_scm = tmp_path / "ns_mitre.scm"
    ns_scm.write_text(
        '(herald "Needham-Schroeder")\n'
        "(defprotocol ns basic\n"
        "  (defrole init\n"
        "    (vars (a b name) (n1 n2 text) (ch chan))\n"
        "    (trace (send ch (enc n1 a (pubk b))) (recv ch (enc n1 n2 (pubk a))) (send ch (enc n2 (pubk b))))\n"
        "    (uniq-orig n1))\n"
        "  (defrole resp\n"
        "    (vars (b a name) (n2 n1 text) (ch chan))\n"
        "    (trace (recv ch (enc n1 a (pubk b))) (send ch (enc n1 n2 (pubk a))) (recv ch (enc n2 (pubk b))))\n"
        "    (uniq-orig n2)))\n"
        "(defskeleton ns\n"
        "  (vars (a b name) (n1 n2 text) (ch chan))\n"
        "  (defstrand resp 3 (a a) (b b) (n1 n1) (n2 n2) (ch ch))\n"
        "  (non-orig (privk a) (privk b)))\n"
        "(defskeleton ns\n"
        "  (vars (a b name) (n1 n2 text) (ch chan))\n"
        "  (defstrand init 3 (a a) (b b) (n1 n1) (n2 n2) (ch ch))\n"
        "  (non-orig (privk a) (privk b)))\n"
        "(defskeleton ns\n"
        "  (vars (a b name) (n1 n2 text) (ch chan))\n"
        "  (defstrand init 3 (a a) (b b) (n1 n1) (n2 n2) (ch ch))\n"
        "  (deflistener n1)\n"
        "  (non-orig (privk a) (privk b)))\n",
        encoding="utf-8",
    )
    artifacts = execute_mitre_make_build(ns_scm, tmp_path / "ns_build", build_full_graph=False)
    gv = artifacts.goal_verification
    assert gv is not None and gv["executed"] is True
    assert artifacts.goals_scm_path and artifacts.goals_scm_path.exists()
    assert artifacts.goalsat_txt_path and artifacts.goalsat_txt_path.exists()

    goals_by_key = {(g["pov_role"], g["goal_kind"]): g for g in gv["goals"]}
    # Lowe's MITM breaks responder principal agreement!
    assert goals_by_key[("resp", "principal_agreement")]["satisfied"] is False
    assert len(goals_by_key[("resp", "principal_agreement")]["counterexample_labels"]) >= 1
    # Initiator secrecy of n1 is genuinely proved (non-vacuous)!
    assert goals_by_key[("init", "secrecy")]["verdict"] == "SECRECY_PROVED"
    assert goals_by_key[("init", "secrecy")]["vacuous"] is False

    # 2. Dead-handshake vacuous secrecy check -> MUST return SECRECY_VACUOUS and block GOLD/SFT!
    dead_shapes = tmp_path / "dead_shapes.txt"
    dead_shapes.write_text(
        "(defskeleton deadp (vars (a name)) (defstrand init 2 (a a)) (label 0))\n"
        "(defskeleton deadp (vars (a name) (k skey)) (defstrand init 2 (a a)) (deflistener k) (non-orig (privk a)) (label 1))\n",
        encoding="utf-8",
    )
    dead_sa = analyze_shapes_txt(dead_shapes)
    dead_sec = compute_security_findings(dead_sa)
    assert dead_sec["secrecy_status"] == "SECRECY_VACUOUS"
    assert dead_sec["vacuous_secrets"] == ["k"]
    dead_qa = compute_quality_assessment(True, dead_sa, 0, 0, security_findings=dead_sec)
    assert dead_qa["quality_tier"] == "BRONZE"
    assert "VACUOUS_SECRECY_PROOF" in dead_qa["modeling_defects"]
    assert dead_qa["post_training_routing"]["eligible_for_sft_positive"] is False


# ---------------------------------------------------------------------------
# Pillar 7: Zero-Shortcut DPO Gate + Live MITRE-Verified Mutant DPO Generator
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_mutant_dpo_generator_and_anti_cheating_audit_scm_and_json(tmp_path: Path):
    spec = _make_clean_symmetric_auth_spec()
    scm_path = emit_cpsa_scheme(spec, tmp_path / "mut_src")
    artifacts = execute_mitre_make_build(scm_path, tmp_path / "mut_src", build_full_graph=False)
    chosen_scm = artifacts.scm_path.read_text(encoding="utf-8")

    # 1. Live MITRE-verified mutant DPO generation in SCM mode
    scm_mutants = generate_compiler_verified_mutant_dpo_pairs(
        prompt_messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
        chosen_target=chosen_scm,
        target_format="scm",
        max_mutants=6,
    )
    assert len(scm_mutants) >= 3
    mut_types = {m.mutation_type for m in scm_mutants}
    assert "roletran_missing_key_input" in mut_types or "roletran_missing_channel" in mut_types
    assert "skeleton_non_orig_listener_conflict" in mut_types or "missing_non_orig_security_defect" in mut_types
    for mp in scm_mutants:
        assert mp.pair_source == "compiler_mutant"
        assert mp.comment_delta_chars == 0
        assert mp.think_chosen_bias == 0
        assert mp.chosen_body_sha256 != mp.rejected_body_sha256
        assert "(herald " in mp.chosen_response
        assert "(herald " in mp.rejected_response

    scm_audit = build_dpo_audit_report([m.model_dump() for m in scm_mutants], target_format="scm")
    assert scm_audit["audit_passed"] is True
    assert scm_audit["by_pair_source"]["compiler_mutant"] == len(scm_mutants)

    # 2. Live MITRE-verified mutant DPO generation in JSON-IR mode
    json_mutants = generate_compiler_verified_mutant_dpo_pairs(
        prompt_messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
        chosen_target=spec.model_dump_json(indent=2),
        target_format="json",
        chosen_ast=spec.model_dump(),
        max_mutants=6,
    )
    assert len(json_mutants) >= 3
    for mp in json_mutants:
        assert mp.pair_source == "compiler_mutant"
        assert mp.comment_delta_chars == 0
        assert mp.think_chosen_bias == 0
    json_audit = build_dpo_audit_report([m.model_dump() for m in json_mutants], target_format="json")
    assert json_audit["audit_passed"] is True

    # 3. Anti-cheating DPO gate drops crypto-regressed repair pairs AND drops leaky <think> pairs when enabled
    weakened_final = copy.deepcopy(spec)
    weakened_final.roles[0].unique_originating = []
    traj = {
        "rfc_metadata": {
            "rfc_id": "RFC 9999",
            "rfc_title": "Test Proto",
            "protocol_name": "honest_sym_kex",
            "algebra": "basic",
            "verbatim_rfc_slice": "Client sends REQ and receives RESP.",
        },
        "final_verified_output": {
            "final_ast": weakened_final.model_dump(),
            "final_scm_with_header": chosen_scm,
        },
        "stage5_preflight_gate": {
            "repair_attempts": [
                {
                    "attempt_number": 1,
                    "rejected_ast": spec.model_dump(),  # Stronger than weakened_final!
                    "rejected_scm": chosen_scm.replace("(ltk client_id server_id)", ""),
                    "parsed_diagnostic": "Received term cannot be fully destructured",
                }
            ]
        },
        "stage6_cpsa4_solver": {"repair_attempts": []},
        "quality_assessment": {"quality_tier": "GOLD", "modeling_defects": []},
    }
    _, dropped_pairs = _build_sft_and_dpo_records(traj, "<think>ok</think>", target_format="json")
    assert dropped_pairs == []

    # When dpo_include_think=True and <think> leaks a chosen-only identifier, pair MUST be dropped!
    strong_traj = copy.deepcopy(traj)
    strong_traj["final_verified_output"]["final_ast"] = spec.model_dump()
    missing_key_ast = spec.model_dump()
    missing_key_ast["roles"][0]["inputs"] = ["ch", "client_id", "server_id"]
    # Rename a variable ONLY in chosen so <think> leaks chosen-only identifier
    strong_traj["stage5_preflight_gate"]["repair_attempts"] = [
        {
            "attempt_number": 1,
            "rejected_ast": missing_key_ast,
            "rejected_scm": chosen_scm.replace("nonce_c", "old_nonce_x"),
            "parsed_diagnostic": "Received term cannot be fully destructured",
        }
    ]
    leaky_think = "<think>\nUse nonce_c carefully in client role.\n</think>"
    _, gated_pairs = _build_sft_and_dpo_records(
        strong_traj,
        leaky_think,
        target_format="scm",
        dpo_include_think=True,
    )
    assert gated_pairs == []


# ---------------------------------------------------------------------------
# Iteration 2 Regression Tests (8 Real-World Bugs Caught by Live Haiku 5.5 Gauntlet)
# ---------------------------------------------------------------------------


def test_iter2_live_caught_fixes_json_parser_base_sort_mesg_input_and_commit_reveal(tmp_path: Path):
    from rfc_llm.prompt_loader import parse_llm_json

    # 1. Trailing prose + brackets after a valid JSON object must NOT collapse into a list!
    raw_trailing = '{"protocol_name": "EDHOC", "roles": []}\nNote: used ["exp", ["gen"], "x"] for DH.'
    parsed = parse_llm_json(raw_trailing)
    assert isinstance(parsed, dict)
    assert parsed["protocol_name"] == "EDHOC"

    # 2. Deprecated CPSA 4.4.9 sort `base` MUST be rejected at Pydantic validation time
    with pytest.raises(ValidationError, match="deprecated"):
        CPSAVariableDeclaration(name="peer_pub", sort=CPSASortEnum.BASE)

    # 3. `mesg`-sorted variable inside `role.inputs` MUST be rejected at Pydantic validation time
    with pytest.raises(ValidationError, match="sort 'mesg'"):
        CPSAProtocolRole(
            role_name="signer",
            variables=[
                CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                CPSAVariableDeclaration(name="blob", sort=CPSASortEnum.MESG),
            ],
            trace=[CPSATraceEvent(direction="send", channel="ch", message_term="blob")],
            inputs=["ch", "blob"],
        )

    # 4. `unique_generated` under `basic` algebra MUST be rejected at Pydantic validation time
    with pytest.raises(ValidationError, match="unique_generated"):
        CPSAProtocolSpecification(
            protocol_name="bad_basic_ugen",
            message_algebra="basic",
            roles=[
                CPSAProtocolRole(
                    role_name="signer",
                    variables=[
                        CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                        CPSAVariableDeclaration(name="claim", sort=CPSASortEnum.DATA),
                    ],
                    trace=[CPSATraceEvent(direction="send", channel="ch", message_term="claim")],
                    inputs=["ch"],
                    unique_generated=["claim"],
                )
            ],
        )

    # 5. Commit-then-reveal move (`defrole.uniq-orig` -> `defrole.inputs` + `defskeleton.uniq-orig`)
    #    MUST PASS `audit_repair_crypto_regression`, while dropping all `recv` verification MUST FAIL!
    base = _make_clean_symmetric_auth_spec()
    commit_reveal_cand = copy.deepcopy(base)
    commit_reveal_cand.roles[0].unique_originating = []
    commit_reveal_cand.roles[0].inputs.append("nonce_c")
    commit_reveal_cand.skeletons[0].unique_originating = ["nonce_c"]
    assert audit_repair_crypto_regression(base, commit_reveal_cand).passed is True

    unchecked_recv_cand = copy.deepcopy(base)
    unchecked_recv_cand.roles[0].variables.append(CPSAVariableDeclaration(name="blob_r", sort=CPSASortEnum.MESG))
    unchecked_recv_cand.roles[0].trace[1].message_term = "blob_r"
    unchecked_recv_cand.roles[1].variables.append(CPSAVariableDeclaration(name="blob_s", sort=CPSASortEnum.MESG))
    unchecked_recv_cand.roles[1].trace[0].message_term = "blob_s"
    reg_recv = audit_repair_crypto_regression(base, unchecked_recv_cand)
    assert reg_recv.passed is False
    assert any("receiver-side" in v.lower() for v in reg_recv.violations)

    # 6. MITRE defgoal verifier catches root-is-shape `(satisfies (no ...))` AND works with relative paths!
    if _MITRE_BINARIES_AVAILABLE:
        unauth_scm = tmp_path / "unauth.scm"
        unauth_scm.write_text(
            '(herald "Unauth Stub")\n'
            "(defprotocol unauth basic\n"
            "  (defrole a (vars (ch chan) (x data) (y mesg)) (trace (send ch x) (recv ch y)) (inputs ch x))\n"
            "  (defrole b (vars (ch chan) (x mesg) (y data)) (trace (recv ch x) (send ch y)) (inputs ch y)))\n"
            "(defskeleton unauth (vars (ch chan) (x data) (y mesg)) (defstrand a 2 (ch ch) (x x) (y y)))\n",
            encoding="utf-8",
        )
        rep = execute_mitre_goal_verification(unauth_scm, output_dir=tmp_path / "out_unauth")
        assert rep.executed is True
        assert rep.goals_count == 1
        assert rep.goals[0].satisfied is False
        assert rep.goals[0].verdict == "COUNTEREXAMPLE_FOUND"
        assert rep.goals[0].counterexample_labels == [0]


def test_iter3_semantic_listener_conflict_dh_json_mutant_and_compact_recovery(tmp_path: Path, monkeypatch):
    """Regression tests for Iter 3 fixes:
    1. `skeleton_non_orig_listener_conflict` inserts `(deflistener ...)` BEFORE `(non-orig ...)` so MITRE
       reports the semantic `non-orig ... carried` error instead of `deflistener declaration too late`.
    2. DH JSON-IR mutant generator produces verified `dh_rndx_in_uniq_orig` + `dh_deprecated_base_sort`.
    3. Oversized/length-truncated Stage 2 recovery omits echoing broken nested JSON back as assistant turn.
    """
    from rfc_llm.generate_think.mutant_dpo_generator import _mutate_json_ast_candidates
    from rfc_llm.semantic_extraction import constrained_protocol_extractor as cpe

    # 1. Verify semantic `non-orig ... carried` error when MITRE binaries are present
    if _MITRE_BINARIES_AVAILABLE:
        spec = _make_clean_symmetric_auth_spec()
        scm_path = emit_cpsa_scheme(spec, tmp_path / "iter3_src")
        chosen_scm = scm_path.read_text(encoding="utf-8")
        scm_mutants = generate_compiler_verified_mutant_dpo_pairs(
            prompt_messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
            chosen_target=chosen_scm,
            target_format="scm",
            max_mutants=10,
        )
        conflict_pairs = [m for m in scm_mutants if m.mutation_type == "skeleton_non_orig_listener_conflict"]
        assert conflict_pairs, "Expected skeleton_non_orig_listener_conflict mutant"
        diag = conflict_pairs[0].compiler_diagnostic.lower()
        assert "too late" not in diag, f"Listener was inserted in wrong position: {diag}"
        assert "non-orig" in diag or "carried" in diag, f"Expected semantic non-orig error, got: {diag}"

    # 2. DH JSON-IR mutant candidates include `dh_rndx_in_uniq_orig` and `dh_deprecated_base_sort`
    dh_ast = {
        "protocol_name": "MiniDH",
        "message_algebra": "diffie-hellman",
        "roles": [
            {
                "role_name": "Alice",
                "variables": [
                    {"name": "ch", "sort": "chan"},
                    {"name": "x", "sort": "rndx"},
                    {"name": "y", "sort": "expt"},
                    {"name": "k", "sort": "skey"},
                ],
                "trace": [
                    {"direction": "send", "channel": "ch", "message_term": ["exp", ["gen"], "x"]},
                    {"direction": "recv", "channel": "ch", "message_term": ["exp", ["gen"], "y"]},
                ],
                "inputs": ["ch", "k"],
                "unique_generated": ["x"],
                "unique_originating": [],
            }
        ],
        "skeletons": [
            {
                "protocol_name": "MiniDH",
                "variables": [
                    {"name": "ch", "sort": "chan"},
                    {"name": "x", "sort": "rndx"},
                    {"name": "y", "sort": "expt"},
                    {"name": "k", "sort": "skey"},
                ],
                "strands": [{"role_name": "Alice", "variable_bindings": {"ch": "ch", "x": "x", "y": "y", "k": "k"}}],
                "non_originating": ["k"],
            }
        ],
    }
    cand_names = [c[0] for c in _mutate_json_ast_candidates(dh_ast)]
    assert "dh_rndx_in_uniq_orig" in cand_names
    assert "dh_deprecated_base_sort" in cand_names

    # 3. Oversized/length-truncated Stage 2 recovery MUST NOT echo 25KB broken JSON back as assistant turn
    captured_calls = []
    valid_payload = _make_clean_symmetric_auth_spec().model_dump_json()

    def _fake_complete(llm_kwargs, *, messages, timeout, num_retries, completion_fn, stage):
        captured_calls.append(messages)
        if len(captured_calls) == 1:
            # Oversized truncated response with broken nested JSON
            huge_broken = '{"protocol_name": "BigEDHOC", "roles": [' + ('["hash", ' * 3000)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=huge_broken), finish_reason="length")],
                usage=SimpleNamespace(prompt_tokens=100, completion_tokens=5000, total_tokens=5100),
            )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=valid_payload), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=200, total_tokens=300),
        )

    monkeypatch.setattr(cpe, "complete_llm_request", _fake_complete)
    spec_out = cpe.extract_protocol_specification(
        verbatim_slice="RFC 9528 EDHOC handshake excerpt with enc and hash.",
        protocol_name="BigEDHOC",
        model="nous/anthropic/claude-haiku-5.5",
    )
    assert spec_out.protocol_name == "honest_sym_kex"
    assert len(captured_calls) == 2
    # Recovery call MUST have NO assistant message echoing the huge broken JSON!
    recovery_roles = [m["role"] for m in captured_calls[1]]
    assert "assistant" not in recovery_roles
    assert "maximum <= 4" in captured_calls[1][-1]["content"]


