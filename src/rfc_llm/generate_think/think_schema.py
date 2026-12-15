"""Pydantic Schemas for Phase 3 Hindsight Reasoning (<think>) Synthesis and SFT/DPO Curation."""

from typing import Dict, List, Literal, Optional, Union
from pydantic import BaseModel, Field

__all__ = [
    "SynthesizedReasoningSteps",
    "SynthesizedJsonReasoningSteps",
    "DPOContrastivePair",
    "ThinkArtifactBundle",
]


class SynthesizedReasoningSteps(BaseModel):
    """Structured 5-phase hindsight reasoning steps with compiler-feedback backtracking.

    `full_thinking_monologue` is declared FIRST so autoregressive JSON generation devotes full
    attention and exact CPSA S-expression detail to the primary `<think>` trace before summarizing
    into UI phase cards `step1`..`step5`.
    """

    full_thinking_monologue: str = Field(
        ...,
        description=(
            "Primary, complete, natural first-person reasoning scratchpad (written FIRST with full detail, "
            "never a short summary and never a numbered rubric). Reads the protocol specification, maps fields "
            "to exact CPSA sorts, drafts literal CPSA S-expression traces ((vars ...), (send ...), (recv ...), "
            "(enc ...), (cat ...), (exp (gen) ...), (defskeleton ...)) without invented pseudo-code, performs "
            "organic 'Wait—let me check...' CPSA 4.4.9 invariant self-corrections without quoting compiler logs "
            "or Haskell internal dumps, and finalizes the POV and secrecy preskeletons. Omit outer <think> tags."
        ),
    )
    step1_protocol_and_algebra: str = Field(
        ...,
        description=(
            "First-person deduction of the protocol scope, participating principals, "
            "and why 'basic' or 'diffie-hellman' message algebra is required by the specification text."
        ),
    )
    step2_principals_and_variables: str = Field(
        ...,
        description=(
            "First-person mapping of specification message fields to CPSA variable identifiers and sorts "
            "(name, text, data, skey, akey, rndx, expt, chan, locn, mesg), justifying sort rules."
        ),
    )
    step3_message_flow_and_terms: str = Field(
        ...,
        description=(
            "Step-by-step derivation of each role's ordered trace events (send/recv/load/stor) "
            "and nested S-expression cryptographic terms (cat, enc, hash, pubk, privk, invk, ltk, exp, gen)."
        ),
    )
    step4_compiler_backtracking_and_invariants: str = Field(
        ...,
        description=(
            "Explicit self-correction, backtracking ('Wait—let me check...'), and formal verification "
            "of CPSA 4.4.9 invariants: roletran term destructibility, inputs/outputs disjointness from "
            "uniq-orig/uniq-gen, Equation 10.1 encryption key sort rules, and Diffie-Hellman rndx/expt rules."
        ),
    )
    step5_preskeleton_verdicts_and_goals: str = Field(
        ...,
        description=(
            "Derivation of the Point-of-View and secrecy defskeleton blocks: why participant POV skeletons "
            "omit deflistener to realize multi-strand authentication shapes, and how the secrecy "
            "skeleton uses deflistener alongside non-orig/uniq-orig/uniq-gen assumptions and neq facts."
        ),
    )


class SynthesizedJsonReasoningSteps(BaseModel):
    """Structured 5-phase hindsight reasoning steps tailored strictly for JSON-IR (`--target-format json`).

    Uses the exact same field names and monologue-first ordering as `SynthesizedReasoningSteps` so
    downstream `ThinkArtifactBundle` storage is identical, while eliminating contradictory Lisp `.scm`
    instructions from the teacher LLM's schema system prompt.
    """

    full_thinking_monologue: str = Field(
        ...,
        description=(
            "Primary, complete, natural first-person reasoning scratchpad (written FIRST with full detail, "
            "never a short summary and never a numbered rubric). Reads the protocol specification, maps fields "
            "to typed JSON-IR `variables` entries ({name, sort, description, rfc_field}), drafts literal JSON-IR "
            "`trace` events ({direction, channel, message_term}) using prefix operator arrays (['enc', ..., key], "
            "['cat', ...], ['hash', ...], ['pubk', ...], ['privk', ...], ['invk', ...], ['ltk', ...], "
            "['exp', ['gen'], 'x']) with ZERO raw Lisp/Scheme S-expressions and ZERO invented pseudo-code, "
            "performs organic 'Wait, let me check...' CPSA 4.4.9 invariant self-corrections without quoting "
            "compiler logs or Haskell internal dumps, and finalizes `primary_secrecy_goals` and `skeletons` "
            "(variables, strands, non_originating, unique_originating, unique_generated, listeners, facts). "
            "Omit outer <think> tags."
        ),
    )
    step1_protocol_and_algebra: str = Field(
        ...,
        description=(
            "First-person deduction of `protocol_name`, `herald_comment`, participating roles, "
            "and why `message_algebra` must be 'basic' or 'diffie-hellman' based on the specification text."
        ),
    )
    step2_principals_and_variables: str = Field(
        ...,
        description=(
            "First-person mapping of specification message fields to JSON-IR `variables` entries "
            "({name, sort, rfc_field}) using valid sorts (name, text, data, skey, akey, rndx, expt, chan, locn, mesg)."
        ),
    )
    step3_message_flow_and_terms: str = Field(
        ...,
        description=(
            "Step-by-step derivation of each role's ordered `trace` array ({direction, channel, message_term}) "
            "using exact JSON prefix operator arrays (['cat', ...], ['enc', ..., key], ['hash', ...], "
            "['pubk', ...], ['privk', ...], ['invk', ...], ['ltk', ...], ['exp', ['gen'], ...]) with zero Lisp syntax."
        ),
    )
    step4_compiler_backtracking_and_invariants: str = Field(
        ...,
        description=(
            "Explicit self-correction ('Wait, let me check...') and verification of CPSA 4.4.9 JSON-IR "
            "invariants: term destructibility, `inputs`/`outputs` disjointness from `unique_originating`/"
            "`unique_generated`, Equation 10.1 encryption key sort rules, and Diffie-Hellman `rndx`/`expt` rules."
        ),
    )
    step5_preskeleton_verdicts_and_goals: str = Field(
        ...,
        description=(
            "Derivation of `primary_secrecy_goals` and `skeletons`: why participant POV skeletons omit "
            "`listeners` so CPSA realizes multi-strand authentication shapes, and how the secrecy skeleton "
            "pairs `listeners` with `non_originating`/`unique_originating`/`unique_generated` and `facts`."
        ),
    )


class DPOContrastivePair(BaseModel):
    """Compiler-verified Direct Preference Optimization (DPO) contrastive pair."""

    stage: str = Field(..., description="Verification stage where rejection occurred ('stage5_roletran' or 'stage6_cpsa4')")
    attempt_number: int = Field(..., description="1-based repair attempt index (0 for compiler-verified mutants)")
    pair_source: Literal["repair_log", "compiler_mutant"] = Field(
        default="repair_log",
        description="Origin of the rejected negative ('repair_log' from Stage 5/6 self-healing or 'compiler_mutant' verified against MITRE binaries)",
    )
    mutation_type: Optional[str] = Field(
        default=None,
        description="Specific single-defect mutation name when pair_source == 'compiler_mutant'",
    )
    compiler_diagnostic: str = Field(..., description="Exact compiler or solver error diagnostic that rejected the candidate")
    rag_query: Optional[str] = Field(default=None, description="RAG query used to retrieve MITRE CPSA manual guidance")
    retrieved_chunk_ids: List[Union[int, str]] = Field(
        default_factory=list,
        description="MITRE CPSA KB section/example IDs (str) or legacy manual chunk IDs (int) retrieved",
    )
    prompt_messages: List[Dict[str, str]] = Field(
        ...,
        description="Input conversation messages ([system, user]) shared by chosen and rejected completions",
    )
    chosen_response: str = Field(
        ...,
        description="Verified completion containing <think>...</think> followed by the final verified target (.scm or CPSAProtocolSpecification JSON)",
    )
    rejected_response: str = Field(
        ...,
        description="Compiler-rejected specification (.scm or rejected_ast JSON) from this failed attempt",
    )
    is_dh: bool = Field(
        default=False,
        description="True when the protocol uses the Diffie-Hellman message algebra",
    )
    error_category: str = Field(
        default="other",
        description="Normalized compiler/solver error bucket (dh_herald, roletran_destruct, roletran_build, undeclared_var, sort_algebra, skeleton_wellformed, timeout_snowball, syntax, other)",
    )
    chosen_body_sha256: str = Field(
        default="",
        description="Functional (comment/herald-title/snowball-option invariant) SHA-256 digest of the chosen specification",
    )
    rejected_body_sha256: str = Field(
        default="",
        description="Functional (comment/herald-title/snowball-option invariant) SHA-256 digest of the rejected specification",
    )
    herald_identical: bool = Field(
        default=True,
        description="True when chosen and rejected specifications share an identical herald form/comment",
    )
    comment_delta_chars: int = Field(
        default=0,
        description="Total comment character length in chosen minus rejected (monitors verbosity/comment-length shortcuts)",
    )
    code_diff_lines: int = Field(
        default=0,
        description="Number of non-comment differing lines between rejected and chosen specifications",
    )
    think_chosen_bias: int = Field(
        default=0,
        description="Chosen-only minus rejected-only identifier hits inside the shared <think> prefix",
    )


class ThinkArtifactBundle(BaseModel):
    """Complete `<protocol>_think.json` artifact saved alongside `<protocol>_trajectory.json`."""

    schema_version: str = Field(default="1.0.0", description="Schema version for <protocol>_think.json")
    run_id: str = Field(..., description="Run identifier matching <protocol>_trajectory.json")
    timestamp_utc: str = Field(..., description="UTC ISO-8601 timestamp when thinking tokens were synthesized")
    rfc_id: str = Field(..., description="RFC identifier (e.g. 'RFC 9528')")
    rfc_title: str = Field(..., description="RFC document title")
    protocol_name: str = Field(..., description="Synthesized CPSA protocol name")
    algebra: str = Field(..., description="CPSA message algebra ('basic' or 'diffie-hellman')")
    quality_tier: str = Field(..., description="Programmatic verification quality tier (GOLD, SILVER, BRONZE, REJECTED)")
    synthesis_mode: str = Field(
        ...,
        description="Method used to synthesize thinking tokens ('dspy_hindsight_llm' or 'deterministic_ast_compiler')",
    )
    synthesis_model: Optional[str] = Field(
        default=None,
        description="Provider/model identifier used to synthesize thinking tokens",
    )
    source_trajectory_file: str = Field(..., description="Filename of the source <protocol>_trajectory.json")
    target_format: Literal["scm", "json"] = Field(
        default="scm",
        description="Target output format for <think> synthesis and SFT/DPO completions ('scm' or 'json' Pydantic IR)",
    )
    target_scm_file: str = Field(..., description="Filename of the target <protocol>.scm")
    target_json_file: Optional[str] = Field(
        default=None,
        description="Optional filename of the materialized target <protocol>_spec.json when target_format == 'json'",
    )
    json_system_prompt_mode: Optional[Literal["schema", "compact", "stage2"]] = Field(
        default=None,
        description="System prompt mode used when target_format == 'json' ('compact', 'schema', or 'stage2')",
    )
    spec_body_sha256: Optional[str] = Field(
        default=None,
        description="Herald-invariant SHA-256 digest of the canonical protocol body (excluding herald title) for repeat detection",
    )
    reasoning_steps: SynthesizedReasoningSteps = Field(
        ...,
        description="Structured 5-step reasoning breakdown and full monologue",
    )
    thinking_block: str = Field(
        ...,
        description="Complete <think>\\n...\\n</think> block ready for SFT injection",
    )
    sft_messages: List[Dict[str, str]] = Field(
        ...,
        description="Ready-to-train 3-turn chat messages ([system, user, assistant]) where assistant combines <think> + target (.scm or JSON IR)",
    )
    dpo_contrastive_pairs: List[DPOContrastivePair] = Field(
        default_factory=list,
        description="Contrastive (chosen vs. compiler-rejected) pairs extracted from Stage 5 and Stage 6 repair attempts",
    )
