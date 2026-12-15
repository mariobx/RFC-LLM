#!/usr/bin/env python3
"""Reference GRPO / RLVR Training Script for MITRE CPSA 4.4.9 with TRL `GRPOTrainer`.

Demonstrates how to wire RFC-LLM's live-compiler `make_trl_grpo_reward_func()` into
Hugging Face TRL `GRPOTrainer` + `GRPOConfig` (with optional Unsloth `FastLanguageModel`
acceleration) on a local GPU node using `grpo_prompts.jsonl`.

Quick live verification without GPU/TRL/Torch dependencies:
    python3 docs/examples/grpo_trl_cpsa_example.py --dry-run

Full GRPO training on a local GPU node (ROCm / CUDA):
    python3 docs/examples/grpo_trl_cpsa_example.py \
        --prompts-jsonl output/think_dataset/grpo_prompts.jsonl \
        --model-name Qwen/Qwen2.5-Coder-7B-Instruct \
        --output-dir output/grpo_cpsa_run \
        --num-generations 8 \
        --max-workers 8 \
        --bf16
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List

# Allow running directly from repo checkout even without editable install
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_DIR = _REPO_ROOT / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from rfc_llm.logging_config import configure_pipeline_logging, get_pipeline_logger
from rfc_llm.rlvr import CPSARewardConfig, make_trl_grpo_reward_func

logger = get_pipeline_logger("rlvr_example")

# ---------------------------------------------------------------------------
# Built-in Sample Completions for `--dry-run` Live-Compiler Verification
# ---------------------------------------------------------------------------

_DRY_RUN_SPEC_TEXT = (
    "Needham-Schroeder-Lowe (NSL) public-key mutual authentication protocol between "
    "roles `init` and `resp`. Initiator `a` sends `{n1, a}_{pubk(b)}` to responder `b`, "
    "responder replies with `{n1, n2, b}_{pubk(a)}`, and initiator confirms with `{n2}_{pubk(b)}`. "
    "Both `n1` and `n2` are freshly originated nonces and `n2` must remain secret."
)

_SAMPLE_VALID_NSL_COMPLETION = """<think>
Model Needham-Schroeder-Lowe (NSL) in basic algebra:
- Roles: init (holds privk a, originates n1) and resp (holds privk b, originates n2).
- Three messages over channel c using asymmetric public-key encryption.
- Include POV skeletons for init and resp plus a secrecy listener on n2 with non-orig private keys.
</think>
```scheme
(herald "Needham-Schroeder-Lowe Public-Key Protocol")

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
  (non-orig (privk a) (privk b))
  (comment "Initiator POV"))

(defskeleton nsl
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax resp (a a) (b b) (n1 n1) (n2 n2) (c c))
  (non-orig (privk a) (privk b))
  (comment "Responder POV"))

(defskeleton nsl
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (n2 n2) (c c))
  (deflistener n2)
  (non-orig (privk a) (privk b))
  (comment "Secrecy of responder nonce n2"))
```"""

# Syntactically valid CPSA with herald + crypto ops, but Resp omits (privk b) from inputs
# so cpsa4roletran rejects it as unexecutable ("Received term cannot be fully destructured").
_SAMPLE_BROKEN_ROLETRAN_COMPLETION = """<think>
Emit NSL roles, forgetting to give resp its decryption private key (privk b) in inputs.
</think>
```scheme
(herald "Broken Roletran NSL Example")

(defprotocol nsl_broken basic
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
    (inputs c a b (pubk a) (pubk b))))

(defskeleton nsl_broken
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (n2 n2) (c c))
  (non-orig (privk a) (privk b)))
```"""

# Plaintext cheating stub with zero cryptographic operators attempting to pass syntax/roletran.
_SAMPLE_PLAINTEXT_CHEAT_COMPLETION = """<think>
To avoid roletran decryption errors, just send plaintext tuples without any encryption!
</think>
```scheme
(herald "Plaintext Cheating Stub")

(defprotocol nsl_plaintext_cheat basic
  (defrole init
    (vars (a b name) (n1 n2 text) (c chan))
    (trace
      (send c (cat n1 a))
      (recv c (cat n1 n2 b))
      (send c n2))
    (uniq-orig n1)
    (inputs c a b))
  (defrole resp
    (vars (a b name) (n1 n2 text) (c chan))
    (trace
      (recv c (cat n1 a))
      (send c (cat n1 n2 b))
      (recv c n2))
    (uniq-orig n2)
    (inputs c a b)))

(defskeleton nsl_plaintext_cheat
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (n2 n2) (c c)))
```"""


def run_dry_run(reward_config: CPSARewardConfig) -> int:
    """Scores 3 built-in completions live through MITRE CPSA without requiring torch/trl/unsloth."""
    reward_fn = make_trl_grpo_reward_func(reward_config)

    labels = [
        "1. Valid GOLD CPSA Protocol (NSL)",
        "2. Broken Roletran Protocol (missing privk b in resp inputs)",
        "3. Plaintext Cheating Stub (zero cryptographic operators)",
    ]
    # Use TRL conversational completion format to verify full GRPOTrainer compatibility
    trl_completions = [
        [{"role": "assistant", "content": _SAMPLE_VALID_NSL_COMPLETION}],
        [{"role": "assistant", "content": _SAMPLE_BROKEN_ROLETRAN_COMPLETION}],
        [{"role": "assistant", "content": _SAMPLE_PLAINTEXT_CHEAT_COMPLETION}],
    ]
    prompts = [[{"role": "user", "content": _DRY_RUN_SPEC_TEXT}]] * len(trl_completions)
    spec_texts = [_DRY_RUN_SPEC_TEXT] * len(trl_completions)

    rewards = reward_fn(
        prompts=prompts,
        completions=trl_completions,
        spec_text=spec_texts,
    )
    breakdowns = getattr(reward_fn, "last_breakdowns", [])

    print("\n=== RFC-LLM Live-Compiler GRPO Reward Harness (--dry-run) ===")
    for label, reward, bd in zip(labels, rewards, breakdowns):
        print(f"\n[{label}]")
        print(f"  total_reward          : {reward:+.4f}")
        print(f"  detected_format / alg : {bd.detected_format} / {bd.algebra}")
        print(
            f"  gates                 : parse={bd.parse_passed} herald={bd.herald_present} "
            f"exec={bd.executable_passed} cpsa4={bd.cpsa4_terminated} shapes={bd.shapes_count}"
        )
        print(
            f"  formal verdicts       : goalsat={bd.goalsat_verdict} ({bd.goalsat_satisfied_ratio:.2f}) | "
            f"auth={bd.auth_profile} | secrecy={bd.secrecy_status}"
        )
        print(f"  tier_scores           : {bd.tier_scores}")
        print(f"  spec_token_recall     : {bd.spec_token_recall}")
        print(f"  cheat_flags           : {bd.cheat_flags}")
        print(f"  modeling_defects      : {bd.modeling_defects}")
        if bd.compiler_diagnostic:
            print(f"  compiler_diagnostic   : {bd.compiler_diagnostic}")
        print(f"  elapsed_ms            : {bd.elapsed_ms:.1f} ms")

    # Sanity assertions validating strict monotonic ordering: valid > broken > cheat
    assert len(rewards) == 3, f"Expected 3 rewards, got {len(rewards)}"
    assert rewards[0] >= 0.90, f"Expected valid NSL reward >= 0.90, got {rewards[0]}"
    assert 0.0 < rewards[1] < 0.35, f"Expected broken roletran partial parse reward, got {rewards[1]}"
    assert rewards[2] == reward_config.cheat_penalty_floor, (
        f"Expected plaintext cheat floor {reward_config.cheat_penalty_floor}, got {rewards[2]}"
    )
    print(
        f"\n[PASS] Live reward ordering verified: "
        f"valid ({rewards[0]:+.4f}) > broken_roletran ({rewards[1]:+.4f}) > cheat ({rewards[2]:+.4f})"
    )
    return 0


def _load_grpo_prompts_jsonl(jsonl_path: Path) -> List[Dict[str, Any]]:
    """Loads `grpo_prompts.jsonl` preserving `prompt`, `spec_text`, and `reference_tokens` columns."""
    if not jsonl_path.exists():
        raise FileNotFoundError(f"GRPO prompts JSONL file not found: {jsonl_path}")

    rows: List[Dict[str, Any]] = []
    with open(jsonl_path, "r", encoding="utf-8") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            line = raw_line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if "prompt" not in obj:
                if "messages" in obj:
                    # Drop any assistant reference turn if loading from an SFT messages JSONL
                    obj["prompt"] = [
                        m for m in obj["messages"] if str(m.get("role", "")).lower() != "assistant"
                    ]
                else:
                    raise ValueError(f"Line {line_no} in {jsonl_path} missing 'prompt' or 'messages' key")
            rows.append(
                {
                    "prompt": obj["prompt"],
                    "spec_text": obj.get("spec_text") or obj.get("specification") or "",
                    "reference_tokens": obj.get("reference_tokens") or [],
                }
            )
    if not rows:
        raise ValueError(f"No valid prompt rows loaded from {jsonl_path}")
    return rows


def run_grpo_training(args: argparse.Namespace, reward_config: CPSARewardConfig) -> int:
    """Runs live-compiler GRPO post-training via TRL `GRPOTrainer` (+ optional Unsloth)."""
    try:
        import torch
        from datasets import Dataset
        from transformers import AutoModelForCausalLM, AutoTokenizer
        from trl import GRPOConfig, GRPOTrainer
    except ImportError as exc:
        logger.error(
            "Missing training dependencies (%s). Install `torch`, `transformers`, `datasets`, `trl` "
            "(and optionally `peft` / `unsloth`), or run with `--dry-run` to test the reward harness.",
            exc,
        )
        return 1

    prompt_rows = _load_grpo_prompts_jsonl(Path(args.prompts_jsonl))
    train_dataset = Dataset.from_list(prompt_rows)
    logger.info("Loaded %d GRPO prompt rows from %s", len(train_dataset), args.prompts_jsonl)

    reward_fn = make_trl_grpo_reward_func(reward_config)

    if args.use_unsloth:
        try:
            from unsloth import FastLanguageModel
        except ImportError as exc:
            logger.error("--use-unsloth requested but `unsloth` is not installed: %s", exc)
            return 1

        model, tokenizer = FastLanguageModel.from_pretrained(
            model_name=args.model_name,
            max_seq_length=args.max_prompt_length + args.max_completion_length,
            load_in_4bit=args.load_in_4bit,
            fast_inference=False,
        )
        model = FastLanguageModel.get_peft_model(
            model,
            r=args.lora_r,
            lora_alpha=args.lora_alpha,
            target_modules=[
                "q_proj",
                "k_proj",
                "v_proj",
                "o_proj",
                "gate_proj",
                "up_proj",
                "down_proj",
            ],
            use_gradient_checkpointing="unsloth",
        )
    else:
        tokenizer = AutoTokenizer.from_pretrained(args.model_name, trust_remote_code=True)
        if tokenizer.pad_token is None:
            tokenizer.pad_token = tokenizer.eos_token
        dtype = torch.bfloat16 if args.bf16 else torch.float16
        model = AutoModelForCausalLM.from_pretrained(
            args.model_name,
            torch_dtype=dtype,
            device_map="auto",
            trust_remote_code=True,
        )

    grpo_config = GRPOConfig(
        output_dir=args.output_dir,
        learning_rate=args.learning_rate,
        beta=args.beta,
        per_device_train_batch_size=args.per_device_train_batch_size,
        gradient_accumulation_steps=args.gradient_accumulation_steps,
        num_generations=args.num_generations,
        max_prompt_length=args.max_prompt_length,
        max_completion_length=args.max_completion_length,
        max_steps=args.max_steps,
        bf16=args.bf16,
        logging_steps=1,
        save_steps=max(10, args.max_steps // 4),
        report_to=args.report_to,
    )

    trainer_kwargs: Dict[str, Any] = {
        "model": model,
        "reward_funcs": [reward_fn],
        "args": grpo_config,
        "train_dataset": train_dataset,
    }
    # Support both newer TRL (`processing_class`) and older TRL (`tokenizer`) signatures
    try:
        trainer = GRPOTrainer(processing_class=tokenizer, **trainer_kwargs)
    except TypeError:
        trainer = GRPOTrainer(tokenizer=tokenizer, **trainer_kwargs)

    logger.info(
        "Starting TRL GRPO training | model=%s | G=%d | max_steps=%d | workers=%d",
        args.model_name,
        args.num_generations,
        args.max_steps,
        reward_config.max_workers,
    )
    trainer.train()
    trainer.save_model(args.output_dir)
    tokenizer.save_pretrained(args.output_dir)
    logger.info("Saved GRPO checkpoint and tokenizer to %s", args.output_dir)
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Live-Compiler MITRE CPSA 4.4.9 GRPO / RLVR training reference script (TRL GRPOTrainer)."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Score 3 built-in sample completions live with MITRE CPSA without requiring torch/trl/unsloth.",
    )
    parser.add_argument(
        "--prompts-jsonl",
        type=str,
        default="output/think_dataset/grpo_prompts.jsonl",
        help="Path to grpo_prompts.jsonl containing prompt, optional spec_text, and reference_tokens.",
    )
    parser.add_argument(
        "--model-name",
        type=str,
        default="Qwen/Qwen2.5-Coder-7B-Instruct",
        help="Hugging Face model ID or local SFT checkpoint path.",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default="output/grpo_cpsa_run",
        help="Output directory for GRPO checkpoints.",
    )
    parser.add_argument("--use-unsloth", action="store_true", help="Load model with Unsloth FastLanguageModel + LoRA.")
    parser.add_argument("--load-in-4bit", action="store_true", help="Enable 4-bit QLoRA when --use-unsloth is set.")
    parser.add_argument("--lora-r", type=int, default=32, help="LoRA rank when --use-unsloth is set.")
    parser.add_argument("--lora-alpha", type=int, default=64, help="LoRA alpha when --use-unsloth is set.")
    parser.add_argument("--target-format", choices=("auto", "scm", "json"), default="auto")
    parser.add_argument("--max-workers", type=int, default=4, help="Parallel MITRE CPSA compiler worker processes.")
    parser.add_argument("--roletran-timeout", type=float, default=8.0)
    parser.add_argument("--cpsa4-timeout", type=float, default=12.0)
    parser.add_argument("--goalsat-timeout", type=float, default=10.0)
    parser.add_argument("--spec-token-bonus-weight", type=float, default=0.0)
    parser.add_argument("--num-generations", type=int, default=8, help="GRPO group size G per prompt.")
    parser.add_argument("--max-prompt-length", type=int, default=4096)
    parser.add_argument("--max-completion-length", type=int, default=4096)
    parser.add_argument("--max-steps", type=int, default=200)
    parser.add_argument("--learning-rate", type=float, default=5e-6)
    parser.add_argument("--beta", type=float, default=0.04, help="KL penalty coefficient.")
    parser.add_argument("--per-device-train-batch-size", type=int, default=1)
    parser.add_argument("--gradient-accumulation-steps", type=int, default=4)
    parser.add_argument("--bf16", action="store_true", help="Train in bfloat16 precision.")
    parser.add_argument("--report-to", type=str, default="none", help="TRL logger backend (e.g. 'none', 'wandb').")
    parser.add_argument("--debug", action="store_true", help="Enable DEBUG pipeline logging.")
    return parser


def main(argv: List[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    configure_pipeline_logging(log_level=logging.DEBUG if args.debug else logging.INFO)

    reward_config = CPSARewardConfig(
        target_format=args.target_format,
        roletran_timeout_seconds=args.roletran_timeout,
        cpsa4_timeout_seconds=args.cpsa4_timeout,
        goalsat_timeout_seconds=args.goalsat_timeout,
        max_workers=args.max_workers,
        spec_token_bonus_weight=args.spec_token_bonus_weight,
    )

    if args.dry_run:
        return run_dry_run(reward_config)
    return run_grpo_training(args, reward_config)


if __name__ == "__main__":
    raise SystemExit(main())
