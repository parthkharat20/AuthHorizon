# AuthHorizon Security Architecture Walkthrough (Interview Reference)

This document explains each module, how the pieces fit together, what vulnerabilities existed in the unhardened baseline (`v0-hackathon`), and what each overhaul phase changes. Keep every explanation grounded in actual implemented code and observed logs in `results/`.

---

## Phase 0: Baseline Snapshot & Hygiene (Tag `v0-hackathon`)

### What Changed in Phase 0
1. **Baseline Preserved:** Tagged commit `500afad` as `v0-hackathon` before touching any code or documentation. `evidence/paypal-sandbox-run.json` (real Nov 10 sandbox runs) remains untouched.
2. **Noise & Dead Code Removed:** Deleted `DESIGN.md` (unrelated design prompt), `backend/ai_parser.py` (dead duplicate Claude parser missing grounding/Unicode safety checks), `apimatic.yaml` & `apimatic-meta.json` (hackathon SDK bounty configs with zero code callers), and stale hackathon sprint docs (`AUTHORIZON_SPEC.md`, `TECHNICAL_IMPLEMENTATION_STATUS.md`, `docs/EXTERNAL_REVIEW_PROMPT.md`). Replaced `README.md` with an honest baseline status overview.
3. **Time-Rot & Process Safety Fixed:**
   * Added `backend/clock.py` (`get_utc_now()`, `get_reference_date()`) and injected `reference_date` support into `backend/ai/validator.py`, `backend/ai/client.py`, `backend/models.py` (`ValidationInfo.context`), `backend/main.py` (`get_current_date` server dependency — never client-controlled), and `scripts/run_eval.py`.
   * Fixed `scripts/run_eval.py` so library calls return metrics cleanly instead of killing FastAPI's worker thread with `sys.exit(1)` inside `POST /api/eval/run`.
   * Added safe empty-string defaults in `backend/config.py` so importing settings without `.env` does not crash.
   * Pinned exact dependency versions in `backend/requirements.txt` (including `pytest`, `httpx`, `hypothesis`, and `cryptography`).
4. **Baseline Exploit Suite Built (`tests/exploits/test_baseline_exploits.py`):**
   * Executed inside a clean detached `git worktree` against `v0-hackathon` (`scripts/run_baseline_exploits.py`) with isolated SQLite DB and mounted temporary `frontend/dist`, saving raw structured proof to `results/baseline.json`.

### How Each Baseline Exploit Works (Plain-English Interview Guide)
* **E01 — Unauthenticated / Cross-Order Consent (`POST /api/consent/submit`):** In `v0`, `/api/consent/submit` takes an integer `order_id` (`1, 2, 3...`) with no authentication or capability token. Anyone guessing an `order_id` can void or swap another customer's hold.
* **E02 — Hardcoded Identity (`"BUYER-PORTAL-VERIFIED"`):** Because no caller authentication runs, `backend/main.py` writes `buyer_id="BUYER-PORTAL-VERIFIED"` into SQLite and into the canonical audit log for unauthenticated callers.
* **E03 — Cryptographic Algorithm Downgrade:** `backend/evidence.py:verify_consent_chain` checks `if c.consent_hash not in (recomputed_sha256, recomputed_hmac)`. Anyone without the server HMAC key can compute plain unkeyed SHA-256 on forged text and verification returns `(True, None)`.
* **E04 — Blank/Null Field Bypass:** `verify_consent_chain` skips hash checks when `canonical_payload` is empty/`None`, skips linkage checks when `prev_hash` is empty/`None`, and never checks whether record `0` links to `GENESIS_HASH`.
* **E05 — Database Column Mutation Skew:** `verify_consent_chain` only verifies the string in `c.canonical_payload` against `c.consent_hash` without parsing it and comparing it to ORM columns (`choice`, `displayed_text`, `locale`, `swapped_sku`, `swapped_amount`). A DB modifier can flip `WAIT` to `CANCEL` or change amounts without changing the hash.
* **E06 — Reconciler Ignores Remaining Balance:** `PaymentReconciler.reconcile_authorization(auth_id, expected_status, expected_remaining)` only inspects `status`, ignoring `expected_remaining`. Furthermore, real PayPal `GET /v2/payments/authorizations/{id}` does not return `remaining_amount` at all (`MockPayPalGateway` invented that field).
* **E07 — Fail-Open Payment Commits & Arbitrary Swap Fallback:** When a ghost capture fails reconciliation (`reconciler_verified=False`), `/api/orders/{id}/ship-partial` still marks items `SHIPPED` and commits `PARTIALLY_CAPTURED`. On `SWAP`, `/api/consent/submit` updates `order.status = COMPLETED` *before* calling `reconcile_capture`, ignores its return value, logs `reconciler_status="VERIFIED"` regardless, and accepts unknown `swapped_sku` strings with a hardcoded `$28.00` cap fallback.
* **E08 — Illegal State Transitions:** There is no finite-state guard preventing a `VOIDED` or `COMPLETED` order from calling `/authorize` again (resetting `held_amount = total_amount`) or accepting a new `WAIT` consent entry after cancellation.
* **E09 — IEEE-754 Float Drift & Cent Tolerance Slop:** Storing money as binary `Float` and checking `abs(live - expected) > 0.01` lets a 1-cent mismatch pass at `$10.01` vs `$10.00` (`abs(10.01 - 10.00) == 0.009999999999999787 <= 0.01`) and causes fractional-cent item sums (`3 * 0.335`) to disagree between `total_amount` (`round(1.005, 2) = 1.00`) and individual line captures.
* **E10 — SPA Path Traversal:** When `frontend/dist` is built and mounted, `serve_frontend_spa` joins `full_path` directly via `os.path.join(FRONTEND_DIST, full_path)`. Encoded two-level traversal (`GET /%2e%2e/%2e%2e/README.md`) escapes `frontend/dist/` over HTTP and leaks arbitrary workspace files with HTTP `200`.

### How to Re-Run Phase 0 Checks
```bash
# 1. Core unit & integration suite (all green after time-rot fix)
.venv/bin/pytest -v

# 2. Baseline exploit suite against untouched v0-hackathon worktree
.venv/bin/python scripts/run_baseline_exploits.py --ref v0-hackathon --output results/baseline.json
```

### What Could Still Go Wrong Right Now (Before Phase 2/3)
* `main` currently shares **all** the protocol, authorization, reconciliation, and hash-chain vulnerabilities E01–E10 demonstrated on `v0-hackathon`; Phase 0 only stabilized tooling, removed noise, and proved the baseline exploits reproducibly.

---

## Day 1 (2 Dec 2026): Locked Direction (`Split-Link`), Formal Spec & Toolchain

### What Changed on Day 1
1. **Locked External Research Scope (`docs/BRAINSTORM.md`):** Chose **`Split-Link`** — formal verification and protocol conformance for deferred split-capture commerce under the contradiction between `PSD2 RTS Art. 5` Dynamic Linking, `FTC 16 CFR Part 435`, and PayPal REST v2 (`29`-day hold, `/reauthorize` handle rotation, omitted `remaining_amount` in `evidence/paypal-sandbox-run.json`).
2. **Formal Specification (`docs/PROTOCOL_SPEC.md`):** Specified 4 principals (`Buyer`, `Merchant`, `Payment Provider`, `Dolev-Yao Network Adversary`, plus quarantined untrusted AI parser), minor-unit Merkle cart root `H_cart`, monotonic `/reauthorize` chain `h_r`, two-tier FTC delay deadlines (`<=30d` opt-out vs. `>30d`/round-2 express opt-in), bilateral `STH_k` buyer witness checkpoints, split-phase `GatewayIntent` locking, and properties `P1–P5`.
3. **Formal Toolchain Installed & Verified:**
   * Pinned `z3-solver==5.4.1.0` in `backend/requirements.txt` (`Z3: 5.4.1` verified).
   * Installed native `tamarin-prover 1.12.0` + `maude 3.5.1` (`arm64_tahoe` Homebrew tap) and verified `tamarin-prover --prove formal/sanity_tamarin.spthy` (`2` lemmas verified in `0.10s`).
4. **Initial Spec Flaw Caught by Bounded Z3 Checking (`formal/z3_protocol_check.py`):**
   * An initial unguarded draft of `Split-Link` passed `P4` and `P5` (`unsat`) yet failed `P1`, `P2`, and `P3` (`sat`) in Z3 because a merchant could legally dispatch `ACT_NOTICE` or `ACT_REAUTH` **after** item 2 had already settled (`delay_round` incremented post-capture).
   * Adding explicit terminal-item state guards (`not settled[t]` on notice/consent) and capture-time snapshot invariants fixed the specification cleanly: across `STEPS=6`, all 5 properties (`P1–P5`) report `sat` (counterexamples found in `<35 ms`) on `Baseline-CaaS` and `unsat` (exhaustive bounded guarantee in `<=28 ms`) on `Split-Link`.

### How to Run Day 1 Formal Checks
```bash
# 1. Native Tamarin sanity proof
tamarin-prover --prove formal/sanity_tamarin.spthy

# 2. Z3 sanity & bounded protocol comparison (Baseline-CaaS vs Split-Link)
.venv/bin/python formal/sanity_z3.py
.venv/bin/python formal/z3_protocol_check.py
```

### What Could Still Go Wrong Next
* Bounded `Z3` (`STEPS=6`) proves safety only up to 6 transitions; full Dolev-Yao symbolic verification in Tamarin (`.spthy` rules for `Baseline-CaaS` vs `Split-Link` on Day 2–3) is still pending.
* Production FastAPI code (`backend/`) still reflects `v0-hackathon` vulnerability behavior until Days 4–5 implementation.

---

## Day 2–3 (CHECKPOINT 2): Tamarin Dolev-Yao Verification & Spec Refinement

### What Changed on Day 2–3
1. **Unbounded Symbolic Baseline Model (`formal/naive_split_capture.spthy`):** Modeled standard Commerce-as-a-Service (`CaaS`) split-capture in **Tamarin Prover 1.12.0** (`1.16s` analysis time, `wellformedness_passed=true`). Tamarin proves normal execution (`exec_baseline_capture`, `8` steps) and automatically finds concrete counterexample traces violating `P1` (`7` steps), `P2` (`16` steps), `P3` (`5` steps), and `P4` (`6` steps).
2. **Hardened `Split-Link` Symbolic Model (`formal/split_link.spthy`):** Modeled buyer-signed Merkle cart commitments (`AuthCommit`), single-use Epoch-0 `/reauthorize` chaining (`h_reauth1 = h(<'REAUTH', h_reauth0, auth0, ~auth1>)`), explicit Tier-1 (`<=30d` opt-out) vs. Tier-2 (`>30d`/Round-2 mandatory opt-in) state branches, and counter-signed buyer witness checkpoints (`STH_k`) verified by `Arbitrate_Dispute`.
3. **Real Protocol Flaw & Modeling Challenge Discovered During Verification:**
   * **Specification bug (PKI role-key confusion):** Our initial Tamarin model used a single shared `!Ltk($Agent, ~sk)` fact. Tamarin falsified `P1_delegated_dynamic_linking` and `P3_ftc_tier2_optin_required` in `16` steps via `Reveal_Merchant_Key($M)` because the adversary could instantiate buyer and merchant as the same principal (`$B = $M`). Separating registration into disjoint `Register_Buyer_Key` and `Register_Merchant_Key` domains—and adding an explicit $pk_B \neq pk_M$ check to [`docs/PROTOCOL_SPEC.md`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/docs/PROTOCOL_SPEC.md#L52)—eliminates this attack across all traces.
   * **Proof convergence optimization:** Replacing cyclic linear `PSP_ActiveAuth` backward self-loops with persistent `!AuthHandle` facts plus a linear single-use `AuthEpoch0_Open` token and `RetiredAuthCannotBeUsed` temporal restriction eliminated chain-constraint explosion and brought full proof runtime to `16.85s`.
4. **Archived Formal Verification Report & Tests:**
   * Built [`scripts/run_formal_checks.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/scripts/run_formal_checks.py) and archived combined Tamarin + Z3 evidence in [`results/formal_verification.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/results/formal_verification.json).
   * Added regression suite [`tests/formal/test_formal_models.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/tests/formal/test_formal_models.py) (integrated via `pytest.ini` alongside `backend/tests`).

### Verified Formal Verification Results (`results/formal_verification.json`)
* **Tamarin (`naive_split_capture.spthy`, `1.16s`):** `exec_baseline_capture (exists-trace): verified (8 steps)`; `P1 (7 steps)`, `P2 (16 steps)`, `P3 (5 steps)`, `P4 (6 steps)` all `falsified`.
* **Tamarin (`split_link.spthy`, `16.85s`):**
  * Reachability (`exists-trace`): `exec_honest_swap_after_reauth` (`25` steps), `exec_honest_tier1_optout` (`9` steps), `exec_honest_dispute_arbitration` (`13` steps) — all `verified`.
  * Safety & Non-Equivocation (`all-traces` under `Reveal_Merchant_Key`): `P1_delegated_dynamic_linking` (`111` steps), `P2_reauth_exclusivity` (`11` steps), `P3_ftc_tier2_optin_required` (`77` steps), `P4_bilateral_non_equivocation` (`12` steps) — all `verified`.
* **Z3 Bounded SMT (`STEPS=6`):** `Baseline-CaaS` produces `5/5 sat` counterexamples (`15.98–45.43 ms`); `Split-Link` proves `5/5 unsat` (`23.45–25.63 ms`).

### How to Run Day 2–3 Formal Checks
```bash
# 1. Reproduce full Tamarin + Z3 formal verification JSON report
.venv/bin/python scripts/run_formal_checks.py --output results/formal_verification.json

# 2. Run fast regression tests (Z3 full + Tamarin sanity proofs & theory wellformedness)
.venv/bin/pytest tests/formal/ -q
```

### What Could Still Go Wrong (Pre-Implementation Limitations)
* Symbolic Tamarin proofs assume ideal Dolev-Yao cryptography (no hash collisions or signature bugs), one active delayed SKU per symbolic trace, and single `/reauthorize` hop (`E0 -> E1`), while `Z3` proves state transitions up to `STEPS=6`.
* The runnable FastAPI/SQLite codebase (`backend/`) still matches `v0-hackathon` behavior until Days 4–5 implement Ed25519 receipts, integer-cents SQLite schema, `GatewayIntent` phase-locking, and offline dispute arbitration.

---

## Day 4–5 (CHECKPOINT 3): `Split-Link` Crypto, Minor-Unit Ledger & Runtime Hardening

### What Changed Across Days 4–5
1. **Protocol Cryptographic & State Core (`backend/protocol/`):**
   * [`money.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/protocol/money.py): Integer minor-unit (`cents`) algebra rejecting sub-cent floats (`0.335`), non-finite values, or negative conservation skew (`captured_cents + held_cents + voided_cents == total_cents`).
   * [`merkle.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/protocol/merkle.py): Domain-separated `SPLITLINK_LEAF_V1` / `SPLITLINK_NODE_V1` SHA-256 Cart Merkle tree (`CartMerkleTree`) with deterministic leaf ordering and inclusion proof verification.
   * [`receipts.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/protocol/receipts.py): Ed25519 identities and domain-separated signatures (`SPLITLINK_INIT_V1`, `SPLITLINK_REAUTH_V1`, `SPLITLINK_NOTICE_V1`, `SPLITLINK_CONSENT_V1`, `SPLITLINK_CHAIN_V1`, `SPLITLINK_STH_V1`), enforcing the Tamarin-discovered $pk_B \neq pk_M$ key-domain invariant.
   * [`state_machine.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/protocol/state_machine.py): Acyclic order transition guard, terminal-item (`SHIPPED`/`CANCELLED`) notice guard, server-authoritative swap catalog (`SKU-SWAP-01` = `2500c`, `SKU-SWAP-02` = `2800c`), and FTC `16 CFR Part 435` Tier-1 (`round=1`, definite, `1..30d`) vs. Tier-2 (`round>=2`, indefinite, or `>30d`) classifier.
   * [`arbitrator.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/protocol/arbitrator.py): Zero-trust offline `verify_dispute_bundle` validating Merkle cart roots, monetary conservation, reauthorization hash lineage, FTC opt-in rules, Ed25519 signatures, and bilateral `STH_k` tail-truncation/equivocation checks.
2. **SQLite Minor-Unit Schema & Trace-Calibrated Gateway (`backend/models.py`, `backend/database.py`, `backend/gateway/*`, `backend/reconciler.py`):**
   * Replaced `FLOAT` monetary columns in SQLite with integer `*_cents` columns (`total_cents`, `captured_cents`, `held_cents`, `voided_cents`, `unit_cents`, `line_cents`, `swapped_cents`, `amount_cents`) plus SQLAlchemy `hybrid_property` UI views and added `ReauthEpochModel`, `ConsentCapabilityModel`, and `GatewayIntentModel`.
   * Calibrated [`mock_gateway.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/gateway/mock_gateway.py) to omit synthetic `remaining_amount` in `get_authorization` (matching [`evidence/paypal-sandbox-run.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/evidence/paypal-sandbox-run.json)), added `/reauthorize` handle rotation monotonically retiring prior handles, and updated [`reconciler.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/reconciler.py) to reconcile exact `0`-cent integer `gross - SUM(captures)` bounds.
3. **Split-Phase Concurrency Isolation & Endpoint Hardening (`backend/gateway/intent_runner.py`, `backend/main.py`):**
   * Implemented `SplitPhaseCoordinator`: **Phase A** (`BEGIN IMMEDIATE` reservation + single-use capability consumption), **Phase B** (gateway RPC + fail-closed reconciler with no DB write lock held; timeouts transition intent to `UNKNOWN`), and **Phase C** (short `BEGIN IMMEDIATE` monetary commit + signed buyer `STH_k` checkpoint return).
   * Added `POST /api/orders/{id}/reauthorize`, `POST /api/orders/{id}/consent-challenge`, `POST /api/orders/{id}/commit-auth`, `POST /api/orders/{id}/evaluate-deadline` (FTC Tier-2 auto-void), `POST /api/orders/{id}/recover-intents`, and `Path.is_relative_to` SPA containment (`CWE-22`).

### Verified Defense & Regression Results
* **Baseline Exploit Matrix vs. `Split-Link` ([`results/split_link_exploits.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/results/split_link_exploits.json), `HEAD` commit `f362b4f`):** **`10/10 BLOCKED` (`0/10 EXPLOITED`, `0` errors)** — contrasted against `10/10 EXPLOITED` on frozen baseline tag `v0-hackathon` ([`results/baseline.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/results/baseline.json)).
* **Regression Suite ([`tests/protocol/`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/tests/protocol/), `backend/tests/`, `tests/formal/`):** `98 passed in 5.46s` (`to_cents`, Merkle inclusion, key-domain check, offline arbitrator tamper/truncation/equivocation, `/reauthorize` + SWAP reconciliation, timeout `UNKNOWN` recovery, FTC Tier-2 auto-void, SPA containment).

### How to Run Day 4–5 Verification
```bash
# 1. Run full unit + formal + runtime regression suite
.venv/bin/pytest -q

# 2. Verify all 10 baseline exploits E01-E10 fail cleanly against committed HEAD
.venv/bin/python scripts/run_baseline_exploits.py --ref HEAD --output results/split_link_exploits.json
```

### What Could Still Go Wrong Next (Before Days 6–7 Evaluation)
* The standalone zero-trust CLI arbitrator (`scripts/verify_dispute.py`), multi-thread `Barrier(2/4/8/16)` SQLite contention + RTT ablation benchmark (`split_phase` vs. `coarse_blocking`), and `300`-episode `Hypothesis RuleBasedStateMachine` model-to-code conformance bridge remain to be implemented and executed on Days 6–7.
* The React frontend UI (`frontend/`) has not yet been checked against the new `consent-challenge` + Ed25519 signature workflow.

---

## Day 6–7 (CHECKPOINT 4): Offline CLI Arbitrator, Concurrency Ablation & `Hypothesis` Conformance

### What Changed Across Days 6–7
1. **Zero-Trust Offline CLI Arbitrator ([`scripts/verify_dispute.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/scripts/verify_dispute.py)):**
   * Standalone CLI verifying merchant evidence bundles strictly from Ed25519 public keys and buyer-held `STH_k` checkpoints (`exit 0` valid, `exit 1` fraud/tamper/truncation/equivocation, `exit 2` I/O error) with zero database, FastAPI, or merchant-secret dependency. Tested via [`test_cli_arbitrator.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/tests/protocol/test_cli_arbitrator.py).
2. **Thread-Safe Gateway & Lock Instrumentation ([`intent_runner.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/gateway/intent_runner.py), [`mock_gateway.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/gateway/mock_gateway.py), [`main.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/main.py)):**
   * Added per-operation SQLite `BEGIN IMMEDIATE` hold telemetry (`lock_hold_samples_ms`), unified `coarse_blocking` single-transaction ablation mode, `Depends(get_coordinator)` dependency injection, `threading.RLock()` around in-memory gateway ledger maps, explicit `PARTIALLY_CAPTURED` implicit-capture guard, and `CREATED`-state `recover-intents` invariant handling caught during concurrent testing.
3. **Real Arbitrator Flaw Caught by `Hypothesis RuleBasedStateMachine` ([`arbitrator.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/protocol/arbitrator.py)):**
   * During stateful fuzzing, when Delay Notice `N2` (`delay_round=2`) superseded Delay Notice `N1` (`delay_round=1`) on the same line item prior to consent and the buyer signed `SWAP` referencing active notice `H(N2)`, `verify_dispute_bundle` initially rejected the valid bundle (`FTC_TIER2_MISSING_OPT_IN` on superseded `N1`).
   * Updated offline arbitration to evaluate the highest `delay_round` notice per `item_idx` (requiring explicit buyer opt-in on the active/latest superseded notice round) and added regression test `test_arbitrator_handles_superseded_multiround_notices` in [`test_protocol_core.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/tests/protocol/test_protocol_core.py).

### Empirical Results (`results/concurrency_crash_eval.json` & `results/conformance_pbt.json`)
* **Single-Order `Barrier(2/4/8/16)` Races (`8` scenarios, [`run_concurrency_eval.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/scripts/run_concurrency_eval.py)):** `succeeded_200 = 1` winner and `rejected_conflict = N - 1` across `double_ship_partial_race` and `single_use_capability_swap_race`, with `0` HTTP `5xx` errors and `0` conservation errors.
* **Lock Contention Ablation (`split_phase` vs. `coarse_blocking`):**
  * At `RTT=100ms, N=16`: `coarse_blocking` serialized (`wall=2347.78 ms`, `avg_lock_hold=107.68 ms`, `4.9x` slower) vs. `split_phase` (`wall=479.34 ms`, `avg_lock_hold=1.59 ms`).
  * At `RTT=200ms, N=16`: `coarse_blocking` (`wall=3577.87 ms`, `avg_lock_hold=206.22 ms`) vs. `split_phase` (`wall=429.01 ms`, `avg_lock_hold=1.70 ms`, **`8.34x` speedup**), with **`0` conservation errors** across every cell (`N=2,4,8,16`).
* **Crash & Fault Injection Matrix (`6/6` passed, `0` conservation errors):** `timeout_on_authorize`, `timeout_on_ship_partial` (returns `504`, blocks concurrent mutations `409` while `UNKNOWN`, recovers via `/recover-intents`), `timeout_on_reauthorize`, `timeout_on_consent_swap`, `ghost_capture_fail_closed` (`502`), and `idempotency_key_payload_conflict` (`409`).
* **`Hypothesis` Model-to-Code Conformance ([`results/conformance_pbt.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/results/conformance_pbt.json)):** `309` episodes completed in `51.08s` (`6,580` chaotic transitions across `9` rules including `686` rejected attacks and `2,936` continuous offline dispute arbitrations) with **`0` violations found**.

### How to Run Days 6–7 Evaluation
```bash
# 1. Offline CLI Arbitrator on exported bundle + buyer checkpoint
.venv/bin/python scripts/verify_dispute.py --bundle <bundle.json> --checkpoints <sth.json>

# 2. Reproduce multi-worker Barrier races, RTT lock ablation, & crash matrix
.venv/bin/python scripts/run_concurrency_eval.py --output results/concurrency_crash_eval.json

# 3. Reproduce full 300-episode x 25-step Hypothesis conformance verification
.venv/bin/python scripts/run_conformance_pbt.py --episodes 300 --steps 25 --output results/conformance_pbt.json
```

### What Could Still Go Wrong Next (Before Days 8–9 Audit & Freeze)
* Concurrency RTT ablation injects deterministic synthetic `time.sleep` delays into `MockPayPalGateway` inside local FastAPI worker threads (`TestClient`) rather than live sandbox TLS connections over WAN networks.
* Paper-style evaluation synthesis (`docs/REPORT.md`), final `README.md` update, and clean-room HEAD reproducibility audit (`v1-split-link-freeze`) remain for Days 8–9.

---

## Day 8–9 (`v1-split-link-freeze`): Final Technical Report, Audit & Artifact Freeze

### What Changed Across Days 8–9
1. **Paper-Style Technical Report ([`docs/REPORT.md`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/docs/REPORT.md)):** Synthesized threat model, PSD2 × FTC × PayPal REST v2 motivation, related-work positioning (`TODO-VERIFY` markings kept strictly where full bibliographic metadata wasn't directly checked), formal verification results, three real bugs uncovered during verification, `E01–E10` exploit comparison, concurrency RTT ablation, `Hypothesis` conformance telemetry, and explicit scope limitations.
2. **Project Entrypoint ([`README.md`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/README.md)):** Updated repository summary, verified results table, key file map, and reproducibility commands cleanly referencing `results/` and [`docs/REPORT.md`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/docs/REPORT.md).
3. **Final Clean-Room Verification & Freeze Tag (`v1-split-link-freeze`):** Re-verified zero banned wording across prose, zero modifications to [`evidence/paypal-sandbox-run.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/evidence/paypal-sandbox-run.json) and [`results/baseline.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/results/baseline.json), clean `104`-test pytest pass, clean `scripts/run_formal_checks.py` Tamarin + Z3 run, and pushed `main` + `v1-split-link-freeze` to `origin`.
