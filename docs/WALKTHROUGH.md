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
