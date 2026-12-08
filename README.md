# RFC-LLM

RFC-LLM reads IETF RFCs and security standards (`.txt`, `.pdf`, `.docx`, `.html`, and `.md`), filters out documents that do not define an interactive cryptographic exchange, slices the exact handshake sections, and translates them into formally verified MITRE CPSA 4.4.9 models. It runs `cpsa4json`, `cpsa4roletran`, and `cpsa4` inside a self healing repair loop to prove authentication shapes and secrecy properties, then packages verified runs and `<think>` reasoning traces into `sft_train.jsonl` and `dpo_pairs.jsonl` datasets.

## Install and Setup

RFC-LLM uses a standard `src/rfc_llm/` package layout defined in [pyproject.toml](pyproject.toml). Installing it in editable mode registers the `rfc-llm` command on your path.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

Add your provider API keys, local endpoint URLs, and optional default `RFC_LLM_MODEL` to `.env`. You also need the MITRE CPSA 4.4.9 binaries (`cpsa4`, `cpsa4json`, `cpsa4roletran`, `cpsa4init`, `cpsa4shapes`, `cpsa4graph`) installed in `~/.cabal/bin/` along with Graphviz (`dot`). See [docs/CLI_AND_OPERATIONS.md](docs/CLI_AND_OPERATIONS.md) for prerequisite checks, provider slugs, and troubleshooting.

## CLI Subcommands

The unified `rfc-llm` command exposes four subcommands:

| Subcommand | Purpose | Example |
| :--- | :--- | :--- |
| `rfc-llm cpsa <targets>` | Extract, verify, and repair CPSA 4.4.9 models from RFCs or standards directories, with in place `-r` resume | `rfc-llm cpsa refrences/all_RFCs/rfc9528.txt -m nous/anthropic/claude-haiku-5.5` |
| `rfc-llm think <targets>` | Build Phase 3 `<think>` traces, `sft_train.jsonl`, and contrastive `dpo_pairs.jsonl` from completed runs | `rfc-llm think output/run_YYYY-MM-DD_HH-MM-SS -m strata/unsloth-iq4_xs` |
| `rfc-llm split <targets>` | Split multi protocol PDF, DOCX, HTML, Markdown, or long TXT books into standalone `.txt` files across CPU cores | `rfc-llm split path/to/books_dir --out refrences/global_standards/protocols_txt --workers 16` |
| `rfc-llm view <targets>` | Open any CPSA synthesis run (default port `8080`) or `<think>` bundle (default port `8090`) in the offline web viewer | `rfc-llm view output/run_YYYY-MM-DD_HH-MM-SS` |

Models, token limits, and HTTP timeouts come strictly from CLI flags (global `--model`, `--max-tokens`, `--timeout`, or per stage flags such as `--extract-model` and `--repair-timeout`) or the optional `RFC_LLM_MODEL` variable in `.env`. Prompt files under `prompts/` hold plain Markdown text only.

Common workflows:

```bash
# Run the test suite
pytest tests/

# Synthesize an external PDF standard with $0 debloating and paired --rfc-style distillation
rfc-llm cpsa path/to/standard.pdf --rfc-style --model nous/anthropic/claude-haiku-5.5

# Resume the active batch run in place with a different repair model
rfc-llm cpsa -r --repair-model openai/gpt-4.1

# Synthesize JSON IR <think> traces into a named self contained bundle under output/
rfc-llm think output/run_YYYY-MM-DD_HH-MM-SS -m nous/anthropic/claude-haiku-5.5 --target-format json --output-name my_think_bundle

# Serve a completed run or think bundle on a remote Tailscale interface
rfc-llm view output/run_YYYY-MM-DD_HH-MM-SS --host 100.64.0.12 --port 8080
```

## How the Pipeline Works

`src/rfc_llm/main_pipeline_orchestrator.py` runs each document through six sequential stages before Phase 3 reasoning synthesis:

1. Document intake converts `.pdf`, `.docx`, `.html`, and `.md` files in memory, filters out ineligible documents in under 1 ms using header regexes, parses RFC or PDF tables of contents, runs the cryptographic applicability gate, routes handshake sections, slices the verbatim text, and runs deterministic `$0.00` debloating (plus optional paired `--rfc-style` distillation).
2. JSON CPSA generation extracts a validated `CPSAProtocolSpecification` Pydantic AST enforcing MITRE CPSA 4.4.9 sorts, Equation 10.1, positional keyword scoping, the Stage 2 bailout gate for empty or plaintext slices, and the 3-POV preskeleton layout.
3. Code generation runs the deterministic AST normalizer (auto quoting undeclared tags, inferring missing variables, synthesizing `cpsa4roletran` inputs) and compiles native CPSA JSON arrays into `.scm` through `cpsa4json`.
4. Roletran check validates static constructibility and destructibility via `cpsa4roletran` for stateless `basic` models, or `cpsa4 -l 1` for `diffie-hellman` and stateful `locn`/`load`/`stor` models, within a default 15 second timeout.
5. The self healing loop catches Stage 4 or Stage 6 compiler failures, hashes canonical ASTs with SHA-256 to break repair cycles, queries the local CPSA 4.4.9 Knowledge Base (`refrences/cpsa_kb/`) through an agentic searcher, and patches the AST up to 10 attempts per loop.
6. CPSA compilation executes `cpsa4init` and `make` (`cpsa4`, `cpsa4shapes`, `cpsa4graph`) under a hard 15 second process group `SIGKILL` cap with three tier snowball state recovery, grades every run into `GOLD`, `SILVER`, `BRONZE`, or `REJECTED`, writes `<protocol>_trajectory.json`, and updates `metadata_index.json` and `<run_dir>/pipeline_runs.csv`.

## Repository Layout and Documentation

| Path | Role |
| :--- | :--- |
| [pyproject.toml](pyproject.toml) | Package metadata, dependencies, pytest config, and `rfc-llm` CLI entry point |
| [.env.example](.env.example) | Template for API keys, local endpoint URLs, and optional `RFC_LLM_MODEL` |
| [src/rfc_llm/](src/rfc_llm/) | Core Python package covering the Typer CLI (`cli/`), ingestion, IR, extraction, code generation, verification, `<think>` synthesis, and web viewers |
| [prompts/](prompts/README.md) | 10 plain Markdown system prompt templates (`00` through `09`) with live hot reload |
| [docs/CLI_AND_OPERATIONS.md](docs/CLI_AND_OPERATIONS.md) | Setup, `.env` providers, complete CLI flag reference, resume behavior, remote viewing, tests, and troubleshooting |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Full six stage pipeline lifecycle, agentic CPSA KB searcher, three tier snowball recovery, quality tiers, Phase 3 `<think>`, and web viewers |
| [docs/CPSA_IR_AND_GRAMMAR.md](docs/CPSA_IR_AND_GRAMMAR.md) | MITRE CPSA 4.4.9 grammar, sorts, operators, Equation 10.1, Table 10.1 to 10.6 scoping, Pydantic AST schema, and 3-POV invariant |
| [tests/](tests/) | Pytest unit and integration suite covering CLI stage config, ingestion, scoping, verification, trajectories, `<think>`, and visualizers |
| [refrences/](refrences/) | Tracked MITRE CPSA 4.4.9 Knowledge Base (`cpsa_kb/` with 149 official `.scm` examples) plus local RFC corpora and paired standard slices |
