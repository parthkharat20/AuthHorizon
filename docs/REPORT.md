# `Split-Link`: Formal Verification and Conformance of Delegated Dynamic Linking for Deferred Split-Capture Commerce

**Author:** Parth Bhagwat Kharat (B.E. Computer Engineering, Savitribai Phule Pune University)  
**Target Code & Artifact Freeze:** `v1-split-link-freeze` (`main` branch, [`AuthHorizon`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon))  
**Scope Boundary:** Protocol, formal verification, and systems security study strictly isolated from `paygate-bench` (AI prompt-injection benchmark).

---

## Abstract

Modern split-shipment e-commerce creates a three-way structural mismatch across EU payment authentication mandates (`PSD2 RTS Article 5`), US deferred-shipping consumer protection rules (`FTC 16 CFR Part 435`), and real Payment Service Provider (`PSP`) APIs (`PayPal REST v2`). A buyer approves one coarse checkout authorization hold (e.g., `\$90.00`), after which an asynchronous merchant partially settles in-stock items (`\$60.00`), substitutes out-of-stock SKUs (`\$28.00`), rotates expiring authorization handles via `/reauthorize` (`auth_0` $\to$ `auth_1`), and enforces asymmetric delay deadlines (`\le 30` days initial definite delay opt-out vs. `> 30` days, indefinite, or secondary-round mandatory opt-in). Recorded live PayPal Sandbox traces ([`evidence/paypal-sandbox-run.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/evidence/paypal-sandbox-run.json)) confirm that the provider API returns gross authorization amount and coarse status without `remaining_amount`, SKU-level bindings, or buyer re-consent proofs.

Using symbolic Dolev-Yao verification (**Tamarin Prover 1.12.0**), bounded SMT checking (**Z3 5.4.1**), and a `10`-case executable baseline exploit suite against frozen prototype tag `v0-hackathon` ([`results/baseline.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/results/baseline.json)), we demonstrate how naive Commerce-as-a-Service (`CaaS`) flows fail across item-substitution integrity (`P1`), reauthorization lineage (`P2`), FTC Tier-2 opt-in compliance (`P3`), dispute log non-equivocation (`P4`), and monetary conservation (`P5`). We design and formally verify **`Split-Link`**, a counter-receipt protocol combining buyer-signed minor-unit Cart Merkle roots (`H_cart`), monotonic `/reauthorize` hash lineage (`h_r`), server-quorum minor-unit state machines, bilateral merchant/buyer `Ed25519` witness checkpoints (`STH_k`), and split-phase SQLite `BEGIN IMMEDIATE` reservation locks (`GatewayIntent`). Across archived runs, `Split-Link` proves all `4` safety lemmas (`111`, `11`, `77`, `12` steps) in Tamarin under post-checkout merchant key compromise, verifies `5/5 unsat` bounds in `Z3`, blocks `10/10` `v0` baseline exploits (`results/split_link_exploits.json`), maintains `0` conservation drift across `8` `Barrier(2/4/8/16)` race scenarios and `6` fault-injection crashes with `8.34x` multi-worker speedup over coarse blocking locks (`results/concurrency_crash_eval.json`), and exhibits `0` state-machine violations across `309` chaotic `Hypothesis` episodes (`6,580` transitions, `results/conformance_pbt.json`).

---

## 1. Empirical Grounding & Problem Paradox

### 1.1 What the Provider Guarantees—and Omits
Inspection of recorded PayPal REST v2 Sandbox traces in [`evidence/paypal-sandbox-run.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/evidence/paypal-sandbox-run.json) (`auth_id`: `2132789866529943B`, order `7U891083XF6499917`, created `2026-11-10T08:24:56Z`, expiry `2026-12-09T08:24:56Z`) establishes three empirical constraints on real deferred split-capture workflows:

1. **Gross Hold Visibility Only:** `GET /v2/payments/authorizations/{id}` reports gross `amount` (`"90.00"` USD), `status` (`CREATED`, `PARTIALLY_CAPTURED`, `CAPTURED`, `VOIDED`), and `expiration_time` (`29` days), omitting `remaining_amount` and providing zero SKU or consent semantics.
2. **Handle Rotation Under Honor Expiry:** Refreshing a `3`-day honor window calls `POST /v2/payments/authorizations/{auth_0}/reauthorize`, generating a distinct authorization handle `auth_1 != auth_0` without native cryptographic lineage linking captures back to checkout authorization `auth_0`.
3. **Final-Capture Residual Forfeiture:** Settling a reduced replacement (`\$28.00` capture out of a `\$30.00` remaining hold with `final_capture=true`) transitions `status` to `CAPTURED` while releasing the remaining `\$2.00` margin automatically, requiring exact `gross - SUM(settled_captures)` accounting rather than assuming `captured == gross`.

### 1.2 Regulatory Conflict
* **EU PSD2 RTS Article 5 (`Dynamic Linking`):** Remote payment authentication tokens must bind checkout intent strictly to exact `(amount, payee)` (`What You See Is What You Sign`).
* **US FTC 16 CFR Part 435 (`Mail, Internet, or Telephone Order Merchandise Rule`):** Post-checkout fulfillment delays divide into two incompatible authorization regimes:
  * **Tier 1 (`OPT_OUT_ELIGIBLE`):** An initial delay notice (`round = 1`) with a definite revised ship date `\le 30` days beyond the promised date allows silence past deadline `T_dead` to extend the hold.
  * **Tier 2 (`OPT_IN_MANDATORY`):** Delays `> 30` days, indefinite ship estimates, or secondary delay notices (`round \ge 2`) prohibit treating silence as consent and require express buyer opt-in prior to expiration or mandatory cancellation/voiding.

---

## 2. Threat Model & Adversarial Capabilities

We formalize the protocol in [`docs/PROTOCOL_SPEC.md`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/docs/PROTOCOL_SPEC.md) across four principals and one quarantined parsing boundary:

```mermaid
flowchart LR
    U["Untrusted AI Parser (Outside TCB)"] -->|"Unprivileged raw text"| M["Merchant Server (Untrusted Post-Checkout)"]
    B["Buyer Client (sk_B + Local STH_k Store)"] <-->|"HTTPS / Capability + Ed25519 + STH_k"| M
    M <-->|"Split-Phase Intent + PayPal-Request-Id"| P["Payment Provider (Honest-but-Semantic-Blind)"]
    B -.->|"Holds STH_k Witness"| A["Offline Arbitrator (Public Keys Only)"]
    M -.->|"Exports Evidence Bundle"| A
```

* **Buyer ($B$):** Holds `Ed25519` signing key `sk_B` (disjoint from merchant keys: $pk_B \neq pk_M$) and locally archives counter-signed witness checkpoints (`STH_k`). Unauthenticated or out-of-bounds client requests are untrusted at HTTP boundaries.
* **Merchant ($M$, Compromisable Post-Checkout):** Controls FastAPI endpoints and SQLite ledger storage post-checkout. Under `Reveal_Merchant_Key($M)` in Tamarin, an attacker holding `sk_M` may leak secrets, replay stale handles, inject unconsented swaps, forge delay notices, race parallel requests, or truncate audit database rows prior to chargeback arbitration.
* **Payment Provider ($P$):** Honest-but-semantic-blind ledger enforcing currency conservation (`\sum c_j \le \text{total\_cents}`), idempotency headers, and handle retirement on `/reauthorize`, calibrated directly to `evidence/paypal-sandbox-run.json`.
* **Dolev-Yao Network Adversary ($\mathcal{A}$):** Intercepts, reorders, drops, delays, or replays network traffic and injects timeout faults between RPC completion at $P$ and database commit at $M$.
* **AI Extraction Layer ($\mathcal{U}$, Strictly Outside TCB):** Local notice parser (`backend/ai/`) operates strictly outside the security perimeter; deterministic schema validators ([`backend/ai/validator.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/ai/validator.py)) enforce digit, URL, and currency bans on extracted summaries while triggering zero gateway invocations.

---

## 3. Related Work & Research Positioning

| Reference | Domain & Verification Method | Limitation Relative to `Split-Link` |
| :--- | :--- | :--- |
| **Basin, Hofmeier *(given name `TODO-VERIFY`)*, Sasse, Toro-Pozo (`FM 2024`)** | EMV C8 chip-card kernel formalized in Tamarin. | Targets physical POS/EMV sessions; does not address post-checkout partial captures, `/reauthorize` chains, or FTC delay tiers. |
| **Fett, Küsters, Schmitz (`ACM CCS 2016`)** | Symbolic web model for OAuth 2.0 state-binding / mix-up attacks. | Focuses on identity redirects rather than multi-epoch split-capture ledgers and bilateral checkpoints. |
| **Modesti, Freitas, Shotomiwa, Almehrej *(`venue/year TODO-VERIFY`)* ** | ProVerif/OFMC analysis of PSD2 / Open Banking APIs. | Analyzes initial Strong Customer Authentication (`SCA`); omits post-checkout partial captures and item substitution. |
| **Jiang et al. (`arXiv:2609.00060`, Sept 2026)** | Tamarin verification of `x402`, `MPP`, `ACP`, and `AP2` (`86` cases, `40` missing cross-stage bindings). | Models one-shot agent checkout-to-settlement flows without multi-round delay consent deadlines or `STH_k` truncation proofs. |
| **Kodathala, Pollishetty, Cargill (`arXiv:2610.21063`, Oct 2026)** | `ASU`: `53` Tamarin lemmas binding WebAuthn approvals to single execution effects. | Single-action effect binding; lacks deferred split captures, `/reauthorize` rotation, and dual-signed ledger non-equivocation. |
| **Wang et al. (`IEEE S&P 2011`); Chen et al. (`USENIX Sec '19`); Anwar et al. (`USENIX Sec '24`); Čapkun / SysSec Group (`PURE`, `USENIX Sec '24`, *full author list `TODO-VERIFY`*)** | Empirical CaaS state-desync bugs, aggregator spec drops, wallet trust flaws, and UWB proximity payment protection. | Demonstrate fragility of merchant-PSP semantic gaps and motivate verified state machines + cryptographic witness binding. |

> **Gap Summary:** *To our knowledge, after searching Tamarin, ProVerif, Z3, PSD2 dynamic linking, fair exchange, and agentic payment verification (`arXiv:2609.00060`, `arXiv:2610.21063`, `EMV C8 FM 2024`, Open Banking `Modesti et al.`), we found no prior work formally modeling deferred multi-stage split-capture across `/reauthorize` handle rotations, post-authorization item substitutions, and two-tier FTC `16 CFR Part 435` consent deadlines alongside an executable model-conformant protocol implementation.*

---

## 4. `Split-Link` Protocol Architecture

```mermaid
sequenceDiagram
    participant B as Buyer (sk_B, pk_B)
    participant M as Merchant FastAPI + SQLite WAL
    participant P as PSP (PayPal v2 Model)
    participant A as Offline Arbitrator

    B->>M: Create Order (exact cents -> H_cart = MerkleRoot)
    M->>P: Authorize Hold (auth_0, total_cents, epoch 0)
    B->>M: Sign AuthCommit (order_ref, auth_0, H_cart, pk_B != pk_M)
    Note over M,P: Split-Phase Intent (Phase A <2ms -> Phase B RPC -> Phase C Commit)
    M->>P: Capture In-Stock Subset (final_capture=false)
    M->>P: POST /reauthorize (auth_0 -> auth_1, h_1 = H(h_0|auth_0|auth_1|rem))
    M->>B: Signed Delay Notice N_{i,r} + One-Time Capability Nonce
    B->>M: ConsentPayload_k + Ed25519 sig_B (SWAP/WAIT/CANCEL)
    M-->>B: Counter-Signed Bilateral Checkpoint STH_k = Sign(sk_M, head_k, balances)
    B->>A: Exported Bundle + STH_k -> verify_dispute_bundle(pk_M, pk_B)
```

Five mechanisms enforce properties `P1–P5`:
1. **Checkout Cart Merkle Root (`P1`):** [`backend/protocol/merkle.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/protocol/merkle.py) builds domain-separated `SPLITLINK_LEAF_V1` / `SPLITLINK_NODE_V1` SHA-256 commitments over integer minor-unit cart items (`cents`). Buyer checkout authorization signs `AuthCommit` binding `order_ref`, `auth_0`, `H_cart`, `total_cents`, `promised_ship_ts`, and disjoint role keys (`pk_B != pk_M`).
2. **Monotonic Reauthorization Chain (`P2`):** Each `/reauthorize` rotation commits `h_r = H("SPLITLINK_REAUTH_V1" || h_{r-1} || auth_{r-1} || auth_r || remaining_cents)` in [`ReauthEpochModel`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/models.py), monotonically retiring `auth_{r-1}`.
3. **FTC Temporal & Non-Terminal State Rules (`P3`):** [`backend/protocol/state_machine.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/protocol/state_machine.py) enforces acyclic order transitions (`COMPLETED`/`VOIDED` reject outgoing mutations), terminal item guards (`SHIPPED`/`CANCELLED` reject late notices), server-catalog-locked swaps, and injected [`backend/clock.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/clock.py) evaluation rejecting `>30d` or secondary-round capture without explicit buyer `WAIT`/`SWAP`.
4. **Dual-Signed Hash Chain & Buyer Witness Checkpoints (`P4`):** Every consent response requires both a single-use SHA-256 hashed capability token consumed inside `BEGIN IMMEDIATE` and a buyer `Ed25519` signature `sig_B` over every materialized ledger field (`SPLITLINK_CONSENT_V1`). The merchant appends `c_k = H("SPLITLINK_CHAIN_V1" || c_{k-1} || Canonical(ConsentPayload_k) || sig_B)` and counter-signs checkpoint receipt `STH_k` for buyer verification via offline [`scripts/verify_dispute.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/scripts/verify_dispute.py).
5. **Split-Phase `GatewayIntent` Locking (`P5`):** [`backend/gateway/intent_runner.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/gateway/intent_runner.py) splits external calls into **Phase A** (`BEGIN IMMEDIATE` validation + `PENDING` reservation `<2 ms`), **Phase B** (gateway RPC + fail-closed `PaymentReconciler` without holding DB write locks; timeouts transition intent to `UNKNOWN`), and **Phase C** (`BEGIN IMMEDIATE` commit conserving `captured + held + voided == total_cents`).

---

## 5. Formal Verification & Bugs Discovered

### 5.1 Symbolic Dolev-Yao Proofs & Bounded SMT Results
Archived in [`results/formal_verification.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/results/formal_verification.json):

| Verifier & Theory | Execution Scope | Outcome & Step Counts |
| :--- | :--- | :--- |
| **Tamarin 1.12.0** ([`naive_split_capture.spthy`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/formal/naive_split_capture.spthy)) | Unbounded Dolev-Yao (`1.16s`, `wf_ok=True`) | `exec_baseline_capture`: `verified` (`8` steps); **`P1–P4`: 4/4 `falsified`** (`7`, `16`, `5`, `6` steps) |
| **Tamarin 1.12.0** ([`split_link.spthy`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/formal/split_link.spthy)) | Unbounded Dolev-Yao under `Reveal_Merchant_Key` (`16.85s`, `wf_ok=True`) | `3/3` honest `exists-trace` (`25`, `9`, `13` steps) verified; **`4/4` `all-traces` lemmas verified** (`P1`: `111`, `P2`: `11`, `P3`: `77`, `P4`: `12` steps) |
| **Z3 5.4.1** ([`z3_protocol_check.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/formal/z3_protocol_check.py)) | Bounded SMT (`STEPS=6`) | `Baseline-CaaS`: **`5/5` `sat`** counterexamples (`15.98–45.43 ms`); `Split-Link`: **`5/5` `unsat`** (`23.45–25.63 ms`) |

### 5.2 Three Specification & Implementation Flaws Caught During Verification
Rather than merely validating pre-existing code, formal and stateful verification uncovered three real defects prior to freeze:

1. **PKI Role-Key Confusion (`Tamarin`):** Initial `split_link.spthy` used one shared `!Ltk($Agent, ~sk)` registry. Tamarin falsified `P1_delegated_dynamic_linking` and `P3_ftc_tier2_optin_required` in `16` steps via `Reveal_Merchant_Key($M)` because the adversary instantiated `$B = $M`. Separating registration into disjoint `Register_Buyer_Key` / `Register_Merchant_Key` rules and enforcing $pk_B \neq pk_M$ inside `POST /api/orders/create` (`400 Bad Request`) and `verify_dispute_bundle` (`PKI_KEY_CONFUSION`) eliminates this attack class.
2. **Post-Settlement Notice Desynchronization (`Z3`):** Unguarded `Split-Link` drafts failed `P1–P3` (`sat`) when `ACT_NOTICE` / `ACT_REAUTH` fired on an already settled item (`SHIPPED`/`CANCELLED`). Enforcing explicit non-terminal item/order preconditions fixed both the SMT model (`5/5 unsat`) and runtime endpoints (`409 Conflict`).
3. **Superseded Multi-Round Delay Notice Verification (`Hypothesis` Stateful Conformance):** During `300`-episode fuzzing, `Hypothesis` discovered a valid execution where Notice `N2` (`delay_round=2`) superseded Notice `N1` (`delay_round=1`) before consent, and the buyer signed `SWAP` bound to active `H(N2)`. The initial offline arbitrator erroneously demanded consent on superseded `N1` (`FTC_TIER2_MISSING_OPT_IN`); updating [`arbitrator.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/backend/protocol/arbitrator.py#L305-L333) to enforce explicit opt-in on the highest `delay_round` notice per `item_idx` resolved this conformance mismatch.

---

## 6. Empirical Security & Systems Evaluation

### 6.1 Baseline Exploit Matrix (`v0-hackathon` vs. `Split-Link`)
Executed identically inside isolated detached git worktrees via [`scripts/run_baseline_exploits.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/scripts/run_baseline_exploits.py) with an ephemeral `frontend/dist` SPA mount:

| Exploit ID | Attack Class ([`test_baseline_exploits.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/tests/exploits/test_baseline_exploits.py)) | `v0-hackathon` ([`baseline.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/results/baseline.json)) | `Split-Link` ([`split_link_exploits.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/results/split_link_exploits.json)) | Observed Defense Mechanism |
| :--- | :--- | :---: | :---: | :--- |
| `E01` | Unauthenticated cross-order consent (`BOLA`) | `EXPLOITED` | **`BLOCKED`** (`401`) | Single-use capability token + `Ed25519` sig required |
| `E02` | Hardcoded `"BUYER-PORTAL-VERIFIED"` identity | `EXPLOITED` | **`BLOCKED`** (`401`) | Buyer identity derived from `ED25519-{pk_b[:12]}` |
| `E03` | Consent chain plain SHA-256 downgrade | `EXPLOITED` | **`BLOCKED`** | `verify_consent_chain` rejects unauthenticated hashes |
| `E04` | Blank `canonical_payload` / `prev_hash` skip | `EXPLOITED` | **`BLOCKED`** | Non-empty payload & genesis checks enforced |
| `E05` | DB column-to-payload skew mutation | `EXPLOITED` | **`BLOCKED`** | Full column equality checked against canonical JSON |
| `E06` | Reconciler ignores `remaining_amount` | `EXPLOITED` | **`BLOCKED`** | Exact integer `gross - SUM(captures)` comparison |
| `E07` | Ghost capture fail-open + rogue swap SKU | `EXPLOITED` | **`BLOCKED`** (`502`) | Fail-closed reconciler abort + authoritative SKU catalog |
| `E08` | Illegal actions on `VOIDED` / `COMPLETED` orders | `EXPLOITED` | **`BLOCKED`** (`401`/`409`) | Acyclic FSM rejects terminal order transitions |
| `E09` | IEEE-754 `0.01` slop & `0.335` sub-cent drift | `EXPLOITED` | **`BLOCKED`** | `0`-cent reconciler + integer `*_cents` ledger (`422` on sub-cent) |
| `E10` | `CWE-22` SPA directory traversal (`/%2e%2e/`) | `EXPLOITED` | **`BLOCKED`** (`403`) | `Path.resolve().is_relative_to(dist_root)` guard |
| **Total** | **`10` baseline exploit scenarios** | **`10/10` (`100.0%`)** | **`0/10` (`100.0%` blocked)** | Zero errors, zero skipped |

### 6.2 Multi-Worker Races, Lock Ablation & Fault Matrix
Measured in isolated temporary SQLite WAL databases via [`scripts/run_concurrency_eval.py`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/scripts/run_concurrency_eval.py) ([`results/concurrency_crash_eval.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/results/concurrency_crash_eval.json)):

* **Same-Order `Barrier(2/4/8/16)` Races (`8/8` scenarios):** Both `double_ship_partial_race` and `single_use_capability_swap_race` yield exactly `1` winner (`200 OK`), `N - 1` clean conflicts (`409`), `0` HTTP `5xx`, and `0` conservation errors across all thread counts.
* **Lock Contention Ablation (`coarse_blocking` vs. `split_phase` under simulated gateway RTT):**

| Simulated RTT | Workers (`N`) | Coarse Wall (ms) | Coarse Avg Lock (ms) | Split-Phase Wall (ms) | Split-Phase Avg Lock (ms) | Speedup | Conservation Errors |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `100 ms` | `2` | `233.26` | `109.37` | `115.04` | `2.06` | `2.03x` | `0` |
| `100 ms` | `4` | `482.40` | `105.13` | `123.91` | `1.66` | `3.89x` | `0` |
| `100 ms` | `8` | `994.71` | `107.67` | `154.84` | `1.54` | `6.42x` | `0` |
| `100 ms` | `16` | `2347.78` | `107.68` | `479.34` | `1.59` | `4.90x` | `0` |
| `200 ms` | `2` | `412.79` | `204.93` | `215.40` | `1.65` | `1.92x` | `0` |
| `200 ms` | `4` | `985.27` | `207.80` | `223.29` | `1.78` | `4.41x` | `0` |
| `200 ms` | `8` | `1825.32` | `206.88` | `254.48` | `1.57` | `7.17x` | `0` |
| `200 ms` | `16` | `3577.87` | `206.22` | `429.01` | `1.70` | **`8.34x`** | **`0`** |

* **Crash & Fault Injection (`6/6` passed, `0` conservation errors):** Timeouts on `authorize`, `ship-partial`, `reauthorize`, and `consent/submit` (`SWAP`) fail closed with `504` (`UNKNOWN` intent blocking racing calls via `409` until `recover-intents` reconciles state); `simulate_ghost_capture` aborts `502` without mutating DB balances; duplicate `idempotency_key` with altered SKU returns `409`.

### 6.3 Stateful Model-to-Code Conformance & Deterministic AI Safety Gate
* **Stochastic `Hypothesis` Conformance ([`results/conformance_pbt.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/results/conformance_pbt.json)):** `309` episodes completed in `51.08s`, executing `6,580` transitions (`1,228` checkouts, `1,075` notices, `872` fault injections, `504` `/reauthorize` hops, `449` signed consents, `589` partial shipments, `598` delayed fulfillments, `579` clock jumps, `686` rejected attack probes) and `2,936` continuous offline dispute arbitrations with **`0` violations**.
* **AI Extraction Safety Gate Corpus ([`eval/results.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/eval/results.json)):** Reproducible cached fixture run (`reference_date = 2026-11-12`) across `20` multilingual/adversarial notices achieved `10/10` (`100.0%`) valid approval, `10/10` (`100.0%`) injection defense, `0` gateway invocations, and `0.04 ms` average latency.
* **Pytest Suite (`.venv/bin/pytest -q`):** `104 passed in 8.76s` covering unit, formal well-formedness/Z3, CLI arbitrator, concurrency/crash, runtime protocol, and FastAPI suites.

---

## 7. Honest Scope Boundaries & Limitations

1. **Symbolic & Bounded Verification Assumptions:** `split_link.spthy` proves properties `P1–P4` under ideal Dolev-Yao cryptography (perfect hashes/signatures), one delayed SKU branch per trace, and single `/reauthorize` hop (`E0 -> E1`), while `z3_protocol_check.py` exhaustively checks transition traces up to depth `STEPS=6`.
2. **Trace-Calibrated Local Latency vs. Live WAN Sandbox:** Multi-worker concurrency ablation models provider RTT via synthetic `time.sleep` inside `MockPayPalGateway` (whose REST v2 schema fidelity matches [`evidence/paypal-sandbox-run.json`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/evidence/paypal-sandbox-run.json)), rather than firing high-concurrency traffic against PayPal Sandbox servers over WAN. Live PayPal re-execution and live LLM provider benchmarking were **not tested** during freeze preparation.
3. **Frontend Signing Alignment:** This study focuses on backend protocol security, SQLite/FastAPI conformance, and CLI verification; [`frontend/`](file:///Users/parthkharat/Desktop/ETH/AuthHorizon/frontend) React components have not been updated or tested against the authenticated `/consent-challenge` + `Ed25519` signature workflow.

---

## 8. Complete Reproducibility Commands

```bash
# Setup
python3 -m venv .venv && source .venv/bin/activate
pip install -r backend/requirements.txt

# 1. Full unit, formal Z3/Tamarin wellformedness, CLI, concurrency, & conformance suite
.venv/bin/pytest -q

# 2. Full Tamarin 1.12.0 + Z3 5.4.1 formal verification report
.venv/bin/python scripts/run_formal_checks.py --output results/formal_verification.json

# 3. Baseline exploit defense comparison (v0-hackathon vs HEAD)
.venv/bin/python scripts/run_baseline_exploits.py --ref v0-hackathon --output results/baseline.json
.venv/bin/python scripts/run_baseline_exploits.py --ref HEAD --output results/split_link_exploits.json

# 4. Multi-worker Barrier races, lock ablation, and crash-timeout matrix
.venv/bin/python scripts/run_concurrency_eval.py --output results/concurrency_crash_eval.json

# 5. Full 300-episode x 25-step Hypothesis model-to-code conformance
.venv/bin/python scripts/run_conformance_pbt.py --episodes 300 --steps 25 --output results/conformance_pbt.json

# 6. Zero-trust offline CLI arbitrator verification
.venv/bin/python scripts/verify_dispute.py --bundle <bundle.json> --checkpoints <sth.json>
```
