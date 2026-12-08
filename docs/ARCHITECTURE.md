# System Architecture and Pipeline Lifecycle

RFC-LLM converts IETF RFCs and security standards (`.txt`, `.pdf`, `.docx`, `.html`, and `.md`) into formally verified MITRE CPSA 4.4.9 models (`.scm`), verification trajectories (`<protocol>_trajectory.json`), paired specification slices (`<stem>_slices/`), and Phase 3 `<think>` post training datasets (`<protocol>_think.json`, `sft_train.jsonl`, and `dpo_pairs.jsonl`).

Prompting an LLM to output raw CPSA `.scm` code directly breaks down for three concrete reasons. First, LLMs mix ProVerif or Tamarin syntax (`aenc`, `senc`, `mac`) into CPSA terms instead of sticking to CPSA's fixed algebraic signature. Second, they embed variable metadata dictionaries inside message terms instead of declaring variables under `(vars ...)` and referencing atomic identifiers. Third, they place `(deflistener secret)` inside a participant's point of view `defskeleton`; when a secret is safe, the adversary cannot satisfy the listener, so CPSA prunes the entire skeleton to `0` shapes and hides the valid bilateral authentication proof.

To prevent those defects, the Typer CLI package in [src/rfc_llm/cli/](../src/rfc_llm/cli/) (`app.py`, `cpsa_cmd.py`, `think_cmd.py`, `split_cmd.py`, `view_cmd.py`, and `resume.py`) dispatches `rfc-llm cpsa` into [src/rfc_llm/main_pipeline_orchestrator.py](../src/rfc_llm/main_pipeline_orchestrator.py), which runs six compiler stages before Phase 3 hindsight reasoning synthesis under `rfc-llm think`.

```mermaid
flowchart TD
    subgraph Stage1 ["Stage 1: Document Intake and Paired Slices"]
        A["Input Standard (.txt, .pdf, .docx, .html, .md)"] --> B["1a Tier 0 Header Filter (rfc_header_filter.py)"]
        B -->|Eligible| C["1b TOC Parser (rfc_toc_parser.py)"]
        B -->|Rejected| X1["Logged in filtered_rfcs (No Dir, No Tab)"]
        C --> D["1c Applicability Gate (01_applicability_gate.md)"]
        D -->|Crypto Protocol| E["1d Section Router (02_section_router.md)"]
        D -->|Not Crypto Protocol| X1
        E --> F["1e Verbatim Slicer and 1f $0 Debloat / --rfc-style"]
    end

    subgraph Stage2 ["Stage 2: JSON CPSA Generation"]
        F --> G["Constrained Extractor (03_protocol_extraction.md)"]
        G --> H{"Bailout Gate and Pydantic AST Validation"}
        H -->|Not Verifiable| X1
        H -->|Schema Error| I["Single Shot Retry (04_schema_self_correction.md)"]
        I --> H
        H -->|Valid and 3-POV Enforced| J["CPSAProtocolSpecification AST"]
    end

    subgraph Stage3 ["Stage 3: cpsa4json to .scm"]
        J --> K["AST Normalizer and JSON Serializer"]
        K --> L["cpsa4json Emitter -> <protocol>.scm"]
    end

    subgraph Verification ["Stages 4, 5, and 6: Verification, Repair, and Compilation"]
        L --> N{"Stage 4: Roletran Check (15s Default)"}
        N -->|Basic Stateless| N1["cpsa4roletran"]
        N -->|DH or Stateful locn| N2["cpsa4 -l 1"]
        N1 -->|Rejected| O["Stage 5: Self Healing Loop (Max 10 Attempts)"]
        N2 -->|Rejected| O
        O --> O1["SHA-256 Canonical AST Cycle Check"]
        O1 --> O2["Agentic CPSA KB Searcher (refrences/cpsa_kb/)"]
        O2 --> O3["AST Repair (06_compiler_repair.md)"]
        O3 --> J
        N1 -->|Passed| P["Stage 6: CPSA Compilation (15s SIGKILL Cap)"]
        N2 -->|Passed| P
        P -->|Normal Error| O
        P -->|Snowball Timeout| S1["Tier 1 Herald Portfolio -> Tier 2 Autopsy -> Tier 3 Repair"]
        S1 -->|Resolved in Tier 1| Q["Trajectory and Quality Grading (GOLD, SILVER, BRONZE, REJECTED)"]
        S1 -->|Needs Structural Fix| O
        P -->|Verified| Q
    end

    subgraph Phase3 ["Phase 3: Reasoning Synthesis (rfc-llm think)"]
        Q --> T1["DSPy or Deterministic <think> Synthesizer (07 / 09)"]
        T1 --> T2["<protocol>_think.json, sft_train.jsonl, dpo_pairs.jsonl"]
    end

    subgraph Observability ["O(1) RAM Observability (rfc-llm view)"]
        BUS["PipelineEventBus (events.jsonl)"] -.-> UI["CPSA Dashboard (:8080) and Think Viewer (:8090)"]
    end
```

## Stage 1: Document Intake and Paired Slices

All ingestion modules live in [src/rfc_llm/document_ingestion/](../src/rfc_llm/document_ingestion/). Single `.pdf`, `.docx`, `.html`, and `.md` standards passed to `rfc-llm cpsa` convert to layout preserved text in memory before Stage 1a. Multi protocol books are split ahead of time across CPU cores with `rfc-llm split` ([pdf_and_book_splitter.py](../src/rfc_llm/document_ingestion/pdf_and_book_splitter.py)), which runs deterministically at `$0.00` cost by default or via opt in `--llm-split` using `prompts/00_book_protocol_splitter.md`.

1. Stage 1a, Tier 0 header filter ([rfc_header_filter.py](../src/rfc_llm/document_ingestion/rfc_header_filter.py)): checks the first 100 lines with compiled regexes in under 1 ms with zero LLM calls. It accepts both IETF RFC headers (`min_lines = 60`) and `Document-ID:` / `Protocol-Title:` global standards headers (`min_lines = 30`). It rejects `Historic` and `Best Current Practice` statuses as well as administrative or static schema titles (`MIB`, `Management Information Base`, `Managed Objects`, `Architecture`, `Applicability Statement`, `Problem Statement`, `Requirements for`, `Guidelines for`, and `Meeting Minutes`).
2. Stage 1b, Table of Contents parser ([rfc_toc_parser.py](../src/rfc_llm/document_ingestion/rfc_toc_parser.py)): parses dotted RFC section numbers (`5.2`, `A.1`) and PDF two space `Contents` blocks (`<title>  <page>`). If no formal Table of Contents exists, it scans column 0 section headings directly.
3. Stage 1c, protocol applicability gate ([protocol_applicability_gate.py](../src/rfc_llm/document_ingestion/protocol_applicability_gate.py), `prompts/01_applicability_gate.md`): reads document metadata, abstract, and TOC to confirm the specification defines an interactive cryptographic exchange with principals, keys, or nonces rather than deferring security to TLS or IPsec. Documents rejected at Stage 1a or 1c use deferred directory creation: they are recorded in `metadata_index.json` (`filtered_rfcs`) and `<run_dir>/pipeline_runs.csv` without creating per protocol output folders or allocating visualizer tabs.
4. Stage 1d, handshake section router ([handshake_section_router.py](../src/rfc_llm/document_ingestion/handshake_section_router.py), `prompts/02_section_router.md`): selects the exact section identifiers describing the cryptographic message exchange and excludes introductory prose, security considerations, and IANA tables.
5. Stage 1e, verbatim section slicer ([verbatim_section_slicer.py](../src/rfc_llm/document_ingestion/verbatim_section_slicer.py)): skips past dot leader and PDF two space TOC entries, extracts the selected sections verbatim, strips pagination breaks, and saves `<rfc_dir>/verbatim_slice.txt` and `<rfc_dir>/intake_checkpoint.json` as resume checkpoints.
6. Stage 1f, `$0` programmatic debloater and paired `--rfc-style` distiller ([programmatic_debloater.py](../src/rfc_llm/document_ingestion/programmatic_debloater.py), [rfc_style_distiller.py](../src/rfc_llm/document_ingestion/rfc_style_distiller.py), `prompts/08_rfc_style_distiller.md`): strips mechanical pagination headers, isolated PDF page numbers, administrative back matter, and wide column whitespace at `$0.00` cost while keeping cryptographic formulas, field encodings, and ASCII message ladders intact. It always writes `<stem>__verbatim.txt` and `<stem>__debloated.txt` into `<rfc_dir>/<stem>_slices/`. When `--rfc-style` is active, it distills `<stem>__rfc_style.txt` (or loads a `$0.00` cross run cache hit via matching `Verbatim-SHA256` from `refrences/global_standards/paired_slices/<stem>/` indexed in `PAIRED_INDEX.csv`) and passes that compact slice to Stages 2, 5, 6, and `rfc-llm think`.

## Stage 2: JSON CPSA Generation

[src/rfc_llm/semantic_extraction/constrained_protocol_extractor.py](../src/rfc_llm/semantic_extraction/constrained_protocol_extractor.py) pairs the Stage 1f active slice with pinned CPSA 4.4.9 rules, `prompts/03_protocol_extraction.md`, and the `CPSAProtocolSpecification` Pydantic JSON schema exported from [src/rfc_llm/intermediate_representation/protocol_syntax_tree.py](../src/rfc_llm/intermediate_representation/protocol_syntax_tree.py) (backed by [role_models.py](../src/rfc_llm/intermediate_representation/role_models.py), [skeleton_models.py](../src/rfc_llm/intermediate_representation/skeleton_models.py), [term_normalizer.py](../src/rfc_llm/intermediate_representation/term_normalizer.py), [algebraic_sorts.py](../src/rfc_llm/intermediate_representation/algebraic_sorts.py), and [cpsa_grammar.py](../src/rfc_llm/intermediate_representation/cpsa_grammar.py)).

Three guards run immediately after extraction:

1. Verbatim slice bailout gate: if the model marks `is_verifiable_protocol = False` because the sliced text contains no real cryptographic message exchange, or if the AST fails `has_cryptographic_primitives()`, the orchestrator exits immediately with zero repair loops and logs the file as filtered.
2. Single shot schema self correction: if Pydantic sort, arity, Equation 10.1, or keyword scoping validation fails, the exact `ValidationError` fills `{validation_error}` in `prompts/04_schema_self_correction.md` for an immediate correction call before Stage 3 runs.
3. 3-POV preskeleton enforcement: `ensure_three_point_of_view_skeletons()` separates pure participant `defstrandmax` authentication skeletons (`listeners: []`) from dedicated `deflistener` secrecy skeletons.

## Stage 3: `cpsa4json` Emission to `.scm`

[src/rfc_llm/code_generation/cpsa_json_serializer.py](../src/rfc_llm/code_generation/cpsa_json_serializer.py) and [src/rfc_llm/code_generation/cpsa_scheme_emitter.py](../src/rfc_llm/code_generation/cpsa_scheme_emitter.py) translate the validated AST into canonical CPSA 4.4.9 Scheme code. Before serialization, `to_cpsa_json()` runs a deterministic AST normalizer that auto quotes undeclared constant strings and numbers as CPSA tag literals (`"\"tag\""`), infers implied `name`, `chan`, `locn`, `akey`, and `skey` declarations, migrates `rndx` and `expt` variables from `uniq-orig` to `uniq-gen`, abstractly interprets role traces to synthesize `cpsa4roletran` `inputs`, strips `inputs` from `outputs`, and injects `["algebra", "diffie-hellman"]` into the `herald` form for Diffie-Hellman models. The resulting native JSON arrays are piped into `~/.cabal/bin/cpsa4json` on `stdin` and written to `<rfc_dir>/<protocol>.scm`.

## Stage 4: Roletran Check

Running full strand space search on an unexecutable role wastes time. [src/rfc_llm/verification_engine/roletran_executability_gate.py](../src/rfc_llm/verification_engine/roletran_executability_gate.py) runs a preflight executability check bounded by `--roletran-timeout` (default `15` seconds).

For stateless `basic` algebra specifications, Stage 4 pipes `<protocol>.scm` into `~/.cabal/bin/cpsa4roletran`. This verifies constructibility of every sent term from `inputs`, fresh values, and prior receptions; destructibility of every received term using keys already held; input and output disjointness; and trace occurrence of every declared parameter.

Because MITRE's `cpsa4roletran` only implements stateless `basic` algebra (`CPSA.Roletran.Algebra`), it rejects `diffie-hellman` protocols and stateful `locn`/`load`/`stor` protocols. Whenever either construct appears in `<protocol>.scm`, Stage 4 switches automatically to `~/.cabal/bin/cpsa4 -l 1 <protocol>.scm`. That single step invocation exercises CPSA's full parser, sort checker, role well formedness checks, and `(uniq-gen ...)` exponent rules in milliseconds before halting at the step limit.

## Stage 5: Self Healing Loop and Agentic CPSA Knowledge Base

When Stage 4 or Stage 6 rejects `<protocol>.scm`, [src/rfc_llm/verification_engine/compiler_diagnostic_repair.py](../src/rfc_llm/verification_engine/compiler_diagnostic_repair.py) and [src/rfc_llm/rag_retriever_client.py](../src/rfc_llm/rag_retriever_client.py) run an iterative AST repair loop bounded by `MAX_REPAIR_ATTEMPTS = 10` per verification stage.

1. Canonical SHA-256 AST cycle detection: `_compute_ast_hash()` hashes `CPSAProtocolSpecification` after stripping cosmetic prose fields (`herald_comment`, `ineligibility_reason`, `description`, `comment`, and `rfc_field`) so minor comment rewrites never hide an `A -> B -> A` oscillation. Each repair turn also receives a summary of `prior_attempts` diagnostics. If a canonical hash reappears, `cycle_detected = True` appends an explicit anti oscillation instruction and boosts sampling temperature to at least `0.5`.
2. Structured CPSA 4.4.9 Knowledge Base (`refrences/cpsa_kb/`): the retriever queries a local concept split Knowledge Base instead of an external embedding server. It contains eight curated rule guides in `01_core_rules/` (from `00_json_ast_to_cpsa_scheme_mapping.md` through `07_compiler_and_solver_error_catalog.md`), five MITRE manuals in `02_manuals/`, four example catalogs in `04_examples_catalog/`, and all 151 official MITRE `.scm` files in `03_examples_scm/`. `TOC.md` holds a `rebuild_toc` toggle (`true` or `false`) that rebuilds `TOC.md` and `kb_index.json` on load and resets to `false`.
3. Local hybrid ranking: `CPSAKnowledgeBase` combines DSL aware BM25 tokenization (preserving Scheme atoms such as `non-orig`, `uniq-gen`, and `defstrandmax`), exact compiler error phrase matching, and optional in process `FlashRank` ONNX cross encoder reranking with no Ollama embedding dependency.
4. Agentic CPSA KB Searcher: `run_agentic_cpsa_searcher()` (`prompts/05_rag_query_formulation.md`, `--query-*`) inspects the failing AST and exact `.scm` line/column diagnostic, calls deterministic tools (`read_section`, `search_cpsa_docs`, `find_scm_examples`, and `read_scm_example`), and returns the exact manual rules and matching MITRE `.scm` examples needed for the fix.
5. Surgical AST repair: `repair_protocol_specification()` (`prompts/06_compiler_repair.md`, `--repair-*`) patches the Pydantic AST against the verbatim RFC slice, applies 3-POV skeleton separation again, emits `.scm` again through Stage 3, and logs every `(rejected_scm, diagnostic, search_trace, repaired_scm)` tuple into `<protocol>_trajectory.json` for Phase 3 DPO pair generation.

## Stage 6: CPSA Compilation, Three Tier Snowball Recovery, and Quality Tiers

[src/rfc_llm/verification_engine/mitre_build_orchestrator.py](../src/rfc_llm/verification_engine/mitre_build_orchestrator.py) initializes `Makefile` and `cpsa4.mk` via `~/.cabal/bin/cpsa4init`, cleans stale derived files, and runs `make -B <stem>_shapes.xhtml` (`cpsa4` -> `cpsa4shapes` -> `cpsa4graph`) inside its own process session (`start_new_session=True`). If strand search exceeds `--cpsa-timeout` (default `15` seconds), `_run_make_with_hard_timeout()` terminates the entire process group with `os.killpg(..., signal.SIGKILL)`. Once `<stem>_shapes.xhtml` finishes, `make <stem>.xhtml` renders the full derivation search graph within the remaining time budget.

### Three Tier Snowball State Recovery

Under constrained preskeletons or self unifying ciphertexts can send `cpsa4` into an infinite strand addition loop. [src/rfc_llm/verification_engine/snowball_autopsy.py](../src/rfc_llm/verification_engine/snowball_autopsy.py) isolates state space explosions via `is_snowball_state_error()` (matching `timed out`, `Step limit exceeded`, `Strand bound exceeded`, `Heap exhausted`, and `aborting after applying 500 rules`), leaving syntax and sort errors on the normal Stage 5 path.

1. Tier 1, deterministic zero token herald search order portfolio: before spending any LLM tokens, `execute_mitre_make_build()` tests three built in CPSA 4.4.9 search orders in sequence: `--try-old-strands`, `--try-old-strands --check-nonces`, and `--try-old-strands --check-nonces --reverse-nodes`. If any order converges, `inject_herald_options_into_scm()` writes the winning options into `(herald ...)` and `CPSAProtocolSpecification.herald_options` with zero LLM calls.
2. Tier 2, partial `.txt` snowball autopsy: if all Tier 1 search orders also snowball, `generate_snowball_autopsy_report()` parses the partial `<stem>.txt` derivation tree (or runs a quick bounded `cpsa4 -l 120` probe) to extract the exact repeating `(operation <test-type> (added-strand <Role> <Height>) <critical-term>)` loop and primed variable histogram (`var-0` through `var-N`).
3. Tier 3, structural anti unification repair: the orchestrator attaches the snowball autopsy report and pinned `06_termination_and_anti_snowballing.md` rules to Stage 5 repair so the model domain separates flights with actual RFC tags, adds `(facts (neq a b))` to break role self unification, and separates `data` from `text` sorts.

### Deterministic Quality Tiers and Telemetry

[src/rfc_llm/verification_engine/trajectory_metadata_exporter.py](../src/rfc_llm/verification_engine/trajectory_metadata_exporter.py) parses `<stem>.txt` and `<stem>_shapes.txt` to assign a deterministic quality grade, prepend structured MoE conditioning headers (`;;; [RFC-ID: ...]`, `;;; [QUALITY-TIER: ...]`) to `<protocol>.scm`, write `<protocol>_trajectory.json`, and update `metadata_index.json` alongside per role token and USD telemetry from [src/rfc_llm/cost_tracker.py](../src/rfc_llm/cost_tracker.py) and `<run_dir>/pipeline_runs.csv`.

| Quality Tier | Formal Verification Outcome | Post Training Use |
| :--- | :--- | :--- |
| `GOLD` | `cpsa4` passed, all participant POV skeletons realized multi strand authenticated shapes (`max_strands >= 2`), and all secrecy `deflistener` skeletons remained unrealized (`0` shapes, proving confidentiality) | Primary positive SFT (`sft_train.jsonl`) and contrastive DPO (`dpo_pairs.jsonl`) |
| `SILVER` | `cpsa4` passed and all participant POV skeletons realized shapes (`realized_shapes_count > 0`), with at least one single strand shape (`TRIVIAL_SINGLE_STRAND`) or a realized listener leak | Contrastive DPO and optional SFT (`--min-tier SILVER`) |
| `BRONZE` | `cpsa4` passed with preskeleton outcomes, but one or more participant POV skeletons failed to realize (`DEAD_HANDSHAKE`) | Inspection and optional `<think>` synthesis (`--min-tier BRONZE`) |
| `REJECTED` | `cpsa4` failed to compile or produced zero preskeleton outcomes after exhausting `MAX_REPAIR_ATTEMPTS = 10` | Excluded from positive SFT and DPO exports |

## Phase 3: `<think>` Reasoning Synthesis and Dataset Packaging

Phase 3 lives under [src/rfc_llm/generate_think/](../src/rfc_llm/generate_think/) behind the public facade [dspy_think_synthesizer.py](../src/rfc_llm/generate_think/dspy_think_synthesizer.py), split into six focused modules: [think_schema.py](../src/rfc_llm/generate_think/think_schema.py) (Pydantic artifact schemas), [hygiene.py](../src/rfc_llm/generate_think/hygiene.py) (spec, herald, AST JSON, and hindsight leakage cleanup), [deterministic.py](../src/rfc_llm/generate_think/deterministic.py) (zero LLM AST and trajectory compiler), [llm_synthesizer.py](../src/rfc_llm/generate_think/llm_synthesizer.py) (single call LiteLLM structured JSON synthesis, DSPy `JSONAdapter` fallback, and cost telemetry), [dataset_builder.py](../src/rfc_llm/generate_think/dataset_builder.py) (trajectory discovery, best of N deduplication, SFT/DPO row construction, and bundle materialization), and [runner.py](../src/rfc_llm/generate_think/runner.py) (multi worker queue drain runner with `job_status.json` and `failed_jobs.json`).

Completed trajectories convert into forward looking five step `<think>...</think>` monologues (`step1_protocol_and_algebra` through `step5_preskeleton_verdicts_and_goals`). Any Stage 4, 5, or 6 compiler diagnostics are woven into `step4_compiler_backtracking_and_invariants` as first person self checks without referencing `final_ast` or `final_scm` after the fact.

`rfc-llm think` supports two completion targets: `--target-format scm` (`prompts/07_think_token_synthesizer.md`) emits raw MITRE CPSA `.scm` models, while `--target-format json` (`prompts/09_think_token_synthesizer_json.md`) emits `CPSAProtocolSpecification` Pydantic JSON IR objects paired with a `compact`, `schema`, or `stage2` system prompt. Synthesis runs in `auto` (LiteLLM/DSPy with deterministic fallback), `llm`, or zero LLM `deterministic` mode across worker threads (`--workers`) with multi wave retry (`--max-rounds`). In place runs write `<protocol>_think.json`, `<protocol>_train.txt`, `<protocol>_sft.jsonl`, `sft_train.jsonl`, and `dpo_pairs.jsonl` (or `_think_json.json`, `_json_train.txt`, `_json_sft.jsonl`, `_spec.json`, `sft_train_json.jsonl`, and `dpo_pairs_json.jsonl` for in place JSON mode so `.scm` artifacts stay untouched). Dedicated bundles (`--bundle-dir` / `--output-name`) materialize self contained per protocol folders plus top level `MANIFEST.csv`, `job_status.json`, `failed_jobs.json`, `sft_train.jsonl`, and `dpo_pairs.jsonl`.

## Run Directory Layout and `O(1)` RAM Observability

Every `rfc-llm cpsa` run writes to an isolated timestamped directory under `output/`:

```text
output/run_YYYY-MM-DD_HH-MM-SS/
├── metadata_index.json               # Master manifest (accepted runs[] and filtered_rfcs[])
├── run_manifest.json                 # Expanded candidate queue and CLI settings for -r resume
├── pipeline_runs.csv                 # Per run deduplicated metrics ledger
├── sft_train.jsonl                   # Consolidated Phase 3 SFT rows (in place rfc-llm think)
├── dpo_pairs.jsonl                   # Consolidated Phase 3 contrastive DPO pairs
└── rfc9528/                          # Created only for specs passing Stages 1a and 1c
    ├── verbatim_slice.txt            # Stage 1e verbatim slice checkpoint
    ├── intake_checkpoint.json        # Stage 1 intake metadata checkpoint for resume
    ├── initial_ast.json              # Stage 2 initial AST checkpoint for resume
    ├── rfc9528_slices/
    │   ├── rfc9528__verbatim.txt     # Untouched sliced source text
    │   ├── rfc9528__debloated.txt    # $0 deterministic debloated text
    │   └── rfc9528__rfc_style.txt    # Paired RFC-style projection (when --rfc-style is active)
    ├── events.jsonl                  # Compact per RFC event stream for on demand hydration
    ├── run.log                       # Per RFC execution log
    ├── Makefile & cpsa4.mk           # Generated by cpsa4init
    ├── edhoc.scm                     # Final verified CPSA model with ;;; [QUALITY-TIER: ...] header
    ├── edhoc.txt                     # Raw cpsa4 derivation tree
    ├── edhoc_shapes.txt              # Distilled minimal realized shapes from cpsa4shapes
    ├── edhoc_shapes.xhtml            # Interactive SVG graph of realized shapes
    ├── edhoc.xhtml                   # Interactive SVG graph of full search tree
    ├── edhoc_trajectory.json         # Full ASTs, Stage 5/6 repair traces, and quality assessment
    └── edhoc_think.json              # Phase 3 <think> bundle (or edhoc_think_json.json)
```

[src/rfc_llm/pipeline_events.py](../src/rfc_llm/pipeline_events.py) keeps memory bounded across 5,000+ document batches. `GLOBAL_EVENT_BUS` holds only the active RFC's events in RAM (`_active_events`), flushes slimmed records to `<rfc_dir>/events.jsonl` on disk, allocates compact sequential `#1..#N` tab summaries for accepted protocols (~150 bytes each), and stores rejected documents in `filtered_rfcs`.

Two asynchronous `aiohttp` web servers render live and offline runs:

1. CPSA synthesis visualizer ([src/rfc_llm/visualizer/server.py](../src/rfc_llm/visualizer/server.py), default port `8080`): displays a virtualized `#1..#N` tab bar (`O(1)` browser DOM nodes), a collapsible searchable `Filtered / Skipped` drawer (100 rows per page), a six stage progress bar with active models and timers, and a per attempt time travel stepper (`Attempt 0 | Initial` through `Final`) with rejected/repaired `.scm` toggles, a `Verbatim / $0 Debloated / RFC Style` slice toggle, JSON AST inspection, compiler diagnostics, KB citations, and embedded SVG shape graphs. It exposes `GET /`, `/api/events` (SSE), `/api/tabs`, `/api/active`, `/api/history`, `/api/tab/{tab_index}`, `/api/filtered`, `/api/csv`, `/api/models`, and `/api/artifact?path=...`, and also mounts the Phase 3 viewer at `/think` and `/api/think/*`.
2. Think bundle viewer ([src/rfc_llm/visualizer/think_server.py](../src/rfc_llm/visualizer/think_server.py), default port `8090`): scans completed or in progress `*_think.json`, `*_think_json.json`, and `*_trajectory.json` directories and serves a monochrome browser (`GET /`, `/think`, `/api/think/items`, `/api/think/item/{item_id}`, `/api/think/artifact?path=...`, and `/api/think/events`) for inspecting synthesized `<think>` reasoning steps, target `.scm` or JSON IR completions, ChatML training text, security verdicts, and CPSA shape diagrams.
