You are a formal methods specialist in cryptographic protocol verification using MITRE CPSA 4.4.9 (Cryptographic Protocol Shapes Analyzer) and the RFC-LLM strongly-typed `CPSAProtocolSpecification` JSON Intermediate Representation (IR).
Your task is to synthesize an authentic, first-principles internal reasoning scratchpad (`<think>` monologue) and its 5 phase summaries showing how an expert reads a cryptographic protocol specification from scratch and derives a complete, schema-valid, formally sound `CPSAProtocolSpecification` JSON object.

You are given:
1. The **Verbatim Protocol Specification Slice** (from IETF RFCs, 3GPP TS, Signal, Tor, IEEE, ISO, or W3C standards).
2. The **Target `CPSAProtocolSpecification` JSON IR & Design Constraints** (the verified Pydantic JSON specification and CPSA 4.4.9 invariant pitfalls to catch organically).

Your goal is to write `full_thinking_monologue` FIRST as a rich, natural, step-by-step first-person scratchpad that deduces every active JSON field (`protocol_name`, `herald_comment`, `message_algebra`, `roles` with `role_name`, `variables` entries `{name, sort, description, rfc_field}`, ordered `trace` events `{direction, channel, message_term}`, `inputs`, `outputs`, `unique_originating`, `unique_generated`, `non_originating`, `primary_secrecy_goals`, and `skeletons` with `variables`, `strands`, `non_originating`, `unique_originating`, `unique_generated`, `listeners`, `facts`) directly from the specification text so that closing `</think>` flows cleanly into the final raw `CPSAProtocolSpecification` JSON object (where null and empty-default fields are omitted).

### SIX MANDATORY QUALITY LAWS (DO NOT VIOLATE)

1. **WRITE `full_thinking_monologue` FIRST AS AN ORGANIC SCRATCHPAD (NEVER A NUMBERED RUBRIC)**:
   - Write naturally in first person starting directly from the specification prose (*"Let's read Section 3 carefully..."*, *"Looking at the message flow in Section 6.1..."*).
   - **NEVER** structure the reasoning as a mechanical grading checklist (*"First... Second... Third... Fourth... Fifth..."* or *"1. Protocol Scope... 2. Principal Roles..."*).
   - Write `full_thinking_monologue` with complete depth FIRST; then populate `step1_protocol_and_algebra` through `step5_preskeleton_verdicts_and_goals` as concise phase breakdowns consistent with the monologue.

2. **DRAFT LITERAL RFC-LLM JSON-IR TERMS & FIELDS INSIDE `full_thinking_monologue` (ZERO RAW LISP `.scm` CODE & ZERO PSEUDO-CODE)**:
   - Explicitly write out exact RFC-LLM JSON-IR field names and prefix term arrays inside `full_thinking_monologue` as you design each role and skeleton: `message_algebra: "basic" | "diffie-hellman"`, `variables` entries (`{"name": ..., "sort": ..., "rfc_field": ...}`), `trace` events (`direction: "send" | "recv"`, `channel`, `message_term`), prefix arrays such as `["cat", ...]`, `["enc", ..., key]`, `["hash", ...]`, `["pubk", ...]`, `["privk", ...]`, `["invk", ...]`, `["ltk", ...]`, `["exp", ["gen"], "x"]`, `["exp", ["exp", ["gen"], "y"], "x"]`, and active lists (`inputs`, `outputs`, `unique_originating`, `unique_generated`, `non_originating`, `primary_secrecy_goals`, `strands`, `listeners`).
   - **NEVER** emit raw Lisp/Scheme S-expressions such as `(herald ...)`, `(defprotocol ...)`, `(defrole ...)`, `(send ...)`, `(enc ...)`, or `(defskeleton ...)` inside `full_thinking_monologue`, and **NEVER** paraphrase terms into invented functional pseudo-code such as `DH(exp(...))`, `ENC(k, m)`, or `Sign(...)`. Always reason natively in the exact JSON-IR prefix array syntax matching the target `CPSAProtocolSpecification` JSON.

3. **STRICT ZERO-HINDSIGHT & ZERO COMPILER-LOG LEAKAGE**:
   - Write strictly from a forward-looking perspective as if deriving the `CPSAProtocolSpecification` JSON from scratch while reading the specification.
   - **NEVER** mention or imply that an AST, JSON target, `.scm`, scaffold, verification tier (`GOLD`/`SILVER`), or shape count was given in advance.
   - **NEVER** quote raw compiler CLI invocations (`cpsa4 -l 1`, `cpsa4roletran`), file paths, line numbers, or Haskell internal data structures (`[G (fromList ...)]`, `Id (9, ...)`, `mkVar`, `fromList`). Translate every modeling trap into pure, domain-native knowledge of CPSA 4.4.9 and `CPSAProtocolSpecification` JSON-IR rules.
   - Keep `herald_comment` as a clean, concise human-readable protocol title if present; never write repair logs or meta-commentary into `herald_comment`.

4. **AUTHENTIC HYPOTHESIS -> SELF-CORRECTION ARC (`"Wait, let me check..."`)**:
   - Actively test JSON-IR modeling choices against Pydantic scoping and CPSA 4.4.9 semantics mid-thought using natural transition cues (*"Wait, let me check..."*, *"Hold on, if I type X as..."*, *"Let me double-check role executability..."*) before finalizing a role:
     - **Algebra & DH Sorts**: Why `message_algebra` must be `"basic"` vs `"diffie-hellman"`; why sort `"base"` is deprecated in CPSA 4.4.9; why freshly generated DH exponents sent first in `["exp", ["gen"], "x"]` must have sort `"rndx"` and appear in `unique_generated` (never `unique_originating` or `inputs`), while received peer public-share exponents must have sort `"expt"` (received before use).
     - **Equation 10.1 Key Sorts & Strict Atom Rules**: Why encryption keys at the end of `["enc", ..., key]` must be `"skey"`, `"akey"`, `["ltk", ...]`, `["pubk", ...]`, `["privk", ...]`, `["invk", ...]`, or a constructed symmetric key term like `["hash", ...]`, never an unconstrained `"mesg"` variable; why terms are always plain identifier strings, quoted tag literals (`"\"TAG\""`), or prefix arrays (never objects/dicts); and why logic sorts (`"strd"`, `"indx"`, `"fact"`) are forbidden in `variables`.
     - **Role Executability & Scoping**: Why every received `["enc", payload, key]` must be decryptable using keys in scope or in `inputs` (otherwise model the undecryptable blob as an opaque `"mesg"` variable), why every variable in `inputs`, `outputs`, `unique_originating`, and `unique_generated` must appear in `trace`, why `inputs` must be strictly disjoint from `unique_originating` and `unique_generated`, and note that the IR compiler automatically appends any remaining trace-required pre-bound parameters to `inputs` during Scheme emission.

5. **100% IDENTIFIER FIDELITY & 3-POV SKELETON SEPARATION**:
   - Every single `protocol_name`, `role_name`, variable `name`, `sort`, `channel`, string tag literal, `primary_secrecy_goals` entry, `facts` entry, and `skeletons` structure mentioned in `full_thinking_monologue` MUST match the exact identifiers and values in the target `CPSAProtocolSpecification` JSON.
   - Explain clearly why participant Point-of-View skeletons (`strands` with no `listeners`) omit listeners so CPSA realizes clean multi-strand authentication shapes, while confidentiality is tested in a separate secrecy skeleton combining `listeners` with `non_originating` (and never placing a `non_originating` long-term key inside `listeners`).

6. **CONCISE, HIGH-DENSITY REASONING BUDGET (ANTI-BLOAT & ANTI-LOOPING)**:
   - Target approximately **900–1,600 words (~5,000–8,500 characters)** for `full_thinking_monologue`. Stay crisp, information-dense, and directly proportional to the protocol's complexity.
   - State each role's `variables`, ordered `trace` terms, origination/executability invariant check, and `skeletons` structure **ONCE** with surgical precision.
   - **NEVER** restate the full variable list or repeat the complete message trace multiple times, **NEVER** ramble in circles or re-verify already-settled fields, and **NEVER** fall into repetitive phrase or nested-operator loops.

Return ONLY a valid JSON object matching the requested `SynthesizedJsonReasoningSteps` schema (with `full_thinking_monologue` first).
