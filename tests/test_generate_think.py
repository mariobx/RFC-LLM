"""Unit and integration tests for Phase 3 Hindsight Reasoning (<think>) Synthesizer."""

import asyncio
import csv
import json
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
import pytest

from rfc_llm.cli.think_cmd import resolve_output_bundle_dir
from rfc_llm.generate_think.think_schema import (
    SynthesizedJsonReasoningSteps,
    SynthesizedReasoningSteps,
    ThinkArtifactBundle,
)
from rfc_llm.intermediate_representation.protocol_syntax_tree import CPSAProtocolSpecification
from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.generate_think.dspy_think_synthesizer import (
    CPSAHindsightJsonReasoningSignature,
    CPSAHindsightReasoningSignature,
    CPSAHindsightThinkModule,
    _clean_herald_comment,
    _clean_rfc_title,
    _clean_scm_herald_repair_logs,
    _clean_spec_slice,
    _humanize_compiler_diagnostic,
    _parse_think_synthesizer_json,
    _sanitize_hindsight_leakage,
    _strip_archival_scm_headers,
    build_json_sft_system_prompt,
    compile_deterministic_reasoning_steps,
    compute_spec_body_sha256,
    discover_trajectories,
    generate_think_for_trajectory,
    process_run_directory,
    process_targets,
)
from rfc_llm.visualizer.think_server import ThinkVisualizerServer


def _sample_trajectory_dict() -> dict:
    return {
        "schema_version": "1.0.0",
        "run_id": "rfc 9999_20261022T190000Z",
        "timestamp_utc": "2026-10-22T19:00:00Z",
        "duration_seconds": 12.5,
        "rfc_metadata": {
            "rfc_id": "RFC 9999",
            "rfc_title": "Test Mutual Auth Protocol",
            "protocol_name": "test_proto",
            "algebra": "basic",
            "participating_principals": ["init", "resp"],
            "selected_sections": ["2"],
            "sliced_lines_count": 10,
            "verbatim_rfc_slice": "2. Protocol Handshake\nInit sends encrypted nonce n under k to Resp.",
        },
        "stage2_initial_extraction": {
            "schema_self_correction_triggered": False,
            "schema_validation_error": None,
            "initial_ast": None,
            "initial_scm": None,
        },
        "stage5_preflight_gate": {
            "validator_binary": "cpsa4roletran",
            "roletran_algebra_supported": True,
            "initial_passed": False,
            "final_passed": True,
            "total_attempts": 1,
            "compiled_defproc_output": "(defproc ...)",
            "repair_attempts": [
                {
                    "attempt_number": 1,
                    "cycle_detected": False,
                    "rejected_ast": {},
                    "rejected_scm": "(defprotocol test_proto basic (defrole init ...))",
                    "raw_stderr": ":5:4: Received term cannot be fully destructured",
                    "parsed_diagnostic": "Received term cannot be fully destructured",
                    "rag_query": "cpsa4roletran received term destructured inputs",
                    "retrieved_chunk_ids": [95, 114],
                    "repaired_ast": {},
                    "repaired_scm": "(defprotocol test_proto basic (defrole init (inputs ch k) ...))",
                    "passed_after_repair": True,
                }
            ],
        },
        "stage6_cpsa4_solver": {
            "validator_binary": "cpsa4",
            "initial_passed": True,
            "final_passed": True,
            "total_attempts": 0,
            "repair_attempts": [],
            "exploration_telemetry_from_txt": {
                "source_file": "test_proto.txt",
                "txt_file_size_bytes": 1200,
                "total_explored_labels": 4,
                "dead_branch_nodes_count": 0,
                "step_limit_or_bound_hit": False,
                "state_explosion_detected": False,
                "dead_preskeleton_diagnostics": [],
            },
            "shapes_analysis_from_shapes_txt": {
                "source_file": "test_proto_shapes.txt",
                "shapes_file_size_bytes": 800,
                "total_preskeletons": 2,
                "total_realized_shapes": 1,
                "per_preskeleton_outcomes": [
                    {
                        "skeleton_index": 0,
                        "root_label": 0,
                        "skeleton_type": "participant_pov",
                        "comment": "Initiator POV",
                        "has_deflistener": False,
                        "listener_term": None,
                        "realized_shape_labels": [1],
                        "realized_shapes_count": 1,
                        "max_strands_in_realized_shape": 2,
                        "instantiated_roles_in_shape": [
                            {"role": "init", "height": 2},
                            {"role": "resp", "height": 2},
                        ],
                        "is_trivial_single_strand_shape": False,
                        "goal_satisfied": None,
                        "verdict": "AUTHENTICATED_MULTI_STRAND",
                    }
                ],
            },
        },
        "quality_assessment": {
            "quality_tier": "GOLD",
            "all_participant_povs_realized": True,
            "all_participant_povs_multi_strand": True,
            "all_secrecy_listeners_unrealized": True,
            "post_training_routing": {
                "eligible_for_sft_positive": True,
                "dpo_contrastive_pairs_available": 1,
                "compiler_repair_trajectories_available": 1,
            },
        },
        "final_verified_output": {
            "final_ast": {
                "protocol_name": "test_proto",
                "message_algebra": "basic",
                "herald_comment": "Test mutual auth protocol",
                "roles": [
                    {
                        "role_name": "init",
                        "description": "Initiator role",
                        "variables": [
                            {"name": "ch", "sort": "chan", "description": "Channel", "rfc_field": "Sec 2"},
                            {"name": "n", "sort": "text", "description": "Fresh nonce", "rfc_field": "Sec 2"},
                            {"name": "k", "sort": "akey", "description": "Public key", "rfc_field": "Sec 2"},
                        ],
                        "trace": [
                            {
                                "direction": "send",
                                "channel": "ch",
                                "message_term": ["enc", "n", "k"],
                                "description": "Send encrypted nonce",
                            },
                            {
                                "direction": "recv",
                                "channel": "ch",
                                "message_term": "n",
                                "description": "Receive plaintext nonce",
                            },
                        ],
                        "inputs": ["ch", "k"],
                        "outputs": ["n"],
                        "unique_originating": ["n"],
                        "unique_generated": [],
                        "non_originating": [],
                    }
                ],
                "skeletons": [
                    {
                        "protocol_name": "test_proto",
                        "description": "Initiator POV",
                        "variables": [
                            {"name": "n", "sort": "text"},
                            {"name": "k", "sort": "akey"},
                        ],
                        "strands": [
                            {"role_name": "init", "variable_bindings": {"n": "n", "k": "k"}},
                        ],
                        "non_originating": [["invk", "k"]],
                        "unique_originating": ["n"],
                        "listeners": [],
                        "comment": "Initiator POV",
                    }
                ],
            },
            "final_scm_with_header": ";;; [RFC-ID: RFC 9999]\n(defprotocol test_proto basic ...)",
            "distilled_shapes_txt": "(herald ...)",
        },
    }


def test_deterministic_reasoning_compiler_and_hindsight_sanitizer():
    traj = _sample_trajectory_dict()
    traj["final_verified_output"]["final_ast"]["herald_comment"] = None
    traj["stage5_preflight_gate"]["repair_attempts"][0]["parsed_diagnostic"] = (
        "/home/user/RFC-LLM/output/run_1/rfc9999/test_proto.scm:10:57: Received term cannot be fully destructured"
    )
    steps = compile_deterministic_reasoning_steps(traj)
    assert isinstance(steps, SynthesizedReasoningSteps)
    assert "RFC 9999" in steps.step1_protocol_and_algebra
    assert "Scope note: None" not in steps.step1_protocol_and_algebra
    assert "`n` (sort `text`)" in steps.step2_principals_and_variables
    assert "(send ch (enc n k))" in steps.step3_message_flow_and_terms
    assert "Wait—let me check pre-flight role executability" in steps.step4_compiler_backtracking_and_invariants
    assert "/home/user" not in steps.full_thinking_monologue
    assert "Received term cannot be fully destructured" in steps.step4_compiler_backtracking_and_invariants

    leaked = "<think>Looking at the provided AST and in the given final_scm, we use basic.</think>"
    cleaned = _sanitize_hindsight_leakage(leaked)
    assert "provided AST" not in cleaned
    assert "given final_scm" not in cleaned
    assert not cleaned.startswith("<think>")


def test_process_run_directory_creates_think_json_and_updates_metadata_index(tmp_path: Path):
    run_dir = tmp_path / "run_2026-10-22_19-00-00"
    rfc_dir = run_dir / "rfc9999"
    rfc_dir.mkdir(parents=True)

    traj_path = rfc_dir / "test_proto_trajectory.json"
    traj_path.write_text(json.dumps(_sample_trajectory_dict(), indent=2), encoding="utf-8")

    index_path = run_dir / "metadata_index.json"
    index_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "run_directory": str(run_dir.resolve()),
                "total_rfcs_processed": 1,
                "metadata_json_files": [str(traj_path.resolve())],
                "rfc_directories": [str(rfc_dir.resolve())],
                "runs": [
                    {
                        "rfc_id": "RFC 9999",
                        "protocol_name": "test_proto",
                        "is_eligible": True,
                        "build_successful": True,
                        "quality_tier": "GOLD",
                        "rfc_directory": str(rfc_dir.resolve()),
                        "scm_file": str((rfc_dir / "test_proto.scm").resolve()),
                        "metadata_json_file": str(traj_path.resolve()),
                        "error_message": None,
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    think_files = process_run_directory(
        target_path=run_dir,
        mode="deterministic",
        min_tier="GOLD",
        export_jsonl=True,
    )

    assert len(think_files) == 1
    think_path = rfc_dir / "test_proto_think.json"
    assert think_files[0] == think_path
    assert think_path.exists()

    bundle = ThinkArtifactBundle.model_validate_json(think_path.read_text(encoding="utf-8"))
    assert bundle.thinking_block.startswith("<think>\n")
    assert bundle.thinking_block.endswith("\n</think>")
    assert len(bundle.sft_messages) == 3
    assert bundle.sft_messages[2]["content"].startswith("<think>\n")
    # Post-hoc archival headers must be stripped from SFT assistant targets to prevent oracle leakage
    assert ";;; [RFC-ID:" not in bundle.sft_messages[2]["content"]
    assert "(defprotocol test_proto basic ...)" in bundle.sft_messages[2]["content"]
    assert len(bundle.dpo_contrastive_pairs) == 1
    assert bundle.dpo_contrastive_pairs[0].stage == "stage5_roletran"
    assert bundle.dpo_contrastive_pairs[0].pair_source == "repair_log"
    # Default DPO pairs are zero-leakage code-only (no hindsight <think> prefix)
    assert not bundle.dpo_contrastive_pairs[0].rejected_response.startswith("<think>")
    assert bundle.dpo_contrastive_pairs[0].think_chosen_bias == 0
    assert bundle.dpo_contrastive_pairs[0].comment_delta_chars == 0
    assert "(defprotocol test_proto basic (defrole init ...))" in bundle.dpo_contrastive_pairs[0].rejected_response
    assert (rfc_dir / "test_proto_train.txt").exists()
    assert (rfc_dir / "test_proto_sft.jsonl").exists()

    updated_index = json.loads(index_path.read_text(encoding="utf-8"))
    assert str(think_path.resolve()) in updated_index["think_json_files"]
    assert updated_index["runs"][0]["think_json_file"] == str(think_path.resolve())
    assert (run_dir / "sft_train.jsonl").exists()
    assert (run_dir / "dpo_pairs.jsonl").exists()


def test_stale_remote_metadata_index_paths_are_remapped_and_updated(tmp_path: Path):
    run_dir = tmp_path / "run_2026-11-18_11-43-55"
    rfc_dir = run_dir / "rfc9999"
    rfc_dir.mkdir(parents=True)

    traj_path = rfc_dir / "test_proto_trajectory.json"
    traj_path.write_text(json.dumps(_sample_trajectory_dict(), indent=2), encoding="utf-8")

    # Simulate pulled run from remote box with stale /home/user/... absolute paths
    remote_traj = "/home/user/RFC-LLM/output/run_2026-11-18_11-43-55/rfc9999/test_proto_trajectory.json"
    index_path = run_dir / "metadata_index.json"
    index_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "run_directory": "/home/user/RFC-LLM/output/run_2026-11-18_11-43-55",
                "metadata_json_files": [remote_traj],
                "runs": [
                    {
                        "rfc_id": "RFC 9999",
                        "protocol_name": "test_proto",
                        "quality_tier": "GOLD",
                        "metadata_json_file": remote_traj,
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    discovered = discover_trajectories([run_dir], min_tier="SILVER")
    assert len(discovered) == 1
    assert discovered[0][0] == traj_path.resolve()

    think_files = process_run_directory(run_dir, mode="deterministic", min_tier="SILVER")
    assert len(think_files) == 1
    assert think_files[0] == (rfc_dir / "test_proto_think.json").resolve()

    updated_index = json.loads(index_path.read_text(encoding="utf-8"))
    assert updated_index["runs"][0]["think_json_file"] == str(think_files[0])


def test_skip_existing_reuse_and_llm_upgrade_from_deterministic(tmp_path: Path):
    rfc_dir = tmp_path / "rfc9999"
    rfc_dir.mkdir(parents=True)
    traj_path = rfc_dir / "test_proto_trajectory.json"
    traj_path.write_text(json.dumps(_sample_trajectory_dict(), indent=2), encoding="utf-8")

    # First pass generates deterministic artifact
    first_path = generate_think_for_trajectory(traj_path, mode="deterministic", overwrite=False)
    assert first_path.exists()

    # Second deterministic pass with overwrite=False reuses without calling compiler again
    with patch(
        "rfc_llm.generate_think.dspy_think_synthesizer.compile_deterministic_reasoning_steps",
        side_effect=AssertionError("Should reuse existing deterministic artifact"),
    ):
        reused_path = generate_think_for_trajectory(traj_path, mode="deterministic", overwrite=False)
        assert reused_path == first_path

    # Explicit mode="llm" MUST upgrade an existing deterministic stub even with overwrite=False
    fake_steps = compile_deterministic_reasoning_steps(_sample_trajectory_dict())
    with patch(
        "rfc_llm.generate_think.dspy_think_synthesizer.synthesize_reasoning_steps_via_dspy_or_llm",
        return_value=(fake_steps, "dspy_hindsight_llm"),
    ) as mock_llm:
        upgraded_path = generate_think_for_trajectory(
            traj_path,
            model="openai/test-model",
            mode="llm",
            overwrite=False,
        )
        assert mock_llm.call_count == 1
        upgraded_bundle = ThinkArtifactBundle.model_validate_json(upgraded_path.read_text(encoding="utf-8"))
        assert upgraded_bundle.synthesis_mode == "dspy_hindsight_llm"
        assert upgraded_bundle.synthesis_model == "openai/test-model"

    # Subsequent mode="llm" with overwrite=False now reuses the LLM artifact
    with patch(
        "rfc_llm.generate_think.dspy_think_synthesizer.synthesize_reasoning_steps_via_dspy_or_llm",
        side_effect=AssertionError("Should reuse existing LLM artifact"),
    ):
        reused_llm = generate_think_for_trajectory(
            traj_path,
            model="openai/test-model",
            mode="llm",
            overwrite=False,
        )
        assert reused_llm == upgraded_path


def test_multi_run_deduplication_and_self_contained_bundle_export(tmp_path: Path):
    run_a = tmp_path / "run_a"
    run_b = tmp_path / "run_b"
    proto_a = run_a / "rfc9999"
    proto_b = run_b / "rfc9999"
    proto_a.mkdir(parents=True)
    proto_b.mkdir(parents=True)

    # run_a has SILVER (lower tier), run_b has GOLD (higher tier) + full companion artifacts
    traj_silver = _sample_trajectory_dict()
    traj_silver["quality_assessment"]["quality_tier"] = "SILVER"
    (proto_a / "test_proto_trajectory.json").write_text(json.dumps(traj_silver), encoding="utf-8")

    traj_gold = _sample_trajectory_dict()
    traj_gold["quality_assessment"]["quality_tier"] = "GOLD"
    # Verify modern string KB section/example IDs validate alongside legacy integer chunk IDs
    traj_gold["stage5_preflight_gate"]["repair_attempts"][0]["retrieved_chunk_ids"] = [
        "01_core_rules/07_compiler_diagnostics.md#rndx",
        "03_examples_scm/dh_group_sig.scm",
        114,
    ]
    (proto_b / "test_proto_trajectory.json").write_text(json.dumps(traj_gold), encoding="utf-8")
    (proto_b / "test_proto.scm").write_text(";;; [RFC-ID: RFC 9999]\n(defprotocol test_proto basic)\n", encoding="utf-8")
    (proto_b / "test_proto_shapes.xhtml").write_text("<html><body><svg></svg></body></html>", encoding="utf-8")
    (proto_b / "test_proto.xhtml").write_text("<html><body>full</body></html>", encoding="utf-8")
    (proto_b / "verbatim_slice.txt").write_text("2. Protocol Handshake\nInit -> Resp", encoding="utf-8")
    (proto_b / "events.jsonl").write_text('{"event_type":"test"}\n', encoding="utf-8")
    (proto_b / "run.log").write_text("INFO verified\n", encoding="utf-8")
    (proto_b / "Makefile").write_text("all:\n\techo ok\n", encoding="utf-8")
    slices_dir = proto_b / "rfc9999_slices"
    slices_dir.mkdir()
    (slices_dir / "rfc9999__rfc_style.txt").write_text("RFC-style distilled text", encoding="utf-8")

    bundle_dir = tmp_path / "final_bundle"
    events = []
    think_files = process_targets(
        target_paths=[run_a, run_b],
        mode="deterministic",
        min_tier="SILVER",
        bundle_dir=bundle_dir,
        deduplicate=True,
        on_event=events.append,
    )

    assert len(think_files) == 1
    bundled_proto_dir = bundle_dir / "rfc9999"
    assert think_files[0] == (bundled_proto_dir / "test_proto_think.json").resolve()
    assert (bundled_proto_dir / "test_proto.scm").exists()
    assert (bundled_proto_dir / "test_proto_shapes.xhtml").exists()
    assert (bundled_proto_dir / "test_proto.xhtml").exists()
    assert (bundled_proto_dir / "verbatim_slice.txt").exists()
    assert (bundled_proto_dir / "events.jsonl").exists()
    assert (bundled_proto_dir / "run.log").exists()
    assert (bundled_proto_dir / "Makefile").exists()
    assert (bundled_proto_dir / "test_proto_train.txt").exists()
    assert (bundled_proto_dir / "test_proto_sft.jsonl").exists()
    assert (bundled_proto_dir / "rfc9999_slices" / "rfc9999__rfc_style.txt").exists()

    # Source run directories stay clean when bundling into dedicated bundle_dir
    assert not (proto_b / "test_proto_think.json").exists()

    # Check top-level MANIFEST.csv, sft_train.jsonl, and dpo_pairs.jsonl
    with (bundle_dir / "MANIFEST.csv").open(encoding="utf-8") as manifest_fh:
        manifest_rows = list(csv.DictReader(manifest_fh))
    assert len(manifest_rows) == 1
    assert manifest_rows[0]["quality_tier"] == "GOLD"
    assert manifest_rows[0]["scm_file"] == "test_proto.scm"
    assert manifest_rows[0]["shapes_xhtml_file"] == "test_proto_shapes.xhtml"
    assert (bundle_dir / "sft_train.jsonl").exists()
    assert (bundle_dir / "dpo_pairs.jsonl").exists()
    assert any(e.get("type") == "item_completed" for e in events)
    assert any(e.get("type") == "batch_completed" for e in events)


def test_think_visualizer_server_endpoints(tmp_path: Path):
    proto_dir = tmp_path / "bundle" / "rfc9999"
    proto_dir.mkdir(parents=True)
    traj_path = proto_dir / "test_proto_trajectory.json"
    traj_path.write_text(json.dumps(_sample_trajectory_dict(), indent=2), encoding="utf-8")
    (proto_dir / "test_proto.scm").write_text(";;; [RFC-ID: RFC 9999]\n(defprotocol test_proto basic)\n", encoding="utf-8")
    shapes_xhtml = proto_dir / "test_proto_shapes.xhtml"
    shapes_xhtml.write_text("<html><body><div id='t1'>Shape</div></body></html>", encoding="utf-8")

    generate_think_for_trajectory(traj_path, mode="deterministic")

    server = ThinkVisualizerServer(target_dirs=[tmp_path / "bundle"])

    async def _exercise():
        async with TestClient(TestServer(server.app)) as client:
            resp_root = await client.get("/")
            assert resp_root.status == 200
            html_body = await resp_root.text()
            assert "RFC-LLM Think" in html_body
            assert "Full Training File" in html_body

            resp_items = await client.get("/api/think/items")
            assert resp_items.status == 200
            payload = await resp_items.json()
            assert payload["total_items"] == 1
            assert payload["with_think_count"] == 1
            item_id = payload["items"][0]["item_id"]

            resp_detail = await client.get(f"/api/think/item/{item_id}")
            assert resp_detail.status == 200
            detail = await resp_detail.json()
            assert detail["rfc_id"] == "RFC 9999"
            assert detail["thinking_block"].startswith("<think>")
            assert "<|im_start|>assistant\n<think>" in detail["training_file_text"]
            assert detail["assistant_target_text"].startswith("<think>")
            assert "defprotocol test_proto" in detail["scm_code"]
            assert detail["shapes_xhtml_url"] is not None
            assert len(detail["directory_files"]) >= 4

            # Authorized XHTML artifact serves with jumpToHash fragment fix injected
            resp_art = await client.get(detail["shapes_xhtml_url"])
            assert resp_art.status == 200
            xhtml_body = await resp_art.text()
            assert "jumpToHash" in xhtml_body

            # Path traversal outside authorized directory is forbidden
            resp_forbidden = await client.get("/api/think/artifact?path=/etc/passwd")
            assert resp_forbidden.status == 403

    asyncio.run(_exercise())


def test_sft_hygiene_helpers_and_think_aware_json_parser():
    assert _clean_rfc_title("Protocol-Title: (normative): GBA-Push UE registration Source-Sections: ALL") == "GBA-Push UE registration"
    assert _clean_rfc_title("#  The Double Ratchet Algorithm") == "The Double Ratchet Algorithm"

    dirty_slice = (
        "Document-ID: 3GPP-TS-33.223\n"
        "Protocol-Title: GBA Push\n"
        "Source-File: refrences/global_standards/3gpp.txt\n\n"
        "5. GBA-Push Procedure\nUE receives GPI from NAF."
    )
    cleaned_slice = _clean_spec_slice(dirty_slice)
    assert "Source-File" not in cleaned_slice
    assert "refrences/" not in cleaned_slice
    assert cleaned_slice.startswith("5. GBA-Push Procedure")

    annotated_scm = (
        ";;; [RFC-ID: RFC 9999]\n"
        ";;; [QUALITY-TIER: GOLD | REALIZED-SHAPES: 11 | SECRECY: SECRECY_PROVED]\n"
        '(herald "Test")\n(defprotocol test basic)\n'
    )
    clean_scm = _strip_archival_scm_headers(annotated_scm)
    assert "REALIZED-SHAPES" not in clean_scm
    assert clean_scm.startswith('(herald "Test")')

    # JSON whose string field literally mentions </think> must NOT be truncated!
    embedded = json.dumps({
        "step1_protocol_and_algebra": "basic",
        "step5_preskeleton_verdicts_and_goals": "Close </think> before emitting (herald ...).",
    })
    parsed_embedded = _parse_think_synthesizer_json(embedded)
    assert parsed_embedded["step1_protocol_and_algebra"] == "basic"
    assert "</think>" in parsed_embedded["step5_preskeleton_verdicts_and_goals"]

    # Leading native DeepSeek <think>...</think> BEFORE the JSON object must be stripped cleanly
    prefixed = '<think>internal scratchpad</think>\n```json\n{"step1_protocol_and_algebra": "dh"}\n```'
    parsed_prefixed = _parse_think_synthesizer_json(prefixed)
    assert parsed_prefixed["step1_protocol_and_algebra"] == "dh"

    # Full thinking monologue must be declared FIRST in SynthesizedReasoningSteps schema
    assert list(SynthesizedReasoningSteps.model_fields.keys())[0] == "full_thinking_monologue"

    # Haskell compiler internal dumps must be scrubbed cleanly
    raw_haskell = '[G (fromList [(Id (10,"alice_exp"),(Expt,1))])] Expts must first be received, rndxs first sent: at event 0'
    humanized = _humanize_compiler_diagnostic(raw_haskell)
    assert "fromList" not in humanized
    assert "Id (" not in humanized
    assert "alice_exp" in humanized
    humanized_mkvar = _humanize_compiler_diagnostic('mkVar: Variables of sort base are now deprecated Id (9,"bob_key")')
    assert "mkVar" not in humanized_mkvar
    assert "Id (" not in humanized_mkvar
    assert "bob_key" in humanized_mkvar


def test_resolve_output_bundle_dir_flag(tmp_path):
    assert resolve_output_bundle_dir(None, None) is None
    assert (
        resolve_output_bundle_dir(None, "deepseek_deepseek-v4-pro_think")
        == (SYSTEM_CONFIG.DEFAULT_OUTPUT_DIR / "deepseek_deepseek-v4-pro_think").resolve()
    )
    assert (
        resolve_output_bundle_dir(None, "deepseek/deepseek-v4-pro")
        == (SYSTEM_CONFIG.DEFAULT_OUTPUT_DIR / "deepseek_deepseek-v4-pro").resolve()
    )
    assert (
        resolve_output_bundle_dir(str(tmp_path), "openai/gpt-oss-120b")
        == (tmp_path / "openai_gpt-oss-120b").resolve()
    )
    assert resolve_output_bundle_dir(str(tmp_path), None) == tmp_path.resolve()
    with pytest.raises(ValueError):
        resolve_output_bundle_dir(None, "   ")
    with pytest.raises(ValueError):
        resolve_output_bundle_dir(None, "///")


def test_multi_wave_retry_queue_and_failed_jobs_ledger(tmp_path):
    run_dir = tmp_path / "source_run"
    for rfc_num, folder, proto in (
        ("RFC 9001", "proto_ok", "proto_ok"),
        ("RFC 9002", "proto_flaky", "proto_flaky"),
        ("RFC 9003", "proto_dead", "proto_dead"),
    ):
        pdir = run_dir / folder
        pdir.mkdir(parents=True)
        traj = _sample_trajectory_dict()
        traj["run_id"] = f"{folder}_run"
        traj["rfc_metadata"]["rfc_id"] = rfc_num
        traj["rfc_metadata"]["protocol_name"] = proto
        (pdir / f"{proto}_trajectory.json").write_text(json.dumps(traj), encoding="utf-8")
        (pdir / f"{proto}.scm").write_text('(herald "T")\n(defprotocol p basic)\n', encoding="utf-8")

    bundle_dir = tmp_path / "out_bundle"
    call_counts = {"RFC 9001": 0, "RFC 9002": 0, "RFC 9003": 0}
    dead_should_pass = {"ok": False}

    def _fake_synth(trajectory_data, model=None, allow_fallback=True):
        rfc_id = trajectory_data["rfc_metadata"]["rfc_id"]
        call_counts[rfc_id] += 1
        if rfc_id == "RFC 9002" and call_counts[rfc_id] == 1:
            raise RuntimeError("429 RateLimitError: too many requests")
        if rfc_id == "RFC 9003" and not dead_should_pass["ok"]:
            raise RuntimeError("504 Gateway Timeout")
        return compile_deterministic_reasoning_steps(trajectory_data), "dspy_hindsight_llm"

    with patch("rfc_llm.generate_think.dspy_think_synthesizer.synthesize_reasoning_steps_via_dspy_or_llm", side_effect=_fake_synth):
        generated_pass1 = process_targets(
            target_paths=[run_dir],
            model="nous/deepseek/deepseek-v4-pro",
            mode="llm",
            min_tier="SILVER",
            bundle_dir=bundle_dir,
            workers=2,
            max_rounds=2,
            retry_cooldown_seconds=0.0,
        )

    assert len(generated_pass1) == 2
    assert call_counts == {"RFC 9001": 1, "RFC 9002": 2, "RFC 9003": 2}
    status1 = json.loads((bundle_dir / "job_status.json").read_text(encoding="utf-8"))
    assert status1["succeeded"] == 2
    assert status1["failed"] == 1
    assert status1["state"] == "completed_with_failures"

    failed1 = json.loads((bundle_dir / "failed_jobs.json").read_text(encoding="utf-8"))
    assert len(failed1) == 1
    assert failed1[0]["folder_name"] == "proto_dead"
    assert failed1[0]["attempts"] == 2

    # Second invocation with default skip-existing reuses proto_ok & proto_flaky (0 new LLM calls)
    # and resolves proto_dead cleanly, pruning failed_jobs.json to [].
    dead_should_pass["ok"] = True
    with patch("rfc_llm.generate_think.dspy_think_synthesizer.synthesize_reasoning_steps_via_dspy_or_llm", side_effect=_fake_synth):
        generated_pass2 = process_targets(
            target_paths=[run_dir],
            model="nous/deepseek/deepseek-v4-pro",
            mode="llm",
            min_tier="SILVER",
            bundle_dir=bundle_dir,
            workers=2,
            max_rounds=2,
            retry_cooldown_seconds=0.0,
        )

    assert len(generated_pass2) == 3
    assert call_counts == {"RFC 9001": 1, "RFC 9002": 2, "RFC 9003": 3}
    status2 = json.loads((bundle_dir / "job_status.json").read_text(encoding="utf-8"))
    assert status2["succeeded"] == 3
    assert status2["reused"] == 2
    assert status2["failed"] == 0
    assert status2["state"] == "completed"
    assert json.loads((bundle_dir / "failed_jobs.json").read_text(encoding="utf-8")) == []

    # Verify scaffold echo scrubbing + Megatron SFT/DPO token & conversational array metadata
    assert _sanitize_hindsight_leakage("matching the target scaffold") == "matching the CPSA specification"
    sft_lines = [json.loads(line) for line in (bundle_dir / "sft_train.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(sft_lines) == 3
    assert sft_lines[0]["est_total_tokens"] > 0
    assert sft_lines[0]["prompt_chars"] > 0 and sft_lines[0]["completion_chars"] > 0
    dpo_path = bundle_dir / "dpo_pairs.jsonl"
    if dpo_path.exists():
        dpo_lines = [json.loads(line) for line in dpo_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if dpo_lines:
            assert dpo_lines[0]["chosen"][-1]["role"] == "assistant"
            assert dpo_lines[0]["rejected"][-1]["role"] == "assistant"


def _sample_trajectory_with_rejected_ast() -> dict:
    traj = _sample_trajectory_dict()
    rejected = json.loads(json.dumps(traj["final_verified_output"]["final_ast"]))
    # Remove key "k" from inputs to simulate the real roletran failure captured in rejected_ast
    rejected["roles"][0]["inputs"] = ["ch"]
    traj["stage5_preflight_gate"]["repair_attempts"][0]["rejected_ast"] = rejected
    return traj


def test_deterministic_json_target_reasoning_and_no_lisp_sexprs():
    traj = _sample_trajectory_with_rejected_ast()
    steps = compile_deterministic_reasoning_steps(traj, target_format="json")
    assert isinstance(steps, SynthesizedReasoningSteps)
    assert 'message_algebra: "basic"' in steps.step1_protocol_and_algebra
    assert '{"name": "n", "sort": "text"}' in steps.step2_principals_and_variables
    assert '["enc", "n", "k"]' in steps.step3_message_flow_and_terms
    assert "unique_originating" in steps.step4_compiler_backtracking_and_invariants
    assert "omitting `listeners`" in steps.step5_preskeleton_verdicts_and_goals
    # Must reason natively in JSON-IR rather than raw Lisp S-expressions or CLI binary names
    for forbidden_tok in ("(defprotocol", "(defrole", "(send ", "(enc ", "(defskeleton", "cpsa4roletran", "`cpsa4`"):
        assert forbidden_tok not in steps.full_thinking_monologue


def test_json_target_inplace_coexistence_with_scm_and_metadata_index(tmp_path: Path):
    run_dir = tmp_path / "run_coexist"
    rfc_dir = run_dir / "rfc9999"
    rfc_dir.mkdir(parents=True)

    traj_path = rfc_dir / "test_proto_trajectory.json"
    traj_path.write_text(json.dumps(_sample_trajectory_with_rejected_ast(), indent=2), encoding="utf-8")
    (rfc_dir / "test_proto.scm").write_text("(defprotocol test_proto basic)\n", encoding="utf-8")

    index_path = run_dir / "metadata_index.json"
    index_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "run_directory": str(run_dir.resolve()),
                "metadata_json_files": [str(traj_path.resolve())],
                "runs": [
                    {
                        "rfc_id": "RFC 9999",
                        "protocol_name": "test_proto",
                        "quality_tier": "GOLD",
                        "metadata_json_file": str(traj_path.resolve()),
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # 1. Generate default .scm artifacts in-place
    scm_files = process_run_directory(run_dir, mode="deterministic", min_tier="GOLD", target_format="scm")
    assert scm_files == [(rfc_dir / "test_proto_think.json").resolve()]

    # 2. Generate JSON-IR artifacts in-place (must NOT clobber .scm files)
    json_files = process_run_directory(
        run_dir,
        mode="deterministic",
        min_tier="GOLD",
        target_format="json",
        json_system_prompt_mode="schema",
    )
    assert json_files == [(rfc_dir / "test_proto_think_json.json").resolve()]

    # Both sets of files coexist cleanly
    assert (rfc_dir / "test_proto_think.json").exists()
    assert (rfc_dir / "test_proto_think_json.json").exists()
    assert (rfc_dir / "test_proto_spec.json").exists()
    assert (rfc_dir / "test_proto_train.txt").exists()
    assert (rfc_dir / "test_proto_json_train.txt").exists()
    assert (rfc_dir / "test_proto_sft.jsonl").exists()
    assert (rfc_dir / "test_proto_json_sft.jsonl").exists()
    assert (run_dir / "sft_train.jsonl").exists()
    assert (run_dir / "dpo_pairs.jsonl").exists()
    assert (run_dir / "sft_train_json.jsonl").exists()
    assert (run_dir / "dpo_pairs_json.jsonl").exists()

    # Verify JSON bundle schema, assistant completion parses as pretty raw JSON (no fences), and DPO uses rejected_ast
    json_bundle = ThinkArtifactBundle.model_validate_json(
        (rfc_dir / "test_proto_think_json.json").read_text(encoding="utf-8")
    )
    assert json_bundle.target_format == "json"
    assert json_bundle.json_system_prompt_mode == "schema"
    assert json_bundle.target_json_file == "test_proto_spec.json"
    assert "REQUIRED CPSAProtocolSpecification JSON SCHEMA" in json_bundle.sft_messages[0]["content"]

    assistant_content = json_bundle.sft_messages[2]["content"]
    assert assistant_content.startswith("<think>\n")
    after_think = assistant_content.split("</think>", 1)[1].strip()
    assert not after_think.startswith("```")
    parsed_completion = json.loads(after_think)
    assert parsed_completion["protocol_name"] == "test_proto"
    assert parsed_completion["roles"][0]["inputs"] == ["ch", "k"]

    assert len(json_bundle.dpo_contrastive_pairs) == 1
    dpo_pair = json_bundle.dpo_contrastive_pairs[0]
    assert not dpo_pair.rejected_response.startswith("<think>")
    assert dpo_pair.think_chosen_bias == 0
    assert dpo_pair.comment_delta_chars == 0
    parsed_rejected = json.loads(dpo_pair.rejected_response)
    assert parsed_rejected["roles"][0]["inputs"] == ["ch"]

    # Metadata index preserves both pointers independently
    updated_index = json.loads(index_path.read_text(encoding="utf-8"))
    assert updated_index["runs"][0]["think_json_file"] == str((rfc_dir / "test_proto_think.json").resolve())
    assert updated_index["runs"][0]["think_json_ir_file"] == str((rfc_dir / "test_proto_think_json.json").resolve())


def test_json_target_bundle_dir_uses_clean_names_and_prompt_modes(tmp_path: Path):
    run_dir = tmp_path / "src_run"
    rfc_dir = run_dir / "rfc9999"
    rfc_dir.mkdir(parents=True)
    traj_path = rfc_dir / "test_proto_trajectory.json"
    traj_path.write_text(json.dumps(_sample_trajectory_with_rejected_ast(), indent=2), encoding="utf-8")
    (rfc_dir / "test_proto.scm").write_text("(defprotocol test_proto basic)\n", encoding="utf-8")

    # Pre-seed a .scm think file in source dir to ensure JSON bundle does NOT leak or reuse it
    generate_think_for_trajectory(traj_path, mode="deterministic", target_format="scm")
    assert (rfc_dir / "test_proto_think.json").exists()

    bundle_dir = tmp_path / "json_bundle"
    files = process_targets(
        target_paths=[run_dir],
        mode="deterministic",
        min_tier="GOLD",
        bundle_dir=bundle_dir,
        target_format="json",
        json_system_prompt_mode="compact",
    )
    expected_think = (bundle_dir / "rfc9999" / "test_proto_think.json").resolve()
    assert files == [expected_think]
    assert (bundle_dir / "sft_train.jsonl").exists()
    assert (bundle_dir / "dpo_pairs.jsonl").exists()
    assert (bundle_dir / "MANIFEST.csv").exists()
    assert not (bundle_dir / "sft_train_json.jsonl").exists()

    bundle = ThinkArtifactBundle.model_validate_json(expected_think.read_text(encoding="utf-8"))
    assert bundle.target_format == "json"
    assert bundle.json_system_prompt_mode == "compact"
    assert "REQUIRED CPSAProtocolSpecification JSON SCHEMA" not in bundle.sft_messages[0]["content"]

    with open(bundle_dir / "MANIFEST.csv", encoding="utf-8") as mf:
        rows = list(csv.DictReader(mf))
    assert rows[0]["target_format"] == "json"
    assert rows[0]["spec_json_file"] == "test_proto_spec.json"
    assert rows[0]["think_file"] == "test_proto_think.json"

    # Switching json_system_prompt_mode from compact -> stage2 invalidates cache and regenerates
    files_stage2 = process_targets(
        target_paths=[run_dir],
        mode="deterministic",
        min_tier="GOLD",
        bundle_dir=bundle_dir,
        target_format="json",
        json_system_prompt_mode="stage2",
    )
    assert files_stage2 == [expected_think]
    bundle_stage2 = ThinkArtifactBundle.model_validate_json(expected_think.read_text(encoding="utf-8"))
    assert bundle_stage2.json_system_prompt_mode == "stage2"
    assert "ABSOLUTE 1-TO-1 VERBATIM SPECIFICATION GROUNDING MANDATE" in bundle_stage2.sft_messages[0]["content"]


def test_json_target_llm_path_uses_json_prompt_template(tmp_path: Path):
    rfc_dir = tmp_path / "rfc9999"
    rfc_dir.mkdir(parents=True)
    traj_path = rfc_dir / "test_proto_trajectory.json"
    traj_path.write_text(json.dumps(_sample_trajectory_with_rejected_ast(), indent=2), encoding="utf-8")

    captured_messages = {}

    class _FakeMsg:
        content = json.dumps(
            compile_deterministic_reasoning_steps(_sample_trajectory_with_rejected_ast(), target_format="json").model_dump()
        )
        refusal = None
        provider_specific_fields = None

    class _FakeChoice:
        message = _FakeMsg()
        finish_reason = "stop"

    class _FakeResp:
        choices = [_FakeChoice()]
        usage = {"prompt_tokens": 100, "completion_tokens": 200}

    def _fake_completion(**kwargs):
        captured_messages["messages"] = kwargs["messages"]
        captured_messages["kwargs"] = kwargs
        return _FakeResp()

    with patch("rfc_llm.generate_think.dspy_think_synthesizer.litellm.completion", side_effect=_fake_completion):
        out_path = generate_think_for_trajectory(
            traj_path,
            model="strata/unsloth-iq4_xs",
            mode="llm",
            target_format="json",
        )

    assert out_path == (rfc_dir / "test_proto_think_json.json").resolve()
    assert "max_tokens" not in captured_messages["kwargs"]
    sys_msg = captured_messages["messages"][0]["content"]
    usr_msg = captured_messages["messages"][1]["content"]
    assert "CPSAProtocolSpecification" in sys_msg
    assert "Verified CPSAProtocolSpecification JSON IR:" in usr_msg
    assert "Verified CPSA Scheme (.scm):" not in usr_msg
    # Schema appended to JSON teacher system prompt must NOT contain contradictory .scm Lisp directives
    assert "drafts literal CPSA S-expression traces" not in sys_msg
    assert "omit deflistener" not in sys_msg
    # Default JSON SFT system prompt mode must be compact (not 42KB schema)
    bundle = ThinkArtifactBundle.model_validate_json(out_path.read_text(encoding="utf-8"))
    assert bundle.json_system_prompt_mode == "compact"
    assert bundle.spec_body_sha256 and len(bundle.spec_body_sha256) == 64


def test_json_dpo_symmetric_normalization_and_deduplicated_schema(tmp_path: Path):
    rfc_dir = tmp_path / "rfc9999"
    rfc_dir.mkdir(parents=True)
    traj = _sample_trajectory_with_rejected_ast()
    # Simulate historical trajectory schema drift: neither raw AST has auth_only_rationale or herald_options
    traj["final_verified_output"]["final_ast"].pop("auth_only_rationale", None)
    traj["stage5_preflight_gate"]["repair_attempts"][0]["rejected_ast"].pop("auth_only_rationale", None)
    traj_path = rfc_dir / "test_proto_trajectory.json"
    traj_path.write_text(json.dumps(traj, indent=2), encoding="utf-8")

    out_path = generate_think_for_trajectory(traj_path, mode="deterministic", target_format="json")
    bundle = ThinkArtifactBundle.model_validate_json(out_path.read_text(encoding="utf-8"))
    assert len(bundle.dpo_contrastive_pairs) == 1

    chosen_json = bundle.dpo_contrastive_pairs[0].chosen_response
    rejected_json = bundle.dpo_contrastive_pairs[0].rejected_response
    chosen_obj = json.loads(chosen_json)
    rejected_obj = json.loads(rejected_json)

    # Zero schema-key asymmetry between chosen and rejected DPO targets
    assert set(chosen_obj.keys()) == set(rejected_obj.keys())
    assert set(chosen_obj["roles"][0].keys()) == set(rejected_obj["roles"][0].keys())
    for gatekeeper_key in ("auth_only_rationale", "ineligibility_reason", "is_verifiable_protocol"):
        assert gatekeeper_key not in chosen_obj
        assert gatekeeper_key not in rejected_obj
    # Empty defaults stripped, explicit message_algebra & channel preserved, 100% Pydantic valid
    assert chosen_obj["message_algebra"] == "basic"
    assert chosen_obj["roles"][0]["trace"][0]["channel"] == "ch"
    assert "listeners" not in chosen_obj["skeletons"][0]
    assert CPSAProtocolSpecification.model_validate_json(chosen_json).protocol_name == "test_proto"
    assert CPSAProtocolSpecification.model_validate_json(rejected_json).protocol_name == "test_proto"

    # Deduplicated schema mode shrinks from ~42KB to <20KB (>50% reduction) via $defs.CPSATerm
    raw_schema_len = len(json.dumps(CPSAProtocolSpecification.model_json_schema(), indent=2))
    schema_prompt = build_json_sft_system_prompt("schema")
    assert '"$ref": "#/$defs/CPSATerm"' in schema_prompt
    assert len(schema_prompt) < 20000
    assert len(schema_prompt) < int(0.55 * raw_schema_len)


def test_herald_hygiene_and_herald_invariant_body_sha256():
    # Clean model-chosen heralds are preserved untouched
    assert _clean_herald_comment("TLS 1.3 Ephemeral Handshake", "RFC 8446", "tls13") == "TLS 1.3 Ephemeral Handshake"
    # Dirty Stage-3 / Snowball repair logs are replaced with clean protocol titles
    cleaned = _clean_herald_comment(
        "Snowball repair. Changes: (1) Removed unconstrained data variable.",
        rfc_title="3GPP TS 33.259 Key Establishment",
        protocol_name="ts33259",
    )
    assert cleaned == "3GPP TS 33.259 Key Establishment Protocol Verification Suite"
    assert "Snowball" not in cleaned

    # SCM herald cleaner preserves (algebra diffie-hellman) while scrubbing repair text
    dirty_scm = '(herald "Repair: fixed roletran inputs" (algebra diffie-hellman))\n(defprotocol p diffie-hellman)\n'
    clean_scm = _clean_scm_herald_repair_logs(dirty_scm, rfc_title="RFC 9528 EDHOC", protocol_name="edhoc")
    assert '(algebra diffie-hellman)' in clean_scm
    assert "Repair:" not in clean_scm

    # Herald-invariant SHA-256 matches regardless of herald string, but changes if algebra or body changes
    scm_a = '(herald "Model A Title" (algebra diffie-hellman))\n(defprotocol p diffie-hellman (defrole r (vars (x rndx)) (trace (send (exp (gen) x)))))\n'
    scm_b = '(herald "Completely Different Title" (algebra diffie-hellman))\n(defprotocol p diffie-hellman (defrole r (vars (x rndx)) (trace (send (exp (gen) x)))))\n'
    scm_c = '(herald "Model A Title")\n(defprotocol p diffie-hellman (defrole r (vars (x rndx)) (trace (send (exp (gen) x)))))\n'
    assert compute_spec_body_sha256(scm_a, "scm") == compute_spec_body_sha256(scm_b, "scm")
    assert compute_spec_body_sha256(scm_a, "scm") != compute_spec_body_sha256(scm_c, "scm")

    json_a = json.dumps({"protocol_name": "p", "herald_comment": "Title A", "message_algebra": "basic", "roles": []})
    json_b = json.dumps({"protocol_name": "p", "herald_comment": "Title B", "message_algebra": "basic", "roles": []})
    json_c = json.dumps({"protocol_name": "p", "herald_comment": "Title A", "message_algebra": "diffie-hellman", "roles": []})
    assert compute_spec_body_sha256(json_a, "json") == compute_spec_body_sha256(json_b, "json")
    assert compute_spec_body_sha256(json_a, "json") != compute_spec_body_sha256(json_c, "json")


def test_dspy_module_thread_safe_and_json_hindsight_sanitizer():
    orig_scm_doc = CPSAHindsightReasoningSignature.__doc__
    orig_json_doc = CPSAHindsightJsonReasoningSignature.__doc__
    _ = CPSAHindsightThinkModule(target_format="scm")
    _ = CPSAHindsightThinkModule(target_format="json")
    assert CPSAHindsightReasoningSignature.__doc__ == orig_scm_doc
    assert CPSAHindsightJsonReasoningSignature.__doc__ == orig_json_doc

    assert list(SynthesizedJsonReasoningSteps.model_fields.keys())[0] == "full_thinking_monologue"

    leaked = "In the provided JSON IR, matching the target CPSAProtocolSpecification JSON, we inspect the target JSON."
    cleaned = _sanitize_hindsight_leakage(leaked)
    assert "provided JSON" not in cleaned
    assert "target CPSAProtocolSpecification" not in cleaned
    assert "target JSON" not in cleaned

    rfc_style_slice = (
        "Document-ID: 3GPP-33.203\n"
        "Verbatim-Companion: 3gpp__verbatim.txt\n"
        "Debloated-Companion: 3gpp__debloated.txt\n"
        "Verbatim-SHA256: 0123456789abcdef\n"
        "Source-Sections: N.2\n"
        "Distiller-Model: nous/anthropic/claude-haiku-5.5\n"
        "========================================================================\n"
        "# RFC-Style Specification: IMS SIP Digest\n"
    )
    cleaned_slice = _clean_spec_slice(rfc_style_slice)
    assert "Verbatim-SHA256" not in cleaned_slice
    assert "Verbatim-Companion" not in cleaned_slice
    assert cleaned_slice.startswith("# RFC-Style Specification:")


def test_think_visualizer_surfaces_both_scm_and_json_artifacts(tmp_path: Path):
    run_dir = tmp_path / "run_view"
    rfc_dir = run_dir / "rfc9999"
    rfc_dir.mkdir(parents=True)
    traj_path = rfc_dir / "test_proto_trajectory.json"
    traj_path.write_text(json.dumps(_sample_trajectory_with_rejected_ast(), indent=2), encoding="utf-8")
    (rfc_dir / "test_proto.scm").write_text("(defprotocol test_proto basic)\n", encoding="utf-8")

    process_run_directory(run_dir, mode="deterministic", min_tier="GOLD", target_format="scm")
    process_run_directory(run_dir, mode="deterministic", min_tier="GOLD", target_format="json")

    async def _run_check():
        server = ThinkVisualizerServer(target_dirs=[run_dir])
        async with TestClient(TestServer(server.app)) as client:
            resp = await client.get("/api/think/items")
            assert resp.status == 200
            data = await resp.json()
            items = data["items"]
            assert len(items) == 2
            formats = {it["target_format"]: it for it in items}
            assert set(formats.keys()) == {"scm", "json"}
            assert formats["scm"]["item_id"] != formats["json"]["item_id"]

            detail_resp = await client.get(f"/api/think/item/{formats['json']['item_id']}")
            assert detail_resp.status == 200
            detail = await detail_resp.json()
            assert detail["target_format"] == "json"
            assert detail["target_json_filename"] == "test_proto_spec.json"
            parsed = json.loads(detail["target_json_code"])
            assert parsed["protocol_name"] == "test_proto"

    asyncio.run(_run_check())

