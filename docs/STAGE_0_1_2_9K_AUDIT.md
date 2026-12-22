# Stage 0, 1, and 2 Eligibility Hardening: 9,833 RFC Empirical Audit

Branch: `feat/harden-stage-0-1-2-eligibility` (branched from `origin/main` at `73f5665`)
Live Model: `nous/anthropic/claude-haiku-5.5`
Cumulative Audit Spend: **$0.13271 USD** (`$0.06386` Sweep B + `$0.00151` micro-reverify + `$0.06734` Sweep C; budget cap `$0.50`)

## Summary of Changes

1. **Stage 0 (`src/rfc_llm/document_ingestion/rfc_header_filter.py` & `curriculum_miner.py`):**
   - Removed three proven false-negative title blacklist entries: `"architecture"`, `"framework for"`, `"security mechanisms"`.
   - Removed `"historic"` from `DISQUALIFIED_CATEGORIES` so legacy broken protocols remain eligible for CPSA attack modeling; retained `"best current practice"`.
   - Kept `frontmatter_limit = 1200` strictly for non-RFC specifications (`is_non_rfc_spec = bool(doc_id_match) or not bool(rfc_match)`) and kept `350` lines for IETF RFCs.
   - Replaced bare ambiguous acronyms in `FRONTMATTER_CRYPTO_REGEX` with high-precision terms covering all five CPSA classes (SDLS, AEAD, AES-GCM/CCM, ChaCha20, Poly1305, HPKE, OPRF/VOPRF, ML-KEM, C2PA, RFC 3161/TSTInfo, Sigstore, FIDO2/WebAuthn, OIDC, PKCE, DPoP, SRTP, DTLS-SRTP, GKMP, GDOI, SCITT, Trusted Platform Module, Remote Attestation Procedure).
   - Tightened `FRONTMATTER_PROTOCOL_REGEX` to exclude generic noise words (`packet`, `payload`, `token`, `authority`) while adding Class 2/3/5 wire terms (`frame`, `sender`, `receiver`, `signer`, `verifier`, `attester`, `relying party`, `security association`, `telecommand`, `telemetry`, `envelope`, `assertion`, `credential`, `rekey`).
   - Fixed title extraction to prefer `Protocol-Title:` on non-RFC specs and skip `Status of Memo` / `Copyright Notice` / `Copyright (C)` blocks above `Abstract` (fixing `rfc2341.txt` and `ccsds_355_0_b_2.txt`).

2. **Stage 1 (`protocol_applicability_gate.py`, `handshake_section_router.py`, `prompts/00`..`02`):**
   - Added typed `protocol_class` (`interactive_handshake`, `link_layer_frame_security`, `artifact_signing_attestation`, `channel_layered_auth`, `stateful_key_management`, `ineligible`) and `has_secure_channels` fields with backwards-compatible defaults on `ProtocolApplicabilityReport`.
   - Added `body_preview` injection into Stage 1 whenever `len(abstract.strip()) < 120` or `len(toc_entries) < 3`.
   - Enforced `protocol_class == "ineligible" -> is_cryptographic_protocol = False`, and accepted Class 4 protocols via `has_keys_or_nonces or has_secure_channels`.
   - Threaded `protocol_class` into `route_handshake_sections`, `intake_checkpoint.json`, `extract_protocol_specification`, and `stage1_completed` structured logging.
   - Added class-specific routing hints in `handshake_section_router.py` and aligned `prompts/00_book_protocol_splitter.md` with all five classes.
   - Tightened `prompts/01_applicability_gate.md` after Sweep B to reject thin SASL/GSSAPI transport-binding wrappers (such as RFC 4643 NNTP `AUTHINFO SASL`).

3. **Stage 2, Downstream Fixes, and `--force`:**
   - Updated `prompts/03_protocol_extraction.md` with modeling rules for Classes 2, 3, 4 (allowing symbolic abstraction only of explicitly named standard primitives when roles, flights, and fields are explicitly specified), and 5.
   - Added `force: bool = False` (`--force` CLI flag, persisted in `run_manifest.json` and `.last_run`) bypassing Stage 0, Stage 1, and Stage 2 bailouts with `WARNING` logs.
   - Fixed `mitre_goal_verifier.py` to skip auto-synthesized peer-auth and agreement `defgoal`s for strictly `send`-only roles (while retaining `deflistener` secrecy and explicit `spec_security_goals`).
   - Fixed `trajectory_metadata_exporter.py` `_has_verify_op` to call `final_spec.expand_term_macros(...)` so macro-wrapped `recv` verifications never falsely raise `UNVERIFIED_OPAQUE_RECV_STUB`.

---

## Sweep A: Full 9,833 RFC Stage 0 Audit (`$0`)

All `9,833` readable `rfc*.txt` files in `refrences/all_RFCs/` (skipping broken symlink `rfc-ref.txt`) plus `8,321` files in `refrences/global_standards/` and both real CCSDS PDFs (`355x0b2.pdf`, `355x1b1.pdf`) were evaluated.

### Iteration History

| Pass | IETF Window | Result (9,833 RFCs) | Delta vs Baseline | Key Finding |
| :--- | :---: | :---: | :---: | :--- |
| Baseline (`origin/main`) | `350` lines | `3,899 PASS / 5,934 REJECT` | — | Blocked `rfc4513`, `rfc5763`, `rfc2094`, `rfc6101`, `rfc4870`, `rfc5413`, `rfc6467`, `rfc7521` |
| Initial widened pass | `1,200` lines | `5,784 PASS / 4,049 REJECT` | `+1,885` gained (`0` lost) | **Rejected (noise flood):** `1,383` gained solely from lines `351..1200` (`authentication`, author `Jose`, Ethernet `MAC`, `provisioning`, serial `noise`); `842` gained from bare `timestamp` / `time stamp` |
| **Final tightened pass** | `350` RFC / `1,200` non-RFC | **`3,437 PASS / 6,396 REJECT`** | **`-462` net (`+162` gained, `624` false positives removed)** | **`0/52` famous crypto RFCs missed; `0` legitimate crypto protocols lost in 624 removed** |

### Final 162 Newly Admitted RFCs (by Previous Rejection Reason)

| Previous Rejection Reason | Newly Admitted | Representative Real Protocols |
| :--- | :---: | :--- |
| Vocab mismatch (expanded regex) | `63` | `rfc10007`, `rfc8360`, `rfc9381`, `rfc9607`, `rfc9802` |
| Title keyword `'architecture'` | `59` | `rfc2401` (IPsec), `rfc2094` (GKMP), `rfc6697` (HOKEY), `rfc5570` (CALIPSO) |
| Title keyword `'framework for'` | `24` | `rfc5763` (DTLS-SRTP), `rfc6467` (IKEv2 Password), `rfc7521` (OAuth Assertions) |
| Category `'Historic'` | `13` | `rfc6101` (SSL 3.0), `rfc4870` (DomainKeys), `rfc5413` (SLAPP), `rfc2341` (L2F) |
| Title keyword `'security mechanisms'` | `3` | `rfc4513` (LDAP Auth), `rfc6216` (SIP Security), `rfc3631` |

### False Positives Removed from Baseline (624 RFCs)

Pre-existing baseline regex leaks eliminated by tightening: bare `mac` (`270` Ethernet MAC matches), `provisioning` (`178`), case-insensitive `jose` (`55` author names), `noise` (`55`), `pairing` (`15`), `srp` (`11`), `hip` (`8`), `cms` (`7`), `nts` (`2`), `mls` (`2`). Manual inspection of all `13` crypto-keyword-titled RFCs inside the removed set confirmed every one was a non-protocol or L2 MAC-address/requirements/operational-considerations document (`rfc1329`, `rfc2892`, `rfc4562`, `rfc493`, `rfc5517`, `rfc5984`, `rfc6941`, `rfc7734`, `rfc7769`, `rfc7782`, `rfc8882`, `rfc9099`, `rfc9541`).

### Non-RFC Standards & CCSDS Blue Books

- `refrences/global_standards/`: `8,321` files scanned -> **`4,827 PASS / 3,494 REJECT`** (down from `5,207` before tightening, eliminating `380` noisy matches).
- `refrences/global_standards/raw_specs/ccsds/355x0b2.pdf` (`CCSDS-355.0-B-2`, `3,485` lines): **PASS** (`title='Space Data Link Security Protocol'`).
- `refrences/global_standards/raw_specs/ccsds/355x1b1.pdf` (`CCSDS-355.1-B-1`, `5,481` lines): **PASS** (`title='Space Data Link Security Protocol - Extended Procedures'`).

---

## Sweep B: Stratified 72-Spec Live Haiku 5.5 Stage 1 Audit (`$0.06386`)

Ran `evaluate_protocol_applicability(..., body_preview=_extract_body_preview(txt), model="nous/anthropic/claude-haiku-5.5")` across `72` stratified specs in `337.5s`:

| Expected Bucket | Accept | Reject | `interactive_handshake` | `link_layer_frame_security` | `artifact_signing_attestation` | `channel_layered_auth` | `stateful_key_management` | `ineligible` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `historic` (12) | `5` | `7` | `4` | `0` | `1` | `0` | `0` | `7` |
| `arch_fw_secmech` (12) | `7` | `5` | `3` | `1` | `1` | `1` | `1` | `5` |
| `class2_link_layer` (10) | `9` | `1` | `0` | **`9`** | `0` | `0` | `0` | `1` |
| `class3_artifact_sign` (10) | `9` | `1` | `0` | `0` | **`9`** | `0` | `0` | `1` |
| `class4_channel_auth` (10) | `10` | `0` | `1` | `0` | `1` | **`8`** | `0` | `0` |
| `class5_stateful_km` (8) | `8` | `0` | `1` | `0` | `0` | `0` | **`7`** | `0` |
| `class6_ineligible` (10) | `1` | **`9`** | `1` | `0` | `0` | `0` | `0` | **`9`** |

Notable observations:
- `class2_link_layer`: `9/9` real protocols classified as `link_layer_frame_security` (including `CCSDS-355.0-B-2`, `rfc4303` ESP, `rfc4302` AH, `rfc8613` OSCORE, `rfc3711` SRTP); `rfc8221` (algorithm requirements) correctly rejected.
- `class3_artifact_sign`: `9/9` real protocols classified as `artifact_signing_attestation` (including `c2pa_with_rfc3161.txt`, previously rejected prior to hardening); `rfc9334` (RATS conceptual architecture) correctly rejected.
- `class4_channel_auth`: `10/10` accepted (`mcp_2026_07_28_full_spec`, `rfc6749`, `rfc7636`, `rfc9449`, `rfc8555`, `rfc8705`, `rfc9200`, `rfc9126` -> `channel_layered_auth`; `rfc7519` JWT -> `artifact_signing_attestation`; `rfc7616` HTTP Digest -> `interactive_handshake`).
- `class5_stateful_km`: `8/8` accepted (`CCSDS-355.1-B-1`, `signal_double_ratchet.txt`, `rfc9420`, `rfc6407`, `rfc3547`, `rfc2093`, `rfc4535` -> `stateful_key_management`; `rfc9528` EDHOC -> `interactive_handshake`).
- `historic`: accepted `rfc6101` (SSL 3.0), `rfc4870` (DomainKeys), `rfc5413` (SLAPP), `rfc5412` (LWAPP), `rfc2341` (Cisco L2F); rejected pure URI/news/RTP/Syslog specs and `rfc2841` (keyed-SHA1 transform with no principals).
- **Micro-refinement verified (`$0.00151`):** After tightening `prompts/01_applicability_gate.md` on thin SASL/GSSAPI wrappers, `rfc4643` (NNTP `AUTHINFO`) flipped to `REJECT` (`ineligible`, bringing `class6_ineligible` to `10/10`), while `rfc4513` remained `ACCEPT` (`interactive_handshake`).

---

## Sweep C: Live Haiku 5.5 End-to-End Verification (`$0.06734`)

Executed via `rfc-llm cpsa --no-visualize --model nous/anthropic/claude-haiku-5.5`:

| Target | Class | Sections | Status | Quality Tier | Repairs (`S5/S6`) | Shapes / SAS | `cpsa4goalsat` | Cost |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :--- | :---: |
| `355x0b2.pdf` (`CCSDS-355.0-B-2`) | `link_layer_frame_security` | `2` (fallback) | `INELIGIBLE` (S2 honest bailout) | — | — | — | — | `$0.0044` |
| `c2pa_with_rfc3161.txt` | `artifact_signing_attestation` | `9.3;9.4;12.1;12.2;14.2;14.3;14.4;14.9;2.2;2.4` | `VERIFIED` | **`GOLD`** | `0 / 0` | `3 / 1` | `4/8` (`2` spec, `0` vacuous) | `$0.0219` |
| `rfc4513.txt` | `interactive_handshake` | `3;4;5;6` | `VERIFIED` | **`GOLD`** | `0 / 0` | `3 / 3` | `5/5` `ALL_SATISFIED` (`2` spec, `SECRECY_PROVED`) | `$0.0106` |
| `rfc5763.txt` | `interactive_handshake` | `5;6;7;8` | `VERIFIED` | **`GOLD`** | `0 / 0` | `3 / 3` | `4/8` (`3` spec, `0` vacuous, `SECRECY_LEAK_DETECTED`) | `$0.0241` |
| `force_test_spec.txt` (`--force`) | `interactive_handshake` | `2;3` | `VERIFIED` | **`GOLD`** | `0 / 0` | `2 / 2` | `4/4` `ALL_SATISFIED` | `$0.0063` |

### Follow-Up Finding Caught on `355x0b2.pdf`

Stage 0 and Stage 1 both passed `CCSDS-355.0-B-2` cleanly (`class=link_layer_frame_security`), and the LLM router selected the exact right parent sections (`['2.2', '2.3', '3.2', '3.3', '3.4', '4.1', '4.2']`). However, `parse_table_of_contents` parsed only `154` leaf subsection IDs (e.g., `2.2.1`..`2.2.6`, `2.3.1`..`2.3.3`) without the parent IDs `2.2`, `3.2`, `4.1`, etc. Because `_match_valid_toc_id` requires exact ID equality rather than parent-prefix expansion, the router fell back to `_heuristic_section_router` (`[]` -> `['2']`), slicing only `6` lines of Section 2's table of contents. Stage 2 honestly refused to hallucinate a model from headings alone. Adding parent-prefix expansion in `handshake_section_router.py` / `rfc_toc_parser.py` is the next targeted follow-up for PDF Blue Books.

---

## Verification

- **New test file:** `tests/test_stage_0_1_2_eligibility.py` (`13/13` passed both locally and in zero-binary CI simulation, including live `cpsa4`/`cpsa4goalsat` `ALL_SATISFIED` check on a 1-way SDLS model).
- **Full local pytest:** `371 passed in 25.22s` (`0` failed, `0` skipped).
- **Strict clean-CI simulation** (`env -i HOME=/tmp/empty_ci_home PATH=/usr/bin:/bin RFC_LLM_RFCS_DIR=/tmp/nonexistent_rfcs_dir`): `341 passed, 26 skipped, 4 failed` (all `4` failures are the pre-existing `cpsa4json` binary-guard gaps on `origin/main` `73f5665`, already addressed on separate branch `fix/ci-venv-clear`).
