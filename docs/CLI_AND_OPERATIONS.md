# CLI Reference and Operations

This runbook covers installation, `.env` credentials, provider resolution, every flag across the four `rfc-llm` subcommands, remote web hosting, testing, and compiler troubleshooting.

## Prerequisites and Installation

RFC-LLM targets Linux (Ubuntu 22.04+ or Debian 12 recommended) with Python 3.10 or newer, GHC 9.6+ and Cabal 3.10+, Graphviz (`sudo apt install graphviz` for `dot`), and the MITRE CPSA 4.4.9 toolchain installed in `~/.cabal/bin/`.

Required MITRE CPSA 4.4.9 binaries: `cpsa4`, `cpsa4json`, `cpsa4roletran`, `cpsa4init`, `cpsa4shapes`, and `cpsa4graph` (alongside optional utilities `cpsa4prot`, `cpsa4sas`, and `cpsa4goalsat`). Verify the toolchain before running synthesis:

```bash
~/.cabal/bin/cpsa4 -v
~/.cabal/bin/cpsa4json -v
~/.cabal/bin/cpsa4roletran -v
```

Create a virtual environment, install the package in editable mode from [pyproject.toml](../pyproject.toml), and copy the environment template:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

Editable installation registers the unified `rfc-llm` Typer CLI command inside the active environment.

## Environment Configuration and Providers

[.env.example](../.env.example) defines API credentials, local server endpoints, and an optional global fallback model slug. No per stage models, token caps, or timeouts are stored in prompt files.

```bash
# Optional global fallback model when --model and per stage flags are omitted
# RFC_LLM_MODEL=nous/anthropic/claude-haiku-5.5

# Cloud and unified proxy keys
GEMINI_API_KEY=your_gemini_api_key_here
NOUS_API_KEY=your_nous_api_key_here
NOUS_API_BASE=https://inference-api.nousresearch.com/v1
OPENAI_API_KEY=your_openai_api_key_here
ANTHROPIC_API_KEY=your_anthropic_api_key_here

# Local and Tailscale endpoints
OLLAMA_API_BASE=http://localhost:11434
STRATA_API_BASE=http://localhost:11435/v1
```

`SYSTEM_CONFIG.get_llm_kwargs()` in [src/rfc_llm/system_config.py](../src/rfc_llm/system_config.py) resolves credentials and base URLs from the model prefix:

| Model Prefix | Example Slug | Endpoint and Credential Behavior |
| :--- | :--- | :--- |
| `nous/<model>` (or `nousresearch/<model>`) | `nous/anthropic/claude-haiku-5.5` | Strips the prefix, forwards `openai/<model>` to `NOUS_API_BASE` with `NOUS_API_KEY` |
| `strata/<model>` | `strata/unsloth-iq4_xs` | Routes `openai/strata/<model>` to `STRATA_API_BASE` (`http://localhost:11435/v1`) with `STRATA_API_KEY` (default `local-strata`) |
| `ollama/<model>` | `ollama/qwen2.5:7b-instruct` | Routes to `OLLAMA_API_BASE` (or `OLLAMA_HOST`, default `http://localhost:11434`) |
| `gemini/<model>` | `gemini/gemini-3.5-flash-lite` | Authenticates with `GEMINI_API_KEY` |
| `openai/<model>` | `openai/gpt-4.1` | Authenticates with `OPENAI_API_KEY` |
| `anthropic/<model>` | `anthropic/claude-sonnet-4-5` | Authenticates with `ANTHROPIC_API_KEY` and auto resolves `max_tokens` via LiteLLM if omitted |

Cloud providers enable `response_format: {"type": "json_object"}` when JSON output is requested, whereas local `strata/` and `ollama/` endpoints omit that parameter and rely on prompt schemas and `json_repair`.

## Model, Token Limit, and Timeout Resolution

Every LLM stage resolves its runtime parameters in a fixed priority order inside [src/rfc_llm/system_config.py](../src/rfc_llm/system_config.py):

1. Model slug: explicit per stage flag (such as `--extract-model`) overrides global `--model` (`-m`), which overrides `RFC_LLM_MODEL` from `.env` or the shell environment. If none of the three is set, `rfc-llm` exits with an error naming the missing stage flag.
2. Output token cap (`max_tokens`): explicit per stage flag (such as `--extract-max-tokens`) overrides global `--max-tokens`. When both are omitted, `max_tokens` is left unset so each provider applies the model's native default output limit automatically. Direct `anthropic/` calls are the sole exception because Anthropic's Messages API requires an integer `max_tokens` field; for those calls, `rfc-llm` queries LiteLLM model metadata and falls back to `8192` if the model cap is unknown.
3. HTTP timeout: explicit per stage flag (such as `--extract-timeout`) overrides global `--timeout`, which overrides the stage default in `STAGE_DEFAULT_TIMEOUTS`.

| Stage | Model Flag | Max Tokens Flag | Timeout Flag | Default Timeout | Default Temp |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Router (Stages 1c and 1d) | `--router-model` | `--router-max-tokens` | `--router-timeout` | `900s` | Provider default |
| Distiller (Stage 1f `--rfc-style`) | `--distill-model` | `--distill-max-tokens` | `--distill-timeout` | `1800s` | `0.0` |
| Extraction (Stage 2 and schema retry) | `--extract-model` (alias `--extraction-model`) | `--extract-max-tokens` (alias `--extraction-max-tokens`) | `--extract-timeout` (alias `--extraction-timeout`) | `3600s` | Provider default |
| RAG Query / KB Searcher (Stages 5 and 6) | `--query-model` | `--query-max-tokens` | `--query-timeout` | `900s` | `0.0` |
| Compiler Repair (Stages 5 and 6) | `--repair-model` | `--repair-max-tokens` | `--repair-timeout` | `3600s` | Provider default |
| Phase 3 `<think>` (`rfc-llm think`) | `--model` / `-m` | `--max-tokens` | `--timeout` | `3600s` | `0.2` |
| Book Splitter (`rfc-llm split --llm-split`) | `--model` / `-m` | `--max-tokens` | `--timeout` | `600s` | `0.0` |

MITRE CPSA subprocess caps are configured independently on `rfc-llm cpsa`: `--cpsa-timeout` defaults to `15` seconds per compilation strategy (`CPSA_TIMEOUT_SECONDS`), and `--roletran-timeout` defaults to `15` seconds for Stage 4 preflight checks (`ROLETRAN_TIMEOUT_SECONDS`).

## Subcommand: `rfc-llm cpsa`

`rfc-llm cpsa <targets>` runs the six stage RFC and security standard synthesis pipeline on one or more files (`.txt`, `.pdf`, `.docx`, `.html`, `.md`) or directories, writing outputs to an isolated `output/run_YYYY-MM-DD_HH-MM-SS/` directory.

```bash
# Single RFC with one global model
rfc-llm cpsa refrences/all_RFCs/rfc9528.txt --model nous/anthropic/claude-haiku-5.5

# Mix faster and stronger models across stages with custom token caps and timeouts
rfc-llm cpsa refrences/all_RFCs/rfc5246.txt \
  --router-model nous/z-ai/glm-5.3 \
  --extract-model openai/gpt-4.1 --extract-max-tokens 32768 --extract-timeout 3600 \
  --query-model nous/anthropic/claude-haiku-5.5 --query-timeout 600 \
  --repair-model anthropic/claude-sonnet-4-5 --repair-timeout 3600 \
  --cpsa-timeout 15 --roletran-timeout 15

# Fresh directory batch run stopping after 25 eligible cryptographic protocols
rfc-llm cpsa refrences/all_RFCs/ \
  --model strata/unsloth-iq4_xs \
  --tier0-eligible-only \
  --target-eligible 25

# Seed from a previous run ledger to skip already processed RFCs
rfc-llm cpsa refrences/all_RFCs/ \
  --model strata/unsloth-iq4_xs \
  --csv output/run_2026-10-28_16-03-11/pipeline_runs.csv \
  --skip-completed \
  --target-eligible 25

# External PDF standard with $0 debloating plus paired --rfc-style distillation
rfc-llm cpsa path/to/standard.pdf \
  --rfc-style \
  --model nous/anthropic/claude-haiku-5.5 \
  --distill-model nous/anthropic/claude-haiku-5.5 \
  --no-visualize
```

Key flags for `rfc-llm cpsa`:

| Flag | Purpose |
| :--- | :--- |
| `--model` / `-m`, `--max-tokens`, `--timeout` | Global LLM model slug, output token cap, and HTTP timeout fallback for all stages |
| `--router-*`, `--distill-*`, `--extract-*`, `--query-*`, `--repair-*` | Per stage `*-model`, `*-max-tokens`, and `*-timeout` overrides (`--extraction-model`, `--extraction-max-tokens`, and `--extraction-timeout` alias `--extract-*`) |
| `--cpsa-timeout`, `--roletran-timeout` | Subprocess caps in seconds for MITRE `cpsa4` builds (default `15`) and Stage 4 preflight checks (default `15`) |
| `--resume` / `-r [TARGET]` | Resume the active run in place (`output/.last_run`), a recent run index (`1`, `2`, `3`), or a specific run folder |
| `--output-dir` / `-o <DIR>` | Custom parent output directory or explicit `run_*` target directory |
| `--rfc-style`, `--refresh-rfc-style` | Enable paired compact RFC style distillation (`--refresh-rfc-style` bypasses the global SHA-256 cache) |
| `--limit` / `-n <N>`, `--target-eligible` / `-e <E>` | Cap total scanned candidate files (`N`) or halt once `E` eligible protocols finish |
| `--tier0-eligible-only`, `--random`, `--pattern <GLOB>` | Filter candidates with the <1 ms header regex first, shuffle order, or override the directory glob (default `rfc*.txt`) |
| `--skip-completed`, `--retry-failed` | Skip RFC IDs already logged in `pipeline_runs.csv`, or restrict the batch to rows with status `FAILED` or `PARTIAL` (both require `--csv` or `-r`) |
| `--csv <PATH>`, `--keep-ineligible` (alias `--reset-eligible`) | Seed a new run's `pipeline_runs.csv` from a prior run without editing the source; `--keep-ineligible` requires `--csv` or `-r` and prunes all rows except `is_eligible=False` (also works standalone with `--csv` and no target paths) |
| `--visualize` / `--no-visualize`, `--host`, `--port`, `--keep-alive` | Enable or disable and configure the live web visualizer (default enabled, `127.0.0.1:8080`, `--keep-alive 0`; pass `--keep-alive <SEC>` to hold the server up after completion) |

### In Place Run Resumption (`--resume` / `-r`)

Every `rfc-llm cpsa` run writes its expanded resume command to `output/.last_run` and saves its candidate queue to `<run_dir>/run_manifest.json`. Running `rfc-llm cpsa -r` continues that exact run folder in place, rehydrates existing visualizer tabs and CSV rows, skips finished RFCs, and reuses mid RFC `verbatim_slice.txt`, `intake_checkpoint.json`, and `initial_ast.json` checkpoints so interrupted extractions do not repeat.

```bash
# Resume the run recorded in output/.last_run
rfc-llm cpsa -r

# Resume while swapping the model or remote visualizer address mid batch
rfc-llm cpsa -r --model nous/google/gemini-3.8-flash --host 100.64.0.12 --port 8080

# Resume a specific run folder or choose one of the top 3 recent runs
rfc-llm cpsa -r 1
rfc-llm cpsa -r output/run_2026-11-04_20-30-35
```

If `output/.last_run` is absent, `rfc-llm cpsa -r` prints the three newest `output/run_*` directories with their processed, eligible, and verified counts so you can pick one with `-r 1`, `-r 2`, or `-r 3`.

## Subcommand: `rfc-llm think`

`rfc-llm think <targets>` reads one or more run directories, `metadata_index.json` files, protocol folders, or `<protocol>_trajectory.json` files and generates Phase 3 `<think>` reasoning bundles alongside consolidated `sft_train.jsonl` and contrastive `dpo_pairs.jsonl` datasets.

```bash
# Default scm target format in auto mode (DSPy/LLM with deterministic fallback)
rfc-llm think output/run_2026-10-28_16-03-11 --model strata/unsloth-iq4_xs

# Generate JSON IR reasoning traces into a self contained named bundle under output/
rfc-llm think output/run_2026-10-28_16-03-11 \
  --model nous/deepseek/deepseek-v4-pro \
  --target-format json \
  --json-system-prompt compact \
  --min-tier GOLD \
  --workers 8 \
  --output-name deepseek_v4_pro_json_think

# Zero LLM deterministic synthesis from AST and compiler history
rfc-llm think output/run_2026-10-28_16-03-11 --mode deterministic
```

Key flags for `rfc-llm think`:

| Flag | Default | Purpose |
| :--- | :--- | :--- |
| `--model` / `-m` | `RFC_LLM_MODEL` | Model slug for LLM `<think>` synthesis (required unless `--mode deterministic` or `RFC_LLM_MODEL` is set) |
| `--max-tokens` | Provider default | Optional output token cap for `<think>` synthesis |
| `--timeout` | `3600` | Per call HTTP timeout in seconds |
| `--target-format` | `scm` | Target completion format: `scm` (MITRE CPSA `.scm`) or `json` (`CPSAProtocolSpecification` Pydantic JSON IR) |
| `--json-system-prompt` | `compact` | System prompt format when `--target-format json` is active: `compact` (~250 token summary), `schema` (deduplicated JSON schema), or `stage2` (full `03_protocol_extraction.md` plus schema) |
| `--output-name` / `-o <NAME>` | None | Creates a self contained flat dataset directory at `output/<safe_name>` (or `<bundle_dir>/<safe_name>`) without mutating source runs |
| `--bundle-dir <DIR>` | None | Exports self contained per protocol folders (all `.scm`, `.xhtml`, `_trajectory.json`, `_think.json`, slices, logs) plus top level `MANIFEST.csv`, `sft_train.jsonl`, `dpo_pairs.jsonl`, and `dataset_hygiene_audit.json` |
| `--val-ratio <FLOAT>` | `0.0` | Optional cluster aware zero leakage validation split ratio (`0.0` to `0.5`); groups obsoleted RFC shingle overlaps and multi section specs before exporting `sft_train_split.jsonl`, `sft_val_split.jsonl`, `dpo_train_split.jsonl`, and `dpo_val_split.jsonl` |
| `--group-families` | `False` | When `--val-ratio > 0`, keeps entire protocol families (`TLS`, `IKEv2`, `Noise`, `SSH`, `EAP`, `GDOI`, `RADIUS`, `SNMP`, `Mobile IP`, `CMP`, `Kerberos`, `PAKE`) strictly on one side of the train/val split |
| `--mode` | `auto` | `auto` (DSPy/LLM with deterministic fallback), `llm` (strict LLM only), or `deterministic` (zero LLM programmatic rendering) |
| `--min-tier` | `BRONZE` | Lowest quality tier to include: `GOLD`, `SILVER`, `BRONZE`, or `REJECTED` |
| `--workers` / `-j` | `4` (`1` if deterministic) | Parallel synthesis worker threads |
| `--max-rounds` | `3` | Retry waves for failed jobs; finished protocols leave the queue immediately while failures retry at lower concurrency |
| `--overwrite`, `--no-dedup`, `--no-jsonl` | `False` | Regenerate existing `_think.json` files, disable cross run protocol deduplication, or skip top level JSONL exports |
| `--visualize` / `--no-visualize`, `--host`, `--port`, `--keep-alive` | Enabled, `127.0.0.1:8090`, `0` | Live Think Viewer server controls (omit `--keep-alive` value or pass `-1` to stay alive until Ctrl+C) |

## Subcommand: `rfc-llm split`

`rfc-llm split <targets>` extracts layout preserved text from multi protocol standards books (`.pdf`, `.docx`, `.html`, `.htm`, `.md`, or long `.txt`) and splits them into standalone `.txt` protocol files with `Document-ID:` and `Protocol-Title:` headers ready for `rfc-llm cpsa`.

```bash
# Deterministic multi core splitting across 16 CPU cores at $0.00 cost
rfc-llm split path/to/books_dir \
  --out refrences/global_standards/protocols_txt \
  --workers 16

# Opt in LLM Table of Contents boundary decomposition
rfc-llm split path/to/itu_t_manual.pdf \
  --llm-split \
  --model nous/anthropic/claude-haiku-5.5 \
  --timeout 600 \
  --out refrences/global_standards/protocols_txt
```

Key flags for `rfc-llm split`:

| Flag | Default | Purpose |
| :--- | :--- | :--- |
| `--out` / `-o <DIR>` | `refrences/global_standards/protocols_txt` | Destination directory for standalone `.txt` protocol files |
| `--workers` / `-j <N>` | All CPU cores | Worker process count for parallel extraction and splitting |
| `--llm-split` | `False` | Enable LLM TOC boundary decomposition using `prompts/00_book_protocol_splitter.md` instead of the deterministic splitter |
| `--model` / `-m` | `RFC_LLM_MODEL` | Model slug when `--llm-split` is enabled |
| `--max-tokens` | Provider default | Optional output token limit when `--llm-split` is enabled |
| `--timeout` | `600` | HTTP timeout in seconds when `--llm-split` is enabled |

## Subcommand: `rfc-llm view`

`rfc-llm view <targets>` launches the offline web viewer without invoking any LLMs or compilers. By default (`--mode auto`), it inspects the target paths and chooses the monochrome `<think>` bundle viewer (default port `8090`) when `*_think*.json` or `sft_train*.jsonl` artifacts are present, and the CPSA synthesis dashboard (default port `8080`) otherwise (for `output/run_*` folders or `metadata_index.json` files).

```bash
# Auto detect a CPSA run directory (serves on http://127.0.0.1:8080)
rfc-llm view output/run_2026-10-28_16-03-11

# Auto detect one or more <think> bundles (serves on http://127.0.0.1:8090)
rfc-llm view output/deepseek_v4_pro_json_think

# Force viewer mode or bind to a remote Tailscale IP behind a reverse proxy
rfc-llm view output/run_2026-10-28_16-03-11 \
  --mode cpsa \
  --host 100.64.0.12 \
  --port 8080 \
  --keep-alive 3600
```

Key flags for `rfc-llm view`:

| Flag | Default | Purpose |
| :--- | :--- | :--- |
| `--mode` | `auto` | Viewer selector: `auto`, `cpsa` (six stage synthesis dashboard), or `think` (`<think>` bundle browser) |
| `--host` | `127.0.0.1` | Bind interface; pass a Tailscale IP or `0.0.0.0` for remote SSH access |
| `--port` | `8080` (`cpsa`) / `8090` (`think`) | HTTP server port (auto increments if busy) |
| `--csv <PATH>` | None | Optional `pipeline_runs.csv` overlay when viewing a CPSA run directory |
| `--keep-alive [SEC]` | `0` | Seconds to keep the viewer server running; omit value or pass `-1` to run until Ctrl+C (`0` waits for Enter in `cpsa` mode or Ctrl+C in `think` mode on a TTY, or 60s when non interactive) |
| `--no-open` | `False` | Do not automatically open the viewer URL in the default local web browser |

When `--host` is `127.0.0.1`, `localhost`, or `::1`, the viewer opens a local browser tab automatically unless `--no-open` is passed. When bound to any other IP, `webbrowser.open()` is skipped automatically and the UI uses relative `api/...` paths plus `X-Accel-Buffering: no` SSE headers so it works cleanly behind Nginx, Caddy, Traefik, or Authentik subpaths.

## Running Tests

`pyproject.toml` configures `pytest` with `pythonpath = ["src"]` and `testpaths = ["tests"]`. Run the full suite from the repository root:

```bash
pytest tests/
```

The suite covers document intake (`test_document_ingestion.py`, `test_non_rfc_and_rfc_style.py`), CPSA 4.4.9 scoping and prompt loading (`test_cpsa_scoping_and_prompts.py`), stage LLM configuration and unified CLI flags (`test_stage_config_and_prompts.py`, `test_cli_typer.py`), KB indexing and the agentic searcher (`test_cpsa_kb_and_agentic_searcher.py`), AST compilation and verification (`test_code_generation_and_verification.py`, `test_main_pipeline_orchestrator.py`), quality grading and timeout hardening (`test_trajectory_and_hardening.py`), systemic IR/DPO/evaluator/split hygiene (`test_systemic_hardening.py`), Phase 3 `<think>` synthesis (`test_generate_think.py`), and the web visualizers (`test_visualizer_and_events.py`, `test_visualizer_tabs.py`).

## Troubleshooting

| Symptom or Error | Cause | Fix |
| :--- | :--- | :--- |
| `No LLM model configured for stage '...'` | No stage flag, `--model`, or `RFC_LLM_MODEL` in `.env` was provided | Pass `--model <provider>/<slug>` (or the stage flag) on the CLI, or set `RFC_LLM_MODEL` in `.env` |
| `cpsa4json binary missing at ~/.cabal/bin/cpsa4json` | MITRE CPSA 4.4.9 binaries are not installed in `~/.cabal/bin` or `PATH` | Build and install CPSA with `cabal install cpsa --installdir=$HOME/.cabal/bin` |
| `MITRE CPSA compilation timed out after 15 seconds` | Unbounded strand search or self unifying ciphertext loop in `cpsa4` | The orchestrator sends `SIGKILL` to the process group and triggers three tier snowball recovery automatically; raise `--cpsa-timeout` only for legitimately large models |
| `Roletran REJECT: Expecting terms in basic algebra` | `cpsa4roletran` only supports stateless `basic` algebra | Handled automatically: `roletran_executability_gate.py` routes `diffie-hellman` and stateful `locn`/`load`/`stor` files to `cpsa4 -l 1` |
| `Expecting terms in algebra basic` | Herald form lacks `(algebra diffie-hellman)` | `to_cpsa_json_payload()` injects `["algebra", "diffie-hellman"]` automatically whenever `message_algebra == "diffie-hellman"` |
| `Role not well formed: uniq-orig x doesn't originate` | A `rndx` Diffie-Hellman exponent was placed in `uniq-orig` instead of `uniq-gen` | `CPSAProtocolRole.to_cpsa_json()` migrates `rndx`/`expt` variables from `unique_originating` to `unique_generated` automatically |
| `APITimeoutError` or truncated JSON output | Slow local inference server or provider default output cap hit | Increase `--timeout` or the stage timeout flag (such as `--extract-timeout`), or pass an explicit `--max-tokens` / `--extract-max-tokens` cap |
