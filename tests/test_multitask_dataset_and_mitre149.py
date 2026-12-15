"""Comprehensive tests for MITRE-149 corpus builder, hard-protocol curriculum miner,
4-task multitask SFT/DPO/GRPO dataset builder, hygiene canonicalization/diffing,
and compiler-verified mutant DPO generation (including `missing_channel_auth_conf_defect`).
"""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest

from rfc_llm.generate_think.dataset_builder import (
    DPO_CODE_ONLY_JSON_SYSTEM_PROMPT,
    DPO_CODE_ONLY_SCM_SYSTEM_PROMPT,
    _build_sft_and_dpo_records,
    build_dpo_audit_report,
)
from rfc_llm.generate_think.hygiene import (
    _normalize_dpo_scm_pair,
    verify_dpo_structural_diff,
)
from rfc_llm.generate_think.mutant_dpo_generator import (
    _mutate_json_ast_candidates,
    _mutate_scm_candidates,
    generate_compiler_verified_mutant_dpo_pairs,
)
from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.training_data.curriculum_miner import (
    CRYPTO_REGIMES,
    classify_protocol_regimes,
    mine_hard_protocol_curriculum,
)
from rfc_llm.training_data.mitre_examples_corpus import (
    audit_single_mitre_example,
    build_mitre_149_corpus,
    synthesize_deterministic_spec_from_scm,
    validate_spec_has_zero_cpsa_leakage,
)
from rfc_llm.training_data.multitask_dataset_builder import (
    TASK_TYPES,
    build_multitask_training_bundle,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
MITRE_EXAMPLES_DIR = REPO_ROOT / "refrences" / "cpsa_kb" / "03_examples_scm"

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

_NSL_CLEAN_SCM = """(herald "Needham-Schroeder-Lowe Public-Key Protocol")

(defprotocol nsl basic
  (defrole init
    (vars (a b name) (n1 n2 text) (c chan))
    (trace
      (send c (enc n1 a (pubk b)))
      (recv c (enc n1 n2 b (pubk a)))
      (send c (enc n2 (pubk b))))
    (uniq-orig n1)
    (inputs c a b (pubk a) (pubk b) (privk a)))
  (defrole resp
    (vars (a b name) (n1 n2 text) (c chan))
    (trace
      (recv c (enc n1 a (pubk b)))
      (send c (enc n1 n2 b (pubk a)))
      (recv c (enc n2 (pubk b))))
    (uniq-orig n2)
    (inputs c a b (pubk a) (pubk b) (privk b))))

(defskeleton nsl
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (n2 n2) (c c))
  (non-orig (privk a) (privk b)))

(defskeleton nsl
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (n2 n2) (c c))
  (deflistener n2)
  (non-orig (privk a) (privk b)))
"""

_NSL_BROKEN_SCM = _NSL_CLEAN_SCM.replace(
    "(inputs c a b (pubk a) (pubk b) (privk b))",
    "(inputs c a b (pubk a) (pubk b))",
)

_CHANNEL_PROTECTED_SCM = """(herald "TLS Channel-Protected Secret Exchange")

(defprotocol tls_secret basic
  (defrole client
    (vars (tls_ch chan) (n secret text))
    (trace
      (send tls_ch (cat "REQ" n))
      (recv tls_ch (cat "RESP" n secret)))
    (uniq-orig n)
    (inputs tls_ch)
    (conf tls_ch)
    (auth tls_ch))
  (defrole server
    (vars (tls_ch chan) (n secret text))
    (trace
      (recv tls_ch (cat "REQ" n))
      (send tls_ch (cat "RESP" n secret)))
    (uniq-orig secret)
    (inputs tls_ch)
    (conf tls_ch)
    (auth tls_ch)))

(defskeleton tls_secret
  (vars (tls_ch chan) (n secret text))
  (defstrandmax client (tls_ch tls_ch) (n n) (secret secret))
  (conf tls_ch)
  (auth tls_ch))

(defskeleton tls_secret
  (vars (tls_ch chan) (n secret text))
  (defstrandmax client (tls_ch tls_ch) (n n) (secret secret))
  (deflistener secret)
  (conf tls_ch)
  (auth tls_ch))
"""

_CHANNEL_PROTECTED_AST: Dict[str, Any] = {
    "protocol_name": "tls_secret_ir",
    "message_algebra": "basic",
    "herald_comment": "TLS Channel-Protected Secret Exchange IR",
    "roles": [
        {
            "role_name": "client",
            "variables": [
                {"name": "tls_ch", "sort": "chan"},
                {"name": "n", "sort": "text"},
                {"name": "secret", "sort": "text"},
            ],
            "trace": [
                {"direction": "send", "channel": "tls_ch", "message_term": ["cat", '"REQ"', "n"]},
                {"direction": "recv", "channel": "tls_ch", "message_term": ["cat", '"RESP"', "n", "secret"]},
            ],
            "inputs": ["tls_ch"],
            "unique_originating": ["n"],
            "confidential_channels": ["tls_ch"],
            "authenticated_channels": ["tls_ch"],
        },
        {
            "role_name": "server",
            "variables": [
                {"name": "tls_ch", "sort": "chan"},
                {"name": "n", "sort": "text"},
                {"name": "secret", "sort": "text"},
            ],
            "trace": [
                {"direction": "recv", "channel": "tls_ch", "message_term": ["cat", '"REQ"', "n"]},
                {"direction": "send", "channel": "tls_ch", "message_term": ["cat", '"RESP"', "n", "secret"]},
            ],
            "inputs": ["tls_ch"],
            "unique_originating": ["secret"],
            "confidential_channels": ["tls_ch"],
            "authenticated_channels": ["tls_ch"],
        },
    ],
    "primary_secrecy_goals": ["secret"],
    "skeletons": [
        {
            "protocol_name": "tls_secret_ir",
            "variables": [
                {"name": "tls_ch", "sort": "chan"},
                {"name": "n", "sort": "text"},
                {"name": "secret", "sort": "text"},
            ],
            "strands": [
                {"role_name": "client", "variable_bindings": {"tls_ch": "tls_ch", "n": "n", "secret": "secret"}},
            ],
            "confidential_channels": ["tls_ch"],
            "authenticated_channels": ["tls_ch"],
        },
        {
            "protocol_name": "tls_secret_ir",
            "variables": [
                {"name": "tls_ch", "sort": "chan"},
                {"name": "n", "sort": "text"},
                {"name": "secret", "sort": "text"},
            ],
            "strands": [
                {"role_name": "client", "variable_bindings": {"tls_ch": "tls_ch", "n": "n", "secret": "secret"}},
            ],
            "listeners": ["secret"],
            "confidential_channels": ["tls_ch"],
            "authenticated_channels": ["tls_ch"],
        },
    ],
}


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


def _write_synthetic_trajectory(
    run_root: Path,
    *,
    rfc_id: str,
    protocol_name: str,
    title: str,
    spec_slice: str,
    algebra: str = "basic",
    final_scm: str = _NSL_CLEAN_SCM,
    rejected_scm: str = _NSL_BROKEN_SCM,
) -> Path:
    """Creates a realistic verified `<stem>_trajectory.json` inside `run_root/<folder>/`."""
    folder = run_root / rfc_id.lower()
    folder.mkdir(parents=True, exist_ok=True)
    sas_goal = (
        f'(defgoal {protocol_name} (forall ((a b name) (n1 n2 text) (z strd)) '
        f'(implies (and (p "init" z 3) (non (privk a)) (non (privk b))) '
        f'(exists ((z-0 strd)) (p "resp" z-0 3)))))'
    )
    payload: Dict[str, Any] = {
        "schema_version": "1.1.0",
        "run_id": f"{rfc_id.lower()}_20260101T000000Z",
        "rfc_metadata": {
            "rfc_id": rfc_id,
            "rfc_title": title,
            "protocol_name": protocol_name,
            "algebra": algebra,
            "verbatim_rfc_slice": spec_slice,
        },
        "stage2_initial_extraction": {
            "initial_scm": rejected_scm,
        },
        "stage5_preflight_gate": {
            "final_passed": True,
            "repair_attempts": [
                {
                    "attempt_number": 1,
                    "parsed_diagnostic": "Received term cannot be fully destructured: (enc n1 a (pubk b))",
                    "rejected_scm": rejected_scm,
                    "crypto_regression_rejected": False,
                }
            ],
        },
        "stage6_cpsa4_solver": {
            "final_passed": True,
            "repair_attempts": [],
            "shapes_analysis_from_shapes_txt": {
                "total_preskeletons": 2,
                "total_realized_shapes": 1,
                "per_preskeleton_outcomes": [
                    {
                        "skeleton_index": 0,
                        "skeleton_type": "participant_pov",
                        "pov_role": "init",
                        "realized_shapes_count": 1,
                        "verdict": "AUTHENTICATED_MULTI_STRAND",
                    },
                    {
                        "skeleton_index": 1,
                        "skeleton_type": "secrecy_listener_pov",
                        "pov_role": "init",
                        "realized_shapes_count": 0,
                        "verdict": "SECRECY_PROVED_UNREALIZED",
                    },
                ],
            },
        },
        "quality_assessment": {
            "quality_tier": "GOLD",
            "modeling_defects": [],
        },
        "security_findings": {
            "authentication_profile": "MUTUAL_MULTI_STRAND",
            "parameter_agreement_status": "FULL_PARAMETER_AGREEMENT",
            "role_reflection_status": "NO_REFLECTION",
            "secrecy_status": "SECRECY_PROVED",
            "protected_secrets": ["n2"],
            "leaked_secrets": [],
            "vulnerabilities_and_anomalies": [],
            "defgoal_satisfaction_status": "ALL_SATISFIED",
            "shape_analysis_sentences_count": 1,
            "shape_analysis_sentences": [sas_goal],
            "mitre_defgoal_verification": {
                "executed": True,
                "overall_status": "ALL_SATISFIED",
                "goals": [
                    {
                        "goal_index": 0,
                        "goal_kind": "authentication",
                        "pov_role": "init",
                        "target_description": f"Peer authentication for init in {protocol_name}",
                        "goal_sexpr": sas_goal,
                        "satisfied": True,
                        "counterexample_labels": [],
                        "verdict": "SATISFIED",
                        "source": "auto_synthesized",
                    }
                ],
            },
        },
        "final_verified_output": {
            "final_scm_with_header": f";;; [RFC-ID: {rfc_id}]\n\n{final_scm}",
            "shape_analysis_sentences": [sas_goal],
        },
    }
    traj_path = folder / f"{protocol_name}_trajectory.json"
    traj_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return traj_path


# ---------------------------------------------------------------------------
# 1. Zero-leakage validator & deterministic reverse-spec synthesizer
# ---------------------------------------------------------------------------


def test_validate_spec_has_zero_cpsa_leakage() -> None:
    clean_prose = (
        "Protocol Specification: Mutual Challenge-Response\n"
        "1. Overview\n"
        "The initiator generates a fresh nonce and encrypts it under the responder's public key. "
        "The responder decrypts using its private key and returns an authenticated confirmation."
    )
    is_clean, violations = validate_spec_has_zero_cpsa_leakage(clean_prose)
    assert is_clean is True
    assert violations == []

    empty_ok, empty_v = validate_spec_has_zero_cpsa_leakage("   ")
    assert empty_ok is False
    assert "empty_spec_text" in empty_v

    leaked = (
        "Define (defprotocol nsl basic) with (defrole init) and defskeleton using uniq-orig, "
        "non-orig, defmacro, defgoal, and verify via cpsa4roletran with (enc n k)."
    )
    leaked_ok, leaked_v = validate_spec_has_zero_cpsa_leakage(leaked)
    assert leaked_ok is False
    assert len(leaked_v) >= 6


@pytest.mark.parametrize(
    ("filename", "algebra", "tags"),
    [
        ("unilateral.scm", "basic", ["defgoal", "pen-non-orig"]),
        ("dh_group_sig.scm", "diffie-hellman", ["conf", "auth", "uniq-gen", "diffie-hellman"]),
        ("dh_mim_hack.scm", "basic", ["defmacro"]),
        ("chan-unilateral.scm", "basic", ["conf", "auth"]),
    ],
)
def test_synthesize_deterministic_spec_zero_leakage_across_regimes(
    filename: str, algebra: str, tags: List[str]
) -> None:
    scm_path = MITRE_EXAMPLES_DIR / filename
    assert scm_path.exists(), f"Bundled MITRE example missing: {scm_path}"
    scm_text = scm_path.read_text(encoding="utf-8")
    spec = synthesize_deterministic_spec_from_scm(
        scm_text,
        filename=filename,
        algebra=algebra,
        feature_tags=tags,
        sas_formulas=[],
    )
    is_clean, violations = validate_spec_has_zero_cpsa_leakage(spec)
    assert is_clean is True, f"Reverse-spec leaked CPSA tokens for {filename}: {violations}"
    assert "Protocol Specification:" in spec
    assert "4. Security Objectives" in spec


# ---------------------------------------------------------------------------
# 2. MITRE-149 live audit & corpus subset build
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_audit_single_mitre_example_and_build_mitre_149_subset(
    tmp_path: Path,
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    subset_dir = tmp_path / "mitre_subset"
    subset_dir.mkdir()
    chosen_files = [
        "unilateral.scm",
        "chan-unilateral.scm",
        "dh_group_sig.scm",
        "dh_mim_hack.scm",
    ]
    for fname in chosen_files:
        shutil.copy(MITRE_EXAMPLES_DIR / fname, subset_dir / fname)

    # Single-file audit on unilateral.scm (has native defgoals + SAS + mutants)
    uni_rec = audit_single_mitre_example(
        subset_dir / "unilateral.scm",
        timeout_seconds=8.0,
        include_mutants=True,
        max_mutants=2,
    )
    assert uni_rec["compiled_ok"] is True
    assert uni_rec["zero_leakage_spec"] is True
    assert uni_rec["sas_formulas_count"] >= 1
    assert uni_rec["goalsat_executed"] is True
    assert len(uni_rec["native_goals"]) >= 1
    assert uni_rec["mutant_pairs_count"] >= 1

    # Corpus build over the 4-file subset writing all 3 artifacts
    out_dir = tmp_path / "mitre_out"
    res = build_mitre_149_corpus(
        examples_dir=subset_dir,
        output_dir=out_dir,
        include_mutants=True,
        max_mutants_per_example=2,
        timeout_per_file=8.0,
    )
    assert res["total_examples"] == 4
    assert res["compiled_ok"] == 4
    assert res["zero_leakage_specs_count"] == 4
    assert res["sas_formulas_total"] >= 4
    assert res["mutant_pairs_count"] >= 2
    assert res["feature_counts"]["defmacro"] >= 1
    assert res["feature_counts"]["conf"] >= 1
    assert res["feature_counts"]["auth"] >= 1
    assert res["feature_counts"]["diffie-hellman"] >= 1
    assert res["feature_counts"]["defgoal"] >= 1

    corpus_jsonl = Path(res["artifact_paths"]["corpus_jsonl"])
    mutants_jsonl = Path(res["artifact_paths"]["mutants_dpo_jsonl"])
    audit_json = Path(res["artifact_paths"]["audit_json"])
    assert corpus_jsonl.exists() and len(corpus_jsonl.read_text(encoding="utf-8").splitlines()) == 4
    assert mutants_jsonl.exists() and len(mutants_jsonl.read_text(encoding="utf-8").splitlines()) == res["mutant_pairs_count"]
    assert audit_json.exists()
    audit_obj = json.loads(audit_json.read_text(encoding="utf-8"))
    assert audit_obj["compiled_ok"] == 4
    assert any(
        rec.levelno == logging.INFO and "MITRE-149 corpus build complete" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


# ---------------------------------------------------------------------------
# 3. Curriculum miner: all 6 regimes, MIB filtering, dedup, balanced top_k
# ---------------------------------------------------------------------------


def test_classify_protocol_regimes_all_six_and_structural_overrides() -> None:
    samples = {
        "diffie_hellman": "Ephemeral Diffie-Hellman key exchange over X25519 with HKDF-Extract and ECDHE.",
        "stateful_ratchet": "Double Ratchet protocol updating root key, sending chain, and epoch key state.",
        "commit_then_reveal": "OAuth PKCE commit-and-reveal flow using code_challenge S256 and code_verifier.",
        "multi_party_3plus": "Kerberos Key Distribution Center (KDC) issuing ticket-granting credentials across three-party roles.",
        "channel_layered_tls": "DPoP sender-constrained access token with TLS channel binding over mutual TLS.",
        "basic_two_party": "Simple two-party challenge-response handshake using a shared secret HMAC and nonce.",
    }
    for expected_regime, text in samples.items():
        info = classify_protocol_regimes(text)
        assert info["primary_regime"] == expected_regime, f"Expected {expected_regime}, got {info}"
        assert expected_regime in info["matched_regimes"]

    # Structural CPSA overrides boost hard regimes cleanly
    override = classify_protocol_regimes(
        "Plain protocol prose.",
        algebra="diffie-hellman",
        feature_tags=["locn", "conf"],
        role_count=3,
    )
    assert set(override["hard_regimes"]) >= {
        "diffie_hellman",
        "stateful_ratchet",
        "channel_layered_tls",
        "multi_party_3plus",
    }
    assert override["difficulty_score"] > 10.0


def test_mine_hard_protocol_curriculum_filters_mibs_dedups_and_balances(
    tmp_path: Path,
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    src_dir = tmp_path / "standards"
    src_dir.mkdir()

    def _make_doc(title: str, body: str) -> str:
        filler = "\n".join(f"Section {i}: Normative exchange details." for i in range(1, 35))
        return (
            f"Protocol-Title: {title}\n\n"
            f"Abstract\n\n"
            f"{body}\n\n"
            f"Client ---> Server : Request(nonce, signature, key)\n"
            f"The client MUST send the authenticated message and the server MUST verify the signature.\n\n"
            f"{filler}\n"
        )

    # 1. All 6 protocol regimes
    (src_dir / "draft-example-edhoc-01.txt").write_text(
        _make_doc("EDHOC Ephemeral Diffie-Hellman Handshake", "Ephemeral Diffie-Hellman X25519 ECDHE key exchange with HKDF-Extract."),
        encoding="utf-8",
    )
    # Near-duplicate newer draft revision -> MUST deduplicate to 1!
    (src_dir / "draft-example-edhoc-02.txt").write_text(
        _make_doc("EDHOC Ephemeral Diffie-Hellman Handshake", "Ephemeral Diffie-Hellman X25519 ECDHE key exchange with HKDF-Extract and EDHOC."),
        encoding="utf-8",
    )
    (src_dir / "double_ratchet_spec.md").write_text(
        _make_doc("Double Ratchet Messaging Protocol", "Double Ratchet protocol maintaining root key, chain key, and epoch transition state."),
        encoding="utf-8",
    )
    (src_dir / "pkce_commit_reveal.txt").write_text(
        _make_doc("PKCE Commit-and-Reveal Authorization", "PKCE commit-and-reveal exchange with code_challenge, S256 hash commitment, and code_verifier."),
        encoding="utf-8",
    )
    (src_dir / "kerberos_kdc_3party.txt").write_text(
        _make_doc("Three-Party Kerberos KDC Authentication", "Key Distribution Center (KDC) ticket-granting service authenticating three-party principals."),
        encoding="utf-8",
    )
    (src_dir / "dpop_tls_binding.txt").write_text(
        _make_doc("DPoP Sender-Constrained Token Binding", "DPoP demonstrating proof-of-possession over mutual TLS channel binding and OAuth 2.1."),
        encoding="utf-8",
    )
    (src_dir / "basic_challenge_resp.txt").write_text(
        _make_doc("Simple Challenge-Response Authentication", "Two-party challenge-response handshake using shared secret HMAC and fresh nonce."),
        encoding="utf-8",
    )
    # 2. SNMP MIB document -> MUST be filtered out!
    (src_dir / "rfc4000_mib.txt").write_text(
        "Request for Comments: 4000\n\n"
        "Definitions of Managed Objects for Authentication MIB\n\n"
        "Abstract\n"
        "This memo defines a portion of the Management Information Base (MIB) for use with SNMP.\n"
        + ("MIB OID entry\n" * 40),
        encoding="utf-8",
    )

    manifest_out = tmp_path / "curriculum_manifest.json"
    summary = mine_hard_protocol_curriculum([src_dir], output_path=manifest_out, top_k=5)

    assert manifest_out.exists()
    assert summary["total_scanned"] == 8
    assert summary["filtered_out_count"] >= 1
    assert summary["deduplicated_candidates"] == 6  # 7 eligible minus 1 duplicate draft revision
    assert all("mib" not in c["path"].lower() for c in summary["top_candidates"])
    # Balanced top_k=5 picks 1 from each of the 5 hard regimes before basic_two_party!
    assert len(summary["top_candidates"]) == 5
    for hard_r in ("diffie_hellman", "stateful_ratchet", "commit_then_reveal", "multi_party_3plus", "channel_layered_tls"):
        assert summary["top_k_by_regime"][hard_r] == 1
    assert summary["top_k_by_regime"]["basic_two_party"] == 0
    assert set(summary["by_regime"].keys()) == set(CRYPTO_REGIMES)
    assert any(
        rec.levelno == logging.INFO and "Curriculum mining complete" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


# ---------------------------------------------------------------------------
# 4. 4-task multitask bundle builder (clean CI + live MITRE subset)
# ---------------------------------------------------------------------------


def test_build_multitask_training_bundle_clean_ci_trajectories_all_4_tasks_and_oversampling(
    tmp_path: Path,
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    """Runs cleanly even without MITRE binaries, verifying all 4 SFT tasks, DPO audit,
    GRPO prompts, zero cross-split leakage, and train-only hard-regime oversampling."""
    runs_dir = tmp_path / "runs"
    # Create 4 basic protocols + 2 hard-regime protocols so train/val/test all populate
    # and train has basic > hard triggering train-only oversampling.
    basic_specs = [
        ("RFC9101", "proto_basic_a", "Basic Handshake Alpha", "Two-party challenge-response handshake using HMAC and nonce `alpha_nonce`."),
        ("RFC9102", "proto_basic_b", "Basic Handshake Beta", "Two-party challenge-response handshake using symmetric key and nonce `beta_nonce`."),
        ("RFC9103", "proto_basic_c", "Basic Handshake Gamma", "Two-party mutual authentication using digital signature and nonce `gamma_nonce`."),
        ("RFC9104", "proto_basic_d", "Basic Handshake Delta", "Two-party session key establishment with authenticator and nonce `delta_nonce`."),
    ]
    hard_specs = [
        ("RFC9201", "proto_dh_e", "Ephemeral DH Protocol", "Diffie-Hellman X25519 ECDHE handshake with HKDF-Extract and ephemeral key `ephem_k`."),
        ("RFC9202", "proto_pkce_f", "PKCE Commit Protocol", "OAuth PKCE commit-and-reveal exchange with `code_challenge` and `code_verifier`."),
    ]
    for rfc_id, pname, title, spec_slice in basic_specs:
        _write_synthetic_trajectory(runs_dir, rfc_id=rfc_id, protocol_name=pname, title=title, spec_slice=spec_slice)
    for rfc_id, pname, title, spec_slice in hard_specs:
        _write_synthetic_trajectory(runs_dir, rfc_id=rfc_id, protocol_name=pname, title=title, spec_slice=spec_slice)

    bundle_out = tmp_path / "bundle_clean_ci"
    report = build_multitask_training_bundle(
        target_runs=[runs_dir],
        output_dir=bundle_out,
        include_mitre_149=False,
        include_mutant_dpo=False,
        target_format="scm",
        min_quality_tier="BRONZE",
        val_ratio=0.2,
        test_ratio=0.2,
        seed=42,
        oversample_hard_regimes=True,
    )

    assert report["total_protocols"] == 6
    assert report["audit_passed"] is True
    assert report["leakage_free"] is True
    assert report["cross_split_cluster_leaks"] == 0
    assert report["cross_split_protocol_leaks"] == 0
    assert report["non_train_oversampled_count"] == 0
    assert report["dpo_audit"]["audit_passed"] is True
    assert report["dpo_audit"]["nonzero_comment_delta_count"] == 0
    assert report["sft_oversampled_added_count"] > 0
    assert report["grpo_prompts_count"] == 6

    # All 4 SFT tasks present!
    for t_name in TASK_TYPES:
        assert report["task_counts"][t_name] >= 1, f"Missing SFT task '{t_name}'"

    # Verify files on disk
    sft_path = Path(report["artifact_paths"]["sft_multitask_jsonl"])
    dpo_path = Path(report["artifact_paths"]["dpo_pairs_jsonl"])
    grpo_path = Path(report["artifact_paths"]["grpo_prompts_jsonl"])
    audit_path = Path(report["artifact_paths"]["multitask_audit_report_json"])
    assert sft_path.exists() and dpo_path.exists() and grpo_path.exists() and audit_path.exists()

    sft_rows = [json.loads(ln) for ln in sft_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    # Verify defgoal_synthesis prompt strips any real `(defgoal <proto> ...)` from the input model block!
    defgoal_rows = [r for r in sft_rows if r["task_type"] == "defgoal_synthesis"]
    assert defgoal_rows
    for row in defgoal_rows:
        user_msg = row["messages"][1]["content"]
        asst_msg = row["messages"][2]["content"]
        model_block = user_msg.split("CPSA 4.4.9 Protocol Model (.scm):", 1)[1].split("Emit ONLY", 1)[0]
        assert "(defgoal " not in model_block
        assert asst_msg.startswith("(defgoal ")

    # Verify zero oversampled records in val/test
    for row in sft_rows:
        if row["split"] in ("val", "test"):
            assert row.get("is_oversampled") is False

    # Verify GRPO rows have prompt, spec_text, reference_tokens
    grpo_rows = [json.loads(ln) for ln in grpo_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(grpo_rows) == 6
    for grow in grpo_rows:
        assert isinstance(grow["prompt"], list) and len(grow["prompt"]) == 2
        assert grow["spec_text"]
        assert isinstance(grow["reference_tokens"], list)

    assert any(
        rec.levelno == logging.INFO and "Built multitask bundle" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_build_multitask_training_bundle_live_with_mitre_subset_and_hardened_dpo(
    tmp_path: Path,
) -> None:
    runs_dir = tmp_path / "runs_live"
    _write_synthetic_trajectory(
        runs_dir,
        rfc_id="RFC9301",
        protocol_name="nsl_traj",
        title="Needham-Schroeder-Lowe Handshake",
        spec_slice="Initiator sends `{n1, a}_{pubk(b)}` to responder, responder replies with `{n1, n2, b}_{pubk(a)}`.",
    )
    mitre_sub = tmp_path / "mitre_sub"
    mitre_sub.mkdir()
    for fname in ("unilateral.scm", "chan-unilateral.scm", "dh_group_sig.scm", "dh_mim_hack.scm"):
        shutil.copy(MITRE_EXAMPLES_DIR / fname, mitre_sub / fname)

    out_dir = tmp_path / "bundle_live"
    report = build_multitask_training_bundle(
        target_runs=[runs_dir],
        output_dir=out_dir,
        include_mitre_149=True,
        mitre_examples_dir=mitre_sub,
        include_mutant_dpo=True,
        max_mutants_per_protocol=2,
        target_format="scm",
        val_ratio=0.2,
        test_ratio=0.2,
        seed=7,
        oversample_hard_regimes=True,
    )
    assert report["trajectory_protocols_count"] == 1
    assert report["mitre_149_protocols_count"] == 4
    assert report["audit_passed"] is True
    assert report["leakage_free"] is True
    assert report["cross_split_cluster_leaks"] == 0
    assert report["dpo_audit"]["audit_passed"] is True
    assert report["dpo_audit"]["cpsa4pp_canonicalized_count"] >= 1
    assert report["dpo_audit"]["cpsa4diff_verified_count"] >= 1
    for t_name in TASK_TYPES:
        assert report["task_counts"][t_name] >= 1


# ---------------------------------------------------------------------------
# 5. hygiene.py / dataset_builder.py / mutant_dpo_generator.py hardening
# ---------------------------------------------------------------------------


def test_verify_dpo_structural_diff_drops_cosmetic_only_pairs(
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    cosmetic_variant = _NSL_CLEAN_SCM.replace(
        "(non-orig (privk a) (privk b))",
        '(non-orig (privk a) (privk b)) (comment "pure cosmetic comment")',
        1,
    )
    has_diff, _ = verify_dpo_structural_diff(cosmetic_variant, _NSL_CLEAN_SCM)
    assert has_diff is False
    assert any(
        rec.levelno == logging.WARNING and "ZERO structural diff" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )

    real_has_diff, _ = verify_dpo_structural_diff(_NSL_BROKEN_SCM, _NSL_CLEAN_SCM)
    assert real_has_diff is True

    # _build_sft_and_dpo_records drops cosmetic-only repair_log attempts cleanly
    traj_with_cosmetic = {
        "rfc_metadata": {
            "rfc_id": "RFC9400",
            "rfc_title": "NSL Cosmetic Test",
            "protocol_name": "nsl",
            "algebra": "basic",
            "verbatim_rfc_slice": "NSL mutual authentication protocol.",
        },
        "stage5_preflight_gate": {
            "final_passed": True,
            "repair_attempts": [
                {
                    "attempt_number": 1,
                    "parsed_diagnostic": "Cosmetic retry",
                    "rejected_scm": cosmetic_variant,
                },
                {
                    "attempt_number": 2,
                    "parsed_diagnostic": "Received term cannot be fully destructured",
                    "rejected_scm": _NSL_BROKEN_SCM,
                },
            ],
        },
        "stage6_cpsa4_solver": {"final_passed": True, "repair_attempts": []},
        "quality_assessment": {"quality_tier": "GOLD", "modeling_defects": []},
        "final_verified_output": {"final_scm_with_header": _NSL_CLEAN_SCM},
    }
    _sft, dpo_pairs = _build_sft_and_dpo_records(
        traj_with_cosmetic,
        thinking_block="<think>Analyze NSL.</think>",
        target_format="scm",
        include_mutant_dpo=False,
    )
    # Only the genuine structural defect (attempt #2) survives!
    assert len(dpo_pairs) == 1
    assert dpo_pairs[0].attempt_number == 2
    audit = build_dpo_audit_report([p.model_dump() for p in dpo_pairs], target_format="scm")
    assert audit["audit_passed"] is True


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_normalize_dpo_scm_pair_cpsa4pp_canonicalization_and_channel_mutants_scm_and_json() -> None:
    # 1. cpsa4pp canonicalization on valid pair
    messy_chosen = _NSL_CLEAN_SCM.replace("(defprotocol nsl basic", "(defprotocol   nsl   basic")
    c_out, r_out, metrics = _normalize_dpo_scm_pair(
        messy_chosen,
        _NSL_BROKEN_SCM,
        rfc_title="NSL",
        protocol_name="nsl",
        compiler_diagnostic="Received term cannot be fully destructured",
    )
    assert metrics["cpsa4pp_canonicalized"] is True
    assert metrics["comment_delta_chars"] == 0
    assert metrics["herald_identical"] is True
    assert c_out != r_out

    # 2. missing_channel_auth_conf_defect candidate & live compiler verification in SCM
    scm_cands = _mutate_scm_candidates(_CHANNEL_PROTECTED_SCM, is_dh=False)
    assert any(name == "missing_channel_auth_conf_defect" for name, _, _, _ in scm_cands)

    scm_prompt = [
        {"role": "system", "content": DPO_CODE_ONLY_SCM_SYSTEM_PROMPT},
        {"role": "user", "content": "Formalize TLS channel-protected secret exchange."},
    ]
    scm_mutants = generate_compiler_verified_mutant_dpo_pairs(
        prompt_messages=scm_prompt,
        chosen_target=_CHANNEL_PROTECTED_SCM,
        target_format="scm",
        max_mutants=6,
    )
    chan_muts_scm = [m for m in scm_mutants if m.mutation_type == "missing_channel_auth_conf_defect"]
    assert len(chan_muts_scm) == 1
    assert "(conf tls_ch)" not in chan_muts_scm[0].rejected_response
    assert "(auth tls_ch)" not in chan_muts_scm[0].rejected_response
    assert "conf/auth" in chan_muts_scm[0].compiler_diagnostic

    # 3. missing_channel_auth_conf_defect candidate & live compiler verification in JSON-IR
    json_cands = _mutate_json_ast_candidates(_CHANNEL_PROTECTED_AST)
    assert any(name == "missing_channel_auth_conf_defect" for name, _, _, _, _ in json_cands)

    json_prompt = [
        {"role": "system", "content": DPO_CODE_ONLY_JSON_SYSTEM_PROMPT},
        {"role": "user", "content": "Formalize TLS channel-protected secret exchange in JSON-IR."},
    ]
    json_mutants = generate_compiler_verified_mutant_dpo_pairs(
        prompt_messages=json_prompt,
        chosen_target=json.dumps(_CHANNEL_PROTECTED_AST, indent=2),
        target_format="json",
        chosen_ast=_CHANNEL_PROTECTED_AST,
        max_mutants=6,
    )
    chan_muts_json = [m for m in json_mutants if m.mutation_type == "missing_channel_auth_conf_defect"]
    assert len(chan_muts_json) == 1
    rej_obj = json.loads(chan_muts_json[0].rejected_response)
    assert all(not r.get("confidential_channels") and not r.get("authenticated_channels") for r in rej_obj["roles"])
    assert all(not s.get("confidential_channels") and not s.get("authenticated_channels") for s in rej_obj["skeletons"])
