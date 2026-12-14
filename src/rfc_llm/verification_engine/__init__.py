"""Verification Engine package for Stages 4, 5 & 6 roletran check, self-healing repair, and MITRE CPSA compilation."""

from rfc_llm.verification_engine.candidate_evaluator import (
    CandidateEvaluationResult,
    CandidateExtractionResult,
    check_scm_cryptographic_primitives,
    check_scm_non_trivial_ast,
    detect_repetition_loop,
    evaluate_cpsa_candidate,
    extract_think_and_candidate,
)
from rfc_llm.verification_engine.compiler_diagnostic_repair import (
    fallback_sanitize_diagnostic_query,
    formulate_rag_diagnostic_query,
    repair_protocol_specification,
)
from rfc_llm.verification_engine.crypto_regression_guard import (
    CryptoRegressionReport,
    audit_ast_dict_crypto_regression,
    audit_repair_crypto_regression,
)
from rfc_llm.verification_engine.mitre_build_orchestrator import (
    CPSABuildArtifacts,
    CPSABuildError,
    execute_mitre_make_build,
)
from rfc_llm.verification_engine.mitre_goal_verifier import (
    MITREGoalOutcome,
    MITREGoalVerificationReport,
    execute_mitre_goal_verification,
    generate_mitre_goals_scm,
    parse_goalsat_output,
)
from rfc_llm.verification_engine.roletran_executability_gate import (
    RoletranVerificationResult,
    _strip_scm_comments_and_strings,
    verify_role_executability,
)
from rfc_llm.verification_engine.snowball_autopsy import (
    SNOWBALL_HERALD_PORTFOLIO,
    generate_snowball_autopsy_report,
    inject_herald_options_into_scm,
    is_snowball_state_error,
)
from rfc_llm.verification_engine.trajectory_metadata_exporter import (
    analyze_exploration_txt,
    analyze_shapes_txt,
    build_scm_metadata_header,
    compute_quality_assessment,
    update_run_metadata_index,
    write_trajectory_metadata_bundle,
)

__all__ = [
    "CandidateExtractionResult",
    "CandidateEvaluationResult",
    "extract_think_and_candidate",
    "detect_repetition_loop",
    "check_scm_cryptographic_primitives",
    "check_scm_non_trivial_ast",
    "evaluate_cpsa_candidate",
    "RoletranVerificationResult",
    "_strip_scm_comments_and_strings",
    "verify_role_executability",
    "CPSABuildArtifacts",
    "CPSABuildError",
    "execute_mitre_make_build",
    "MITREGoalOutcome",
    "MITREGoalVerificationReport",
    "generate_mitre_goals_scm",
    "parse_goalsat_output",
    "execute_mitre_goal_verification",
    "fallback_sanitize_diagnostic_query",
    "formulate_rag_diagnostic_query",
    "repair_protocol_specification",
    "CryptoRegressionReport",
    "audit_repair_crypto_regression",
    "audit_ast_dict_crypto_regression",
    "SNOWBALL_HERALD_PORTFOLIO",
    "generate_snowball_autopsy_report",
    "inject_herald_options_into_scm",
    "is_snowball_state_error",
    "analyze_exploration_txt",
    "analyze_shapes_txt",
    "build_scm_metadata_header",
    "compute_quality_assessment",
    "update_run_metadata_index",
    "write_trajectory_metadata_bundle",
]
