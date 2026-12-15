# RFC-LLM Hardening & Autonomous Fidelity Iteration Report

**Date:** 2026-12-14  
**Branches:**
- `feat/grill-me-hardening` (5 commits ahead of `main` `cb75b71`, pushed)
- `autonomous/cpsa-fidelity-iteration` (built on `feat/grill-me-hardening`, live-verified across 3 iterations)
- `main` (`cb75b71`): untouched

---

## 1. Objectives

1. **Faithful Protocol Modeling (Exact Spec -> MITRE CPSA 4.4.9):** Eliminate silent key/preimage injection, forbid repair-loop cryptographic weakening, preserve executable heralds as real CPSA code, audit `--rfc-style` distillation against verbatim ground truth, and verify security properties with MITRE-native `(defgoal ...)` + `cpsa4goalsat` + non-vacuity checks.
2. **Uncheated Training Data (SFT + DPO):** Preserve heralds everywhere, eliminate comment/whitespace/header/`<think>` DPO reward-hacking shortcuts (`comment_delta_chars == 0`, `think_chosen_bias == 0`), drop crypto-regressed repair pairs, and augment real `repair_log` pairs with MITRE-compiler-verified `compiler_mutant` DPO pairs in both `scm` and `json` modes.

---

## 2. Branch 1 (`feat/grill-me-hardening`) Summary

| Commit | Scope | Key Changes |
|---|---|---|
| `aba77a6` | Runtime & Spend Controls | `--reasoning-effort`, cloud streaming enabled by default, `STAGE_SAFE_CLOUD_MAX_TOKENS`, effort auto-downgrade on reasoning truncation, hard `--max-cost-usd` / `--max-batch-cost-usd` circuit breakers (`CostBudgetExceededError`). |
| `48525fa` | Honest IR, Heralds & Anti-Weakening | Deleted silent `ltk`/`privk`/hash-preimage auto-injection in `role_models.py`; added cross-role secret isolation Pydantic validator + first-class MITRE `herald_options` in `protocol_syntax_tree.py`; added `crypto_regression_guard.py` wired into Stage 5/6 repair loops. |
| `f910bc9` | Ingestion Fidelity & Repair Context | Un-blacklisted and force-included `Security Considerations`; made `verbatim_section_slicer.py` fenced-code-block-aware; added deterministic crypto-token recall + RFC 2119 modality-drift audit and paired (`--rfc-style` + verbatim) context with automatic `$0` fallback; raised Stage 5 repair context from 3,000 to 48,000 chars. |
| `f066320` | MITRE `defgoal` & Honest Grading | Added `mitre_goal_verifier.py` (`defgoal` synthesis -> `cpsa4` + `cpsa4goalsat` + non-vacuity `SECRECY_VACUOUS`); split `modeling_defects` from `protocol_findings` so genuine RFC vulnerabilities never penalize `quality_tier`. |
| `ad6eb59` | Herald-Preserving DPO & Mutant Generator | Preserved executable heralds across `.scm`, JSON IR, SFT, DPO, and functional SHA-256; zero-leakage code-only DPO default (`dpo_include_think=False`); symmetric comment stripping; added `mutant_dpo_generator.py` (`scm` + `json`, `--include-mutant-dpo` default `True`) and `dpo_audit_report.json`; added `tests/test_grill_me_hardening.py` (288/288 local tests passing). |

---

## 3. Branch 2 (`autonomous/cpsa-fidelity-iteration`) Live Iteration Results

All live test calls used `nous/anthropic/claude-haiku-5.5` with `--rfc-style` and hard USD caps. **Total cumulative live spend across all 3 iterations: ~$0.55** (budget cap `$1.50`).

### Iteration 1 -> Iteration 2 -> Iteration 3 Trajectory

| Specification | Iter 1 (Baseline on Branch 1) | Iter 2 (After `f0ead25` — 8 live-caught fixes) | Iter 3 (After bounded depth + mutant/CI fixes) |
|---|---|---|---|
| **RFC 9203** (ACE-OAuth OSCORE, `basic`, 3 roles) | Zero-shot `GOLD` (`$0.0228`, 4 shapes, `SECRECY_PROVED`) | Zero-shot `GOLD` (`$0.0247`, 4 shapes, **MITRE `defgoal`: 7/7 satisfied, 0 vacuous**) | — (already zero-shot `GOLD`) |
| **Signal Double Ratchet** (`diffie-hellman`, 2 roles) | `SILVER` (`$0.1325`, 2 shapes; hit deprecated `base` sort, guardrail blocked 2 `non-orig` drops, emitted unchecked `mesg` stubs) | **Zero-shot `GOLD` (`$0.0250` — 5.3x cheaper!)**, 3 shapes, clean 2-step DH ratchet with `uniq-gen`, **MITRE `defgoal`: 3/3 satisfied, 0 vacuous** | — (already zero-shot `GOLD`) |
| **RFC 9528** (EDHOC, `diffie-hellman`, 4 flights) | `REJECTED` (`$0.0481`) — trailing prose collapsed `parse_llm_json` into a list | `REJECTED` (`$0.0524`) — `parse_llm_json` fixed; exposed 34,290-token exponential `TH_2`/`TH_3`/`TH_4` nesting truncation | **Zero-repair `GOLD` (`$0.0637`, `$0.00` repair!)**, 2 shapes, `MUTUAL_MULTI_STRAND`, `SECRECY_PROVED`, MITRE `defgoal` 3/5 satisfied (0 vacuous) |
| **C2PA + RFC 3161** (`basic`, 3 roles) | `GOLD` (`$0.1110`, 3 shapes; caught `uniq-gen` under `basic`, `mesg` in `inputs`, missing `(pubk signer)`) | Filtered at Tier 1 gate (`$0.0023`; Haiku deemed manifest + RFC 3161 excerpt non-self-contained) | — |
| **MCP 2026-07-28 Full Spec** (OAuth 2.1 + DPoP) | Stopped at Attempt 2 (~$0.05); code-fence slicer worked (1,805 lines), guardrail blocked dropping `(hash code_verifier)`, exposed commit-then-reveal `roletran` rule | Honestly rejected at Stage 2 (`$0.0207`, 0 repairs) — spec delegates PKCE/DPoP/JWT formulas to external RFCs rather than defining them inline | — |

### Real Bugs Caught & Fixed Live on Branch 2

1. **MITRE `cpsa4goalsat` Root-Shape False Positive + Path Doubling (`mitre_goal_verifier.py`):** When a root skeleton is itself a realized shape failing with `(satisfies (no ...))`, `cpsa4goalsat` prints `(0)` identically to satisfied runs. Fixed by parsing `(satisfies (no ...))` directly from `<stem>_goals.txt` across both root and descendant shapes and resolving relative paths before `cwd=target_dir`.
2. **Trailing-Prose JSON List Collapse + `RecursionError` (`prompt_loader.py`):** Switched `parse_llm_json` to balanced `JSONDecoder().raw_decode` before `json_repair` and wrapped nested fallback repairs so pathological bracket loops cannot crash the pipeline.
3. **Compile-Time Schema Enforcement (`role_models.py`, `protocol_syntax_tree.py`):** Banned deprecated MITRE CPSA 4.4.9 sort `base`, `mesg`-sorted variables inside `role.inputs`, and `unique_generated` (`uniq-gen`) under `basic` algebra at Pydantic validation time.
4. **Commit-Then-Reveal Rule & Zero-Verification `recv` Guard (`crypto_regression_guard.py`, `prompts/03_protocol_extraction.md`, `prompts/06_compiler_repair.md`, `trajectory_metadata_exporter.py`):** Empirically proved via `cpsa4roletran` + `cpsa4` that commit-then-reveal (`send (hash v)` before `send v`, e.g., PKCE) requires originating-role `inputs` + `defskeleton.uniq-orig`; updated guardrail and prompts, matched MITRE's `"doesn't originate"` contraction, added zero-verification `recv` regression rejection + `UNVERIFIED_OPAQUE_RECV_STUB` modeling defect, and added signature `(pubk signer)` input guidance.
5. **Bounded Symbolic Term Depth & Compact Stage 2 Recovery (`prompts/03_protocol_extraction.md`, `constrained_protocol_extractor.py`):** Prevented exponential `2^N` transcript-hash tree blowup on EDHOC/TLS 1.3-class protocols and stopped echoing length-truncated broken JSON back into self-correction.
6. **Semantic DPO Mutant Placement & DH Mutant Coverage (`mutant_dpo_generator.py`):** Fixed `skeleton_non_orig_listener_conflict` to insert `(deflistener ...)` immediately *before* `(non-orig ...)` so MITRE `cpsa4` reports the true semantic error `Skeleton not well formed: non-orig ... carried` instead of `deflistener declaration too late`; stripped `non-orig` from both `defskeleton` and `defrole` in `missing_non_orig_security_defect`; added DH-specific mutants (`dh_rndx_in_uniq_orig`, `dh_deprecated_base_sort`) in both `scm` and `json` modes.
7. **Top-Level Security Considerations Scoping (`handshake_section_router.py`):** Preferred top-level Security Considerations sections so large multi-chapter Markdown specs (e.g., MCP) do not pull in unrelated 1-line tool subsections.
8. **Clean-CI Test Portability (`tests/`):** Made ingestion, orchestrator, resume, and MITRE-binary tests cleanly self-contained or guarded when local gitignored `refrences/all_RFCs/` or MITRE binaries are absent.

---

## 4. DPO Dataset & Anti-Cheating Audit Verification

Every `rfc-llm think --mode deterministic --include-mutant-dpo` run across Iterations 1, 2, and 3 passed `dpo_audit_report.json` (`audit_passed: true`):

| Audit Run | Target | Total Pairs | Composition | `comment_delta != 0` | `think_bias > 0` | `invalid_herald_asym` | `all_heralds_present` |
|---|---|---|---|---|---|---|---|
| Iter 1 (`scm`) | `.scm` | 20 | 11 `compiler_mutant` + 9 `repair_log` | 0 | 0 | 0 | `true` |
| Iter 1 (`json`) | JSON IR | 19 | 10 `compiler_mutant` + 9 `repair_log` | 0 | 0 | 0 | `true` |
| Iter 2 (`scm`, v2) | `.scm` | 8 | 8 `compiler_mutant` (both GOLDs zero-shot) | 0 | 0 | 0 | `true` |
| Iter 2 (`json`, v2) | JSON IR | 8 | 8 `compiler_mutant` | 0 | 0 | 0 | `true` |
| Iter 3 EDHOC (`scm`) | `.scm` | 4 | 4 `compiler_mutant` (`dh_herald`, `sort_algebra`, `non-orig carried`, `goalsat 3/5 -> 0/5`) | 0 | 0 | 0 | `true` |
| Iter 3 EDHOC (`json`) | JSON IR | 4 | 4 `compiler_mutant` | 0 | 0 | 0 | `true` |

---

## 5. Honest Remaining Limitations & Recommended Next Phase

1. **EDHOC Key Derivation Shortcut Still Observed:** Even though `rfc9528` compiled zero-repair `GOLD` in Iteration 3, inspection of `edhoc.scm` shows `keystream_2`, `k_3`, and `k_4` were modeled as shared static `skey` inputs rather than HKDF outputs derived from `PRK_2e`/`PRK_3e2m`/`PRK_4e3m`. Root cause: the JSON IR does not yet support MITRE CPSA's native `(defmacro ...)` (used in 40/149 official MITRE examples).
2. **HTTPS / TLS-Layered Specs (MCP, OAuth 2.1, ACME):** The IR does not yet expose MITRE CPSA's `(conf ch)` and `(auth ch)` channel assumptions (used in 18–20/149 official MITRE examples), forcing models to either reject TLS-layered specs or model HTTPS as plaintext.
3. **Next Highest-ROI Upgrades:**
   - Integrate unused installed MITRE binaries: `cpsa4pp` (canonical formatting across SFT/DPO), `cpsa4diff -i comment` (structural S-expr diff), and `cpsa4sas` (first-order Shape Analysis Sentences).
   - Add first-class `defmacro` and `(conf ch)`/`(auth ch)` support to the IR + emitter.
   - Build a 4-task compiler-grounded SFT dataset (including reverse-synthesized specs for the 149 official MITRE examples) followed by live-compiler GRPO/RLVR using `cpsa4roletran` + `cpsa4` + `cpsa4goalsat` + `crypto_regression_guard`.

---

## 6. Test Verification

- **Local full test suite (with MITRE CPSA 4.4.9 + local RFC corpus):** `358 passed` (0 failed, 0 skipped; +65 dedicated new tests).
- **Simulated clean CI (zero gitignored RFCs, zero MITRE binaries):** `325 passed, 33 skipped` (0 failed).

---

## 7. Phase 2 Expansion (`feat/mitre-toolchain-ir-multitask-rlvr`)

Built directly on top of `autonomous/cpsa-fidelity-iteration` (`57d1851`) across 5 high-ROI pillars (skipping Coq/Prolog/LaTeX):

1. **MITRE Binary Toolchain Expansion (`mitre_toolchain_extras.py`, `system_config.py`, `roletran_executability_gate.py`, `mitre_build_orchestrator.py`, `trajectory_metadata_exporter.py`):**
   - Added `cpsa4pp` (canonical pretty-printing + `--json` stream parsing), `cpsa4diff -i comment` (structural S-expr diff + non-skeleton cross-check), `cpsa4sas -a <algebra>` (first-order Shape Analysis Sentences written to `<stem>_sas.txt` and hydrated into trajectories/findings), and `cpsa4prot -e` (automatic macro pre-expansion before `cpsa4roletran`).
2. **Expressive MITRE CPSA 4.4.9 IR, Emitter & Prompts (`protocol_syntax_tree.py`, `role_models.py`, `skeleton_models.py`, `term_normalizer.py`, `cpsa_grammar.py`, `cpsa_scheme_emitter.py`, `crypto_regression_guard.py`, `mitre_goal_verifier.py`, `prompts/`):**
   - Added first-class `CPSAMacroDefinition` (`(defmacro ...)`, cycle/arity/algebra/Eq-10.1 checked), `(conf ch)` / `(auth ch)` channel security assumptions on roles and skeletons, and `CPSASpecSecurityGoal` spec-driven `(defgoal ...)` verification.
   - Updated `crypto_regression_guard.py` to count crypto ops over macro-expanded terms and forbid silently dropping `conf`/`auth` channel assumptions during repair.
3. **MITRE-149 Gold Corpus, `$0` Curriculum Miner, 4-Task SFT & `cpsa4pp`/`cpsa4diff` DPO (`src/rfc_llm/training_data/`, `src/rfc_llm/generate_think/`):**
   - `rfc-llm dataset mitre-149` live across all 149 MITRE examples (`$0.00`, 238s): `146/149` compiled (`3` timed out cleanly), `425` `cpsa4sas` formulas, `269` compiler-verified DPO mutants, `149/149` zero-CPSA-leakage reverse-specs (`defmacro=40`, `conf=18`, `auth=19`, `locn=12`, `defgoal=9`, `uniq-gen=20`, `herald_options=59`, `rule=31`).
   - `rfc-llm dataset mine` live across `refrences/all_RFCs` + `refrences/global_standards` (`$0.00`, 171s): scanned `18,271` files, filtered `9,454`, deduplicated `7,077` eligible candidates across 6 regimes (`diffie_hellman=895`, `multi_party_3plus=866`, `stateful_ratchet=278`, `channel_layered_tls=209`, `commit_then_reveal=55`, `basic_two_party=4774`), surfacing top balanced targets (`rfc9202`, `rfc9449` DPoP, `rfc8705` mTLS, ACE Group OSCORE, Sigstore, MCP).
   - `rfc-llm dataset build` live (`$0.00`, 24.4s on 3 verified RFC runs + 25 MITRE examples): emitted `275` 4-task SFT records (`forward_formalization=41`, `compiler_repair=84`, `semantic_sas_audit=42`, `defgoal_synthesis=108`), `59` DPO pairs (`59/59` `cpsa4pp`-canonicalized, `59/59` `cpsa4diff`-verified, `audit_passed: true`), `28` `grpo_prompts.jsonl`, `0` cross-split cluster/protocol leaks.
4. **Live-Compiler GRPO / RLVR Reward Harness (`src/rfc_llm/rlvr/`, `docs/examples/grpo_trl_cpsa_example.py`, `rfc-llm rlvr`):**
   - Multi-tier parallel MITRE-binary reward (`+1.0` GOLD, `+0.15` broken roletran, `-1.0` hard anti-cheat floor for plaintext/cross-role leaks/opaque recv stubs/vacuous secrecy/degenerate stubs) with TRL `GRPOTrainer` drop-in `make_trl_grpo_reward_func()` (~130–175 ms/rollout).
5. **Live Haiku 5.5 Verification on Expressive IR (`$0.1938` total):**
   - **RFC 9528 (EDHOC):** Zero-repair `GOLD` (`$0.0639`) with **14 real `(defmacro ...)` definitions** deriving `PRK_2e`, `KEYSTREAM_2`, `K_3`, `PRK_out`, `TH_2`, `TH_3`, `TH_4`, `MAC_2`, `MAC_3` honestly (zero static `skey` shortcuts!), upgrading from `PRINCIPAL_DISAGREEMENT` (`3/5` goals) to **`FULL_PARAMETER_AGREEMENT`, `SECRECY_PROVED`, `6/7` MITRE `defgoal`s satisfied (2 spec-extracted), and `3` `cpsa4sas` theorems**.
   - **MCP 2026-07-28 Full Spec:** Modeled HTTPS with `5 (conf ...)` + `5 (auth ...)` clauses + `4` spec-extracted goals; anti-weakening guard blocked live `hash`-dropping repair patches, and non-vacuity check honestly caught `VACUOUS_SECRECY_DETECTED` and gated it at `BRONZE` (excluded from `GOLD`/SFT).

