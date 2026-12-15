"""Compiler-Grounded Training Data Pipelines for MITRE CPSA 4.4.9.

Exports:
- `build_mitre_149_corpus`            : MITRE 149-example compiler-verified corpus + mutant miner
- `validate_spec_has_zero_cpsa_leakage`: Strict anti-leakage validator for reverse-synthesized specs
- `mine_hard_protocol_curriculum`     : $0 6-regime hard-protocol curriculum miner
- `build_multitask_training_bundle`   : 4-task SFT + hardened DPO + GRPO leak-free bundle builder
"""

from rfc_llm.training_data.curriculum_miner import mine_hard_protocol_curriculum
from rfc_llm.training_data.mitre_examples_corpus import (
    build_mitre_149_corpus,
    validate_spec_has_zero_cpsa_leakage,
)
from rfc_llm.training_data.multitask_dataset_builder import build_multitask_training_bundle

__all__ = [
    "build_mitre_149_corpus",
    "validate_spec_has_zero_cpsa_leakage",
    "mine_hard_protocol_curriculum",
    "build_multitask_training_bundle",
]
