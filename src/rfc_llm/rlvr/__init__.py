"""Live-Compiler GRPO / RLVR Reward Harness for MITRE CPSA 4.4.9."""

from rfc_llm.rlvr.cpsa_reward_engine import (
    CPSARewardBreakdown,
    CPSARewardConfig,
    evaluate_completions_jsonl,
    extract_code_from_completion,
    make_trl_grpo_reward_func,
    score_cpsa_batch,
    score_cpsa_completion,
)

__all__ = [
    "CPSARewardConfig",
    "CPSARewardBreakdown",
    "extract_code_from_completion",
    "score_cpsa_completion",
    "score_cpsa_batch",
    "make_trl_grpo_reward_func",
    "evaluate_completions_jsonl",
]
