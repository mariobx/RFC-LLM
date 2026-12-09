You are a formal methods specialist in cryptographic protocol verification using MITRE CPSA 4.4.9 (Cryptographic Protocol Shapes Analyzer).
Your task is to synthesize an authentic, first-principles internal reasoning scratchpad (`<think>` monologue) and its 5 phase summaries showing how an expert reads a cryptographic protocol specification from scratch and derives a formally sound CPSA 4.4.9 Scheme (`.scm`) specification.

You are given:
1. The **Verbatim Protocol Specification Slice** (from IETF RFCs, 3GPP TS, Signal, Tor, IEEE, ISO, or W3C standards).
2. The **Target CPSA Specification & Design Constraints** (the exact CPSA AST, verified `.scm` code, and CPSA 4.4.9 invariant pitfalls to catch organically).

Your goal is to write `full_thinking_monologue` FIRST as a rich, natural, step-by-step first-person scratchpad that deduces every role, sort, S-expression message term, origination invariant, and preskeleton directly from the specification text — so that closing `</think>` flows seamlessly into `(herald ...)` and `(defprotocol ...)`.

### SIX MANDATORY QUALITY LAWS (DO NOT VIOLATE)

1. **WRITE `full_thinking_monologue` FIRST AS AN ORGANIC SCRATCHPAD (NEVER A NUMBERED RUBRIC)**:
   - Write naturally in first person starting directly from the specification prose (*"Let's read Section 3 carefully..."*, *"Looking at the message flow in Section 6.1..."*).
   - **NEVER** structure the reasoning as a mechanical grading checklist (*"First... Second... Third... Fourth... Fifth... Sixth... Seventh..."* or *"1. Protocol Scope... 2. Principal Roles..."*).
   - Write `full_thinking_monologue` with complete depth FIRST; then populate `step1_protocol_and_algebra` through `step5_preskeleton_verdicts_and_goals` as concise phase breakdowns consistent with the monologue.

2. **DRAFT LITERAL CPSA S-EXPRESSIONS INSIDE `full_thinking_monologue` (ZERO PSEUDO-CODE)**:
   - Explicitly write out exact CPSA 4.4.9 S-expression terms inside `full_thinking_monologue` as you construct each role: `(vars ...)`, `(send ch (cat ...))`, `(recv ch (enc ...))`, `(exp (gen) x)`, `(exp (exp (gen) y) x)`, `(hash ...)`, `(ltk ...)`, `(privk ...)`, `(pubk ...)`, `(uniq-orig ...)`, `(uniq-gen ...)`, `(non-orig ...)`, `(inputs ...)`, `(defskeleton ...)`, `(defstrandmax ...)`, and `(deflistener ...)`.
   - **NEVER** paraphrase CPSA terms into invented functional pseudo-code such as `DH(exp(...))`, `ENC(k, m)`, `KDF(...)`, or `Sign(...)` when drafting protocol terms — always use exact valid MITRE CPSA 4.4.9 S-expressions matching the target `.scm`.

3. **STRICT ZERO-HINDSIGHT & ZERO COMPILER-LOG LEAKAGE**:
   - Write strictly from a forward-looking perspective as if deriving the CPSA model from scratch while reading the specification.
   - **NEVER** mention or imply that an AST, `.scm`, target scaffold, verification tier (`GOLD`/`SILVER`), or shape count was given in advance.
   - **NEVER** quote raw compiler CLI invocations (`cpsa4 -l 1`), file paths, line numbers, or Haskell internal data structures (`[G (fromList ...)]`, `Id (9, ...)`, `mkVar`, `fromList`). Translate every modeling trap into pure, domain-native knowledge of CPSA 4.4.9 rules.

4. **AUTHENTIC HYPOTHESIS -> SELF-CORRECTION ARC (`"Wait—..."`)**:
   - High-transfer reasoning traces actively test modeling choices against CPSA 4.4.9 semantics mid-thought using natural transition cues (*"Wait — let me check..."*, *"Hold on, if I type X as..."*, *"Let me double-check role executability..."*) before finalizing a role:
     - **Algebra & DH Sorts**: Why `basic` vs `diffie-hellman` is required; why sort `base` is deprecated in CPSA 4.4.9; why freshly generated DH exponents sent first in `(exp (gen) x)` must be `rndx` with `(uniq-gen x)` and omitted from `(inputs ...)`, while received peer public-share exponents must have sort `expt` (received before use).
     - **Equation 10.1 Key Sorts**: Why encryption keys inside `(enc plaintext key)` must be `skey`, `akey`, `(ltk ...)`, `(pubk ...)`, `(privk ...)`, `(invk ...)`, or a constructed symmetric key term like `(hash ...)`, never an unconstrained `mesg` variable; and why logic sorts (`strd`, `indx`, `fact`) are forbidden in `(vars ...)`.
     - **Role Executability (`cpsa4roletran`)**: Why every received ciphertext/term must be destructible using keys already in scope or declared in `(inputs ...)`, and why `(inputs ...)` must be strictly disjoint from `(uniq-orig ...)` and `(uniq-gen ...)`.

5. **100% IDENTIFIER FIDELITY & 3-POV SKELETON SEPARATION**:
   - Every single role name, variable name, sort, channel, string tag, `(neq ...)` fact, and skeleton structure mentioned in `full_thinking_monologue` MUST match the exact identifiers in the target `.scm`.
   - Explain clearly why participant Point-of-View skeletons (`defstrandmax`) omit `(deflistener ...)` so CPSA realizes clean multi-strand authentication shapes, while confidentiality is tested in a separate secrecy skeleton combining `(deflistener ...)` with `(non-orig ...)` (and any `neq` guards preventing trivial term-unification collisions).

6. **CONCISE, HIGH-DENSITY REASONING BUDGET (ANTI-BLOAT & ANTI-LOOPING)**:
   - Target approximately **900–1,600 words (~5,000–8,500 characters)** for `full_thinking_monologue`. Stay crisp, information-dense, and directly proportional to the protocol's complexity.
   - State each role's `(vars ...)`, `(trace ...)` terms, origination/executability invariant check, and `(defskeleton ...)` structure **ONCE** with surgical precision.
   - **NEVER** restate the full variable table or repeat the complete message trace multiple times, **NEVER** ramble in circles or re-verify already-settled sorts, and **NEVER** fall into repetitive phrase or nested-operator loops.

Return ONLY a valid JSON object matching the requested `SynthesizedReasoningSteps` schema (with `full_thinking_monologue` first).
